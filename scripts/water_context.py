"""Automatic water, coastline and basemap-context detector for GeoCarto-Pro.

Given any study-area bounding box in WGS 1984 (and optionally a local raster and land-cover
system), this module quantifies ocean coverage, major inland lake overlap and raster water
fractions in a few milliseconds using only the Python standard library and NumPy.  It then selects
a publication-grade basemap stack automatically:

* ``coastal_ocean``      — ocean occupies >= 1.5 % of the viewport (e.g. Qingdao, Hangzhou, Xiamen):
                           World Ocean Base (bathymetric pale blue) + World Hillshade (Multiply)
* ``inland_water_rich``  — inland viewport with >= 5 % large lakes or raster water (e.g. Qinghai
                           Lake, Poyang Lake, Lake Tai): World Topographic + World Hillshade
* ``inland_terrestrial`` — terrestrial inland viewport (e.g. Qingyang, Xi'an, Lanzhou):
                           clean World Hillshade relief
"""

import copy
import json
import math
import os
from pathlib import Path

import numpy as np

__all__ = [
    'WaterContextError',
    'INDEX_PATH',
    'SCENE_TYPES',
    'WORLD_OCEAN_BASE_URL',
    'WORLD_HILLSHADE_URL',
    'WORLD_TOPO_URL',
    'OCEAN_THRESHOLD',
    'INLAND_WATER_THRESHOLD',
    'load_water_index',
    'bbox_wgs84_from_raster',
    'recommend_basemaps',
    'analyze_water_context',
]

INDEX_PATH = Path(__file__).resolve().parents[1] / 'assets' / 'china-water-context.json'
SCENE_TYPES = ('coastal_ocean', 'inland_water_rich', 'inland_terrestrial')

WORLD_OCEAN_BASE_URL = (
    'https://services.arcgisonline.com/arcgis/rest/services/Ocean/World_Ocean_Base/MapServer'
)
WORLD_HILLSHADE_URL = (
    'https://services.arcgisonline.com/arcgis/rest/services/Elevation/World_Hillshade/MapServer'
)
WORLD_TOPO_URL = (
    'https://services.arcgisonline.com/arcgis/rest/services/World_Topo_Map/MapServer'
)

OCEAN_THRESHOLD = 0.015
INLAND_WATER_THRESHOLD = 0.05

_WATER_CODES = {
    'esa_worldcover': frozenset((80,)),
    'esa': frozenset((80,)),
    'worldcover': frozenset((80,)),
    'esri_lulc': frozenset((1,)),
    'esri': frozenset((1,)),
    'clcd': frozenset((5,)),
    'cnlucc': frozenset((4, 41, 42, 43, 44, 45, 46)),
    'cnlucc_l1': frozenset((4,)),
    'cnlucc_l2': frozenset((41, 42, 43, 44, 45, 46)),
}

_CACHE_KEY = None
_CACHE_DOC = None


class WaterContextError(ValueError):
    """Raised when the water-context index is missing/malformed or inputs are invalid."""


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_bbox(bbox):
    if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
            or not all(_is_number(v) for v in bbox)):
        raise WaterContextError('bbox_wgs84 must be four finite numbers [min_lon, min_lat, max_lon, max_lat]')
    min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox)
    if not (-180.0 <= min_lon < max_lon <= 180.0 and -90.0 <= min_lat < max_lat <= 90.0):
        raise WaterContextError(
            'bbox_wgs84 must be ordered inside lon -180..180, lat -90..90, got %s'
            % [min_lon, min_lat, max_lon, max_lat]
        )
    return (min_lon, min_lat, max_lon, max_lat)


def _bbox_intersection_area(a, b):
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def load_water_index(path=None):
    """Load the cached simplified land/sea/lake index as a deep copy."""
    global _CACHE_KEY, _CACHE_DOC
    target = Path(path) if path is not None else INDEX_PATH
    try:
        stat = target.stat()
    except OSError as exc:
        raise WaterContextError('water context index is missing: %s' % target) from exc
    key = (str(target), stat.st_mtime_ns, stat.st_size)
    if _CACHE_KEY == key and _CACHE_DOC is not None:
        return copy.deepcopy(_CACHE_DOC)
    try:
        doc = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise WaterContextError('water context index could not be parsed: %s' % exc) from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('land_rings'), list):
        raise WaterContextError('water context index must be a JSON object with land_rings')
    _CACHE_KEY = key
    _CACHE_DOC = doc
    return copy.deepcopy(doc)


def _rasterize_rings(rings, bbox, grid_size):
    """Vectorized NumPy scan-line rasterization of WGS84 rings onto a boolean grid."""
    min_lon, min_lat, max_lon, max_lat = bbox
    xs = np.linspace(min_lon, max_lon, grid_size, endpoint=False) + (max_lon - min_lon) / (2.0 * grid_size)
    ys = np.linspace(min_lat, max_lat, grid_size, endpoint=False) + (max_lat - min_lat) / (2.0 * grid_size)
    mask = np.zeros((grid_size, grid_size), dtype=bool)

    for ring in rings:
        if len(ring) < 4:
            continue
        arr = np.asarray(ring, dtype=float)
        if arr.ndim != 2 or arr.shape[1] < 2:
            continue
        rx = arr[:, 0]
        ry = arr[:, 1]
        if rx.max() < min_lon or rx.min() > max_lon or ry.max() < min_lat or ry.min() > max_lat:
            continue
        x0, y0 = rx[:-1], ry[:-1]
        x1, y1 = rx[1:], ry[1:]
        ring_mask = np.zeros((grid_size, grid_size), dtype=bool)
        for row_idx, y in enumerate(ys):
            straddle = ((y0 <= y) & (y1 > y)) | ((y1 <= y) & (y0 > y))
            if not np.any(straddle):
                continue
            xa, ya = x0[straddle], y0[straddle]
            xb, yb = x1[straddle], y1[straddle]
            x_int = xa + (y - ya) * (xb - xa) / (yb - ya)
            x_int.sort()
            if x_int.size >= 2:
                # Odd-even fill rule along the scanline
                counts = np.searchsorted(x_int, xs, side='right')
                ring_mask[row_idx] = (counts % 2) == 1
        mask |= ring_mask
    return mask


def _raster_water_ratio(raster_path, landcover_system=None, sample_limit=65536):
    """Optional lazy GDAL inspection of a local raster for water-class share."""
    if not raster_path or not landcover_system or not os.path.isfile(str(raster_path)):
        return 0.0
    codes = _WATER_CODES.get(str(landcover_system).strip().lower())
    if not codes:
        return 0.0
    try:
        from osgeo import gdal
    except ImportError:
        return 0.0
    dataset, quiet = None, False
    try:
        gdal.PushErrorHandler('CPLQuietErrorHandler')
        quiet = True
        dataset = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
        if dataset is None or dataset.RasterCount < 1:
            return 0.0
        band = dataset.GetRasterBand(1)
        width, height = band.XSize, band.YSize
        if width < 1 or height < 1:
            return 0.0
        step = max(1, int(math.ceil(math.sqrt(width * height / float(sample_limit)))))
        arr = band.ReadAsArray(buf_xsize=max(1, width // step), buf_ysize=max(1, height // step))
        if arr is None:
            return 0.0
        values = np.asarray(arr, dtype=float).ravel()
        valid = np.isfinite(values)
        nodata = band.GetNoDataValue()
        if nodata is not None and math.isfinite(float(nodata)):
            valid &= values != float(nodata)
        values = values[valid]
        if values.size == 0:
            return 0.0
        water = np.isin(np.rint(values).astype(int), list(codes))
        return float(np.mean(water))
    except Exception:
        return 0.0
    finally:
        dataset = None
        if quiet:
            gdal.PopErrorHandler()


def bbox_wgs84_from_raster(raster_path):
    """Return the WGS 1984 ``[min_lon, min_lat, max_lon, max_lat]`` of a local raster, or None."""
    if not raster_path or not os.path.isfile(str(raster_path)):
        return None
    try:
        from osgeo import gdal, osr
    except ImportError:
        return None
    dataset, quiet = None, False
    try:
        gdal.PushErrorHandler('CPLQuietErrorHandler')
        quiet = True
        dataset = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
        if dataset is None:
            return None
        w, h, gt = dataset.RasterXSize, dataset.RasterYSize, dataset.GetGeoTransform()
        if w < 1 or h < 1 or gt is None:
            return None
        corners = [
            (gt[0], gt[3]),
            (gt[0] + gt[1] * w, gt[3]),
            (gt[0] + gt[1] * w, gt[3] + gt[5] * h),
            (gt[0], gt[3] + gt[5] * h),
        ]
        proj = dataset.GetProjection() or ''
        if not proj:
            xs = [p[0] for p in corners]
            ys = [p[1] for p in corners]
            if -180.0 <= min(xs) < max(xs) <= 180.0 and -90.0 <= min(ys) < max(ys) <= 90.0:
                return [min(xs), min(ys), max(xs), max(ys)]
            return None
        src = osr.SpatialReference()
        src.ImportFromWkt(proj)
        src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        if src.IsGeographic():
            xs = [p[0] for p in corners]
            ys = [p[1] for p in corners]
            return [max(-180.0, min(xs)), max(-90.0, min(ys)),
                    min(180.0, max(xs)), min(90.0, max(ys))]
        dst = osr.SpatialReference()
        dst.ImportFromEPSG(4326)
        dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        tx = osr.CoordinateTransformation(src, dst)
        lons, lats = [], []
        for x, y in corners:
            lon, lat, _ = tx.TransformPoint(float(x), float(y))
            lons.append(lon)
            lats.append(lat)
        if not (all(math.isfinite(v) for v in lons + lats)):
            return None
        min_lon, max_lon = max(-180.0, min(lons)), min(180.0, max(lons))
        min_lat, max_lat = max(-90.0, min(lats)), min(90.0, max(lats))
        if min_lon < max_lon and min_lat < max_lat:
            return [round(min_lon, 6), round(min_lat, 6), round(max_lon, 6), round(max_lat, 6)]
        return None
    except Exception:
        return None
    finally:
        dataset = None
        if quiet:
            gdal.PopErrorHandler()


def recommend_basemaps(scene_type, offline_hillshade_path=None):
    """Return the ordered bottom-to-top basemap stack for ``scene_type``.

    When ``offline_hillshade_path`` is supplied (pure offline / intranet mode), returns the local
    GDAL hillshade GeoTIFF instead of online Esri MapServer URLs.
    """
    if scene_type not in SCENE_TYPES:
        raise WaterContextError('scene_type must be one of %s' % ', '.join(SCENE_TYPES))
    if offline_hillshade_path:
        return [
            {
                'name': 'Local Hillshade (Offline)',
                'role': 'land_relief',
                'url': str(offline_hillshade_path),
                'transparency': 20.0,
                'blend_mode': 'normal',
            },
        ]
    if scene_type == 'coastal_ocean':
        return [
            {
                'name': 'World Ocean Base',
                'role': 'ocean_bathymetry',
                'url': WORLD_OCEAN_BASE_URL,
                'transparency': 0.0,
                'blend_mode': 'normal',
            },
            {
                'name': 'World Hillshade',
                'role': 'land_relief',
                'url': WORLD_HILLSHADE_URL,
                'transparency': 48.0,
                'blend_mode': 'multiply',
            },
        ]
    if scene_type == 'inland_water_rich':
        return [
            {
                'name': 'World Topographic Map',
                'role': 'inland_hydro',
                'url': WORLD_TOPO_URL,
                'transparency': 28.0,
                'blend_mode': 'normal',
            },
            {
                'name': 'World Hillshade',
                'role': 'land_relief',
                'url': WORLD_HILLSHADE_URL,
                'transparency': 35.0,
                'blend_mode': 'multiply',
            },
        ]
    return [
        {
            'name': 'World Hillshade',
            'role': 'land_relief',
            'url': WORLD_HILLSHADE_URL,
            'transparency': 15.0,
            'blend_mode': 'normal',
        },
    ]


def analyze_water_context(bbox_wgs84, raster_path=None, landcover_system=None,
                          grid_size=96, index_path=None, offline_hillshade_path=None):
    """Quantify ocean/lake/water presence in ``bbox_wgs84`` and recommend basemaps.

    Parameters
    ----------
    bbox_wgs84 : sequence of 4 floats
        Viewport or study-area extent ``[min_lon, min_lat, max_lon, max_lat]`` in WGS 1984.
    raster_path : str | Path | None
        Optional local raster; inspected lazily with GDAL when ``landcover_system`` is given.
    landcover_system : str | None
        Optional land-cover classification name (``esa_worldcover``, ``esri_lulc``, ``clcd``,
        ``cnlucc``) used to measure raster water share.
    grid_size : int
        Scan-line rasterization resolution (default 96; higher is finer).
    index_path : str | Path | None
        Optional path to an alternative water-context JSON index.

    Returns
    -------
    dict
        Deterministic JSON-safe report with ``scene_type``, ``is_coastal``, ``ocean_ratio``,
        ``land_ratio``, ``inland_water_ratio``, ``sea_names``, ``sea_names_en``, ``lake_names``,
        ``recommended_basemaps``, ``legend_exclude_layers`` and ``summary``.
    """
    bbox = _validate_bbox(bbox_wgs84)
    if not isinstance(grid_size, int) or isinstance(grid_size, bool) or grid_size < 16:
        raise WaterContextError('grid_size must be an integer >= 16')
    doc = load_water_index(index_path)
    coverage = tuple(doc.get('coverage_bbox', [70.0, 14.0, 140.0, 56.0]))
    bbox_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    in_coverage = _bbox_intersection_area(bbox, coverage) > 0.0

    if in_coverage:
        land_mask = _rasterize_rings(doc['land_rings'], bbox, grid_size)
        land_ratio = float(np.mean(land_mask))
        ocean_ratio = max(0.0, min(1.0, 1.0 - land_ratio))
    else:
        land_ratio = 1.0
        ocean_ratio = 0.0

    # Match marginal sea names when ocean is present
    sea_hits = []
    if ocean_ratio >= OCEAN_THRESHOLD:
        for sea in doc.get('seas', []):
            sb = sea.get('bbox')
            if isinstance(sb, list) and len(sb) == 4:
                area = _bbox_intersection_area(bbox, sb)
                if area > 0.0:
                    sea_hits.append((area, sea.get('name_zh', ''), sea.get('name_en', '')))
        sea_hits.sort(key=lambda item: item[0], reverse=True)
    sea_names = [item[1] for item in sea_hits if item[1]]
    sea_names_en = [item[2] for item in sea_hits if item[2]]

    # Match major inland lakes
    lake_area = 0.0
    lake_names = []
    for lake in doc.get('major_lakes', []):
        lb = lake.get('bbox')
        if isinstance(lb, list) and len(lb) == 4:
            area = _bbox_intersection_area(bbox, lb)
            if area > 0.0:
                lake_area += area
                lake_names.append(lake.get('name_zh', ''))
    lake_ratio = min(1.0, lake_area / bbox_area) if bbox_area > 0 else 0.0
    raster_ratio = _raster_water_ratio(raster_path, landcover_system=landcover_system)
    inland_water_ratio = round(max(lake_ratio, raster_ratio), 4)

    if ocean_ratio >= OCEAN_THRESHOLD:
        scene_type = 'coastal_ocean'
        is_coastal = True
        sea_text = ('（邻近%s）' % '、'.join(sea_names[:2])) if sea_names else ''
        summary = '检测到沿海/海域占视口 %.1f%%%s，自动切换海陆双层浮雕底图（World Ocean Base + Hillshade）。' % (
            ocean_ratio * 100.0, sea_text,
        )
    elif inland_water_ratio >= INLAND_WATER_THRESHOLD:
        scene_type = 'inland_water_rich'
        is_coastal = False
        lake_text = ('（含%s）' % '、'.join(lake_names[:2])) if lake_names else ''
        summary = '检测到大型内陆水体占 %.1f%%%s，自动启用水系凸显 + 山体阴影底图栈。' % (
            inland_water_ratio * 100.0, lake_text,
        )
    else:
        scene_type = 'inland_terrestrial'
        is_coastal = False
        summary = '判定为内陆陆地场景（海域占比 %.1f%%），自动使用清爽浅灰山体阴影底图。' % (ocean_ratio * 100.0)

    basemaps = recommend_basemaps(scene_type, offline_hillshade_path=offline_hillshade_path)
    return {
        'bbox_wgs84': list(bbox),
        'in_coverage': in_coverage,
        'scene_type': scene_type,
        'is_coastal': is_coastal,
        'ocean_ratio': round(ocean_ratio, 4),
        'land_ratio': round(land_ratio, 4),
        'inland_water_ratio': inland_water_ratio,
        'sea_names': sea_names,
        'sea_names_en': sea_names_en,
        'lake_names': lake_names,
        'recommended_basemaps': basemaps,
        'legend_exclude_layers': [item['name'] for item in basemaps],
        'summary': summary,
    }
