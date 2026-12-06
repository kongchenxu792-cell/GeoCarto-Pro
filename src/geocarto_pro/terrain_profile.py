"""Terrain (A-A') elevation profile sampling, statistics and publication rendering (T23).

The engine has two completely independent input modes:

1. **DEM GeoTIFF mode** -- provide ``dem_path`` plus a ``line_coords`` polyline in
   the DEM CRS (or WGS84 lon/lat with ``coords_wgs84=True``).  The polyline is
   resampled at exactly ``n_samples`` equidistant points and each elevation is
   read with a pure NumPy bilinear interpolation.  Only the window touched by
   the line is read through ``osgeo.gdal`` (imported lazily), so large DEMs are
   not loaded whole.  NoData neighbours are excluded and the remaining weights
   renormalised automatically.
2. **Offline array mode** -- pass ``distances_km`` and ``elevations_m``
   directly.  This path needs neither GDAL nor Pillow and is fully testable on
   a bare Ubuntu CI runner.

Both modes share the same statistics (total length, min/max/mean elevation,
relief, cumulative ascent/descent, valid sample count) and the same renderers:

* ``output_svg`` -- a dependency-free, publication-style vector profile built
  with the standard library only (soft low-saturation teal/caramel fill,
  gradient, dark terrain outline, integer tick axes, A/A' endpoint labels and
  optional landmark markers).
* ``output_png`` -- a 300-DPI-style raster rendered with a lazily imported
  ``PIL.ImageDraw`` (default 1200 x 360 px, supersampled for crisp lines).
  Requesting it without Pillow raises a clear error that points at
  ``output_svg`` as the zero-dependency fallback.

Only the Python standard library and ``numpy`` are imported at module level.
``osgeo.gdal`` / ``osgeo.osr`` and ``PIL`` are imported lazily; SciPy,
matplotlib, Shapely and pyproj are never used.  Distances and elevations are in
kilometres and metres; a geographic DEM is handled with an equirectangular
approximation and a warning rather than being silently mislabelled.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np

__all__ = [
    'DEFAULT_DPI', 'DEFAULT_HEIGHT_PX', 'DEFAULT_SAMPLES', 'DEFAULT_WIDTH_PX',
    'PALETTES', 'TERRAIN_PROFILE_TOOL_SCHEMA', 'TerrainProfileError',
    'generate_terrain_profile', 'load_dem_profile', 'render_profile_png',
    'render_profile_svg', 'sample_polyline', 'terrain_statistics',
]

DEFAULT_SAMPLES = 200
DEFAULT_WIDTH_PX = 1400
DEFAULT_HEIGHT_PX = 460
DEFAULT_DPI = 300
MAX_SAMPLES = 100000
MIN_WIDTH_PX = 320
MIN_HEIGHT_PX = 120
SUPERSAMPLE = 2

# Base font sizes in pixels for a 1400 px wide card embedded at ~120 mm / 300 DPI.
# 34 px is ~8.2 pt and 42 px is ~10.1 pt at that print size, so the defaults are
# already publication-grade before font_scale is applied.
BASE_FONT_PX = {
    'tick': 34.0,
    'unit': 28.0,
    'marker': 34.0,
    'endpoint': 42.0,
    'title': 42.0,
}

_HYPSOMETRIC = {
    'fill_light': (203, 170, 124),
    'fill_dark': (190, 220, 208),
    'gradient_stops': [
        (0.0, (196, 156, 108)),
        (0.45, (228, 211, 181)),
        (1.0, (190, 220, 208)),
    ],
    'line': (66, 64, 50),
    'marker': (146, 94, 52),
    'text': (48, 44, 38),
    'muted': (108, 104, 92),
    'grid': (230, 226, 216),
    'axis': (104, 96, 82),
    'background': (255, 255, 255),
}

PALETTES = {
    'academic_teal': {
        'fill_light': (216, 233, 227),
        'fill_dark': (148, 189, 180),
        'line': (42, 62, 58),
        'marker': (176, 122, 74),
        'text': (45, 52, 50),
        'muted': (110, 118, 114),
        'grid': (224, 227, 223),
        'axis': (88, 96, 92),
        'background': (255, 255, 255),
    },
    'caramel': {
        'fill_light': (242, 229, 214),
        'fill_dark': (204, 168, 131),
        'line': (92, 62, 40),
        'marker': (139, 88, 43),
        'text': (58, 46, 36),
        'muted': (126, 110, 94),
        'grid': (236, 228, 218),
        'axis': (116, 92, 70),
        'background': (255, 255, 255),
    },
    'sage': {
        'fill_light': (228, 236, 220),
        'fill_dark': (166, 192, 160),
        'line': (56, 74, 52),
        'marker': (154, 112, 66),
        'text': (48, 56, 44),
        'muted': (112, 120, 104),
        'grid': (226, 231, 220),
        'axis': (96, 108, 88),
        'background': (255, 255, 255),
    },
    'mono': {
        'fill_light': (240, 240, 240),
        'fill_dark': (198, 198, 198),
        'line': (42, 42, 42),
        'marker': (122, 122, 122),
        'text': (38, 38, 38),
        'muted': (110, 110, 110),
        'grid': (226, 226, 226),
        'axis': (88, 88, 88),
        'background': (255, 255, 255),
    },
    'hypsometric': _HYPSOMETRIC,
    # Template-library alias: top_journal_composite recommends this exact name.
    'nature_hypsometric': {**_HYPSOMETRIC,
                           'gradient_stops': list(_HYPSOMETRIC['gradient_stops'])},
}


class TerrainProfileError(ValueError):
    """Invalid profile input, a missing GDAL/Pillow backend or an unwritable output."""


# ----------------------------------------------------------------------------------------------
# Validation helpers
# ----------------------------------------------------------------------------------------------
def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(
            value, (int, float, np.integer, np.floating)):
        raise TerrainProfileError('%s must be a finite number, got %r' % (name, value))
    number = float(value)
    if not math.isfinite(number):
        raise TerrainProfileError('%s must be a finite number, got %r' % (name, value))
    return number


def _integer(value, name, minimum=None, maximum=None):
    if isinstance(value, bool):
        raise TerrainProfileError('%s must be an integer, got %r' % (name, value))
    if isinstance(value, (int, np.integer)):
        number = int(value)
    elif isinstance(value, (float, np.floating)) and float(value).is_integer():
        number = int(value)
    else:
        raise TerrainProfileError('%s must be an integer, got %r' % (name, value))
    if minimum is not None and number < minimum:
        raise TerrainProfileError('%s must be >= %d' % (name, minimum))
    if maximum is not None and number > maximum:
        raise TerrainProfileError('%s must be <= %d' % (name, maximum))
    return number


def _non_empty_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise TerrainProfileError('%s must be a non-empty string' % name)
    return value.strip()


def _elevation_value(value, name):
    """Coerce an elevation, preserving NaN/None as an invalid (NoData) sample."""
    if value is None:
        return float('nan')
    if isinstance(value, bool) or not isinstance(
            value, (int, float, np.integer, np.floating)):
        raise TerrainProfileError('%s must be a number or null, got %r' % (name, value))
    number = float(value)
    if math.isinf(number):
        raise TerrainProfileError('%s must be finite or NaN, got %r' % (name, value))
    return number


def _rgb(value, name):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise TerrainProfileError('%s must be an [r, g, b] array' % name)
    channels = []
    for channel in value:
        channel = _finite_number(channel, name)
        if channel < 0 or channel > 255:
            raise TerrainProfileError('%s channels must be within 0..255' % name)
        channels.append(int(round(channel)))
    return tuple(channels)


def _mix(left, right, fraction):
    return tuple(int(round(left[index] * (1.0 - fraction) + right[index] * fraction))
                 for index in range(3))


def _rgb_hex(color):
    return '#%02X%02X%02X' % tuple(int(channel) for channel in color)


def _profile_arrays(samples):
    if not isinstance(samples, (list, tuple)) or len(samples) < 2:
        raise TerrainProfileError('samples must be an array with at least two points')
    distances, elevations = [], []
    for index, item in enumerate(samples):
        if not isinstance(item, dict) or 'distance_km' not in item \
                or 'elevation_m' not in item:
            raise TerrainProfileError(
                'samples[%d] must provide distance_km and elevation_m' % index)
        distances.append(_finite_number(item['distance_km'],
                                        'samples[%d].distance_km' % index))
        elevation = item['elevation_m']
        if elevation is None:
            elevations.append(float('nan'))
        else:
            elevations.append(_elevation_value(
                elevation, 'samples[%d].elevation_m' % index))
    distances = np.asarray(distances, dtype=np.float64)
    elevations = np.asarray(elevations, dtype=np.float64)
    if np.any(np.diff(distances) < -1e-9):
        raise TerrainProfileError('sample distances must be non-decreasing')
    return distances, elevations


# ----------------------------------------------------------------------------------------------
# Polyline sampling
# ----------------------------------------------------------------------------------------------
def _clean_vertices(vertices, name='line_coords'):
    if not isinstance(vertices, (list, tuple)) or len(vertices) < 2:
        raise TerrainProfileError('%s must contain at least two [x, y] vertices' % name)
    cleaned = []
    for index, vertex in enumerate(vertices):
        if not isinstance(vertex, (list, tuple)) or len(vertex) != 2:
            raise TerrainProfileError('%s[%d] must be [x, y]' % (name, index))
        x_value = _finite_number(vertex[0], '%s[%d].x' % (name, index))
        y_value = _finite_number(vertex[1], '%s[%d].y' % (name, index))
        point = (x_value, y_value)
        if not cleaned or point != cleaned[-1]:
            cleaned.append(point)
    if len(cleaned) < 2:
        raise TerrainProfileError('%s collapses to a single point' % name)
    return cleaned


def _segment_length_m(start, end, geographic):
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    if geographic:
        mean_latitude = math.radians((start[1] + end[1]) * 0.5)
        dx = dx * 111320.0 * math.cos(mean_latitude)
        dy = dy * 110540.0
    return math.hypot(dx, dy)


def sample_polyline(vertices, n_samples=DEFAULT_SAMPLES, geographic=False):
    """Resample a polyline at ``n_samples`` equidistant points.

    Returns a dict with ``x``/``y`` (input coordinate units), ``distances_km``
    and ``total_length_km``.  With ``geographic=True`` the vertices are treated
    as lon/lat and segment lengths use an equirectangular metre approximation.
    """
    n_samples = _integer(n_samples, 'n_samples', 2, MAX_SAMPLES)
    cleaned = _clean_vertices(vertices)
    lengths = np.asarray([
        _segment_length_m(cleaned[index], cleaned[index + 1], geographic)
        for index in range(len(cleaned) - 1)
    ], dtype=np.float64)
    cumulative = np.concatenate(([0.0], np.cumsum(lengths)))
    total_length = float(cumulative[-1])
    if not math.isfinite(total_length) or total_length <= 0:
        raise TerrainProfileError('the profile polyline has zero length')
    targets = np.linspace(0.0, total_length, n_samples)
    indices = np.searchsorted(cumulative, targets, side='right') - 1
    indices = np.clip(indices, 0, len(lengths) - 1)
    fractions = np.zeros_like(targets)
    for position, index in enumerate(indices):
        segment = lengths[index]
        if segment > 0:
            fractions[position] = (targets[position] - cumulative[index]) / segment
    fractions = np.clip(fractions, 0.0, 1.0)
    xs = np.array([cleaned[index][0] for index in indices], dtype=np.float64)
    ys = np.array([cleaned[index][1] for index in indices], dtype=np.float64)
    next_x = np.array([cleaned[index + 1][0] for index in indices], dtype=np.float64)
    next_y = np.array([cleaned[index + 1][1] for index in indices], dtype=np.float64)
    xs = xs + fractions * (next_x - xs)
    ys = ys + fractions * (next_y - ys)
    return {
        'x': xs,
        'y': ys,
        'distances_km': targets / 1000.0,
        'total_length_km': total_length / 1000.0,
        'geographic': bool(geographic),
    }


# ----------------------------------------------------------------------------------------------
# Lazy GDAL backend + bilinear DEM sampling
# ----------------------------------------------------------------------------------------------
def _import_gdal():
    try:
        from osgeo import gdal
    except ImportError as exc:
        raise TerrainProfileError(
            'DEM GeoTIFF sampling needs osgeo.gdal (the ArcGIS Pro Python ships GDAL); it is '
            'not importable here (%s). Use the offline distances_km/elevations_m array mode '
            'for a fully GDAL-free profile.' % exc) from exc
    if gdal is None:
        raise TerrainProfileError('osgeo.gdal imported as None; the GDAL bindings are broken')
    if hasattr(gdal, 'DontUseExceptions'):
        try:
            gdal.DontUseExceptions()
        except Exception:
            pass
    return gdal


def _import_osr():
    try:
        from osgeo import osr
    except ImportError as exc:
        raise TerrainProfileError(
            'coords_wgs84=True needs osgeo.osr (the ArcGIS Pro Python ships GDAL); it is not '
            'importable here (%s)' % exc) from exc
    if osr is None:
        raise TerrainProfileError('osgeo.osr imported as None; the GDAL bindings are broken')
    return osr


def _invert_geotransform(geotransform):
    gt = [float(value) for value in geotransform]
    determinant = gt[1] * gt[5] - gt[2] * gt[4]
    if abs(determinant) < 1e-15:
        raise TerrainProfileError(
            'the DEM geotransform is degenerate (determinant %.3g); cannot map world '
            'coordinates to pixels' % determinant)
    return gt, determinant


def _world_to_pixel(gt, determinant, x_value, y_value):
    delta_x = x_value - gt[0]
    delta_y = y_value - gt[3]
    column = (delta_x * gt[5] - delta_y * gt[2]) / determinant
    row = (delta_y * gt[1] - delta_x * gt[4]) / determinant
    return column, row


def _transform_wgs84_vertices(vertices, target_srs):
    osr = _import_osr()
    if target_srs is None:
        raise TerrainProfileError(
            'coords_wgs84=True needs a DEM with a coordinate reference system, but the raster '
            'has none')
    source = osr.SpatialReference()
    try:
        source.ImportFromEPSG(4326)
    except Exception as exc:
        raise TerrainProfileError('cannot build the EPSG:4326 source CRS: %s' % exc) from exc
    if hasattr(osr, 'OAMS_TRADITIONAL_GIS_ORDER'):
        source.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    try:
        target = target_srs.Clone() if hasattr(target_srs, 'Clone') else target_srs
    except Exception:
        target = target_srs
    if hasattr(osr, 'OAMS_TRADITIONAL_GIS_ORDER'):
        try:
            target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        except Exception:
            pass
    try:
        transform = osr.CoordinateTransformation(source, target)
    except Exception as exc:
        raise TerrainProfileError('cannot build the WGS84 -> DEM transformation: %s'
                                 % exc) from exc
    transformed = []
    for index, (longitude, latitude) in enumerate(vertices):
        try:
            point = transform.TransformPoint(float(longitude), float(latitude))
        except Exception as exc:
            raise TerrainProfileError(
                'cannot transform line_coords[%d] from WGS84 to the DEM CRS: %s'
                % (index, exc)) from exc
        transformed.append((float(point[0]), float(point[1])))
    return transformed


def _srs_is_geographic(srs, geotransform):
    if srs is not None:
        try:
            return bool(srs.IsGeographic())
        except Exception:
            pass
    return max(abs(geotransform[1]), abs(geotransform[5])) < 1.0


def _srs_label(srs):
    if srs is None:
        return None
    try:
        code = srs.GetAuthorityCode(None)
        if code:
            return 'EPSG:%s' % code
    except Exception:
        pass
    try:
        return srs.GetName() or None
    except Exception:
        return None


def _bilinear_sample(values, valid, column, row):
    """Bilinear elevation at a centre-based pixel coordinate (NaN when outside/NoData)."""
    rows, cols = values.shape
    if rows == 0 or cols == 0:
        return float('nan')
    if column < -0.5 or column > cols - 0.5 or row < -0.5 or row > rows - 0.5:
        return float('nan')
    column = min(max(column, 0.0), cols - 1.0)
    row = min(max(row, 0.0), rows - 1.0)
    col0 = int(math.floor(column))
    row0 = int(math.floor(row))
    col0 = min(col0, max(0, cols - 2))
    row0 = min(row0, max(0, rows - 2))
    col1 = min(col0 + 1, cols - 1)
    row1 = min(row0 + 1, rows - 1)
    frac_col = min(max(column - col0, 0.0), 1.0)
    frac_row = min(max(row - row0, 0.0), 1.0)
    neighbours = (
        (row0, col0, (1.0 - frac_col) * (1.0 - frac_row)),
        (row0, col1, frac_col * (1.0 - frac_row)),
        (row1, col0, (1.0 - frac_col) * frac_row),
        (row1, col1, frac_col * frac_row),
    )
    weighted_sum = 0.0
    weight_sum = 0.0
    for sample_row, sample_col, weight in neighbours:
        if weight <= 0 or not valid[sample_row, sample_col]:
            continue
        weighted_sum += weight * float(values[sample_row, sample_col])
        weight_sum += weight
    if weight_sum <= 0:
        return float('nan')
    return weighted_sum / weight_sum


def load_dem_profile(dem_path, line_coords, n_samples=DEFAULT_SAMPLES,
                     coords_wgs84=False, nodata_value=None):
    """Sample an elevation profile from a DEM GeoTIFF without loading the whole raster."""
    path = Path(_non_empty_text(str(dem_path), 'dem_path')).expanduser()
    if not path.is_file():
        raise TerrainProfileError('dem_path does not exist: %s' % path)
    n_samples = _integer(n_samples, 'n_samples', 2, MAX_SAMPLES)
    vertices = _clean_vertices(line_coords)
    gdal = _import_gdal()
    dataset = gdal.Open(str(path))
    if dataset is None:
        raise TerrainProfileError('GDAL cannot open DEM %s' % path)
    try:
        band = dataset.GetRasterBand(1)
        if band is None:
            raise TerrainProfileError('DEM %s has no first band' % path)
        try:
            geotransform = dataset.GetGeoTransform(can_return_null=True)
        except TypeError:  # GDAL < 3.2 has no can_return_null keyword
            geotransform = dataset.GetGeoTransform()
        if geotransform is None or tuple(float(value) for value in geotransform) \
                == (0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
            raise TerrainProfileError(
                'DEM %s has no usable geotransform; cannot map the profile line' % path)
        rows, cols = int(dataset.RasterYSize), int(dataset.RasterXSize)
        spatial_ref = dataset.GetSpatialRef()
        crs_label = _srs_label(spatial_ref)
        band_nodata = band.GetNoDataValue()
        effective_nodata = band_nodata if nodata_value is None \
            else _finite_number(nodata_value, 'nodata_value')
        if coords_wgs84:
            vertices = _transform_wgs84_vertices(vertices, spatial_ref)
        geographic = _srs_is_geographic(spatial_ref, geotransform)
        sampled = sample_polyline(vertices, n_samples=n_samples, geographic=geographic)
        gt, determinant = _invert_geotransform(geotransform)
        pixel_columns = np.empty(n_samples, dtype=np.float64)
        pixel_rows = np.empty(n_samples, dtype=np.float64)
        for index in range(n_samples):
            pixel_columns[index], pixel_rows[index] = _world_to_pixel(
                gt, determinant, sampled['x'][index], sampled['y'][index])
        centre_columns = pixel_columns - 0.5
        centre_rows = pixel_rows - 0.5
        margin = 2
        x_off = max(0, int(math.floor(float(centre_columns.min()))) - margin)
        y_off = max(0, int(math.floor(float(centre_rows.min()))) - margin)
        x_end = min(cols, int(math.ceil(float(centre_columns.max()))) + margin + 1)
        y_end = min(rows, int(math.ceil(float(centre_rows.max()))) + margin + 1)
        x_size = max(0, x_end - x_off)
        y_size = max(0, y_end - y_off)
        if x_size == 0 or y_size == 0:
            raise TerrainProfileError(
                'the profile line lies entirely outside the DEM raster extent')
        window = band.ReadAsArray(x_off, y_off, x_size, y_size)
        if window is None:
            raise TerrainProfileError('cannot read the DEM window touched by the profile line')
    finally:
        dataset = None

    values = np.asarray(window, dtype=np.float64)
    valid = np.isfinite(values)
    if effective_nodata is not None and math.isfinite(float(effective_nodata)):
        valid &= values != float(effective_nodata)
    elevations = np.empty(n_samples, dtype=np.float64)
    for index in range(n_samples):
        elevations[index] = _bilinear_sample(
            values, valid,
            float(centre_columns[index]) - x_off,
            float(centre_rows[index]) - y_off)
    warnings = []
    invalid_count = int(np.count_nonzero(~np.isfinite(elevations)))
    if invalid_count:
        warnings.append(
            '%d of %d profile samples fall on DEM NoData or outside the raster extent'
            % (invalid_count, n_samples))
    if geographic:
        warnings.append(
            'the DEM uses a geographic CRS; distances use an equirectangular metre '
            'approximation, not an ellipsoidal geodesic')
    if int(np.count_nonzero(np.isfinite(elevations))) < 2:
        raise TerrainProfileError(
            'fewer than two valid elevation samples were read from %s; check the line '
            'coordinates, NoData mask and coords_wgs84 flag' % path.name)
    return {
        'x': sampled['x'],
        'y': sampled['y'],
        'distances_km': sampled['distances_km'],
        'elevations_m': elevations,
        'total_length_km': sampled['total_length_km'],
        'mode': 'dem',
        'source': str(path),
        'crs': crs_label,
        'distance_basis': 'geographic_approx' if geographic else 'projected',
        'warnings': warnings,
    }


# ----------------------------------------------------------------------------------------------
# Statistics
# ----------------------------------------------------------------------------------------------
def terrain_statistics(distances_km, elevations_m):
    """Return the complete profile statistics, tolerating NoData (NaN/None) samples.

    Cumulative ascent/descent are computed over the ordered valid samples, so
    NoData gaps are skipped rather than bridged.
    """
    try:
        distances = np.asarray(distances_km, dtype=np.float64).ravel()
    except (TypeError, ValueError) as exc:
        raise TerrainProfileError('distances_km must be numeric') from exc
    elevations = np.asarray(
        [_elevation_value(value, 'elevations_m')
         for value in np.asarray(elevations_m, dtype=object).ravel()],
        dtype=np.float64)
    if distances.size < 2 or distances.size != elevations.size:
        raise TerrainProfileError(
            'distances_km and elevations_m must have the same length of at least two')
    if not np.all(np.isfinite(distances)):
        raise TerrainProfileError('distances_km must be finite')
    if np.any(np.diff(distances) < -1e-9):
        raise TerrainProfileError('distances_km must be non-decreasing')
    total_length = float(distances[-1] - distances[0])
    if total_length <= 0:
        raise TerrainProfileError('total profile length must be positive')
    finite = np.isfinite(elevations)
    valid_count = int(np.count_nonzero(finite))
    if valid_count < 2:
        raise TerrainProfileError(
            'fewer than two valid elevation samples; cannot compute profile statistics')
    valid_elevations = elevations[finite]
    differences = np.diff(valid_elevations)
    rise = differences[differences > 0]
    fall = differences[differences < 0]
    return {
        'total_length_km': total_length,
        'min_elevation_m': float(valid_elevations.min()),
        'max_elevation_m': float(valid_elevations.max()),
        'mean_elevation_m': float(valid_elevations.mean()),
        'relief_m': float(valid_elevations.max() - valid_elevations.min()),
        'cumulative_ascent_m': float(rise.sum()),
        'cumulative_descent_m': float(-fall.sum()),
        'valid_sample_count': valid_count,
        'sample_count': int(elevations.size),
    }


# ----------------------------------------------------------------------------------------------
# Shared chart geometry
# ----------------------------------------------------------------------------------------------
def _nice_step(raw):
    if not math.isfinite(raw) or raw <= 0:
        return 1.0
    exponent = math.floor(math.log10(raw))
    fraction = raw / (10.0 ** exponent)
    if fraction <= 1.0:
        nice = 1.0
    elif fraction <= 2.0:
        nice = 2.0
    elif fraction <= 5.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * (10.0 ** exponent)


def _tick_values(low, high, target=5, max_ticks=12):
    low = float(low)
    high = float(high)
    if not (math.isfinite(low) and math.isfinite(high)):
        raise TerrainProfileError('cannot derive ticks from non-finite bounds')
    if high - low < 1e-12:
        padding = max(1.0, abs(low) * 0.1)
        low -= padding
        high += padding
    step = _nice_step((high - low) / max(1, int(target)))
    start = end = 0.0
    count = 0
    for _ in range(30):
        start = math.floor(low / step + 1e-9) * step
        end = math.ceil(high / step - 1e-9) * step
        count = int(round((end - start) / step)) + 1
        if count <= max_ticks:
            break
        step = _nice_step(step * 1.5)
    values = [round(start + index * step, 10) for index in range(max(count, 1))]
    return values, step


def _format_tick(value, step):
    if abs(value) < 1e-12:
        return '0'
    if step >= 1:
        return '%d' % int(round(value))
    decimals = min(3, max(0, int(math.ceil(-math.log10(step)))))
    text = ('%.*f' % (decimals, value)).rstrip('0').rstrip('.')
    return text if text not in ('', '-0') else '0'


def _normalise_gradient_stops(value, name):
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise TerrainProfileError('%s must contain at least two [position, rgb] stops' % name)
    stops = []
    for index, item in enumerate(value):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise TerrainProfileError('%s[%d] must be [position, rgb]' % (name, index))
        position = _finite_number(item[0], '%s[%d].position' % (name, index))
        if position < 0.0 or position > 1.0:
            raise TerrainProfileError('%s[%d].position must be within 0..1' % (name, index))
        stops.append((position, _rgb(item[1], '%s[%d].rgb' % (name, index))))
    stops.sort(key=lambda stop: stop[0])
    if stops[0][0] > 0.0:
        stops.insert(0, (0.0, stops[0][1]))
    if stops[-1][0] < 1.0:
        stops.append((1.0, stops[-1][1]))
    return stops


def _build_style(palette, fill_rgb, line_rgb):
    if palette is None:
        name = 'academic_teal'
    elif isinstance(palette, str):
        name = palette.strip().lower().replace('-', '_')
    elif isinstance(palette, dict):
        name = 'academic_teal'
    else:
        raise TerrainProfileError('palette must be a preset name or a colour mapping')
    if name not in PALETTES:
        raise TerrainProfileError(
            'unknown palette %r (choose from %s)' % (palette, ', '.join(sorted(PALETTES))))
    style = dict(PALETTES[name])
    if isinstance(palette, dict):
        for key, value in palette.items():
            if key == 'gradient_stops':
                style[key] = _normalise_gradient_stops(value, 'palette.gradient_stops')
            elif key not in style:
                raise TerrainProfileError('unknown palette colour key %r' % key)
            else:
                style[key] = _rgb(value, 'palette.%s' % key)
    if fill_rgb is not None:
        style['fill_dark'] = _rgb(fill_rgb, 'fill_rgb')
        style['fill_light'] = _mix(style['fill_dark'], (255, 255, 255), 0.45)
        style['gradient_stops'] = [(0.0, style['fill_light']),
                                   (1.0, style['fill_dark'])]
    if 'gradient_stops' not in style:
        style['gradient_stops'] = [(0.0, style['fill_light']),
                                   (1.0, style['fill_dark'])]
    if line_rgb is not None:
        style['line'] = _rgb(line_rgb, 'line_rgb')
    return style


def _gradient_color(stops, fraction):
    fraction = min(max(float(fraction), 0.0), 1.0)
    if fraction <= stops[0][0]:
        return stops[0][1]
    for (start_position, start_color), (end_position, end_color) in zip(stops, stops[1:]):
        if fraction <= end_position:
            if end_position <= start_position:
                return end_color
            mix = (fraction - start_position) / (end_position - start_position)
            return _mix(start_color, end_color, mix)
    return stops[-1][1]


def _text_width_px(text, font_px):
    width = 0.0
    for character in str(text):
        width += font_px * (1.0 if ord(character) > 127 else 0.56)
    return max(font_px * 0.6, width)



def _valid_runs(distances, elevations):
    runs = []
    current = []
    for distance, elevation in zip(distances, elevations):
        if math.isfinite(float(elevation)):
            current.append((float(distance), float(elevation)))
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _elevation_at(distances, elevations, target):
    finite = np.isfinite(elevations)
    if not np.any(finite):
        return None
    valid_distances = distances[finite]
    valid_elevations = elevations[finite]
    if target < valid_distances[0] - 1e-9 or target > valid_distances[-1] + 1e-9:
        return None
    return float(np.interp(target, valid_distances, valid_elevations))


def _normalise_markers(markers, total_length_km):
    if markers is None:
        return []
    if not isinstance(markers, (list, tuple)):
        raise TerrainProfileError('markers must be an array')
    normalised = []
    for index, marker in enumerate(markers):
        if not isinstance(marker, dict):
            raise TerrainProfileError('markers[%d] must be an object' % index)
        if 'distance_km' not in marker or 'label' not in marker:
            raise TerrainProfileError(
                'markers[%d] must provide distance_km and label' % index)
        distance = _finite_number(marker['distance_km'],
                                  'markers[%d].distance_km' % index)
        label = _non_empty_text(marker['label'], 'markers[%d].label' % index)
        if distance < -1e-9 or distance > total_length_km + 1e-9:
            raise TerrainProfileError(
                'markers[%d].distance_km %.6g is outside the profile [0, %.6g]'
                % (index, distance, total_length_km))
        normalised.append({'distance_km': min(max(distance, 0.0), total_length_km),
                           'label': label})
    return normalised


def _build_layout(distances, elevations, total_length_km, width_px, height_px, title,
                  compact=True, font_scale=1.0):
    if not isinstance(compact, bool):
        raise TerrainProfileError('compact must be a boolean')
    font_scale = _finite_number(font_scale, 'font_scale')
    if font_scale < 0.5 or font_scale > 3.0:
        raise TerrainProfileError('font_scale must be within 0.5..3.0')
    fonts = {key: value * font_scale for key, value in BASE_FONT_PX.items()}
    x_ticks, x_step = _tick_values(0.0, total_length_km, target=6, max_ticks=12)
    x_ticks = [value for value in x_ticks
               if -1e-9 <= value <= total_length_km + 1e-9]
    if not x_ticks or x_ticks[0] != 0.0:
        x_ticks.insert(0, 0.0)
    finite = elevations[np.isfinite(elevations)]
    low, high = float(finite.min()), float(finite.max())
    y_ticks, y_step = _tick_values(low, high, target=5, max_ticks=8)
    y_min, y_max = y_ticks[0], y_ticks[-1]
    if y_max <= y_min:
        y_max = y_min + 1.0
    y_labels = [_format_tick(tick, y_step) for tick in y_ticks]
    label_width = max(_text_width_px(label, fonts['tick']) for label in y_labels)
    tick_mark = max(4.0, fonts['tick'] * 0.16)
    label_gap = max(5.0, fonts['tick'] * 0.18)
    if compact:
        left = max(58.0, label_width + tick_mark + label_gap + fonts['unit'] * 0.95)
        right = max(8.0, fonts['tick'] * 0.24)
        top = max(18.0, fonts['tick'] * 0.54)
        bottom = max(43.0, fonts['tick'] * 1.16 + 4.0)
    else:
        left = max(96.0, label_width + tick_mark + label_gap + fonts['unit'] * 1.7)
        right = max(24.0, fonts['tick'] * 0.7)
        top = (fonts['title'] * 1.8 + 12.0) if title else max(48.0, fonts['tick'] * 1.4)
        bottom = max(64.0, fonts['tick'] * 1.8 + 12.0)
    plot_width = max(10.0, float(width_px) - left - right)
    plot_height = max(10.0, float(height_px) - top - bottom)
    return {
        'left': left,
        'right': right,
        'top': top,
        'bottom': bottom,
        'plot_width': plot_width,
        'plot_height': plot_height,
        'baseline_y': top + plot_height,
        'x_ticks': x_ticks,
        'x_step': x_step,
        'y_ticks': y_ticks,
        'y_step': y_step,
        'x_max': float(total_length_km),
        'y_min': float(y_min),
        'y_max': float(y_max),
        'compact': compact,
        'font_scale': font_scale,
        'fonts': fonts,
        'tick_mark': tick_mark,
        'label_gap': label_gap,
        'title_inside': bool(compact and title),
        'plot_area_ratio': (plot_width * plot_height) / float(width_px * height_px),
    }


def _boxes_intersect(left, right):
    return not (left[2] <= right[0] or right[2] <= left[0]
                or left[3] <= right[1] or right[3] <= left[1])


def _compact_title_box(layout, title, endpoints):
    """Return [x0, y0, x1, y1] for the compact inside-plot title pill, avoiding A/A' capsules."""
    if not (title and layout['title_inside']):
        return None
    title_font = layout['fonts']['title']
    title_width = _text_width_px(title, title_font) + title_font * 0.7
    box_height = title_font * 1.18 + title_font * 0.36
    plot_left = layout['left']
    plot_right = layout['left'] + layout['plot_width']
    box_y = layout['top'] + 6.0
    box_x = plot_left + 6.0
    candidate = [box_x, box_y, box_x + title_width, box_y + box_height]
    start_box = endpoints['start']['box']
    if _boxes_intersect(candidate, start_box):
        shifted_x = start_box[2] + 8.0
        if shifted_x + title_width <= plot_right - 6.0:
            box_x = shifted_x
    end_box = endpoints['end']['box']
    candidate = [box_x, box_y, box_x + title_width, box_y + box_height]
    if _boxes_intersect(candidate, end_box):
        alt_x = max(plot_left + 6.0, end_box[0] - title_width - 8.0)
        if not _boxes_intersect([alt_x, box_y, alt_x + title_width, box_y + box_height], start_box):
            box_x = alt_x
    box_x = min(max(box_x, plot_left + 6.0), max(plot_left + 6.0, plot_right - title_width - 6.0))
    return [box_x, box_y, box_x + title_width, box_y + box_height]


def _compact_marker_layout(layout, markers, title_box, endpoints):
    """Place compact landmark labels horizontally upright with automatic row staggering."""
    if not markers:
        return []
    font_px = layout['fonts']['marker']
    row_height = font_px * 1.28 + 4.0
    plot_left = layout['left']
    plot_right = layout['left'] + layout['plot_width']
    baseline = layout['baseline_y']
    occupied = []
    if title_box is not None:
        occupied.append([title_box[0] - 4.0, title_box[1] - 2.0,
                         title_box[2] + 4.0, title_box[3] + 6.0])
    for endpoint in (endpoints['start'], endpoints['end']):
        ebox = endpoint['box']
        occupied.append([ebox[0] - 4.0, ebox[1] - 4.0, ebox[2] + 4.0, ebox[3] + 4.0])
    placements = []
    for marker in markers:
        x_value = _map_x(marker['distance_km'], layout)
        text_w = _text_width_px(marker['label'], font_px)
        half_w = text_w * 0.5
        cx = min(max(x_value, plot_left + half_w + 6.0),
                 max(plot_left + half_w + 6.0, plot_right - half_w - 6.0))
        chosen_y = layout['top'] + 8.0
        for row in range(6):
            cand_y = layout['top'] + 8.0 + row * row_height
            if cand_y + font_px > baseline - 14.0:
                break
            cand_box = [cx - half_w - 4.0, cand_y - 2.0,
                        cx + half_w + 4.0, cand_y + font_px + 2.0]
            if not any(_boxes_intersect(cand_box, other) for other in occupied):
                chosen_y = cand_y
                occupied.append(cand_box)
                break
        placements.append((cx, chosen_y))
    return placements


def _endpoint_label_boxes(layout, runs, start_label, end_label):
    """Return white-capsule boxes for A/A' plus a collision-free flag."""
    fonts = layout['fonts']
    font = fonts['endpoint']
    pad_x = font * 0.42
    pad_y = font * 0.22
    box_height = font * 1.18 + 2.0 * pad_y
    plot_left = layout['left'] + 2.0
    plot_right = layout['left'] + layout['plot_width'] - 2.0
    plot_top = layout['top'] + 2.0
    plot_bottom = layout['baseline_y'] - 2.0

    def clamp(box):
        width = box[2] - box[0]
        height = box[3] - box[1]
        x_value = min(max(box[0], plot_left), plot_right - width)
        y_value = min(max(box[1], plot_top), plot_bottom - height)
        return [x_value, y_value, x_value + width, y_value + height]

    start_x = _map_x(runs[0][0][0], layout)
    start_y = _map_y(runs[0][0][1], layout)
    end_x = _map_x(runs[-1][-1][0], layout)
    end_y = _map_y(runs[-1][-1][1], layout)
    start_width = _text_width_px(start_label, font) + 2.0 * pad_x
    end_width = _text_width_px(end_label, font) + 2.0 * pad_x
    gap = max(5.0, font * 0.14)
    start_box = clamp([start_x - start_width - gap, start_y - gap - box_height,
                       start_x - gap, start_y - gap])
    end_box = clamp([end_x + gap, end_y - gap - box_height,
                     end_x + gap + end_width, end_y - gap])
    if _boxes_intersect(start_box, end_box):
        start_box = clamp([start_box[0], start_box[1] - box_height - gap,
                           start_box[2], start_box[3] - box_height - gap])
        if _boxes_intersect(start_box, end_box):
            end_box = clamp([end_box[0], end_box[1] + box_height + gap,
                             end_box[2], end_box[3] + box_height + gap])
    safe = (start_box[0] >= layout['left'] and start_box[2] <= layout['left'] + layout['plot_width']
            and end_box[0] >= layout['left'] and end_box[2] <= layout['left'] + layout['plot_width']
            and start_box[1] >= layout['top'] and start_box[3] <= layout['baseline_y']
            and end_box[1] >= layout['top'] and end_box[3] <= layout['baseline_y']
            and not _boxes_intersect(start_box, end_box))
    return {
        'start': {'text': start_label, 'box': start_box, 'capsule': True,
                  'point': [start_x, start_y]},
        'end': {'text': end_label, 'box': end_box, 'capsule': True,
                'point': [end_x, end_y]},
        'safe': bool(safe),
    }



def _map_x(distance, layout):
    if layout['x_max'] <= 0:
        return layout['left']
    return layout['left'] + (float(distance) / layout['x_max']) * layout['plot_width']


def _map_y(elevation, layout):
    span = layout['y_max'] - layout['y_min']
    if span <= 0:
        return layout['baseline_y']
    return (layout['top'] + (layout['y_max'] - float(elevation)) / span
            * layout['plot_height'])


def _xml(text):
    return escape(str(text))


# ----------------------------------------------------------------------------------------------
# SVG renderer (standard library only)
# ----------------------------------------------------------------------------------------------
def render_profile_svg(samples, total_length_km, *, width_px=DEFAULT_WIDTH_PX,
                       height_px=DEFAULT_HEIGHT_PX, title=None, start_label='A',
                       end_label="A'", markers=None, palette=None, fill_rgb=None,
                       line_rgb=None, compact=True, font_scale=1.0):
    """Render a publication-style terrain profile as a standalone SVG string."""
    width_px = _integer(width_px, 'width_px', MIN_WIDTH_PX, 12000)
    height_px = _integer(height_px, 'height_px', MIN_HEIGHT_PX, 8000)
    total_length_km = _finite_number(total_length_km, 'total_length_km')
    if total_length_km <= 0:
        raise TerrainProfileError('total_length_km must be positive')
    distances, elevations = _profile_arrays(samples)
    if abs(float(distances[-1]) - total_length_km) > 1e-6:
        raise TerrainProfileError(
            'samples end at %.6g km but total_length_km is %.6g'
            % (distances[-1], total_length_km))
    if np.count_nonzero(np.isfinite(elevations)) < 2:
        raise TerrainProfileError('at least two finite elevation samples are required')
    style = _build_style(palette, fill_rgb, line_rgb)
    title = None if title is None or not str(title).strip() else str(title).strip()
    start_label = _non_empty_text('A' if start_label is None else start_label, 'start_label')
    end_label = _non_empty_text("A'" if end_label is None else end_label, 'end_label')
    markers = _normalise_markers(markers, total_length_km)
    layout = _build_layout(distances, elevations, total_length_km, width_px, height_px,
                           title, compact=compact, font_scale=font_scale)
    runs = _valid_runs(distances, elevations)
    endpoints = _endpoint_label_boxes(layout, runs, start_label, end_label)
    fonts = layout['fonts']
    baseline = layout['baseline_y']
    plot_left = layout['left']
    plot_right = layout['left'] + layout['plot_width']
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 %d %d" role="img">' % (width_px, height_px, width_px, height_px),
        '<!-- Generated by GeoCarto-Pro terrain_profile (publication card) -->',
    ]
    if title:
        parts.append('<title>%s</title>' % _xml(title))
    parts.append('<rect width="100%%" height="100%%" fill="%s"/>'
                 % _rgb_hex(style['background']))
    stops = ''.join(
        '<stop offset="%.2f%%" stop-color="%s"/>'
        % (position * 100.0, _rgb_hex(color))
        for position, color in style['gradient_stops'])
    parts.append(
        '<defs><linearGradient id="terrain-fill" x1="0" y1="0" x2="0" y2="1">'
        '%s</linearGradient></defs>' % stops)
    if title and not layout['title_inside']:
        parts.append(
            '<text x="%.2f" y="%.2f" font-family="Arial, Helvetica, sans-serif" '
            'font-size="%.2f" font-weight="600" fill="%s">%s</text>'
            % (plot_left, fonts['title'] * 1.05, fonts['title'],
               _rgb_hex(style['text']), _xml(title)))
    for tick in layout['y_ticks']:
        y_value = _map_y(tick, layout)
        parts.append(
            '<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
            'stroke-width="1"/>'
            % (plot_left, y_value, plot_right, y_value, _rgb_hex(style['grid'])))
    for run in runs:
        if len(run) < 2:
            continue
        points = ['%.2f,%.2f' % (_map_x(distance, layout), _map_y(elevation, layout))
                  for distance, elevation in run]
        polygon = ['%.2f,%.2f' % (_map_x(run[0][0], layout), baseline)]
        polygon.extend(points)
        polygon.append('%.2f,%.2f' % (_map_x(run[-1][0], layout), baseline))
        parts.append('<polygon points="%s" fill="url(#terrain-fill)" stroke="none"/>'
                     % ' '.join(polygon))
    for run in runs:
        if len(run) < 2:
            continue
        path = 'M ' + ' L '.join(
            '%.2f %.2f' % (_map_x(distance, layout), _map_y(elevation, layout))
            for distance, elevation in run)
        parts.append(
            '<path d="%s" fill="none" stroke="%s" stroke-width="1.9" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
            % (path, _rgb_hex(style['line'])))
    for run in runs:
        if len(run) != 1:
            continue
        parts.append('<circle cx="%.2f" cy="%.2f" r="2.6" fill="%s"/>'
                     % (_map_x(run[0][0], layout), _map_y(run[0][1], layout),
                        _rgb_hex(style['line'])))
    axis_color = _rgb_hex(style['axis'])
    parts.append(
        '<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
        'stroke-width="1.2"/>' % (plot_left, layout['top'], plot_left, baseline, axis_color))
    parts.append(
        '<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
        'stroke-width="1.2"/>' % (plot_left, baseline, plot_right, baseline, axis_color))
    tick_mark = layout['tick_mark']
    for tick, label in zip(layout['y_ticks'],
                           [_format_tick(value, layout['y_step'])
                            for value in layout['y_ticks']]):
        y_value = _map_y(tick, layout)
        parts.append('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
                     'stroke-width="1.2"/>'
                     % (plot_left - tick_mark, y_value, plot_left, y_value, axis_color))
        parts.append(
            '<text x="%.2f" y="%.2f" text-anchor="end" '
            'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" fill="%s">%s</text>'
            % (plot_left - layout['label_gap'],
               y_value + fonts['tick'] * 0.35,
               fonts['tick'], _rgb_hex(style['muted']), label))
    for tick in layout['x_ticks']:
        x_value = _map_x(tick, layout)
        parts.append('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
                     'stroke-width="1.2"/>'
                     % (x_value, baseline, x_value, baseline + tick_mark, axis_color))
        parts.append(
            '<text x="%.2f" y="%.2f" text-anchor="middle" '
            'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" fill="%s">%s</text>'
            % (x_value, baseline + tick_mark + fonts['tick'] * 0.85,
               fonts['tick'], _rgb_hex(style['muted']),
               _format_tick(tick, layout['x_step'])))
    halo = (' stroke="#FFFFFF" stroke-width="%.2f" paint-order="stroke" '
            'stroke-linejoin="round"' % max(2.0, fonts['unit'] * 0.18))
    if compact:
        parts.append(
            '<text x="%.2f" y="%.2f" text-anchor="end" '
            'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" fill="%s"%s>'
            'Distance (km)</text>'
            % (plot_right - 4.0, baseline - 6.0, fonts['unit'],
               _rgb_hex(style['muted']), halo))
        unit_x = fonts['unit'] * 0.75
    else:
        parts.append(
            '<text x="%.2f" y="%.2f" text-anchor="end" '
            'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" fill="%s">'
            'Distance (km)</text>'
            % (plot_right, height_px - 9.0, fonts['unit'], _rgb_hex(style['muted'])))
        unit_x = 16.0
    unit_y = layout['top'] + layout['plot_height'] * 0.5
    parts.append(
        '<text x="%.2f" y="%.2f" text-anchor="middle" transform="rotate(-90 %.2f %.2f)" '
        'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" fill="%s">'
        'Elevation (m)</text>'
        % (unit_x, unit_y, unit_x, unit_y, fonts['unit'], _rgb_hex(style['muted'])))
    title_box = _compact_title_box(layout, title, endpoints)
    compact_markers = _compact_marker_layout(layout, markers, title_box, endpoints) if compact else []
    for idx, marker in enumerate(markers):
        x_value = _map_x(marker['distance_km'], layout)
        elevation = _elevation_at(distances, elevations, marker['distance_km'])
        parts.append(
            '<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
            'stroke-width="1" stroke-dasharray="5 4" opacity="0.75"/>'
            % (x_value, layout['top'], x_value, baseline, _rgb_hex(style['marker'])))
        if elevation is not None:
            parts.append(
                '<circle cx="%.2f" cy="%.2f" r="3.2" fill="%s" stroke="%s" '
                'stroke-width="1.2"/>'
                % (x_value, _map_y(elevation, layout), _rgb_hex(style['marker']),
                   _rgb_hex(style['background'])))
        marker_halo = (' stroke="#FFFFFF" stroke-width="%.2f" paint-order="stroke" '
                       'stroke-linejoin="round"' % max(2.0, fonts['marker'] * 0.22))
        if compact:
            cx, label_y = compact_markers[idx]
            parts.append(
                '<text x="%.2f" y="%.2f" text-anchor="middle" '
                'font-family="Arial, Helvetica, sans-serif" '
                'font-size="%.2f" font-weight="600" fill="%s"%s>%s</text>'
                % (cx, label_y + fonts['marker'] * 0.85,
                   fonts['marker'], _rgb_hex(style['marker']), marker_halo,
                   _xml(marker['label'])))
        else:
            label_anchor = 'middle'
            if x_value < plot_left + 40.0:
                label_anchor = 'start'
            elif x_value > plot_right - 40.0:
                label_anchor = 'end'
            parts.append(
                '<text x="%.2f" y="%.2f" text-anchor="%s" '
                'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" '
                'font-weight="600" fill="%s"%s>%s</text>'
                % (x_value, layout['top'] - 8.0, label_anchor, fonts['marker'],
                   _rgb_hex(style['marker']), marker_halo, _xml(marker['label'])))
    for endpoint in (endpoints['start'], endpoints['end']):
        box = endpoint['box']
        width = box[2] - box[0]
        height = box[3] - box[1]
        radius = min(height * 0.48, width * 0.35)
        parts.append(
            '<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" rx="%.2f" '
            'fill="#FFFFFF" fill-opacity="0.97" stroke="%s" stroke-width="0.9"/>'
            % (box[0], box[1], width, height, radius, _rgb_hex(style['line'])))
        parts.append(
            '<text x="%.2f" y="%.2f" text-anchor="middle" '
            'font-family="Arial, Helvetica, sans-serif" font-size="%.2f" '
            'font-weight="700" fill="%s">%s</text>'
            % ((box[0] + box[2]) * 0.5,
               (box[1] + box[3]) * 0.5 + fonts['endpoint'] * 0.35,
               fonts['endpoint'], _rgb_hex(style['line']), _xml(endpoint['text'])))
    for endpoint in (endpoints['start'], endpoints['end']):
        x_value, y_value = endpoint['point']
        parts.append('<circle cx="%.2f" cy="%.2f" r="3.4" fill="%s"/>'
                     % (x_value, y_value, _rgb_hex(style['line'])))
    if title_box is not None:
        title_font = fonts['title']
        box_x, box_y = title_box[0], title_box[1]
        title_width = title_box[2] - title_box[0]
        box_height = title_box[3] - title_box[1]
        parts.append(
            '<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" rx="%.2f" '
            'fill="#FFFFFF" fill-opacity="0.95" stroke="%s" stroke-width="0.7"/>'
            % (box_x, box_y, title_width, box_height, box_height * 0.24,
               _rgb_hex(style['grid'])))
        parts.append(
            '<text x="%.2f" y="%.2f" font-family="Arial, Helvetica, sans-serif" '
            'font-size="%.2f" font-weight="600" fill="%s">%s</text>'
            % (box_x + title_font * 0.35, box_y + box_height * 0.5 + title_font * 0.34,
               title_font, _rgb_hex(style['text']), _xml(title)))
    parts.append('</svg>')
    return '\n'.join(parts) + '\n'


# ----------------------------------------------------------------------------------------------
# PNG renderer (lazy Pillow)
# ----------------------------------------------------------------------------------------------
def _import_pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise TerrainProfileError(
            'output_png requires Pillow (PIL); it is not importable here (%s). Use '
            'output_svg for a dependency-free vector profile, or install Pillow in the '
            'ArcGIS Pro Python environment.' % exc) from exc
    return Image, ImageDraw, ImageFont


def _font_candidates(bold):
    windows = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    names = (('msyhbd.ttc', 'simhei.ttf', 'arialbd.ttf', 'segoeuib.ttf',
              'DejaVuSans-Bold.ttf')
             if bold else
             ('msyh.ttc', 'simhei.ttf', 'arial.ttf', 'segoeui.ttf',
              'DejaVuSans.ttf'))
    directories = (windows, Path('/usr/share/fonts/truetype/dejavu'),
                   Path('/usr/share/fonts/truetype/liberation'),
                   Path('/Library/Fonts'),
                   Path('/System/Library/Fonts/Supplemental'))
    for directory in directories:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                yield candidate


def _load_font(ImageFont, size, bold=False):
    for candidate in _font_candidates(bold):
        try:
            return ImageFont.truetype(str(candidate), int(size))
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=int(size))
    except TypeError:
        return ImageFont.load_default()


def _draw_text(draw, position, text, font, fill, anchor='la', stroke_width=0,
               stroke_fill=None):
    try:
        draw.text(position, text, font=font, fill=fill, anchor=anchor,
                  stroke_width=stroke_width, stroke_fill=stroke_fill)
        return
    except (TypeError, ValueError):
        pass
    try:
        box = draw.textbbox((0, 0), text, font=font)
        width = box[2] - box[0]
        height = box[3] - box[1]
    except Exception:
        width = height = 0
    x_value, y_value = position
    if anchor and 'm' in anchor:
        x_value -= width / 2.0
    elif anchor and 'r' in anchor:
        x_value -= width
    if anchor and 'm' in anchor[1:]:
        y_value -= height / 2.0
    elif anchor and anchor.endswith('a'):
        y_value -= height
    draw.text((x_value, y_value), text, font=font, fill=fill)


def _draw_capsule(draw, box, radius, fill, outline, width):
    rounded = getattr(draw, 'rounded_rectangle', None)
    if callable(rounded):
        rounded(box, radius=radius, fill=fill, outline=outline, width=width)
    else:  # pragma: no cover - Pillow < 8.2 compatibility
        draw.rectangle(box, fill=fill, outline=outline, width=width)


def _draw_dashed_line(draw, start, end, fill, width=1, dash=6, gap=4):
    x1, y1 = start
    x2, y2 = end
    length = math.hypot(x2 - x1, y2 - y1)
    if length <= 0:
        return
    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    position = 0.0
    while position < length:
        segment_end = min(position + dash, length)
        draw.line(
            [(x1 + ux * position, y1 + uy * position),
             (x1 + ux * segment_end, y1 + uy * segment_end)],
            fill=fill, width=width)
        position += dash + gap


def _draw_vertical_text(canvas, Image, ImageDraw, center, text, font, fill,
                        stroke_width=0):
    """Paste 90-degree-rotated text (Pillow has no direct vertical text mode)."""
    try:
        box = font.getbbox(text)
    except Exception:
        box = (0, 0, 1, 1)
    width = max(1, int(box[2] - box[0]))
    height = max(1, int(box[3] - box[1]))
    layer = Image.new('RGBA', (width + 4, height + 4), (0, 0, 0, 0))
    layer_draw = ImageDraw.Draw(layer)
    try:
        layer_draw.text((2 - box[0], 2 - box[1]), text, font=font,
                        fill=tuple(fill) + (255,), stroke_width=stroke_width,
                        stroke_fill=(255, 255, 255, 255))
    except TypeError:
        layer_draw.text((2 - box[0], 2 - box[1]), text, font=font,
                        fill=tuple(fill) + (255,))
    rotated = layer.rotate(90, expand=True)
    x_value = int(round(center[0] - rotated.width / 2.0))
    y_value = int(round(center[1] - rotated.height / 2.0))
    canvas.paste(rotated, (x_value, y_value), rotated)


def render_profile_png(samples, total_length_km, *, width_px=DEFAULT_WIDTH_PX,
                       height_px=DEFAULT_HEIGHT_PX, dpi=DEFAULT_DPI, title=None,
                       start_label='A', end_label="A'", markers=None, palette=None,
                       fill_rgb=None, line_rgb=None, compact=True, font_scale=1.0):
    """Render the profile as 300-DPI-style PNG bytes through lazy Pillow."""
    Image, ImageDraw, ImageFont = _import_pil()
    width_px = _integer(width_px, 'width_px', MIN_WIDTH_PX, 12000)
    height_px = _integer(height_px, 'height_px', MIN_HEIGHT_PX, 8000)
    dpi = _integer(dpi, 'dpi', 72, 2400)
    total_length_km = _finite_number(total_length_km, 'total_length_km')
    if total_length_km <= 0:
        raise TerrainProfileError('total_length_km must be positive')
    distances, elevations = _profile_arrays(samples)
    if abs(float(distances[-1]) - total_length_km) > 1e-6:
        raise TerrainProfileError(
            'samples end at %.6g km but total_length_km is %.6g'
            % (distances[-1], total_length_km))
    if np.count_nonzero(np.isfinite(elevations)) < 2:
        raise TerrainProfileError('at least two finite elevation samples are required')
    style = _build_style(palette, fill_rgb, line_rgb)
    title = None if title is None or not str(title).strip() else str(title).strip()
    start_label = _non_empty_text('A' if start_label is None else start_label, 'start_label')
    end_label = _non_empty_text("A'" if end_label is None else end_label, 'end_label')
    markers = _normalise_markers(markers, total_length_km)
    layout = _build_layout(distances, elevations, total_length_km, width_px, height_px,
                           title, compact=compact, font_scale=font_scale)
    runs = _valid_runs(distances, elevations)
    endpoints = _endpoint_label_boxes(layout, runs, start_label, end_label)
    fonts = layout['fonts']
    scale = SUPERSAMPLE
    canvas_width = width_px * scale
    canvas_height = height_px * scale
    canvas = Image.new('RGB', (canvas_width, canvas_height), style['background'])
    draw = ImageDraw.Draw(canvas)

    top = layout['top'] * scale
    baseline = layout['baseline_y'] * scale
    plot_height = layout['plot_height'] * scale
    plot_left = layout['left'] * scale
    plot_right = (layout['left'] + layout['plot_width']) * scale

    def sx(distance):
        return _map_x(distance, layout) * scale

    def sy(elevation):
        return _map_y(elevation, layout) * scale

    for tick in layout['y_ticks']:
        y_value = sy(tick)
        draw.line([(plot_left, y_value), (plot_right, y_value)],
                  fill=style['grid'], width=max(1, scale))
    gradient = Image.new('RGB', (canvas_width, canvas_height), style['background'])
    gradient_draw = ImageDraw.Draw(gradient)
    for y_value in range(int(top), max(int(top) + 1, int(baseline) + 1)):
        fraction = min(max((y_value - top) / max(plot_height, 1.0), 0.0), 1.0)
        gradient_draw.line([(0, y_value), (canvas_width, y_value)],
                           fill=_gradient_color(style['gradient_stops'], fraction))
    mask = Image.new('L', (canvas_width, canvas_height), 0)
    mask_draw = ImageDraw.Draw(mask)
    for run in runs:
        if len(run) < 2:
            continue
        polygon = [(sx(run[0][0]), baseline)]
        polygon.extend((sx(distance), sy(elevation)) for distance, elevation in run)
        polygon.append((sx(run[-1][0]), baseline))
        mask_draw.polygon(polygon, fill=255)
    canvas.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(canvas)
    for run in runs:
        if len(run) < 2:
            continue
        points = [(sx(distance), sy(elevation)) for distance, elevation in run]
        draw.line(points, fill=style['line'], width=max(2, int(1.9 * scale)),
                  joint='curve')
    for run in runs:
        if len(run) != 1:
            continue
        x_value, y_value = sx(run[0][0]), sy(run[0][1])
        radius = 2.6 * scale
        draw.ellipse([x_value - radius, y_value - radius,
                      x_value + radius, y_value + radius], fill=style['line'])
    draw.line([(plot_left, top), (plot_left, baseline)],
              fill=style['axis'], width=max(1, scale))
    draw.line([(plot_left, baseline), (plot_right, baseline)],
              fill=style['axis'], width=max(1, scale))
    tick_font = _load_font(ImageFont, fonts['tick'] * scale)
    unit_font = _load_font(ImageFont, fonts['unit'] * scale)
    end_font = _load_font(ImageFont, fonts['endpoint'] * scale, bold=True)
    marker_font = _load_font(ImageFont, fonts['marker'] * scale, bold=True)
    title_font = _load_font(ImageFont, fonts['title'] * scale, bold=True)
    tick_length = layout['tick_mark'] * scale
    label_gap = layout['label_gap'] * scale
    for tick in layout['y_ticks']:
        y_value = sy(tick)
        draw.line([(plot_left - tick_length, y_value), (plot_left, y_value)],
                  fill=style['axis'], width=max(1, scale))
        label_y = y_value
        _draw_text(draw, (plot_left - label_gap, label_y),
                   _format_tick(tick, layout['y_step']), tick_font,
                   style['muted'], anchor='rm')
    for tick in layout['x_ticks']:
        x_value = sx(tick)
        draw.line([(x_value, baseline), (x_value, baseline + tick_length)],
                  fill=style['axis'], width=max(1, scale))
        _draw_text(draw, (x_value, baseline + tick_length + 2 * scale),
                   _format_tick(tick, layout['x_step']), tick_font,
                   style['muted'], anchor='ma')
    if compact:
        _draw_text(draw, (plot_right - 4 * scale, baseline - 6 * scale),
                   'Distance (km)', unit_font, style['muted'], anchor='rs',
                   stroke_width=max(1, int(fonts['unit'] * 0.16 * scale)),
                   stroke_fill=style['background'])
        unit_x = fonts['unit'] * 0.75 * scale
    else:
        _draw_text(draw, (plot_right, (height_px - 9.0) * scale), 'Distance (km)',
                   unit_font, style['muted'], anchor='rs')
        unit_x = 16.0 * scale
    _draw_vertical_text(
        canvas, Image, ImageDraw,
        (unit_x, (layout['top'] + layout['plot_height'] * 0.5) * scale),
        'Elevation (m)', unit_font, style['muted'])
    if title and not layout['title_inside']:
        _draw_text(draw, (plot_left, fonts['title'] * 1.05 * scale), title,
                   title_font, style['text'], anchor='ls')
    title_box = _compact_title_box(layout, title, endpoints)
    compact_markers = _compact_marker_layout(layout, markers, title_box, endpoints) if compact else []
    for idx, marker in enumerate(markers):
        x_value = sx(marker['distance_km'])
        elevation = _elevation_at(distances, elevations, marker['distance_km'])
        _draw_dashed_line(draw, (x_value, top), (x_value, baseline),
                          style['marker'], width=max(1, scale),
                          dash=5 * scale, gap=4 * scale)
        if elevation is not None:
            y_value = sy(elevation)
            radius = 3.2 * scale
            draw.ellipse([x_value - radius, y_value - radius,
                          x_value + radius, y_value + radius],
                         fill=style['marker'], outline=style['background'],
                         width=max(1, scale))
        marker_stroke = max(1, int(fonts['marker'] * 0.22 * scale))
        if compact:
            cx, label_y = compact_markers[idx]
            _draw_text(draw, (cx * scale, label_y * scale),
                       marker['label'], marker_font, style['marker'], anchor='ma',
                       stroke_width=marker_stroke, stroke_fill=style['background'])
        else:
            anchor = 'ma'
            if x_value < plot_left + 40 * scale:
                anchor = 'la'
            elif x_value > plot_right - 40 * scale:
                anchor = 'ra'
            _draw_text(draw, (x_value, (layout['top'] - 8) * scale),
                       marker['label'], marker_font, style['marker'], anchor=anchor,
                       stroke_width=marker_stroke, stroke_fill=style['background'])
    for endpoint in (endpoints['start'], endpoints['end']):
        box = [value * scale for value in endpoint['box']]
        width = box[2] - box[0]
        height = box[3] - box[1]
        radius = min(height * 0.48, width * 0.35)
        _draw_capsule(draw, [box[0], box[1], box[2], box[3]], radius,
                      style['background'], style['line'], max(1, int(scale * 0.9)))
        _draw_text(draw, ((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5),
                   endpoint['text'], end_font, style['line'], anchor='mm')
    for endpoint in (endpoints['start'], endpoints['end']):
        x_value, y_value = endpoint['point'][0] * scale, endpoint['point'][1] * scale
        radius = 3.4 * scale
        draw.ellipse([x_value - radius, y_value - radius,
                      x_value + radius, y_value + radius], fill=style['line'])
    if title_box is not None:
        box_x = title_box[0] * scale
        box_y = title_box[1] * scale
        title_width = (title_box[2] - title_box[0]) * scale
        box_height = (title_box[3] - title_box[1]) * scale
        _draw_capsule(
            draw, [box_x, box_y, box_x + title_width, box_y + box_height],
            box_height * 0.24, style['background'], style['grid'], max(1, scale))
        _draw_text(draw, (box_x + fonts['title'] * 0.35 * scale,
                          box_y + box_height * 0.5),
                   title, title_font, style['text'], anchor='lm')
    final = canvas.resize(
        (width_px, height_px),
        getattr(getattr(Image, 'Resampling', Image), 'LANCZOS', 1))
    buffer = io.BytesIO()
    final.save(buffer, format='PNG', dpi=(int(dpi), int(dpi)))
    return buffer.getvalue()


# ----------------------------------------------------------------------------------------------
# File helpers
# ----------------------------------------------------------------------------------------------
def _atomic_write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    try:
        temporary.write_text(text, encoding='utf-8')
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return str(path)


def _atomic_write_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    try:
        temporary.write_bytes(data)
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return str(path)


def _output_path(value, name, suffix):
    text = _non_empty_text(str(value), name)
    path = Path(text).expanduser()
    if path.suffix.lower() != suffix:
        raise TerrainProfileError('%s must end with %s' % (name, suffix))
    return path


# ----------------------------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------------------------
def generate_terrain_profile(
        dem_path=None,
        line_coords=None,
        coords_wgs84=False,
        n_samples=DEFAULT_SAMPLES,
        distances_km=None,
        elevations_m=None,
        output_svg=None,
        output_png=None,
        width_px=DEFAULT_WIDTH_PX,
        height_px=DEFAULT_HEIGHT_PX,
        dpi=DEFAULT_DPI,
        title=None,
        start_label='A',
        end_label="A'",
        markers=None,
        palette=None,
        fill_rgb=None,
        line_rgb=None,
        nodata_value=None,
        compact=True,
        font_scale=1.0):
    """Sample, summarise and render one terrain profile.

    Provide exactly one input mode: ``dem_path`` + ``line_coords``, or
    ``distances_km`` + ``elevations_m``.  Outputs are optional; statistics and
    the sample sequence are always returned.
    """
    has_dem = dem_path is not None or line_coords is not None
    has_arrays = distances_km is not None or elevations_m is not None
    if has_dem and has_arrays:
        raise TerrainProfileError(
            'provide either dem_path/line_coords or distances_km/elevations_m, not both')
    if not has_dem and not has_arrays:
        raise TerrainProfileError(
            'provide dem_path + line_coords, or distances_km + elevations_m')

    width_px = _integer(width_px, 'width_px', MIN_WIDTH_PX, 12000)
    height_px = _integer(height_px, 'height_px', MIN_HEIGHT_PX, 8000)
    dpi = _integer(dpi, 'dpi', 72, 2400)
    if not isinstance(coords_wgs84, bool):
        raise TerrainProfileError('coords_wgs84 must be a boolean')
    if not isinstance(compact, bool):
        raise TerrainProfileError('compact must be a boolean')
    font_scale = _finite_number(font_scale, 'font_scale')
    if font_scale < 0.5 or font_scale > 3.0:
        raise TerrainProfileError('font_scale must be within 0.5..3.0')
    title = None if title is None or not str(title).strip() else str(title).strip()
    start_label = _non_empty_text('A' if start_label is None else start_label, 'start_label')
    end_label = _non_empty_text("A'" if end_label is None else end_label, 'end_label')
    style = _build_style(palette, fill_rgb, line_rgb)
    svg_path = None if output_svg is None else _output_path(output_svg, 'output_svg', '.svg')
    png_path = None if output_png is None else _output_path(output_png, 'output_png', '.png')
    if png_path is not None:
        # Fail fast with the fallback suggestion before computing anything else.
        _import_pil()

    warnings = []
    if has_dem:
        if dem_path is None or line_coords is None:
            raise TerrainProfileError(
                'DEM mode needs both dem_path and line_coords')
        profile = load_dem_profile(
            dem_path, line_coords, n_samples=n_samples,
            coords_wgs84=coords_wgs84, nodata_value=nodata_value)
    else:
        if coords_wgs84:
            raise TerrainProfileError(
                'coords_wgs84 only applies to DEM mode; array mode distances are already in km')
        if distances_km is None or elevations_m is None:
            raise TerrainProfileError(
                'array mode needs both distances_km and elevations_m')
        distances = np.asarray(
            [_finite_number(value, 'distances_km[%d]' % index)
             for index, value in enumerate(distances_km)], dtype=np.float64)
        if distances.size < 2:
            raise TerrainProfileError('distances_km must contain at least two samples')
        if np.any(np.diff(distances) < -1e-9):
            raise TerrainProfileError('distances_km must be non-decreasing')
        elevations = np.asarray(
            [_elevation_value(value, 'elevations_m[%d]' % index)
             for index, value in enumerate(elevations_m)], dtype=np.float64)
        if elevations.size != distances.size:
            raise TerrainProfileError(
                'distances_km and elevations_m must have the same length')
        distances = distances - distances[0]
        if distances[-1] <= 0:
            raise TerrainProfileError('distances_km must span a positive length')
        profile = {
            'x': None,
            'y': None,
            'distances_km': distances,
            'elevations_m': elevations,
            'total_length_km': float(distances[-1]),
            'mode': 'arrays',
            'source': None,
            'crs': None,
            'distance_basis': 'input',
            'warnings': [],
        }
    warnings.extend(profile.get('warnings') or [])

    statistics = terrain_statistics(profile['distances_km'], profile['elevations_m'])
    distances = np.asarray(profile['distances_km'], dtype=np.float64)
    elevations = np.asarray(profile['elevations_m'], dtype=np.float64)
    samples = []
    for index in range(distances.size):
        item = {
            'distance_km': float(distances[index]),
            'elevation_m': (float(elevations[index])
                            if math.isfinite(float(elevations[index])) else None),
        }
        if profile['x'] is not None:
            item['x'] = float(profile['x'][index])
            item['y'] = float(profile['y'][index])
        samples.append(item)

    layout = _build_layout(distances, elevations, statistics['total_length_km'],
                           width_px, height_px, title, compact=compact,
                           font_scale=font_scale)
    endpoints = _endpoint_label_boxes(layout, _valid_runs(distances, elevations),
                                      start_label, end_label)
    chart = {
        'width_px': width_px,
        'height_px': height_px,
        'compact': compact,
        'font_scale': font_scale,
        'title_inside_plot': layout['title_inside'],
        'plot_area_ratio': layout['plot_area_ratio'],
        'margins_px': {
            'left': layout['left'],
            'right': layout['right'],
            'top': layout['top'],
            'bottom': layout['bottom'],
        },
        'plot_px': {
            'width': layout['plot_width'],
            'height': layout['plot_height'],
        },
        'fonts_px': dict(layout['fonts']),
        'endpoint_labels': {
            'start': endpoints['start'],
            'end': endpoints['end'],
        },
        'endpoint_label_safe': endpoints['safe'],
    }

    if svg_path is not None:
        svg_text = render_profile_svg(
            samples, statistics['total_length_km'], width_px=width_px,
            height_px=height_px, title=title, start_label=start_label,
            end_label=end_label, markers=markers, palette=style.copy(),
            line_rgb=None, compact=compact, font_scale=font_scale)
    else:
        svg_text = None
    if png_path is not None:
        png_bytes = render_profile_png(
            samples, statistics['total_length_km'], width_px=width_px,
            height_px=height_px, dpi=dpi, title=title, start_label=start_label,
            end_label=end_label, markers=markers, palette=style.copy(),
            compact=compact, font_scale=font_scale)
    else:
        png_bytes = None

    outputs = {
        'svg': _atomic_write_text(svg_path, svg_text) if svg_path is not None else None,
        'png': _atomic_write_bytes(png_path, png_bytes) if png_path is not None else None,
    }
    result = {
        'engine': 'terrain_profile',
        'version': 1,
        'mode': profile['mode'],
        'source': profile['source'],
        'crs': profile['crs'],
        'distance_basis': profile['distance_basis'],
        'parameters': {
            'n_samples': int(distances.size),
            'width_px': width_px,
            'height_px': height_px,
            'dpi': dpi,
            'compact': compact,
            'font_scale': font_scale,
            'start_label': start_label,
            'end_label': end_label,
            'palette': (palette if isinstance(palette, str) else
                        'academic_teal' if palette is None else 'custom'),
            'output_svg': str(svg_path) if svg_path is not None else None,
            'output_png': str(png_path) if png_path is not None else None,
        },
        'outputs': outputs,
        'chart': chart,
        'warnings': [],
        'markers': _normalise_markers(markers, statistics['total_length_km']),
        'samples': samples,
    }
    result.update(statistics)
    result['warnings'] = list(dict.fromkeys(warnings))
    return result


# ----------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------
def main(argv=None):
    """Batch CLI: read a JSON request and print the profile summary as JSON."""
    parser = argparse.ArgumentParser(
        description='Terrain (A-A\') elevation profile sampling and rendering (T23).')
    parser.add_argument('request', nargs='?', default='-',
                        help='JSON request file ("-" reads stdin)')
    parser.add_argument('--output-svg', help='Write the vector profile here')
    parser.add_argument('--output-png', help='Write the 300-DPI PNG profile here')
    parser.add_argument('--n-samples', type=int, default=None)
    parser.add_argument('--width-px', type=int, default=None)
    parser.add_argument('--height-px', type=int, default=None)
    parser.add_argument('--dpi', type=int, default=None)
    parser.add_argument('--title')
    parser.add_argument('--palette')
    parser.add_argument('--font-scale', type=float, default=None,
                        help='Multiply the publication-grade base font sizes')
    parser.add_argument('--compact-profile', dest='compact_profile', action='store_true',
                        default=None, help='Use tight card margins (default)')
    parser.add_argument('--no-compact-profile', dest='compact_profile',
                        action='store_false', default=None,
                        help='Use generous poster margins')
    parser.add_argument('--compact', action='store_true', help='Compact JSON output')
    args = parser.parse_args(argv)

    if args.request == '-':
        payload = json.load(sys.stdin)
    else:
        payload = json.loads(Path(args.request).read_text(encoding='utf-8'))
    if not isinstance(payload, dict):
        raise TerrainProfileError('the request must be a JSON object')
    options = dict(payload)

    def choose(flag_value, key, fallback):
        if flag_value is not None:
            return flag_value
        value = options.get(key)
        return fallback if value is None else value

    result = generate_terrain_profile(
        dem_path=options.get('dem_path'),
        line_coords=options.get('line_coords'),
        coords_wgs84=bool(options.get('coords_wgs84', False)),
        n_samples=choose(args.n_samples, 'n_samples', DEFAULT_SAMPLES),
        distances_km=options.get('distances_km'),
        elevations_m=options.get('elevations_m'),
        output_svg=choose(args.output_svg, 'output_svg', None),
        output_png=choose(args.output_png, 'output_png', None),
        width_px=choose(args.width_px, 'width_px', DEFAULT_WIDTH_PX),
        height_px=choose(args.height_px, 'height_px', DEFAULT_HEIGHT_PX),
        dpi=choose(args.dpi, 'dpi', DEFAULT_DPI),
        title=choose(args.title, 'title', None),
        start_label=options.get('start_label', 'A'),
        end_label=options.get('end_label', "A'"),
        markers=options.get('markers'),
        palette=choose(args.palette, 'palette', None),
        fill_rgb=options.get('fill_rgb'),
        line_rgb=options.get('line_rgb'),
        nodata_value=options.get('nodata_value'),
        compact=choose(args.compact_profile, 'compact', True),
        font_scale=choose(args.font_scale, 'font_scale', 1.0),
    )
    text = json.dumps(result, ensure_ascii=False, default=str,
                      indent=None if args.compact else 2)
    print(text)
    return 0


TERRAIN_PROFILE_TOOL_SCHEMA = {
    'name': 'generate_terrain_profile',
    'description': (
        'Sample a terrain A-A\' elevation profile and return complete statistics '
        '(total_length_km, min/max/mean elevation, relief, cumulative ascent/descent, valid '
        'sample count) plus the sample sequence. Two input modes: (a) DEM GeoTIFF mode with '
        'dem_path + line_coords [[x, y], ...] in the DEM CRS (set coords_wgs84=true for WGS84 '
        'lon/lat vertices, lazily reprojected with osgeo.osr), resampled at n_samples '
        'equidistant points and read with NumPy bilinear interpolation that handles NoData; '
        '(b) fully offline array mode with distances_km + elevations_m (no GDAL needed). '
        'Renders a publication-style profile to output_svg (dependency-free SVG vector, '
        'works everywhere) and/or output_png (lazy Pillow, 300-DPI-style, default 1400x460): '
        'publication-grade 8-10 pt tick/marker/title typography at a 120-150 mm card width, '
        'compact=True tight margins (80%+ plot area), font_scale for further print-size tuning, '
        'round white A/A\' endpoint capsules that never collide with steep terrain, soft '
        'low-saturation fill, dark terrain outline, integer tick axes, optional landmark '
        'markers [{distance_km, label}], and palette/fill_rgb/line_rgb colour control. Use '
        'palette="hypsometric" (or "nature_hypsometric") for a DEM-aligned valley-to-ridge '
        'hypsometric ramp, then insert the PNG with pro_add_layout_picture and self-check with '
        'pro_live_export(return_preview=true).'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'dem_path': {
                'type': 'string',
                'description': 'DEM GeoTIFF sampled through lazy osgeo.gdal (windowed read).',
            },
            'line_coords': {
                'type': 'array',
                'minItems': 2,
                'description': 'Profile polyline vertices in the DEM CRS (or WGS84 lon/lat).',
                'items': {
                    'type': 'array',
                    'minItems': 2,
                    'maxItems': 2,
                    'items': {'type': 'number'},
                },
            },
            'coords_wgs84': {
                'type': 'boolean', 'default': False,
                'description': 'Interpret line_coords as WGS84 lon/lat and reproject to the DEM CRS.',
            },
            'n_samples': {
                'type': 'integer', 'minimum': 2, 'maximum': MAX_SAMPLES, 'default': 200,
                'description': 'Equidistant samples along the polyline (DEM mode).',
            },
            'distances_km': {
                'type': 'array', 'minItems': 2, 'items': {'type': 'number'},
                'description': 'Offline mode cumulative distances in km.',
            },
            'elevations_m': {
                'type': 'array', 'minItems': 2, 'items': {'type': 'number'},
                'description': 'Offline mode elevations in m (NaN/None samples are skipped).',
            },
            'output_svg': {
                'type': 'string',
                'description': 'Write a dependency-free publication SVG profile here.',
            },
            'output_png': {
                'type': 'string',
                'description': 'Write a 300-DPI-style PNG profile here (needs Pillow).',
            },
            'width_px': {'type': 'integer', 'minimum': MIN_WIDTH_PX, 'default': 1400},
            'height_px': {'type': 'integer', 'minimum': MIN_HEIGHT_PX, 'default': 460},
            'dpi': {'type': 'integer', 'minimum': 72, 'maximum': 2400, 'default': 300},
            'compact': {
                'type': 'boolean', 'default': True,
                'description': 'Tight card margins so the plot fills 80%+ of the image.',
            },
            'font_scale': {
                'type': 'number', 'minimum': 0.5, 'maximum': 3.0, 'default': 1.0,
                'description': 'Multiplier for the publication-grade base font sizes.',
            },
            'title': {'type': 'string', 'description': 'Optional profile title.'},
            'start_label': {'type': 'string', 'default': 'A'},
            'end_label': {'type': 'string', 'default': "A'"},
            'markers': {
                'type': 'array',
                'description': 'Landmark vertical rules, e.g. [{"distance_km": 12.5, "label": "Yellow River"}].',
                'items': {
                    'type': 'object',
                    'properties': {
                        'distance_km': {'type': 'number'},
                        'label': {'type': 'string', 'minLength': 1},
                    },
                    'required': ['distance_km', 'label'],
                    'additionalProperties': False,
                },
            },
            'palette': {
                'type': 'string', 'enum': sorted(PALETTES),
                'description': ('Built-in low-saturation palette (default academic_teal); '
                                'hypsometric / nature_hypsometric give a valley-to-ridge DEM ramp.'),
            },
            'fill_rgb': {
                'type': 'array', 'minItems': 3, 'maxItems': 3,
                'items': {'type': 'integer', 'minimum': 0, 'maximum': 255},
                'description': 'Explicit terrain fill [r, g, b].',
            },
            'line_rgb': {
                'type': 'array', 'minItems': 3, 'maxItems': 3,
                'items': {'type': 'integer', 'minimum': 0, 'maximum': 255},
                'description': 'Explicit terrain outline [r, g, b].',
            },
            'nodata_value': {
                'type': 'number',
                'description': 'Optional DEM NoData override (defaults to the band value).',
            },
        },
        'oneOf': [
            {'required': ['dem_path', 'line_coords']},
            {'required': ['distances_km', 'elevations_m']},
        ],
        'required': [],
        'additionalProperties': False,
    },
}


if __name__ == '__main__':
    raise SystemExit(main())
