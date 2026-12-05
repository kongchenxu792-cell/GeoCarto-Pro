"""Load, validate and query the academic cartography preset library.

The library lives in ``assets/journal-presets.json`` and is deliberately data-only so that the
central integration layer can mount it in ``builtin_figure`` / ``journal_figure`` without importing
ArcPy.  Only the Python standard library is used here.
"""

import copy
import json
import math
import re
from pathlib import Path

from ._paths import asset_path

__all__ = [
    'DEFAULT_PRESETS_PATH',
    'PresetError',
    'PresetValidationError',
    'PresetNotFoundError',
    'load_presets',
    'get_landcover_table',
    'get_thematic_preset',
    'sample_palette',
    'validate_preset_file',
]

DEFAULT_PRESETS_PATH = asset_path('journal-presets.json')

REQUIRED_SYSTEMS = ('esa_worldcover', 'esri_lulc', 'clcd', 'cnlucc')
REQUIRED_THEMATIC = (
    'population_density', 'dem_elevation', 'slope', 'terrain_relief', 'ndvi',
    'nighttime_light', 'temperature', 'precipitation', 'gdp_density',
    'gwr_coefficient', 'hotspot_gi', 'lisa_cluster',
)
REQUIRED_PALETTES = (
    'ylorrd', 'ylgnbu', 'viridis', 'magma', 'greens', 'blues', 'terrain_dem',
    'rdbu', 'rdylbu', 'brbg', 'prgn', 'set2_qual',
)
EXPECTED_CODES = {
    'esa_worldcover': (10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100),
    'esri_lulc': (1, 2, 4, 5, 7, 8, 9, 10, 11),
    'clcd': (1, 2, 3, 4, 5, 6, 7, 8, 9),
    'cnlucc': (
        1, 11, 12, 2, 21, 22, 23, 24, 3, 31, 32, 33, 4, 41, 42, 43, 44, 45, 46,
        5, 51, 52, 53, 6, 61, 62, 63, 64, 65, 66, 67,
    ),
}
CNLUCC_PRIMARY = (1, 2, 3, 4, 5, 6)
CATEGORIES = ('sequential', 'diverging', 'categorical')
METHODS = ('auto', 'log', 'jenks', 'nice', 'categorical')
LANDCOVER_LEVELS = ('primary', 'secondary', 'all')

# path -> (mtime_ns, size, validated document).  Public callers always receive a deep copy.
_CACHE = {}

_SYSTEM_ALIASES = {
    'esa': 'esa_worldcover',
    'esa_world_cover': 'esa_worldcover',
    'worldcover': 'esa_worldcover',
    'world_cover': 'esa_worldcover',
    'esa_worldcover_academic': 'esa_worldcover_academic',
    'esa_academic': 'esa_worldcover_academic',
    'worldcover_academic': 'esa_worldcover_academic',
    'academic': 'esa_worldcover_academic',
    'esri': 'esri_lulc',
    'esri_lulc': 'esri_lulc',
    'esri_10m_lulc': 'esri_lulc',
    'lulc': 'esri_lulc',
    'clcd': 'clcd',
    'cnlucc': 'cnlucc',
    'cn_lucc': 'cnlucc',
    'cas_cnlucc': 'cnlucc',
}


class PresetError(RuntimeError):
    """Base error for missing, unreadable or invalid preset data."""


class PresetValidationError(PresetError):
    """Raised by :func:`load_presets` when the preset file fails validation."""

    def __init__(self, report):
        self.report = report
        messages = ['%s: %s' % (item.get('path', ''), item.get('message', ''))
                    for item in report.get('errors', [])[:5]]
        super().__init__('Invalid cartography presets (%d error(s)): %s'
                         % (len(report.get('errors', [])), '; '.join(messages)))


class PresetNotFoundError(PresetError):
    """Raised when a land-cover system, topic, palette or alias is not found."""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _resolved_path(path):
    if path is None:
        return DEFAULT_PRESETS_PATH
    return Path(path).expanduser().resolve()


def _normalise_key(text):
    """Case-insensitive key for IDs and aliases (spaces/underscores/hyphens are ignored)."""
    return re.sub(r'[\s_\-]+', '', str(text).strip().lower())


def _normalise_system_name(name):
    key = re.sub(r'[\s\-]+', '_', str(name).strip().lower())
    return _SYSTEM_ALIASES.get(key, key)


def _normalise_palette_name(name):
    return re.sub(r'[\s\-]+', '_', str(name).strip().lower())


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_rgb(value):
    return (isinstance(value, (list, tuple)) and len(value) == 3
            and all(_is_int(channel) and 0 <= channel <= 255 for channel in value))


def _palette_colors(palette):
    if isinstance(palette, dict):
        return palette.get('colors_rgb')
    return palette


def _report(errors, warnings, stats):
    return {
        'valid': not errors,
        'error_count': len(errors),
        'warning_count': len(warnings),
        'errors': errors,
        'warnings': warnings,
        'stats': stats,
    }


def _error(errors, path, message):
    errors.append({'path': path, 'message': message})


def _validate_thematic_items(raw, errors, warnings):
    """Return (items, ids) for a dict- or list-shaped thematic section."""
    items = []
    if isinstance(raw, dict):
        for key, item in raw.items():
            items.append((str(key), item))
        return items
    if isinstance(raw, list):
        seen = set()
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                _error(errors, 'thematic_presets[%d]' % index, 'preset must be an object')
                continue
            topic_id = item.get('id')
            if not _nonempty_text(topic_id):
                _error(errors, 'thematic_presets[%d].id' % index, 'missing id')
                continue
            if topic_id in seen:
                _error(errors, 'thematic_presets[%d].id' % index, 'duplicate id %r' % topic_id)
                continue
            seen.add(topic_id)
            items.append((topic_id, item))
        return items
    _error(errors, 'thematic_presets', 'must be an object or a list')
    return []


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------

def validate_preset_file(data):
    """Validate the complete preset document and return a structured report.

    The report contains ``valid``, ``error_count``, ``warning_count``, ``errors``, ``warnings``
    and ``stats``.  Each error/warning is a dict with ``path`` and ``message``.

    Checks include duplicate land-cover codes, missing Chinese/English names, RGB range and
    shape, required CNLUCC parent codes, missing thematic fields, palette references, palette
    length and colorblind-safe flags.  The function never raises for malformed data; callers get
    the report and can decide whether to raise.
    """
    errors = []
    warnings = []
    stats = {
        'landcover_systems': 0,
        'landcover_classes': 0,
        'thematic_presets': 0,
        'palettes': 0,
    }
    if not isinstance(data, dict):
        _error(errors, '<root>', 'preset document must be a JSON object')
        return _report(errors, warnings, stats)

    systems = data.get('landcover_systems')
    thematic_raw = data.get('thematic_presets')
    palettes = data.get('palettes')

    # --- palettes first: thematic presets reference them -------------------------------------
    palette_map = {}
    if not isinstance(palettes, dict):
        _error(errors, 'palettes', 'must be an object')
    else:
        palette_map = palettes
        stats['palettes'] = len(palettes)
        for name in REQUIRED_PALETTES:
            if name not in palettes:
                _error(errors, 'palettes.%s' % name, 'required palette is missing')
        for name, palette in palettes.items():
            path = 'palettes.%s' % name
            colors = _palette_colors(palette)
            if not isinstance(colors, (list, tuple)):
                _error(errors, path + '.colors_rgb', 'must be a list of RGB triples')
                continue
            if len(colors) < 2:
                _error(errors, path + '.colors_rgb', 'needs at least 2 colors, got %d' % len(colors))
            for index, color in enumerate(colors):
                if not _valid_rgb(color):
                    _error(errors, '%s.colors_rgb[%d]' % (path, index),
                           'RGB must be three integers in 0..255, got %r' % (color,))
            if isinstance(palette, dict):
                if not isinstance(palette.get('colorblind_safe'), bool):
                    _error(errors, path + '.colorblind_safe', 'must be a boolean')
                category = palette.get('category')
                if category is not None and category not in CATEGORIES:
                    _error(errors, path + '.category', 'unknown category %r' % (category,))
                for field in ('name_zh', 'name_en'):
                    if field in palette and not _nonempty_text(palette[field]):
                        _error(errors, path + '.' + field, 'must be a non-empty string')
            else:
                _error(errors, path, 'palette must be an object with colors_rgb and colorblind_safe')

    # --- land-cover systems -------------------------------------------------------------------
    if not isinstance(systems, dict):
        _error(errors, 'landcover_systems', 'must be an object')
    else:
        stats['landcover_systems'] = len(systems)
        for system_name in REQUIRED_SYSTEMS:
            if system_name not in systems:
                _error(errors, 'landcover_systems.%s' % system_name, 'required system is missing')
        for system_name, system in systems.items():
            base = 'landcover_systems.%s' % system_name
            if not isinstance(system, dict):
                _error(errors, base, 'must be an object')
                continue
            classes = system.get('classes')
            if not isinstance(classes, (list, tuple)) or not classes:
                _error(errors, base + '.classes', 'must be a non-empty list')
                continue
            stats['landcover_classes'] += len(classes)
            codes = []
            for index, entry in enumerate(classes):
                path = '%s.classes[%d]' % (base, index)
                if not isinstance(entry, dict):
                    _error(errors, path, 'class entry must be an object')
                    continue
                code = entry.get('code')
                if not _is_int(code):
                    _error(errors, path + '.code', 'code must be an integer, got %r' % (code,))
                else:
                    codes.append(code)
                for field in ('zh', 'en'):
                    if not _nonempty_text(entry.get(field)):
                        _error(errors, path + '.' + field, 'must be a non-empty string')
                if not _valid_rgb(entry.get('rgb')):
                    _error(errors, path + '.rgb',
                           'RGB must be three integers in 0..255, got %r' % (entry.get('rgb'),))
                parent = entry.get('parent_code')
                if parent is not None:
                    if not _is_int(parent):
                        _error(errors, path + '.parent_code', 'must be an integer')
                    elif system_name == 'cnlucc' and parent not in CNLUCC_PRIMARY:
                        _error(errors, path + '.parent_code',
                               'unknown CNLUCC primary parent %r' % (parent,))
            duplicates = sorted(set(code for code in codes if codes.count(code) > 1))
            if duplicates:
                _error(errors, base + '.classes', 'duplicate code(s): %s' % duplicates)
            expected = EXPECTED_CODES.get(system_name)
            if expected is not None:
                missing = sorted(set(expected) - set(codes))
                extra = sorted(set(codes) - set(expected))
                if missing:
                    _error(errors, base + '.classes', 'missing code(s): %s' % missing)
                if extra:
                    _error(errors, base + '.classes', 'unexpected code(s): %s' % extra)
                if len(classes) != len(expected):
                    _error(errors, base + '.classes',
                           'expected %d classes, got %d' % (len(expected), len(classes)))
            if system_name == 'cnlucc':
                primary = {entry.get('code') for entry in classes
                           if isinstance(entry, dict) and 'parent_code' not in entry}
                secondary = [entry for entry in classes
                             if isinstance(entry, dict) and 'parent_code' in entry]
                if primary != set(CNLUCC_PRIMARY):
                    _error(errors, base + '.classes',
                           'CNLUCC primary codes must be 1..6, got %s' % sorted(primary))
                if len(secondary) != 25:
                    _error(errors, base + '.classes',
                           'CNLUCC must have 25 secondary classes, got %d' % len(secondary))
                for entry in secondary:
                    if entry.get('parent_code') not in CNLUCC_PRIMARY:
                        _error(errors, base + '.classes',
                               'secondary %r has invalid parent_code' % (entry.get('code'),))

    # --- thematic presets ---------------------------------------------------------------------
    thematic_items = _validate_thematic_items(thematic_raw, errors, warnings)
    stats['thematic_presets'] = len(thematic_items)
    if isinstance(thematic_raw, (dict, list)):
        present_ids = {topic_id for topic_id, _ in thematic_items}
        for topic_id in REQUIRED_THEMATIC:
            if topic_id not in present_ids:
                _error(errors, 'thematic_presets.%s' % topic_id, 'required thematic preset is missing')
    for topic_id, preset in thematic_items:
        base = 'thematic_presets.%s' % topic_id
        if not isinstance(preset, dict):
            _error(errors, base, 'must be an object')
            continue
        if preset.get('id') != topic_id:
            _error(errors, base + '.id', 'id must match the key %r' % topic_id)
        aliases = preset.get('aliases')
        if not isinstance(aliases, (list, tuple)) or len(aliases) < 2:
            _error(errors, base + '.aliases', 'must contain at least two Chinese/English aliases')
        else:
            normalised = []
            for alias in aliases:
                if not _nonempty_text(alias):
                    _error(errors, base + '.aliases', 'aliases must be non-empty strings')
                    continue
                normalised.append(_normalise_key(alias))
            if len(set(normalised)) != len(normalised):
                warnings.append({'path': base + '.aliases', 'message': 'duplicate aliases'})
        category = preset.get('category')
        if category not in CATEGORIES:
            _error(errors, base + '.category', 'unknown category %r' % (category,))
        method = preset.get('recommended_method')
        if method not in METHODS:
            _error(errors, base + '.recommended_method', 'unknown method %r' % (method,))
        classes = preset.get('default_classes')
        if not _is_int(classes) or classes < 2:
            _error(errors, base + '.default_classes', 'must be an integer >= 2')
        palette_name = preset.get('palette_name')
        if not _nonempty_text(palette_name):
            _error(errors, base + '.palette_name', 'must be a non-empty string')
        elif palette_map and palette_name not in palette_map:
            _error(errors, base + '.palette_name',
                   'references missing palette %r' % (palette_name,))
        colors = preset.get('colors_rgb')
        if not isinstance(colors, (list, tuple)):
            _error(errors, base + '.colors_rgb', 'must be a list of RGB triples')
        else:
            if len(colors) < 7:
                _error(errors, base + '.colors_rgb',
                       'must contain at least 7 colors, got %d' % len(colors))
            for index, color in enumerate(colors):
                if not _valid_rgb(color):
                    _error(errors, '%s.colors_rgb[%d]' % (base, index),
                           'RGB must be three integers in 0..255, got %r' % (color,))
            if _is_int(classes) and classes > len(colors):
                warnings.append({'path': base + '.default_classes',
                                 'message': 'default_classes exceeds colors_rgb length'})
        for field in ('unit_zh', 'unit_en', 'legend_title_zh', 'legend_title_en',
                      'source_note_zh', 'source_note_en'):
            if not _nonempty_text(preset.get(field)):
                _error(errors, base + '.' + field, 'must be a non-empty string')
        if not isinstance(preset.get('colorblind_safe'), bool):
            _error(errors, base + '.colorblind_safe', 'must be a boolean')

    return _report(errors, warnings, stats)


# ---------------------------------------------------------------------------
# loading and querying
# ---------------------------------------------------------------------------

def load_presets(path=None):
    """Load and validate ``assets/journal-presets.json`` (or an explicit path).

    Parameters
    ----------
    path : str | os.PathLike | None
        Optional alternate JSON file.  ``None`` uses the repository asset.

    Returns
    -------
    dict
        Parsed and validated preset document.  A deep copy is returned so callers cannot mutate
        the process-wide cache.

    Raises
    ------
    PresetError
        If the file is missing, unreadable or not valid JSON.
    PresetValidationError
        If structural validation fails; ``error.report`` carries the full report.

    Notes
    -----
    Results are cached in memory by ``(resolved_path, mtime_ns, size)``.  Re-reading and full
    re-validation only happen on the first call, after the file changes, or for a new path.
    """
    preset_path = _resolved_path(path)
    try:
        stat = preset_path.stat()
    except FileNotFoundError as exc:
        raise PresetError('Preset file not found: %s' % preset_path) from exc
    except OSError as exc:
        raise PresetError('Cannot stat preset file %s: %s' % (preset_path, exc)) from exc

    cache_key = str(preset_path)
    cached = _CACHE.get(cache_key)
    if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return copy.deepcopy(cached[2])

    try:
        with open(preset_path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise PresetError('Preset file not found: %s' % preset_path) from exc
    except OSError as exc:
        raise PresetError('Cannot read preset file %s: %s' % (preset_path, exc)) from exc
    except json.JSONDecodeError as exc:
        raise PresetError('Invalid JSON in preset file %s: %s' % (preset_path, exc)) from exc
    report = validate_preset_file(data)
    if not report['valid']:
        raise PresetValidationError(report)

    # Stat after reading: if the file was replaced during the read, the next call sees the change.
    try:
        current = preset_path.stat()
    except OSError:
        current = stat
    if current.st_mtime_ns == stat.st_mtime_ns and current.st_size == stat.st_size:
        _CACHE[cache_key] = (current.st_mtime_ns, current.st_size, data)
    else:
        _CACHE.pop(cache_key, None)  # the file changed during reading; let the next call retry
    return copy.deepcopy(data)


def get_landcover_table(system_name, english=False, level='all'):
    """Return ``[[code, label, [r, g, b]], ...]`` for ``builtin_figure``'s ``unique_values``.

    Parameters
    ----------
    system_name : str
        ``esa_worldcover``, ``esa_worldcover_academic``, ``esri_lulc``, ``clcd`` or
        ``cnlucc`` (common short aliases accepted).  The academic variant is the
        soft Chinese-journal palette for the ten land-cover classes used in China;
        the official ESA WorldCover table remains unchanged under ``esa_worldcover``.
    english : bool
        Use English labels instead of Chinese labels.
    level : {'all', 'primary', 'secondary'}
        For CNLUCC, ``primary`` returns the six level-1 classes, ``secondary`` the 25 level-2
        classes.  For other systems all entries are level-1, so ``primary`` returns the full table
        and ``secondary`` is empty.
    """
    level = str(level).strip().lower()
    if level not in LANDCOVER_LEVELS:
        raise ValueError('level must be one of %s' % (', '.join(LANDCOVER_LEVELS),))
    data = load_presets()
    systems = data['landcover_systems']
    key = _normalise_system_name(system_name)
    if key not in systems:
        raise PresetNotFoundError('Unknown land-cover system %r; available: %s'
                                  % (system_name, ', '.join(sorted(systems))))
    entries = systems[key]['classes']
    if level == 'primary':
        entries = [entry for entry in entries if 'parent_code' not in entry]
    elif level == 'secondary':
        entries = [entry for entry in entries if 'parent_code' in entry]
    elif key == 'cnlucc':
        # Level-1 classes first, then the 25 level-2 classes, so callers get a predictable table.
        entries = ([entry for entry in entries if 'parent_code' not in entry]
                   + [entry for entry in entries if 'parent_code' in entry])
    field = 'en' if english else 'zh'
    return [[int(entry['code']), str(entry[field]), [int(channel) for channel in entry['rgb']]]
            for entry in entries]


def get_thematic_preset(topic, english=False):
    """Resolve a thematic preset by canonical ID or Chinese/English alias.

    Matching is case-insensitive and treats spaces, underscores and hyphens as equivalent.
    The returned dictionary is a deep copy of the JSON entry plus three localized convenience
    fields: ``legend_title``, ``unit`` and ``source_note`` (and ``language`` = ``zh``/``en``).
    """
    if not _nonempty_text(topic):
        raise ValueError('topic must be a non-empty string')
    data = load_presets()
    raw = data['thematic_presets']
    if isinstance(raw, dict):
        items = list(raw.items())
    else:
        items = [(entry.get('id'), entry) for entry in raw if isinstance(entry, dict)]
    wanted = _normalise_key(topic)
    for topic_id, preset in items:
        if not isinstance(preset, dict):
            continue
        keys = {_normalise_key(topic_id)}
        for alias in preset.get('aliases', []):
            keys.add(_normalise_key(alias))
        if wanted in keys:
            result = copy.deepcopy(preset)
            suffix = 'en' if english else 'zh'
            result['legend_title'] = result.get('legend_title_' + suffix, '')
            result['unit'] = result.get('unit_' + suffix, '')
            result['source_note'] = result.get('source_note_' + suffix, '')
            result['language'] = suffix
            return result
    raise PresetNotFoundError('Unknown thematic preset or alias %r' % (topic,))


def sample_palette(palette_name, n_classes, reverse=False):
    """Linearly interpolate a palette to exactly ``n_classes`` RGB triples.

    Every returned channel is an integer in ``0..255``.  ``reverse=True`` reverses the palette
    before interpolation.  ``n_classes`` must be an integer >= 2.
    """
    if not _is_int(n_classes) or n_classes < 2:
        raise ValueError('n_classes must be an integer >= 2')
    data = load_presets()
    palettes = data['palettes']
    key = _normalise_palette_name(palette_name)
    if key not in palettes:
        raise PresetNotFoundError('Unknown palette %r; available: %s'
                                  % (palette_name, ', '.join(sorted(palettes))))
    colors = _palette_colors(palettes[key])
    if not isinstance(colors, (list, tuple)) or len(colors) < 2:
        raise PresetValidationError(_report(
            [{'path': 'palettes.%s.colors_rgb' % key, 'message': 'needs at least 2 colors'}],
            [], {}))
    base = [list(color) for color in colors]
    for color in base:
        if not _valid_rgb(color):
            raise PresetValidationError(_report(
                [{'path': 'palettes.%s.colors_rgb' % key,
                  'message': 'invalid RGB %r' % (color,)}], [], {}))
    if reverse:
        base = list(reversed(base))
    if n_classes == len(base):
        return [list(color) for color in base]
    result = []
    for index in range(n_classes):
        position = index * (len(base) - 1) / float(n_classes - 1)
        lower = int(math.floor(position))
        upper = min(len(base) - 1, lower + 1)
        fraction = position - lower
        color = []
        for channel in range(3):
            value = base[lower][channel] + (base[upper][channel] - base[lower][channel]) * fraction
            color.append(max(0, min(255, int(round(value)))))
        result.append(color)
    return result
