"""Original academic template presets for GeoCarto-Pro (T14).

The library is a declarative JSON file authored from scratch for this project.  It is deliberately
small and transparent: every template declares page geometry, language/font defaults and the
fourteen ``template_style`` options consumed by the academic layout endpoint.

The module caches the parsed document by ``(path, mtime_ns, size)`` and always returns deep copies,
so callers can freely mutate their own template dictionaries without affecting the cache.
"""

import copy
import json
import math
from pathlib import Path

__all__ = [
    'TemplateError', 'TemplateNotFoundError', 'TemplateDataError',
    'TEMPLATE_PATH', 'TEMPLATE_STYLE_DEFAULTS', 'TEMPLATE_STYLE_KEYS',
    'load_templates', 'list_templates', 'get_template', 'build_template_style',
]

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / 'assets' / 'academic-templates.json'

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
_POSITIVE_STYLE_KEYS = (
    'legend_title_pt', 'legend_item_pt', 'note_offset_mm', 'title_pt', 'title_offset_mm',
    'neatline_outer_pt', 'neatline_inner_pt', 'neatline_gap_mm',
)
_BOOLEAN_STYLE_KEYS = ('legend_show_layer_name', 'legend_show_heading')

_CACHE_KEY = None
_CACHE_DOCUMENT = None


class TemplateError(ValueError):
    """Base class for invalid template names or malformed template data."""


class TemplateNotFoundError(TemplateError):
    """The requested template name or alias does not exist."""


class TemplateDataError(TemplateError):
    """The template JSON file is missing, malformed or fails contract validation."""


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _positive_number(style, key):
    value = style.get(key)
    if not _is_number(value) or value <= 0:
        raise ValueError('%s must be a positive finite number' % key)
    return float(value)


def _positive_int(style, key, allow_zero=False):
    value = style.get(key)
    minimum = 0 if allow_zero else 1
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError('%s must be an integer >= %d' % (key, minimum))
    return int(value)


def _normalise_style(style):
    """Validate one complete ``template_style`` mapping and return JSON-safe values."""
    if not isinstance(style, dict):
        raise ValueError('template_style must be a dict')
    unknown = sorted(set(style) - set(TEMPLATE_STYLE_KEYS))
    if unknown:
        raise ValueError('unknown template_style key(s): %s' % ', '.join(unknown))
    merged = dict(TEMPLATE_STYLE_DEFAULTS)
    merged.update(style)
    unit = merged['scalebar_unit']
    if unit not in _SCALEBAR_UNITS:
        raise ValueError('scalebar_unit must be one of %s' % ', '.join(_SCALEBAR_UNITS))
    graticule = merged['graticule_style']
    if graticule not in _GRATICULE_STYLES:
        raise ValueError('graticule_style must be one of %s' % ', '.join(_GRATICULE_STYLES))
    for key in _BOOLEAN_STYLE_KEYS:
        if not isinstance(merged[key], bool):
            raise ValueError('%s must be a boolean' % key)
    result = {
        'scalebar_unit': unit,
        'scalebar_divisions': _positive_int(merged, 'scalebar_divisions'),
        'scalebar_subdivisions': _positive_int(merged, 'scalebar_subdivisions', allow_zero=True),
        'legend_show_layer_name': bool(merged['legend_show_layer_name']),
        'legend_show_heading': bool(merged['legend_show_heading']),
        'graticule_style': graticule,
    }
    for key in _POSITIVE_STYLE_KEYS:
        result[key] = _positive_number(merged, key)
    return result


def _validated_template(raw, index):
    if not isinstance(raw, dict):
        raise TemplateDataError('templates[%d] must be an object' % index)
    name = raw.get('name')
    if not isinstance(name, str) or not name.strip():
        raise TemplateDataError('templates[%d].name must be a non-empty string' % index)
    for key in ('title', 'description', 'font', 'latin_font'):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise TemplateDataError('%s.%s must be a non-empty string' % (name, key))
    if not isinstance(raw.get('english'), bool):
        raise TemplateDataError('%s.english must be a boolean' % name)
    page = raw.get('page_mm')
    if (not isinstance(page, (list, tuple)) or len(page) != 2
            or any(not _is_number(value) or value <= 0 for value in page)):
        raise TemplateDataError('%s.page_mm must be two positive numbers' % name)
    rect = raw.get('frame_rect')
    if (not isinstance(rect, (list, tuple)) or len(rect) != 4
            or any(not _is_number(value) for value in rect)):
        raise TemplateDataError('%s.frame_rect must be four finite numbers' % name)
    if rect[2] <= 0 or rect[3] <= 0:
        raise TemplateDataError('%s.frame_rect needs positive width/height' % name)
    if rect[0] + rect[2] > page[0] + 1e-6 or rect[1] + rect[3] > page[1] + 1e-6:
        raise TemplateDataError('%s.frame_rect does not fit page_mm' % name)
    aliases = raw.get('aliases', [])
    if not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias.strip()
                                            for alias in aliases):
        raise TemplateDataError('%s.aliases must be a list of non-empty strings' % name)
    try:
        style = _normalise_style(raw.get('template_style', {}))
    except ValueError as exc:
        raise TemplateDataError('%s.template_style is invalid: %s' % (name, exc)) from exc
    template = dict(raw)
    template['name'] = name.strip()
    template['page_mm'] = [float(page[0]), float(page[1])]
    template['frame_rect'] = [float(value) for value in rect]
    template['aliases'] = [alias.strip() for alias in aliases]
    template['template_style'] = style
    return template


def _read_document():
    global _CACHE_KEY, _CACHE_DOCUMENT
    try:
        stat = TEMPLATE_PATH.stat()
    except OSError as exc:
        raise TemplateDataError('academic template library is missing: %s' % TEMPLATE_PATH) from exc
    key = (str(TEMPLATE_PATH), stat.st_mtime_ns, stat.st_size)
    if _CACHE_KEY == key and _CACHE_DOCUMENT is not None:
        return _CACHE_DOCUMENT
    try:
        raw = json.loads(TEMPLATE_PATH.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise TemplateDataError('cannot read academic template library: %s' % exc) from exc
    if not isinstance(raw, dict) or not isinstance(raw.get('templates'), list):
        raise TemplateDataError('template library must contain a templates array')
    templates = {}
    for index, entry in enumerate(raw['templates']):
        template = _validated_template(entry, index)
        if template['name'] in templates:
            raise TemplateDataError('duplicate template name: %s' % template['name'])
        templates[template['name']] = template
    if not templates:
        raise TemplateDataError('template library must define at least one template')
    document = {'schema_version': raw.get('schema_version', 1),
                'library': raw.get('library', ''), 'templates': templates}
    _CACHE_KEY = key
    _CACHE_DOCUMENT = document
    return document


def load_templates():
    """Return ``{canonical_name: template_dict}`` as a deep copy of the cached library."""
    return copy.deepcopy(_read_document()['templates'])


def list_templates():
    """Return compact summaries of all original templates in declaration order."""
    result = []
    for template in _read_document()['templates'].values():
        result.append({
            'name': template['name'],
            'title': template['title'],
            'description': template['description'],
            'aliases': list(template['aliases']),
            'page_mm': list(template['page_mm']),
            'frame_rect': list(template['frame_rect']),
            'english': bool(template['english']),
            'font': template['font'],
            'latin_font': template['latin_font'],
            'template_style': copy.deepcopy(template['template_style']),
        })
    return result


def get_template(name):
    """Return one template by canonical name or Chinese/English alias, as a deep copy."""
    if not isinstance(name, str) or not name.strip():
        raise TemplateNotFoundError('template name must be a non-empty string')
    wanted = name.strip().casefold()
    for template in _read_document()['templates'].values():
        names = [template['name']] + list(template['aliases'])
        if any(wanted == candidate.casefold() for candidate in names):
            return copy.deepcopy(template)
    available = ', '.join(_read_document()['templates'])
    raise TemplateNotFoundError('unknown academic template %r; available: %s' % (name, available))


def build_template_style(template_name=None, overrides=None):
    """Return a complete, validated 14-key ``template_style`` dictionary.

    ``template_name=None`` returns the neutral top-journal defaults.  ``overrides`` may contain any
    subset of the fourteen keys; unknown keys and invalid types/ranges raise ``ValueError``.
    """
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError('overrides must be a dict or None')
    if template_name is None:
        base = dict(TEMPLATE_STYLE_DEFAULTS)
    else:
        base = dict(get_template(template_name)['template_style'])
    if overrides:
        unknown = sorted(set(overrides) - set(TEMPLATE_STYLE_KEYS))
        if unknown:
            raise ValueError('unknown template_style override(s): %s' % ', '.join(unknown))
        base.update(overrides)
    return _normalise_style(base)
