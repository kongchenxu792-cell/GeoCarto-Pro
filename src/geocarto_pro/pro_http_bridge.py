"""Localhost HTTP bridge for live ArcGIS Pro UI editing, client and mock server.

The protocol is intentionally small and transparent: every response is a JSON envelope::

    {"ok": bool, "api_version": "1.0", "data": ..., "error": {...} | None,
     "elapsed_ms": float}

The client only permits loopback hosts (``127.0.0.1``, ``localhost``, ``::1``) so a mistaken
configuration can never send Pro commands to a LAN or Internet address.  ``MockProBridgeServer``
implements the same fourteen endpoints over a real ``ThreadingHTTPServer`` bound to
``127.0.0.1:0``, which makes the whole protocol testable offline and leaves no listening socket
or worker thread behind after ``with`` exits.
"""

import errno
import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

__all__ = [
    'BRIDGE_API_VERSION', 'DEFAULT_HOST', 'DEFAULT_PORT', 'DEFAULT_AGENT_NAME',
    'AGENT_ACTIVE_SECONDS', 'STYLE_KINDS', 'MARKER_STYLES', 'BASEMAP_KINDS', 'RESAMPLINGS',
    'TEMPLATE_STYLE_DEFAULTS',
    'TEMPLATE_STYLE_KEYS',
    'ProBridgeError', 'BridgeNotRunningError', 'NoOpenProjectError', 'BridgeTimeoutError',
    'BridgeCommandError', 'BridgeAuthError',
    'ProHttpBridgeClient', 'MockProBridgeServer',
]

BRIDGE_API_VERSION = '1.0'
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 18765
# Bypass Windows system proxy / WPAD lookup on loopback 127.0.0.1 requests.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
LOOPBACK_HOSTS = frozenset(('127.0.0.1', 'localhost', '::1'))
_AUTH_CODES = frozenset(('AUTH_FAILED', 'UNAUTHORIZED', 'FORBIDDEN', 'INVALID_TOKEN'))
_JSON_HEADERS = {'Content-Type': 'application/json; charset=utf-8'}
STYLE_KINDS = (
    'raster_classify', 'raster_unique', 'raster_stretch', 'polygon_outline',
    'polygon_unique', 'polygon_graduated', 'polygon_hatch', 'point_symbol', 'line_symbol',
)
MARKER_STYLES = ('circle', 'double_circle', 'square', 'triangle', 'diamond', 'star',
                 'cross', 'plus', 'city_seat')
LAYER_POSITIONS = ('top', 'bottom')
BASEMAP_KINDS = ('none', 'world_hillshade_light', 'light_gray', 'world_topo')
NORTH_ARROW_STYLES = ('default', 'compass', 'compass_rose')
RESAMPLINGS = ('bilinear', 'nearest', 'cubic')
DEFAULT_FRAME_RECT = [25.8, 22.8, 368.4, 242.4]
DEFAULT_AGENT_NAME = 'GeoCarto-Pro Python'
AGENT_ACTIVE_SECONDS = 300.0
TEMPLATE_STYLE_DEFAULTS = {
    'scalebar_unit': 'kilometers',
    'scalebar_divisions': 4,
    'scalebar_subdivisions': 2,
    'legend_show_layer_name': False,
    'legend_show_heading': False,
    'legend_title_pt': 11.0,
    'legend_item_pt': 9.0,
    'graticule_style': 'grid',
    'note_offset_mm': 11.0,
    'title_pt': 22.0,
    'title_offset_mm': 12.0,
    'neatline_outer_pt': 1.2,
    'neatline_inner_pt': 0.35,
    'neatline_gap_mm': 1.8,
}
TEMPLATE_STYLE_KEYS = tuple(TEMPLATE_STYLE_DEFAULTS)
_SCALEBAR_UNITS = ('kilometers', 'meters')
_GRATICULE_STYLES = ('grid', 'ticks_only', 'none')
_TEMPLATE_POSITIVE_KEYS = (
    'legend_title_pt', 'legend_item_pt', 'note_offset_mm', 'title_pt', 'title_offset_mm',
    'neatline_outer_pt', 'neatline_inner_pt', 'neatline_gap_mm',
)
DEFAULT_STEP_DESCRIPTIONS = {
    '/project/ensure': '确认 ArcGIS Pro 工程',
    '/map/create': '创建研究区地图',
    '/map/add_layer': '加载数据图层',
    '/layer/style': '应用学术分级符号',
    '/layout/create': '创建学术版面',
    '/layout/assemble_academic': '装配学术版面',
    '/layout/assemble_multipanel': '装配多图框学术版面',
    '/layout/tweak_element': '微调布局元素',
    '/layout/add_picture': '插入布局图片',
    '/layout/export': '导出出版级图件',
    '/layout/save_template': '保存版面模板',
    '/project/save': '保存工程',
}
ERROR_DIAGNOSTICS = {
    'NO_OPEN_PROJECT': 'ArcGIS Pro / QGIS 尚未打开工程或项目，请先打开 .aprx / .qgz，或设置 create_project_if_missing=true。',
    'MAP_NOT_FOUND': '目标地图不存在，请确认地图名称或先创建地图。',
    'LAYER_NOT_FOUND': '目标图层不存在，请确认图层名称或先加载数据。',
    'LAYOUT_NOT_FOUND': '目标布局不存在，请确认布局名称或先创建布局。',
    'ELEMENT_NOT_FOUND': '目标布局元素不存在，请先装配版面并核对 element_name（如 title / legend / scalebar / north_arrow / locator_frame）。',
    'PICTURE_FAILED': '布局图片插入失败，请确认 image_path 为本地 PNG/JPG/BMP/TIFF，rect 宽高为正且布局已创建。',
    'AUTH_FAILED': '桥接令牌不匹配，请检查 GEOCARTO_BRIDGE_TOKEN 与客户端 token。',
    'STYLE_FAILED': '图层符号化失败，请检查分级断点、颜色数量与图层类型。',
    'EXPORT_FAILED': '版面导出失败，请检查输出路径权限、文件占用与磁盘空间。',
    'INVALID_REQUEST': '请求参数不合法，请按协议检查必填字段、类型与取值范围。',
    'INVALID_JSON': '请求体不是合法 JSON，请检查客户端序列化结果。',
    'NOT_FOUND': '请求的端点不存在，请检查协议路径或桥接版本（ArcGIS Pro Add-In / QGIS 插件）。',
    'METHOD_NOT_ALLOWED': '请求方法不被该端点支持，请检查应使用 GET 还是 POST。',
    'UNSUPPORTED_ACTION': 'ArcPy / QGIS 动作不受支持，请检查 action 与 params。',
    'MOCK_INTERNAL_ERROR': 'Mock 桥接服务内部异常，请查看错误详情并重试。',
}


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------

class ProBridgeError(RuntimeError):
    """Base class for every localhost bridge failure."""


class BridgeNotRunningError(ProBridgeError):
    """No GeoCarto bridge is listening: neither the ArcGIS Pro Add-In nor the QGIS plugin."""

    code = 'BRIDGE_NOT_RUNNING'


class NoOpenProjectError(ProBridgeError):
    """Pro is running but is still on the start page and has no open project."""

    code = 'NO_OPEN_PROJECT'


class BridgeTimeoutError(ProBridgeError):
    """The bridge did not answer before the client timeout."""

    code = 'BRIDGE_TIMEOUT'


class BridgeCommandError(ProBridgeError):
    """A business error, HTTP failure or malformed response from the bridge."""

    def __init__(self, message, code='BRIDGE_COMMAND_ERROR', http_status=None, envelope=None):
        self.code = str(code or 'BRIDGE_COMMAND_ERROR')
        self.message = str(message)
        self.http_status = http_status
        self.envelope = envelope
        super().__init__('Bridge command failed [%s]: %s' % (self.code, self.message))


class BridgeAuthError(BridgeCommandError):
    """The optional ``X-Bridge-Token`` was missing or rejected."""


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------

def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_rgb(value):
    return (isinstance(value, (list, tuple)) and len(value) == 3
            and all(isinstance(channel, int) and not isinstance(channel, bool) and 0 <= channel <= 255
                    for channel in value))


def _required_text(body, key):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError('%s must be a non-empty string' % key)
    return value.strip()


def _optional_text(body, key):
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError('%s must be a non-empty string or null' % key)
    return value.strip()


def _optional_number(body, key):
    value = body.get(key)
    if value is None:
        return None
    if not _is_number(value):
        raise ValueError('%s must be a finite number or null' % key)
    return float(value)


def _number_list(value, key, minimum_length=2):
    if not isinstance(value, (list, tuple)) or len(value) < minimum_length:
        raise ValueError('%s must be a list of at least %d numbers' % (key, minimum_length))
    numbers = []
    for item in value:
        if not _is_number(item):
            raise ValueError('%s must contain only finite numbers' % key)
        numbers.append(float(item))
    return numbers


def _style_payload(body):
    """Validate and normalise a ``/layer/style`` body; raises ValueError on invalid input."""
    if not isinstance(body, dict):
        raise ValueError('style request must be an object')
    map_name = _required_text(body, 'map_name')
    layer_name = _required_text(body, 'layer_name')
    style_kind = body.get('style_kind')
    if style_kind not in STYLE_KINDS:
        raise ValueError('style_kind must be one of %s' % ', '.join(STYLE_KINDS))
    transparency = body.get('transparency', 0.0)
    if transparency is None:
        transparency = 0.0
    if not _is_number(transparency) or not 0 <= transparency <= 100:
        raise ValueError('transparency must be a number in 0..100')
    resampling = body.get('resampling')
    if resampling is not None and resampling not in RESAMPLINGS:
        raise ValueError('resampling must be one of %s' % ', '.join(RESAMPLINGS))
    blend_mode = body.get('blend_mode')
    if blend_mode is not None:
        if not isinstance(blend_mode, str) or blend_mode.strip().lower() not in (
                'normal', 'multiply', 'screen', 'overlay', 'darken', 'lighten'):
            raise ValueError('blend_mode must be one of normal, multiply, screen, overlay, darken, lighten')
        blend_mode = blend_mode.strip().lower()
    outline_rgb = body.get('outline_rgb', [25, 25, 25])
    if outline_rgb is None:
        outline_rgb = [25, 25, 25]
    if not _valid_rgb(outline_rgb):
        raise ValueError('outline_rgb must be three integers in 0..255')
    outline_width = body.get('outline_width_pt')
    if outline_width is None:
        outline_width = 1.0 if style_kind == 'polygon_hatch' else (
            0.5 if style_kind in ('polygon_unique', 'polygon_graduated') else 1.2)
    if not _is_number(outline_width) or outline_width <= 0:
        raise ValueError('outline_width_pt must be a positive number')
    payload = {
        'map_name': map_name,
        'layer_name': layer_name,
        'style_kind': style_kind,
        'transparency': float(transparency),
        'resampling': resampling,
        'blend_mode': blend_mode,
        'outline_rgb': [int(channel) for channel in outline_rgb],
        'outline_width_pt': float(outline_width),
    }
    legend_heading = body.get('legend_heading')
    if legend_heading is not None:
        if not isinstance(legend_heading, str) or not legend_heading.strip():
            raise ValueError('legend_heading must be a non-empty string or null')
        payload['legend_heading'] = legend_heading.strip()
    if style_kind == 'raster_classify':
        breaks = _number_list(body.get('breaks'), 'breaks')
        if any(right <= left for left, right in zip(breaks, breaks[1:])):
            raise ValueError('breaks must be strictly increasing')
        count = len(breaks) - 1
        colors = body.get('colors')
        if not isinstance(colors, (list, tuple)) or len(colors) != count:
            raise ValueError('colors must contain exactly %d RGB triples' % count)
        if any(not _valid_rgb(color) for color in colors):
            raise ValueError('colors must be RGB triples in 0..255')
        labels = body.get('labels')
        if labels is not None:
            if not isinstance(labels, (list, tuple)) or len(labels) != count:
                raise ValueError('labels must contain exactly %d strings' % count)
            if any(not isinstance(label, str) or not label.strip() for label in labels):
                raise ValueError('labels must contain only non-empty strings')
            labels = [label.strip() for label in labels]
        payload.update({
            'breaks': breaks,
            'labels': labels,
            'colors': [[int(channel) for channel in color] for color in colors],
            'classes': count,
        })
    elif style_kind in ('raster_unique', 'polygon_unique'):
        if style_kind == 'polygon_unique':
            payload['field'] = _required_text(body, 'field')
        unique_values = body.get('unique_values')
        if not isinstance(unique_values, (list, tuple)) or not unique_values:
            raise ValueError('unique_values must be a non-empty list')
        normalised = []
        for index, row in enumerate(unique_values):
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                raise ValueError('unique_values[%d] must be [code, label, [r,g,b]]' % index)
            code, label, rgb = row
            if style_kind == 'raster_unique':
                if not isinstance(code, int) or isinstance(code, bool):
                    raise ValueError('unique_values[%d].code must be an integer' % index)
            else:
                if isinstance(code, bool) or not isinstance(code, (int, float, str)) or (
                        isinstance(code, str) and not code.strip()):
                    raise ValueError('unique_values[%d].code must be an int, number or non-empty string' % index)
            if not isinstance(label, str) or not label.strip():
                raise ValueError('unique_values[%d].label must be a non-empty string' % index)
            if not _valid_rgb(rgb):
                raise ValueError('unique_values[%d] RGB must be three integers in 0..255' % index)
            normalised.append([code, label.strip(), [int(channel) for channel in rgb]])
        payload.update({'unique_values': normalised, 'classes': len(normalised)})
    elif style_kind == 'polygon_graduated':
        payload['field'] = _required_text(body, 'field')
        breaks = _number_list(body.get('breaks'), 'breaks')
        if any(right <= left for left, right in zip(breaks, breaks[1:])):
            raise ValueError('breaks must be strictly increasing')
        count = len(breaks) - 1
        colors = body.get('colors')
        if not isinstance(colors, (list, tuple)) or len(colors) != count:
            raise ValueError('colors must contain exactly %d RGB triples' % count)
        if any(not _valid_rgb(color) for color in colors):
            raise ValueError('colors must be RGB triples in 0..255')
        labels = body.get('labels')
        if labels is not None:
            if not isinstance(labels, (list, tuple)) or len(labels) != count:
                raise ValueError('labels must contain exactly %d strings' % count)
            labels = [label.strip() for label in labels]
        payload.update({
            'breaks': breaks,
            'labels': labels,
            'colors': [[int(channel) for channel in color] for color in colors],
            'classes': count,
        })
    elif style_kind == 'raster_stretch':
        colors = body.get('colors')
        if not isinstance(colors, (list, tuple)) or len(colors) < 2:
            raise ValueError('colors must contain at least 2 RGB triples')
        if any(not _valid_rgb(color) for color in colors):
            raise ValueError('colors must be RGB triples in 0..255')
        minimum = _optional_number(body, 'min_value')
        maximum = _optional_number(body, 'max_value')
        if (minimum is None) != (maximum is None):
            raise ValueError('min_value and max_value must be provided together')
        if minimum is not None and maximum is not None and not maximum > minimum:
            raise ValueError('max_value must be greater than min_value')
        payload.update({
            'colors': [[int(channel) for channel in color] for color in colors],
            'min_value': minimum,
            'max_value': maximum,
            'label_low': _optional_text(body, 'label_low'),
            'label_high': _optional_text(body, 'label_high'),
            'classes': 1,
        })
        if payload['resampling'] is None:
            payload['resampling'] = 'bilinear'
    else:
        fill_rgb = body.get('fill_rgb')
        if fill_rgb is not None:
            if not _valid_rgb(fill_rgb):
                raise ValueError('fill_rgb must be three integers in 0..255 or null')
            fill_rgb = [int(channel) for channel in fill_rgb]
        fill_alpha = body.get('fill_alpha', 0.0 if style_kind == 'polygon_hatch' else 100.0)
        if fill_alpha is None:
            fill_alpha = 0.0 if style_kind == 'polygon_hatch' else 100.0
        if not _is_number(fill_alpha) or not 0 <= fill_alpha <= 100:
            raise ValueError('fill_alpha must be a number in 0..100')
        label_color = body.get('label_color_rgb', [18, 18, 18])
        if label_color is None:
            label_color = [18, 18, 18]
        if not _valid_rgb(label_color):
            raise ValueError('label_color_rgb must be three integers in 0..255')
        label_field = body.get('label_field')
        if label_field is not None:
            if not isinstance(label_field, str) or not label_field.strip():
                raise ValueError('label_field must be a non-empty string or null')
            label_field = label_field.strip()
        label_font = body.get('label_font')
        if label_font is not None:
            if not isinstance(label_font, str) or not label_font.strip():
                raise ValueError('label_font must be a non-empty string or null')
            label_font = label_font.strip()
        label_size_pt = body.get('label_size_pt', 9.5)
        if label_size_pt is None:
            label_size_pt = 9.5
        if not _is_number(label_size_pt) or label_size_pt <= 0:
            raise ValueError('label_size_pt must be a positive number')
        extra = {
            'fill_rgb': fill_rgb,
            'fill_alpha': float(fill_alpha),
            'label_field': label_field,
            'label_font': label_font,
            'label_size_pt': float(label_size_pt),
            'label_color_rgb': [int(channel) for channel in label_color],
            'classes': 1,
        }
        if style_kind == 'point_symbol':
            marker_style = body.get('marker_style') or 'circle'
            if marker_style not in MARKER_STYLES:
                raise ValueError('marker_style must be one of %s' % ', '.join(MARKER_STYLES))
            extra['marker_style'] = marker_style
            extra['size_pt'] = float(body.get('size_pt') or 7.0)
            if body.get('field'):
                extra['field'] = _required_text(body, 'field')
                extra['unique_values'] = body.get('unique_values')
                extra['classes'] = len(body.get('unique_values') or []) or 1
        elif style_kind == 'line_symbol':
            if body.get('dash_pattern') is not None:
                extra['dash_pattern'] = [float(v) for v in body['dash_pattern']]
            if body.get('field'):
                extra['field'] = _required_text(body, 'field')
                extra['breaks'] = body.get('breaks')
                extra['colors'] = body.get('colors')
                extra['labels'] = body.get('labels')
                if body.get('line_widths') is not None:
                    extra['line_widths'] = [float(v) for v in body['line_widths']]
                extra['classes'] = max(1, len(body.get('colors') or []))
        elif style_kind == 'polygon_hatch':
            hatch_rgb = body.get('hatch_rgb', payload['outline_rgb'])
            if hatch_rgb is None:
                hatch_rgb = payload['outline_rgb']
            if not _valid_rgb(hatch_rgb):
                raise ValueError('hatch_rgb must be three integers in 0..255')
            hatch_angle = _optional_number(body, 'hatch_angle_deg')
            hatch_separation = _optional_number(body, 'hatch_separation_pt')
            hatch_width = _optional_number(body, 'hatch_width_pt')
            extra.update({
                'hatch_rgb': [int(channel) for channel in hatch_rgb],
                'hatch_angle_deg': 45.0 if hatch_angle is None else hatch_angle,
                'hatch_separation_pt': 4.5 if hatch_separation is None else hatch_separation,
                'hatch_width_pt': 0.8 if hatch_width is None else hatch_width,
            })
            if extra['hatch_separation_pt'] <= 0 or extra['hatch_width_pt'] <= 0:
                raise ValueError('hatch_separation_pt and hatch_width_pt must be positive')
        payload.update(extra)
    return payload


def _template_style_payload(value):
    """Validate a partial ``template_style`` object and return all fourteen normalised keys."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('template_style must be an object or null')
    unknown = sorted(set(value) - set(TEMPLATE_STYLE_KEYS))
    if unknown:
        raise ValueError('unknown template_style key(s): %s' % ', '.join(unknown))
    merged = dict(TEMPLATE_STYLE_DEFAULTS)
    merged.update(value)
    unit = merged['scalebar_unit']
    if unit not in _SCALEBAR_UNITS:
        raise ValueError('scalebar_unit must be one of %s' % ', '.join(_SCALEBAR_UNITS))
    style = merged['graticule_style']
    if style not in _GRATICULE_STYLES:
        raise ValueError('graticule_style must be one of %s' % ', '.join(_GRATICULE_STYLES))
    for key in ('legend_show_layer_name', 'legend_show_heading'):
        if not isinstance(merged[key], bool):
            raise ValueError('%s must be a boolean' % key)
    for key, minimum in (('scalebar_divisions', 1), ('scalebar_subdivisions', 0)):
        if (not isinstance(merged[key], int) or isinstance(merged[key], bool)
                or merged[key] < minimum):
            raise ValueError('%s must be an integer >= %d' % (key, minimum))
    for key in _TEMPLATE_POSITIVE_KEYS:
        if not _is_number(merged[key]) or merged[key] <= 0:
            raise ValueError('%s must be a positive number' % key)
    result = {
        'scalebar_unit': unit,
        'scalebar_divisions': int(merged['scalebar_divisions']),
        'scalebar_subdivisions': int(merged['scalebar_subdivisions']),
        'legend_show_layer_name': bool(merged['legend_show_layer_name']),
        'legend_show_heading': bool(merged['legend_show_heading']),
        'graticule_style': style,
    }
    for key in _TEMPLATE_POSITIVE_KEYS:
        result[key] = float(merged[key])
    return result




_LAYOUT_EDIT_KEYS = (
    'dx_mm', 'dy_mm', 'x_mm', 'y_mm', 'width_mm', 'height_mm', 'text', 'visible',
    'font_name', 'font_size_pt', 'bold', 'italic', 'color_rgb',
    'scalebar_style', 'scalebar_unit', 'scalebar_divisions', 'scalebar_subdivisions',
    'north_arrow_style', 'legend_title', 'legend_title_pt', 'legend_item_pt',
    'legend_columns', 'legend_show_layer_name', 'legend_show_heading',
    'legend_exclude_layers', 'patch_width_pt', 'patch_height_pt',
    'graticule_size_pt', 'graticule_font', 'graticule_interval', 'graticule_visible',
)


def _layout_edit_payload(body):
    """Validate one in-place layout edit and return its normalised request fields."""
    if not isinstance(body, dict):
        raise ValueError('layout edit must be an object')
    result = {}
    for key in ('dx_mm', 'dy_mm', 'x_mm', 'y_mm', 'width_mm', 'height_mm'):
        value = body.get(key)
        if value is None:
            continue
        if not _is_number(value):
            raise ValueError('%s must be a finite number or null' % key)
        result[key] = float(value)
    for key in ('width_mm', 'height_mm'):
        if key in result and result[key] <= 0:
            raise ValueError('%s must be positive' % key)

    text = body.get('text')
    if text is not None and not isinstance(text, str):
        raise ValueError('text must be a string or null')
    if text is not None:
        result['text'] = text
    visible = body.get('visible')
    if visible is not None:
        if not isinstance(visible, bool):
            raise ValueError('visible must be a boolean or null')
        result['visible'] = visible
    include_background = body.get('include_background', True)
    if not isinstance(include_background, bool):
        raise ValueError('include_background must be a boolean')
    result['include_background'] = include_background

    for key in ('font_name', 'graticule_font'):
        value = body.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError('%s must be a non-empty string or null' % key)
        result[key] = value.strip()

    for key in ('font_size_pt', 'legend_title_pt', 'legend_item_pt', 'patch_width_pt',
                'patch_height_pt', 'graticule_size_pt', 'graticule_interval'):
        value = body.get(key)
        if value is None:
            continue
        if not _is_number(value) or value <= 0:
            raise ValueError('%s must be a positive number or null' % key)
        result[key] = float(value)

    for key in ('bold', 'italic', 'legend_show_layer_name', 'legend_show_heading', 'graticule_visible'):
        value = body.get(key)
        if value is None:
            continue
        if not isinstance(value, bool):
            raise ValueError('%s must be a boolean or null' % key)
        result[key] = value

    color = body.get('color_rgb')
    if color is not None:
        if not _valid_rgb(color):
            raise ValueError('color_rgb must be three integers in 0..255 or null')
        result['color_rgb'] = [int(channel) for channel in color]

    for key, minimum in (('scalebar_divisions', 1), ('scalebar_subdivisions', 0),
                         ('legend_columns', 1)):
        value = body.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError('%s must be an integer >= %d or null' % (key, minimum))
        result[key] = value

    style = body.get('scalebar_style')
    if style is not None:
        if not isinstance(style, str) or not style.strip():
            raise ValueError('scalebar_style must be a non-empty string or null')
        result['scalebar_style'] = style.strip()
    unit = body.get('scalebar_unit')
    if unit is not None:
        if not isinstance(unit, str) or unit.strip().lower() not in ('kilometers', 'meters'):
            raise ValueError('scalebar_unit must be kilometers, meters or null')
        result['scalebar_unit'] = unit.strip().lower()
    arrow = body.get('north_arrow_style')
    if arrow is not None:
        if not isinstance(arrow, str) or not arrow.strip():
            raise ValueError('north_arrow_style must be a non-empty string or null')
        result['north_arrow_style'] = arrow.strip()
    title = body.get('legend_title')
    if title is not None:
        if not isinstance(title, str):
            raise ValueError('legend_title must be a string or null')
        result['legend_title'] = title
    excludes = body.get('legend_exclude_layers')
    if excludes is not None:
        if not isinstance(excludes, (list, tuple)):
            raise ValueError('legend_exclude_layers must be an array of layer names or null')
        cleaned = []
        for value in excludes:
            if not isinstance(value, str) or not value.strip():
                raise ValueError('legend_exclude_layers must contain only non-empty strings')
            cleaned.append(value.strip())
        result['legend_exclude_layers'] = cleaned

    if not any(key not in ('include_background',) for key in result):
        raise ValueError('at least one position, text, visibility or style field is required')
    result['include_background'] = include_background
    return result


def _academic_payload(body):
    """Validate and normalise a ``/layout/assemble_academic`` body; raises ValueError."""
    if not isinstance(body, dict):
        raise ValueError('academic layout request must be an object')
    layout_name = _required_text(body, 'layout_name')
    map_name = _required_text(body, 'map_name')
    title = _required_text(body, 'title')
    english = body.get('english', False)
    if not isinstance(english, bool):
        raise ValueError('english must be a boolean')
    font = body.get('font')
    if font is None:
        font = 'Times New Roman' if english else 'SimSun'
    if not isinstance(font, str) or not font.strip():
        raise ValueError('font must be a non-empty string or null')
    latin_font = body.get('latin_font', 'Times New Roman')
    if not isinstance(latin_font, str) or not latin_font.strip():
        raise ValueError('latin_font must be a non-empty string')
    notes = {}
    for key in ('legend_title', 'source_note', 'crs_note'):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError('%s must be a string or null' % key)
        notes[key] = value
    frame_rect = body.get('frame_rect', DEFAULT_FRAME_RECT)
    if frame_rect is None:
        frame_rect = DEFAULT_FRAME_RECT
    frame_rect = _number_list(frame_rect, 'frame_rect', minimum_length=4)
    if len(frame_rect) != 4 or frame_rect[2] <= 0 or frame_rect[3] <= 0:
        raise ValueError('frame_rect must be [x, y, width, height] with positive width/height')
    data_extent = body.get('data_extent')
    if data_extent is not None:
        data_extent = _number_list(data_extent, 'data_extent', minimum_length=4)
        if len(data_extent) != 4 or data_extent[2] <= data_extent[0] or data_extent[3] <= data_extent[1]:
            raise ValueError('data_extent must be [xmin, ymin, xmax, ymax] with xmax > xmin and ymax > ymin')
    placements = body.get('placements')
    if placements is not None and not isinstance(placements, dict):
        raise ValueError('placements must be an object or null')
    locator_map_name = body.get('locator_map_name')
    if locator_map_name is not None and (not isinstance(locator_map_name, str)
                                         or not locator_map_name.strip()):
        raise ValueError('locator_map_name must be a non-empty string or null')
    locator_extent = body.get('locator_extent')
    if locator_extent is not None:
        locator_extent = _number_list(locator_extent, 'locator_extent', minimum_length=4)
        if len(locator_extent) != 4 or locator_extent[2] <= locator_extent[0]                 or locator_extent[3] <= locator_extent[1]:
            raise ValueError('locator_extent must be [xmin, ymin, xmax, ymax] with xmax > xmin and ymax > ymin')
    locator_background_rgb = body.get('locator_background_rgb')
    if locator_background_rgb is None and locator_map_name:
        locator_background_rgb = [222, 236, 247]
    if locator_background_rgb is not None:
        if not _valid_rgb(locator_background_rgb):
            raise ValueError('locator_background_rgb must be three integers in 0..255 or null')
        locator_background_rgb = [int(channel) for channel in locator_background_rgb]
    legend_exclude_layers = body.get('legend_exclude_layers')
    if legend_exclude_layers is not None:
        if not isinstance(legend_exclude_layers, (list, tuple)):
            raise ValueError('legend_exclude_layers must be an array of layer names or null')
        legend_exclude_layers = []
        for value in body['legend_exclude_layers']:
            if not isinstance(value, str) or not value.strip():
                raise ValueError('legend_exclude_layers must contain only non-empty strings')
            legend_exclude_layers.append(value.strip())
    legend_columns = body.get('legend_columns')
    if legend_columns is not None:
        if isinstance(legend_columns, bool) or not isinstance(legend_columns, int) or legend_columns < 1:
            raise ValueError('legend_columns must be an integer >= 1 or null')
    for key in ('double_neatline', 'graticule', 'open_view'):
        if not isinstance(body.get(key, True), bool):
            raise ValueError('%s must be a boolean' % key)
    template_style = _template_style_payload(body.get('template_style'))
    return {
        'layout_name': layout_name,
        'map_name': map_name,
        'title': title,
        'english': english,
        'font': font.strip(),
        'latin_font': latin_font.strip(),
        'legend_title': notes['legend_title'],
        'source_note': notes['source_note'],
        'crs_note': notes['crs_note'],
        'frame_rect': frame_rect,
        'data_extent': data_extent,
        'placements': placements,
        'locator_map_name': locator_map_name.strip() if locator_map_name else None,
        'locator_extent': locator_extent,
        'locator_background_rgb': locator_background_rgb,
        'legend_exclude_layers': legend_exclude_layers,
        'legend_columns': legend_columns,
        'double_neatline': body.get('double_neatline', True),
        'graticule': body.get('graticule', True),
        'open_view': body.get('open_view', True),
        'template_style': template_style,
    }


def _decode_header_value(value):
    """Decode one UTF-8 percent-encoded Agent header; malformed escapes stay harmless."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return urllib.parse.unquote(text, encoding='utf-8', errors='replace').strip() or None
    except (TypeError, ValueError):
        return text


def _diagnostic_for(error_code, warnings=None):
    """Return a Chinese troubleshooting note for an error code or non-empty warnings list."""
    parts = []
    if error_code:
        text = ERROR_DIAGNOSTICS.get(str(error_code))
        if text:
            parts.append(text)
        else:
            parts.append('请求失败（%s），请查看桥接日志并确认 ArcGIS Pro 工程状态。' % error_code)
    if warnings:
        try:
            parts.append('；'.join(str(item) for item in warnings if str(item).strip()))
        except TypeError:
            parts.append(str(warnings))
    return '；'.join(parts) if parts else None


def _validate_loopback(host):
    if not isinstance(host, str) or not host.strip():
        raise ValueError('host must be a non-empty loopback host string')
    candidate = host.strip()
    if candidate.startswith('[') and candidate.endswith(']'):
        candidate = candidate[1:-1]
    candidate = candidate.lower()
    if candidate not in LOOPBACK_HOSTS:
        raise ValueError('Only loopback hosts are allowed (127.0.0.1, localhost, ::1); got %r'
                         % (host,))
    return candidate


def _url_host(host):
    return '[%s]' % host if ':' in host else host


def _connection_refused(reason):
    if isinstance(reason, ConnectionRefusedError):
        return True
    number = getattr(reason, 'errno', None)
    return number in (errno.ECONNREFUSED, 10061)


def _timed_out(reason):
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    return 'timed out' in str(reason).lower()


class ProHttpBridgeClient:
    """Small synchronous client for the localhost GeoCarto bridge protocol.

    The same 17 endpoints and JSON envelopes are served by both hosts:

    * ArcGIS Pro 3.x through ``GeoCartoBridge.esriAddinX`` (Windows);
    * QGIS 3.28-3.44+ through the pure-Python ``geocarto_qgis.zip`` plugin
      (Windows / macOS / Linux).

    Tool names, arguments and return structures are identical, so callers never
    need to branch on the host.  ``/health`` and ``/status`` may additionally
    expose ``host: "qgis"`` and ``qgis_version`` for diagnostics.

    Parameters
    ----------
    host : str
        Loopback host.  ``127.0.0.1``, ``localhost`` and ``::1`` are accepted; every other host
        raises ``ValueError`` before any socket is opened.
    port : int
        Bridge port, default 18765.
    token : str | None
        Optional shared secret sent as ``X-Bridge-Token``.
    timeout : float
        Socket timeout in seconds.
    base_url : str | None
        Optional complete loopback base URL, e.g. ``http://127.0.0.1:18765``.  When set it takes
        precedence over ``host``/``port``.  A URL may also be passed as ``host``.
    opener : callable | None
        Optional urllib-compatible opener, useful for tests.
    url : str | None
        Alias for ``base_url`` (kept for callers that name the complete URL explicitly).
    agent_name : str | None
        Human-readable agent name sent as a UTF-8 percent-encoded ``X-Agent-Name`` header.
        Defaults to ``GEOCARTO_AGENT_NAME`` or ``"GeoCarto-Pro Python"``.
    agent_version : str | None
        Optional ASCII agent version sent as ``X-Agent-Version``.
    """

    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT, token=None, timeout=10.0,
                 base_url=None, opener=None, url=None, agent_name=None, agent_version=None):
        if base_url is None and url is not None:
            base_url = url
        if token is not None and not isinstance(token, str):
            raise ValueError('token must be a string or None')
        if not _is_number(timeout) or timeout <= 0:
            raise ValueError('timeout must be a positive number')
        if opener is not None and not callable(opener):
            raise ValueError('opener must be callable')
        if agent_name is None:
            agent_name = os.environ.get('GEOCARTO_AGENT_NAME') or DEFAULT_AGENT_NAME
        if not isinstance(agent_name, str) or not agent_name.strip():
            raise ValueError('agent_name must be a non-empty string or None')
        if agent_version is None:
            agent_version = os.environ.get('GEOCARTO_AGENT_VERSION') or None
        if agent_version is not None and (not isinstance(agent_version, str)
                                           or not agent_version.strip()):
            raise ValueError('agent_version must be a non-empty string or None')
        self.timeout = float(timeout)
        self.token = token
        self.agent_name = agent_name.strip()
        self.agent_version = agent_version.strip() if agent_version is not None else None
        self._custom_opener = opener is not None
        self._opener = opener or _LOOPBACK_OPENER

        if base_url is None and isinstance(host, str) and host.strip().lower().startswith(
                ('http://', 'https://')):
            base_url = host.strip()
        if base_url is not None:
            self.host, self.port, self.base_url = self._parse_base_url(base_url)
        else:
            self.host = _validate_loopback(host)
            if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
                raise ValueError('port must be an integer in 1..65535')
            self.port = port
            self.base_url = 'http://%s:%d' % (_url_host(self.host), self.port)

    @staticmethod
    def _parse_base_url(base_url):
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError('base_url must be a non-empty loopback URL')
        parsed = urllib.parse.urlsplit(base_url.strip())
        if parsed.scheme.lower() not in ('http', 'https'):
            raise ValueError('base_url scheme must be http or https')
        if parsed.username or parsed.password:
            raise ValueError('base_url must not contain credentials')
        if parsed.query or parsed.fragment:
            raise ValueError('base_url must not contain a query string or fragment')
        if not parsed.hostname:
            raise ValueError('base_url must include a loopback host')
        host = _validate_loopback(parsed.hostname)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError('base_url port is invalid') from exc
        if port is None:
            port = 443 if parsed.scheme.lower() == 'https' else 80
        if not 0 < port < 65536:
            raise ValueError('base_url port must be in 1..65535')
        path = parsed.path.rstrip('/')
        return host, port, '%s://%s:%d%s' % (parsed.scheme.lower(), _url_host(host), port, path)

    # --- transport ---------------------------------------------------------------------------
    def _listener_alive(self):
        """Quick TCP probe used only after an ambiguous timeout.

        A localhost port with no listener normally refuses immediately, but some Windows firewall
        setups turn that into a connect timeout.  Probing after a timeout lets us distinguish
        "nobody is listening" from "the bridge accepted the connection but is slow".
        """
        try:
            sock = socket.create_connection((self.host, self.port),
                                            timeout=min(0.5, max(0.05, self.timeout)))
        except OSError:
            return False
        try:
            return True
        finally:
            sock.close()

    def _request(self, method, path, payload=None, step_desc=None):
        url = self.base_url + path
        headers = {'Accept': 'application/json'}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json; charset=utf-8'
        if self.token:
            headers['X-Bridge-Token'] = self.token
        if self.agent_name:
            headers['X-Agent-Name'] = urllib.parse.quote(self.agent_name, safe='')
        if self.agent_version:
            headers['X-Agent-Version'] = urllib.parse.quote(self.agent_version, safe='')
        if step_desc is not None:
            if not isinstance(step_desc, str):
                raise ValueError('step_desc must be a string or None')
            if step_desc.strip():
                headers['X-Step-Desc'] = urllib.parse.quote(step_desc.strip(), safe='')
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            response = self._opener(request, timeout=self.timeout)
            try:
                body = response.read()
                status = int(getattr(response, 'status', getattr(response, 'code', 200)))
            finally:
                close = getattr(response, 'close', None)
                if callable(close):
                    close()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            finally:
                close = getattr(exc, 'close', None)
                if callable(close):
                    close()
            return self._parse_body(body, exc.code)
        except urllib.error.URLError as exc:
            reason = exc.reason
            if _timed_out(reason):
                if not self._custom_opener and not self._listener_alive():
                    raise BridgeNotRunningError(
                        'GeoCarto bridge (ArcGIS Pro Add-In or QGIS plugin) is not running at %s'
                        % self.base_url) from exc
                raise BridgeTimeoutError('Bridge request timed out after %ss: %s'
                                         % (self.timeout, url)) from exc
            if _connection_refused(reason):
                raise BridgeNotRunningError(
                    'GeoCarto bridge (ArcGIS Pro Add-In or QGIS plugin) is not running at %s'
                    % self.base_url) from exc
            raise BridgeCommandError('Cannot reach bridge at %s: %s' % (url, reason),
                                     code='NETWORK_ERROR') from exc
        except (TimeoutError, socket.timeout) as exc:
            if not self._custom_opener and not self._listener_alive():
                raise BridgeNotRunningError(
                    'GeoCarto bridge (ArcGIS Pro Add-In or QGIS plugin) is not running at %s'
                    % self.base_url) from exc
            raise BridgeTimeoutError('Bridge request timed out after %ss: %s'
                                     % (self.timeout, url)) from exc
        except OSError as exc:
            if _connection_refused(exc):
                raise BridgeNotRunningError(
                    'GeoCarto bridge (ArcGIS Pro Add-In or QGIS plugin) is not running at %s'
                    % self.base_url) from exc
            raise BridgeCommandError('Network error talking to %s: %s' % (url, exc),
                                     code='NETWORK_ERROR') from exc
        return self._parse_body(body, status)

    @staticmethod
    def _parse_body(body, status):
        text = body.decode('utf-8', errors='replace') if isinstance(body, bytes) else str(body)
        payload = None
        if text.strip():
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                payload = None

        if status in (401, 403):
            if isinstance(payload, dict):
                error = payload.get('error') if isinstance(payload.get('error'), dict) else {}
                code = str(error.get('code') or 'AUTH_FAILED')
                message = str(error.get('message') or 'Bridge authentication failed')
                raise BridgeAuthError(message, code=code, http_status=status, envelope=payload)
            message = text.strip() or 'Bridge authentication failed'
            raise BridgeAuthError(message, code='AUTH_FAILED', http_status=status)

        if payload is None:
            raise BridgeCommandError('Bridge returned non-JSON (HTTP %s): %s'
                                     % (status, text[:300]), code='INVALID_JSON_RESPONSE',
                                     http_status=status)
        if not isinstance(payload, dict) or 'ok' not in payload:
            raise BridgeCommandError('Bridge returned an invalid response envelope',
                                     code='INVALID_ENVELOPE', http_status=status,
                                     envelope=payload if isinstance(payload, dict) else None)
        if not payload.get('ok'):
            error = payload.get('error') if isinstance(payload.get('error'), dict) else {}
            code = str(error.get('code') or 'UNKNOWN_ERROR')
            message = str(error.get('message') or 'Bridge command failed')
            if code in _AUTH_CODES:
                raise BridgeAuthError(message, code=code, http_status=status, envelope=payload)
            if code == 'NO_OPEN_PROJECT':
                raise NoOpenProjectError('ArcGIS Pro has no open project: %s' % message)
            raise BridgeCommandError(message, code=code, http_status=status, envelope=payload)
        if status >= 400:
            raise BridgeCommandError('Bridge returned HTTP %s with ok=true' % status,
                                     code='HTTP_%s' % status, http_status=status, envelope=payload)
        return payload.get('data')

    # --- twelve live UI endpoints ------------------------------------------------------------
    def health(self, step_desc=None):
        """``GET /health``: bridge and Add-In liveness/version information."""
        return self._request('GET', '/health', step_desc=step_desc)

    def status(self, step_desc=None):
        """``GET /status``: project path, maps, layouts, active view and agent telemetry."""
        return self._request('GET', '/status', step_desc=step_desc)

    def ensure_project(self, aprx_path=None, create_if_missing=False,
                       switch_project=False, step_desc=None):
        """``POST /project/ensure``: open an existing project or create a missing one.

        ``switch_project`` is opt-in: the legacy request omits the field entirely,
        so an already-open project is still returned untouched.  When it is true,
        the bridge is allowed to close/replace the current project and open (or
        create) ``aprx_path`` instead.
        """
        if aprx_path is not None and not isinstance(aprx_path, str):
            raise ValueError('aprx_path must be a string or None')
        if not isinstance(create_if_missing, bool):
            raise ValueError('create_if_missing must be a boolean')
        if not isinstance(switch_project, bool):
            raise ValueError('switch_project must be a boolean')
        body = {
            'aprx_path': aprx_path,
            'create_if_missing': create_if_missing,
        }
        if switch_project:
            body['switch_project'] = True
        return self._request('POST', '/project/ensure', body, step_desc=step_desc)

    def create_map(self, name, clear_default_basemaps=True, basemap=None, step_desc=None):
        """``POST /map/create``: create a map in the active project.

        ``basemap`` optionally preloads an academic Esri basemap
        (``world_hillshade_light`` / ``light_gray`` / ``world_topo``); the default keeps the
        historical no-basemap behaviour.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError('name must be a non-empty string')
        if not isinstance(clear_default_basemaps, bool):
            raise ValueError('clear_default_basemaps must be a boolean')
        body = {
            'name': name.strip(),
            'clear_default_basemaps': clear_default_basemaps,
        }
        if basemap is not None:
            if not isinstance(basemap, str) or basemap.strip().lower() not in BASEMAP_KINDS:
                raise ValueError('basemap must be one of %s or null' % ', '.join(BASEMAP_KINDS))
            body['basemap'] = basemap.strip().lower()
        return self._request('POST', '/map/create', body, step_desc=step_desc)

    def add_layer(self, map_name, data_path, layer_name=None, visible=True,
                  transparency=None, blend_mode=None, position=None, step_desc=None):
        """``POST /map/add_layer``: add a data source to an existing map."""
        if not isinstance(map_name, str) or not map_name.strip():
            raise ValueError('map_name must be a non-empty string')
        if not isinstance(data_path, str) or not data_path.strip():
            raise ValueError('data_path must be a non-empty string')
        if layer_name is not None and not isinstance(layer_name, str):
            raise ValueError('layer_name must be a string or None')
        if not isinstance(visible, bool):
            raise ValueError('visible must be a boolean')
        if transparency is not None:
            if not _is_number(transparency) or not 0 <= transparency <= 100:
                raise ValueError('transparency must be a number in 0..100')
            transparency = float(transparency)
        if blend_mode is not None:
            if not isinstance(blend_mode, str) or blend_mode.strip().lower() not in (
                    'normal', 'multiply', 'screen', 'overlay', 'darken', 'lighten'):
                raise ValueError('blend_mode must be one of normal, multiply, screen, overlay, darken, lighten')
            blend_mode = blend_mode.strip().lower()
        if position is not None:
            if not isinstance(position, str) or position.strip().lower() not in LAYER_POSITIONS:
                raise ValueError('position must be one of %s' % ', '.join(LAYER_POSITIONS))
            position = position.strip().lower()
        body = {
            'map_name': map_name.strip(),
            'data_path': data_path.strip(),
            'layer_name': layer_name,
            'visible': visible,
        }
        if transparency is not None:
            body['transparency'] = transparency
        if blend_mode is not None:
            body['blend_mode'] = blend_mode
        if position is not None:
            body['position'] = position
        return self._request('POST', '/map/add_layer', body, step_desc=step_desc)

    def create_layout(self, name, width_mm=420.0, height_mm=297.0, open_view=True,
                      template_pagx=None, step_desc=None):
        """``POST /layout/create``: create a layout, optionally from a ``.pagx`` template."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError('name must be a non-empty string')
        if not _is_number(width_mm) or width_mm <= 0:
            raise ValueError('width_mm must be a positive number')
        if not _is_number(height_mm) or height_mm <= 0:
            raise ValueError('height_mm must be a positive number')
        if not isinstance(open_view, bool):
            raise ValueError('open_view must be a boolean')
        if template_pagx is not None and (not isinstance(template_pagx, str)
                                          or not template_pagx.strip()):
            raise ValueError('template_pagx must be a non-empty string or None')
        return self._request('POST', '/layout/create', {
            'name': name.strip(),
            'width_mm': float(width_mm),
            'height_mm': float(height_mm),
            'open_view': open_view,
            'template_pagx': template_pagx.strip() if template_pagx else None,
        }, step_desc=step_desc)

    def export_layout(self, layout_name, output_path, dpi=300, step_desc=None):
        """``POST /layout/export``: export a layout at publication resolution."""
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(output_path, str) or not output_path.strip():
            raise ValueError('output_path must be a non-empty string')
        if not _is_number(dpi) or dpi <= 0:
            raise ValueError('dpi must be a positive number')
        return self._request('POST', '/layout/export', {
            'layout_name': layout_name.strip(),
            'output_path': output_path.strip(),
            'dpi': dpi,
        }, step_desc=step_desc)

    def save_project(self, step_desc=None):
        """``POST /project/save``: save the active project."""
        return self._request('POST', '/project/save', {}, step_desc=step_desc)

    def inspect_layout(self, layout_name=None, step_desc=None):
        """``POST /layout/inspect``: describe every element of an existing layout."""
        body = {}
        if layout_name is not None:
            if not isinstance(layout_name, str) or not layout_name.strip():
                raise ValueError('layout_name must be a non-empty string or null')
            body['layout_name'] = layout_name.strip()
        return self._request('POST', '/layout/inspect', body, step_desc=step_desc)

    def batch_tweak_layout(self, layout_name, edits, step_desc=None):
        """``POST /layout/batch_tweak``: apply many in-place edits in one Pro transaction."""
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(edits, (list, tuple)) or not edits:
            raise ValueError('edits must be a non-empty array')
        cleaned = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise ValueError('edits[%d] must be an object' % index)
            selectors = [key for key in ('element_name', 'element_names', 'match_kind') if edit.get(key) is not None]
            if len(selectors) != 1:
                raise ValueError('edits[%d] needs exactly one of element_name, element_names or match_kind' % index)
            if edit.get('match_kind') is None and (edit.get('match_prefix') is not None
                                                    or edit.get('match_suffix') is not None):
                raise ValueError('edits[%d].match_prefix/suffix require match_kind' % index)
            payload = _layout_edit_payload(edit)
            for key in selectors + ['match_prefix', 'match_suffix']:
                if edit.get(key) is not None:
                    payload[key] = edit[key]
            if payload.get('element_names') is not None:
                names = payload['element_names']
                if not isinstance(names, (list, tuple)) or not names:
                    raise ValueError('edits[%d].element_names must be a non-empty array' % index)
                payload['element_names'] = list(names)
            if payload.get('match_kind') is not None:
                kind = str(payload['match_kind']).strip().lower()
                if kind not in ('text', 'legend', 'scalebar', 'north_arrow', 'map_frame',
                                'picture', 'graphic'):
                    raise ValueError('edits[%d].match_kind is not a supported element kind' % index)
                payload['match_kind'] = kind
            cleaned.append(payload)
        return self._request('POST', '/layout/batch_tweak',
                             {'layout_name': layout_name.strip(), 'edits': cleaned},
                             step_desc=step_desc)

    def style_layer(self, map_name, layer_name, style_kind, breaks=None, labels=None,
                    colors=None, unique_values=None, outline_rgb=None, outline_width_pt=None,
                    transparency=0.0, resampling=None, blend_mode=None, fill_rgb=None,
                    fill_alpha=None, label_field=None, label_font=None, label_size_pt=9.5,
                    field=None, marker_style=None, size_pt=None, dash_pattern=None,
                    line_widths=None, step_desc=None, min_value=None, max_value=None,
                    label_low=None, label_high=None, hatch_rgb=None, hatch_angle_deg=None,
                    hatch_separation_pt=None, hatch_width_pt=None, label_color_rgb=None,
                    legend_heading=None):
        """``POST /layer/style``: apply an academic raster/vector style to a live layer."""
        raw = {
            'map_name': map_name,
            'layer_name': layer_name,
            'style_kind': style_kind,
            'breaks': breaks,
            'labels': labels,
            'colors': colors,
            'unique_values': unique_values,
            'outline_rgb': outline_rgb,
            'outline_width_pt': outline_width_pt,
            'fill_rgb': fill_rgb,
            'fill_alpha': fill_alpha,
            'label_field': label_field,
            'label_font': label_font,
            'label_size_pt': label_size_pt,
            'transparency': transparency,
            'resampling': resampling,
            'blend_mode': blend_mode,
        }
        if field is not None:
            raw['field'] = field
        if marker_style is not None:
            raw['marker_style'] = marker_style
        if size_pt is not None:
            raw['size_pt'] = size_pt
        if dash_pattern is not None:
            raw['dash_pattern'] = dash_pattern
        if line_widths is not None:
            raw['line_widths'] = line_widths
        for key, value in (('min_value', min_value), ('max_value', max_value),
                           ('label_low', label_low), ('label_high', label_high),
                           ('hatch_rgb', hatch_rgb), ('hatch_angle_deg', hatch_angle_deg),
                           ('hatch_separation_pt', hatch_separation_pt),
                           ('hatch_width_pt', hatch_width_pt),
                           ('label_color_rgb', label_color_rgb),
                           ('legend_heading', legend_heading)):
            if value is not None:
                raw[key] = value
        payload = _style_payload(raw)
        return self._request('POST', '/layer/style', payload, step_desc=step_desc)

    def assemble_academic_layout(self, layout_name, map_name, title, english=False, font=None,
                                 latin_font='Times New Roman', legend_title=None, source_note=None,
                                 crs_note=None, frame_rect=None, data_extent=None, placements=None,
                                 locator_map_name=None, double_neatline=True, graticule=True,
                                 open_view=True, template_style=None, north_arrow_style=None,
                                 south_sea_map_name=None, south_sea_rect=None, connector_lines=None,
                                 clear_existing=True, step_desc=None, legend_exclude_layers=None,
                                 legend_columns=None, locator_extent=None, locator_background_rgb=None):
        """``POST /layout/assemble_academic``: build a native academic layout in the live Pro UI.

        ``clear_existing`` (default true) tells the Add-In to remove layout elements
        left by an earlier assemble call before creating the new set.
        """
        if not isinstance(clear_existing, bool):
            raise ValueError('clear_existing must be a boolean')
        payload = _academic_payload({
            'layout_name': layout_name,
            'map_name': map_name,
            'title': title,
            'english': english,
            'font': font,
            'latin_font': latin_font,
            'legend_title': legend_title,
            'source_note': source_note,
            'crs_note': crs_note,
            'frame_rect': frame_rect,
            'data_extent': data_extent,
            'placements': placements,
            'locator_map_name': locator_map_name,
            'locator_extent': locator_extent,
            'locator_background_rgb': locator_background_rgb,
            'legend_exclude_layers': legend_exclude_layers,
            'legend_columns': legend_columns,
            'double_neatline': double_neatline,
            'graticule': graticule,
            'open_view': open_view,
            'template_style': template_style,
        })
        if north_arrow_style is not None:
            if north_arrow_style not in NORTH_ARROW_STYLES:
                raise ValueError('north_arrow_style must be one of %s' % ', '.join(NORTH_ARROW_STYLES))
            payload['north_arrow_style'] = north_arrow_style
        if south_sea_map_name is not None:
            payload['south_sea_map_name'] = south_sea_map_name
        if south_sea_rect is not None:
            payload['south_sea_rect'] = list(south_sea_rect)
        if connector_lines is not None:
            payload['connector_lines'] = connector_lines
        payload['clear_existing'] = clear_existing
        return self._request('POST', '/layout/assemble_academic', payload, step_desc=step_desc)

    def assemble_multipanel_layout(self, layout_name, panels, title=None, english=False, font=None,
                                   latin_font='Times New Roman', source_note=None, crs_note=None,
                                   legends=None, scalebars=None, north_arrows=None,
                                   connector_lines=None, double_neatline=False,
                                   outer_neatline_rect=None, open_view=True, heading_pt=13.0,
                                   template_style=None, clear_existing=True, step_desc=None,
                                   legend_exclude_layers=None, legend_columns=None):
        """``POST /layout/assemble_multipanel``: assemble triple/pair/inset/small-multiples layout.

        ``clear_existing`` (default true) removes prior panel/layout elements before
        re-assembling the same layout name.
        """
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(panels, (list, tuple)) or not panels:
            raise ValueError('panels must be a non-empty list')
        if not isinstance(clear_existing, bool):
            raise ValueError('clear_existing must be a boolean')
        body = {
            'layout_name': layout_name.strip(),
            'panels': list(panels),
            'title': title,
            'english': bool(english),
            'font': font,
            'latin_font': latin_font,
            'source_note': source_note,
            'crs_note': crs_note,
            'legends': list(legends or []),
            'scalebars': list(scalebars or []),
            'north_arrows': list(north_arrows or []),
            'connector_lines': list(connector_lines or []),
            'double_neatline': bool(double_neatline),
            'outer_neatline_rect': list(outer_neatline_rect) if outer_neatline_rect is not None else None,
            'open_view': bool(open_view),
            'heading_pt': float(heading_pt),
            'template_style': _template_style_payload(template_style),
            'clear_existing': clear_existing,
            'legend_exclude_layers': legend_exclude_layers,
            'legend_columns': legend_columns,
        }
        return self._request('POST', '/layout/assemble_multipanel', body, step_desc=step_desc)

    def tweak_layout_element(self, layout_name, element_name, dx_mm=None, dy_mm=None,
                             x_mm=None, y_mm=None, width_mm=None, height_mm=None,
                             text=None, visible=None, include_background=True,
                             font_name=None, font_size_pt=None, bold=None, italic=None,
                             color_rgb=None, scalebar_style=None, scalebar_unit=None,
                             scalebar_divisions=None, scalebar_subdivisions=None,
                             north_arrow_style=None, legend_title=None, legend_title_pt=None,
                             legend_item_pt=None, legend_columns=None, legend_show_layer_name=None,
                             legend_show_heading=None, legend_exclude_layers=None,
                             patch_width_pt=None, patch_height_pt=None, graticule_size_pt=None,
                             graticule_font=None, graticule_interval=None, graticule_visible=None,
                             step_desc=None):
        """``POST /layout/tweak_element``: edit position, text or native style in place.

        The original position/text/visibility fields are unchanged.  The style fields apply to the
        matching native element type (text, scale bar, north arrow, legend or map frame graticule).
        """
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(element_name, str) or not element_name.strip():
            raise ValueError('element_name must be a non-empty string')
        if not isinstance(include_background, bool):
            raise ValueError('include_background must be a boolean')
        raw = {
            'dx_mm': dx_mm, 'dy_mm': dy_mm, 'x_mm': x_mm, 'y_mm': y_mm,
            'width_mm': width_mm, 'height_mm': height_mm, 'text': text,
            'visible': visible, 'include_background': include_background,
            'font_name': font_name, 'font_size_pt': font_size_pt, 'bold': bold,
            'italic': italic, 'color_rgb': color_rgb, 'scalebar_style': scalebar_style,
            'scalebar_unit': scalebar_unit, 'scalebar_divisions': scalebar_divisions,
            'scalebar_subdivisions': scalebar_subdivisions,
            'north_arrow_style': north_arrow_style, 'legend_title': legend_title,
            'legend_title_pt': legend_title_pt, 'legend_item_pt': legend_item_pt,
            'legend_columns': legend_columns, 'legend_show_layer_name': legend_show_layer_name,
            'legend_show_heading': legend_show_heading,
            'legend_exclude_layers': legend_exclude_layers,
            'patch_width_pt': patch_width_pt, 'patch_height_pt': patch_height_pt,
            'graticule_size_pt': graticule_size_pt, 'graticule_font': graticule_font,
            'graticule_interval': graticule_interval, 'graticule_visible': graticule_visible,
        }
        payload = _layout_edit_payload(raw)
        payload['layout_name'] = layout_name.strip()
        payload['element_name'] = element_name.strip()
        return self._request('POST', '/layout/tweak_element', payload, step_desc=step_desc)

    def save_layout_template(self, layout_name, output_path, step_desc=None):
        """``POST /layout/save_template``: export a live layout as a reusable ``.pagx`` template."""
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(output_path, str) or not output_path.strip():
            raise ValueError('output_path must be a non-empty string')
        return self._request('POST', '/layout/save_template', {
            'layout_name': layout_name.strip(),
            'output_path': output_path.strip(),
        }, step_desc=step_desc)

    def add_layout_picture(self, layout_name, image_path, rect, name='picture',
                           border_rgb=None, border_width_pt=None, background_rgb=None,
                           step_desc=None):
        """``POST /layout/add_picture``: embed a local PNG/JPG/BMP/TIFF into a live layout.

        ``rect`` is ``[x_mm, y_mm, width_mm, height_mm]``.  Passing ``border_rgb``,
        ``border_width_pt`` or ``background_rgb`` draws a white card with a thin border behind
        the picture (for elevation profiles / statistics insets).
        """
        if not isinstance(layout_name, str) or not layout_name.strip():
            raise ValueError('layout_name must be a non-empty string')
        if not isinstance(image_path, str) or not image_path.strip():
            raise ValueError('image_path must be a non-empty string')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('name must be a non-empty string')
        rect = list(rect) if isinstance(rect, (list, tuple)) else rect
        if not isinstance(rect, list) or len(rect) != 4:
            raise ValueError('rect must be [x_mm, y_mm, width_mm, height_mm]')
        if any(not _is_number(value) for value in rect):
            raise ValueError('rect must contain only finite numbers')
        if rect[2] <= 0 or rect[3] <= 0:
            raise ValueError('rect width_mm and height_mm must be positive')
        payload = {
            'layout_name': layout_name.strip(),
            'image_path': image_path.strip(),
            'rect': [float(value) for value in rect],
            'name': name.strip(),
        }
        if border_rgb is not None:
            if not _valid_rgb(border_rgb):
                raise ValueError('border_rgb must be three integers in 0..255 or null')
            payload['border_rgb'] = [int(channel) for channel in border_rgb]
        if border_width_pt is not None:
            if not _is_number(border_width_pt) or border_width_pt <= 0:
                raise ValueError('border_width_pt must be a positive number or null')
            payload['border_width_pt'] = float(border_width_pt)
        if background_rgb is not None:
            if not _valid_rgb(background_rgb):
                raise ValueError('background_rgb must be three integers in 0..255 or null')
            payload['background_rgb'] = [int(channel) for channel in background_rgb]
        return self._request('POST', '/layout/add_picture', payload, step_desc=step_desc)

    def run_arcpy_step(self, action, params, step_desc=None):
        """``POST /arcpy/run``: execute one Pro-side ArcPy/CIM step."""
        if not isinstance(action, str) or not action.strip():
            raise ValueError('action must be a non-empty string')
        if not isinstance(params, dict):
            raise ValueError('params must be a dict')
        return self._request('POST', '/arcpy/run', {
            'action': action.strip(),
            'params': params,
        }, step_desc=step_desc)


# ---------------------------------------------------------------------------
# mock server
# ---------------------------------------------------------------------------

class _MockError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(message)


class _MockBridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False

    def __init__(self, address, handler, bridge):
        self.bridge = bridge
        self._active = 0
        self._idle = threading.Condition()
        super().__init__(address, handler)

    def enter_handler(self):
        with self._idle:
            self._active += 1

    def leave_handler(self):
        with self._idle:
            self._active -= 1
            if self._active <= 0:
                self._idle.notify_all()

    def wait_idle(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        with self._idle:
            while self._active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(remaining)
        return True


class _MockBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'MockProBridge/1.0'

    def log_message(self, fmt, *args):
        return

    def _dispatch(self, method):
        self.server.enter_handler()
        try:
            self.server.bridge._serve_request(self, method)
        except (BrokenPipeError, ConnectionResetError):
            return
        except OSError:
            return
        finally:
            self.server.leave_handler()

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')


def _mock_element(rect=None, width=60.0, height=30.0, text=None, is_text=False, kind=None):
    """In-memory layout element used by the mock layout inspection/edit routes."""
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        x, y, w, h = (float(value) for value in rect)
    else:
        x, y, w, h = 20.0, 20.0, float(width), float(height)
    return {
        'x': x, 'y': y, 'width': w, 'height': h, 'visible': True,
        'text': text, 'is_text': bool(is_text), 'kind': kind or ('text' if is_text else 'graphic'),
        'font_name': 'Arial', 'font_size_pt': 10.0, 'bold': False, 'italic': False,
        'color_rgb': [25, 25, 25], 'scalebar_style': 'alternating_1',
        'scalebar_unit': 'kilometers', 'divisions': 4, 'subdivisions': 2,
        'north_arrow_style': 'default', 'legend_title': '图 例', 'legend_columns': 1,
        'legend_title_pt': 11.0, 'legend_item_pt': 9.0,
        'legend_show_layer_name': True, 'legend_show_heading': False,
        'legend_items': ['云南DEM', '主要水系'], 'patch_width_pt': 14.0, 'patch_height_pt': 7.5,
        'graticule_size_pt': 9.5, 'graticule_font': 'Arial',
        'graticule_interval': 5.0, 'graticule_visible': True,
    }


def _academic_mock_elements(payload):
    frame = payload.get('frame_rect') or [25.8, 22.8, 368.4, 242.4]
    elements = {
        'map_frame': _mock_element(frame, 368.4, 242.4, kind='map_frame'),
        'title': _mock_element([frame[0] + frame[2] / 2.0, frame[1] + frame[3], 200.0, 14.0],
                               text=payload.get('title'), is_text=True, kind='text'),
    }
    if payload.get('source_note'):
        elements['source_note'] = _mock_element([frame[0], frame[1] - 11.0, 150.0, 8.0],
                                                text=payload['source_note'], is_text=True, kind='text')
    if payload.get('crs_note'):
        elements['crs_note'] = _mock_element([frame[0] + frame[2] - 150.0, frame[1] - 11.0, 150.0, 8.0],
                                             text=payload['crs_note'], is_text=True, kind='text')
    placements = payload.get('placements') or {}
    mapping = {'legend': ('legend', 68.0, 72.0), 'scalebar': ('scalebar', 72.0, 16.0),
               'north_arrow': ('north_arrow', 12.0, 22.0), 'locator': ('locator_frame', 60.0, 50.0)}
    for key, (name, width, height) in mapping.items():
        placement = placements.get(key)
        rect = placement.get('rect') if isinstance(placement, dict) else None
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            kind = {'legend': 'legend', 'scalebar': 'scalebar',
                    'north_arrow': 'north_arrow', 'locator_frame': 'map_frame'}[name]
            elements[name] = _mock_element(rect, width, height, kind=kind)
            if name in ('legend', 'scalebar', 'locator_frame'):
                elements[name + '_background'] = _mock_element(rect, width, height, kind='graphic')
    return elements


def _multipanel_mock_elements(body, panels):
    elements = {}
    for index, panel in enumerate(panels):
        name = (panel.get('name') if isinstance(panel, dict) else None) or 'panel_%d' % (index + 1)
        rect = panel.get('rect') if isinstance(panel, dict) else None
        elements[name] = _mock_element(rect, 100.0, 80.0, kind='map_frame')
        heading = panel.get('heading') if isinstance(panel, dict) else None
        if isinstance(heading, str) and heading.strip():
            hx = float(rect[0]) if isinstance(rect, (list, tuple)) and len(rect) == 4 else 10.0
            hy = (float(rect[1]) + float(rect[3]) + 3.0) if isinstance(rect, (list, tuple)) and len(rect) == 4 else 95.0
            elements[name + '_heading'] = _mock_element(
                [hx, hy, 50.0, 8.0], text=heading.strip(), is_text=True, kind='text')
    for item in body.get('legends') or []:
        if not isinstance(item, dict):
            continue
        name = item.get('name') or 'legend'
        elements[name] = _mock_element(item.get('rect'), 68.0, 72.0, kind='legend')
        elements[name + '_bg'] = _mock_element(item.get('rect'), 68.0, 72.0, kind='graphic')
    for item in body.get('scalebars') or []:
        if not isinstance(item, dict):
            continue
        name = item.get('name') or 'scalebar'
        elements[name] = _mock_element(item.get('rect'), 60.0, 16.0, kind='scalebar')
        elements[name + '_bg'] = _mock_element(item.get('rect'), 60.0, 16.0, kind='graphic')
    for item in body.get('north_arrows') or []:
        if isinstance(item, dict):
            name = item.get('name') or 'north_arrow'
            elements[name] = _mock_element(item.get('rect'), 12.0, 22.0, kind='north_arrow')
    if body.get('title'):
        elements['title'] = _mock_element([150.0, 270.0, 120.0, 14.0], text=body['title'],
                                          is_text=True, kind='text')
    return elements


class MockProBridgeServer:
    """Real localhost HTTP mock for the seventeen live GeoCarto bridge endpoints.

    It emulates either host with the same 17-endpoint protocol: the ArcGIS Pro
    Add-In or the QGIS plugin.

    Parameters
    ----------
    token : str | None
        When set, requests must carry the same ``X-Bridge-Token`` header.
    project_open : bool
        Initial project state.  ``False`` models Pro/QGIS sitting on its start page.
    delay : float
        Artificial delay (seconds) before every response, for timeout tests.
    delays : dict | None
        Per-path delays, e.g. ``{'/status': 0.2}``; overrides ``delay`` for that path.
    fail_endpoint : str | None
        Path that returns an injected error, e.g. ``'/status'``.
    fail_status / fail_code / fail_message
        Injected HTTP status, error code and message.
    failures : dict | None
        Per-path failure specs: ``{path: {'status': 500, 'code': 'BOOM',
        'message': '...', 'raw_body': 'not json'}}`` or ``(status, code, message)``.
    write_output : bool
        Write a tiny placeholder file for ``/layout/export`` (default True).
    host : str
        ``"arcgis_pro"`` (default) or ``"qgis"``.  QGIS mode additionally returns
        ``host``/``qgis_version`` in ``/health`` and ``/status``.

    The context manager starts a daemon ``ThreadingHTTPServer`` on ``127.0.0.1:0`` and on exit
    shuts the server down, closes the listening socket and waits for active handlers to finish.
    """

    def __init__(self, token=None, project_open=True, aprx_path=None, delay=0.0,
                 fail_endpoint=None, fail_status=500, fail_code='MOCK_FAILURE',
                 fail_message='Injected mock bridge failure', delays=None, failures=None,
                 write_output=True, maps=None, layouts=None, active_view=None,
                 delay_seconds=None, failure_code=None, failure_message=None, fail_path=None,
                 host='arcgis_pro'):
        if token is not None and not isinstance(token, str):
            raise ValueError('token must be a string or None')
        if host not in ('arcgis_pro', 'qgis'):
            raise ValueError('host must be "arcgis_pro" or "qgis"')
        if not isinstance(project_open, bool):
            raise ValueError('project_open must be a boolean')
        if delays is not None and not isinstance(delays, dict):
            raise ValueError('delays must be a dict {path: seconds}')
        if failures is not None and not isinstance(failures, dict):
            raise ValueError('failures must be a dict {path: failure spec}')
        effective_delay = delay_seconds if delay_seconds is not None else delay
        if not _is_number(effective_delay) or effective_delay < 0:
            raise ValueError('delay must be a non-negative number')
        for value in (delays or {}).values():
            if not _is_number(value) or value < 0:
                raise ValueError('per-path delays must be non-negative numbers')
        def normalise_path(value):
            if value is None:
                return None
            text = str(value).strip()
            return '/%s' % text.lstrip('/') if text else None

        self.token = token
        self.host = host
        self.project_open = project_open
        self.aprx_path = aprx_path
        self.delay = float(effective_delay)
        self.delays = {normalise_path(key): float(value)
                       for key, value in (delays or {}).items() if normalise_path(key)}
        self.fail_endpoint = normalise_path(fail_path if fail_path is not None else fail_endpoint)
        self.fail_status = int(fail_status)
        self.fail_code = failure_code if failure_code is not None else fail_code
        self.fail_message = failure_message if failure_message is not None else fail_message
        self.failures = {normalise_path(key): value for key, value in (failures or {}).items()
                         if normalise_path(key)}
        self.write_output = bool(write_output)
        self.maps = {}
        for name in (maps or []):
            self.maps[str(name)] = []
        self.layouts = {}
        for name in (layouts or []):
            self.layouts[str(name)] = {}
        self.active_view = active_view
        self.layer_styles = {}
        self.academic_layouts = {}
        self.multipanel_layouts = {}
        self.layout_elements = {}
        self.layout_pictures = {}
        self.agent_name = None
        self.agent_version = None
        self._last_agent_seen = None
        self._last_agent_monotonic = None
        self._last_valid_monotonic = None
        self._current_activity = None
        self._lock = threading.RLock()
        self._telemetry_lock = threading.Lock()
        self._requests_total = 0
        self._requests_failed = 0
        self._recent_logs = deque(maxlen=20)
        self._server = None
        self._thread = None
        self.port = 0
        self._started_at = None

    # --- lifecycle ---------------------------------------------------------------------------
    def start(self):
        """Bind ``127.0.0.1:0`` and start the daemon serving thread; returns ``self``."""
        if self._server is not None:
            return self
        self._server = _MockBridgeHTTPServer((DEFAULT_HOST, 0), _MockBridgeHandler, self)
        self.port = int(self._server.server_address[1])
        server = self._server

        def serve():
            # A 10 ms poll interval keeps shutdown() fast in the many short-lived unit tests.
            server.serve_forever(poll_interval=0.01)

        self._thread = threading.Thread(target=serve, name='MockProBridgeServer', daemon=True)
        self._thread.start()
        self._started_at = time.monotonic()
        return self

    def stop(self):
        """Stop serving, close the socket and wait briefly for in-flight handlers."""
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)
        server.wait_idle(timeout=2.0)

    close = stop

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    @property
    def base_url(self):
        if not self.port:
            raise BridgeNotRunningError('MockProBridgeServer has not been started')
        return 'http://%s:%d' % (DEFAULT_HOST, self.port)

    @property
    def url(self):
        return self.base_url

    @property
    def thread(self):
        return self._thread

    @property
    def running(self):
        return self._server is not None

    @property
    def requests_total(self):
        with self._telemetry_lock:
            return self._requests_total

    @property
    def requests_failed(self):
        with self._telemetry_lock:
            return self._requests_failed

    @property
    def recent_logs(self):
        with self._telemetry_lock:
            return [dict(entry) for entry in self._recent_logs]

    @property
    def last_agent_seen(self):
        with self._telemetry_lock:
            return self._last_agent_seen

    @property
    def current_activity(self):
        with self._telemetry_lock:
            return dict(self._current_activity) if self._current_activity else None

    @property
    def agent_connected(self):
        with self._telemetry_lock:
            return self._is_agent_connected_locked()

    def _is_agent_connected_locked(self):
        latest = max((value for value in (self._last_agent_monotonic,
                                          self._last_valid_monotonic)
                      if value is not None), default=None)
        return latest is not None and (time.monotonic() - latest) <= AGENT_ACTIVE_SECONDS

    def _record_request(self, method, path, status, elapsed_ms, ok, error_code,
                        step_desc=None, agent_name=None, diagnostic=None):
        """Append one sanitised request record; headers/tokens/bodies are never stored."""
        entry = {
            'timestamp': datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            'method': str(method),
            'path': str(path),
            'status': int(status),
            'elapsed_ms': round(float(elapsed_ms), 3),
            'ok': bool(ok),
            'error_code': None if error_code is None else str(error_code),
            'summary': step_desc or '%s %s' % (method, path),
            'step_desc': step_desc,
            'agent_name': agent_name,
            'diagnostic': diagnostic,
        }
        with self._telemetry_lock:
            self._requests_total += 1
            if not ok:
                self._requests_failed += 1
            self._recent_logs.append(entry)

    # --- request handling --------------------------------------------------------------------
    def _failure(self, path):
        if path in self.failures:
            return self.failures[path]
        if self.fail_endpoint is not None and path == self.fail_endpoint:
            return {'status': self.fail_status, 'code': self.fail_code,
                    'message': self.fail_message}
        return None

    @staticmethod
    def _failure_parts(spec):
        if isinstance(spec, (tuple, list)) and len(spec) >= 2:
            return int(spec[0]), str(spec[1]), str(spec[2] if len(spec) > 2 else spec[1]), None
        if isinstance(spec, dict):
            return (int(spec.get('status', 500)), str(spec.get('code', 'MOCK_FAILURE')),
                    str(spec.get('message', 'Injected mock bridge failure')),
                    spec.get('raw_body'))
        if isinstance(spec, int):
            return int(spec), 'MOCK_FAILURE', 'Injected mock bridge failure', None
        return 500, 'MOCK_FAILURE', 'Injected mock bridge failure', None

    def _read_body(self, handler):
        try:
            length = int(handler.headers.get('Content-Length', '0') or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        raw = handler.rfile.read(length)
        try:
            body = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _MockError(400, 'INVALID_JSON', 'Request body is not valid JSON') from exc
        if not isinstance(body, dict):
            raise _MockError(400, 'INVALID_REQUEST', 'Request body must be a JSON object')
        return body

    @staticmethod
    def _drain_body(handler):
        """Consume a POST body before an injected failure response.

        Closing a keep-alive connection while the client is still writing its JSON body can surface
        as a transient connection reset instead of the intended HTTP error.  Draining first makes
        failure injection deterministic, especially on Windows.
        """
        try:
            length = int(handler.headers.get('Content-Length', '0') or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return
        try:
            handler.rfile.read(length)
        except OSError:
            return

    def _serve_request(self, handler, method):
        started = time.perf_counter()
        path = urllib.parse.urlsplit(handler.path).path
        path = path.rstrip('/') or '/'
        agent_name = _decode_header_value(handler.headers.get('X-Agent-Name'))
        agent_version = _decode_header_value(handler.headers.get('X-Agent-Version'))
        step_desc = _decode_header_value(handler.headers.get('X-Step-Desc'))
        if step_desc is None:
            step_desc = DEFAULT_STEP_DESCRIPTIONS.get(path)
        activity = None
        status, ok, error_code = 500, False, 'MOCK_INTERNAL_ERROR'
        warnings = []
        recorded = False

        def finish_telemetry():
            nonlocal recorded
            if recorded:
                return
            recorded = True
            if activity is not None:
                with self._telemetry_lock:
                    if self._current_activity is activity:
                        self._current_activity = None
            diagnostic = _diagnostic_for(None if ok else error_code, warnings)
            self._record_request(
                method, path, status, (time.perf_counter() - started) * 1000.0, ok,
                error_code, step_desc=step_desc, agent_name=agent_name or self.agent_name,
                diagnostic=diagnostic)

        try:
            if path != '/status':
                activity = {
                    'method': str(method),
                    'path': path,
                    'step_desc': step_desc,
                    'agent_name': agent_name or self.agent_name,
                    'started_at': datetime.now(timezone.utc).isoformat(
                        timespec='milliseconds').replace('+00:00', 'Z'),
                }
                with self._telemetry_lock:
                    self._current_activity = activity
            delay = self.delays.get(path, self.delay)
            if delay:
                time.sleep(delay)
            if self.token is not None and handler.headers.get('X-Bridge-Token') != self.token:
                raise _MockError(401, 'AUTH_FAILED', 'Invalid or missing X-Bridge-Token')
            with self._telemetry_lock:
                self._last_valid_monotonic = time.monotonic()
                if agent_name:
                    self.agent_name = agent_name
                    self.agent_version = agent_version
                    self._last_agent_seen = datetime.now(timezone.utc).isoformat(
                        timespec='milliseconds').replace('+00:00', 'Z')
                    self._last_agent_monotonic = time.monotonic()
            failure = self._failure(path)
            if failure is not None:
                status, code, message, raw_body = self._failure_parts(failure)
                error_code = code
                if method == 'POST':
                    self._drain_body(handler)
                if raw_body is not None:
                    finish_telemetry()
                    self._send_raw(handler, status, raw_body)
                    return
                raise _MockError(status, code, message)
            body = self._read_body(handler) if method == 'POST' else {}
            data = self._route(method, path, body)
            if isinstance(data, dict) and isinstance(data.get('warnings'), (list, tuple)):
                warnings = list(data['warnings'])
            status, ok, error_code = 200, True, None
            # Commit telemetry before writing the response so sequential client calls observe
            # deterministic recent_logs ordering even on sub-millisecond loopback requests.
            finish_telemetry()
            self._send_envelope(handler, 200, True, data, None, started)
        except _MockError as exc:
            status, ok, error_code = exc.status, False, exc.code
            finish_telemetry()
            self._send_envelope(handler, exc.status, False, None,
                                {'code': exc.code, 'message': exc.message}, started)
        except Exception as exc:  # never let an unexpected mock bug kill the telemetry/handler
            status, ok, error_code = 500, False, 'MOCK_INTERNAL_ERROR'
            finish_telemetry()
            self._send_envelope(handler, 500, False, None,
                                {'code': 'MOCK_INTERNAL_ERROR', 'message': str(exc)}, started)
        finally:
            finish_telemetry()

    def _route(self, method, path, body):
        if method == 'GET':
            if path == '/health':
                return self._health()
            if path == '/status':
                return self._status()
            if path in ('/project/ensure', '/map/create', '/map/add_layer', '/layer/style',
                        '/layout/create', '/layout/assemble_academic', '/layout/assemble_multipanel',
                        '/layout/tweak_element', '/layout/batch_tweak', '/layout/inspect',
                        '/layout/add_picture', '/layout/export',
                        '/layout/save_template', '/project/save', '/arcpy/run'):
                raise _MockError(405, 'METHOD_NOT_ALLOWED', 'Use POST for %s' % path)
            raise _MockError(404, 'NOT_FOUND', 'Unknown endpoint %s' % path)
        if method == 'POST':
            if path == '/project/ensure':
                return self._ensure_project(body)
            if path in ('/health', '/status'):
                raise _MockError(405, 'METHOD_NOT_ALLOWED', 'Use GET for %s' % path)
            if path not in ('/map/create', '/map/add_layer', '/layer/style', '/layout/create',
                            '/layout/assemble_academic', '/layout/assemble_multipanel',
                            '/layout/tweak_element', '/layout/batch_tweak', '/layout/inspect',
                            '/layout/add_picture', '/layout/export',
                            '/layout/save_template', '/project/save', '/arcpy/run'):
                raise _MockError(404, 'NOT_FOUND', 'Unknown endpoint %s' % path)
            self._require_project()
            if path == '/map/create':
                return self._create_map(body)
            if path == '/map/add_layer':
                return self._add_layer(body)
            if path == '/layer/style':
                return self._style_layer(body)
            if path == '/layout/create':
                return self._create_layout(body)
            if path == '/layout/assemble_academic':
                return self._assemble_academic_layout(body)
            if path == '/layout/assemble_multipanel':
                return self._assemble_multipanel_layout(body)
            if path == '/layout/inspect':
                return self._inspect_layout(body)
            if path == '/layout/tweak_element':
                return self._tweak_layout_element(body)
            if path == '/layout/batch_tweak':
                return self._batch_tweak_layout(body)
            if path == '/layout/add_picture':
                return self._add_layout_picture(body)
            if path == '/layout/export':
                return self._export_layout(body)
            if path == '/layout/save_template':
                return self._save_layout_template(body)
            if path == '/project/save':
                return self._save_project()
            return self._run_arcpy(body)
        raise _MockError(405, 'METHOD_NOT_ALLOWED', 'Unsupported HTTP method %s' % method)

    # --- endpoint state ----------------------------------------------------------------------
    def _health(self):
        data = {'status': 'ok', 'api_version': BRIDGE_API_VERSION, 'pro_version': '3.4.0',
                'addin_version': '0.1.0', 'project_open': self.project_open}
        if self.host == 'qgis':
            data['host'] = 'qgis'
            data['qgis_version'] = '3.44.9'
        return data

    def _status(self):
        with self._lock:
            data = {'project_open': self.project_open, 'project_path': self.aprx_path,
                    'maps': list(self.maps.keys()), 'layouts': list(self.layouts.keys()),
                    'active_view': self.active_view}
        with self._telemetry_lock:
            data['requests_total'] = self._requests_total
            data['requests_failed'] = self._requests_failed
            data['recent_logs'] = [dict(entry) for entry in self._recent_logs]
            data['agent_connected'] = self._is_agent_connected_locked()
            data['agent_name'] = self.agent_name
            data['last_agent_seen'] = self._last_agent_seen
            data['current_activity'] = (dict(self._current_activity)
                                        if self._current_activity else None)
        if self.host == 'qgis':
            data['host'] = 'qgis'
            data['qgis_version'] = '3.44.9'
        return data

    def _require_project(self):
        with self._lock:
            if not self.project_open:
                raise _MockError(409, 'NO_OPEN_PROJECT',
                                 'ArcGIS Pro is running but no project is open')

    def _ensure_project(self, body):
        aprx_path = body.get('aprx_path')
        create = body.get('create_if_missing', False)
        switch = body.get('switch_project', False)
        if aprx_path is not None and not isinstance(aprx_path, str):
            raise _MockError(400, 'INVALID_REQUEST', 'aprx_path must be a string or null')
        if not isinstance(create, bool):
            raise _MockError(400, 'INVALID_REQUEST', 'create_if_missing must be a boolean')
        if not isinstance(switch, bool):
            raise _MockError(400, 'INVALID_REQUEST', 'switch_project must be a boolean')
        with self._lock:
            if self.project_open and not switch:
                return {'project_open': True, 'project_path': self.aprx_path,
                        'opened': False, 'created': False}
            if switch:
                if not aprx_path and not create:
                    raise _MockError(400, 'INVALID_REQUEST',
                                     'switch_project=true requires aprx_path or create_if_missing=true')
                was_open = self.project_open
                self.aprx_path = str(aprx_path) if aprx_path else 'mock_untitled.aprx'
                self.project_open = True
                self.maps.clear()
                self.layouts.clear()
                self.layer_styles.clear()
                self.academic_layouts.clear()
                self.multipanel_layouts.clear()
                self.active_view = None
                return {'project_open': True, 'project_path': self.aprx_path,
                        'opened': bool(aprx_path), 'created': bool(create and not aprx_path),
                        'switched': bool(was_open)}
            if not aprx_path and not create:
                raise _MockError(409, 'NO_OPEN_PROJECT',
                                 'No project is open; pass aprx_path or create_if_missing=true')
            self.aprx_path = str(aprx_path) if aprx_path else 'mock_untitled.aprx'
            self.project_open = True
            return {'project_open': True, 'project_path': self.aprx_path,
                    'opened': True, 'created': bool(create)}

    @staticmethod
    def _required_text(body, key):
        value = body.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _MockError(400, 'INVALID_REQUEST', '%s must be a non-empty string' % key)
        return value.strip()

    @staticmethod
    def _boolean(body, key, default):
        value = body.get(key, default)
        if not isinstance(value, bool):
            raise _MockError(400, 'INVALID_REQUEST', '%s must be a boolean' % key)
        return value

    def _create_map(self, body):
        name = self._required_text(body, 'name')
        clear = self._boolean(body, 'clear_default_basemaps', True)
        basemap = body.get('basemap', 'none')
        if basemap is None:
            basemap = 'none'
        if not isinstance(basemap, str) or basemap.strip().lower() not in BASEMAP_KINDS:
            raise _MockError(400, 'INVALID_REQUEST',
                             'basemap must be one of %s' % ', '.join(BASEMAP_KINDS))
        basemap = basemap.strip().lower()
        with self._lock:
            created = name not in self.maps
            layers = self.maps.setdefault(name, [])
            basemap_layer = None
            if basemap != 'none':
                basemap_layer = 'World Hillshade' if basemap == 'world_hillshade_light' else basemap
                layers.append({'name': basemap_layer, 'data_path': 'basemap://' + basemap,
                               'visible': True})
            return {'map': name, 'created': created, 'clear_default_basemaps': clear,
                    'basemap': basemap, 'basemap_layer': basemap_layer, 'warnings': [],
                    'maps': list(self.maps.keys())}

    def _add_layer(self, body):
        map_name = self._required_text(body, 'map_name')
        data_path = self._required_text(body, 'data_path')
        layer_name = body.get('layer_name')
        if layer_name is not None and not isinstance(layer_name, str):
            raise _MockError(400, 'INVALID_REQUEST', 'layer_name must be a string or null')
        visible = self._boolean(body, 'visible', True)
        transparency = body.get('transparency')
        if transparency is not None:
            if not _is_number(transparency) or not 0 <= transparency <= 100:
                raise _MockError(400, 'INVALID_REQUEST', 'transparency must be a number in 0..100')
            transparency = float(transparency)
        blend_mode = body.get('blend_mode')
        if blend_mode is not None:
            if not isinstance(blend_mode, str) or blend_mode.strip().lower() not in (
                    'normal', 'multiply', 'screen', 'overlay', 'darken', 'lighten'):
                raise _MockError(400, 'INVALID_REQUEST',
                                 'blend_mode must be one of normal, multiply, screen, overlay, darken, lighten')
            blend_mode = blend_mode.strip().lower()
        layer_name = layer_name or Path(data_path).stem or data_path
        entry = {'name': layer_name, 'data_path': data_path, 'visible': visible}
        if transparency is not None:
            entry['transparency'] = transparency
        if blend_mode is not None:
            entry['blend_mode'] = blend_mode
        with self._lock:
            if map_name not in self.maps:
                raise _MockError(404, 'MAP_NOT_FOUND', 'Map %r does not exist' % map_name)
            self.maps[map_name].append(entry)
            return {'map': map_name, 'layer': layer_name, 'data_path': data_path,
                    'visible': visible, 'layers': list(self.maps[map_name])}

    def _style_layer(self, body):
        try:
            payload = _style_payload(body)
        except ValueError as exc:
            raise _MockError(400, 'INVALID_REQUEST', str(exc)) from exc
        with self._lock:
            map_name, layer_name = payload['map_name'], payload['layer_name']
            if map_name not in self.maps:
                raise _MockError(404, 'MAP_NOT_FOUND', 'Map %r does not exist' % map_name)
            layer_names = [entry.get('name') for entry in self.maps[map_name]
                           if isinstance(entry, dict)]
            if layer_name not in layer_names:
                raise _MockError(404, 'LAYER_NOT_FOUND',
                                 'Layer %r does not exist in map %r' % (layer_name, map_name))
            self.layer_styles[(map_name, layer_name)] = dict(payload)
            return {'map': map_name, 'layer': layer_name,
                    'style_kind': payload['style_kind'], 'classes': payload['classes'],
                    'styled': True}

    def _assemble_academic_layout(self, body):
        clear_existing = body.get('clear_existing', True)
        if not isinstance(clear_existing, bool):
            raise _MockError(400, 'INVALID_REQUEST', 'clear_existing must be a boolean')
        try:
            payload = _academic_payload(body)
        except ValueError as exc:
            raise _MockError(400, 'INVALID_REQUEST', str(exc)) from exc
        with self._lock:
            layout_name, map_name = payload['layout_name'], payload['map_name']
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND',
                                 'Layout %r does not exist' % layout_name)
            if map_name not in self.maps:
                raise _MockError(404, 'MAP_NOT_FOUND', 'Map %r does not exist' % map_name)
            elements = ['Map Frame', 'Title', 'Legend', 'Scale Bar', 'North Arrow']
            if payload['double_neatline']:
                elements.append('Double Neatline')
            if payload['graticule']:
                elements.append('Graticule')
            if payload['source_note']:
                elements.append('Source Note')
            if payload['crs_note']:
                elements.append('CRS Note')
            if payload['locator_map_name']:
                elements.append('Locator Map Frame')
            response = {
                'layout': layout_name,
                'map': map_name,
                'map_frame': '%s Map Frame' % map_name,
                'elements_created': elements,
                'warnings': [],
                'assembled': True,
                'cleared_existing': clear_existing,
            }
            request = dict(payload)
            request['clear_existing'] = clear_existing
            self.academic_layouts[layout_name] = {
                'request': request,
                'response': dict(response),
            }
            self.layout_elements[layout_name] = _academic_mock_elements(payload)
            return response

    def _assemble_multipanel_layout(self, body):
        layout_name = self._required_text(body, 'layout_name')
        panels = body.get('panels')
        if not isinstance(panels, list) or not panels:
            raise _MockError(400, 'INVALID_REQUEST', 'panels must be a non-empty list')
        clear_existing = body.get('clear_existing', True)
        if not isinstance(clear_existing, bool):
            raise _MockError(400, 'INVALID_REQUEST', 'clear_existing must be a boolean')
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND', 'Layout %r does not exist' % layout_name)
            created, warnings = [], []
            for idx, panel in enumerate(panels):
                if not isinstance(panel, dict) or not panel.get('map_name'):
                    raise _MockError(400, 'INVALID_REQUEST', 'panels[%d] must specify map_name' % idx)
                pname = panel.get('name') or ('panel_%d' % (idx + 1))
                if panel['map_name'] not in self.maps:
                    warnings.append('%s: map %r does not exist' % (pname, panel['map_name']))
                else:
                    created.append(pname)
            for item in body.get('legends') or []:
                created.append(item.get('name', 'legend'))
            for item in body.get('scalebars') or []:
                created.append(item.get('name', 'scalebar'))
            for item in body.get('north_arrows') or []:
                created.append(item.get('name', 'north_arrow'))
            for i in range(len(body.get('connector_lines') or [])):
                created.append('connector_%d' % (i + 1))
            if body.get('open_view', True):
                self.active_view = layout_name
            response = {
                'layout': layout_name,
                'panels': len(panels),
                'map_frame': panels[0].get('name', 'panel_1'),
                'elements_created': created,
                'warnings': warnings,
                'assembled': True,
                'cleared_existing': clear_existing,
            }
            request = dict(body)
            request['clear_existing'] = clear_existing
            self.multipanel_layouts[layout_name] = {
                'request': request,
                'response': dict(response),
            }
            self.layout_elements[layout_name] = _multipanel_mock_elements(body, panels)
            return response

    def _inspect_layout(self, body):
        layout_name = body.get('layout_name')
        if layout_name is not None and (not isinstance(layout_name, str) or not layout_name.strip()):
            raise _MockError(400, 'INVALID_REQUEST', 'layout_name must be a non-empty string or null')
        with self._lock:
            if layout_name is None:
                active = self.active_view if self.active_view in self.layouts else None
                if active is None:
                    raise _MockError(404, 'LAYOUT_NOT_FOUND',
                                     'No active layout view and no layout_name was provided')
                layout_name = active
            layout_name = layout_name.strip()
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND', 'Layout %r does not exist' % layout_name)
            page = self.layouts[layout_name]
            elements = []
            for name, element in sorted(self.layout_elements.get(layout_name, {}).items()):
                data = {'name': name, 'kind': element.get('kind', 'graphic'),
                        'visible': element.get('visible', True),
                        'rect': [element['x'], element['y'], element['width'], element['height']]}
                kind = data['kind']
                if kind == 'text':
                    data.update({'text': element.get('text'),
                                 'font_name': element.get('font_name'),
                                 'font_size_pt': element.get('font_size_pt'),
                                 'bold': element.get('bold', False),
                                 'italic': element.get('italic', False),
                                 'color_rgb': element.get('color_rgb')})
                elif kind == 'scalebar':
                    data.update({'map_frame': 'map_frame',
                                 'unit': element.get('scalebar_unit', 'kilometers'),
                                 'divisions': element.get('divisions', 4),
                                 'subdivisions': element.get('subdivisions', 2),
                                 'font_name': element.get('font_name'),
                                 'font_size_pt': element.get('font_size_pt')})
                elif kind == 'legend':
                    data.update({'map_frame': 'map_frame',
                                 'title': element.get('legend_title', '图 例'),
                                 'columns': element.get('legend_columns', 1),
                                 'title_size_pt': element.get('legend_title_pt'),
                                 'item_size_pt': element.get('legend_item_pt'),
                                 'items': list(element.get('legend_items', []))})
                elif kind == 'north_arrow':
                    data['map_frame'] = 'map_frame'
                elif kind == 'map_frame':
                    data.update({'map': 'Demo', 'has_graticule': element.get('graticule_visible', True)})
                elements.append(data)
            return {'layout': layout_name,
                    'page_width_mm': page['width_mm'],
                    'page_height_mm': page['height_mm'],
                    'element_count': len(elements),
                    'elements': elements}

    def _batch_tweak_layout(self, body):
        layout_name = self._required_text(body, 'layout_name')
        edits = body.get('edits')
        if not isinstance(edits, (list, tuple)) or not edits:
            raise _MockError(400, 'INVALID_REQUEST', 'edits must be a non-empty array')
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND', 'Layout %r does not exist' % layout_name)
            elements = self.layout_elements.get(layout_name, {})
            results = []
            warnings = []
            touched = set()
            for index, edit in enumerate(edits):
                if not isinstance(edit, dict):
                    raise _MockError(400, 'INVALID_REQUEST', 'edits[%d] must be an object' % index)
                selectors = [key for key in ('element_name', 'element_names', 'match_kind')
                             if edit.get(key) is not None]
                if len(selectors) != 1:
                    raise _MockError(400, 'INVALID_REQUEST',
                                     'edits[%d] needs exactly one of element_name, element_names or match_kind' % index)
                payload = _layout_edit_payload(edit)
                targets = []
                if payload.get('element_name') is None and edit.get('element_name') is not None:
                    payload['element_name'] = edit['element_name']
                if payload.get('element_name') is not None:
                    name = payload['element_name']
                    if name in elements:
                        targets.append(name)
                    else:
                        warnings.append("edit %d: element %r does not exist" % (index, name))
                elif edit.get('element_names') is not None:
                    names = edit['element_names']
                    if not isinstance(names, (list, tuple)) or not names:
                        raise _MockError(400, 'INVALID_REQUEST',
                                         'edits[%d].element_names must be a non-empty array' % index)
                    for name in names:
                        if not isinstance(name, str) or not name.strip():
                            raise _MockError(400, 'INVALID_REQUEST',
                                             'edits[%d].element_names must contain non-empty strings' % index)
                        if name in elements:
                            targets.append(name)
                        else:
                            warnings.append("edit %d: element %r does not exist" % (index, name))
                else:
                    kind = edit.get('match_kind')
                    if not isinstance(kind, str) or kind.strip().lower() not in (
                            'text', 'legend', 'scalebar', 'north_arrow', 'map_frame', 'picture', 'graphic'):
                        raise _MockError(400, 'INVALID_REQUEST',
                                         'edits[%d].match_kind is not a supported element kind' % index)
                    kind = kind.strip().lower()
                    prefix = edit.get('match_prefix')
                    suffix = edit.get('match_suffix')
                    for name, element in elements.items():
                        if element.get('kind', 'graphic') != kind:
                            continue
                        if prefix is not None and not name.startswith(prefix):
                            continue
                        if suffix is not None and not name.endswith(suffix):
                            continue
                        targets.append(name)
                if not targets:
                    warnings.append('edit %d matched no layout elements' % index)
                    continue
                for name in targets:
                    self._apply_mock_edit(elements, name, elements[name], payload)
                    element = elements[name]
                    results.append({'element': name, 'kind': element.get('kind', 'graphic'),
                                    'x_mm': element['x'], 'y_mm': element['y'],
                                    'width_mm': element['width'], 'height_mm': element['height'],
                                    'visible': element['visible'], 'tweaked': True})
                    touched.add(name)
            return {'layout': layout_name, 'tweaked_count': len(touched),
                    'results': results, 'warnings': warnings}

    def _tweak_layout_element(self, body):
        layout_name = self._required_text(body, 'layout_name')
        element_name = self._required_text(body, 'element_name')
        payload = _layout_edit_payload(body)
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND', 'Layout %r does not exist' % layout_name)
            elements = self.layout_elements.get(layout_name, {})
            if element_name not in elements:
                available = ', '.join(sorted(elements)[:12])
                suffix = ' Available elements: %s' % available if available else ''
                raise _MockError(404, 'ELEMENT_NOT_FOUND',
                                 'Element %r does not exist in layout %r.%s'
                                 % (element_name, layout_name, suffix))
            element = elements[element_name]
            if payload.get('text') is not None and not element.get('is_text'):
                raise _MockError(400, 'INVALID_REQUEST',
                                 '%r is not a text element; text can only be changed on '
                                 'title/source_note/crs_note elements' % element_name)
            self._apply_mock_edit(elements, element_name, element, payload)
            return {'layout': layout_name, 'element': element_name,
                    'x_mm': element['x'], 'y_mm': element['y'],
                    'width_mm': element['width'], 'height_mm': element['height'],
                    'visible': element['visible'], 'text': element.get('text'), 'tweaked': True}

    @staticmethod
    def _apply_mock_edit(elements, name, element, edit):
        old_x, old_y = element['x'], element['y']
        x = old_x + edit.get('dx_mm', 0.0)
        y = old_y + edit.get('dy_mm', 0.0)
        if 'x_mm' in edit:
            x = edit['x_mm']
        if 'y_mm' in edit:
            y = edit['y_mm']
        element['x'] = x
        element['y'] = y
        element['width'] = edit.get('width_mm', element['width'])
        element['height'] = edit.get('height_mm', element['height'])
        if edit.get('text') is not None:
            element['text'] = edit['text']
        for key in ('font_name', 'font_size_pt', 'bold', 'italic'):
            if key in edit:
                element[key] = edit[key]
        if 'color_rgb' in edit:
            element['color_rgb'] = edit['color_rgb']
        for key, target in (('scalebar_style', 'scalebar_style'), ('scalebar_unit', 'scalebar_unit'),
                            ('scalebar_divisions', 'divisions'), ('scalebar_subdivisions', 'subdivisions'),
                            ('north_arrow_style', 'north_arrow_style'),
                            ('legend_title', 'legend_title'), ('legend_columns', 'legend_columns'),
                            ('legend_title_pt', 'legend_title_pt'), ('legend_item_pt', 'legend_item_pt'),
                            ('legend_show_layer_name', 'legend_show_layer_name'),
                            ('legend_show_heading', 'legend_show_heading'),
                            ('patch_width_pt', 'patch_width_pt'), ('patch_height_pt', 'patch_height_pt'),
                            ('graticule_size_pt', 'graticule_size_pt'),
                            ('graticule_font', 'graticule_font'),
                            ('graticule_interval', 'graticule_interval'),
                            ('graticule_visible', 'graticule_visible')):
            if key in edit:
                element[target] = edit[key]
        if edit.get('legend_exclude_layers') is not None:
            excluded = set(edit['legend_exclude_layers'])
            element['legend_items'] = [item for item in element.get('legend_items', [])
                                       if item not in excluded]
        if edit.get('visible') is not None:
            element['visible'] = edit['visible']
        if edit.get('include_background', True):
            background = elements.get(name + '_background') or elements.get(name + '_bg')
            if background is not None and background is not element:
                background['x'] += element['x'] - old_x
                background['y'] += element['y'] - old_y
                if edit.get('visible') is not None:
                    background['visible'] = edit['visible']

    def _add_layout_picture(self, body):
        layout_name = self._required_text(body, 'layout_name')
        image_path = self._required_text(body, 'image_path')
        rect = body.get('rect')
        if (not isinstance(rect, (list, tuple)) or len(rect) != 4
                or any(not _is_number(value) for value in rect)):
            raise _MockError(400, 'INVALID_REQUEST',
                             'rect must be [x_mm, y_mm, width_mm, height_mm] of finite numbers')
        if rect[2] <= 0 or rect[3] <= 0:
            raise _MockError(400, 'INVALID_REQUEST', 'rect width_mm and height_mm must be positive')
        name = body.get('name') or 'picture'
        if not isinstance(name, str) or not name.strip():
            raise _MockError(400, 'INVALID_REQUEST', 'name must be a non-empty string or null')
        extension = Path(image_path).suffix.lower()
        if extension not in ('.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff'):
            raise _MockError(400, 'INVALID_REQUEST', 'image_path must be a PNG, JPG, BMP or TIFF file')
        if not Path(image_path).is_file():
            raise _MockError(400, 'INVALID_REQUEST', 'image_path does not exist: %s' % image_path)
        has_card = any(body.get(key) is not None
                       for key in ('border_rgb', 'border_width_pt', 'background_rgb'))
        border_rgb = body.get('border_rgb') or [90, 90, 90]
        if not _valid_rgb(border_rgb):
            raise _MockError(400, 'INVALID_REQUEST', 'border_rgb must be three integers in 0..255 or null')
        border_width = body.get('border_width_pt', 0.8)
        if not _is_number(border_width) or border_width <= 0:
            raise _MockError(400, 'INVALID_REQUEST', 'border_width_pt must be a positive number or null')
        background_rgb = body.get('background_rgb') or [255, 255, 255]
        if not _valid_rgb(background_rgb):
            raise _MockError(400, 'INVALID_REQUEST', 'background_rgb must be three integers in 0..255 or null')
        rect_values = [float(value) for value in rect]
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND', 'Layout %r does not exist' % layout_name)
            self.layout_pictures.setdefault(layout_name, {})[name.strip()] = {
                'image_path': image_path,
                'rect': rect_values,
                'card': has_card,
                'border_rgb': [int(channel) for channel in border_rgb],
                'border_width_pt': float(border_width),
                'background_rgb': [int(channel) for channel in background_rgb],
            }
            return {
                'layout': layout_name,
                'element': name.strip(),
                'image_path': image_path,
                'rect': rect_values,
                'card': has_card,
                'created': True,
            }

    def _create_layout(self, body):
        name = self._required_text(body, 'name')
        width = body.get('width_mm', 420.0)
        height = body.get('height_mm', 297.0)
        if not _is_number(width) or width <= 0 or not _is_number(height) or height <= 0:
            raise _MockError(400, 'INVALID_REQUEST', 'width_mm and height_mm must be positive')
        open_view = self._boolean(body, 'open_view', True)
        template_pagx = body.get('template_pagx')
        if template_pagx is not None:
            if not isinstance(template_pagx, str) or not template_pagx.strip():
                raise _MockError(400, 'INVALID_REQUEST',
                                 'template_pagx must be a non-empty string or null')
            template_pagx = template_pagx.strip()
            if not Path(template_pagx).is_file():
                raise _MockError(400, 'INVALID_REQUEST',
                                 'template_pagx does not exist: %s' % template_pagx)
        with self._lock:
            created = name not in self.layouts
            self.layouts[name] = {'width_mm': float(width), 'height_mm': float(height),
                                  'open_view': open_view, 'template_pagx': template_pagx}
            return {'layout': name, 'width_mm': float(width), 'height_mm': float(height),
                    'open_view': open_view, 'template_pagx': template_pagx,
                    'created': created, 'layouts': list(self.layouts.keys())}

    def _save_layout_template(self, body):
        layout_name = self._required_text(body, 'layout_name')
        output_path = self._required_text(body, 'output_path')
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND',
                                 'Layout %r does not exist' % layout_name)
        size = 0
        if self.write_output:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(('MOCK Pro layout template: %s\n' % layout_name).encode('utf-8'))
                size = target.stat().st_size
            except OSError as exc:
                raise _MockError(500, 'EXPORT_FAILED',
                                 'Mock layout template failed: %s' % exc) from exc
        return {'layout': layout_name, 'output_path': output_path,
                'saved': True, 'bytes': size}

    def _export_layout(self, body):
        layout_name = self._required_text(body, 'layout_name')
        output_path = self._required_text(body, 'output_path')
        dpi = body.get('dpi', 300)
        if not _is_number(dpi) or dpi <= 0:
            raise _MockError(400, 'INVALID_REQUEST', 'dpi must be a positive number')
        with self._lock:
            if layout_name not in self.layouts:
                raise _MockError(404, 'LAYOUT_NOT_FOUND',
                                 'Layout %r does not exist' % layout_name)
        size = 0
        if self.write_output:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(('MOCK Pro layout export: %s @ %s DPI\n'
                                    % (layout_name, dpi)).encode('utf-8'))
                size = target.stat().st_size
            except OSError as exc:
                raise _MockError(500, 'EXPORT_FAILED', 'Mock export failed: %s' % exc) from exc
        return {'layout': layout_name, 'output_path': output_path, 'dpi': dpi,
                'exported': True, 'bytes': size}

    def _save_project(self):
        with self._lock:
            if not self.project_open:
                raise _MockError(409, 'NO_OPEN_PROJECT', 'No project is open')
            return {'saved': True, 'project_path': self.aprx_path}

    def _run_arcpy(self, body):
        action = self._required_text(body, 'action')
        params = body.get('params', {})
        if not isinstance(params, dict):
            raise _MockError(400, 'INVALID_REQUEST', 'params must be an object')
        return {'action': action, 'params': params,
                'result': {'mock': True, 'action': action, 'status': 'ok'}}

    # --- envelope/response -------------------------------------------------------------------
    def _send_envelope(self, handler, status, ok, data, error, started):
        elapsed = round((time.perf_counter() - started) * 1000.0, 3)
        payload = {'ok': bool(ok), 'api_version': BRIDGE_API_VERSION,
                   'data': data if ok else None, 'error': error if not ok else None,
                   'elapsed_ms': elapsed}
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        try:
            handler.send_response(status)
            handler.send_header('Content-Type', 'application/json; charset=utf-8')
            handler.send_header('Content-Length', str(len(body)))
            handler.send_header('Connection', 'close')
            handler.close_connection = True
            handler.end_headers()
            handler.wfile.write(body)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _send_raw(self, handler, status, raw_body):
        if isinstance(raw_body, bytes):
            body = raw_body
        else:
            body = str(raw_body).encode('utf-8')
        try:
            handler.send_response(status)
            handler.send_header('Content-Type', 'text/plain; charset=utf-8')
            handler.send_header('Content-Length', str(len(body)))
            handler.send_header('Connection', 'close')
            handler.close_connection = True
            handler.end_headers()
            handler.wfile.write(body)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
