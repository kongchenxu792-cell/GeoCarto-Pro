"""Long time-series spatiotemporal evolution analysis engine (T21).

This module is the quantitative core behind the seventeenth MCP tool
``analyze_spatiotemporal_evolution``.  It turns a chronological set of
observations -- either multi-period rasters (GHSL / CLCD / WorldPop Albers
GeoTIFFs, ...) or multi-period point/weight samples -- into publication-ready
evolution metrics:

* per-period totals, occupied area, coverage and expansion ratios;
* weighted centroids and a migration track with distances and north-clockwise
  azimuths;
* 1-sigma standard deviational ellipses (weighted 2x2 covariance
  eigendecomposition) with closed 72-vertex rings;
* optional 2-D Gaussian kernel density grids built from a purely NumPy
  separable 1-D convolution (no SciPy);
* optional Shapefile / GeoTIFF / JSON exports when ``output_dir`` is given.

Only the Python standard library and ``numpy`` are imported at module level.
``osgeo.gdal`` / ``osgeo.ogr`` / ``osgeo.osr`` are imported lazily inside the
raster, vector and export helpers, so point/weight mode runs -- and is tested
-- with no GDAL at all.  SciPy, Shapely, pyproj, scikit-learn and GeoPandas are
never used: every computation is plain NumPy linear algebra.

Coordinate convention
---------------------
Distances and areas assume a projected CRS in metres (the ArcGIS Pro academic
standard, e.g. China Albers or a UTM zone).  When the input looks geographic
(pixel size below one degree, or a geographic OGR SRS) a warning is emitted and
the raw degree units are still reported, never silently reprojected.  Migration
azimuths are clockwise from north on 0-360; the SDE major-axis azimuth is
reported on 0-180 because an ellipse axis has no direction.

Raster snapshots are read fully into memory (first band); clip continental or
global products to the study area before calling the engine.  Point/weight and
in-memory vector mode stay entirely offline and need no GDAL at all.

Input modes
-----------
Raster snapshots::

    snapshots=[{"year": 1975, "raster_path": "ghsl_1975.tif"},
               {"year": 2025, "raster_path": "ghsl_2025.tif"}]

Point/weight snapshots (fully GDAL-free)::

    snapshots=[{"year": 1975, "points": [[x, y], [x, y, weight], ...]},
               {"year": 2025, "points": [[x, y, weight], ...]}]

Vector snapshots (lazy ``osgeo.ogr``)::

    snapshots=[{"year": 1975, "vector_path": "settlements_1975.shp",
                "weight_field": "POP"}]

Only positive values / weights carry mass.  ``min_value`` raises that threshold
(inclusive, applied to the raw raster value or point weight before
``unit_scale``); ``unit_scale`` then multiplies the retained raster values /
point weights.  Coverage is occupied area divided by the full snapshot extent:
valid pixel share for rasters, convex-hull area over bounding-box area for
point sets.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import numpy as np

__all__ = [
    'DEFAULT_ELLIPSE_VERTICES', 'DEFAULT_KDE_GRID_SIZE', 'SPATIAL_EVOLUTION_TOOL_SCHEMA',
    'SpatialEvolutionError', 'analyze_spatiotemporal_evolution', 'gaussian_kde_grid',
    'migration_azimuth', 'sde_ellipse_ring', 'weighted_centroid',
]

DEFAULT_ELLIPSE_VERTICES = 72
DEFAULT_KDE_GRID_SIZE = 128
MAX_KDE_GRID_SIZE = 4096
MAX_ELLIPSE_VERTICES = 720
MAX_EMBEDDED_KDE_CELLS = 2_000_000
KDE_SIGMA_TRUNCATION = 3.0
KM_PER_M = 1.0 / 1000.0


class SpatialEvolutionError(ValueError):
    """Invalid snapshot input, unsupported geometry or a missing GDAL/Pillow backend."""


# ----------------------------------------------------------------------------------------------
# Small validation helpers
# ----------------------------------------------------------------------------------------------
def _finite_number(value, name):
    if isinstance(value, bool) or not isinstance(
            value, (int, float, np.integer, np.floating)):
        raise SpatialEvolutionError('%s must be a finite number, got %r' % (name, value))
    number = float(value)
    if not math.isfinite(number):
        raise SpatialEvolutionError('%s must be a finite number, got %r' % (name, value))
    return number


def _integer(value, name, minimum=None, maximum=None):
    if isinstance(value, bool):
        raise SpatialEvolutionError('%s must be an integer, got %r' % (name, value))
    if isinstance(value, (int, np.integer)):
        number = int(value)
    elif isinstance(value, (float, np.floating)) and float(value).is_integer():
        number = int(value)
    else:
        raise SpatialEvolutionError('%s must be an integer, got %r' % (name, value))
    if minimum is not None and number < minimum:
        raise SpatialEvolutionError('%s must be >= %d' % (name, minimum))
    if maximum is not None and number > maximum:
        raise SpatialEvolutionError('%s must be <= %d' % (name, maximum))
    return number


def _non_empty_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise SpatialEvolutionError('%s must be a non-empty string' % name)
    return value.strip()


def _point_samples(points, name):
    """Normalise [[x, y], [x, y, w]] / {"x":..,"y":..,"weight":..} into arrays."""
    if not isinstance(points, (list, tuple)) or not points:
        raise SpatialEvolutionError('%s must be a non-empty array of points' % name)
    xs, ys, weights = [], [], []
    for index, item in enumerate(points):
        if isinstance(item, dict):
            if 'x' not in item or 'y' not in item:
                raise SpatialEvolutionError(
                    '%s[%d] must provide x and y' % (name, index))
            x_value, y_value = item['x'], item['y']
            weight_value = item.get('weight', 1.0)
        elif isinstance(item, (list, tuple)):
            if len(item) not in (2, 3):
                raise SpatialEvolutionError(
                    '%s[%d] must be [x, y] or [x, y, weight]' % (name, index))
            x_value, y_value = item[0], item[1]
            weight_value = item[2] if len(item) == 3 else 1.0
        else:
            raise SpatialEvolutionError(
                '%s[%d] must be a coordinate pair or a mapping' % (name, index))
        x_value = _finite_number(x_value, '%s[%d].x' % (name, index))
        y_value = _finite_number(y_value, '%s[%d].y' % (name, index))
        weight_value = _finite_number(weight_value, '%s[%d].weight' % (name, index))
        if weight_value < 0:
            raise SpatialEvolutionError(
                '%s[%d].weight must be non-negative' % (name, index))
        xs.append(x_value)
        ys.append(y_value)
        weights.append(weight_value)
    return (np.asarray(xs, dtype=np.float64),
            np.asarray(ys, dtype=np.float64),
            np.asarray(weights, dtype=np.float64))


def _normalise_snapshots(snapshots, default_weight_field=None):
    if not isinstance(snapshots, (list, tuple)) or not snapshots:
        raise SpatialEvolutionError('snapshots must be a non-empty array')
    normalised = []
    for index, item in enumerate(snapshots):
        label = 'snapshots[%d]' % index
        if not isinstance(item, dict):
            raise SpatialEvolutionError('%s must be an object' % label)
        if 'year' not in item:
            raise SpatialEvolutionError('%s is missing required field: year' % label)
        year = _integer(item['year'], '%s.year' % label)
        kinds = [key for key in ('raster_path', 'points', 'vector_path')
                 if item.get(key) is not None]
        if len(kinds) != 1:
            raise SpatialEvolutionError(
                '%s must provide exactly one of raster_path, points or vector_path' % label)
        kind = kinds[0]
        record = {
            'year': year,
            'kind': kind,
            'raster_path': None,
            'vector_path': None,
            'points': None,
            'weight_field': item.get('weight_field') or default_weight_field,
        }
        if kind in ('raster_path', 'vector_path'):
            text = _non_empty_text(item[kind], '%s.%s' % (label, kind))
            path = Path(text).expanduser()
            if not path.is_file():
                raise SpatialEvolutionError('%s.%s does not exist: %s'
                                            % (label, kind, path))
            record[kind] = path
        else:
            record['points'] = _point_samples(item['points'], '%s.points' % label)
        if record['weight_field'] is not None:
            record['weight_field'] = _non_empty_text(
                record['weight_field'], '%s.weight_field' % label)
        normalised.append(record)

    normalised.sort(key=lambda entry: entry['year'])
    for previous, current in zip(normalised, normalised[1:]):
        if previous['year'] == current['year']:
            raise SpatialEvolutionError(
                'duplicate snapshot year %d; each period must be unique'
                % current['year'])
    return normalised


# ----------------------------------------------------------------------------------------------
# Lazy GDAL / OGR backends
# ----------------------------------------------------------------------------------------------
def _import_gdal():
    try:
        from osgeo import gdal
    except ImportError as exc:
        raise SpatialEvolutionError(
            'raster snapshots and KDE GeoTIFF export need osgeo.gdal (the ArcGIS Pro Python '
            'ships GDAL); it is not importable here (%s). Use in-memory "points" snapshots '
            'for a fully GDAL-free analysis.' % exc) from exc
    if gdal is None:
        raise SpatialEvolutionError('osgeo.gdal imported as None; the GDAL bindings are broken')
    # Match GDAL's historical default explicitly so the FutureWarning never pollutes MCP output.
    if hasattr(gdal, 'DontUseExceptions'):
        try:
            gdal.DontUseExceptions()
        except Exception:
            pass
    return gdal


def _import_ogr_osr():
    try:
        from osgeo import ogr, osr
    except ImportError as exc:
        raise SpatialEvolutionError(
            'vector snapshots and Shapefile export need osgeo.ogr/osr (the ArcGIS Pro Python '
            'ships GDAL); it is not importable here (%s)' % exc) from exc
    if ogr is None or osr is None:
        raise SpatialEvolutionError('osgeo.ogr/osr imported as None; the GDAL bindings are broken')
    return ogr, osr


def _make_srs(osr, definition):
    srs = osr.SpatialReference()
    try:
        if srs.SetFromUserInput(str(definition)) != 0:
            raise RuntimeError('SetFromUserInput returned an error')
    except Exception as exc:
        raise SpatialEvolutionError('cannot build CRS %r: %s' % (definition, exc)) from exc
    if hasattr(osr, 'OAMS_TRADITIONAL_GIS_ORDER'):
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


# ----------------------------------------------------------------------------------------------
# Weighted moments / centroids / SDE
# ----------------------------------------------------------------------------------------------
def weighted_centroid(xs, ys, weights=None):
    """Return ``(x, y)`` for a weighted point set, or ``None`` when it carries no mass."""
    xs = np.asarray(xs, dtype=np.float64).ravel()
    ys = np.asarray(ys, dtype=np.float64).ravel()
    if xs.size == 0 or xs.shape != ys.shape:
        raise SpatialEvolutionError('xs and ys must be non-empty arrays of equal length')
    if weights is None:
        ws = np.ones_like(xs)
    else:
        ws = np.asarray(weights, dtype=np.float64).ravel()
        if ws.shape != xs.shape:
            raise SpatialEvolutionError('weights must match xs/ys length')
    total = float(ws.sum())
    if total <= 0:
        return None
    return (float((xs * ws).sum() / total), float((ys * ws).sum() / total))


def migration_azimuth(dx, dy):
    """Clockwise-from-north azimuth (0-360) of a due-north-referenced displacement."""
    dx = _finite_number(dx, 'dx')
    dy = _finite_number(dy, 'dy')
    if dx == 0.0 and dy == 0.0:
        return 0.0
    return float(math.degrees(math.atan2(dx, dy)) % 360.0)


def _moments_from_samples(xs, ys, ws):
    xs = np.asarray(xs, dtype=np.float64).ravel()
    ys = np.asarray(ys, dtype=np.float64).ravel()
    ws = np.asarray(ws, dtype=np.float64).ravel()
    if not (xs.shape == ys.shape == ws.shape):
        raise SpatialEvolutionError('xs, ys and weights must have equal length')
    total = float(ws.sum())
    if total <= 0:
        return None
    mean_x = float((xs * ws).sum() / total)
    mean_y = float((ys * ws).sum() / total)
    dx = xs - mean_x
    dy = ys - mean_y
    cxx = float((ws * dx * dx).sum() / total)
    cyy = float((ws * dy * dy).sum() / total)
    cxy = float((ws * dx * dy).sum() / total)
    return {
        'count': int(ws.size),
        'total_weight': total,
        'mean_x': mean_x,
        'mean_y': mean_y,
        'cxx': max(cxx, 0.0),
        'cyy': max(cyy, 0.0),
        'cxy': cxy,
    }


def _moments_from_raster(weights, geotransform):
    """Weighted centroid + covariance of a raster without materialising a coordinate mesh.

    The cell-centre coordinates are affine in the (column, row) indices::

        x = gt[0] + (col + 0.5) * gt[1] + (row + 0.5) * gt[2]
        y = gt[3] + (col + 0.5) * gt[4] + (row + 0.5) * gt[5]

    so the first and second weighted sums are expressed with nine scalar
    reductions, which keeps even a large raster to a single copy of its values.
    """
    weights = np.asarray(weights, dtype=np.float64)
    if weights.ndim != 2:
        raise SpatialEvolutionError('raster weights must be a 2-D array')
    if weights.size == 0:
        return None
    total = float(weights.sum())
    if total <= 0:
        return None
    rows, cols = weights.shape
    col_centres = np.arange(cols, dtype=np.float64) + 0.5
    row_centres = np.arange(rows, dtype=np.float64) + 0.5
    col_weight = weights.sum(axis=0)
    row_weight = weights.sum(axis=1)
    sum_c = float(col_weight @ col_centres)
    sum_r = float(row_weight @ row_centres)
    sum_cc = float(col_weight @ (col_centres * col_centres))
    sum_rr = float(row_weight @ (row_centres * row_centres))
    sum_rc = float(col_centres @ (weights.T @ row_centres))

    gt = [float(value) for value in geotransform]
    x0, ax, bx = gt[0], gt[1], gt[2]
    y0, ay, by = gt[3], gt[4], gt[5]
    sum_x = x0 * total + ax * sum_c + bx * sum_r
    sum_y = y0 * total + ay * sum_c + by * sum_r
    sum_xx = (x0 * x0 * total + 2.0 * x0 * (ax * sum_c + bx * sum_r)
              + ax * ax * sum_cc + bx * bx * sum_rr + 2.0 * ax * bx * sum_rc)
    sum_yy = (y0 * y0 * total + 2.0 * y0 * (ay * sum_c + by * sum_r)
              + ay * ay * sum_cc + by * by * sum_rr + 2.0 * ay * by * sum_rc)
    sum_xy = (x0 * y0 * total + x0 * (ay * sum_c + by * sum_r)
              + y0 * (ax * sum_c + bx * sum_r)
              + ax * ay * sum_cc + bx * by * sum_rr
              + (ax * by + bx * ay) * sum_rc)

    mean_x = sum_x / total
    mean_y = sum_y / total
    cxx = max(sum_xx / total - mean_x * mean_x, 0.0)
    cyy = max(sum_yy / total - mean_y * mean_y, 0.0)
    cxy = sum_xy / total - mean_x * mean_y
    return {
        'count': int(np.count_nonzero(weights)),
        'total_weight': total,
        'mean_x': mean_x,
        'mean_y': mean_y,
        'cxx': cxx,
        'cyy': cyy,
        'cxy': cxy,
    }


def _convex_hull_area(xs, ys):
    """Area of the convex hull of a point set (0 for fewer than three points)."""
    xs = np.asarray(xs, dtype=np.float64).ravel()
    ys = np.asarray(ys, dtype=np.float64).ravel()
    points = sorted(set(zip(xs.tolist(), ys.tolist())))
    if len(points) < 3:
        return 0.0

    def cross(origin, first, second):
        return ((first[0] - origin[0]) * (second[1] - origin[1])
                - (first[1] - origin[1]) * (second[0] - origin[0]))

    lower = []
    for point in points:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    upper = []
    for point in reversed(points):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    hull = lower[:-1] + upper[:-1]
    if len(hull) < 3:
        return 0.0
    area = 0.0
    for index, (x1, y1) in enumerate(hull):
        x2, y2 = hull[(index + 1) % len(hull)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _sde_from_moments(moments, vertex_count):
    cxx, cyy, cxy = moments['cxx'], moments['cyy'], moments['cxy']
    # Eigen-decomposition of the symmetric 2x2 weighted covariance matrix.
    covariance = np.array([[cxx, cxy], [cxy, cyy]], dtype=np.float64)
    eigenvalues, eigenvectors = np.linalg.eigh(covariance)
    major_index = int(np.argmax(eigenvalues))
    lambda_major = max(float(eigenvalues[major_index]), 0.0)
    lambda_minor = max(float(eigenvalues[1 - major_index]), 0.0)
    semi_major = math.sqrt(lambda_major)
    semi_minor = math.sqrt(lambda_minor)
    flattening = 0.0 if semi_major <= 0 else 1.0 - semi_minor / semi_major
    # Eigenvector of the major axis, measured counter-clockwise from +x (east).
    vector_x = float(eigenvectors[0, major_index])
    vector_y = float(eigenvectors[1, major_index])
    angle_from_east = math.atan2(vector_y, vector_x)
    azimuth = (90.0 - math.degrees(angle_from_east)) % 180.0
    ring = sde_ellipse_ring(moments['mean_x'], moments['mean_y'],
                            semi_major, semi_minor, azimuth, vertex_count)
    return {
        'center': {'x': moments['mean_x'], 'y': moments['mean_y']},
        'semi_major_m': semi_major,
        'semi_minor_m': semi_minor,
        'semi_major_km': semi_major * KM_PER_M,
        'semi_minor_km': semi_minor * KM_PER_M,
        'azimuth_deg': azimuth,
        'rotation_deg_from_east_ccw': math.degrees(angle_from_east),
        'flattening': flattening,
        'covariance': {'xx': cxx, 'yy': cyy, 'xy': cxy},
        'vertex_count': int(vertex_count),
        'ring': ring,
    }


def sde_ellipse_ring(center_x, center_y, semi_major, semi_minor, azimuth_deg,
                     vertex_count=DEFAULT_ELLIPSE_VERTICES):
    """Return a closed 1-sigma ellipse ring as ``[[x, y], ...]``.

    ``vertex_count`` distinct vertices are generated and the first vertex is
    repeated at the end, so a 72-vertex ellipse yields 73 coordinate pairs.
    """
    center_x = _finite_number(center_x, 'center_x')
    center_y = _finite_number(center_y, 'center_y')
    semi_major = _finite_number(semi_major, 'semi_major')
    semi_minor = _finite_number(semi_minor, 'semi_minor')
    if semi_major < 0 or semi_minor < 0:
        raise SpatialEvolutionError('SDE semi-axes must be non-negative')
    azimuth_deg = _finite_number(azimuth_deg, 'azimuth_deg')
    vertex_count = _integer(vertex_count, 'vertex_count', 4, MAX_ELLIPSE_VERTICES)
    angle_from_east = math.radians(90.0 - azimuth_deg)
    cos_angle = math.cos(angle_from_east)
    sin_angle = math.sin(angle_from_east)
    angles = np.linspace(0.0, 2.0 * math.pi, vertex_count + 1)
    major = semi_major * np.cos(angles)
    minor = semi_minor * np.sin(angles)
    xs = center_x + major * cos_angle - minor * sin_angle
    ys = center_y + major * sin_angle + minor * cos_angle
    ring = [[float(x), float(y)] for x, y in zip(xs, ys)]
    ring[-1] = list(ring[0])
    return ring


# ----------------------------------------------------------------------------------------------
# Snapshot analysis (raster / in-memory points / OGR vectors)
# ----------------------------------------------------------------------------------------------
def _raster_bbox(geotransform, rows, cols):
    gt = [float(value) for value in geotransform]
    corners = []
    for col, row in ((0, 0), (cols, 0), (0, rows), (cols, rows)):
        corners.append(gt[0] + col * gt[1] + row * gt[2])
        corners.append(gt[3] + col * gt[4] + row * gt[5])
    xs = corners[0::2]
    ys = corners[1::2]
    return [min(xs), min(ys), max(xs), max(ys)]


def _raster_cell_area(geotransform):
    gt = [float(value) for value in geotransform]
    return abs(gt[1] * gt[5] - gt[2] * gt[4])


def _analyze_raster_snapshot(snapshot, min_value, unit_scale, warnings):
    gdal = _import_gdal()
    path = snapshot['raster_path']
    dataset = gdal.Open(str(path))
    if dataset is None:
        raise SpatialEvolutionError('GDAL cannot open raster snapshot %s' % path)
    try:
        band = dataset.GetRasterBand(1)
        if band is None:
            raise SpatialEvolutionError('raster snapshot %s has no first band' % path)
        values = band.ReadAsArray()
        if values is None:
            raise SpatialEvolutionError('cannot read the first band of %s' % path)
        nodata = band.GetNoDataValue()
        try:
            geotransform = dataset.GetGeoTransform(can_return_null=True)
        except TypeError:  # GDAL < 3.2 has no can_return_null keyword
            geotransform = dataset.GetGeoTransform()
        spatial_ref = dataset.GetSpatialRef()
        srs_wkt = spatial_ref.ExportToWkt() if spatial_ref is not None else None
        rows, cols = int(dataset.RasterYSize), int(dataset.RasterXSize)
    finally:
        dataset = None

    if geotransform is None or tuple(float(v) for v in geotransform) == (0, 1, 0, 0, 0, 1):
        raise SpatialEvolutionError(
            'raster snapshot %s has no usable geotransform; weighted centroids need real '
            'cell coordinates' % path)

    array = np.asarray(values, dtype=np.float64)
    mask = np.isfinite(array)
    if nodata is not None and math.isfinite(float(nodata)):
        mask &= array != float(nodata)
    mask &= array > 0.0
    if min_value is not None:
        mask &= array >= min_value
    weights = np.where(mask, array * unit_scale, 0.0)

    gt = tuple(float(value) for value in geotransform)
    cell_area = _raster_cell_area(gt)
    if max(abs(gt[1]), abs(gt[5])) < 1.0:
        warnings.append(
            'raster snapshot %s looks geographic (pixel size below one degree); distances and '
            'areas are reported in degree units, not metres' % path.name)
    total_pixels = rows * cols
    valid_pixels = int(np.count_nonzero(weights))
    total_value = float(weights.sum())
    total_area = cell_area * valid_pixels
    moments = _moments_from_raster(weights, gt) if total_value > 0 else None
    centroid = None
    if moments is not None:
        centroid = {'x': moments['mean_x'], 'y': moments['mean_y']}
    return {
        'year': snapshot['year'],
        'mode': 'raster',
        'source': str(path),
        'weight_field': None,
        'observation_count': valid_pixels,
        'point_count': None,
        'valid_pixels': valid_pixels,
        'total_pixels': total_pixels,
        'pixel_area_m2': cell_area,
        'bbox_area_km2': total_pixels * cell_area * 1e-6,
        'total_value': total_value,
        'total_area_km2': total_area * 1e-6,
        'coverage_ratio': (valid_pixels / total_pixels) if total_pixels else 0.0,
        'centroid': centroid,
        '_moments': moments,
        '_raster': (weights, gt),
        '_srs_wkt': srs_wkt,
    }


def _analyze_point_snapshot(snapshot, min_value, unit_scale, weight_field, warnings):
    xs, ys, ws = snapshot['points']
    point_count = int(xs.size)
    keep = ws > 0.0
    if min_value is not None:
        keep &= ws >= min_value
    xs = xs[keep]
    ys = ys[keep]
    ws = ws[keep] * unit_scale
    total_value = float(ws.sum())
    moments = _moments_from_samples(xs, ys, ws) if total_value > 0 else None
    centroid = None
    if moments is not None:
        centroid = {'x': moments['mean_x'], 'y': moments['mean_y']}
    area_m2 = _convex_hull_area(xs, ys) if xs.size >= 3 else 0.0
    bbox_area = 0.0
    if xs.size >= 2:
        bbox_area = ((float(xs.max()) - float(xs.min()))
                     * (float(ys.max()) - float(ys.min())))
    return {
        'year': snapshot['year'],
        'mode': 'points',
        'source': None,
        'weight_field': weight_field,
        'observation_count': int(xs.size),
        'point_count': point_count,
        'valid_pixels': None,
        'total_pixels': None,
        'pixel_area_m2': None,
        'bbox_area_km2': bbox_area * 1e-6,
        'total_value': total_value,
        'total_area_km2': area_m2 * 1e-6,
        'coverage_ratio': (area_m2 / bbox_area) if bbox_area > 0 else 0.0,
        'centroid': centroid,
        '_moments': moments,
        '_samples': (xs, ys, ws),
        '_srs_wkt': None,
    }


def _vector_features(path, weight_field):
    ogr, osr = _import_ogr_osr()
    dataset = ogr.Open(str(path), 0)
    if dataset is None:
        raise SpatialEvolutionError('OGR cannot open vector snapshot %s' % path)
    try:
        layer = dataset.GetLayer(0)
        if layer is None:
            raise SpatialEvolutionError('vector snapshot %s has no layer' % path)
        definition = layer.GetLayerDefn()
        field_index = -1
        if weight_field is not None:
            field_index = definition.GetFieldIndex(weight_field)
            if field_index < 0:
                available = [definition.GetFieldDefn(index).GetName()
                             for index in range(definition.GetFieldCount())]
                raise SpatialEvolutionError(
                    'weight_field %r is not a field of %s (available: %s)'
                    % (weight_field, path.name, ', '.join(available) or 'none'))
        spatial_ref = layer.GetSpatialRef()
        srs_wkt = spatial_ref.ExportToWkt() if spatial_ref is not None else None
        if spatial_ref is not None and spatial_ref.IsGeographic():
            warn = ('vector snapshot %s uses a geographic CRS; distances and areas are in '
                    'degree units, not metres' % path.name)
        else:
            warn = None
        xs, ys, ws = [], [], []
        non_point = 0
        for feature in layer:
            geometry = feature.GetGeometryRef()
            if geometry is None:
                continue
            points = []
            geometry_name = geometry.GetGeometryName().upper()
            if geometry_name == 'POINT':
                points.append((geometry.GetX(), geometry.GetY()))
            elif geometry_name == 'MULTIPOINT':
                for index in range(geometry.GetGeometryCount()):
                    child = geometry.GetGeometryRef(index)
                    if child is not None:
                        points.append((child.GetX(), child.GetY()))
            else:
                centroid = geometry.Centroid()
                if centroid is not None:
                    points.append((centroid.GetX(), centroid.GetY()))
                    non_point += 1
            weight = 1.0
            if field_index >= 0:
                value = feature.GetField(field_index)
                if value is None:
                    continue
                try:
                    weight = float(value)
                except (TypeError, ValueError) as exc:
                    raise SpatialEvolutionError(
                        'weight_field %r has a non-numeric value %r in %s'
                        % (weight_field, value, path.name)) from exc
            for x_value, y_value in points:
                xs.append(float(x_value))
                ys.append(float(y_value))
                ws.append(weight)
    finally:
        dataset = None
    if non_point:
        warnings.append(
            'vector snapshot %s contains %d non-point feature(s); their centroids were used'
            % (path.name, non_point))
    return (np.asarray(xs, dtype=np.float64),
            np.asarray(ys, dtype=np.float64),
            np.asarray(ws, dtype=np.float64)), srs_wkt, warn


def _analyze_vector_snapshot(snapshot, min_value, unit_scale, warnings):
    path = snapshot['vector_path']
    arrays, srs_wkt, warn = _vector_features(path, snapshot['weight_field'])
    if warn:
        warnings.append(warn)
    xs, ys, ws = arrays
    point_count = int(xs.size)
    if np.any(ws < 0):
        raise SpatialEvolutionError(
            'vector snapshot %s contains negative weight_field values' % path)
    keep = ws > 0.0
    if min_value is not None:
        keep &= ws >= min_value
    xs = xs[keep]
    ys = ys[keep]
    ws = ws[keep] * unit_scale
    total_value = float(ws.sum())
    moments = _moments_from_samples(xs, ys, ws) if total_value > 0 else None
    centroid = None
    if moments is not None:
        centroid = {'x': moments['mean_x'], 'y': moments['mean_y']}
    area_m2 = _convex_hull_area(xs, ys) if xs.size >= 3 else 0.0
    bbox_area = 0.0
    if xs.size >= 2:
        bbox_area = ((float(xs.max()) - float(xs.min()))
                     * (float(ys.max()) - float(ys.min())))
    return {
        'year': snapshot['year'],
        'mode': 'vector',
        'source': str(path),
        'weight_field': snapshot['weight_field'],
        'observation_count': int(xs.size),
        'point_count': point_count,
        'valid_pixels': None,
        'total_pixels': None,
        'pixel_area_m2': None,
        'bbox_area_km2': bbox_area * 1e-6,
        'total_value': total_value,
        'total_area_km2': area_m2 * 1e-6,
        'coverage_ratio': (area_m2 / bbox_area) if bbox_area > 0 else 0.0,
        'centroid': centroid,
        '_moments': moments,
        '_samples': (xs, ys, ws),
        '_srs_wkt': srs_wkt,
    }


# ----------------------------------------------------------------------------------------------
# NumPy-only 2-D Gaussian KDE (separable 1-D convolution)
# ----------------------------------------------------------------------------------------------
def _gaussian_kernel(sigma_pixels, max_radius):
    sigma = max(float(sigma_pixels), 1e-12)
    radius = int(math.ceil(KDE_SIGMA_TRUNCATION * sigma))
    radius = max(1, min(radius, max(1, int(max_radius))))
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (offsets / sigma) ** 2)
    total = float(kernel.sum())
    if total > 0:
        kernel /= total
    return kernel


def _smooth_2d(grid, kernel):
    pad = len(kernel) // 2
    padded = np.pad(np.asarray(grid, dtype=np.float64), ((pad, pad), (pad, pad)),
                    mode='constant')
    rows = np.apply_along_axis(
        lambda values: np.convolve(values, kernel, mode='same'), 1, padded)
    return np.apply_along_axis(
        lambda values: np.convolve(values, kernel, mode='same'), 0, rows)[pad:-pad, pad:-pad]


def _density_metadata(density, bbox, cell, bandwidth, sigma_pixels, kernel_radius,
                      total_weight, geotransform, source_kind, include_matrix):
    rows, cols = density.shape
    density_sum = float(density.sum())
    mean_x = mean_y = None
    if density_sum > 0:
        col_centres = np.arange(cols, dtype=np.float64) + 0.5
        row_centres = np.arange(rows, dtype=np.float64) + 0.5
        mean_x = float(bbox[0]) + float(density.sum(axis=0) @ col_centres) / density_sum * cell
        mean_y = float(bbox[1]) + float(density.sum(axis=1) @ row_centres) / density_sum * cell
        peak_index = int(np.argmax(density))
        peak_row, peak_col = divmod(peak_index, cols)
        peak = {'x': float(bbox[0]) + (peak_col + 0.5) * cell,
                'y': float(bbox[1]) + (peak_row + 0.5) * cell,
                'value': float(density[peak_row, peak_col])}
    else:
        peak = None
    embedded = bool(include_matrix)
    if embedded and rows * cols > MAX_EMBEDDED_KDE_CELLS:
        embedded = False
    return {
        'rows': int(rows),
        'cols': int(cols),
        'cell_size_m': float(cell),
        'bbox': [float(value) for value in bbox],
        'bandwidth_m': float(bandwidth),
        'sigma_pixels': float(sigma_pixels),
        'kernel_radius_cells': int(kernel_radius),
        'total_weight': float(total_weight),
        'density_sum': density_sum,
        'max_density': float(density.max()),
        'density_centroid': ({'x': mean_x, 'y': mean_y} if mean_x is not None else None),
        'peak': peak,
        'geotransform': [float(value) for value in geotransform],
        'source_kind': source_kind,
        'density_embedded': embedded,
        'density': density.tolist() if embedded else None,
        # Internal copy kept for optional GeoTIFF export; stripped before JSON output.
        '_density_array': density,
    }


def gaussian_kde_grid(xs, ys, weights=None, *, bandwidth, grid_size=DEFAULT_KDE_GRID_SIZE,
                      bbox=None, include_matrix=True):
    """Smooth a weighted point set into a 2-D Gaussian KDE grid using only NumPy.

    The kernel is a normalised 1-D Gaussian applied separably along rows and
    columns.  The resulting density is renormalised to the total input weight,
    so ``density_sum`` always equals ``sum(weights)`` -- the conservation
    invariant tested by the offline suite.  A three-sigma margin is used when
    ``bbox`` is omitted, which keeps edge truncation negligible.
    """
    xs = np.asarray(xs, dtype=np.float64).ravel()
    ys = np.asarray(ys, dtype=np.float64).ravel()
    if xs.size == 0 or xs.shape != ys.shape:
        raise SpatialEvolutionError('xs and ys must be non-empty arrays of equal length')
    if not (np.all(np.isfinite(xs)) and np.all(np.isfinite(ys))):
        raise SpatialEvolutionError('xs and ys must be finite')
    if weights is None:
        ws = np.ones_like(xs)
    else:
        ws = np.asarray(weights, dtype=np.float64).ravel()
        if ws.shape != xs.shape:
            raise SpatialEvolutionError('weights must match xs/ys length')
        if not np.all(np.isfinite(ws)):
            raise SpatialEvolutionError('weights must be finite')
        if np.any(ws < 0):
            raise SpatialEvolutionError('weights must be non-negative')
    total_weight = float(ws.sum())
    if total_weight <= 0:
        raise SpatialEvolutionError('the KDE point set carries no positive weight')
    bandwidth = _finite_number(bandwidth, 'bandwidth')
    if bandwidth <= 0:
        raise SpatialEvolutionError('bandwidth must be positive')
    grid_size = _integer(grid_size, 'grid_size', 2, MAX_KDE_GRID_SIZE)

    if bbox is None:
        margin = KDE_SIGMA_TRUNCATION * bandwidth
        xmin = float(xs.min()) - margin
        xmax = float(xs.max()) + margin
        ymin = float(ys.min()) - margin
        ymax = float(ys.max()) + margin
    else:
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            raise SpatialEvolutionError('bbox must be [xmin, ymin, xmax, ymax]')
        xmin, ymin, xmax, ymax = (_finite_number(value, 'bbox') for value in bbox)
        if not (xmin < xmax and ymin < ymax):
            raise SpatialEvolutionError('bbox must satisfy xmin < xmax and ymin < ymax')
    span_x = xmax - xmin
    span_y = ymax - ymin
    cell = max(span_x, span_y) / grid_size
    if not math.isfinite(cell) or cell <= 0:
        raise SpatialEvolutionError('cannot derive a positive KDE cell size from bbox')
    cols = max(1, int(math.ceil(span_x / cell - 1e-12)))
    rows = max(1, int(math.ceil(span_y / cell - 1e-12)))
    grid_bbox = [xmin, ymin, xmin + cols * cell, ymin + rows * cell]

    col_index = np.floor((xs - xmin) / cell).astype(np.int64)
    row_index = np.floor((ys - ymin) / cell).astype(np.int64)
    np.clip(col_index, 0, cols - 1, out=col_index)
    np.clip(row_index, 0, rows - 1, out=row_index)
    grid = np.zeros((rows, cols), dtype=np.float64)
    np.add.at(grid, (row_index, col_index), ws)

    sigma_pixels = bandwidth / cell
    kernel = _gaussian_kernel(sigma_pixels, max(rows, cols))
    density = _smooth_2d(grid, kernel)
    density_sum = float(density.sum())
    if density_sum > 0:
        density *= total_weight / density_sum

    geotransform = (grid_bbox[0], cell, 0.0, grid_bbox[3], 0.0, -cell)
    metadata = _density_metadata(
        density, grid_bbox, cell, bandwidth, sigma_pixels, len(kernel) // 2,
        total_weight, geotransform, 'points', include_matrix)
    return metadata


def _kde_from_raster(weights, geotransform, bandwidth, include_matrix):
    weights = np.asarray(weights, dtype=np.float64)
    total_weight = float(weights.sum())
    if total_weight <= 0:
        return None
    cell = _raster_cell_area(geotransform)
    if not math.isfinite(cell) or cell <= 0:
        raise SpatialEvolutionError('cannot derive a pixel area from the raster geotransform')
    bandwidth = _finite_number(bandwidth, 'bandwidth')
    if bandwidth <= 0:
        raise SpatialEvolutionError('bandwidth must be positive')
    sigma_pixels = bandwidth / math.sqrt(cell)
    kernel = _gaussian_kernel(sigma_pixels, max(weights.shape))
    density = _smooth_2d(weights, kernel)
    density_sum = float(density.sum())
    if density_sum > 0:
        density *= total_weight / density_sum
    rows, cols = weights.shape
    bbox = _raster_bbox(geotransform, rows, cols)
    metadata = _density_metadata(
        density, bbox, math.sqrt(cell), bandwidth, sigma_pixels, len(kernel) // 2,
        total_weight, tuple(float(value) for value in geotransform), 'raster',
        include_matrix)
    density_moments = _moments_from_raster(density, geotransform)
    if density_moments is not None:
        metadata['density_centroid'] = {
            'x': density_moments['mean_x'], 'y': density_moments['mean_y']}
    return metadata


def _common_kde_bbox(samples, bandwidth):
    xs = [array[0] for array in samples if array[0].size]
    ys = [array[1] for array in samples if array[1].size]
    if not xs:
        return None
    min_x = min(float(array.min()) for array in xs)
    max_x = max(float(array.max()) for array in xs)
    min_y = min(float(array.min()) for array in ys)
    max_y = max(float(array.max()) for array in ys)
    margin = KDE_SIGMA_TRUNCATION * bandwidth
    return [min_x - margin, min_y - margin, max_x + margin, max_y + margin]


# ----------------------------------------------------------------------------------------------
# Optional GDAL/OGR exports
# ----------------------------------------------------------------------------------------------
def _write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    try:
        temporary.write_text(
            json.dumps(_json_ready(payload), ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8')
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return str(path)


def _write_kde_geotiff(path, density, geotransform, srs_wkt):
    gdal = _import_gdal()
    density = np.asarray(density, dtype=np.float64)
    rows, cols = density.shape
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    driver = gdal.GetDriverByName('GTiff')
    if driver is None:
        raise SpatialEvolutionError('the GDAL GTiff driver is not available')
    dataset = driver.Create(str(path), cols, rows, 1, gdal.GDT_Float32,
                            options=['COMPRESS=LZW', 'TILED=YES'])
    if dataset is None:
        raise SpatialEvolutionError('cannot create %s' % path)
    try:
        dataset.SetGeoTransform(tuple(float(value) for value in geotransform))
        if srs_wkt:
            dataset.SetProjection(srs_wkt)
        band = dataset.GetRasterBand(1)
        band.WriteArray(density.astype(np.float32))
        band.SetNoDataValue(0.0)
        band.FlushCache()
        dataset.FlushCache()
    finally:
        dataset = None
    return str(path)


def _field_name(name, used):
    cleaned = ''.join(character if (character.isascii() and character.isalnum())
                      or character == '_' else '_'
                      for character in str(name or 'field'))
    if not cleaned or cleaned[0].isdigit():
        cleaned = 'f_' + cleaned
    cleaned = cleaned[:10]
    candidate = cleaned
    index = 1
    while candidate.lower() in used:
        suffix = '_%d' % index
        candidate = cleaned[:10 - len(suffix)] + suffix
        index += 1
    used.add(candidate.lower())
    return candidate


def _remove_shapefile(path):
    for leftover in Path(path).parent.glob(Path(path).stem + '.*'):
        try:
            leftover.unlink()
        except OSError:
            pass


def _create_shapefile(path, geometry_type, field_definitions, feature_rows, srs):
    ogr, _osr = _import_ogr_osr()
    path = Path(path)
    driver = ogr.GetDriverByName('ESRI Shapefile')
    if driver is None:
        raise SpatialEvolutionError('the GDAL ESRI Shapefile driver is not available')
    _remove_shapefile(path)
    dataset = driver.CreateDataSource(str(path))
    if dataset is None:
        raise SpatialEvolutionError('cannot create %s' % path)
    try:
        layer = dataset.CreateLayer(path.stem, srs, geometry_type, ['ENCODING=UTF-8'])
        if layer is None:
            raise SpatialEvolutionError('cannot create layer %r in %s' % (path.stem, path))
        used = set()
        fields = []
        for name, field_type, width in field_definitions:
            actual = _field_name(name, used)
            field = ogr.FieldDefn(actual, field_type)
            if width is not None:
                field.SetWidth(width)
            layer.CreateField(field)
            fields.append(actual)
        definition = layer.GetLayerDefn()
        for row in feature_rows:
            feature = ogr.Feature(definition)
            for actual, value in zip(fields, row['values']):
                if value is not None:
                    feature.SetField(actual, value)
            feature.SetGeometry(row['geometry'])
            layer.CreateFeature(feature)
            feature = None
        dataset.FlushCache()
    finally:
        dataset = None
    return str(path)


def _point_geometry(ogr, x, y):
    geometry = ogr.Geometry(ogr.wkbPoint)
    geometry.AddPoint_2D(float(x), float(y))
    return geometry


def _line_geometry(ogr, start, end):
    geometry = ogr.Geometry(ogr.wkbLineString)
    geometry.AddPoint_2D(float(start[0]), float(start[1]))
    geometry.AddPoint_2D(float(end[0]), float(end[1]))
    return geometry


def _ring_geometry(ogr, ring):
    ring = [list(point) for point in ring]
    if len(ring) > 1 and ring[0] != ring[-1]:
        ring.append(list(ring[0]))
    signed_area = 0.0
    for index, (x1, y1) in enumerate(ring[:-1]):
        x2, y2 = ring[index + 1]
        signed_area += x1 * y2 - x2 * y1
    if signed_area > 0:  # ESRI Shapefile outer rings run clockwise
        ring.reverse()
    linear_ring = ogr.Geometry(ogr.wkbLinearRing)
    for x_value, y_value in ring:
        linear_ring.AddPoint_2D(float(x_value), float(y_value))
    polygon = ogr.Geometry(ogr.wkbPolygon)
    polygon.AddGeometry(linear_ring)
    return polygon


def _export_vectors(result, output_dir, crs_definition, warnings):
    outputs = {
        'centroids': None,
        'centroid_track': None,
        'sde_all_years': None,
        'vector_warning': None,
    }
    try:
        ogr, osr = _import_ogr_osr()
    except SpatialEvolutionError as exc:
        outputs['vector_warning'] = str(exc)
        warnings.append(str(exc))
        return outputs
    srs = _make_srs(osr, crs_definition) if crs_definition else None
    directory = Path(output_dir)

    centroid_rows = []
    for period in result['periods']:
        centroid = period['centroid']
        if centroid is None:
            continue
        centroid_rows.append({
            'values': [int(period['year']), float(period['total_value']), period['mode']],
            'geometry': _point_geometry(ogr, centroid['x'], centroid['y']),
        })
    if centroid_rows:
        outputs['centroids'] = _create_shapefile(
            directory / 'centroids.shp', ogr.wkbPoint,
            [('year', ogr.OFTInteger, None),
             ('weight', ogr.OFTReal, None),
             ('mode', ogr.OFTString, 10)],
            centroid_rows, srs)

    track_rows = []
    for segment in result['migration']['segments']:
        if segment.get('from_centroid') is None or segment.get('to_centroid') is None:
            continue
        track_rows.append({
            'values': [int(segment['from_year']), int(segment['to_year']),
                       float(segment['distance_m']), float(segment['distance_km']),
                       float(segment['azimuth_deg'])],
            'geometry': _line_geometry(ogr, (segment['from_centroid']['x'],
                                             segment['from_centroid']['y']),
                                       (segment['to_centroid']['x'],
                                        segment['to_centroid']['y'])),
        })
    if track_rows:
        outputs['centroid_track'] = _create_shapefile(
            directory / 'centroid_track.shp', ogr.wkbLineString,
            [('from_year', ogr.OFTInteger, None),
             ('to_year', ogr.OFTInteger, None),
             ('dist_m', ogr.OFTReal, None),
             ('dist_km', ogr.OFTReal, None),
             ('azimuth', ogr.OFTReal, None)],
            track_rows, srs)

    sde_rows = []
    for ellipse in result['sde']['periods']:
        sde_rows.append({
            'values': [int(ellipse['year']), float(ellipse['center']['x']),
                       float(ellipse['center']['y']), float(ellipse['semi_major_m']),
                       float(ellipse['semi_minor_m']), float(ellipse['azimuth_deg']),
                       float(ellipse['flattening'])],
            'geometry': _ring_geometry(ogr, ellipse['ring']),
        })
    if sde_rows:
        outputs['sde_all_years'] = _create_shapefile(
            directory / 'sde_all_years.shp', ogr.wkbPolygon,
            [('year', ogr.OFTInteger, None),
             ('center_x', ogr.OFTReal, None),
             ('center_y', ogr.OFTReal, None),
             ('semi_major', ogr.OFTReal, None),
             ('semi_minor', ogr.OFTReal, None),
             ('azimuth', ogr.OFTReal, None),
             ('flattening', ogr.OFTReal, None)],
            sde_rows, srs)
    return outputs


# ----------------------------------------------------------------------------------------------
# JSON helpers
# ----------------------------------------------------------------------------------------------
def _json_ready(value):
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_ready(value.tolist())
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    return value


def _summary_payload(result):
    summary = _json_ready(result)
    kde = summary.get('kde')
    if isinstance(kde, dict):
        for period in kde.get('periods') or []:
            period['density'] = None
            period['density_embedded'] = False
    return summary


# ----------------------------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------------------------
def analyze_spatiotemporal_evolution(
        snapshots,
        *,
        min_value=None,
        unit_scale=None,
        weight_field=None,
        kde_bandwidth_m=None,
        kde_grid_size=DEFAULT_KDE_GRID_SIZE,
        include_kde_matrix=True,
        ellipse_vertices=DEFAULT_ELLIPSE_VERTICES,
        output_dir=None,
        crs=None):
    """Analyse multi-period raster, point or vector snapshots of one study area.

    Parameters
    ----------
    snapshots:
        Ordered ``[{"year": 1975, ...}, ...]`` periods.  Each period provides
        exactly one of ``raster_path``, ``points`` (``[[x, y], [x, y, w]]``) or
        ``vector_path`` (lazy OGR).  Duplicate years are rejected and the list is
        sorted chronologically before analysis.
    min_value:
        Inclusive lower threshold applied to raw raster values / point weights
        before ``unit_scale``.  Values <= 0 are always treated as absent.
    unit_scale:
        Positive multiplier applied to retained raster values / point weights
        (e.g. a population-per-cell factor).  Defaults to 1.0.
    weight_field:
        Default OGR field name used as the weight of vector snapshots.
    kde_bandwidth_m:
        When given, produce one Gaussian KDE grid per period in metres.
    kde_grid_size:
        Grid resolution used for point-mode KDE (raster KDE keeps the source
        raster grid).  Defaults to 128.
    include_kde_matrix:
        When false, only the KDE metadata is returned and the density matrix is
        not embedded in the JSON (it is still written to GeoTIFF on demand).
    ellipse_vertices:
        Number of distinct SDE ring vertices (default 72; the ring is closed, so
        the coordinate list holds one extra repeated vertex).
    output_dir:
        When given, write ``centroids.shp``, ``centroid_track.shp``,
        ``sde_all_years.shp``, ``evolution_summary.json`` and any KDE GeoTIFFs.
        Without it the complete summary is returned in memory only.
    crs:
        Optional CRS definition (EPSG code, WKT or PROJ string) recorded on the
        exported datasets.  Defaults to the first raster/vector source SRS.
    """
    minimum = None if min_value is None else _finite_number(min_value, 'min_value')
    scale = 1.0 if unit_scale is None else _finite_number(unit_scale, 'unit_scale')
    if scale <= 0:
        raise SpatialEvolutionError('unit_scale must be positive')
    if weight_field is not None:
        weight_field = _non_empty_text(weight_field, 'weight_field')
    bandwidth = None if kde_bandwidth_m is None else _finite_number(
        kde_bandwidth_m, 'kde_bandwidth_m')
    if bandwidth is not None and bandwidth <= 0:
        raise SpatialEvolutionError('kde_bandwidth_m must be positive')
    grid_size = _integer(kde_grid_size, 'kde_grid_size', 2, MAX_KDE_GRID_SIZE)
    vertices = _integer(ellipse_vertices, 'ellipse_vertices', 4, MAX_ELLIPSE_VERTICES)
    include_matrix = bool(include_kde_matrix)
    output_path = None
    if output_dir is not None:
        output_path = Path(_non_empty_text(str(output_dir), 'output_dir')).expanduser()
        output_path.mkdir(parents=True, exist_ok=True)
    crs_definition = None if crs is None else _non_empty_text(str(crs), 'crs')

    warnings = []
    periods_input = _normalise_snapshots(snapshots, weight_field)
    records = []
    source_srs_wkt = None
    for snapshot in periods_input:
        if snapshot['kind'] == 'raster_path':
            record = _analyze_raster_snapshot(snapshot, minimum, scale, warnings)
        elif snapshot['kind'] == 'points':
            record = _analyze_point_snapshot(
                snapshot, minimum, scale, snapshot['weight_field'], warnings)
        else:
            record = _analyze_vector_snapshot(snapshot, minimum, scale, warnings)
        if source_srs_wkt is None and record.get('_srs_wkt'):
            source_srs_wkt = record['_srs_wkt']
        records.append(record)

    base_value = records[0]['total_value']
    base_area = records[0]['total_area_km2']
    periods = []
    for index, record in enumerate(records):
        total_value = float(record['total_value'])
        total_area = float(record['total_area_km2'])
        periods.append({
            'period_index': index,
            'year': int(record['year']),
            'mode': record['mode'],
            'source': record['source'],
            'weight_field': record['weight_field'],
            'observation_count': int(record['observation_count']),
            'point_count': record['point_count'],
            'valid_pixels': record['valid_pixels'],
            'total_pixels': record['total_pixels'],
            'pixel_area_m2': record['pixel_area_m2'],
            'bbox_area_km2': float(record['bbox_area_km2']),
            'total_value': total_value,
            'total_area_km2': total_area,
            'coverage_ratio': float(record['coverage_ratio']),
            'expansion_ratio': (total_value / base_value) if base_value > 0 else None,
            'area_expansion_ratio': (total_area / base_area) if base_area > 0 else None,
            'centroid': record['centroid'],
        })

    centroid_track = []
    segments = []
    for period in periods:
        centroid = period['centroid']
        if centroid is None:
            continue
        centroid_track.append({'year': period['year'],
                               'x': centroid['x'], 'y': centroid['y']})
    for previous, current in zip(periods, periods[1:]):
        start = previous['centroid']
        end = current['centroid']
        if start is None or end is None:
            segments.append({
                'from_year': previous['year'], 'to_year': current['year'],
                'from_centroid': start, 'to_centroid': end,
                'dx': None, 'dy': None, 'distance_m': None, 'distance_km': None,
                'azimuth_deg': None, 'duration_years': current['year'] - previous['year'],
                'velocity_km_per_year': None,
            })
            continue
        dx = end['x'] - start['x']
        dy = end['y'] - start['y']
        distance = math.hypot(dx, dy)
        duration = current['year'] - previous['year']
        segments.append({
            'from_year': previous['year'],
            'to_year': current['year'],
            'from_centroid': start,
            'to_centroid': end,
            'dx': dx,
            'dy': dy,
            'distance_m': distance,
            'distance_km': distance * KM_PER_M,
            'azimuth_deg': migration_azimuth(dx, dy),
            'duration_years': duration,
            'velocity_km_per_year': (distance * KM_PER_M / duration) if duration > 0 else None,
        })
    analysed_segments = [segment for segment in segments if segment['distance_m'] is not None]
    cumulative = float(sum(segment['distance_m'] for segment in analysed_segments))
    net = None
    if centroid_track and len(centroid_track) >= 2:
        first = centroid_track[0]
        last = centroid_track[-1]
        dx = last['x'] - first['x']
        dy = last['y'] - first['y']
        distance = math.hypot(dx, dy)
        duration = last['year'] - first['year']
        net = {
            'from_year': first['year'],
            'to_year': last['year'],
            'dx': dx,
            'dy': dy,
            'distance_m': distance,
            'distance_km': distance * KM_PER_M,
            'azimuth_deg': migration_azimuth(dx, dy),
            'duration_years': duration,
            'velocity_km_per_year': (distance * KM_PER_M / duration) if duration > 0 else None,
        }
    migration = {
        'segments': segments,
        'net': net,
        'cumulative_distance_m': cumulative,
        'cumulative_distance_km': cumulative * KM_PER_M,
        'analysed_segment_count': len(analysed_segments),
    }

    sde_periods = []
    for record in records:
        moments = record.get('_moments')
        if not moments or moments['count'] < 2:
            continue
        ellipse = _sde_from_moments(moments, vertices)
        ellipse['year'] = int(record['year'])
        sde_periods.append(ellipse)
    sde = {
        'scale': '1_sigma',
        'description': 'Weighted standard deviational ellipse (1 sigma, closed ring)',
        'vertices': vertices,
        'periods': sde_periods,
    }

    kde = None
    if bandwidth is not None:
        kde_periods = []
        raster_records = [record for record in records if record['mode'] == 'raster']
        point_records = [record for record in records if record['mode'] != 'raster']
        if raster_records and point_records:
            warnings.append(
                'KDE grids mix raster-native and point-grid extents; per-period grids are '
                'not pixel-aligned and should not be subtracted cell by cell')
        for record in records:
            raster_data = record.get('_raster')
            if raster_data is not None:
                metadata = _kde_from_raster(
                    raster_data[0], raster_data[1], bandwidth, include_matrix)
                if metadata is not None:
                    metadata['year'] = int(record['year'])
                    metadata['geotiff'] = None
                    kde_periods.append(metadata)
        samples = [record['_samples'] for record in records
                   if record.get('_samples') is not None and record['_samples'][0].size]
        common_bbox = _common_kde_bbox(samples, bandwidth) if samples else None
        if samples and common_bbox is not None:
            for record in point_records:
                sample = record.get('_samples')
                if sample is None or sample[0].size == 0 or record['total_value'] <= 0:
                    continue
                metadata = gaussian_kde_grid(
                    sample[0], sample[1], sample[2], bandwidth=bandwidth,
                    grid_size=grid_size, bbox=common_bbox,
                    include_matrix=include_matrix)
                metadata['year'] = int(record['year'])
                metadata['geotiff'] = None
                kde_periods.append(metadata)
        kde_periods.sort(key=lambda item: item['year'])
        if kde_periods:
            kde = {
                'bandwidth_m': bandwidth,
                'grid_size': grid_size,
                'kernel': 'separable_1d_gaussian_numpy',
                'periods': kde_periods,
            }
    for record in records:
        record.pop('_moments', None)
        record.pop('_raster', None)
        record.pop('_samples', None)
        record.pop('_srs_wkt', None)

    result = {
        'engine': 'spatiotemporal_evolution',
        'version': 1,
        'parameters': {
            'min_value': minimum,
            'unit_scale': scale,
            'weight_field': weight_field,
            'kde_bandwidth_m': bandwidth,
            'kde_grid_size': grid_size,
            'include_kde_matrix': include_matrix,
            'ellipse_vertices': vertices,
            'output_dir': str(output_path) if output_path is not None else None,
            'crs': crs_definition,
        },
        'baseline': {
            'year': periods[0]['year'],
            'total_value': periods[0]['total_value'],
            'total_area_km2': periods[0]['total_area_km2'],
            'observation_count': periods[0]['observation_count'],
        },
        'periods': periods,
        'centroid_track': centroid_track,
        'migration': migration,
        'sde': sde,
        'kde': kde,
        'outputs': None,
        'warnings': [],
    }
    if not any(period['total_value'] > 0 for period in periods):
        raise SpatialEvolutionError(
            'no period carries positive weight; check min_value/unit_scale or the input values')

    effective_crs = crs_definition or source_srs_wkt

    def strip_kde_arrays():
        for period in (kde or {}).get('periods', []):
            period.pop('_density_array', None)

    if output_path is not None:
        if kde is not None:
            for period in kde['periods']:
                density = period.get('_density_array')
                if density is None:
                    continue
                try:
                    period['geotiff'] = _write_kde_geotiff(
                        output_path / ('kde_%d.tif' % period['year']),
                        np.asarray(density, dtype=np.float64),
                        period['geotransform'], effective_crs)
                except SpatialEvolutionError as exc:
                    warnings.append(str(exc))
        strip_kde_arrays()
        outputs = _export_vectors(result, output_path, effective_crs, warnings)
        outputs['output_dir'] = str(output_path)
        outputs['evolution_summary'] = str(output_path / 'evolution_summary.json')
        outputs['kde_geotiffs'] = sorted(
            period['geotiff'] for period in (kde or {}).get('periods', [])
            if period.get('geotiff'))
        result['outputs'] = outputs
        _write_json(output_path / 'evolution_summary.json', _summary_payload(result))
    else:
        strip_kde_arrays()
    result['warnings'] = list(dict.fromkeys(warnings))
    return result


# ----------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------
def _request_option(payload, key, fallback):
    value = payload.get(key)
    return fallback if value is None else value


def main(argv=None):
    """Batch CLI: read a JSON request, print the evolution summary as JSON.

    The request is either a bare snapshot list or an object with ``snapshots``
    plus any engine option (``min_value``, ``kde_bandwidth_m``, ...).  CLI flags
    override request fields.
    """
    parser = argparse.ArgumentParser(
        description='Long time-series spatiotemporal evolution analysis (T21).')
    parser.add_argument('request', nargs='?', default='-',
                        help='JSON request file ("-" reads stdin)')
    parser.add_argument('--output-dir', help='Write Shapefile/GeoTIFF/JSON exports here')
    parser.add_argument('--min-value', type=float, help='Inclusive lower threshold')
    parser.add_argument('--unit-scale', type=float, help='Positive value multiplier')
    parser.add_argument('--weight-field', help='Default OGR weight field')
    parser.add_argument('--kde-bandwidth-m', type=float, help='Gaussian KDE bandwidth in metres')
    parser.add_argument('--kde-grid-size', type=int, default=None, help='Point KDE grid size')
    parser.add_argument('--ellipse-vertices', type=int, default=None,
                        help='Distinct SDE ring vertices (default 72)')
    parser.add_argument('--crs', help='CRS definition recorded on exported datasets')
    parser.add_argument('--no-kde-matrix', action='store_true',
                        help='Omit the density matrix from the JSON output')
    parser.add_argument('--compact', action='store_true', help='Compact JSON output')
    args = parser.parse_args(argv)

    if args.request == '-':
        payload = json.load(sys.stdin)
    else:
        payload = json.loads(Path(args.request).read_text(encoding='utf-8'))
    if isinstance(payload, list):
        snapshots = payload
        options = {}
    elif isinstance(payload, dict):
        snapshots = payload.get('snapshots')
        options = payload
    else:
        raise SpatialEvolutionError('the request must be a snapshot list or an object')

    result = analyze_spatiotemporal_evolution(
        snapshots,
        min_value=args.min_value if args.min_value is not None
        else options.get('min_value'),
        unit_scale=args.unit_scale if args.unit_scale is not None
        else options.get('unit_scale'),
        weight_field=args.weight_field if args.weight_field is not None
        else options.get('weight_field'),
        kde_bandwidth_m=args.kde_bandwidth_m if args.kde_bandwidth_m is not None
        else options.get('kde_bandwidth_m'),
        kde_grid_size=args.kde_grid_size if args.kde_grid_size is not None
        else int(_request_option(options, 'kde_grid_size', DEFAULT_KDE_GRID_SIZE)),
        include_kde_matrix=(not args.no_kde_matrix)
        and bool(options.get('include_kde_matrix', True)),
        ellipse_vertices=args.ellipse_vertices if args.ellipse_vertices is not None
        else int(_request_option(options, 'ellipse_vertices', DEFAULT_ELLIPSE_VERTICES)),
        output_dir=args.output_dir if args.output_dir is not None
        else options.get('output_dir'),
        crs=args.crs if args.crs is not None else options.get('crs'),
    )
    print(json.dumps(_json_ready(result), ensure_ascii=False,
                     indent=None if args.compact else 2))
    return 0


SPATIAL_EVOLUTION_TOOL_SCHEMA = {
    'name': 'analyze_spatiotemporal_evolution',
    'description': (
        'Analyse long time-series spatiotemporal evolution from multi-period snapshots and '
        'return per-period totals, occupied area, coverage and expansion ratios, weighted '
        'centroids with a migration track (metres/kilometres and north-clockwise azimuths), '
        '1-sigma weighted standard deviational ellipses (72-vertex closed rings), and an '
        'optional NumPy-only 2D Gaussian KDE grid. Two input modes: (a) raster snapshots '
        '{"year": 1975, "raster_path": "ghsl_1975.tif"} for GHSL/CLCD/WorldPop Albers GeoTIFFs, '
        'optionally filtered by min_value and scaled by unit_scale; (b) in-memory point/weight '
        'snapshots {"year": 1975, "points": [[x, y, weight], ...]} or OGR vector snapshots '
        '{"year": 1975, "vector_path": "settlements.shp", "weight_field": "POP"}. Point mode '
        'works without GDAL. Passing output_dir writes centroids.shp, centroid_track.shp, '
        'sde_all_years.shp, evolution_summary.json and KDE GeoTIFFs when GDAL is available; '
        'without output_dir everything is returned in memory. Coordinates are assumed to be '
        'projected metres (e.g. China Albers or UTM).'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'snapshots': {
                'type': 'array',
                'minItems': 1,
                'description': (
                    'Chronological periods. Each item provides exactly one of raster_path, '
                    'points or vector_path, plus an integer year. Duplicate years are rejected.'),
                'items': {
                    'type': 'object',
                    'properties': {
                        'year': {'type': 'integer', 'description': 'Calendar year of the period.'},
                        'raster_path': {
                            'type': 'string',
                            'description': 'GeoTIFF read through lazy osgeo.gdal.'},
                        'points': {
                            'type': 'array',
                            'description': 'In-memory [[x, y], [x, y, weight], ...] samples.',
                            'items': {
                                'type': 'array',
                                'minItems': 2,
                                'maxItems': 3,
                                'items': {'type': 'number'},
                            },
                        },
                        'vector_path': {
                            'type': 'string',
                            'description': 'Point shapefile/GeoPackage read through lazy osgeo.ogr.'},
                        'weight_field': {
                            'type': 'string',
                            'description': 'OGR field used as the vector weight (default 1.0).'},
                        'label': {'type': 'string', 'description': 'Optional display label.'},
                    },
                    'required': ['year'],
                    'additionalProperties': False,
                },
            },
            'min_value': {
                'type': 'number',
                'description': ('Inclusive lower threshold on raw raster values / point weights; '
                                'values <= 0 are always absent.'),
            },
            'unit_scale': {
                'type': 'number',
                'description': 'Positive multiplier applied to retained values/weights.',
            },
            'weight_field': {
                'type': 'string',
                'description': 'Default OGR weight field for vector snapshots.',
            },
            'kde_bandwidth_m': {
                'type': 'number',
                'description': ('Positive Gaussian KDE bandwidth in metres; enables the KDE '
                                'grid output.'),
            },
            'kde_grid_size': {
                'type': 'integer', 'minimum': 8, 'maximum': MAX_KDE_GRID_SIZE, 'default': 128,
                'description': 'Point-mode KDE grid resolution (raster KDE keeps its grid).',
            },
            'include_kde_matrix': {
                'type': 'boolean', 'default': True,
                'description': 'Embed the density matrix in the JSON result.',
            },
            'ellipse_vertices': {
                'type': 'integer', 'minimum': 8, 'maximum': MAX_ELLIPSE_VERTICES, 'default': 72,
                'description': 'Distinct SDE ring vertices; the returned ring is closed.',
            },
            'output_dir': {
                'type': 'string',
                'description': ('Write centroids.shp, centroid_track.shp, sde_all_years.shp, '
                                'evolution_summary.json and KDE GeoTIFFs here.'),
            },
            'crs': {
                'type': 'string',
                'description': 'CRS definition recorded on exported datasets.',
            },
        },
        'required': ['snapshots'],
        'additionalProperties': False,
    },
}


if __name__ == '__main__':
    raise SystemExit(main())
