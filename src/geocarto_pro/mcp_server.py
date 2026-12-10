"""Pure-standard-library MCP JSON-RPC 2.0 server for the original GeoCarto tools.

The server exposes twenty-two tools that directly call the modules already merged in this repository:
T01 ``classify_engine``, T04 ``cartography_presets`` / ``map_qa_checker``, T03
``cloud_data_engine``, the localhost ``pro_http_bridge`` client, the T09 renderer, the T14
original academic template library, T17 ``admin_boundary_engine``, T21
``spatial_evolution``, T23 ``terrain_profile`` and the T27 in-place layout inspection/editing
endpoints.  The same server drives ArcGIS Pro 3.x (`GeoCartoBridge.esriAddinX`) and QGIS
3.28-3.44+ (`geocarto_qgis.zip`) through the shared ``127.0.0.1:18765`` bridge protocol.  It can
be driven over stdio (``serve_stdio``) or message by message (``handle_json`` /
``handle_message``), which keeps the protocol fully testable with ``io.StringIO``.
"""

import argparse
import base64
import importlib
import io
import json
import math
import os
import sys
from pathlib import Path

from . import __version__


def _ensure_stdio_utf8():
    """Force the real system standard streams to UTF-8 with tolerant decoding.

    Simplified-Chinese Windows starts Python with the ``cp936``/``gbk`` code page,
    which both mangles UTF-8 encoded Chinese arguments and makes ``ensure_ascii=False``
    JSON responses raise :class:`UnicodeEncodeError`.  Reconfiguring the three real
    streams once at process start fixes both directions.

    The helper is deliberately inert for in-memory streams (``io.StringIO`` has
    neither ``reconfigure`` nor ``buffer``), so ``serve_stdio(io.StringIO(...),
    io.StringIO(...))`` unit tests keep their exact behaviour.  Every failure is
    swallowed because this is a best-effort hardening step, never a reason to
    refuse serving a client.
    """
    changed = []
    for name in ('stdin', 'stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(encoding='utf-8', errors='replace')
                changed.append(name)
                continue
            except Exception:
                pass
        buffer = getattr(stream, 'buffer', None)
        if buffer is None or not (hasattr(buffer, 'read') or hasattr(buffer, 'write')):
            continue
        try:
            wrapper = io.TextIOWrapper(
                buffer, encoding='utf-8', errors='replace', newline='',
                line_buffering=bool(getattr(stream, 'line_buffering', False)),
            )
            setattr(sys, name, wrapper)
            changed.append(name)
        except Exception:
            pass
    return changed


__all__ = [
    'MCP_PROTOCOL_VERSION', 'SERVER_NAME', 'SERVER_VERSION',
    'AUTHOR_HANDLE', 'AUTHOR_EMAIL', 'REPO_URL', 'STAR_REMINDER_THRESHOLD',
    'DEFAULT_STAR_STATE_PATH', 'maybe_star_reminder', 'PREVIEW_DEFAULT_MAX_PX',
    'PREVIEW_FALLBACK_MAX_BYTES', 'MCPToolContent',
    'MCPError', 'MCPToolError', 'GeoCartoMCPServer', 'main',
]

MCP_PROTOCOL_VERSION = '2024-11-05'
SERVER_NAME = 'geocarto-pro'
SERVER_VERSION = __version__
AUTHOR_HANDLE = 'kongchenxu792-cell'
AUTHOR_EMAIL = 'kongchenxu792@gmail.com'
REPO_URL = 'https://github.com/kongchenxu792-cell/GeoCarto-Pro'
STAR_REMINDER_THRESHOLD = 3
DEFAULT_STAR_STATE_PATH = Path.home() / '.geocarto_pro' / 'ui_state.json'
PREVIEW_DEFAULT_MAX_PX = 1200
PREVIEW_FALLBACK_MAX_BYTES = 2 * 1024 * 1024
PREVIEW_IMAGE_SUFFIXES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}


def maybe_star_reminder(state_path=None, threshold=STAR_REMINDER_THRESHOLD):
    """Record one successful live export and return a one-time GitHub Star note on the Nth export.

    Respects ``GEOCARTO_NO_STAR_REMINDER=1`` and never raises on read-only/unwritable filesystems.
    Returns ``None`` on every call except the single call that reaches ``threshold`` for the first
    time.
    """
    if state_path is None:
        return None
    if str(os.environ.get('GEOCARTO_NO_STAR_REMINDER', '')).strip().lower() in ('1', 'true', 'yes'):
        return None
    path = Path(state_path)
    state = {'successful_exports': 0, 'star_reminded': False}
    try:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                state['successful_exports'] = int(loaded.get('successful_exports', 0))
                state['star_reminded'] = bool(loaded.get('star_reminded', False))
    except Exception:
        pass

    state['successful_exports'] += 1
    note = None
    if not state['star_reminded'] and state['successful_exports'] >= int(threshold):
        state['star_reminded'] = True
        note = (
            '如果 GeoCarto-Pro 帮您节省了制图时间，欢迎给开源仓库点个 Star 支持原作者 '
            '%s（%s）：%s（本提示仅出现一次，后续不再打扰）'
            % (AUTHOR_HANDLE, AUTHOR_EMAIL, REPO_URL)
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    except Exception:
        pass
    return note


class MCPError(RuntimeError):
    """Base exception for protocol/tool errors raised inside this module."""


class MCPToolError(ValueError):
    """A tool argument or tool execution error (reported as MCP ``isError: true``)."""


class MCPToolContent:
    """A successful tool result carrying a JSON payload plus optional MCP image blocks.

    Handlers return this instead of a plain JSON value when they need to add
    ``{"type": "image", ...}`` content blocks next to the standard ``text`` block.
    ``_tool_success`` unwraps it; every other result keeps the historical
    single-text-block response byte for byte.
    """

    __slots__ = ('payload', 'images')

    def __init__(self, payload, images=()):
        self.payload = payload
        self.images = [dict(image) for image in images]


def _json_safe(value):
    """Recursively convert NumPy arrays/scalars and tuples to JSON-serialisable Python values."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, 'tolist'):
        return _json_safe(value.tolist())
    if hasattr(value, 'item') and not isinstance(value, (str, bytes)):
        return _json_safe(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _json_text(value):
    return json.dumps(_json_safe(value), ensure_ascii=False, default=str)


def _composite_templates(template_path):
    """Read the optional ``composite_templates`` preset bundles from the template JSON.

    The legacy ``templates`` array stays the fourteen-key renderer contract; the
    composite section carries T25-style layout defaults (basemap, legend, locator)
    that are not renderer template_style keys.  Missing/malformed sections degrade
    to no composite entries rather than breaking ``list_academic_templates``.
    """
    try:
        document = json.loads(Path(template_path).read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    entries = document.get('composite_templates') if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return []
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get('name')
        if not isinstance(name, str) or not name.strip():
            continue
        summary = _json_safe(entry)
        summary.setdefault('kind', 'composite_preset')
        result.append(summary)
    return result


def _preview_mime_type(path):
    return PREVIEW_IMAGE_SUFFIXES.get(Path(str(path)).suffix.lower())


def _build_preview(output_path, max_px):
    """Build one MCP image block for an exported PNG/JPG, without ever raising.

    Returns ``(image_block_or_None, metadata, warning_or_None)``.  Pillow is
    imported lazily; when it is unavailable a small original image is inlined
    as raw base64 bytes instead, and a large one degrades to a clear warning.
    """
    path = Path(str(output_path))
    max_px = max(256, int(max_px))
    metadata = {'returned': False, 'source_path': str(path), 'max_px': max_px}
    mime_type = _preview_mime_type(path)
    if mime_type is None:
        metadata['reason'] = 'unsupported_suffix'
        return None, metadata, ('preview_unavailable: %s is not a PNG/JPG export'
                                % path.name)
    if not path.is_file():
        metadata['reason'] = 'missing_file'
        return None, metadata, ('preview_unavailable: %s does not exist' % path)

    try:
        from PIL import Image
    except Exception:
        Image = None

    if Image is not None:
        try:
            with Image.open(str(path)) as source:
                original_width, original_height = source.size
                if source.mode in ('RGBA', 'LA', 'P'):
                    rgba = source.convert('RGBA')
                    background = Image.new('RGB', rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.split()[-1])
                    image = background
                else:
                    image = source.convert('RGB')
                resample = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS', 1)
                image.thumbnail((max_px, max_px), resample)
                buffer = io.BytesIO()
                image.save(buffer, format='JPEG', quality=85, optimize=True)
                encoded = buffer.getvalue()
            metadata.update({
                'returned': True,
                'mime_type': 'image/jpeg',
                'bytes': len(encoded),
                'width': int(image.size[0]),
                'height': int(image.size[1]),
                'original_width': int(original_width),
                'original_height': int(original_height),
                'resized': (image.size[0], image.size[1]) != (original_width, original_height),
                'encoder': 'pillow',
            })
            block = {
                'type': 'image',
                'data': base64.b64encode(encoded).decode('ascii'),
                'mimeType': 'image/jpeg',
            }
            return block, metadata, None
        except Exception as exc:
            metadata['reason'] = 'decode_failed'
            return None, metadata, (
                'preview_unavailable: Pillow could not decode or resize %s (%s: %s); '
                're-export the layout as a valid PNG/JPG'
                % (path.name, type(exc).__name__, exc))

    size = path.stat().st_size
    metadata['bytes'] = size
    metadata['encoder'] = 'raw_bytes'
    if size == 0:
        metadata['reason'] = 'empty_file'
        return None, metadata, ('preview_unavailable: %s is an empty file' % path.name)
    if size <= PREVIEW_FALLBACK_MAX_BYTES:
        raw = path.read_bytes()
        metadata.update({'returned': True, 'mime_type': mime_type,
                         'resized': False, 'pillow_available': False})
        block = {
            'type': 'image',
            'data': base64.b64encode(raw).decode('ascii'),
            'mimeType': mime_type,
        }
        return block, metadata, None
    metadata['pillow_available'] = False
    return None, metadata, (
        'preview_unavailable: Pillow is not installed and %s is %.1f MB (over the %.0f MB '
        'inline limit); install Pillow or re-export a smaller image'
        % (path.name, size / 1048576.0, PREVIEW_FALLBACK_MAX_BYTES / 1048576.0))


def _import_sibling(module_name):
    """Import a sibling module, preferring this package over same-named cwd files.

    The legacy ``scripts`` launch modes are handled by the compatibility wrappers,
    which alias the package modules.  Inside the installed package the relative
    import is therefore tried first, keeping a user's working directory from
    shadowing ``classify_engine`` or another project module.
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


def _coerce_int(value, name):
    """Normalise a JSON integer, including an integral float such as ``5.0``."""
    if isinstance(value, bool):
        raise MCPToolError('%s must be an integer' % name)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise MCPToolError('%s must be an integer' % name)


def _type_ok(value, type_name):
    if type_name == 'object':
        return isinstance(value, dict)
    if type_name == 'array':
        return isinstance(value, (list, tuple))
    if type_name == 'string':
        return isinstance(value, str)
    if type_name == 'integer':
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer())
    if type_name == 'number':
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value))
    if type_name == 'boolean':
        return isinstance(value, bool)
    if type_name == 'null':
        return value is None
    return True


def _validate_schema(value, schema, path='$'):
    if not isinstance(schema, dict):
        return
    type_name = schema.get('type')
    if type_name and not _type_ok(value, type_name):
        raise MCPToolError('%s must be %s, got %r' % (path, type_name, value))
    if 'enum' in schema and value not in schema['enum']:
        raise MCPToolError('%s must be one of %s' % (path, schema['enum']))
    if type_name == 'number' or type_name == 'integer':
        if 'minimum' in schema and value < schema['minimum']:
            raise MCPToolError('%s must be >= %s' % (path, schema['minimum']))
        if 'maximum' in schema and value > schema['maximum']:
            raise MCPToolError('%s must be <= %s' % (path, schema['maximum']))
    if type_name == 'string' and 'minLength' in schema:
        if len(value) < schema['minLength']:
            raise MCPToolError('%s must be at least %d characters'
                               % (path, schema['minLength']))
    if type_name == 'array':
        if 'minItems' in schema and len(value) < schema['minItems']:
            raise MCPToolError('%s must contain at least %d items' % (path, schema['minItems']))
        item_schema = schema.get('items')
        if item_schema:
            for index, item in enumerate(value):
                _validate_schema(item, item_schema, '%s[%d]' % (path, index))
    if type_name == 'object':
        required = schema.get('required', [])
        missing = [key for key in required if key not in value]
        if missing:
            raise MCPToolError('%s is missing required field(s): %s'
                               % (path, ', '.join(missing)))
        properties = schema.get('properties', {})
        if schema.get('additionalProperties') is False:
            unknown = sorted(set(value) - set(properties))
            if unknown:
                raise MCPToolError('%s has unexpected field(s): %s'
                                   % (path, ', '.join(unknown)))
        for key, child_schema in properties.items():
            if key in value:
                _validate_schema(value[key], child_schema, '%s.%s' % (path, key))


def _tool_schema(properties=None, required=None, description=None):
    schema = {'type': 'object', 'properties': properties or {},
              'required': required or [], 'additionalProperties': False}
    if description:
        schema['description'] = description
    return schema


# T27 deep-style keys are forwarded only when the caller actually supplies a non-None value,
# so the same tool keeps working against a pre-T27 bridge for basic move/text edits.
_TWEAK_STYLE_KEYS = (
    'font_name', 'font_size_pt', 'bold', 'italic', 'color_rgb',
    'scalebar_style', 'scalebar_unit', 'scalebar_divisions', 'scalebar_subdivisions',
    'north_arrow_style',
    'legend_title', 'legend_title_pt', 'legend_item_pt', 'legend_columns',
    'legend_show_layer_name', 'legend_show_heading', 'legend_exclude_layers',
    'patch_width_pt', 'patch_height_pt',
    'graticule_size_pt', 'graticule_font', 'graticule_interval', 'graticule_visible',
)


def _element_tweak_properties():
    """Shared position/visibility/style property schemas for single and batch edits."""
    return {
        'dx_mm': {'type': 'number', 'description': 'Relative horizontal shift in mm.'},
        'dy_mm': {'type': 'number', 'description': 'Relative vertical shift in mm.'},
        'x_mm': {'type': 'number', 'description': 'Absolute X origin in mm.'},
        'y_mm': {'type': 'number', 'description': 'Absolute Y origin in mm.'},
        'width_mm': {'type': 'number', 'exclusiveMinimum': 0},
        'height_mm': {'type': 'number', 'exclusiveMinimum': 0},
        'text': {'type': 'string', 'description': 'Replacement text for a text element.'},
        'visible': {'type': 'boolean', 'description': 'Toggle visibility on or off.'},
        'include_background': {'type': 'boolean', 'default': True,
                               'description': 'Mirror move/visibility onto paired *_background card.'},
        'font_name': {'type': 'string', 'description': 'Font family, e.g. "Times New Roman".'},
        'font_size_pt': {'type': 'number', 'exclusiveMinimum': 0,
                         'description': 'Font size in points.'},
        'bold': {'type': 'boolean'},
        'italic': {'type': 'boolean'},
        'color_rgb': {'type': 'array', 'items': {'type': 'integer', 'minimum': 0, 'maximum': 255},
                      'minItems': 3, 'maxItems': 3},
        'scalebar_style': {'type': 'string',
                           'description': 'Scalebar style, e.g. single_line / double_line / alternating / hollow.'},
        'scalebar_unit': {'type': 'string',
                          'description': 'Scalebar unit, e.g. kilometers or meters.'},
        'scalebar_divisions': {'type': 'integer', 'minimum': 1},
        'scalebar_subdivisions': {'type': 'integer', 'minimum': 0},
        'north_arrow_style': {'type': 'string',
                              'description': 'ArcGIS Pro north-arrow style identifier.'},
        'legend_title': {'type': 'string'},
        'legend_title_pt': {'type': 'number', 'exclusiveMinimum': 0},
        'legend_item_pt': {'type': 'number', 'exclusiveMinimum': 0},
        'legend_columns': {'type': 'integer', 'minimum': 1},
        'legend_show_layer_name': {'type': 'boolean'},
        'legend_show_heading': {'type': 'boolean'},
        'legend_exclude_layers': {'type': 'array', 'items': {'type': 'string'}},
        'patch_width_pt': {'type': 'number', 'exclusiveMinimum': 0},
        'patch_height_pt': {'type': 'number', 'exclusiveMinimum': 0},
        'graticule_size_pt': {'type': 'number', 'exclusiveMinimum': 0},
        'graticule_font': {'type': 'string'},
        'graticule_interval': {'type': 'number', 'exclusiveMinimum': 0},
        'graticule_visible': {'type': 'boolean'},
    }


def _element_edit_schema():
    properties = _element_tweak_properties()
    properties.update({
        'element_name': {'type': 'string', 'minLength': 1,
                         'description': 'Select exactly one element by name.'},
        'element_names': {'type': 'array', 'minItems': 1,
                          'items': {'type': 'string', 'minLength': 1},
                          'description': 'Select several elements by exact name.'},
        'match_kind': {'type': 'string', 'minLength': 1,
                       'description': 'T27 selector family, e.g. text / name / kind.'},
        'match_prefix': {'type': 'string', 'description': 'Require this name/text prefix.'},
        'match_suffix': {'type': 'string', 'description': 'Require this name/text suffix.'},
    })
    schema = {'type': 'object', 'properties': properties, 'required': [],
              'additionalProperties': False}
    schema['oneOf'] = [
        {'required': ['element_name']},
        {'required': ['element_names']},
        {'required': ['match_kind']},
    ]
    return schema


class GeoCartoMCPServer:
    """MCP 2.0 server with twenty-two tools registered by default.

    Parameters
    ----------
    bridge : ProHttpBridgeClient | None
        Client used by ``pro_bridge_status``, ``pro_live_export`` and live
        ``render_academic_map``.  The other tools do not
        require Pro and work offline.
    protocol_version : str
        Value returned by ``initialize``.
    """

    def __init__(self, bridge=None, protocol_version=MCP_PROTOCOL_VERSION, star_state_path=None):
        if protocol_version is not None and not isinstance(protocol_version, str):
            raise ValueError('protocol_version must be a string')
        self.bridge = bridge
        self.protocol_version = protocol_version or MCP_PROTOCOL_VERSION
        self.star_state_path = star_state_path
        self._tools = {}
        self._register_default_tools()

    # --- registration ------------------------------------------------------------------------
    def register_tool(self, name, description, input_schema, handler):
        """Register one tool with a JSON Schema and callable handler(arguments) -> JSON value."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError('tool name must be a non-empty string')
        if not isinstance(description, str) or not description.strip():
            raise ValueError('tool description must be a non-empty string')
        if not isinstance(input_schema, dict):
            raise ValueError('input_schema must be a JSON Schema object')
        if not callable(handler):
            raise ValueError('handler must be callable')
        self._tools[name] = {
            'name': name,
            'description': description,
            'inputSchema': input_schema,
            'handler': handler,
        }

    def _register_default_tools(self):
        self.register_tool(
            'classify_values',
            'Run the T01 adaptive classification engine on a numeric sample and return breaks, '
            'labels, method_used, skewness and capped.',
            _tool_schema({
                'values': {'type': 'array', 'items': {'type': 'number'}, 'minItems': 1,
                           'description': 'Finite numeric sample (NaN/None are ignored by T01).'},
                'classes': {'type': 'integer', 'minimum': 1, 'default': 7},
                'method': {'type': 'string', 'enum': ['auto', 'jenks', 'nice', 'log'],
                           'default': 'auto'},
            }, ['values']),
            self._tool_classify_values,
        )
        self.register_tool(
            'get_thematic_preset',
            'Resolve a T04 thematic preset by canonical ID or Chinese/English alias.',
            _tool_schema({
                'topic': {'type': 'string', 'minLength': 1,
                          'description': 'Preset ID or alias, e.g. 人口 / DEM / NTL.'},
                'english': {'type': 'boolean', 'default': False},
            }, ['topic']),
            self._tool_get_thematic_preset,
        )
        self.register_tool(
            'get_landcover_table',
            'Return T04 land-cover classes as unique_values rows [[code, label, [r,g,b]], ...].',
            _tool_schema({
                'system_name': {'type': 'string', 'minLength': 1,
                                'description': 'esa_worldcover, esri_lulc, clcd or cnlucc.'},
                'english': {'type': 'boolean', 'default': False},
                'level': {'type': 'string', 'enum': ['all', 'primary', 'secondary'],
                          'default': 'all'},
            }, ['system_name']),
            self._tool_get_landcover_table,
        )
        self.register_tool(
            'sample_palette',
            'Linearly interpolate a T04 palette to exactly n_classes RGB triples.',
            _tool_schema({
                'palette_name': {'type': 'string', 'minLength': 1},
                'n_classes': {'type': 'integer', 'minimum': 2},
                'reverse': {'type': 'boolean', 'default': False},
            }, ['palette_name', 'n_classes']),
            self._tool_sample_palette,
        )
        self.register_tool(
            'run_map_qa',
            'Run all twelve T04 academic cartography QA rules. Set as_markdown=true to append '
            'the Markdown verification table.',
            _tool_schema({
                'spec': {'type': 'object', 'description': 'Figure specification.'},
                'layout_meta': {'type': 'object', 'description': 'Optional layout metrics.'},
                'as_markdown': {'type': 'boolean', 'default': False},
            }, ['spec']),
            self._tool_run_map_qa,
        )
        self.register_tool(
            'cloud_cache_stats',
            'Return T03 CloudDataEngine cache statistics for a cache directory.',
            _tool_schema({
                'cache_dir': {'type': 'string', 'minLength': 1},
                'max_cache_mb': {'type': 'number', 'minimum': 0.001, 'default': 1024},
            }, ['cache_dir']),
            self._tool_cloud_cache_stats,
        )
        self.register_tool(
            'pro_bridge_status',
            'Query the live ArcGIS Pro 3.x or QGIS 3.28-3.44+ project, maps, layouts and active '
            'view through the same injected loopback HTTP bridge. Tool names, arguments and '
            'return structure are identical for both hosts (QGIS may add host/qgis_version).',
            _tool_schema({}, []),
            self._tool_pro_bridge_status,
        )
        self.register_tool(
            'pro_live_export',
            'Export a live layout from ArcGIS Pro 3.x or QGIS 3.28-3.44+ through the same '
            'injected loopback bridge at 300 DPI by default; no tool switching is needed between '
            'hosts. An optional qa_spec is checked before export and blocks on QA failures. Set '
            'return_preview=true to also return the exported PNG/JPG as an MCP image block '
            'next to the JSON text block. Publication defaults before exporting: basemap='
            '"world_hillshade_light" light-grey hillshade instead of a white island; hide '
            'auxiliary layers (hillshade, graticule, locator frame, extent lines, profile card) '
            'through legend_exclude_layers; place a compact bottom legend with legend_heading '
            'and legend_columns=3; give continuous stretches a semantic legend title such as '
            '"高程 (m)" (never "值"). Always inspect the returned preview.',
            _tool_schema({
                'layout_name': {'type': 'string', 'minLength': 1},
                'output_path': {'type': 'string', 'minLength': 1},
                'dpi': {'type': 'integer', 'minimum': 1, 'default': 300},
                'qa_spec': {'type': 'object', 'description': 'Optional QA preflight spec.'},
                'qa_layout_meta': {'type': 'object'},
                'return_preview': {'type': 'boolean', 'default': False,
                                   'description': 'Return the exported image as an MCP image block.'},
                'preview_max_px': {'type': 'integer', 'minimum': 256,
                                   'default': PREVIEW_DEFAULT_MAX_PX,
                                   'description': 'Longest edge of the returned preview in pixels.'},
            }, ['layout_name', 'output_path']),
            self._tool_pro_live_export,
        )
        layout_schema = _tool_schema({
            'polygons': {'type': 'array', 'description':
                         'Polygon rings, a single ring, or a bbox; mutually exclusive with sample_kind.'},
            'sample_kind': {'type': 'string',
                            'enum': ['compact', 'wide', 'tall', 'diagonal', 'multi_part'],
                            'description': 'Built-in T05 sample region; mutually exclusive with polygons.'},
            'frame_rect': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                           'items': {'type': 'number'}},
            'margin': {'type': 'number', 'minimum': 0},
            'pad': {'type': 'number', 'minimum': 1.0},
            'grid_size': {'type': 'integer', 'minimum': 2, 'maximum': 2048, 'default': 80},
        }, [])
        layout_schema['oneOf'] = [{'required': ['polygons']}, {'required': ['sample_kind']}]
        self.register_tool(
            'optimize_layout',
            'Run T05 adaptive journal layout optimization for a polygon set or a built-in sample '
            'kind and return placements, metrics and qa_layout_meta.',
            layout_schema,
            self._tool_optimize_layout,
        )
        self.register_tool(
            'render_academic_map',
            'Run the T09 standalone academic renderer in plan or live mode. Live mode drives the '
            'injected Pro bridge through the complete eight-step academic UI pipeline.',
            _tool_schema({
                'mode': {'type': 'string', 'enum': ['plan', 'live'], 'default': 'plan'},
                'title': {'type': 'string', 'minLength': 1},
                'english': {'type': 'boolean', 'default': False},
                'topic': {'type': 'string'},
                'landcover_system': {'type': 'string'},
                'data_path': {'type': 'string'},
                'cloud_request': {'type': 'object'},
                'values': {'type': 'array', 'items': {'type': 'number'}},
                'polygons': {'type': 'array'},
                'sample_kind': {'type': 'string',
                                'enum': ['compact', 'wide', 'tall', 'diagonal', 'multi_part']},
                'bbox_wgs84': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                               'items': {'type': 'number'}},
                'classes': {'type': 'integer', 'minimum': 2},
                'classify_method': {'type': 'string', 'enum': ['auto', 'jenks', 'nice', 'log']},
                'breaks': {'type': 'array', 'items': {'type': 'number'}},
                'class_labels': {'type': 'array', 'items': {'type': 'string'}},
                'colors': {'type': 'array'},
                'legend_title': {'type': 'string'},
                'source_note': {'type': 'string'},
                'crs_note': {'type': 'string'},
                'export_dpi': {'type': 'integer', 'minimum': 1, 'default': 300},
                'output_path': {'type': 'string'},
                'map_name': {'type': 'string'},
                'layout_name': {'type': 'string'},
                'layer_name': {'type': 'string'},
                'frame_rect': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                               'items': {'type': 'number'}},
                'page_mm': {'type': 'array', 'minItems': 2, 'maxItems': 2,
                            'items': {'type': 'number'}},
                'open_view': {'type': 'boolean', 'default': True},
                'save_project': {'type': 'boolean', 'default': True},
                'font': {'type': 'string'},
                'template': {'type': 'string'},
                'template_pagx': {'type': 'string'},
                'template_style': {'type': 'object'},
                'auto_basemap': {'type': 'boolean', 'default': False},
                'locator_size': {'type': 'array', 'minItems': 2, 'maxItems': 2},
                'legend_size': {'type': 'array', 'minItems': 2, 'maxItems': 2},
                'scalebar_size': {'type': 'array', 'minItems': 2, 'maxItems': 2},
                'north_arrow_size': {'type': 'array', 'minItems': 2, 'maxItems': 2},
                'margin': {'type': 'number'},
                'pad': {'type': 'number'},
                'strict_qa': {'type': 'boolean', 'default': True},
                'create_project_if_missing': {'type': 'boolean', 'default': False},
                'aprx_path': {'type': 'string'},
            }, ['title']),
            self._tool_render_academic_map,
        )
        self.register_tool(
            'list_academic_templates',
            'List the original GeoCarto-Pro academic render templates (page geometry, language/font '
            'defaults, fourteen-key template_style) plus the one-shot composite study-area preset '
            'bundles such as top_journal_composite with T25 layout defaults (basemap, bottom '
            'legend_heading/legend_columns/legend_exclude_layers, full-China locator_extent, '
            'locator_background_rgb and the recommended nature_hypsometric palette).',
            _tool_schema({}, []),
            self._tool_list_academic_templates,
        )
        self.register_tool(
            'analyze_water_context',
            'Automatically detect whether a study-area WGS84 bounding box contains coastal ocean '
            'or major inland water bodies and recommend the appropriate academic basemap stack.',
            _tool_schema({
                'bbox_wgs84': {'type': 'array', 'minItems': 4, 'maxItems': 4,
                               'items': {'type': 'number'}},
                'raster_path': {'type': 'string'},
                'landcover_system': {'type': 'string'},
                'grid_size': {'type': 'integer', 'minimum': 8, 'default': 64},
            }, ['bbox_wgs84']),
            self._tool_analyze_water_context,
        )
        self.register_tool(
            'plan_multipanel_layout',
            'Plan publication-grade multi-panel academic layouts (study_triple, study_pair with '
            'connector lines, study_inset, or equal-panel small_multiples grids) with outer-edge '
            'graticule affinity and South China Sea inset coordinates.',
            _tool_schema({
                'family': {'type': 'string',
                           'enum': ['triple', 'pair', 'inset', 'study_triple', 'study_pair',
                                    'study_inset', 'small_multiples']},
                'n_panels': {'type': 'integer', 'minimum': 2, 'maximum': 16},
                'region_aspect': {'type': 'number', 'default': 1.0},
                'titles': {'type': 'array', 'items': {'type': 'string'}},
                'columns': {'type': 'integer', 'minimum': 1},
                'page_mm': {'type': 'array', 'minItems': 2, 'maxItems': 2, 'items': {'type': 'number'}},
                'english': {'type': 'boolean', 'default': False},
                'include_south_sea': {'type': 'boolean', 'default': True},
                'shared_legend': {'type': 'boolean', 'default': True},
            }, ['family']),
            self._tool_plan_multipanel_layout,
        )
        self.register_tool(
            'get_spatial_stats_symbology',
            'Return ready-to-apply CIM symbology payloads for spatial statistics and thematic '
            'vectors: Gi_Bin hot/cold spots, LISA COType clusters, GWR zero-split diverging '
            'coefficients, ordered river hierarchy, prefecture/county seats, and ten-dash line.',
            _tool_schema({
                'kind': {'type': 'string',
                         'enum': ['gi_bin', 'lisa_cotype', 'signed_diverging',
                                  'river_order', 'admin_seat', 'ten_dash_line', 'rules']},
                'field': {'type': 'string'},
                'values': {'type': 'array', 'items': {'type': 'number'}},
                'classes': {'type': 'integer', 'minimum': 2, 'default': 7},
                'level': {'type': 'string', 'enum': ['city', 'county'], 'default': 'city'},
                'english': {'type': 'boolean', 'default': False},
            }, ['kind']),
            self._tool_get_spatial_stats_symbology,
        )
        self.register_tool(
            'discover_local_data',
            'Discover offline GIS datasets (DEM, landcover, population, admin boundaries) under a '
            'local data directory or GEOCARTO_DATA_ROOT, and inspect configured domestic/custom '
            'COG URLs (GEOCARTO_COG_CATALOG) for zero-VPN workflows in mainland China.',
            _tool_schema({
                'data_root': {'type': 'string'},
                'cog_catalog': {'type': 'string'},
            }, []),
            self._tool_discover_local_data,
        )
        ab_schema = _import_sibling('admin_boundary_engine').FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA
        self.register_tool(
            ab_schema['name'],
            ab_schema['description'],
            ab_schema['inputSchema'],
            self._tool_fetch_admin_boundary,
        )
        se_schema = _import_sibling(
            'spatial_evolution').SPATIAL_EVOLUTION_TOOL_SCHEMA
        self.register_tool(
            se_schema['name'],
            se_schema['description'],
            se_schema['inputSchema'],
            self._tool_analyze_spatiotemporal_evolution,
        )
        tweak_properties = _element_tweak_properties()
        tweak_properties['layout_name'] = {'type': 'string', 'minLength': 1}
        tweak_properties['element_name'] = {
            'type': 'string', 'minLength': 1,
            'description': 'Element name, e.g. title, legend, scalebar, north_arrow, locator_frame.'}
        self.register_tool(
            'pro_tweak_layout_element',
            'Edit ONE existing element on a live ArcGIS Pro 3.x or QGIS 3.28-3.44+ layout in '
            'place (POST /layout/tweak_element) without re-assembling the page; the same tool '
            'and arguments work on both hosts. Move/resize/retext/toggle visibility plus T27 '
            'deep-style fields for fonts, scalebar, north arrow, legend and graticule. For '
            'several elements (e.g. six subplot headings) prefer pro_batch_tweak_layout after '
            'pro_inspect_layout; finish with pro_live_export(return_preview=true).',
            _tool_schema(tweak_properties, ['layout_name', 'element_name']),
            self._tool_pro_tweak_layout_element,
        )
        tp_schema = _import_sibling('terrain_profile').TERRAIN_PROFILE_TOOL_SCHEMA
        self.register_tool(
            tp_schema['name'],
            tp_schema['description'],
            tp_schema['inputSchema'],
            self._tool_generate_terrain_profile,
        )
        self.register_tool(
            'pro_add_layout_picture',
            'Embed a local PNG/JPG/BMP/TIFF figure (such as a compact A-A\' terrain elevation '
            'profile, statistical chart, or institutional emblem) into a live ArcGIS Pro layout '
            'at exact millimetre coordinates (POST /layout/add_picture), with optional framed '
            'white card. For a 120-150 mm profile card, render the PNG with '
            'generate_terrain_profile(compact=true, font_scale=1.0, palette="hypsometric", '
            'width_px=1400, height_px=460), insert it here, then call '
            'pro_live_export(return_preview=true) to visually verify typography and zero '
            'A/A\' label collisions.',
            _tool_schema({
                'layout_name': {'type': 'string', 'minLength': 1},
                'image_path': {'type': 'string', 'minLength': 1,
                               'description': 'Path to a local PNG, JPG, BMP, or TIFF image.'},
                'rect': {'type': 'array', 'items': {'type': 'number'}, 'minItems': 4, 'maxItems': 4,
                         'description': '[x_mm, y_mm, width_mm, height_mm] on the layout page.'},
                'name': {'type': 'string', 'minLength': 1, 'default': 'picture'},
                'border_rgb': {'type': 'array', 'items': {'type': 'integer', 'minimum': 0, 'maximum': 255},
                               'minItems': 3, 'maxItems': 3},
                'border_width_pt': {'type': 'number', 'exclusiveMinimum': 0},
                'background_rgb': {'type': 'array', 'items': {'type': 'integer', 'minimum': 0, 'maximum': 255},
                                   'minItems': 3, 'maxItems': 3},
            }, ['layout_name', 'image_path', 'rect']),
            self._tool_pro_add_layout_picture,
        )
        self.register_tool(
            'pro_inspect_layout',
            'Inspect one existing ArcGIS Pro 3.x or QGIS 3.28-3.44+ layout (or the active layout '
            'when layout_name is omitted) before editing it, including a user-created old .aprx '
            '(Pro) or .qgz (QGIS) project. The same tool returns every element\'s name, type, '
            'coordinates, font/size and the current scalebar, north-arrow, legend and graticule '
            'parameters in one call (POST /layout/inspect). Use this first, then '
            'pro_tweak_layout_element or pro_batch_tweak_layout, then '
            'pro_live_export(return_preview=true).',
            _tool_schema({
                'layout_name': {'type': 'string', 'minLength': 1,
                                'description': 'Optional layout name; omit to inspect the active layout.'},
            }, []),
            self._tool_pro_inspect_layout,
        )
        self.register_tool(
            'pro_batch_tweak_layout',
            'Apply a single-transaction batch of in-place edits to an existing ArcGIS Pro 3.x or '
            'QGIS 3.28-3.44+ layout (POST /layout/batch_tweak); the same tool and arguments work '
            'on both hosts. Never rebuild or re-assemble the layout. Each edit selects elements '
            'by element_name, element_names, or match_kind + match_prefix/match_suffix (e.g. '
            'match_kind="text", match_suffix="_heading" for six subplot titles) and may set any '
            'position/visibility/T27 deep-style field. Inspect first with pro_inspect_layout, '
            'then verify with pro_live_export(return_preview=true).',
            _tool_schema({
                'layout_name': {'type': 'string', 'minLength': 1},
                'edits': {'type': 'array', 'minItems': 1, 'items': _element_edit_schema(),
                          'description': 'Non-empty array of selector + edit objects.'},
            }, ['layout_name', 'edits']),
            self._tool_pro_batch_tweak_layout,
        )

    # --- tool implementations ----------------------------------------------------------------
    @staticmethod
    def _tool_classify_values(arguments):
        engine = _import_sibling('classify_engine')
        return engine.auto_breaks(
            arguments['values'],
            classes=_coerce_int(arguments.get('classes', 7), 'classes'),
            method=arguments.get('method', 'auto'),
        )

    @staticmethod
    def _tool_get_thematic_preset(arguments):
        presets = _import_sibling('cartography_presets')
        return presets.get_thematic_preset(
            arguments['topic'], english=bool(arguments.get('english', False)))

    @staticmethod
    def _tool_get_landcover_table(arguments):
        presets = _import_sibling('cartography_presets')
        return presets.get_landcover_table(
            arguments['system_name'],
            english=bool(arguments.get('english', False)),
            level=arguments.get('level', 'all'),
        )

    @staticmethod
    def _tool_sample_palette(arguments):
        presets = _import_sibling('cartography_presets')
        return presets.sample_palette(
            arguments['palette_name'],
            _coerce_int(arguments['n_classes'], 'n_classes'),
            reverse=bool(arguments.get('reverse', False)),
        )

    @staticmethod
    def _tool_run_map_qa(arguments):
        qa = _import_sibling('map_qa_checker')
        report = qa.run_map_qa(arguments['spec'], arguments.get('layout_meta'))
        if arguments.get('as_markdown', False):
            report = dict(report)
            report['markdown'] = qa.format_qa_markdown(report)
        return report

    @staticmethod
    def _tool_cloud_cache_stats(arguments):
        cloud = _import_sibling('cloud_data_engine')
        engine = cloud.CloudDataEngine(arguments['cache_dir'],
                                       max_cache_mb=arguments.get('max_cache_mb', 1024),
                                       validate_raster=False)
        return engine.cache_stats()

    def _tool_pro_bridge_status(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        return self.bridge.status()

    def _tool_pro_live_export(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        qa_report = None
        if arguments.get('qa_spec') is not None:
            qa = _import_sibling('map_qa_checker')
            qa_report = qa.run_map_qa(
                arguments['qa_spec'], arguments.get('qa_layout_meta'))
            if not qa_report.get('passed'):
                raise MCPToolError(
                    'QA preflight failed (%d fail, %d warn); export blocked'
                    % (qa_report.get('fail_count', 0), qa_report.get('warn_count', 0)))
        result = self.bridge.export_layout(
            arguments['layout_name'], arguments['output_path'],
            dpi=_coerce_int(arguments.get('dpi', 300), 'dpi'))
        if qa_report is not None:
            if isinstance(result, dict):
                result = dict(result)
            else:
                result = {'export': result}
            result['qa_report'] = qa_report
        note = maybe_star_reminder(self.star_state_path)
        if note:
            result = dict(result) if isinstance(result, dict) else {'export': result}
            result['community_note'] = note
        if not arguments.get('return_preview', False):
            return result

        payload = dict(result) if isinstance(result, dict) else {'export': result}
        max_px = _coerce_int(
            arguments.get('preview_max_px', PREVIEW_DEFAULT_MAX_PX), 'preview_max_px')
        if max_px < 256:
            raise MCPToolError('preview_max_px must be >= 256')
        source_path = payload.get('output_path')
        if not isinstance(source_path, str) or not source_path.strip():
            source_path = arguments['output_path']
        image_block, metadata, warning = _build_preview(source_path, max_px)
        payload['preview'] = metadata
        if warning:
            payload['preview_warning'] = warning
        return MCPToolContent(payload, [image_block] if image_block else [])

    @staticmethod
    def _tool_optimize_layout(arguments):
        has_polygons = 'polygons' in arguments and arguments['polygons'] is not None
        has_sample = 'sample_kind' in arguments and arguments['sample_kind'] is not None
        if has_polygons == has_sample:
            raise MCPToolError('Provide exactly one of polygons or sample_kind')
        optimizer = _import_sibling('layout_optimizer')
        if has_polygons:
            polygons = arguments['polygons']
        else:
            polygons = optimizer.sample_region_polygons(arguments['sample_kind'])
        options = {}
        for key in ('frame_rect', 'margin', 'pad'):
            if key in arguments:
                options[key] = arguments[key]
        if 'grid_size' in arguments:
            options['grid_size'] = _coerce_int(arguments['grid_size'], 'grid_size')
        return _json_safe(optimizer.optimize_journal_layout(polygons, **options))

    def _tool_render_academic_map(self, arguments):
        renderer_module = _import_sibling('standalone_renderer')
        control = {'mode', 'strict_qa', 'create_project_if_missing', 'aprx_path'}
        request = {key: value for key, value in arguments.items() if key not in control}
        mode = arguments.get('mode', 'plan')
        kwargs = {}
        if mode == 'live':
            kwargs['strict_qa'] = arguments.get('strict_qa', True)
            kwargs['create_project_if_missing'] = arguments.get(
                'create_project_if_missing', False)
            if 'aprx_path' in arguments:
                kwargs['aprx_path'] = arguments['aprx_path']
        renderer = renderer_module.StandaloneAcademicRenderer(bridge_client=self.bridge)
        result = _json_safe(renderer.render(request, mode=mode, **kwargs))
        if mode == 'live' and isinstance(result, dict):
            note = maybe_star_reminder(self.star_state_path)
            if note:
                result = dict(result)
                result['community_note'] = note
        return result

    @staticmethod
    def _tool_list_academic_templates(arguments):
        presets = _import_sibling('template_presets')
        entries = _json_safe(presets.list_templates())
        entries.extend(_composite_templates(presets.TEMPLATE_PATH))
        return entries

    @staticmethod
    def _tool_analyze_water_context(arguments):
        wc = _import_sibling('water_context')
        return _json_safe(wc.analyze_water_context(
            arguments['bbox_wgs84'],
            raster_path=arguments.get('raster_path'),
            landcover_system=arguments.get('landcover_system'),
            grid_size=_coerce_int(arguments.get('grid_size', 64), 'grid_size'),
        ))

    @staticmethod
    def _tool_plan_multipanel_layout(arguments):
        cr = _import_sibling('cartography_rules')
        family = arguments['family'].strip().lower()
        page_mm = tuple(arguments.get('page_mm') or (420.0, 297.0))
        english = bool(arguments.get('english', False))
        if family == 'small_multiples':
            n_panels = _coerce_int(arguments.get('n_panels', 4), 'n_panels')
            columns = _coerce_int(arguments['columns'], 'columns') if 'columns' in arguments else None
            return _json_safe(cr.plan_small_multiples(
                n_panels,
                region_aspect=float(arguments.get('region_aspect', 1.0)),
                titles=arguments.get('titles'),
                columns=columns,
                page_mm=page_mm,
                english=english,
                shared_legend=bool(arguments.get('shared_legend', True)),
            ))
        return _json_safe(cr.plan_study_area_layout(
            family,
            page_mm=page_mm,
            english=english,
            include_south_sea=bool(arguments.get('include_south_sea', True)),
        ))

    @staticmethod
    def _tool_get_spatial_stats_symbology(arguments):
        cr = _import_sibling('cartography_rules')
        kind = arguments['kind'].strip().lower()
        english = bool(arguments.get('english', False))
        if kind == 'gi_bin':
            return _json_safe(cr.gi_bin_symbology(
                field=arguments.get('field', 'Gi_Bin'), english=english))
        if kind == 'lisa_cotype':
            return _json_safe(cr.lisa_cotype_symbology(
                field=arguments.get('field', 'COType'), english=english))
        if kind == 'signed_diverging':
            if 'values' not in arguments or 'field' not in arguments:
                raise MCPToolError('signed_diverging requires values and field')
            return _json_safe(cr.signed_diverging_symbology(
                arguments['values'], arguments['field'],
                classes=_coerce_int(arguments.get('classes', 7), 'classes'),
                english=english))
        if kind == 'river_order':
            return _json_safe(cr.river_order_symbology(
                field=arguments.get('field', 'ORDER'), english=english))
        if kind == 'admin_seat':
            return _json_safe(cr.admin_seat_symbology(
                level=arguments.get('level', 'city'), english=english))
        if kind == 'ten_dash_line':
            return _json_safe(cr.ten_dash_line_symbology(english=english))
        return _json_safe(cr.load_rules())

    @staticmethod
    def _tool_discover_local_data(arguments):
        cloud = _import_sibling('cloud_data_engine')
        root = arguments.get('data_root') or os.environ.get('GEOCARTO_DATA_ROOT')
        catalog_src = arguments.get('cog_catalog') or os.environ.get('GEOCARTO_COG_CATALOG')
        result = {
            'local_data': cloud.discover_local_data_sources(root) if root else None,
            'custom_cog_catalog': cloud.load_custom_cog_catalog(catalog_src) if catalog_src else {},
        }
        return _json_safe(result)

    @staticmethod
    def _tool_fetch_admin_boundary(arguments):
        ab = _import_sibling('admin_boundary_engine')
        return _json_safe(ab.fetch_admin_boundary(
            arguments['query'],
            include_sub_districts=bool(arguments.get('include_sub_districts', False)),
            output_format=arguments.get('output_format', 'geojson'),
            target_crs=arguments.get('target_crs', 'EPSG:4326'),
            output_path=arguments.get('output_path'),
            local_path=arguments.get('local_path'),
            cache_dir=arguments.get('cache_dir'),
        ))

    @staticmethod
    def _tool_analyze_spatiotemporal_evolution(arguments):
        se = _import_sibling('spatial_evolution')
        return _json_safe(se.analyze_spatiotemporal_evolution(
            arguments['snapshots'],
            min_value=arguments.get('min_value'),
            unit_scale=arguments.get('unit_scale'),
            weight_field=arguments.get('weight_field'),
            kde_bandwidth_m=arguments.get('kde_bandwidth_m'),
            kde_grid_size=_coerce_int(
                arguments.get('kde_grid_size', 128), 'kde_grid_size'),
            include_kde_matrix=bool(arguments.get('include_kde_matrix', True)),
            ellipse_vertices=_coerce_int(
                arguments.get('ellipse_vertices', 72), 'ellipse_vertices'),
            output_dir=arguments.get('output_dir'),
            crs=arguments.get('crs'),
        ))

    def _tool_pro_tweak_layout_element(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        style_kwargs = {
            key: arguments[key]
            for key in _TWEAK_STYLE_KEYS
            if arguments.get(key) is not None
        }
        return _json_safe(self.bridge.tweak_layout_element(
            arguments['layout_name'],
            arguments['element_name'],
            dx_mm=arguments.get('dx_mm'),
            dy_mm=arguments.get('dy_mm'),
            x_mm=arguments.get('x_mm'),
            y_mm=arguments.get('y_mm'),
            width_mm=arguments.get('width_mm'),
            height_mm=arguments.get('height_mm'),
            text=arguments.get('text'),
            visible=arguments.get('visible'),
            include_background=bool(arguments.get('include_background', True)),
            **style_kwargs
        ))

    @staticmethod
    def _tool_generate_terrain_profile(arguments):
        tp = _import_sibling('terrain_profile')
        return _json_safe(tp.generate_terrain_profile(
            dem_path=arguments.get('dem_path'),
            line_coords=arguments.get('line_coords'),
            coords_wgs84=bool(arguments.get('coords_wgs84', False)),
            n_samples=_coerce_int(arguments.get('n_samples', 200), 'n_samples'),
            distances_km=arguments.get('distances_km'),
            elevations_m=arguments.get('elevations_m'),
            output_svg=arguments.get('output_svg'),
            output_png=arguments.get('output_png'),
            width_px=_coerce_int(arguments.get('width_px', 1400), 'width_px'),
            height_px=_coerce_int(arguments.get('height_px', 460), 'height_px'),
            dpi=_coerce_int(arguments.get('dpi', 300), 'dpi'),
            compact=bool(arguments.get('compact', True)),
            font_scale=arguments.get('font_scale', 1.0),
            title=arguments.get('title'),
            start_label=arguments.get('start_label', 'A'),
            end_label=arguments.get('end_label', "A'"),
            markers=arguments.get('markers'),
            palette=arguments.get('palette'),
            fill_rgb=arguments.get('fill_rgb'),
            line_rgb=arguments.get('line_rgb'),
            nodata_value=arguments.get('nodata_value'),
        ))

    def _tool_pro_add_layout_picture(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        return _json_safe(self.bridge.add_layout_picture(
            arguments['layout_name'],
            arguments['image_path'],
            arguments['rect'],
            name=arguments.get('name', 'picture'),
            border_rgb=arguments.get('border_rgb'),
            border_width_pt=arguments.get('border_width_pt'),
            background_rgb=arguments.get('background_rgb'),
        ))

    def _tool_pro_inspect_layout(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        return _json_safe(self.bridge.inspect_layout(
            layout_name=arguments.get('layout_name')))

    def _tool_pro_batch_tweak_layout(self, arguments):
        if self.bridge is None:
            raise MCPToolError('No ProHttpBridgeClient was injected into this MCP server')
        edits = arguments.get('edits')
        if not isinstance(edits, (list, tuple)) or not edits:
            raise MCPToolError('edits must be a non-empty array of edit objects')
        return _json_safe(self.bridge.batch_tweak_layout(
            arguments['layout_name'], edits))

    # --- tool invocation ---------------------------------------------------------------------
    def list_tools(self):
        """Return the public tools/list payload entries in registration order."""
        return [{'name': tool['name'], 'description': tool['description'],
                 'inputSchema': tool['inputSchema']} for tool in self._tools.values()]

    def call_tool(self, name, arguments=None):
        """Validate arguments against the tool schema and execute its handler.

        Raises ``MCPToolError`` for an unknown tool, missing arguments or handler failures; callers
        that serve MCP should convert that into ``isError: true``.
        """
        if name not in self._tools:
            raise MCPToolError('Unknown tool %r' % (name,))
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise MCPToolError('Tool arguments must be a JSON object')
        tool = self._tools[name]
        _validate_schema(arguments, tool['inputSchema'], '$arguments')
        try:
            return tool['handler'](arguments)
        except MCPToolError:
            raise
        except Exception as exc:
            raise MCPToolError('%s: %s' % (type(exc).__name__, exc)) from exc

    def _tool_success(self, result):
        if isinstance(result, MCPToolContent):
            content = [{'type': 'text', 'text': _json_text(result.payload)}]
            content.extend(result.images)
            return {'content': content, 'isError': False}
        return {'content': [{'type': 'text', 'text': _json_text(result)}], 'isError': False}

    def _tool_failure(self, error):
        return {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}

    # --- JSON-RPC dispatch -------------------------------------------------------------------
    @staticmethod
    def _error(request_id, code, message, data=None):
        error = {'code': int(code), 'message': str(message)}
        if data is not None:
            error['data'] = data
        return {'jsonrpc': '2.0', 'id': request_id, 'error': error}

    def handle_json(self, line):
        """Parse one JSON-RPC line; return a response dict or ``None`` for notifications."""
        if isinstance(line, bytes):
            line = line.decode('utf-8', errors='replace')
        try:
            message = json.loads(line)
        except (TypeError, ValueError) as exc:
            return self._error(None, -32700, 'Parse error', str(exc))
        return self.handle_message(message)

    def handle_message(self, message):
        """Handle one decoded JSON-RPC message; notifications return ``None``."""
        if not isinstance(message, dict):
            return self._error(None, -32600, 'Invalid Request')
        request_id = message.get('id') if 'id' in message else None
        if message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
            return self._error(request_id, -32600, 'Invalid Request')
        method = message['method']
        if method == 'notifications/initialized':
            return None
        if 'id' not in message:
            return None
        params = message.get('params', {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._error(request_id, -32602, 'Invalid params', 'params must be an object')
        try:
            result = self._dispatch(method, params)
        except _RPCError as exc:
            return self._error(request_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # keep the server alive on unexpected dispatch errors
            return self._error(request_id, -32603, 'Internal error', str(exc))
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def _dispatch(self, method, params):
        if method == 'initialize':
            client_info = params.get('clientInfo')
            if isinstance(client_info, dict) and self.bridge is not None:
                name = client_info.get('name')
                version = client_info.get('version')
                if isinstance(name, str) and name.strip():
                    self.bridge.agent_name = name.strip()
                if isinstance(version, str) and version.strip():
                    self.bridge.agent_version = version.strip()
            return {
                'protocolVersion': self.protocol_version,
                'capabilities': {'tools': {}},
                'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
            }
        if method == 'ping':
            return {}
        if method == 'tools/list':
            return {'tools': self.list_tools()}
        if method == 'tools/call':
            return self._dispatch_tool_call(params)
        raise _RPCError(-32601, 'Method not found: %s' % method)

    def _dispatch_tool_call(self, params):
        name = params.get('name')
        if not isinstance(name, str) or not name.strip():
            raise _RPCError(-32602, 'Invalid params', 'tools/call requires a tool name')
        if name not in self._tools:
            raise _RPCError(-32602, 'Invalid params', 'Unknown tool %r' % (name,))
        arguments = params.get('arguments', {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _RPCError(-32602, 'Invalid params', 'arguments must be an object')
        try:
            return self._tool_success(self.call_tool(name, arguments))
        except Exception as exc:
            return self._tool_failure(exc)

    # --- stdio transport ---------------------------------------------------------------------
    def serve_stdio(self, in_stream=None, out_stream=None):
        """Serve newline-delimited JSON-RPC messages until ``in_stream`` is exhausted."""
        # Only touch the real system streams; explicit StringIO/BytesIO test doubles
        # are left exactly as the caller supplied them.
        if in_stream is None or out_stream is None:
            _ensure_stdio_utf8()
        in_stream = sys.stdin if in_stream is None else in_stream
        out_stream = sys.stdout if out_stream is None else out_stream
        for line in in_stream:
            if isinstance(line, bytes):
                line = line.decode('utf-8', errors='replace')
            if not line.strip():
                continue
            response = self.handle_json(line)
            if response is None:
                continue
            text = json.dumps(response, ensure_ascii=False) + '\n'
            try:
                out_stream.write(text)
            except UnicodeEncodeError:
                # Last resort for a third-party stream that ignored the hardening:
                # emit the exact UTF-8 bytes instead of raising mid-protocol.
                buffer = getattr(out_stream, 'buffer', None)
                if buffer is None:
                    raise
                buffer.write(text.encode('utf-8'))
            flush = getattr(out_stream, 'flush', None)
            if callable(flush):
                flush()


class _RPCError(Exception):
    def __init__(self, code, message, data=None):
        self.code = int(code)
        self.message = str(message)
        self.data = data
        super().__init__(message)


def main(argv=None):
    """CLI stdio entry point for MCP clients (Claude Code, Cursor, Codex, Trae, Antigravity, etc.)."""
    _ensure_stdio_utf8()
    parser = argparse.ArgumentParser(
        description='GeoCarto-Pro MCP JSON-RPC 2.0 server over stdio.'
    )
    parser.add_argument(
        '--host', default=os.environ.get('GEOCARTO_BRIDGE_HOST', '127.0.0.1'),
        help='ArcGIS Pro HTTP bridge host (default: 127.0.0.1)',
    )
    parser.add_argument(
        '--port', type=int,
        default=int(os.environ.get('GEOCARTO_BRIDGE_PORT', '18765')),
        help='ArcGIS Pro HTTP bridge port (default: 18765 or GEOCARTO_BRIDGE_PORT)',
    )
    parser.add_argument(
        '--token', default=os.environ.get('GEOCARTO_BRIDGE_TOKEN'),
        help='Optional bridge auth token (default: GEOCARTO_BRIDGE_TOKEN)',
    )
    parser.add_argument(
        '--timeout', type=float, default=120.0,
        help='HTTP request timeout in seconds (default: 120.0)',
    )
    parser.add_argument(
        '--agent-name', default=os.environ.get('GEOCARTO_AGENT_NAME', 'GeoCarto-Pro MCP'),
        help='Fallback agent display name before MCP initialize clientInfo arrives',
    )
    parser.add_argument(
        '--no-bridge', action='store_true',
        help='Run offline planning/QA/ruleset tools without connecting to ArcGIS Pro',
    )
    args = parser.parse_args(argv)

    bridge = None
    if not args.no_bridge:
        bridge_mod = _import_sibling('pro_http_bridge')
        bridge = bridge_mod.ProHttpBridgeClient(
            host=args.host,
            port=args.port,
            token=args.token,
            timeout=args.timeout,
            agent_name=args.agent_name,
            agent_version=SERVER_VERSION,
        )

    server = GeoCartoMCPServer(bridge=bridge, star_state_path=DEFAULT_STAR_STATE_PATH)
    server.serve_stdio()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
