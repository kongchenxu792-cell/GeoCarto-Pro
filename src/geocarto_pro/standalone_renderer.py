"""Standalone academic map renderer: one request -> QA-checked plan -> live Pro UI or headless ArcPy.

The renderer is the final decoupled entry point of the GeoCarto pipeline.  It does not import any
part of the previous plug-in; it only chains the modules written for this repository:

* T01 ``classify_engine.auto_breaks``        adaptive class breaks for skewed / signed data
* T03 ``cloud_data_engine.CloudDataEngine``  STAC/COG fetch with a local hot cache
* T04 ``cartography_presets``                 land-cover tables, thematic presets, palettes
* T04 ``map_qa_checker``                      the twelve pre-export QA rules
* T05 ``layout_optimizer``                    collision-free placement of the auxiliary elements
* T06 ``pro_http_bridge``                     the client of the live ArcGIS Pro HTTP bridge

Three modes share one plan (:meth:`StandaloneAcademicRenderer.build_plan`), a pure, deterministic,
JSON-serialisable blueprint:

``plan``      build the blueprint only (no ArcGIS, no Pro; the network is only used for a
              ``cloud_request`` that is not cached yet);
``live``      send the eight bridge steps to the running ArcGIS Pro UI, so the map stays editable;
``headless``  copy a template project, apply extent / symbology / texts with ArcPy and export.

Rules that hold in every mode: the request is validated before any work, the QA report is produced
before anything touches ArcGIS Pro, and with ``strict_qa=True`` a failed QA report raises
:class:`QABlockedError` before a single bridge request is sent or a single file is copied.

Import modes: ``from scripts import standalone_renderer`` (repository root) and
``import standalone_renderer`` (``scripts/`` on ``sys.path``) both work; sibling modules are loaded
through :func:`_import_sibling`.  ``arcpy`` and ``osgeo.gdal`` are imported lazily.

Request keys
------------
``title`` (required), ``english``, ``topic``, ``landcover_system``, ``data_path`` or ``cloud_request``,
``values``, ``polygons`` / ``sample_kind`` / ``bbox_wgs84``, ``classes``, ``classify_method``,
``breaks`` / ``class_labels`` / ``colors``, ``legend_title``, ``source_note``, ``crs_note``,
``font``, ``export_dpi``, ``output_path``, ``map_name``, ``layout_name``, ``layer_name``,
``auto_basemap``, ``blend_mode`` (style override; defaults to Multiply when an automatic
World Hillshade is stacked), ``frame_rect``, ``page_mm``, ``open_view``, ``save_project`` and the T05 sizing keys
``locator_size``, ``legend_size``, ``scalebar_size``, ``north_arrow_size``, ``margin``, ``pad``.
"""

import importlib
import inspect
import math
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

__all__ = ['RenderError', 'RenderConfigError', 'QABlockedError', 'StandaloneAcademicRenderer', 'render']

MODES = ('plan', 'live', 'headless')
SIBLING_MODULES = ('classify_engine', 'cloud_data_engine', 'cartography_presets', 'map_qa_checker',
                   'layout_optimizer', 'pro_http_bridge', 'template_presets', 'water_context')
REQUEST_KEYS = frozenset((
    'title', 'english', 'topic', 'landcover_system', 'data_path', 'cloud_request', 'values', 'polygons',
    'sample_kind', 'bbox_wgs84', 'classes', 'classify_method', 'breaks', 'class_labels', 'colors',
    'legend_title', 'source_note', 'crs_note', 'export_dpi', 'output_path', 'map_name', 'layout_name',
    'layer_name', 'frame_rect', 'page_mm', 'open_view', 'save_project', 'font',
    'locator_size', 'legend_size', 'scalebar_size', 'north_arrow_size', 'margin', 'pad',
    'template', 'template_pagx', 'template_style', 'auto_basemap', 'blend_mode',
))
CLOUD_REQUEST_KEYS = frozenset(('dataset_kind', 'bbox_wgs84', 'year', 'target_crs', 'resolution_m',
                                'force_refresh'))
CLASSIFY_METHODS = ('auto', 'jenks', 'nice', 'log')
BLEND_MODES = ('normal', 'multiply', 'screen', 'overlay', 'darken', 'lighten')
PLAN_KEYS = ('title', 'english', 'font', 'page_mm', 'frame_rect', 'export_dpi', 'data_path', 'cloud_meta',
             'classification', 'layout', 'qa_report', 'qa_markdown', 'live_steps',
             'template', 'template_pagx', 'template_style', 'auto_basemap', 'blend_mode',
             'style_blend_mode', 'water_context')
LIVE_RESULT_KEYS = ('mode', 'ok', 'output_path', 'qa_passed', 'qa_score', 'plan', 'bridge_results',
                    'elapsed_ms')
HEADLESS_RESULT_KEYS = ('mode', 'ok', 'output_aprx', 'output_path', 'qa_passed', 'qa_score', 'plan',
                       'applied_steps', 'elapsed_ms')
DEFAULT_CLASSES = 7
DEFAULT_PALETTE = 'viridis'
FONT_ZH = 'SimSun'
FONT_EN = 'Times New Roman'
LATIN_FONT = 'Times New Roman'
CRS_NOTE_ZH = '坐标系：WGS 1984 / Asia Lambert Conformal Conic（WKID 102012）'
CRS_NOTE_EN = 'Coordinate system: WGS 1984 / Asia Lambert Conformal Conic (WKID 102012)'
DEFAULT_MAP_NAME = 'GeoCartoMap'
DEFAULT_LAYOUT_NAME = 'GeoCartoLayout'
DEFAULT_FRAME_RECT = (25.8, 22.8, 368.4, 242.4)     # inner neatline of the A3 journal template (mm)
DEFAULT_PAGE_MM = (420.0, 297.0)                      # A3 landscape
LIVE_STEPS = (
    ('ensure_project', '/project/ensure'),
    ('create_map', '/map/create'),
    ('add_layer', '/map/add_layer'),
    ('style_layer', '/layer/style'),
    ('create_layout', '/layout/create'),
    ('assemble_academic_layout', '/layout/assemble_academic'),
    ('export_layout', '/layout/export'),
    ('save_project', '/project/save'),
)
LIVE_METHODS = frozenset(name for name, _ in LIVE_STEPS)
RASTER_SUFFIXES = frozenset(('.tif', '.tiff', '.img', '.dat', '.crf', '.bil', '.bip', '.bsq', '.flt',
                             '.asc', '.dem', '.png', '.jpg', '.jpeg'))
CIM_VERSION = 'V3'
TEXT_ROLES = (
    ('title', 'title', re.compile(r'\btitle\b|标题')),
    ('source', 'source_note', re.compile(r'\bsource\b|来源')),
    ('crs', 'crs_note', re.compile(r'\bcrs\b|coordinate system|projection|坐标系|投影')),
    ('legend', 'legend_title', re.compile(r'\blegend\b|图例')),
)
LANDCOVER_ALIASES = {'esa': 'esa_worldcover', 'worldcover': 'esa_worldcover', 'esri': 'esri_lulc',
                     'lulc': 'esri_lulc'}
METRES_PER_DEGREE_LAT = 110540.0
METRES_PER_DEGREE_LON = 111320.0
_MODULES = {}


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------

class RenderError(RuntimeError):
    """Base class of every renderer failure that is not caused by the request itself."""


class RenderConfigError(RenderError, ValueError):
    """The request, the renderer configuration or a template is invalid."""


class QABlockedError(RenderError):
    """The QA report failed and ``strict_qa`` stopped the render before ArcGIS Pro was touched.

    ``qa_report`` is the report of the plan (the very object the plan carries) and ``failed_rules``
    lists the ids of the rules that did not pass.
    """

    def __init__(self, qa_report, message=None):
        if not isinstance(qa_report, dict) or not isinstance(qa_report.get('checks'), (list, tuple)):
            raise RenderConfigError('qa_report must be a report returned by map_qa_checker.run_map_qa')
        self.qa_report = qa_report
        self.failed_rules = [str(check.get('id')) for check in qa_report['checks'] if not check.get('passed')]
        if message is None:
            message = 'QA blocked the render (failed: %s)' % (', '.join(self.failed_rules) or 'unknown')
        super().__init__(message)


# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------

def _import_sibling(module_name):
    """Import a sibling module, preferring this package over same-named cwd files.

    The legacy ``scripts`` launch modes are handled by compatibility wrappers.
    Inside the installed package the relative import is tried first so an
    unrelated module in the current working directory cannot shadow the bundled
    implementation.  A ``ModuleNotFoundError`` for any other dependency is
    passed through unchanged.
    """
    package = __package__
    if package:
        qualified = package + '.' + module_name
        try:
            return importlib.import_module('.' + module_name, package)
        except ModuleNotFoundError as exc:
            if exc.name != qualified:
                raise
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
    sibling_dir = str(Path(__file__).resolve().parent)
    if sibling_dir not in sys.path:
        sys.path.insert(0, sibling_dir)
    return importlib.import_module(module_name)


def _module(module_name):
    """Cached sibling module; ``module_name`` must be one of ``SIBLING_MODULES``."""
    if module_name not in _MODULES:
        _MODULES[module_name] = _import_sibling(module_name)
    return _MODULES[module_name]


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _required_text(container, key):
    value = container.get(key)
    if not _nonempty_text(value):
        raise RenderConfigError('%s must be a non-empty string' % key)
    return value.strip()


def _switch(value, name):
    """Validate a boolean option."""
    if not isinstance(value, bool):
        raise RenderConfigError('%s must be a boolean, got %r' % (name, value))
    return value


def _json_safe(value):
    """Recursively convert tuples, NumPy arrays and NumPy scalars to plain JSON values."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return [_json_safe(item) for item in value.tolist()]
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _number_text(value):
    """Compact text of a class boundary: integers without ``.0``, others with up to 6 digits."""
    value = float(value)
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return format(value, '.6g')


def _value_text(value):
    """Cell value as the text an ArcGIS CIM unique-value class expects."""
    number = float(value)
    if number.is_integer() and abs(number) < 1e15:
        return str(int(number))
    return repr(number)


def _same_path(left, right):
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


def _is_raster_path(path):
    return Path(str(path)).suffix.lower() in RASTER_SUFFIXES


def _elapsed_ms(started):
    return round(max(0.0, (time.perf_counter() - started) * 1000.0), 3)


def _ensure_parent(path):
    """Create the folder of an output file so the export cannot fail on a missing directory."""
    try:
        Path(str(path)).parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RenderError('output folder could not be created for %s: %s' % (path, exc)) from exc


def _dpi_int(dpi):
    return int(round(float(dpi)))


def _parse_bbox(value):
    """Validate ``(min_lon, min_lat, max_lon, max_lat)`` in degrees."""
    if (not isinstance(value, (list, tuple, np.ndarray)) or len(value) != 4
            or not all(_is_number(item) for item in value)):
        raise RenderConfigError('bbox_wgs84 must be four numbers (min_lon, min_lat, max_lon, max_lat)')
    min_lon, min_lat, max_lon, max_lat = (float(item) for item in value)
    if not (-180.0 <= min_lon < max_lon <= 180.0 and -90.0 <= min_lat < max_lat <= 90.0):
        raise RenderConfigError('bbox_wgs84 must be ordered and inside lon -180..180, lat -90..90, got %s'
                                % [min_lon, min_lat, max_lon, max_lat])
    return (min_lon, min_lat, max_lon, max_lat)


def _parse_rect(value, name):
    """Validate an ``(x, y, width, height)`` rectangle in millimetres."""
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or not all(_is_number(item) for item in value)):
        raise RenderConfigError('%s must be four numbers (x, y, width, height)' % name)
    rectangle = tuple(float(item) for item in value)
    if rectangle[2] <= 0 or rectangle[3] <= 0:
        raise RenderConfigError('%s width and height must be positive' % name)
    return rectangle


def _parse_pair(value, name):
    """Validate a positive ``(width, height)`` pair."""
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(_is_number(item) and item > 0 for item in value)):
        raise RenderConfigError('%s must be two positive numbers' % name)
    return (float(value[0]), float(value[1]))


def _parse_breaks(value):
    """Validate manual class breaks: at least two finite, strictly increasing numbers."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple, np.ndarray)) or len(value) < 2 or not all(
            _is_number(item) for item in value):
        raise RenderConfigError('breaks must be a sequence of at least two finite numbers')
    breaks = [float(item) for item in value]
    if any(right <= left for left, right in zip(breaks, breaks[1:])):
        raise RenderConfigError('breaks must be strictly increasing, got %s' % breaks)
    return breaks


def _parse_labels(value):
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or not all(_nonempty_text(item) for item in value):
        raise RenderConfigError('class_labels must be a list of non-empty strings')
    return [str(item) for item in value]


def _parse_colors(value):
    if value is None:
        return None
    valid = isinstance(value, (list, tuple)) and all(
        isinstance(color, (list, tuple)) and len(color) == 3
        and all(_is_int(channel) and 0 <= channel <= 255 for channel in color) for color in value)
    if not valid:
        raise RenderConfigError('colors must be a list of [r, g, b] triples with integer channels 0..255')
    return [[int(channel) for channel in color] for color in value]


def _parse_values(value):
    """Validate the numeric sample used for automatic breaks; returns a flat float array."""
    if value is None:
        return None
    if isinstance(value, (str, bytes, dict)):
        raise RenderConfigError('values must be a flat sequence of numbers')
    try:
        array = np.asarray(value, dtype=float).ravel()
    except (TypeError, ValueError) as exc:
        raise RenderConfigError('values must be a flat sequence of numbers') from exc
    if array.size == 0:
        raise RenderConfigError('values must hold at least one number')
    return array


def _override_entries(given, default, name):
    """User-provided per-class entries (labels or colours), checked against the class count."""
    if given is None:
        return list(default)
    if len(given) != len(default):
        raise RenderConfigError('%s must have %d entries (one per class), got %d' % (name, len(default), len(given)))
    return list(given)


def _labels_for_breaks(breaks):
    return ['%s\u2013%s' % (_number_text(lower), _number_text(upper))
            for lower, upper in zip(breaks, breaks[1:])]


def _bbox_frame(bbox):
    """Local metric frame (origin at the bbox centre) used to lay out a lon/lat rectangle."""
    min_lon, min_lat, max_lon, max_lat = bbox
    lat0 = min(89.9, max(-89.9, (min_lat + max_lat) / 2.0))
    return ((min_lon + max_lon) / 2.0, lat0,
            math.cos(math.radians(lat0)) * METRES_PER_DEGREE_LON, METRES_PER_DEGREE_LAT)


def _bbox_ring(bbox, frame):
    """Rectangle ring of a lon/lat bbox in the local metric ``frame``."""
    lon0, lat0, kx, ky = frame
    points = [(bbox[0], bbox[1]), (bbox[2], bbox[1]), (bbox[2], bbox[3]), (bbox[0], bbox[3]), (bbox[0], bbox[1])]
    return [((lon - lon0) * kx, (lat - lat0) * ky) for lon, lat in points]


def _to_lon_lat(x, y, frame):
    lon0, lat0, kx, ky = frame
    return (lon0 + x / kx, lat0 + y / ky)


def _landcover_note(system, canonical, english, presets):
    """Default source note of a land-cover figure, named after the T04 system table."""
    entry = presets.load_presets()['landcover_systems'].get(canonical)
    if english:
        return 'Data source: %s' % (entry['name_en'] if entry else system)
    return '数据来源：%s' % (entry['name_zh'] if entry else system)


def _generic_source(spec, data):
    """Default source note when neither the request nor a thematic preset names the data."""
    if data['source'] == 'cloud':
        meta = data['cloud_meta'] if isinstance(data['cloud_meta'], dict) else {}
        what = str(meta.get('collection') or spec['cloud_request']['dataset_kind'])
        return ('Data source: %s (STAC/COG cloud access)' % what if spec['english']
                else '数据来源：%s（云端 STAC/COG 按需裁剪）' % what)
    name = Path(spec['data_path']).name
    return 'Data source: %s' % name if spec['english'] else '数据来源：%s' % name


def _default_crs_note(spec, data):
    """Default CRS note: the project standard, or the CRS a cloud raster was reprojected to."""
    target = spec['cloud_request'].get('target_crs') if data['source'] == 'cloud' else None
    if target is None:
        return CRS_NOTE_EN if spec['english'] else CRS_NOTE_ZH
    text = 'WKID %d' % target if _is_int(target) else str(target)
    return 'Coordinate system: %s' % text if spec['english'] else '坐标系：%s' % text


def _sample_raster(path, limit=65536):
    """Band-1 values of a local raster, read lazily through GDAL, for automatic breaks.

    The band is read as a down-sampled array of at most about ``limit`` cells; NoData and non-finite
    cells are dropped.  Raises RenderConfigError when the file is missing, GDAL is not importable or
    the file cannot be read as a raster.
    """
    if not os.path.isfile(str(path)):
        raise RenderConfigError('values or breaks are required: %r is not a local file to sample' % path)
    try:
        from osgeo import gdal  # delayed import: only automatic breaks from a local raster need it
    except ImportError as exc:
        raise RenderConfigError('values or breaks are required: osgeo.gdal is not importable to sample %r'
                                % path) from exc
    dataset, quiet = None, False
    try:
        gdal.PushErrorHandler('CPLQuietErrorHandler')
        quiet = True
        dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
        if dataset is None or dataset.RasterCount < 1:
            raise ValueError('the file is not a raster')
        band = dataset.GetRasterBand(1)
        width, height = band.XSize, band.YSize
        if width < 1 or height < 1:
            raise ValueError('the raster is empty')
        step = max(1, int(math.ceil(math.sqrt(width * height / float(limit)))))
        array = band.ReadAsArray(buf_xsize=max(1, width // step), buf_ysize=max(1, height // step))
        if array is None:
            raise ValueError('band 1 could not be read')
        values = np.asarray(array, dtype=float).ravel()
        keep = np.isfinite(values)
        nodata = band.GetNoDataValue()
        if nodata is not None and math.isfinite(float(nodata)):
            keep &= values != float(nodata)
        values = values[keep]
        if values.size == 0:
            raise ValueError('the raster holds no data cells')
        return values
    except RenderError:
        raise
    except Exception as exc:
        raise RenderConfigError('values or breaks are required: %r could not be sampled (%s)' % (path, exc)) from exc
    finally:
        dataset = None
        if quiet:
            gdal.PopErrorHandler()


def _raster_geometry(path):
    """Footprint rectangle of a local raster, read lazily through GDAL, for the layout stage.

    Returns ``None`` when the file is not a readable raster or GDAL is unavailable.  A geographic
    raster is converted to a local metric frame (``frame`` kept for the inverse, so the extent can be
    handed to ArcGIS as WGS 1984); a projected raster keeps its native units and carries the WKT of
    its CRS; a raster without a usable CRS keeps its native units without a reference.
    """
    if not _is_raster_path(path) or not os.path.isfile(str(path)):
        return None
    try:
        from osgeo import gdal, osr  # delayed import: only the footprint of a local raster needs it
        gdal.PushErrorHandler('CPLQuietErrorHandler')
        try:
            dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
            if dataset is None:
                return None
            width, height, transform = dataset.RasterXSize, dataset.RasterYSize, dataset.GetGeoTransform()
            if width < 1 or height < 1 or transform is None:
                return None
            x_values = (transform[0], transform[0] + transform[1] * width)
            y_values = (transform[3], transform[3] + transform[5] * height)
            bbox = (min(x_values), min(y_values), max(x_values), max(y_values))
            srs = osr.SpatialReference()
            srs.ImportFromWkt(dataset.GetProjection() or '')
            if srs.IsGeographic() and -180.0 <= bbox[0] < bbox[2] <= 180.0 and -90.0 <= bbox[1] < bbox[3] <= 90.0:
                frame = _bbox_frame(bbox)
                return {'ring': _bbox_ring(bbox, frame), 'frame': frame, 'wkt': None}
            ring = [(bbox[0], bbox[1]), (bbox[2], bbox[1]), (bbox[2], bbox[3]), (bbox[0], bbox[3]), (bbox[0], bbox[1])]
            return {'ring': ring, 'frame': None, 'wkt': srs.ExportToWkt() if srs.IsProjected() else None}
        finally:
            gdal.PopErrorHandler()
    except Exception:                      # best effort only: the layout falls back to a default shape
        return None


def _import_arcpy():
    """Import ArcPy lazily; only headless mode needs it."""
    try:
        import arcpy  # noqa: F401
    except ImportError as exc:
        raise RenderError('headless mode needs arcpy (run it with the ArcGIS Pro Python) or an injected '
                          'arcpy_module') from exc
    return arcpy


def _required(arcpy_module, *names):
    """Callable ``arcpy_module.<names...>`` or a clear RenderError."""
    current = arcpy_module
    walked = []
    for name in names:
        walked.append(name)
        current = getattr(current, name, None)
        if current is None:
            raise RenderError('arcpy_module.%s is missing' % '.'.join(walked))
    if not callable(current):
        raise RenderError('arcpy_module.%s is not callable' % '.'.join(walked))
    return current


def _call0(function, *arguments):
    """Call ``function(*arguments)`` when it is callable, else return None."""
    return function(*arguments) if callable(function) else None


def _list(value):
    """Items of a listable ArcPy result; ``None`` or an uniterable result gives an empty list."""
    if value is None:
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _list_elements(layout, element_type):
    """``layout.listElements(element_type)``, tolerant to fakes that take no argument."""
    function = getattr(layout, 'listElements', None)
    if not callable(function):
        return []
    try:
        return _list(function(element_type))
    except TypeError:
        return [element for element in _list(function())
                if str(getattr(element, 'elementType', element_type)) == element_type]


def _remove_basemap_layers(map_object):
    """Remove the default basemap layers of a freshly created map; returns their names."""
    remove = getattr(map_object, 'removeLayer', None)
    if not callable(remove):
        return []
    removed = []
    for layer in _list(_call0(getattr(map_object, 'listLayers', None))):
        if getattr(layer, 'isBasemapLayer', False) is True:
            remove(layer)
            removed.append(str(getattr(layer, 'name', 'basemap')))
    return removed


def _final_name(result, default, key):
    """Name ArcGIS Pro finally adopted (Pro renames duplicates), or the planned name."""
    if isinstance(result, dict) and _nonempty_text(result.get(key)):
        return result[key].strip()
    return default


def _recommended_has_hillshade(water_context):
    """True when the water/basemap engine recommends a World Hillshade layer."""
    if not isinstance(water_context, dict):
        return False
    for basemap in water_context.get('recommended_basemaps') or []:
        if not isinstance(basemap, dict):
            continue
        text = ('%s %s' % (basemap.get('name') or '', basemap.get('url') or '')).lower()
        if 'hillshade' in text:
            return True
    return False


def _effective_style_blend_mode(spec, water_context):
    """Explicit request override, else Multiply for an auto World Hillshade stack."""
    explicit = spec.get('blend_mode')
    if explicit is not None:
        return explicit
    if spec.get('auto_basemap') and _recommended_has_hillshade(water_context):
        return 'multiply'
    return None


def _style_arguments(classification, map_name, layer_name, blend_mode=None):
    """Map a plan classification to the exact ``ProHttpBridgeClient.style_layer`` arguments."""
    classification = classification or {}
    if classification.get('kind') == 'unique_values':
        arguments = {
            'map_name': map_name,
            'layer_name': layer_name,
            'style_kind': 'raster_unique',
            'unique_values': classification.get('unique_values') or [],
            'resampling': 'nearest',
        }
    else:
        arguments = {
            'map_name': map_name,
            'layer_name': layer_name,
            'style_kind': 'raster_classify',
            'breaks': classification.get('breaks') or [],
            'labels': classification.get('class_labels') or [],
            'colors': classification.get('colors') or [],
            'resampling': 'bilinear',
        }
    if blend_mode is not None:
        arguments['blend_mode'] = blend_mode
    return arguments


def _live_data_extent(layout):
    """Map-coordinate camera extent for ArcGIS Pro, or None to let Pro zoom to the layer.

    ``sample_kind`` and ``default_rectangle`` carry synthetic coordinates, while ``bbox_wgs84``
    (including cloud requests that may reproject to a target CRS) is laid out in a local
    origin-centred metric frame.  Passing those coordinates to Pro would point the camera away
    from the real layer, so ``None`` delegates zooming to ``map.CalculateFullExtent()``.
    """
    if not isinstance(layout, dict):
        return None
    basis = layout.get('extent_basis')
    if basis in ('default_rectangle', 'sample_kind', 'bbox_wgs84'):
        return None
    extent = layout.get('extent') if isinstance(layout.get('extent'), dict) else {}
    if basis == 'raster_footprint' and extent.get('wgs84'):
        return list(extent['wgs84'])
    raw = layout.get('data_extent')
    return list(raw) if raw is not None else None


def _assemble_arguments(plan, layout, texts, map_name, layout_name):
    """Exact arguments of the native academic-layout assembly endpoint."""
    layout = layout or {}
    texts = texts or {}
    return {
        'layout_name': layout_name,
        'map_name': map_name,
        'title': plan['title'],
        'english': bool(plan['english']),
        'font': plan['font'],
        'latin_font': plan.get('latin_font', LATIN_FONT),
        'legend_title': texts.get('legend_title', ''),
        'source_note': texts.get('source_note', ''),
        'crs_note': texts.get('crs_note', ''),
        'frame_rect': list(plan['frame_rect']),
        'data_extent': _live_data_extent(layout),
        'placements': layout['placements'],
        'double_neatline': True,
        'graticule': True,
        'open_view': bool(plan['open_view']),
    }


def _cim_create(arcpy, class_name):
    """New CIM object of ``class_name`` through ``arcpy.cim.CreateCIMObjectFromClassName``."""
    create = _required(arcpy, 'cim', 'CreateCIMObjectFromClassName')
    try:
        return create(class_name, CIM_VERSION)
    except TypeError:
        return create(class_name)


def _cim_color(arcpy, rgb):
    color = _cim_create(arcpy, 'CIMRGBColor')
    color.values = [int(channel) for channel in rgb] + [100]
    return color


def _build_colorizer(arcpy, cim):
    """CIM raster colorizer (unique values or classified) for the classes of the plan."""
    if cim['type'] == 'CIMRasterUniqueValueColorizer':
        colorizer = _cim_create(arcpy, 'CIMRasterUniqueValueColorizer')
        colorizer.fieldName = cim['field']
        colorizer.useDefaultColor = False
        group = _cim_create(arcpy, 'CIMRasterUniqueValueGroup')
        classes = []
        for item in cim['classes']:
            entry = _cim_create(arcpy, 'CIMRasterUniqueValueClass')
            entry.values = [str(item['values'][0])]
            entry.label = item['label']
            entry.color = _cim_color(arcpy, item['rgb'])
            entry.editable = True
            entry.visible = True
            classes.append(entry)
        group.classes = classes
        colorizer.groups = [group]
        return colorizer
    colorizer = _cim_create(arcpy, 'CIMRasterClassifyColorizer')
    colorizer.field = cim['field']
    colorizer.minimumBreak = float(cim['minimum_break'])
    colorizer.classificationMethod = 'Manual'
    breaks = []
    for item in cim['classes']:
        entry = _cim_create(arcpy, 'CIMRasterClassBreak')
        entry.upperBound = float(item['upper_bound'])
        entry.label = item['label']
        entry.color = _cim_color(arcpy, item['rgb'])
        breaks.append(entry)
    colorizer.classBreaks = breaks
    return colorizer


# ---------------------------------------------------------------------------
# renderer
# ---------------------------------------------------------------------------

class StandaloneAcademicRenderer:
    """Plan, drive and export a publication-grade academic map from one request dictionary.

    Parameters
    ----------
    bridge_client : object | None
        Client of the running ArcGIS Pro bridge, normally
        ``pro_http_bridge.ProHttpBridgeClient``.  Only ``render_live`` needs it; any object exposing
        the eight methods ``ensure_project``, ``create_map``, ``add_layer``, ``style_layer``,
        ``create_layout``, ``assemble_academic_layout``, ``export_layout`` and ``save_project``
        with the bridge client signatures works.
    cloud_engine : object | None
        Anything exposing ``CloudDataEngine.fetch(dataset_kind, bbox_wgs84, year=, target_crs=,
        resolution_m=)``.  When it is None and a request carries ``cloud_request``, a
        ``cloud_data_engine.CloudDataEngine`` with its cache below the system temp directory is
        created on first use.
    default_dpi : float
        Resolution used when a request has no ``export_dpi``.  Must be a positive number.

    Raises
    ------
    RenderConfigError
        For an invalid ``default_dpi``.
    """

    def __init__(self, bridge_client=None, cloud_engine=None, default_dpi=300):
        if not _is_number(default_dpi) or default_dpi <= 0:
            raise RenderConfigError('default_dpi must be a positive number, got %r' % (default_dpi,))
        self.bridge_client = bridge_client
        self.cloud_engine = cloud_engine
        self.default_dpi = float(default_dpi)
        self._owned_cloud_engine = None

    # ------------------------------------------------------------------ entry points ------
    def render(self, request, mode='plan', **kwargs):
        """Dispatch to :meth:`build_plan`, :meth:`render_live` or :meth:`render_headless`.

        ``mode`` is one of ``'plan'``, ``'live'``, ``'headless'`` (case-insensitive).  ``kwargs`` go
        to the chosen mode; ``'headless'`` needs ``template_aprx`` and ``output_aprx``.  Raises
        RenderConfigError for any other mode, a missing keyword argument or keyword arguments given
        with ``'plan'``.
        """
        if not isinstance(mode, str) or mode.strip().lower() not in MODES:
            raise RenderConfigError('mode must be one of %s, got %r' % (', '.join(MODES), mode))
        mode = mode.strip().lower()
        if mode == 'plan':
            if kwargs:
                raise RenderConfigError("mode 'plan' takes no keyword arguments, got %s" % ', '.join(sorted(kwargs)))
            return self.build_plan(request)
        if mode == 'live':
            return self.render_live(request, **kwargs)
        missing = [name for name in ('template_aprx', 'output_aprx') if name not in kwargs]
        if missing:
            raise RenderConfigError("mode 'headless' needs %s" % ' and '.join(missing))
        return self.render_headless(request, **kwargs)

    # ---------------------------------------------------------------------- plan ----------
    def build_plan(self, request):
        """Build the deterministic, JSON-serialisable blueprint of one figure.

        The plan chains every offline stage: request validation, data resolution (local path or
        ``cloud_engine.fetch``), classification (land-cover table or T01 breaks + T04 palette),
        layout (T05) and QA (T04).  ArcGIS Pro is never contacted.

        Returns a dict with ``title``, ``english``, ``font``, ``page_mm``, ``frame_rect``,
        ``export_dpi``, ``data_path``, ``cloud_meta``, ``classification``, ``layout``, ``qa_report``,
        ``qa_markdown`` and the ordered ``live_steps``, plus the names and notes the live and
        headless modes need.  Tuples are lists and NumPy values are plain numbers, so the plan can be
        dumped with ``json.dumps`` unchanged.

        Raises
        ------
        RenderConfigError
            For an invalid request: missing title or data, unknown keys or topics, inconsistent
            overrides, a frame that does not fit the page ...
        RenderError
            When the cloud engine cannot deliver the requested raster.
        """
        spec = self._parse_request(request)
        data = self._resolve_data(spec)
        spec['data_path'] = data['data_path']       # a cloud request only knows its path after the fetch
        classification = self._classify(spec)
        layout = self._layout(spec)
        water_context = self._water_context(spec, layout)
        style_blend_mode = _effective_style_blend_mode(spec, water_context)
        texts = self._texts(spec, classification, data)
        layout['qa_layout_meta']['page_mm'] = list(spec['page_mm'])
        qa_spec = {
            'export_dpi': spec['export_dpi'],
            'title': spec['title'],
            'english': spec['english'],
            'font': spec['font'],
            'latin_font': spec['font'] if spec['english'] else LATIN_FONT,
            'journal': True,
            'legend_title': texts['legend_title'],
            'source_note': texts['source_note'],
            'crs_note': texts['crs_note'],
            'breaks': classification['breaks'],
            'class_labels': classification['class_labels'],
            'colors': classification['colors'],
            'unique_values': classification['unique_values'],
        }
        qa = _module('map_qa_checker')
        qa_report = qa.run_map_qa(qa_spec, layout['qa_layout_meta'])
        plan = {
            'title': spec['title'],
            'english': spec['english'],
            'font': spec['font'],
            'latin_font': LATIN_FONT,
            'page_mm': list(spec['page_mm']),
            'frame_rect': list(spec['frame_rect']),
            'export_dpi': spec['export_dpi'],
            'data_path': data['data_path'],
            'data_source': data['source'],
            'cloud_meta': data['cloud_meta'],
            'map_name': spec['map_name'],
            'layout_name': spec['layout_name'],
            'layer_name': spec['layer_name'],
            'template': spec['template'],
            'template_pagx': spec['template_pagx'],
            'template_style': spec['template_style'],
            'auto_basemap': spec['auto_basemap'],
            'blend_mode': style_blend_mode,
            'style_blend_mode': style_blend_mode,
            'water_context': water_context,
            'output_path': spec['output_path'],
            'open_view': spec['open_view'],
            'save_project': spec['save_project'],
            'classification': classification,
            'layout': layout,
            'legend_title': texts['legend_title'],
            'source_note': texts['source_note'],
            'crs_note': texts['crs_note'],
            'qa_spec': qa_spec,
            'qa_report': qa_report,
            'qa_markdown': qa.format_qa_markdown(qa_report),
            'live_steps': self._live_steps(spec, classification, layout, texts, water_context),
        }
        return _json_safe(plan)

    def _water_context(self, spec, layout):
        """Detect ocean/coastal or inland-lake water context when WGS84 bounds are available."""
        bbox = spec['bbox_wgs84']
        if bbox is None and isinstance(layout, dict):
            extent = layout.get('extent')
            if isinstance(extent, dict) and extent.get('wgs84') is not None:
                bbox = extent['wgs84']
        wc = _module('water_context')
        if bbox is None and spec['data_path'] is not None:
            bbox = wc.bbox_wgs84_from_raster(spec['data_path'])
        if bbox is None:
            return None
        return wc.analyze_water_context(
            bbox,
            raster_path=spec['data_path'],
            landcover_system=spec['landcover_system'],
        )

    # ----------------------------------------------------------------------- live ----------
    def render_live(self, request, strict_qa=True, create_project_if_missing=False, aprx_path=None,
                    require_academic_endpoints=True):
        """Build the plan and drive the running ArcGIS Pro UI through the bridge client.

        Eight steps are sent in order: ``ensure_project``, ``create_map``, ``add_layer``,
        ``style_layer``, ``create_layout``, ``assemble_academic_layout``, ``export_layout`` (only
        with ``output_path``) and ``save_project`` (when requested).  The style step maps a
        graduated classification to ``raster_classify`` (breaks/labels/colors + bilinear) and a
        land-cover classification to ``raster_unique`` (unique_values + nearest).

        With ``strict_qa=True`` a failed QA report raises :class:`QABlockedError` before the client
        is called at all.  With ``require_academic_endpoints=False`` an older lightweight client
        that lacks ``style_layer`` / ``assemble_academic_layout`` skips only the missing academic
        steps; the default ``True`` enforces the complete eight-step live pipeline.

        Parameters
        ----------
        request : dict
            See the module docstring.
        strict_qa : bool
            Stop on a failed QA report.
        create_project_if_missing : bool
            Passed to ``ensure_project``: create a project when Pro is on its start page.
        aprx_path : str | None
            Project to open when none is open.
        require_academic_endpoints : bool
            Enforce ``style_layer`` and ``assemble_academic_layout`` (default True).

        Returns
        -------
        dict
            ``mode='live'``, ``ok=True``, ``output_path``, ``qa_passed``, ``qa_score``, ``plan``,
            ``bridge_results`` (step name -> bridge data), ``steps_completed``, ``map_name``,
            ``layout_name`` and ``elapsed_ms``.

        Raises
        ------
        QABlockedError, RenderConfigError
            As described above, and when no ``bridge_client`` was injected.
        pro_http_bridge.ProBridgeError
            Bridge failures are passed through unchanged, e.g. ``NoOpenProjectError`` when Pro is on
            its start page and neither ``aprx_path`` nor ``create_project_if_missing`` is given.
        RenderError
            Any other failure of the bridge client.
        """
        strict_qa = _switch(strict_qa, 'strict_qa')
        create_if_missing = _switch(create_project_if_missing, 'create_project_if_missing')
        require_academic = _switch(require_academic_endpoints, 'require_academic_endpoints')
        if aprx_path is not None and not _nonempty_text(aprx_path):
            raise RenderConfigError('aprx_path must be a non-empty string or None')
        started = time.perf_counter()
        plan = self.build_plan(request)
        self._enforce_qa(plan, strict_qa)
        client = self.bridge_client
        if client is None:
            raise RenderConfigError('render_live needs a bridge_client: inject a pro_http_bridge.'
                                    'ProHttpBridgeClient connected to the running ArcGIS Pro')
        academic_methods = {}
        for name in ('style_layer', 'assemble_academic_layout'):
            method = getattr(client, name, None)
            if require_academic and not callable(method):
                raise RenderConfigError('bridge_client has no callable %s(); the complete 8-step '
                                        'academic live pipeline requires it (set '
                                        'require_academic_endpoints=False only for an old client)' % name)
            academic_methods[name] = callable(method)
        output_path = plan['output_path']
        if output_path is not None:
            _ensure_parent(output_path)
        results, completed = {}, []
        map_name, layout_name, layer_name = plan['map_name'], plan['layout_name'], plan['layer_name']
        descriptions = self._step_descriptions(plan)
        try:
            aprx = aprx_path.strip() if aprx_path is not None else None
            results['ensure_project'] = self._call_step(
                client, 'ensure_project', descriptions['ensure_project'], aprx_path=aprx,
                create_if_missing=create_if_missing)
            completed.append('ensure_project')
            results['create_map'] = self._call_step(
                client, 'create_map', descriptions['create_map'], plan['map_name'],
                clear_default_basemaps=True)
            completed.append('create_map')
            map_name = _final_name(results['create_map'], plan['map_name'], 'map')
            basemaps_loaded = []
            if plan.get('auto_basemap') and isinstance(plan.get('water_context'), dict):
                recommended = plan['water_context'].get('recommended_basemaps') or []
                for basemap in recommended:
                    bm_result = self._call_step(
                        client, 'add_layer',
                        '[2.5/8] 正在按水体环境自动加载底图: %s' % basemap['name'],
                        map_name, basemap['url'], layer_name=basemap['name'], visible=True,
                        transparency=basemap.get('transparency'),
                        blend_mode=basemap.get('blend_mode'))
                    basemaps_loaded.append({'name': basemap['name'], 'result': bm_result})
                if basemaps_loaded:
                    results['auto_basemaps'] = basemaps_loaded
            results['add_layer'] = self._call_step(
                client, 'add_layer', descriptions['add_layer'], map_name, plan['data_path'],
                layer_name=plan['layer_name'], visible=True)
            completed.append('add_layer')
            layer_name = _final_name(results['add_layer'], plan['layer_name'], 'layer')
            if not layer_name and plan['data_path']:
                layer_name = Path(plan['data_path']).stem
            if academic_methods['style_layer']:
                style_args = _style_arguments(
                    plan['classification'], map_name, layer_name,
                    blend_mode=plan.get('style_blend_mode'))
                results['style_layer'] = self._call_step(
                    client, 'style_layer', descriptions['style_layer'], **style_args)
                completed.append('style_layer')
            results['create_layout'] = self._call_step(
                client, 'create_layout', descriptions['create_layout'], plan['layout_name'],
                width_mm=plan['page_mm'][0], height_mm=plan['page_mm'][1],
                open_view=plan['open_view'], template_pagx=plan['template_pagx'])
            completed.append('create_layout')
            layout_name = _final_name(results['create_layout'], plan['layout_name'], 'layout')
            if academic_methods['assemble_academic_layout']:
                texts = {'legend_title': plan['legend_title'], 'source_note': plan['source_note'],
                         'crs_note': plan['crs_note']}
                assemble_args = _assemble_arguments(plan, plan['layout'], texts,
                                                    map_name, layout_name)
                results['assemble_academic_layout'] = self._call_step(
                    client, 'assemble_academic_layout', descriptions['assemble_academic_layout'],
                    template_style=plan['template_style'], **assemble_args)
                completed.append('assemble_academic_layout')
            if output_path is not None:
                results['export_layout'] = self._call_step(
                    client, 'export_layout', descriptions['export_layout'], layout_name,
                    output_path, dpi=plan['export_dpi'])
                completed.append('export_layout')
            if plan['save_project']:
                results['save_project'] = self._call_step(
                    client, 'save_project', descriptions['save_project'])
                completed.append('save_project')
        except (RenderError, _module('pro_http_bridge').ProBridgeError):
            raise
        except Exception as exc:
            enabled = [step['name'] for step in plan['live_steps'] if step['enabled']]
            enabled = [name for name in enabled
                       if name not in ('style_layer', 'assemble_academic_layout')
                       or academic_methods.get(name)]
            pending = [name for name in enabled if name not in completed]
            raise RenderError('live step %s failed: %s'
                              % (pending[0] if pending else 'unknown', exc)) from exc
        return _json_safe({
            'mode': 'live',
            'ok': True,
            'output_path': output_path,
            'qa_passed': bool(plan['qa_report']['passed']),
            'qa_score': float(plan['qa_report']['score']),
            'plan': plan,
            'bridge_results': results,
            'steps_completed': completed,
            'map_name': map_name,
            'layout_name': layout_name,
            'elapsed_ms': _elapsed_ms(started),
        })

    # ------------------------------------------------------------------- headless ----------
    def render_headless(self, request, template_aprx, output_aprx, strict_qa=True, arcpy_module=None):
        """Build the plan and render it into a copy of a template project with ArcPy.

        After the plan and the QA gate, ``template_aprx`` is copied to ``output_aprx`` and the copy is
        edited step by step: the map (found by ``map_name`` or created) receives the data layer
        (found by ``layer_name`` / data path or added), the CIM colorizer of the plan, the map-frame
        camera is set to ``layout['data_extent']``, the title / source / CRS / legend text elements
        are updated, the layout is exported as PNG at ``export_dpi`` (when ``output_path`` is given)
        and the project is saved.  With ``strict_qa=True`` nothing is copied when the QA report fails.

        Parameters
        ----------
        request : dict
            See the module docstring.
        template_aprx, output_aprx : str
            Existing template project and the project to write; they must differ.
        strict_qa : bool
            Stop on a failed QA report.
        arcpy_module : object | None
            ArcPy, or anything that behaves like the pieces used here (``mp.ArcGISProject``,
            ``cim.CreateCIMObjectFromClassName``, ``management.MakeRasterLayer`` /
            ``MakeFeatureLayer``, ``Extent``, ``SpatialReference``).  Imported lazily when None.

        Returns
        -------
        dict
            ``mode='headless'``, ``ok=True``, ``output_aprx``, ``output_path``, ``qa_passed``,
            ``qa_score``, ``plan``, ``applied_steps`` (names of the steps that were applied),
            ``step_details`` (name -> short description, including skipped steps) and ``elapsed_ms``.

        Raises
        ------
        QABlockedError, RenderConfigError
            As for :meth:`render_live`; also when the template is missing or equals the output.
        RenderError
            When ArcPy is not importable or an ArcPy call fails.
        """
        strict_qa = _switch(strict_qa, 'strict_qa')
        if not _nonempty_text(template_aprx):
            raise RenderConfigError('template_aprx must be a non-empty path')
        if not _nonempty_text(output_aprx):
            raise RenderConfigError('output_aprx must be a non-empty path')
        started = time.perf_counter()
        plan = self.build_plan(request)
        self._enforce_qa(plan, strict_qa)
        source, target = Path(template_aprx.strip()), Path(output_aprx.strip())
        if not source.is_file():
            raise RenderConfigError('template_aprx does not exist: %s' % source)
        if _same_path(source, target):
            raise RenderConfigError('output_aprx must differ from template_aprx (the template is kept)')
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError as exc:
            raise RenderError('template could not be copied to %s: %s' % (target, exc)) from exc
        arcpy = arcpy_module if arcpy_module is not None else _import_arcpy()
        applied, details, project, stage = [], {}, None, 'open_project'
        try:
            project = _required(arcpy, 'mp', 'ArcGISProject')(str(target))
            applied.append('open_project')
            details['open_project'] = str(target)
            stage = 'map'
            map_object = self._find_map(project, plan, applied, details)
            stage = 'layer'
            layer = self._find_layer(arcpy, map_object, plan, applied, details)
            stage = 'apply_symbology'
            self._apply_symbology(arcpy, layer, plan, applied, details)
            stage = 'layout'
            layout = self._find_layout(project, plan, applied, details)
            stage = 'apply_camera'
            self._apply_camera(arcpy, layout, map_object, plan, applied, details)
            stage = 'apply_texts'
            self._apply_texts(layout, plan, applied, details)
            if plan['output_path'] is not None:
                stage = 'export_png'
                _ensure_parent(plan['output_path'])
                layout.exportToPNG(plan['output_path'], resolution=_dpi_int(plan['export_dpi']))
                applied.append('export_png')
                details['export_png'] = '%s @ %s DPI' % (plan['output_path'], plan['export_dpi'])
            stage = 'save'
            if not callable(getattr(project, 'save', None)):
                raise RenderError('the project object returned by ArcGISProject has no save() method')
            project.save()
            applied.append('save')
            details['save'] = str(target)
        except RenderError:
            raise
        except Exception as exc:
            raise RenderError('headless step %s failed: %s' % (stage, exc)) from exc
        finally:
            close = getattr(project, 'close', None)
            if callable(close):
                try:
                    close()
                except Exception as exc:          # releasing the file handle is best effort only
                    details['close'] = 'project could not be closed: %s' % exc
        return _json_safe({
            'mode': 'headless',
            'ok': True,
            'output_aprx': str(target),
            'output_path': plan['output_path'],
            'qa_passed': bool(plan['qa_report']['passed']),
            'qa_score': float(plan['qa_report']['score']),
            'plan': plan,
            'applied_steps': applied,
            'step_details': details,
            'elapsed_ms': _elapsed_ms(started),
        })

    # --------------------------------------------------------------- QA gate and steps ------
    @staticmethod
    def _enforce_qa(plan, strict_qa):
        """Raise :class:`QABlockedError` when ``strict_qa`` is set and the plan failed QA."""
        if strict_qa and not plan['qa_report']['passed']:
            raise QABlockedError(plan['qa_report'])

    @staticmethod
    def _live_steps(spec, classification=None, layout=None, texts=None, water_context=None):
        """The eight bridge steps in order, with endpoint, arguments and whether they run."""
        output_path = spec['output_path']
        fallback_layer = spec['layer_name']
        if not fallback_layer and spec['data_path']:
            fallback_layer = Path(spec['data_path']).stem
        blend_mode = _effective_style_blend_mode(spec, water_context)
        style_args = _style_arguments(classification, spec['map_name'], fallback_layer,
                                      blend_mode=blend_mode)
        assemble_args = _assemble_arguments(spec, layout, texts, spec['map_name'], spec['layout_name'])
        steps = [
            {'step': 1, 'name': 'ensure_project', 'endpoint': '/project/ensure', 'method': 'POST',
             'arguments': {'aprx_path': None, 'create_if_missing': False}, 'enabled': True,
             'description': 'Make sure ArcGIS Pro has an open project (409 NO_OPEN_PROJECT otherwise).'},
            {'step': 2, 'name': 'create_map', 'endpoint': '/map/create', 'method': 'POST',
             'arguments': {'name': spec['map_name'], 'clear_default_basemaps': True}, 'enabled': True,
             'description': 'Create the map without the default basemap layers.'},
            {'step': 3, 'name': 'add_layer', 'endpoint': '/map/add_layer', 'method': 'POST',
             'arguments': {'map_name': spec['map_name'], 'data_path': spec['data_path'],
                           'layer_name': spec['layer_name'], 'visible': True}, 'enabled': True,
             'description': 'Add the data as the first, visible layer of the map.'},
            {'step': 4, 'name': 'style_layer', 'endpoint': '/layer/style', 'method': 'POST',
             'arguments': style_args, 'enabled': True,
             'description': 'Apply raster classification or unique-value symbology to the live layer.'},
            {'step': 5, 'name': 'create_layout', 'endpoint': '/layout/create', 'method': 'POST',
             'arguments': {'name': spec['layout_name'], 'width_mm': spec['page_mm'][0],
                           'height_mm': spec['page_mm'][1], 'open_view': spec['open_view'],
                           'template_pagx': spec.get('template_pagx')}, 'enabled': True,
             'description': 'Create the layout and open it in the Pro UI when open_view is set.'},
            {'step': 6, 'name': 'assemble_academic_layout', 'endpoint': '/layout/assemble_academic',
             'method': 'POST', 'arguments': {**assemble_args,
                                             'template_style': spec.get('template_style')},
             'enabled': True,
             'description': 'Assemble the native double-neatline academic layout in the live Pro UI.'},
            {'step': 7, 'name': 'export_layout', 'endpoint': '/layout/export', 'method': 'POST',
             'arguments': {'layout_name': spec['layout_name'], 'output_path': output_path,
                           'dpi': spec['export_dpi']},
             'enabled': output_path is not None,
             'description': 'Export the layout as a PNG at export_dpi (only with output_path).'},
            {'step': 8, 'name': 'save_project', 'endpoint': '/project/save', 'method': 'POST',
             'arguments': {}, 'enabled': spec['save_project'],
             'description': 'Save the project (only when save_project is True).'},
        ]
        return steps

    @staticmethod
    def _call(client, name, *arguments, **keywords):
        """Call bridge method ``name`` or fail with RenderConfigError when the client lacks it."""
        method = getattr(client, name, None)
        if not callable(method):
            raise RenderConfigError('bridge_client has no callable %s()' % name)
        return method(*arguments, **keywords)

    @staticmethod
    def _accepts_keyword(method, name):
        """Whether ``method`` accepts keyword ``name``; ``None`` when introspection fails."""
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            return None
        for parameter in signature.parameters.values():
            if parameter.kind == inspect.Parameter.VAR_KEYWORD or parameter.name == name:
                return True
        return False

    @classmethod
    def _call_step(cls, client, name, step_desc, *arguments, **keywords):
        """Call a live endpoint with a Chinese progress description.

        Optional academic/template keywords are dropped for lightweight test doubles that do not
        declare them, so older callers keep working while the real bridge receives the full step
        metadata.
        """
        method = getattr(client, name, None)
        if not callable(method):
            raise RenderConfigError('bridge_client has no callable %s()' % name)
        for key in ('step_desc', 'template_pagx', 'template_style', 'transparency', 'blend_mode'):
            if key in keywords and cls._accepts_keyword(method, key) is False:
                keywords.pop(key)
        if step_desc is not None and cls._accepts_keyword(method, 'step_desc') is not False:
            keywords['step_desc'] = step_desc
        return method(*arguments, **keywords)

    @staticmethod
    def _step_descriptions(plan):
        """Human Chinese progress lines for the eight live steps."""
        classes = plan['classification']['classes']
        if plan['classification']['kind'] == 'unique_values':
            style_text = '[4/8] 正在应用土地利用唯一值配色'
        else:
            style_text = '[4/8] 正在应用 %d 级学术分级配色' % classes
        return {
            'ensure_project': '[1/8] 正在确认 ArcGIS Pro 工程',
            'create_map': '[2/8] 正在创建研究区地图',
            'add_layer': '[3/8] 正在加载数据图层',
            'style_layer': style_text,
            'create_layout': '[5/8] 正在创建学术版面',
            'assemble_academic_layout': '[6/8] 正在装配双线图廓、图例与比例尺',
            'export_layout': '[7/8] 正在导出 %s DPI 出版级图件' % plan['export_dpi'],
            'save_project': '[8/8] 正在保存工程',
        }

    # ------------------------------------------------------------ request validation ------
    def _parse_request(self, request):
        """Validate ``request`` and return the fully resolved internal specification."""
        if not isinstance(request, dict):
            raise RenderConfigError('request must be a dict, got %s' % type(request).__name__)
        unknown = sorted(str(key) for key in request if key not in REQUEST_KEYS)
        if unknown:
            raise RenderConfigError('unknown request key(s): %s; allowed: %s'
                                    % (', '.join(unknown), ', '.join(sorted(REQUEST_KEYS))))
        presets = _module('template_presets')
        template_name = request.get('template')
        template = None
        if template_name is not None:
            if not _nonempty_text(template_name):
                raise RenderConfigError('template must be a non-empty string or None')
            try:
                template = presets.get_template(template_name)
            except ValueError as exc:
                raise RenderConfigError(str(exc)) from exc
        template_pagx = request.get('template_pagx')
        if template_pagx is not None and not _nonempty_text(template_pagx):
            raise RenderConfigError('template_pagx must be a non-empty string or None')
        english_default = template['english'] if template is not None else False
        english_value = request.get('english')
        english = _switch(english_default if english_value is None else english_value, 'english')
        font = request.get('font')
        if font is None and template is not None:
            font = template['font']
        if font is not None and not _nonempty_text(font):
            raise RenderConfigError('font must be a non-empty string or None')
        try:
            template_style = presets.build_template_style(
                template['name'] if template is not None else None,
                request.get('template_style'))
        except ValueError as exc:
            raise RenderConfigError('template_style is invalid: %s' % exc) from exc
        dpi = request.get('export_dpi', self.default_dpi)
        if not _is_number(dpi) or dpi <= 0:
            raise RenderConfigError('export_dpi must be a positive number')
        output_path = request.get('output_path')
        if output_path is not None and not _nonempty_text(output_path):
            raise RenderConfigError('output_path must be a non-empty string or None')
        for key in ('legend_title', 'source_note', 'crs_note'):
            if request.get(key) is not None and not isinstance(request[key], str):
                raise RenderConfigError('%s must be a string or None' % key)
        data_path = request.get('data_path')
        if data_path is not None and not _nonempty_text(data_path):
            raise RenderConfigError('data_path must be a non-empty string or None')
        layer_name = request.get('layer_name')
        if layer_name is not None and not _nonempty_text(layer_name):
            raise RenderConfigError('layer_name must be a non-empty string or None')
        topic, landcover = request.get('topic'), request.get('landcover_system')
        for name, value in (('topic', topic), ('landcover_system', landcover)):
            if value is not None and not _nonempty_text(value):
                raise RenderConfigError('%s must be a non-empty string or None' % name)
        if topic is not None and landcover is not None:
            raise RenderConfigError('topic and landcover_system are mutually exclusive')
        classes = request.get('classes')
        if classes is not None and (not _is_int(classes) or classes < 2):
            raise RenderConfigError('classes must be an integer >= 2')
        method = request.get('classify_method', 'auto')
        if not isinstance(method, str) or method.strip().lower() not in CLASSIFY_METHODS:
            raise RenderConfigError('classify_method must be one of %s' % ', '.join(CLASSIFY_METHODS))
        polygons = request.get('polygons')
        if polygons is not None and (isinstance(polygons, (str, bytes, dict))
                                     or not isinstance(polygons, (list, tuple, np.ndarray))):
            raise RenderConfigError('polygons must be a list of rings of (x, y) points or a NumPy array')
        sample_kind = request.get('sample_kind')
        if sample_kind is not None:
            kinds = _module('layout_optimizer').GEOMETRY_TYPES
            if not _nonempty_text(sample_kind) or sample_kind.strip().lower() not in kinds:
                raise RenderConfigError('sample_kind must be one of %s' % ', '.join(kinds))
        cloud = request.get('cloud_request')
        if cloud is not None:
            cloud = self._parse_cloud_request(cloud)
        if data_path is not None and cloud is not None:
            raise RenderConfigError('give either data_path or cloud_request, not both')
        if data_path is None and cloud is None:
            raise RenderConfigError('a figure needs data: give data_path (local) or cloud_request (cloud fetch)')
        bbox = request.get('bbox_wgs84')
        bbox = _parse_bbox(bbox) if bbox is not None else (tuple(cloud['bbox_wgs84']) if cloud else None)
        frame_default = template['frame_rect'] if template is not None else DEFAULT_FRAME_RECT
        page_default = template['page_mm'] if template is not None else DEFAULT_PAGE_MM
        frame_value = request.get('frame_rect')
        page_value = request.get('page_mm')
        frame_rect = _parse_rect(frame_default if frame_value is None else frame_value, 'frame_rect')
        page_mm = _parse_pair(page_default if page_value is None else page_value, 'page_mm')
        if frame_rect[0] + frame_rect[2] > page_mm[0] + 1e-6 or frame_rect[1] + frame_rect[3] > page_mm[1] + 1e-6:
            raise RenderConfigError('frame_rect %s does not fit into page_mm %s' % (list(frame_rect), list(page_mm)))
        options = {}
        for key in ('locator_size', 'legend_size', 'scalebar_size', 'north_arrow_size'):
            options[key] = _parse_pair(request[key], key) if request.get(key) is not None else None
        for key in ('margin', 'pad'):
            value = request.get(key)
            if value is not None and (not _is_number(value) or value <= 0):
                raise RenderConfigError('%s must be a positive number' % key)
            options[key] = value
        data_path = data_path.strip() if data_path is not None else None
        blend_mode = request.get('blend_mode')
        if blend_mode is not None:
            if not isinstance(blend_mode, str) or blend_mode.strip().lower() not in BLEND_MODES:
                raise RenderConfigError('blend_mode must be one of %s or None'
                                        % ', '.join(BLEND_MODES))
            blend_mode = blend_mode.strip().lower()
        auto_basemap = _switch(request.get('auto_basemap', False), 'auto_basemap')
        return {
            'title': _required_text(request, 'title'),
            'english': english,
            'font': font.strip() if font is not None else (FONT_EN if english else FONT_ZH),
            'export_dpi': int(dpi) if float(dpi).is_integer() else float(dpi),
            'output_path': output_path.strip() if output_path is not None else None,
            'map_name': _required_text(request, 'map_name') if 'map_name' in request else DEFAULT_MAP_NAME,
            'layout_name': (_required_text(request, 'layout_name') if 'layout_name' in request
                            else DEFAULT_LAYOUT_NAME),
            'layer_name': layer_name.strip() if _nonempty_text(layer_name) else None,
            'open_view': _switch(request.get('open_view', True), 'open_view'),
            'save_project': _switch(request.get('save_project', True), 'save_project'),
            'topic': topic.strip() if topic is not None else None,
            'landcover_system': landcover.strip() if landcover is not None else None,
            'data_path': data_path,
            'cloud_request': cloud,
            'values': _parse_values(request.get('values')),
            'polygons': polygons,
            'sample_kind': sample_kind.strip().lower() if sample_kind is not None else None,
            'bbox_wgs84': bbox,
            'classes': classes,
            'classify_method': method.strip().lower(),
            'breaks': _parse_breaks(request.get('breaks')),
            'class_labels': _parse_labels(request.get('class_labels')),
            'colors': _parse_colors(request.get('colors')),
            'notes': {key: request.get(key) for key in ('legend_title', 'source_note', 'crs_note')},
            'frame_rect': frame_rect,
            'page_mm': page_mm,
            'template': template['name'] if template is not None else None,
            'template_pagx': template_pagx.strip() if template_pagx else None,
            'template_style': template_style,
            'auto_basemap': auto_basemap,
            'blend_mode': blend_mode,
            'layout_options': options,
        }

    @staticmethod
    def _parse_cloud_request(cloud):
        """Validate ``cloud_request`` and return its normalised copy."""
        if not isinstance(cloud, dict):
            raise RenderConfigError('cloud_request must be a dict')
        unknown = sorted(str(key) for key in cloud if key not in CLOUD_REQUEST_KEYS)
        if unknown:
            raise RenderConfigError('unknown cloud_request key(s): %s; allowed: %s'
                                    % (', '.join(unknown), ', '.join(sorted(CLOUD_REQUEST_KEYS))))
        result = dict(cloud)
        result['dataset_kind'] = _required_text(cloud, 'dataset_kind')
        if cloud.get('bbox_wgs84') is None:
            raise RenderConfigError('cloud_request needs bbox_wgs84')
        result['bbox_wgs84'] = _parse_bbox(cloud['bbox_wgs84'])
        for key in ('year', 'resolution_m'):
            value = cloud.get(key)
            if value is not None and not _is_number(value):
                raise RenderConfigError('cloud_request.%s must be a number or None' % key)
        target = cloud.get('target_crs')
        if target is not None and not (_nonempty_text(target) or _is_int(target)):
            raise RenderConfigError('cloud_request.target_crs must be a WKID, a CRS string or None')
        if cloud.get('force_refresh') is not None and not isinstance(cloud['force_refresh'], bool):
            raise RenderConfigError('cloud_request.force_refresh must be a boolean')
        return result

    # ------------------------------------------------------------------- data stage -------
    def _resolve_data(self, spec):
        """Local path as given, or the raster ``cloud_engine.fetch`` delivers.

        The default layer name (the file stem) is resolved here, once the data path is known.
        """
        if spec['data_path'] is not None:
            source, path, meta = 'local', spec['data_path'], None
        else:
            cloud = spec['cloud_request']
            if spec['landcover_system'] is not None and not cloud['dataset_kind'].lower().startswith('landcover'):
                raise RenderConfigError('landcover_system needs a land-cover dataset, but cloud_request asks for %r'
                                        % cloud['dataset_kind'])
            engine = self.cloud_engine if self.cloud_engine is not None else self._default_cloud_engine()
            fetch = getattr(engine, 'fetch', None)
            if not callable(fetch):
                raise RenderConfigError('cloud_engine must expose a callable fetch(dataset_kind, bbox_wgs84, ...)')
            arguments = {key: cloud[key] for key in ('year', 'target_crs', 'resolution_m')
                         if cloud.get(key) is not None}
            if cloud.get('force_refresh'):
                arguments['force_refresh'] = True
            try:
                result = fetch(cloud['dataset_kind'], cloud['bbox_wgs84'], **arguments)
            except ValueError as exc:        # T03 rejects invalid arguments before any network use
                raise RenderConfigError('cloud request rejected: %s' % exc) from exc
            except Exception as exc:
                raise RenderError('cloud data could not be fetched: %s' % exc) from exc
            if not isinstance(result, dict) or not _nonempty_text(result.get('path')):
                raise RenderError('cloud engine returned no usable raster for %r' % cloud['dataset_kind'])
            source, path, meta = 'cloud', result['path'].strip(), result
        if spec['layer_name'] is None:
            spec['layer_name'] = Path(path).stem or 'GeoCartoLayer'
        return {'source': source, 'data_path': path, 'cloud_meta': meta}

    def _default_cloud_engine(self):
        """Lazily created ``CloudDataEngine`` with its cache below the system temp directory."""
        if self._owned_cloud_engine is None:
            self._owned_cloud_engine = _module('cloud_data_engine').CloudDataEngine(
                Path(tempfile.gettempdir()) / 'geocarto_cloud_cache')
        return self._owned_cloud_engine

    # ------------------------------------------------------------- classification -------
    def _classify(self, spec):
        """Land-cover unique values, or graduated colours from manual / automatic breaks."""
        presets = _module('cartography_presets')
        try:
            if spec['landcover_system'] is not None:
                return self._landcover(spec, presets)
            return self._graduated(spec, presets)
        except RenderError:
            raise
        except (ValueError, presets.PresetError) as exc:
            raise RenderConfigError('classification failed: %s' % exc) from exc
        except Exception as exc:
            raise RenderError('classification failed: %s' % exc) from exc

    @staticmethod
    def _landcover(spec, presets):
        """Unique-value classification from a T04 land-cover table."""
        system = spec['landcover_system']
        if spec['breaks'] is not None:
            raise RenderConfigError('breaks does not apply to landcover_system (the classes are fixed)')
        try:
            table = presets.get_landcover_table(system, english=spec['english'])
        except presets.PresetNotFoundError as exc:
            raise RenderConfigError('unknown landcover_system %r' % system) from exc
        table = [[int(code), str(label), [int(channel) for channel in rgb]] for code, label, rgb in table]
        labels = _override_entries(spec['class_labels'], [row[1] for row in table], 'class_labels')
        colors = _override_entries(spec['colors'], [row[2] for row in table], 'colors')
        unique_values = [[table[index][0], labels[index], list(colors[index])] for index in range(len(table))]
        canonical = LANDCOVER_ALIASES.get(system.lower()) or system.lower().replace('-', '_').replace(' ', '_')
        if canonical not in presets.load_presets()['landcover_systems']:
            canonical = system
        return {
            'kind': 'unique_values',
            'type': 'categorical',
            'category': 'categorical',
            'system': canonical,
            'topic': None,
            'classes': len(unique_values),
            'breaks': None,
            'class_labels': labels,
            'colors': [list(color) for color in colors],
            'unique_values': unique_values,
            'legend_title': 'Land cover class' if spec['english'] else '土地利用类型',
            'unit': '',
            'palette': None,
            'source_note': _landcover_note(system, canonical, spec['english'], presets),
            'method_requested': None,
            'method_used': 'landcover_table',
            'breaks_source': 'preset_table',
            'skewness': None,
            'capped': False,
            'cim': {
                'type': 'CIMRasterUniqueValueColorizer',
                'field': 'Value',
                'classes': [{'values': [row[0]], 'label': row[1], 'rgb': row[2]} for row in unique_values],
            },
        }

    @staticmethod
    def _graduated(spec, presets):
        """Graduated (sequential / diverging) classification from manual or T01 breaks."""
        preset = None
        if spec['topic'] is not None:
            try:
                preset = presets.get_thematic_preset(spec['topic'], english=spec['english'])
            except (ValueError, presets.PresetNotFoundError) as exc:
                raise RenderConfigError('unknown topic %r' % spec['topic']) from exc
        classes = spec['classes'] if spec['classes'] is not None else (
            int(preset['default_classes']) if preset else DEFAULT_CLASSES)
        if spec['breaks'] is not None:
            breaks, labels = list(spec['breaks']), _labels_for_breaks(spec['breaks'])
            method_used, skewness, capped, source = 'manual', None, False, 'manual_breaks'
        else:
            values = spec['values'] if spec['values'] is not None else _sample_raster(spec['data_path'])
            try:
                result = _module('classify_engine').auto_breaks(values, classes=classes,
                                                                method=spec['classify_method'])
            except ValueError as exc:
                raise RenderConfigError('the sample values could not be classified: %s' % exc) from exc
            breaks = [float(value) for value in result['breaks']]
            labels = [str(label) for label in result['labels']]
            method_used, skewness, capped = str(result['method_used']), float(result['skewness']), bool(result['capped'])
            source = 'auto_breaks'
        if len(breaks) < 2 or any(right <= left for left, right in zip(breaks, breaks[1:])):
            raise RenderConfigError('a classification needs at least two classes with strictly increasing breaks '
                                    '(got %s); give values with more variation or explicit breaks' % breaks)
        count = len(breaks) - 1
        labels = _override_entries(spec['class_labels'], labels, 'class_labels')
        palette = preset['palette_name'] if preset else DEFAULT_PALETTE
        if spec['colors'] is None:
            colors = [[int(channel) for channel in rgb] for rgb in presets.sample_palette(palette, count)]
        else:
            if len(spec['colors']) != count:
                raise RenderConfigError('colors must have %d entries (one per class), got %d' % (count, len(spec['colors'])))
            colors = [list(color) for color in spec['colors']]
        return {
            'kind': 'graduated',
            'type': 'graduated',
            'category': preset['category'] if preset else 'sequential',
            'system': None,
            'topic': preset['id'] if preset else None,
            'classes': count,
            'breaks': breaks,
            'class_labels': labels,
            'colors': colors,
            'unique_values': None,
            'legend_title': (preset['legend_title'] if preset else '') or (
                'Value' if spec['english'] else '数值'),
            'unit': (preset['unit'] if preset else '') or '',
            'palette': palette,
            'source_note': (preset['source_note'] if preset else '') or None,
            'method_requested': spec['classify_method'],
            'method_used': method_used,
            'breaks_source': source,
            'skewness': skewness,
            'capped': capped,
            'cim': {
                'type': 'CIMRasterClassifyColorizer',
                'field': 'Value',
                'minimum_break': breaks[0],
                'classes': [{'upper_bound': breaks[index + 1], 'label': labels[index], 'rgb': colors[index]}
                            for index in range(count)],
            },
        }

    # ----------------------------------------------------------------- texts and QA -------
    @staticmethod
    def _texts(spec, classification, data):
        """Legend title, source note and CRS note: request overrides, then defaults."""
        notes = spec['notes']
        source = notes['source_note']
        if source is None:
            source = classification['source_note'] or _generic_source(spec, data)
        crs = notes['crs_note'] if notes['crs_note'] is not None else _default_crs_note(spec, data)
        return {
            'legend_title': notes['legend_title'] if notes['legend_title'] is not None
            else classification['legend_title'],
            'source_note': source,
            'crs_note': crs,
        }

    # --------------------------------------------------------------------- layout ---------
    @staticmethod
    def _layout(spec):
        """Collision-free auxiliary layout (T05) and the extent of the study area."""
        optimizer = _module('layout_optimizer')
        options = {key: value for key, value in spec['layout_options'].items() if value is not None}
        options['frame_rect'] = spec['frame_rect']
        frame, wkt = None, None
        if spec['polygons'] is not None:
            rings, basis = spec['polygons'], 'polygons'
        elif spec['sample_kind'] is not None:
            rings, basis = optimizer.sample_region_polygons(spec['sample_kind']), 'sample_kind'
        elif spec['bbox_wgs84'] is not None:
            frame = _bbox_frame(spec['bbox_wgs84'])
            rings, basis = [_bbox_ring(spec['bbox_wgs84'], frame)], 'bbox_wgs84'
        else:
            # No study-area geometry in the request: use the footprint of the local raster, else a
            # placeholder rectangle so the auxiliary elements can still be arranged.
            geometry = _raster_geometry(spec['data_path']) if spec['data_path'] is not None else None
            if geometry is None:
                rings, basis = [[(0.0, 0.0), (40000.0, 0.0), (40000.0, 30000.0), (0.0, 30000.0), (0.0, 0.0)]], 'default_rectangle'
            else:
                rings, frame, wkt, basis = [geometry['ring']], geometry['frame'], geometry['wkt'], 'raster_footprint'
        try:
            result = optimizer.optimize_journal_layout(rings, **options)
        except ValueError as exc:          # LayoutInputError and friends: the caller's geometry does not fit
            raise RenderConfigError('layout failed: %s' % exc) from exc
        except Exception as exc:
            raise RenderError('layout failed: %s' % exc) from exc
        metrics = dict(result['metrics'])
        metrics.pop('elapsed_ms', None)   # measured time would make two plans of one request differ
        analysis = {key: value for key, value in result['analysis'].items()
                    if key not in ('occupancy_grid', 'rings')}
        x_min, y_min, x_max, y_max = result['data_extent']
        extent = {
            'x_min': x_min, 'y_min': y_min, 'x_max': x_max, 'y_max': y_max,
            'spatial_reference': {
                'bbox_wgs84': 'WGS 1984 geographic (EPSG:4326), derived from bbox_wgs84',
                'raster_footprint': 'the raster footprint',
                'polygons': 'the map units of the input polygons',
                'sample_kind': 'synthetic sample coordinates of layout_optimizer',
                'default_rectangle': 'placeholder (no study-area geometry was given)',
            }[basis],
        }
        if frame is not None:
            extent['wgs84'] = list(_to_lon_lat(x_min, y_min, frame)) + list(_to_lon_lat(x_max, y_max, frame))
        if wkt:
            extent['wkt'] = wkt
        return {
            'geometry_type': result['geometry_type'],
            'aspect_ratio': result['aspect_ratio'],
            'shift_ratio': result['shift_ratio'],
            'data_extent': result['data_extent'],
            'extent_basis': basis,
            'extent': extent,
            'placements': result['placements'],
            'metrics': metrics,
            'qa_layout_meta': dict(result['qa_layout_meta']),
            'baseline_is_legal': result.get('baseline_is_legal'),
            'shift_limits': result.get('shift_limits'),
            'analysis': analysis,
        }

    # ------------------------------------------------------------- headless steps -------
    @staticmethod
    def _find_map(project, plan, applied, details):
        """Map named ``map_name``, or a newly created one without the default basemap layers."""
        wanted = plan['map_name']
        for map_object in _list(_call0(getattr(project, 'listMaps', None))):
            if str(getattr(map_object, 'name', '')) == wanted:
                details['map'] = 'found %r' % wanted
                return map_object
        create = getattr(project, 'createMap', None)
        if not callable(create):
            raise RenderError('the project has no map named %r and ArcGISProject.createMap is unavailable' % wanted)
        try:
            map_object = create(wanted, 'MAP')
        except TypeError:
            map_object = create(wanted)
        applied.append('create_map')
        details['create_map'] = wanted
        removed = _remove_basemap_layers(map_object)
        if removed:
            # Like the live mode (clear_default_basemaps=True): a journal figure has no basemap, and
            # exporting a basemap layer from a standalone process can stall on online tiles.
            details['basemap_layers_removed'] = removed
        return map_object

    @staticmethod
    def _find_layer(arcpy, map_object, plan, applied, details):
        """Layer named ``layer_name`` (or fed by the data path), or a newly added one."""
        wanted, path = plan['layer_name'], plan['data_path']
        for layer in _list(_call0(getattr(map_object, 'listLayers', None))):
            if str(getattr(layer, 'name', '')) == wanted:
                details['layer'] = 'found %r' % wanted
                return layer
            try:
                source = str(getattr(layer, 'dataSource', '') or '')
            except Exception:              # not every layer type supports dataSource
                source = ''
            if source and _same_path(source, path):
                details['layer'] = 'found by data path %r' % source
                return layer
        tool = 'MakeRasterLayer' if _is_raster_path(path) else 'MakeFeatureLayer'
        result = _required(arcpy, 'management', tool)(path, wanted)
        layer = _call0(getattr(result, 'getOutput', None), 0) if result is not None else None
        if layer is None:
            layer = result
        add = getattr(map_object, 'addLayer', None)
        if not callable(add):
            raise RenderError('the map object has no addLayer() method')
        add(layer)
        applied.append('add_layer')
        details['add_layer'] = '%s -> %s' % (path, wanted)
        # The object returned by MakeRasterLayer is not the instance the map owns: edits to its
        # definition would be lost when the project is saved.  Continue with the map's own instance.
        for added in _list(_call0(getattr(map_object, 'listLayers', None))):
            if str(getattr(added, 'name', '')) == wanted:
                return added
        return layer

    @staticmethod
    def _apply_symbology(arcpy, layer, plan, applied, details):
        """Write the plan's classes into the layer definition as a CIM raster colorizer."""
        raster = getattr(layer, 'isRasterLayer', None)
        if not isinstance(raster, bool):
            raster = _is_raster_path(plan['data_path'])
        if not raster:
            details['apply_symbology'] = 'skipped: vector layer (the request classifies raster cells)'
            return
        get_definition = getattr(layer, 'getDefinition', None)
        set_definition = getattr(layer, 'setDefinition', None)
        if not callable(get_definition) or not callable(set_definition):
            raise RenderError('the layer object supports neither getDefinition() nor setDefinition()')
        cim = plan['classification']['cim']
        colorizer = _build_colorizer(arcpy, cim)
        definition = get_definition(CIM_VERSION)
        if hasattr(definition, 'colorizer'):
            definition.colorizer = colorizer
        else:                              # older CIM documents call it renderer
            definition.renderer = colorizer
        set_definition(definition)
        if getattr(layer, 'name', None) != plan['layer_name']:
            try:
                layer.name = plan['layer_name']
            except Exception as exc:      # a read-only name is not fatal
                details['layer_name'] = 'kept, could not be renamed: %s' % exc
        applied.append('apply_symbology')
        details['apply_symbology'] = '%s, %d classes' % (cim['type'], len(cim['classes']))

    @staticmethod
    def _find_layout(project, plan, applied, details):
        """Layout named ``layout_name``, or a newly created one."""
        wanted = plan['layout_name']
        for layout in _list(_call0(getattr(project, 'listLayouts', None))):
            if str(getattr(layout, 'name', '')) == wanted:
                details['layout'] = 'found %r' % wanted
                return layout
        create = getattr(project, 'createLayout', None)
        if not callable(create):
            raise RenderError('the project has no layout named %r and ArcGISProject.createLayout is unavailable'
                             % wanted)
        width, height = plan['page_mm']
        try:
            layout = create(width, height, 'MILLIMETER', wanted)
        except TypeError:
            layout = create(width, height)
        applied.append('create_layout')
        details['create_layout'] = '%s (%s x %s mm)' % (wanted, width, height)
        return layout

    @staticmethod
    def _apply_camera(arcpy, layout, map_object, plan, applied, details):
        """Show the map in the first map frame and set its camera to the study-area extent."""
        extent = plan['layout']['extent']
        if plan['layout']['extent_basis'] == 'default_rectangle':
            details['apply_camera'] = 'skipped: the request gave no study-area geometry'
            return
        frames = _list_elements(layout, 'MAPFRAME_ELEMENT')
        if not frames:
            details['apply_camera'] = 'skipped: the layout has no map frame'
            return
        frame = frames[0]
        shown = getattr(frame, 'map', None)
        if shown is None or str(getattr(shown, 'name', '')) != str(getattr(map_object, 'name', '')):
            frame.map = map_object
        set_extent = getattr(getattr(frame, 'camera', None), 'setExtent', None)
        if not callable(set_extent):
            raise RenderError('the map frame has no camera.setExtent() method')
        if extent.get('wgs84'):
            # geographic data laid out in a local metric frame: hand ArcGIS the real lon/lat
            west, south, east, north = extent['wgs84']
            reference = 4326
        else:
            west, south, east, north = (extent['x_min'], extent['y_min'], extent['x_max'], extent['y_max'])
            reference = extent.get('wkt')
        bounds = (west, south, east, north)
        keywords = {}
        if reference:
            resolved = _call0(getattr(arcpy, 'SpatialReference', None), reference)
            keywords['spatial_reference'] = resolved if resolved is not None else reference
        set_extent(_required(arcpy, 'Extent')(*bounds, **keywords))
        applied.append('apply_camera')
        details['apply_camera'] = 'map %r, extent %s' % (
            plan['map_name'], ', '.join(_number_text(value) for value in bounds))

    @staticmethod
    def _apply_texts(layout, plan, applied, details):
        """Replace the title, source, CRS and legend texts of the layout, matched by name or text."""
        updated = []
        for element in _list_elements(layout, 'TEXT_ELEMENT'):
            haystack = ('%s %s' % (getattr(element, 'name', '') or '', getattr(element, 'text', '') or '')).lower()
            for role, key, pattern in TEXT_ROLES:
                if role not in updated and pattern.search(haystack):
                    element.text = plan[key]
                    updated.append(role)
                    break
        for role, key, _ in TEXT_ROLES:
            if role not in updated:
                details['text_' + role] = 'skipped: no matching text element in the layout'
        if updated:
            applied.append('apply_texts')
            details['apply_texts'] = ', '.join(updated)


def render(request, mode='plan', renderer=None, **kwargs):
    """Module-level entry point: :meth:`StandaloneAcademicRenderer.render` on a fresh renderer.

    ``renderer`` reuses an existing :class:`StandaloneAcademicRenderer`; otherwise one is created
    from the optional keyword arguments ``bridge_client``, ``cloud_engine`` and ``default_dpi``.
    Every other keyword argument goes to the selected mode.
    """
    if renderer is None:
        options = {}
        for name in ('bridge_client', 'cloud_engine', 'default_dpi'):
            if name in kwargs:
                options[name] = kwargs.pop(name)
        renderer = StandaloneAcademicRenderer(**options)
    return renderer.render(request, mode, **kwargs)
