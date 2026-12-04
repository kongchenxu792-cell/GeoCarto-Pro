"""VPN-free Chinese administrative boundary engine (T17).

One ``fetch_admin_boundary`` call resolves a study-area boundary through a strict, O(1) priority
chain and never scans a directory:

1. ``local_path`` - an explicit user-supplied ``.geojson`` / ``.json`` / ``.shp`` / ``.gpkg`` file
   is used as-is (converted and reprojected on demand);
2. deterministic cache - ``<cache_dir>/<adcode>[_full].json`` is read with a single ``is_file()``
   check; the default cache lives at ``~/.geocarto_pro/cache/admin_boundaries``;
3. Aliyun DataV GeoAtlas - ``https://geo.datav.aliyun.com/areas_v3/bound/<adcode>[_full].json``,
   reachable from mainland China without a VPN.  A successful download is written atomically to the
   cache together with a ``.meta.json`` sidecar and its child names are merged into a local name
   index so later city/county lookups by Chinese name stay offline.

Only the standard library is imported at module level.  ``requests`` is imported on the first
network call and ``osgeo.ogr`` / ``osgeo.osr`` only when a Shapefile/GeoPackage or a projected
output is requested, so importing the module and exporting WGS84 GeoJSON work without GDAL.
Every external collaborator (HTTP fetcher, clock, sleep) can be injected for fully offline tests.
"""
import hashlib
import json
import math
import numbers
import os
import re
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    'ASIA_LCC_PROJ', 'CHINA_ALBERS_PROJ', 'DATA_VALID_BOUND_URL', 'DEFAULT_CACHE_DIR',
    'FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA', 'OUTPUT_FORMATS', 'SUPPORTED_LOCAL_SUFFIXES',
    'AdminBoundaryError', 'RegionResolutionError', 'ADCODE_NAMES', 'infer_level',
    'normalize_output_format', 'normalize_region_name', 'normalize_target_crs', 'resolve_region',
    'build_boundary_url', 'fetch_admin_boundary', 'geojson_bbox',
]

DATA_VALID_BOUND_URL = 'https://geo.datav.aliyun.com/areas_v3/bound/{adcode}{suffix}.json'
DEFAULT_CACHE_DIR = Path.home() / '.geocarto_pro' / 'cache' / 'admin_boundaries'

# China Albers equal-area conic (the de-facto academic projection for national/regional maps).
CHINA_ALBERS_PROJ = ('+proj=aea +lat_1=25 +lat_2=47 +lat_0=0 +lon_0=105 +x_0=0 +y_0=0 '
                     '+datum=WGS84 +units=m +no_defs')
# ESRI WKID 102012 (Asia Lambert Conformal Conic) as PROJ4, so no pyproj dependency is needed.
ASIA_LCC_PROJ = ('+proj=lcc +lat_1=15 +lat_2=65 +lat_0=30 +lon_0=95 +x_0=0 +y_0=0 '
                 '+datum=WGS84 +units=m +no_defs')

WGS84 = 'EPSG:4326'
CGCS2000 = 'EPSG:4490'
ALBERS_LABEL = 'ALBERS_CHINA'
LCC_LABEL = 'ESRI:102012'

OUTPUT_FORMATS = ('geojson', 'shapefile', 'gpkg')
FORMAT_ALIASES = {
    'geojson': 'geojson', 'json': 'geojson',
    'shp': 'shapefile', 'shape': 'shapefile', 'shapefile': 'shapefile',
    'esri shapefile': 'shapefile', 'gpkg': 'gpkg', 'geopackage': 'gpkg',
}
OUTPUT_SUFFIXES = {'geojson': '.geojson', 'shapefile': '.shp', 'gpkg': '.gpkg'}
FORMAT_SUFFIXES = {'geojson': ('.geojson', '.json'), 'shapefile': ('.shp',), 'gpkg': ('.gpkg',)}

SUPPORTED_LOCAL_SUFFIXES = ('.geojson', '.json', '.shp', '.gpkg')
CACHE_VERSION = 1
NAME_INDEX_FILENAME = '_name_index.json'
HTTP_TIMEOUT = 15.0
HTTP_MAX_RETRIES = 2
HTTP_BACKOFF_SECONDS = 0.4
USER_AGENT = 'GeoCarto-Pro/0.4 admin-boundary-engine'

# ----------------------------------------------------------------------------------------------
# Offline region registry: 34 province-level units plus provincial capitals / major cities
# ----------------------------------------------------------------------------------------------
# (adcode, official name, extra aliases).  Short forms are also derived by stripping the generic
# 省/市/自治区 suffix, so "甘肃" / "甘肃省" / "620000" all resolve to the same entry.
STATIC_REGIONS = (
    (110000, '北京市', ('北京', '京')),
    (120000, '天津市', ('天津', '津')),
    (130000, '河北省', ('河北', '冀')),
    (140000, '山西省', ('山西', '晋')),
    (150000, '内蒙古自治区', ('内蒙古',)),
    (210000, '辽宁省', ('辽宁', '辽')),
    (220000, '吉林省', ('吉林', '吉')),
    (230000, '黑龙江省', ('黑龙江', '黑')),
    (310000, '上海市', ('上海', '沪')),
    (320000, '江苏省', ('江苏', '苏')),
    (330000, '浙江省', ('浙江', '浙')),
    (340000, '安徽省', ('安徽', '皖')),
    (350000, '福建省', ('福建', '闽')),
    (360000, '江西省', ('江西', '赣')),
    (370000, '山东省', ('山东', '鲁')),
    (410000, '河南省', ('河南', '豫')),
    (420000, '湖北省', ('湖北', '鄂')),
    (430000, '湖南省', ('湖南', '湘')),
    (440000, '广东省', ('广东', '粤')),
    (450000, '广西壮族自治区', ('广西',)),
    (460000, '海南省', ('海南', '琼')),
    (500000, '重庆市', ('重庆', '渝')),
    (510000, '四川省', ('四川', '川', '蜀')),
    (520000, '贵州省', ('贵州', '黔')),
    (530000, '云南省', ('云南', '滇')),
    (540000, '西藏自治区', ('西藏',)),
    (610000, '陕西省', ('陕西', '陕', '秦')),
    (620000, '甘肃省', ('甘肃', '甘', '陇')),
    (630000, '青海省', ('青海', '青')),
    (640000, '宁夏回族自治区', ('宁夏',)),
    (650000, '新疆维吾尔自治区', ('新疆',)),
    (710000, '台湾省', ('台湾', '台')),
    (810000, '香港特别行政区', ('香港', '港')),
    (820000, '澳门特别行政区', ('澳门', '澳')),
    # Provincial capitals and major prefecture-level cities (the most common study areas).
    (130100, '石家庄市', ('石家庄',)),
    (140100, '太原市', ('太原',)),
    (150100, '呼和浩特市', ('呼和浩特',)),
    (210100, '沈阳市', ('沈阳',)),
    (210200, '大连市', ('大连',)),
    (220100, '长春市', ('长春',)),
    (230100, '哈尔滨市', ('哈尔滨',)),
    (320100, '南京市', ('南京',)),
    (320500, '苏州市', ('苏州',)),
    (330100, '杭州市', ('杭州',)),
    (330200, '宁波市', ('宁波',)),
    (340100, '合肥市', ('合肥',)),
    (350100, '福州市', ('福州',)),
    (350200, '厦门市', ('厦门',)),
    (360100, '南昌市', ('南昌',)),
    (370100, '济南市', ('济南',)),
    (370200, '青岛市', ('青岛',)),
    (410100, '郑州市', ('郑州',)),
    (420100, '武汉市', ('武汉',)),
    (430100, '长沙市', ('长沙',)),
    (440100, '广州市', ('广州',)),
    (440300, '深圳市', ('深圳',)),
    (441900, '东莞市', ('东莞',)),
    (450100, '南宁市', ('南宁',)),
    (460100, '海口市', ('海口',)),
    (460200, '三亚市', ('三亚',)),
    (510100, '成都市', ('成都',)),
    (520100, '贵阳市', ('贵阳',)),
    (530100, '昆明市', ('昆明',)),
    (540100, '拉萨市', ('拉萨',)),
    (610100, '西安市', ('西安',)),
    (620100, '兰州市', ('兰州',)),
    (630100, '西宁市', ('西宁',)),
    (640100, '银川市', ('银川',)),
    (650100, '乌鲁木齐市', ('乌鲁木齐',)),
)

# Well-known administrative suffix, stripped repeatedly ("杭州市西湖区" -> "杭州市西湖").
_SUFFIX_RE = re.compile(r'(特别行政区|维吾尔自治区|壮族自治区|回族自治区|自治区|自治州|地区|盟|省|市|县|区)$')
_ADCODE_RE = re.compile(r'^\d{6}$')
_STEM_ADCODE_RE = re.compile(r'(\d{6})')


class AdminBoundaryError(Exception):
    """Base error of the administrative boundary engine (resolution, IO, HTTP, GDAL)."""


class RegionResolutionError(AdminBoundaryError):
    """A region name is unknown or matches several adcodes; carries the candidate list."""

    def __init__(self, message, candidates=None):
        super().__init__(message)
        self.candidates = list(candidates or [])


def normalize_region_name(value):
    """Return the comparable short form of a Chinese administrative name.

    Surrounding whitespace is removed and generic suffixes (省/市/区/自治区/自治州/地区/盟/县 and
    the two special administrative regions) are stripped iteratively, so "甘肃省" -> "甘肃" and
    "广西壮族自治区" -> "广西" (an explicit alias is not even needed for the short form).
    """
    text = re.sub(r'\s+', '', str(value or ''))
    if not text:
        return ''
    previous = None
    while previous != text:
        previous = text
        text = _SUFFIX_RE.sub('', text)
    return text


def _build_static_index():
    by_adcode = {}
    by_name = {}
    for adcode, name, aliases in STATIC_REGIONS:
        key = '%06d' % adcode
        by_adcode[key] = name
        by_name[name] = key
        for alias in aliases:
            by_name.setdefault(alias, key)
    return by_adcode, by_name


_ADCODE_TO_NAME, _NAME_TO_ADCODE = _build_static_index()
# Public read-only views used by tests and by the MCP layer.
ADCODE_NAMES = dict(_ADCODE_TO_NAME)


def infer_level(adcode):
    """Infer 'province' / 'city' / 'district' from the trailing zeros of a 6-digit adcode."""
    if adcode is None:
        return None
    code = int(adcode)
    if code % 10000 == 0:
        return 'province'
    if code % 100 == 0:
        return 'city'
    return 'district'


def _as_adcode(value):
    """Parse an int / integral string into a 6-digit adcode string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        code = int(value)
    elif isinstance(value, float) and value.is_integer():
        code = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not _ADCODE_RE.match(text):
            return None
        code = int(text)
    else:
        return None
    if code <= 0 or code > 999999:
        return None
    return '%06d' % code


def normalize_output_format(output_format):
    """Normalize 'shp' / 'shapefile' / 'geojson' / 'gpkg' aliases to a canonical format name."""
    if not isinstance(output_format, str) or not output_format.strip():
        raise AdminBoundaryError('output_format must be one of %s' % ', '.join(OUTPUT_FORMATS))
    key = ' '.join(output_format.strip().lower().split())
    if key not in FORMAT_ALIASES:
        raise AdminBoundaryError('unknown output_format %r (choose from %s)'
                                 % (output_format, ', '.join(OUTPUT_FORMATS)))
    return FORMAT_ALIASES[key]


def normalize_target_crs(target_crs):
    """Normalize a CRS request to a token accepted by this engine.

    Returns ``'EPSG:4326'``, ``'EPSG:4490'`` (CGCS2000), ``'ALBERS_CHINA'``, ``'ESRI:102012'``
    (Asia LCC), another ``EPSG:<code>``/``ESRI:<code>`` pair, or a raw PROJ4/WKT string.
    """
    if target_crs is None or isinstance(target_crs, bool):
        raise AdminBoundaryError('target_crs must be a CRS name, WKID, PROJ4 or WKT string')
    if isinstance(target_crs, numbers.Integral):
        code = int(target_crs)
        if code <= 0:
            raise AdminBoundaryError('target_crs must be a positive well-known id')
        return LCC_LABEL if code == 102012 else 'EPSG:%d' % code
    text = str(target_crs).strip()
    if not text:
        raise AdminBoundaryError('target_crs must not be empty')
    key = ' '.join(text.lower().split())
    aliases = {
        'wgs84': WGS84, 'wgs 84': WGS84, 'wgs-84': WGS84, '4326': WGS84, 'epsg:4326': WGS84,
        'cgcs2000': CGCS2000, 'cgcs 2000': CGCS2000, 'cgcs-2000': CGCS2000, '4490': CGCS2000,
        'epsg:4490': CGCS2000, 'china_geodetic_2000': CGCS2000,
        'albers': ALBERS_LABEL, 'albers_china': ALBERS_LABEL, 'china_albers': ALBERS_LABEL,
        'china albers': ALBERS_LABEL, 'aea': ALBERS_LABEL,
        'lcc': LCC_LABEL, 'asia_lcc': LCC_LABEL, 'asia lcc': LCC_LABEL, '102012': LCC_LABEL,
        'epsg:102012': LCC_LABEL, 'esri:102012': LCC_LABEL, 'asia_lcc_102012': LCC_LABEL,
    }
    if key in aliases:
        return aliases[key]
    match = re.fullmatch(r'(?i)(epsg|esri)[:\s]*(\d{1,6})', text)
    if match:
        return '%s:%d' % (match.group(1).upper(), int(match.group(2)))
    if text.isdigit():
        code = int(text)
        return LCC_LABEL if code == 102012 else 'EPSG:%d' % code
    if text.startswith('+proj='):
        return ' '.join(text.split())
    if text.startswith('PROJCS[') or text.startswith('GEOGCS[') or text.startswith('COMPD_CS['):
        return text
    raise AdminBoundaryError('unsupported target_crs %r (use EPSG:4326, CGCS2000, Albers, LCC, '
                             'an EPSG code, or a PROJ4/WKT string)' % (target_crs,))


# ----------------------------------------------------------------------------------------------
# Deterministic cache + name index (single stat, no directory scanning)
# ----------------------------------------------------------------------------------------------
def _cache_root(cache_dir):
    return Path(cache_dir).expanduser() if cache_dir is not None else Path(DEFAULT_CACHE_DIR)


def _cache_filename(adcode, include_sub_districts):
    return '%s%s.json' % (adcode, '_full' if include_sub_districts else '')


def _cache_file(cache_root, adcode, include_sub_districts):
    return Path(cache_root) / _cache_filename(adcode, include_sub_districts)


def _meta_file(cache_file):
    return Path(cache_file).with_suffix('.meta.json')


def _unlink(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


def _atomic_write_text(path, text):
    """Write UTF-8 text through a same-directory temporary file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / ('.%s.%d.%s.tmp' % (target.name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        with open(str(temporary), 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(target))
    except Exception:
        _unlink(temporary)
        raise


def _dumps(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def _load_name_index(cache_root):
    """Read the flat ``{name: adcode}`` sidecar index; malformed files are ignored."""
    path = Path(cache_root) / NAME_INDEX_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    index = {}
    for name, value in data.items():
        adcode = _as_adcode(value)
        if adcode is not None and isinstance(name, str) and name.strip():
            index[name.strip()] = int(adcode)
    return index


def _harvest_name_index(cache_root, payload):
    """Merge child names from a fetched ``_full`` payload into the offline name index."""
    harvested = {}
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        adcode = _as_adcode(properties.get('adcode'))
        name = properties.get('name')
        if adcode is None or not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if _NAME_TO_ADCODE.get(name) == adcode:
            continue  # already in the static table
        harvested[name] = int(adcode)
    if not harvested:
        return
    existing = _load_name_index(cache_root)
    merged = dict(existing)
    merged.update(harvested)
    if merged == existing:
        return
    text = json.dumps(merged, ensure_ascii=False, indent=0, sort_keys=True)
    try:
        _atomic_write_text(Path(cache_root) / NAME_INDEX_FILENAME, text)
    except OSError:
        pass  # the name index is an optimization; a read-only cache must not fail the fetch


def _write_meta(cache_file, adcode, name, level, include_sub_districts, source_url, text, payload, bbox):
    meta = {
        'engine': 'geocarto-pro/admin_boundary_engine',
        'version': CACHE_VERSION,
        'adcode': int(adcode),
        'name': name,
        'level': level,
        'include_sub_districts': bool(include_sub_districts),
        'source_url': source_url,
        'fetched_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'feature_count': len(payload.get('features') or []),
        'bbox_wgs84': bbox,
        'crs': WGS84,
        'size_bytes': len(text.encode('utf-8')),
        'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
    }
    _atomic_write_text(_meta_file(cache_file),
                       json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True))


# ----------------------------------------------------------------------------------------------
# Query resolution
# ----------------------------------------------------------------------------------------------
def _region_result(adcode, name, matched_by):
    return {'adcode': int(adcode), 'name': name, 'level': infer_level(adcode),
            'matched_by': matched_by}


def _label(adcode, fallback=None):
    return '%s (%s)' % (_ADCODE_TO_NAME.get(adcode) or fallback or 'unknown', adcode)


def _name_entries(cache_root):
    """``(raw, normalized, adcode, canonical)`` tuples from the static table plus cache index."""
    entries = []
    for adcode, name, aliases in STATIC_REGIONS:
        code = '%06d' % adcode
        for alias in (name,) + tuple(aliases):
            entries.append((alias, normalize_region_name(alias), code, name))
    for name, adcode in _load_name_index(cache_root).items():
        if isinstance(name, str) and name.strip():
            entries.append((name, normalize_region_name(name), '%06d' % adcode, name))
    return entries


def _select_exact(matches, text):
    adcodes = sorted({adcode for adcode, _ in matches})
    if len(adcodes) != 1:
        raise RegionResolutionError(
            'region %r matches several adcodes: %s'
            % (text, ', '.join(_label(code) for code in adcodes)), adcodes)
    canonical = next(name for adcode, name in matches if adcode == adcodes[0])
    return _region_result(adcodes[0], canonical, 'name')


def _select_best(matches, text):
    best = max(score for score, _, _ in matches)
    adcodes = sorted({adcode for score, adcode, _ in matches if score == best})
    if len(adcodes) != 1:
        raise RegionResolutionError(
            'region %r is ambiguous: %s'
            % (text, ', '.join(_label(code) for code in adcodes)), adcodes)
    canonical = next(name for score, adcode, name in matches
                     if adcode == adcodes[0] and score == best)
    return _region_result(adcodes[0], canonical, 'name')


def _resolve_name(text, cache_root):
    """Resolve a Chinese name against the static table and the harvested cache index."""
    compact = re.sub(r'\s+', '', str(text))
    normalized = normalize_region_name(compact)
    if not normalized:
        raise AdminBoundaryError('region name must contain Chinese characters or an adcode')
    entries = _name_entries(cache_root)

    exact = [(adcode, canonical) for raw, norm, adcode, canonical in entries
             if raw == compact or norm == normalized]
    if exact:
        return _select_exact(exact, text)

    # A compound request such as "杭州市西湖区" should resolve to its most specific trailing unit.
    suffix = [(len(raw), adcode, canonical) for raw, norm, adcode, canonical in entries
              if len(raw) >= 2 and compact.endswith(raw)]
    if suffix:
        return _select_best(suffix, text)

    partial = []
    for raw, norm, adcode, canonical in entries:
        if len(raw) >= 2 and raw in compact:
            partial.append(((len(raw), compact.rfind(raw)), adcode, canonical))
        elif len(norm) >= 2 and len(normalized) >= 2 and norm in normalized:
            partial.append(((len(norm), normalized.rfind(norm)), adcode, canonical))
        elif len(norm) >= 2 and len(normalized) >= 2 and normalized in norm:
            partial.append(((len(norm), 0), adcode, canonical))
    if partial:
        return _select_best(partial, text)

    raise AdminBoundaryError(
        'unknown region %r: the offline table covers 34 province-level units and major cities; '
        'pass a 6-digit adcode (e.g. "330106") or first fetch the parent with '
        'include_sub_districts=True so its district names land in %s'
        % (text, NAME_INDEX_FILENAME))


def resolve_region(query, cache_dir=None):
    """Resolve a region name / short form / 6-digit adcode into ``adcode``, ``name`` and ``level``.

    Returns ``{'adcode': int, 'name': str | None, 'level': str | None, 'matched_by': str}``.
    ``matched_by`` is ``'adcode'``, ``'name'`` or ``'cache_index'`` (harvested ``_full`` names).
    """
    if query is None or (isinstance(query, str) and not query.strip()):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')
    if isinstance(query, bool):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')
    if not isinstance(query, (str, numbers.Integral)):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')

    cache_root = _cache_root(cache_dir)
    text = str(query).strip()
    adcode = _as_adcode(text)
    if adcode is not None:
        name = _ADCODE_TO_NAME.get(adcode)
        matched_by = 'adcode'
        if name is None:
            for indexed_name, indexed_adcode in _load_name_index(cache_root).items():
                if '%06d' % indexed_adcode == adcode:
                    name = indexed_name
                    matched_by = 'cache_index'
                    break
        return _region_result(adcode, name, matched_by)
    if text.isdigit():
        raise AdminBoundaryError('adcode must be exactly 6 digits, got %r' % text)
    return _resolve_name(text, cache_root)


# ----------------------------------------------------------------------------------------------
# HTTP fetch with retry and injectable fetcher
# ----------------------------------------------------------------------------------------------
def build_boundary_url(adcode, include_sub_districts=False):
    """Build the DataV GeoAtlas URL for one adcode (``_full`` adds the child districts)."""
    return DATA_VALID_BOUND_URL.format(adcode='%06d' % int(adcode),
                                       suffix='_full' if include_sub_districts else '')


def _default_fetcher(url, timeout=HTTP_TIMEOUT):
    """GET a JSON document; prefer ``requests`` (imported lazily) and fall back to urllib.

    Both paths bypass the system proxy: a WPAD/VPN proxy must never be consulted for a domestic
    open-data endpoint, which is exactly the failure mode this engine exists to avoid.
    """
    try:
        import requests
    except ImportError:
        requests = None
    if requests is not None:
        session = requests.Session()
        session.trust_env = False
        try:
            response = session.get(url, timeout=timeout, headers={'User-Agent': USER_AGENT})
            if response.status_code != 200:
                raise AdminBoundaryError('HTTP %s from %s' % (response.status_code, url))
            return response.json()
        finally:
            session.close()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def _coerce_payload(raw, url):
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, (bytes, bytearray)):
        try:
            payload = json.loads(bytes(raw).decode('utf-8'))
        except ValueError as exc:
            raise AdminBoundaryError('%s returned invalid JSON: %s' % (url, exc)) from exc
    elif isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise AdminBoundaryError('%s returned invalid JSON: %s' % (url, exc)) from exc
    else:
        raise AdminBoundaryError('%s fetcher returned %s, expected a dict/str/bytes'
                                 % (url, type(raw).__name__))
    return payload


def _fetch_json(url, fetcher=None, timeout=HTTP_TIMEOUT, max_retries=HTTP_MAX_RETRIES,
                sleep_fn=time.sleep):
    attempts = max_retries + 1
    last_error = None
    for attempt in range(attempts):
        try:
            raw = fetcher(url, timeout=timeout) if fetcher is not None else _default_fetcher(url, timeout)
            payload = _coerce_payload(raw, url)
            _validate_feature_collection(payload, url)
            return payload
        except Exception as exc:  # retry every fetch/parse failure except interrupts
            last_error = exc
            if attempt + 1 < attempts:
                sleep_fn(HTTP_BACKOFF_SECONDS * (2 ** attempt))
    raise AdminBoundaryError('failed to fetch %s after %d attempt(s): %s'
                             % (url, attempts, last_error))


# ----------------------------------------------------------------------------------------------
# GeoJSON helpers
# ----------------------------------------------------------------------------------------------
def _validate_feature_collection(payload, origin):
    if not isinstance(payload, dict):
        raise AdminBoundaryError('%s did not return a JSON object' % origin)
    if payload.get('type') != 'FeatureCollection':
        raise AdminBoundaryError('%s is not a GeoJSON FeatureCollection (type=%r)'
                                 % (origin, payload.get('type')))
    features = payload.get('features')
    if not isinstance(features, list) or not features:
        raise AdminBoundaryError('%s contains no boundary features' % origin)


def _load_geojson_file(path, origin=None):
    """Read a GeoJSON file; a bare Feature is wrapped into a FeatureCollection."""
    source = Path(path)
    try:
        text = source.read_text(encoding='utf-8-sig')
    except OSError as exc:
        raise AdminBoundaryError('cannot read %s: %s' % (origin or source, exc)) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise AdminBoundaryError('%s is not valid JSON: %s' % (origin or source, exc)) from exc
    if isinstance(payload, dict) and payload.get('type') == 'Feature':
        payload = {'type': 'FeatureCollection', 'features': [payload]}
    _validate_feature_collection(payload, str(origin or source))
    return payload


def _iter_positions(geometry):
    if not isinstance(geometry, dict):
        return
    if geometry.get('type') == 'GeometryCollection':
        for child in geometry.get('geometries') or []:
            for position in _iter_positions(child):
                yield position
        return
    stack = [geometry.get('coordinates')]
    while stack:
        current = stack.pop()
        if isinstance(current, (list, tuple)):
            if current and all(isinstance(value, numbers.Real) and not isinstance(value, bool)
                               for value in current[:2]):
                yield current
            else:
                stack.extend(current)


def geojson_bbox(payload):
    """Return ``[minx, miny, maxx, maxy]`` in WGS84 for a FeatureCollection, or None."""
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    found = False
    for feature in payload.get('features') or []:
        for position in _iter_positions((feature or {}).get('geometry')):
            if len(position) < 2:
                continue
            x, y = float(position[0]), float(position[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                continue
            found = True
            min_x, min_y = min(min_x, x), min(min_y, y)
            max_x, max_y = max(max_x, x), max(max_y, y)
    if not found:
        return None
    return [round(min_x, 6), round(min_y, 6), round(max_x, 6), round(max_y, 6)]


def _feature_properties(payload, adcode=None):
    """Properties of the feature that matches ``adcode``, else of the first feature."""
    wanted = _as_adcode(adcode)
    fallback = None
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        if not isinstance(properties, dict):
            continue
        if fallback is None:
            fallback = properties
        if wanted is not None and _as_adcode(properties.get('adcode')) == wanted:
            return properties
    return fallback or {}


def _region_identity(payload, adcode, region):
    """Resolve the display name and level for ``adcode`` without stealing a child feature's identity.

    Real DataV ``<adcode>_full.json`` files only contain child districts (e.g. ``620000_full.json``
    contains Lanzhou ``620100`` .. Gannan ``623000`` without a parent ``620000`` feature).  When
    the matched feature carries a different adcode, keep the queried region's own name and level.
    """
    wanted = _as_adcode(adcode)
    properties = _feature_properties(payload, wanted)
    prop_adcode = _as_adcode(properties.get('adcode'))
    props_match_target = (wanted is None) or (prop_adcode is None) or (prop_adcode == wanted)
    prop_name = str(properties.get('name') or '').strip() if props_match_target else ''
    prop_level = str(properties.get('level') or '').strip() if props_match_target else ''
    name = prop_name or (region or {}).get('name') or (_ADCODE_TO_NAME.get(wanted) if wanted else None)
    level = prop_level or (region or {}).get('level') or infer_level(wanted)
    return name, level


def _sub_districts(payload, adcode):
    """Child district summaries (name / adcode / level), excluding the queried region itself."""
    wanted = _as_adcode(adcode)
    seen = set()
    children = []
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        child = _as_adcode(properties.get('adcode'))
        if child is None or child == wanted or child in seen:
            continue
        seen.add(child)
        name = str(properties.get('name') or '').strip()
        if not name:
            continue
        children.append({'name': name, 'adcode': int(child),
                         'level': properties.get('level') or infer_level(child)})
    children.sort(key=lambda item: item['adcode'])
    return children


# ----------------------------------------------------------------------------------------------
# GDAL-backed vector export (imported lazily)
# ----------------------------------------------------------------------------------------------
def _import_ogr_osr():
    try:
        from osgeo import ogr, osr
    except ImportError as exc:
        raise AdminBoundaryError(
            'Shapefile/GeoPackage output and projected outputs need osgeo.ogr/osr (the ArcGIS Pro '
            'Python ships GDAL); it is not importable here (%s). Use output_format="geojson" with '
            'target_crs="EPSG:4326" for a dependency-free path.' % exc) from exc
    if ogr is None or osr is None:
        raise AdminBoundaryError('osgeo.ogr/osr imported as None; the GDAL bindings are broken')
    return ogr, osr


def _make_srs(osr, definition):
    srs = osr.SpatialReference()
    try:
        srs.SetFromUserInput(definition)
    except Exception as exc:
        raise AdminBoundaryError('cannot build CRS %r: %s' % (definition, exc)) from exc
    if hasattr(osr, 'OAMS_TRADITIONAL_GIS_ORDER'):
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _crs_definition(token):
    if token == ALBERS_LABEL:
        return CHINA_ALBERS_PROJ
    if token == LCC_LABEL:
        return ASIA_LCC_PROJ
    return token


def _crs_slug(token):
    if token == WGS84:
        return 'wgs84'
    if token == CGCS2000:
        return 'cgcs2000'
    if token == ALBERS_LABEL:
        return 'albers'
    if token == LCC_LABEL:
        return 'lcc'
    match = re.fullmatch(r'(?i)epsg:(\d+)', token)
    if match:
        return 'epsg%s' % match.group(1)
    return 'custom'


def _reproject_payload(payload, token):
    """Reproject every geometry in a GeoJSON payload in place (copy) through OGR."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    source_srs = _make_srs(osr, WGS84)
    target_srs = _make_srs(osr, _crs_definition(token))
    transform = osr.CoordinateTransformation(source_srs, target_srs)
    result = dict(payload)
    features = []
    for feature in payload.get('features') or []:
        copied = dict(feature)
        geometry = (feature or {}).get('geometry')
        if geometry:
            geometry_object = ogr.CreateGeometryFromJson(json.dumps(geometry))
            if geometry_object is not None:
                geometry_object.Transform(transform)
                copied['geometry'] = json.loads(geometry_object.ExportToJson())
        features.append(copied)
    result['features'] = features
    return result


def _list_field_types(ogr):
    names = ('OFTIntegerList', 'OFTInteger64List', 'OFTRealList', 'OFTStringList',
             'OFTWideStringList')
    return tuple(getattr(ogr, name) for name in names if hasattr(ogr, name))


def _shapefile_field_name(name, used):
    cleaned = re.sub(r'[^0-9A-Za-z_]', '_', str(name or 'field'))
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


def _copy_layer(ogr, source_layer, target_layer, transform, sanitize_fields):
    """Copy fields and features from one OGR layer to another (geometry optionally transformed)."""
    source_defn = source_layer.GetLayerDefn()
    list_types = _list_field_types(ogr)
    used = set()
    field_map = []
    for index in range(source_defn.GetFieldCount()):
        source_field = source_defn.GetFieldDefn(index)
        source_type = source_field.GetType()
        target_name = _shapefile_field_name(source_field.GetName(), used) \
            if sanitize_fields else source_field.GetName()
        as_json = source_type in list_types
        if as_json:
            target_field = ogr.FieldDefn(target_name, ogr.OFTString)
            target_field.SetWidth(254)
        else:
            target_field = ogr.FieldDefn(target_name, source_type)
            if source_type == ogr.OFTString:
                target_field.SetWidth(254)
        target_layer.CreateField(target_field)
        field_map.append((index, target_name, as_json))

    for feature in source_layer:
        geometry = feature.GetGeometryRef()
        clone = geometry.Clone() if geometry is not None else None
        if clone is not None and transform is not None:
            clone.Transform(transform)
        target_feature = ogr.Feature(target_layer.GetLayerDefn())
        if clone is not None:
            target_feature.SetGeometry(clone)
        for index, target_name, as_json in field_map:
            try:
                if not feature.IsFieldSetAndNotNull(index):
                    continue
            except AttributeError:
                pass
            value = feature.GetField(index)
            if as_json and value is not None:
                value = json.dumps(value, ensure_ascii=False)
            target_feature.SetField(target_name, value)
        target_layer.CreateFeature(target_feature)


def _promote_outputs(temporary, target):
    """Move a written dataset (and Shapefile sidecars) from its temp stem to the final stem."""
    directory = Path(target).parent
    temp_stem = Path(temporary).stem
    final_stem = Path(target).stem
    for path in sorted(directory.glob(temp_stem + '.*')):
        final = directory / (final_stem + path.name[len(temp_stem):])
        if final.exists():
            final.unlink()
        os.replace(str(path), str(final))


def _local_to_geojson(local_path, derived_path, warnings):
    """Convert a local Shapefile/GeoPackage to a WGS84 GeoJSON on disk (GDAL required)."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    source = ogr.Open(str(local_path), 0)
    if source is None:
        raise AdminBoundaryError('OGR cannot open local boundary %s' % local_path)
    try:
        source_layer = source.GetLayer(0)
        if source_layer is None:
            raise AdminBoundaryError('local boundary %s has no vector layer' % local_path)
        source_srs = source_layer.GetSpatialRef()
        if source_srs is None:
            warnings.append('local file %s has no .prj; assuming EPSG:4326' % Path(local_path).name)
            source_srs = _make_srs(osr, WGS84)
        else:
            source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        target_srs = _make_srs(osr, WGS84)
        transform = None
        try:
            if not source_srs.IsSame(target_srs):
                transform = osr.CoordinateTransformation(source_srs, target_srs)
        except Exception:
            transform = osr.CoordinateTransformation(source_srs, target_srs)

        derived = Path(derived_path)
        derived.parent.mkdir(parents=True, exist_ok=True)
        temporary = derived.parent / ('.%s.%s.tmp.geojson'
                                      % (derived.stem, uuid.uuid4().hex[:8]))
        driver = ogr.GetDriverByName('GeoJSON')
        if driver is None:
            raise AdminBoundaryError('the GDAL GeoJSON driver is not available')
        dataset = driver.CreateDataSource(str(temporary))
        if dataset is None:
            raise AdminBoundaryError('cannot create %s' % temporary)
        try:
            target_layer = dataset.CreateLayer('boundary', target_srs, ogr.wkbUnknown)
            _copy_layer(ogr, source_layer, target_layer, transform, sanitize_fields=False)
            dataset = None
        except Exception:
            dataset = None
            _unlink(temporary)
            raise
        os.replace(str(temporary), str(derived))
    finally:
        source = None
    return Path(derived_path)


def _write_ogr_dataset(payload, target, output_format, crs_token, layer_name):
    """Write a payload as Shapefile/GeoPackage, reprojecting through OGR."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging_geojson = target.parent / ('.geocarto_admin_src_%s.geojson' % uuid.uuid4().hex)
    temporary = target.parent / ('.geocarto_admin_out_%s%s' % (uuid.uuid4().hex, target.suffix))
    source = None
    try:
        _atomic_write_text(staging_geojson, _dumps(payload))
        source = ogr.Open(str(staging_geojson), 0)
        if source is None:
            raise AdminBoundaryError('OGR cannot reopen the staged GeoJSON for %s' % target)
        source_layer = source.GetLayer(0)
        source_srs = _make_srs(osr, WGS84)
        target_srs = _make_srs(osr, _crs_definition(crs_token))
        transform = None
        if crs_token != WGS84:
            transform = osr.CoordinateTransformation(source_srs, target_srs)

        driver_name = 'ESRI Shapefile' if output_format == 'shapefile' else 'GPKG'
        driver = ogr.GetDriverByName(driver_name)
        if driver is None:
            raise AdminBoundaryError('the GDAL %s driver is not available' % driver_name)
        if temporary.exists():
            driver.DeleteDataSource(str(temporary))
        options = ['ENCODING=UTF-8'] if output_format == 'shapefile' else []
        dataset = driver.CreateDataSource(str(temporary))
        if dataset is None:
            raise AdminBoundaryError('cannot create %s' % temporary)
        try:
            target_layer = dataset.CreateLayer(layer_name, target_srs, ogr.wkbUnknown, options)
            if target_layer is None:
                raise AdminBoundaryError('cannot create layer %r in %s' % (layer_name, temporary))
            _copy_layer(ogr, source_layer, target_layer,
                        transform, sanitize_fields=(output_format == 'shapefile'))
            dataset = None
        except Exception:
            dataset = None
            raise
        source = None
        _promote_outputs(temporary, target)
    finally:
        source = None
        _unlink(staging_geojson)
        for leftover in target.parent.glob(Path(temporary).stem + '.*'):
            _unlink(leftover)


# ----------------------------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------------------------
def _same_file(left, right):
    try:
        return os.path.normcase(str(Path(left).resolve())) == \
            os.path.normcase(str(Path(right).resolve()))
    except OSError:
        return False


def _output_stem(adcode, include_sub_districts, local_source):
    if local_source is not None:
        return Path(local_source).stem + '_boundary'
    return '%s%s' % (adcode, '_full' if include_sub_districts else '')


def _resolve_output_path(output_path, output_format, crs_token, geojson_path, cache_root,
                         adcode, include_sub_districts, local_source):
    suffix = OUTPUT_SUFFIXES[output_format]
    slug = _crs_slug(crs_token)
    stem = _output_stem(adcode, include_sub_districts, local_source)
    if output_path is not None:
        target = Path(output_path).expanduser()
        if target.is_dir():
            if output_format == 'geojson' and crs_token == WGS84:
                target = target / (stem + '.geojson')
            else:
                target = target / (stem + '_' + slug + suffix)
        if target.suffix == '':
            target = target.with_name(target.name + suffix)
        elif target.suffix.lower() not in FORMAT_SUFFIXES[output_format]:
            raise AdminBoundaryError('output_path %r does not match output_format %r'
                                     % (str(target), output_format))
        return target
    if output_format == 'geojson' and crs_token == WGS84:
        return Path(geojson_path)
    base = Path(local_source).parent if local_source is not None else Path(cache_root)
    if output_format == 'geojson':
        return base / (stem + '_' + slug + '.geojson')
    return base / (stem + '_' + slug + suffix)


def _deliver(payload, output_format, crs_token, output_path, geojson_path, cache_root,
             adcode, include_sub_districts, local_source, warnings):
    """Materialize the requested output and return ``(geojson_path, output_path, crs_applied)``."""
    crs_applied = True
    final_payload = payload
    if output_format == 'geojson':
        if crs_token == CGCS2000:
            try:
                final_payload = _reproject_payload(payload, crs_token)
            except AdminBoundaryError as exc:
                crs_applied = False
                warnings.append('CGCS2000 datum transformation skipped (%s); coordinates remain in '
                                'the WGS84 degree frame (sub-metre difference for Chinese academic '
                                'maps)' % exc)
        elif crs_token != WGS84:
            final_payload = _reproject_payload(payload, crs_token)
    # Shapefile/GeoPackage outputs are reprojected inside _write_ogr_dataset from the WGS84 payload.

    target = _resolve_output_path(output_path, output_format, crs_token, geojson_path, cache_root,
                                  adcode, include_sub_districts, local_source)
    if output_path is not None and local_source is not None \
            and _same_file(target, local_source):
        raise AdminBoundaryError('output_path must differ from the input local_path (%s)'
                                 % local_source)
    if output_format == 'geojson':
        if not _same_file(target, geojson_path):
            _atomic_write_text(target, _dumps(final_payload))
    else:
        layer_name = 'admin_%s' % adcode if adcode else 'admin_boundary'
        _write_ogr_dataset(final_payload, target, output_format, crs_token, layer_name)
    return Path(geojson_path), target, crs_applied


def fetch_admin_boundary(query, include_sub_districts=False, output_format='geojson',
                         target_crs='EPSG:4326', output_path=None, local_path=None,
                         cache_dir=None, fetcher=None, timeout=HTTP_TIMEOUT,
                         max_retries=HTTP_MAX_RETRIES, sleep_fn=time.sleep):
    """Fetch one Chinese administrative boundary with the explicit-local -> cache -> DataV chain.

    Parameters
    ----------
    query:
        Chinese name ("甘肃省", "杭州", "杭州市西湖区") or an explicit 6-digit adcode ("620100").
    include_sub_districts:
        Download/read ``<adcode>_full.json`` so ``sub_districts`` lists the child units.
    output_format:
        ``'geojson'`` (default), ``'shapefile'``/``'shp'`` or ``'gpkg'``.
    target_crs:
        ``'EPSG:4326'``, ``'CGCS2000'``, ``'Albers'``, ``'LCC'`` or any EPSG/PROJ4/WKT definition.
    output_path:
        Destination file (or directory); by default the cache file itself is returned for
        WGS84 GeoJSON and a CRS-suffixed file is written for projected/Shapefile/GPKG outputs.
    local_path:
        Explicit user file (``.geojson``/``.json``/``.shp``/``.gpkg``); bypasses cache and network.
    cache_dir:
        Override ``~/.geocarto_pro/cache/admin_boundaries``.
    fetcher:
        ``callable(url, timeout=...) -> dict | str | bytes`` used instead of the default HTTP client
        (fully offline unit tests).

    Returns
    -------
    dict
        JSON-serializable summary containing ``ok``, ``status``
        (``local_explicit``/``cache_hit``/``remote_fetched``), ``source``, ``adcode``, ``name``,
        ``level``, ``feature_count``, ``bbox_wgs84``, ``crs``, ``output_format``,
        ``geojson_path``, ``output_path`` and ``sub_districts``.
    """
    started = time.time()
    if not isinstance(include_sub_districts, bool):
        raise AdminBoundaryError('include_sub_districts must be a boolean')
    if not isinstance(max_retries, numbers.Integral) or isinstance(max_retries, bool) \
            or int(max_retries) < 0:
        raise AdminBoundaryError('max_retries must be a non-negative integer')
    output_format = normalize_output_format(output_format)
    crs_token = normalize_target_crs(target_crs)
    cache_root = _cache_root(cache_dir)
    warnings = []

    if local_path is not None and (query is None or (isinstance(query, str) and not query.strip())):
        query = None
    if local_path is None and query is None:
        raise AdminBoundaryError('query is required when local_path is not provided')

    local_source = None
    adcode = None
    name = None
    level = None
    region = {}
    cache_file = None

    if local_path is not None:
        local_source = Path(local_path).expanduser()
        if not local_source.is_file():
            raise AdminBoundaryError('local_path does not exist or is not a file: %s' % local_source)
        suffix = local_source.suffix.lower()
        if suffix not in SUPPORTED_LOCAL_SUFFIXES:
            raise AdminBoundaryError('unsupported local boundary %r (expected %s)'
                                     % (local_source.suffix, ', '.join(SUPPORTED_LOCAL_SUFFIXES)))
        if suffix in ('.geojson', '.json'):
            geojson_path = local_source
            payload = _load_geojson_file(local_source)
        else:
            derived = cache_root / 'derived' / ('%s_%s.geojson'
                                                % (local_source.stem,
                                                   hashlib.sha1(str(local_source.resolve())
                                                                .encode('utf-8')).hexdigest()[:10]))
            geojson_path = _local_to_geojson(local_source, derived, warnings)
            payload = _load_geojson_file(geojson_path)
        status = 'local_explicit'
        source = str(local_source)

        if query is not None:
            try:
                region = resolve_region(query, cache_dir=cache_root)
            except AdminBoundaryError:
                region = {}
        properties = _feature_properties(payload, region.get('adcode'))
        adcode = _as_adcode(properties.get('adcode')) or region.get('adcode')
        if adcode is None:
            match = _STEM_ADCODE_RE.search(local_source.stem)
            adcode = match.group(1) if match else None
        name, level = _region_identity(payload, adcode, region)
    else:
        region = resolve_region(query, cache_dir=cache_root)
        adcode = region['adcode']
        cache_file = _cache_file(cache_root, adcode, include_sub_districts)
        payload = None
        if cache_file.is_file():
            try:
                payload = _load_geojson_file(cache_file)
            except AdminBoundaryError:
                payload = None  # corrupted cache: overwrite it with a fresh download
        if payload is not None:
            status = 'cache_hit'
            source = str(cache_file)
        else:
            url = build_boundary_url(adcode, include_sub_districts)
            payload = _fetch_json(url, fetcher=fetcher, timeout=timeout,
                                  max_retries=int(max_retries), sleep_fn=sleep_fn)
            name, level = _region_identity(payload, adcode, region)
            text = _dumps(payload)
            bbox = geojson_bbox(payload)
            _atomic_write_text(cache_file, text)
            _write_meta(cache_file, adcode, name, level, include_sub_districts, url, text,
                        payload, bbox)
            _harvest_name_index(cache_root, payload)
            status = 'remote_fetched'
            source = url

        geojson_path = cache_file
        name, level = _region_identity(payload, adcode, region)

    bbox = geojson_bbox(payload)
    sub_districts = _sub_districts(payload, adcode) if include_sub_districts else []
    geojson_path, target, crs_applied = _deliver(
        payload, output_format, crs_token, output_path, geojson_path, cache_root,
        adcode, include_sub_districts, local_source, warnings)

    result = {
        'ok': True,
        'status': status,
        'source': source,
        'adcode': int(adcode) if adcode is not None else None,
        'name': name,
        'level': level,
        'include_sub_districts': include_sub_districts,
        'feature_count': len(payload.get('features') or []),
        'bbox_wgs84': bbox,
        'crs': crs_token,
        'crs_applied': crs_applied,
        'crs_definition': _crs_definition(crs_token),
        'output_format': output_format,
        'geojson_path': str(geojson_path),
        'output_path': str(target),
        'sub_districts': sub_districts,
        'cache_dir': str(cache_root),
        'cache_file': str(cache_file) if cache_file is not None else None,
        'warnings': warnings,
        'elapsed_ms': int(round((time.time() - started) * 1000)),
    }
    return result


# ----------------------------------------------------------------------------------------------
# MCP tool contract (registered by the hub in scripts/mcp_server.py)
# ----------------------------------------------------------------------------------------------
FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA = {
    'name': 'fetch_admin_boundary',
    'description': (
        'Fetch Chinese province/city/county study-area boundaries without a VPN. Resolution order: '
        'explicit local_path (.geojson/.json/.shp/.gpkg) -> deterministic local cache -> Aliyun '
        'DataV GeoAtlas (geo.datav.aliyun.com). Resolves Chinese names, short forms and 6-digit '
        'adcodes, and exports GeoJSON (no GDAL needed), Shapefile or GeoPackage in WGS84, '
        'CGCS2000, China Albers or Asia LCC. Use this whenever a cartography request has no '
        'study-area boundary yet.'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'query': {
                'type': 'string',
                'minLength': 1,
                'description': 'Chinese region name ("甘肃省", "杭州市", "杭州") or a 6-digit '
                               'adcode ("620100").',
            },
            'include_sub_districts': {
                'type': 'boolean',
                'default': False,
                'description': 'Fetch <adcode>_full.json so sub_districts lists the child units.',
            },
            'output_format': {
                'type': 'string',
                'enum': list(OUTPUT_FORMATS),
                'default': 'geojson',
                'description': 'geojson works without GDAL; shapefile/gpkg need osgeo.ogr.',
            },
            'target_crs': {
                'type': 'string',
                'default': 'EPSG:4326',
                'description': 'EPSG:4326, CGCS2000, Albers, LCC, an EPSG code or a PROJ4 string.',
            },
            'output_path': {
                'type': 'string',
                'description': 'Optional destination file or directory.',
            },
            'local_path': {
                'type': 'string',
                'description': 'Explicit user-supplied boundary file; bypasses cache and network.',
            },
            'cache_dir': {
                'type': 'string',
                'description': 'Override the default ~/.geocarto_pro/cache/admin_boundaries.',
            },
        },
        'required': ['query'],
        'additionalProperties': False,
    },
}
