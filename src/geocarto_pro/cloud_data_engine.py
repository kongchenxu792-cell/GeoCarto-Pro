"""Cloud-native STAC/COG on-demand clipping, multi-source routing and local LRU hot cache (T03).

One ``CloudDataEngine.fetch`` runs: validate bbox -> look up the local hot cache -> STAC search with
retry -> provider URL signing (Planetary Computer SAS) -> GDAL ``/vsicurl/`` streaming clip into a
GeoTIFF -> atomic cache write plus a redacted ``.meta.json``. When any cloud stage fails the engine
returns the configured local fallback file (``status="fallback_local"``) or raises the original error.

Only the standard library is imported at module level. ``requests`` is imported on first network use and
``osgeo.gdal`` only inside the clip function, so the module imports (and is unit-tested offline) without
GDAL; every external collaborator (HTTP client, clip backend, clock, sleep) can be injected.
"""
import hashlib
import json
import math
import numbers
import os
import re
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

__all__ = [
    'ASIA_LCC_WKT_OR_PROJ', 'COLLECTIONS', 'PROVIDERS', 'PLANETARY_COMPUTER_STAC', 'EARTH_SEARCH_STAC',
    'PLANETARY_COMPUTER_TOKEN_URL', 'GDAL_CLOUD_CONFIG', 'CloudDataError', 'InvalidBBoxError',
    'StacQueryError', 'SasSignError', 'CogClipError', 'SasTokenCache', 'CloudDataEngine',
    'validate_bbox', 'normalize_target_crs', 'resolve_collection', 'search_stac_items',
    'sign_planetary_computer_url', 'to_vsicurl', 'gdal_config_scope', 'clip_cog_to_geotiff',
    'redact_url', 'discover_local_data_sources', 'load_custom_cog_catalog',
    'convert_to_cog', 'build_local_hillshade',
]

PLANETARY_COMPUTER_STAC = 'https://planetarycomputer.microsoft.com/api/stac/v1'
EARTH_SEARCH_STAC = 'https://earth-search.aws.element84.com/v1'
PLANETARY_COMPUTER_TOKEN_URL = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/{collection}'
PC_TOKEN_LEAD_SECONDS = 120.0

# WKID 102012 (Asia Lambert Conformal Conic) as PROJ4, so a projected output never needs pyproj.
ASIA_LCC_WKT_OR_PROJ = ('+proj=lcc +lat_1=15 +lat_2=65 +lat_0=30 +lon_0=95 +x_0=0 +y_0=0 '
                        '+datum=WGS84 +units=m +no_defs')

GDAL_CLOUD_CONFIG = {
    'GDAL_DISABLE_READDIR_ON_OPEN': 'EMPTY_DIR',
    'CPL_VSIL_CURL_ALLOWED_EXTENSIONS': '.tif,.tiff,.vrt',
    'VSI_CACHE': 'TRUE',
    'GDAL_HTTP_MULTIRANGE': 'YES',
    'GDAL_HTTP_MERGE_CONSECUTIVE_RANGES': 'YES',
    'GDAL_HTTP_MAX_RETRY': '2',
}
GDAL_S3_CONFIG = {'AWS_NO_SIGN_REQUEST': 'YES'}

BBOX_PRECISION = 5
# Well-known ids that only the ESRI authority defines (GDAL warns on "EPSG:102012").
ESRI_ONLY_WKIDS = frozenset((102012,))
CACHE_VERSION = 1
CACHE_TIF_SUFFIX = '.tif'
CACHE_META_SUFFIX = '.meta.json'
MB = 1024 * 1024
YEAR_RANGE = '{year}-01-01T00:00:00Z/{year}-12-31T23:59:59Z'
RESAMPLINGS = ('near', 'bilinear', 'cubic', 'cubicspline', 'lanczos', 'average', 'mode', 'min', 'max',
               'med', 'q1', 'q3', 'sum', 'rms')
RESAMPLING_ALIASES = {'nearest': 'near'}
# Query parameters that carry Azure SAS or other credentials; never written to disk or returned.
SENSITIVE_QUERY_PARAMS = frozenset((
    'sig', 'se', 'sp', 'sv', 'sr', 'si', 'spr', 'skoid', 'sktid', 'skt', 'ske', 'sks', 'skv', 'aet',
    'token', 'access_token', 'api_key', 'apikey', 'signature',
))


# ----------------------------------------------------------------------------------------------
# Dataset registry
# ----------------------------------------------------------------------------------------------
PROVIDERS = {
    'planetary_computer': {
        'stac_url': PLANETARY_COMPUTER_STAC,
        'signing': 'planetary_computer',  # blob assets need a SAS token
        'token_url': PLANETARY_COMPUTER_TOKEN_URL,
    },
    'earth_search': {
        'stac_url': EARTH_SEARCH_STAC,
        'signing': None,  # public S3 objects, anonymous /vsis3/ access
        'gdal_config': GDAL_S3_CONFIG,
    },
}

_ESA_SPEC = {
    'kind': 'landcover',
    'collection': 'esa-worldcover',
    'asset': 'map',
    'resampling': 'nearest',
    'native_resolution_m': 10,
    'years': (2020, 2021),
    'default_year': 2021,
    'provider': 'planetary_computer',
    'label': 'ESA WorldCover 10 m',
}
COLLECTIONS = {
    'dem': {
        'kind': 'dem',
        'collection': 'cop-dem-glo-30',
        'asset': 'data',
        'resampling': 'bilinear',
        'native_resolution_m': 30,
        # A static composite: no year default, so no year is ever sent unless the caller asks for one
        # (a forced datetime filter would hide the dataset on STAC APIs that key items by epoch).
        'years': None,
        'default_year': None,
        'provider': 'planetary_computer',
        'label': 'Copernicus GLO-30 DEM',
        'backup_sources': [{'provider': 'earth_search', 'collection': 'cop-dem-glo-30', 'asset': 'data'}],
    },
    'landcover': _ESA_SPEC,
    'landcover_esa': _ESA_SPEC,  # alias of "landcover"
    'landcover_esri': {
        'kind': 'landcover_esri',
        'collection': 'io-lulc-annual-v02',
        'asset': 'data',
        'resampling': 'nearest',
        'native_resolution_m': 10,
        'years': tuple(range(2015, 2024)),
        'default_year': 2020,
        'provider': 'planetary_computer',
        'label': 'Esri 10 m Annual Land Cover',
    },
}


# ----------------------------------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------------------------------
class CloudDataError(RuntimeError):
    """Base error of the cloud data engine (STAC, signing, clipping, cache)."""


class InvalidBBoxError(CloudDataError, ValueError):
    """bbox_wgs84 is not a valid (min_lon, min_lat, max_lon, max_lat) rectangle."""


class StacQueryError(CloudDataError):
    """The STAC search failed or returned no COG item covering the bbox."""


class SasSignError(CloudDataError):
    """A Planetary Computer SAS token could not be obtained."""


class CogClipError(CloudDataError):
    """GDAL could not stream, clip or reproject the remote COG(s)."""


# ----------------------------------------------------------------------------------------------
# Validation helpers
# ----------------------------------------------------------------------------------------------
def validate_bbox(bbox_wgs84, precision=BBOX_PRECISION):
    """Validate a WGS84 rectangle and return it rounded for stable cache keys.

    bbox_wgs84: (min_lon, min_lat, max_lon, max_lat). Every value must be a finite real number with
    -180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90.
    Returns a tuple of floats rounded to ``precision`` (5) decimals; the rounding must keep the
    rectangle non-degenerate. Raises InvalidBBoxError.
    """
    try:
        values = list(bbox_wgs84)
    except TypeError:
        raise InvalidBBoxError('bbox_wgs84 must be a 4-sequence (min_lon, min_lat, max_lon, max_lat), '
                               'got %r' % (bbox_wgs84,)) from None
    if len(values) != 4:
        raise InvalidBBoxError('bbox_wgs84 must have exactly 4 values (min_lon, min_lat, max_lon, '
                               'max_lat), got %d' % len(values))
    rounded = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(float(value)):
            raise InvalidBBoxError('bbox values must be finite numbers, got %r' % (value,))
        rounded.append(round(float(value), precision))
    min_lon, min_lat, max_lon, max_lat = rounded
    if not (-180.0 <= min_lon < max_lon <= 180.0):
        raise InvalidBBoxError('longitude must satisfy -180 <= min_lon < max_lon <= 180, got %r' % (rounded,))
    if not (-90.0 <= min_lat < max_lat <= 90.0):
        raise InvalidBBoxError('latitude must satisfy -90 <= min_lat < max_lat <= 90, got %r' % (rounded,))
    return tuple(rounded)


def _normalize_year(year):
    """Return the requested year as int or None; bool, non-numeric or fractional values are errors."""
    if year is None:
        return None
    if isinstance(year, bool):
        raise ValueError('year must be an integer, got %r' % (year,))
    if isinstance(year, numbers.Integral):
        return int(year)
    if isinstance(year, numbers.Real) and float(year).is_integer():
        return int(year)
    if isinstance(year, str) and year.strip().isdigit():
        return int(year.strip())
    raise ValueError('year must be an integer, got %r' % (year,))


def normalize_target_crs(target_crs):
    """Normalize a target CRS to what GDAL accepts: None, 'ESRI:102012'/'EPSG:<code>' or PROJ4/WKT.

    102012, '102012', 'WKID:102012' and 'EPSG:102012' all become 'ESRI:102012' (the Asia Lambert
    Conformal Conic code belongs to the ESRI authority; EPSG does not know it), other codes become
    'EPSG:<code>' unless 'ESRI:' was written explicitly, so they share one cache entry.
    PROJ4/WKT strings are passed through. Raises ValueError for empty or unsupported values.
    """
    if target_crs is None:
        return None
    if isinstance(target_crs, bool):
        raise ValueError('target_crs must be a WKID/EPSG code or a PROJ4/WKT string, got %r' % (target_crs,))
    if isinstance(target_crs, numbers.Integral):
        code, prefix = int(target_crs), None
    elif isinstance(target_crs, str):
        text = target_crs.strip()
        match = re.fullmatch(r'(?i)(WKID|EPSG|ESRI)[:\s]*(\d{1,6})', text) or re.fullmatch(r'(\d{1,6})', text)
        if match:
            code = int(match.group(2) if len(match.groups()) == 2 else match.group(1))
            prefix = (match.group(1) or '').upper() if len(match.groups()) == 2 else None
        elif text:
            return ' '.join(text.split()) if text.startswith('+proj=') else text
        else:
            raise ValueError('target_crs must not be empty')
    else:
        raise ValueError('target_crs must be a WKID/EPSG code or a PROJ4/WKT string, got %r' % (target_crs,))
    if code <= 0:
        raise ValueError('target_crs must be a positive well-known id, got %r' % (target_crs,))
    authority = 'ESRI' if prefix == 'ESRI' or code in ESRI_ONLY_WKIDS else 'EPSG'
    return '%s:%d' % (authority, code)


def resolve_collection(dataset_kind):
    """Return the registry entry (COLLECTIONS value) for a dataset kind; ValueError when unknown."""
    if not isinstance(dataset_kind, str) or dataset_kind.strip().lower() not in COLLECTIONS:
        raise ValueError('unknown dataset_kind %r (choose from %s)'
                         % (dataset_kind, ', '.join(sorted(COLLECTIONS))))
    return COLLECTIONS[dataset_kind.strip().lower()]


def redact_url(url):
    """Return the URL without credential-bearing query parameters (sig, se, sp, tokens ...)."""
    try:
        parts = urllib.parse.urlsplit(str(url))
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                 if k.lower() not in SENSITIVE_QUERY_PARAMS]
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                        urllib.parse.urlencode(query), parts.fragment))
    except ValueError:  # malformed URL: never echo it back unredacted
        return '<unparseable url>'


def _normalize_resampling(resampling):
    if not isinstance(resampling, str):
        raise ValueError('resampling must be a string such as %s' % ', '.join(RESAMPLINGS))
    name = RESAMPLING_ALIASES.get(resampling.strip().lower(), resampling.strip().lower())
    if name not in RESAMPLINGS:
        raise ValueError('unknown resampling %r (choose from %s)' % (resampling, ', '.join(RESAMPLINGS)))
    return name


def _normalize_resolution(resolution_m, target_crs):
    if resolution_m is None:
        return None
    if (isinstance(resolution_m, bool) or not isinstance(resolution_m, numbers.Real)
            or not math.isfinite(float(resolution_m)) or float(resolution_m) <= 0):
        raise ValueError('resolution_m must be a positive finite number, got %r' % (resolution_m,))
    if target_crs is None:
        raise ValueError('resolution_m needs target_crs: without it the clip stays in EPSG:4326 degrees')
    return float(resolution_m)


# ----------------------------------------------------------------------------------------------
# HTTP with retry
# ----------------------------------------------------------------------------------------------
def _default_http_client():
    """The ``requests`` module (imported lazily) unless a client was injected."""
    try:
        import requests  # noqa: WPS433 (runtime import on purpose)
    except ImportError as exc:
        raise CloudDataError('network access needs the pre-installed "requests" package or an injected '
                             'http_client') from exc
    return requests


def _send_with_retry(http_client, method, url, timeout, max_retries, backoff_base, sleep_fn, error_cls, **kwargs):
    """One HTTP request with exponential backoff on network errors, 429 and 5xx.

    ``http_client`` is anything requests-like: ``.get(url, timeout=)`` / ``.post(url, json=, timeout=)``
    returning a response with ``status_code`` and ``json()``; network failures are OSError subclasses
    (requests exceptions are). Retries wait backoff_base * 2**attempt (injectable, 0 in tests).
    Returns the last response (also for a final 429/5xx) or raises ``error_cls`` when the network itself
    kept failing.
    """
    if max_retries < 0:
        raise ValueError('max_retries must be >= 0')
    attempt = 0
    while True:
        try:
            response = getattr(http_client, method)(url, timeout=timeout, **kwargs)
        except OSError as exc:
            if attempt >= max_retries:
                raise error_cls('%s %s failed after %d attempt(s): %s'
                                % (method.upper(), redact_url(url), attempt + 1, exc)) from exc
            failure = str(exc)
        else:
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt >= max_retries:
                return response
            failure = 'HTTP %s' % response.status_code
        sleep_fn(backoff_base * (2 ** attempt))
        attempt += 1


def _response_json(response, error_cls, what):
    try:
        return response.json()
    except ValueError as exc:
        raise error_cls('%s: response is not valid JSON (%s)' % (what, exc)) from exc


# ----------------------------------------------------------------------------------------------
# STAC search
# ----------------------------------------------------------------------------------------------
def _bbox_intersects(feature_bbox, bbox):
    try:
        fminx, fminy, fmaxx, fmaxy = [float(v) for v in feature_bbox[:4]]
    except (TypeError, ValueError):
        return True  # no usable bbox on the item: trust the search result
    return fminx <= bbox[2] and bbox[0] <= fmaxx and fminy <= bbox[3] and bbox[1] <= fmaxy


def _pick_asset_href(feature, asset_key=None):
    """COG href of a STAC item: the named asset, else the tiff asset with the most data-like role."""
    assets = feature.get('assets') if isinstance(feature, dict) else None
    if not isinstance(assets, dict):
        return None
    if asset_key:
        asset = assets.get(asset_key)
        href = asset.get('href') if isinstance(asset, dict) else None
        return href if isinstance(href, str) and href else None
    best = None
    for key, asset in assets.items():
        if not isinstance(asset, dict):
            continue
        href = asset.get('href')
        if not isinstance(href, str) or not href:
            continue
        roles = asset.get('roles') or []
        if 'thumbnail' in roles or 'overview' in roles:
            continue
        kind = str(asset.get('type') or '').lower()
        if 'tiff' not in kind and not href.split('?', 1)[0].lower().endswith(('.tif', '.tiff')):
            continue
        score = (1 if 'data' in roles else 0, 1 if key in ('data', 'map') else 0)
        if best is None or score > best[0]:
            best = (score, href)
    return best[1] if best else None


def _item_year(feature):
    props = feature.get('properties') if isinstance(feature.get('properties'), dict) else {}
    start = str(props.get('start_datetime') or props.get('datetime') or '')
    return start[:4]


def search_stac_items(collection, bbox_wgs84, year=None, stac_url=PLANETARY_COMPUTER_STAC, limit=50,
                     timeout=15, max_retries=2, http_client=None, asset_key=None, backoff_base=0.5,
                     sleep_fn=time.sleep):
    """POST a STAC search and return the ordered, de-duplicated COG hrefs covering the bbox.

    - POST ``<stac_url>/search`` with collections, bbox, limit and (when ``year`` is given) the closed
      ``datetime`` range of that year; items of other years that merely touch the range (annual items
      ending on 1 January) are dropped when the requested year has its own items.
    - Network errors, 429 and 5xx are retried ``max_retries`` times with exponential backoff
      (``backoff_base * 2**attempt``, waited through ``sleep_fn``); other statuses fail at once.
    - Returns a list of href strings sorted by item id, one per distinct href. Raises StacQueryError for
      a failed search or an empty result, InvalidBBoxError for a bad bbox, ValueError for bad arguments.
    """
    bbox = validate_bbox(bbox_wgs84)
    if not isinstance(collection, str) or not collection.strip():
        raise ValueError('collection must be a non-empty STAC collection id')
    if not isinstance(stac_url, str) or not stac_url.strip():
        raise ValueError('stac_url must be a non-empty STAC API root URL')
    if isinstance(limit, bool) or not isinstance(limit, numbers.Integral) or limit < 1:
        raise ValueError('limit must be a positive integer')
    year = _normalize_year(year)
    body = {'collections': [collection.strip()], 'bbox': list(bbox), 'limit': int(limit)}
    if year is not None:
        body['datetime'] = YEAR_RANGE.format(year=year)
    url = stac_url.strip().rstrip('/') + '/search'
    client = http_client if http_client is not None else _default_http_client()
    response = _send_with_retry(client, 'post', url, timeout, max_retries, backoff_base, sleep_fn,
                                StacQueryError, json=body)
    if response.status_code != 200:
        raise StacQueryError('STAC search failed: HTTP %s from %s (collection %s)'
                             % (response.status_code, url, collection))
    payload = _response_json(response, StacQueryError, 'STAC search %s' % url)
    features = payload.get('features') if isinstance(payload, dict) else None
    if not isinstance(features, list):
        raise StacQueryError('STAC search %s: response has no "features" list' % url)
    candidates = []
    for feature in features:
        if not isinstance(feature, dict):
            continue
        feature_bbox = feature.get('bbox')
        if isinstance(feature_bbox, (list, tuple)) and len(feature_bbox) >= 4 \
                and not _bbox_intersects(feature_bbox, bbox):
            continue
        href = _pick_asset_href(feature, asset_key)
        if href:
            candidates.append((str(feature.get('id') or href), href, feature))
    if year is not None:
        exact = [c for c in candidates if _item_year(c[2]) == str(year) or c[0].endswith('-%d' % year)]
        if exact:
            candidates = exact
    ordered = sorted({href: (item_id, href) for item_id, href, _ in candidates}.values())
    if not ordered:
        raise StacQueryError('STAC search found no %s item (asset %s) covering bbox %s%s'
                             % (collection, asset_key or 'COG', list(bbox),
                                ' for year %d' % year if year is not None else ''))
    return [href for _, href in ordered]


# ----------------------------------------------------------------------------------------------
# Planetary Computer SAS signing
# ----------------------------------------------------------------------------------------------
def _parse_expiry(value):
    """Expiry of a token response as epoch seconds: ISO 8601 text or an epoch number."""
    if isinstance(value, bool):
        raise SasSignError('token expiry is not a valid timestamp: %r' % (value,))
    if isinstance(value, numbers.Real):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
        except ValueError:
            pass
    raise SasSignError('token expiry is not a valid timestamp: %r' % (value,))


class SasTokenCache:
    """Per-collection Planetary Computer SAS tokens, re-used until ``lead_seconds`` before expiry.

    ``clock`` (epoch seconds) is injectable, as is an explicit ``now`` on each call, so tests control time.
    An empty token is cached too: the container is public and its hrefs need no signature.
    """

    def __init__(self, lead_seconds=PC_TOKEN_LEAD_SECONDS, clock=time.time):
        if not (isinstance(lead_seconds, numbers.Real) and lead_seconds >= 0):
            raise ValueError('lead_seconds must be a non-negative number')
        self._lead = float(lead_seconds)
        self._clock = clock
        self._entries = {}
        self._lock = threading.Lock()

    def get(self, collection, now=None):
        """Return the cached token for ``collection`` if it is still valid, else None."""
        moment = self._clock() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(collection)
            if entry is None or entry['expires_at'] - moment <= self._lead:
                return None
            return entry['token']

    def put(self, collection, token, expires_at, now=None):
        """Store ``token`` (str) for ``collection`` with its epoch ``expires_at``."""
        if not isinstance(token, str):
            raise SasSignError('token must be a string, got %r' % (token,))
        expires = _parse_expiry(expires_at)
        moment = self._clock() if now is None else float(now)
        with self._lock:
            self._entries[collection] = {'token': token, 'expires_at': expires, 'fetched_at': moment}

    def is_valid(self, collection, now=None):
        """True when a usable (not near expiry) token is cached for ``collection``."""
        return self.get(collection, now) is not None

    def invalidate(self, collection=None):
        """Forget one collection's token or all of them."""
        with self._lock:
            if collection is None:
                self._entries.clear()
            else:
                self._entries.pop(collection, None)

    def snapshot(self):
        """Token metadata without the secrets: collection -> expiry / age in seconds."""
        moment = self._clock()
        with self._lock:
            return {name: {'expires_in_s': round(entry['expires_at'] - moment, 1),
                           'age_s': round(moment - entry['fetched_at'], 1)}
                    for name, entry in self._entries.items()}


_TOKEN_CACHE = SasTokenCache()


def _append_token(href, token):
    """Add a raw SAS query string to ``href`` ('&' when it already has a query, else '?')."""
    parts = urllib.parse.urlsplit(href)
    if 'sig' in urllib.parse.parse_qs(parts.query, keep_blank_values=True):
        return href
    query = (parts.query + '&' + token) if parts.query else token  # urlunsplit adds the '?'
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _request_pc_token(collection, token_url, http_client, timeout, max_retries, backoff_base, sleep_fn):
    response = _send_with_retry(http_client, 'get', token_url, timeout, max_retries, backoff_base, sleep_fn,
                                SasSignError)
    if response.status_code != 200:
        raise SasSignError('SAS token request failed: HTTP %s from %s' % (response.status_code, token_url))
    payload = _response_json(response, SasSignError, 'SAS token request %s' % token_url)
    if not isinstance(payload, dict) or not isinstance(payload.get('token'), str):
        raise SasSignError('SAS token response from %s has no "token" string' % token_url)
    expiry = payload.get('msft:expiry', payload.get('expiry'))
    if expiry is None:
        raise SasSignError('SAS token response from %s has no "msft:expiry"' % token_url)
    return payload['token'], _parse_expiry(expiry)


def sign_planetary_computer_url(href, collection, token_url=PLANETARY_COMPUTER_TOKEN_URL, http_client=None,
                                now_fn=time.time, token_cache=None, timeout=15, max_retries=2,
                                backoff_base=0.5, sleep_fn=time.sleep):
    """Return ``href`` signed with a Planetary Computer SAS token for ``collection``.

    Tokens are cached per collection (``token_cache``, by default a module-wide SasTokenCache) and
    refreshed once fewer than 120 s remain. An href that already carries ``sig=`` is returned untouched
    without a request; an empty token (public container) leaves the href unsigned.
    Raises SasSignError when no token can be obtained, ValueError for bad arguments.
    """
    if not isinstance(href, str) or not href.strip():
        raise ValueError('href must be a non-empty URL string')
    if not isinstance(collection, str) or not collection.strip():
        raise ValueError('collection must be a non-empty STAC collection id')
    href = href.strip()
    if 'sig' in urllib.parse.parse_qs(urllib.parse.urlsplit(href).query, keep_blank_values=True):
        return href
    url = (token_url or PLANETARY_COMPUTER_TOKEN_URL).format(
        collection=urllib.parse.quote(collection.strip(), safe=''))
    cache = token_cache if token_cache is not None else _TOKEN_CACHE
    client = http_client if http_client is not None else _default_http_client()
    token = cache.get(collection.strip(), now=now_fn())
    if token is None:
        token, expires_at = _request_pc_token(collection.strip(), url, client, timeout, max_retries,
                                              backoff_base, sleep_fn)
        cache.put(collection.strip(), token, expires_at, now=now_fn())
    if token == '':
        return href
    return _append_token(href, token)


# ----------------------------------------------------------------------------------------------
# GDAL streaming clip
# ----------------------------------------------------------------------------------------------
def to_vsicurl(url):
    """GDAL-openable path for a source: http(s) -> /vsicurl/<url>, s3 -> /vsis3/, others unchanged."""
    if isinstance(url, os.PathLike):
        url = os.fspath(url)
    if not isinstance(url, str) or not url.strip():
        raise ValueError('source url must be a non-empty URL or path string, got %r' % (url,))
    text = url.strip()
    lowered = text.lower()
    if lowered.startswith('/vsi') or re.match(r'^[a-zA-Z]:[\\/]|^\\\\|^/', text):
        return text
    if lowered.startswith('http://') or lowered.startswith('https://'):
        return '/vsicurl/' + text
    if lowered.startswith('s3://'):
        return '/vsis3/' + text[5:]
    return text


@contextmanager
def gdal_config_scope(gdal, options):
    """Temporarily set GDAL config options and restore every previous value in ``finally``.

    ``gdal`` is the osgeo.gdal module (or any object with GetConfigOption/SetConfigOption), which keeps
    this module free of a top-level GDAL import. An option that was unset before is unset again (GDAL
    cannot tell an unset option from one set to an empty string, so both are restored as unset).
    """
    saved = {}
    try:
        for key, value in options.items():
            saved[key] = gdal.GetConfigOption(key)
            gdal.SetConfigOption(key, str(value))
        yield saved
    finally:
        for key, previous in saved.items():
            gdal.SetConfigOption(key, previous)


def _import_gdal():
    try:
        from osgeo import gdal, osr  # runtime import: the engine must stay importable without GDAL
    except ImportError as exc:
        raise CogClipError('clipping needs osgeo.gdal (ArcGIS Pro Python ships it); it is not importable '
                           'here (%s)' % exc) from exc
    return gdal, osr


def _optional_osr():
    """osgeo.osr when available, else None: only needed when a gdal module was injected (mock tests)."""
    try:
        from osgeo import osr
    except ImportError:
        return None
    return osr


def _source_bounds(gdal, osr, path, collector):
    """Bounds of one source in EPSG:4326 (lon/lat order) from its geotransform; None without CRS."""
    if osr is None:
        raise CogClipError('reading source georeferencing needs osgeo.osr, which is not importable here')
    dataset = gdal.Open(path, gdal.GA_ReadOnly)
    if dataset is None:
        raise CogClipError('cannot open source %s: %s' % (redact_url(path), collector.text() or 'unreadable'))
    try:
        width, height = dataset.RasterXSize, dataset.RasterYSize
        if width < 1 or height < 1:
            raise CogClipError('source %s has no pixels' % redact_url(path))
        transform = dataset.GetGeoTransform()
        srs = dataset.GetSpatialRef()
        if srs is None or not srs.ExportToWkt() or transform == (0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
            raise CogClipError('source %s has no georeferencing' % redact_url(path))
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        wgs84 = osr.SpatialReference()
        wgs84.ImportFromEPSG(4326)
        wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        to_wgs84 = osr.CoordinateTransformation(srs, wgs84)
        lons, lats = [], []
        steps = 8  # sample the edges so curved projections (LCC, polar) still give a fair envelope
        for index in range(steps + 1):
            for column, row in ((width * index / steps, 0), (width * index / steps, height),
                                (0, height * index / steps), (width, height * index / steps)):
                x = transform[0] + column * transform[1] + row * transform[2]
                y = transform[3] + column * transform[4] + row * transform[5]
                lon, lat, _ = to_wgs84.TransformPoint(x, y)
                lons.append(lon)
                lats.append(lat)
    finally:
        dataset = None
    return min(lons), min(lats), max(lons), max(lats)


class _GdalErrorCollector:
    """Python GDAL error handler that records messages instead of printing them."""

    def __init__(self):
        self.messages = []

    def __call__(self, err_level, err_no, err_msg):
        self.messages.append(str(err_msg).strip())

    def text(self):
        return '; '.join(dict.fromkeys(m for m in self.messages if m))[-1500:]


def _normalize_sources(urls):
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, (list, tuple)) or not urls:
        raise ValueError('urls must be a COG URL or a non-empty list of URLs')
    paths, seen = [], set()
    for url in urls:
        path = to_vsicurl(url)
        if path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def _verify_raster(gdal, path, collector):
    """Raise CogClipError unless ``path`` is a non-empty readable raster with at least one band."""
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise CogClipError('clipped output %s is missing (%s)' % (path, exc)) from exc
    if size == 0:
        raise CogClipError('clipped output %s is empty (0 bytes)' % path)
    dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
    if dataset is None:
        raise CogClipError('clipped output %s cannot be read back as a raster: %s' % (path, collector.text()))
    try:
        if dataset.RasterCount < 1 or dataset.RasterXSize < 1 or dataset.RasterYSize < 1:
            raise CogClipError('clipped output %s has no pixels: %dx%d, %d band(s)'
                               % (path, dataset.RasterXSize, dataset.RasterYSize, dataset.RasterCount))
    finally:
        dataset = None


def clip_cog_to_geotiff(urls, bbox_wgs84, output_path, target_crs=None, resolution_m=None,
                        resampling='bilinear', extra_gdal_config=None, gdal_module=None):
    """Stream 1..N remote COGs through GDAL, clip them to the bbox and write one GeoTIFF atomically.

    - http(s) sources become ``/vsicurl/<url>`` (s3:// -> /vsis3/); local paths and GDAL virtual paths
      are used as given.
    - ``gdal.Warp`` does clip + mosaic (+ optional ``target_crs`` reprojection and ``resolution_m``
      pixel alignment) in one pass with ``outputBounds=bbox`` in EPSG:4326, DEFLATE + TILED output.
    - GDAL_CLOUD_CONFIG (plus ``extra_gdal_config``) is set only for the call and restored afterwards.
    - The result is written to a temporary file next to ``output_path`` and moved into place with
      ``os.replace`` only after it exists and is non-empty; a failed run never leaves a partial file.
    Returns a dict (path, size_bytes, width, height, tile_count, target_crs, resample_alg).
    Raises CogClipError when GDAL is missing or fails or no source covers the bbox, InvalidBBoxError
    for a bad bbox, ValueError for bad arguments.
    """
    sources = _normalize_sources(urls)
    bbox = validate_bbox(bbox_wgs84)
    crs = normalize_target_crs(target_crs)
    res = _normalize_resolution(resolution_m, crs)
    algo = _normalize_resampling(resampling)
    if extra_gdal_config is not None and not isinstance(extra_gdal_config, dict):
        raise ValueError('extra_gdal_config must be a dict of GDAL config options')
    if gdal_module is not None:
        # Injected module (offline tests): attempt only the optional osr import, never _import_gdal().
        gdal, osr = gdal_module, _optional_osr()
    else:
        gdal, osr = _import_gdal()
    options = dict(GDAL_CLOUD_CONFIG)
    if any(path.startswith('/vsis3/') for path in sources):
        options.update(GDAL_S3_CONFIG)
    options.update(extra_gdal_config or {})
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.parent / ('.%s.%d.%s.tmp%s' % (output.stem, os.getpid(), uuid.uuid4().hex[:8],
                                                      output.suffix or CACHE_TIF_SUFFIX))
    warp_options = {
        'format': 'GTiff',
        'outputBounds': list(bbox),
        'outputBoundsSRS': 'EPSG:4326',
        'resampleAlg': algo,
        'creationOptions': ['COMPRESS=DEFLATE', 'TILED=YES'],
    }
    if crs is not None:
        warp_options['dstSRS'] = crs
    if res is not None:
        warp_options.update(xRes=res, yRes=res, targetAlignedPixels=True)
    collector = _GdalErrorCollector()
    try:
        with gdal_config_scope(gdal, options):
            gdal.PushErrorHandler(collector)
            try:
                covered = False
                for path in sources:
                    bounds = _source_bounds(gdal, osr, path, collector)
                    covered = covered or _bbox_intersects(bounds, bbox)
                if not covered:
                    # gdal.Warp would happily write an all-zero raster for an uncovered area.
                    raise CogClipError('none of the %d source(s) covers bbox %s' % (len(sources), list(bbox)))
                dataset = gdal.Warp(str(temporary), sources, **warp_options)
                if dataset is None:
                    raise CogClipError('gdal.Warp could not clip %d source(s) to bbox %s: %s'
                                      % (len(sources), list(bbox), collector.text() or 'no GDAL message'))
                try:
                    width, height, bands = dataset.RasterXSize, dataset.RasterYSize, dataset.RasterCount
                    dataset.FlushCache()
                finally:
                    dataset = None
            finally:
                gdal.PopErrorHandler()
        _verify_raster(gdal, temporary, collector)
        os.replace(temporary, output)
    except CloudDataError:
        raise
    except Exception as exc:
        raise CogClipError('gdal.Warp failed for %d source(s), bbox %s: %s%s'
                           % (len(sources), list(bbox), exc,
                              (' | ' + collector.text()) if collector.text() else '')) from exc
    finally:
        _unlink(temporary)  # a leftover hidden temporary file is never read as cache
    return {
        'path': str(output),
        'size_bytes': os.path.getsize(output),
        'width': width,
        'height': height,
        'bands': bands,
        'tile_count': len(sources),
        'target_crs': crs,
        'resample_alg': algo,
    }


def raster_looks_valid(path):
    """True when GDAL (if importable) can open ``path`` as a raster with pixels; used on cache reads.

    Without GDAL nothing can be verified, so a non-empty file is trusted (True).
    """
    try:
        from osgeo import gdal
    except ImportError:
        return True
    collector = _GdalErrorCollector()
    gdal.PushErrorHandler(collector)
    try:
        dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
    finally:
        gdal.PopErrorHandler()
    if dataset is None:
        return False
    try:
        return dataset.RasterCount >= 1 and dataset.RasterXSize >= 1 and dataset.RasterYSize >= 1
    finally:
        dataset = None


# ----------------------------------------------------------------------------------------------
# Engine: LRU hot cache + graceful degradation
# ----------------------------------------------------------------------------------------------
def _unlink(path, attempts=6, delay=0.02):
    """Delete one file, retrying briefly: Windows scanners may hold a just-written file for some ms."""
    for attempt in range(attempts):
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt == attempts - 1:
                return False
            time.sleep(delay * (attempt + 1))
    return False


class CloudDataEngine:
    """On-demand cloud raster access with a size-bounded local LRU cache and offline fallback.

    cache_dir: directory of ``<cache_key>.tif`` + ``<cache_key>.meta.json`` pairs.
    max_cache_mb: budget enforced by an automatic LRU prune after every cloud fetch.
    fallback_paths: {dataset_kind: local raster path} used when the cloud chain fails.
    http_client / clip_backend: injected collaborators (requests-like client; a callable with the
        signature of clip_cog_to_geotiff) so everything is testable offline.
    now_fn: epoch-seconds clock used for token expiry and LRU bookkeeping.
    validate_raster: open cached files with GDAL on every hit to detect corrupted ones.
    """

    FETCH_FIELDS = ('status', 'dataset_kind', 'collection', 'path', 'cache_key', 'elapsed_ms',
                    'size_bytes', 'tile_count', 'source_urls', 'warning', 'meta')

    def __init__(self, cache_dir, max_cache_mb=1024, fallback_paths=None, http_client=None,
                 clip_backend=None, now_fn=time.time, token_cache=None, sleep_fn=time.sleep,
                 stac_timeout=15, stac_max_retries=2, backoff_base=0.5, validate_raster=True,
                 extra_gdal_config=None, local_data_root=None, custom_cog_catalog=None):
        if not isinstance(max_cache_mb, numbers.Real) or isinstance(max_cache_mb, bool) \
                or not math.isfinite(float(max_cache_mb)) or max_cache_mb <= 0:
            raise ValueError('max_cache_mb must be a positive number')
        if fallback_paths is not None and not isinstance(fallback_paths, dict):
            raise ValueError('fallback_paths must be a dict {dataset_kind: local raster path}')
        if clip_backend is not None and not callable(clip_backend):
            raise ValueError('clip_backend must be callable like clip_cog_to_geotiff')
        if extra_gdal_config is not None and not isinstance(extra_gdal_config, dict):
            raise ValueError('extra_gdal_config must be a dict of GDAL config options')
        self.cache_dir = Path(cache_dir)
        self.max_cache_mb = float(max_cache_mb)
        self.fallback_paths = {str(k): v for k, v in (fallback_paths or {}).items()}
        env_root = os.environ.get('GEOCARTO_DATA_ROOT')
        self.local_data_root = Path(local_data_root) if local_data_root else (
            Path(env_root) if env_root else None
        )
        env_cat = os.environ.get('GEOCARTO_COG_CATALOG')
        if custom_cog_catalog is not None:
            self.custom_cog_catalog = load_custom_cog_catalog(custom_cog_catalog)
        elif env_cat:
            self.custom_cog_catalog = load_custom_cog_catalog(env_cat)
        else:
            self.custom_cog_catalog = {}
        self._http = http_client
        self._clip = clip_backend if clip_backend is not None else clip_cog_to_geotiff
        self._now = now_fn
        self._tokens = token_cache if token_cache is not None else _TOKEN_CACHE
        self._sleep = sleep_fn
        self._stac_timeout = stac_timeout
        self._stac_retries = stac_max_retries
        self._backoff = backoff_base
        self._validate_raster = bool(validate_raster)
        self._extra_gdal_config = dict(extra_gdal_config or {})
        self._hits = 0
        self._misses = 0
        self._lock = threading.RLock()

    # --- keys and files -----------------------------------------------------------------------
    def cache_key(self, dataset_kind, bbox_wgs84, year=None, target_crs=None, resolution_m=None):
        """Stable cache key (file stem) for one request: ``<kind>_<year|na>_<resolution>m_<hash12>``.

        The data file is ``<cache_key>.tif`` and its sidecar ``<cache_key>.meta.json``. The hash covers
        the registry collection, the rounded bbox, the year, the normalized CRS, the resolution and the
        cache format version. Raises ValueError for an unknown dataset kind.
        """
        spec = resolve_collection(dataset_kind)
        bbox = validate_bbox(bbox_wgs84)
        crs = normalize_target_crs(target_crs)
        res = _normalize_resolution(resolution_m, crs)
        year = _normalize_year(year)
        material = {
            'v': CACHE_VERSION,
            'kind': spec['kind'],
            'collection': spec['collection'],
            'bbox': list(bbox),
            'year': year,
            'crs': crs,
            'res': res,
        }
        digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode('utf-8')).hexdigest()[:12]
        parts = [spec['kind'], str(year) if year is not None else 'na']
        if res is not None:
            parts.append('%gm' % res)
        parts.append(digest)
        return '_'.join(parts)

    def cache_paths(self, cache_key):
        """(data file, sidecar) paths of a cache key."""
        return self.cache_dir / (cache_key + CACHE_TIF_SUFFIX), self.cache_dir / (cache_key + CACHE_META_SUFFIX)

    def _resolve_year(self, spec, year):
        """Default and validate the year against the dataset table (None = no filter of any kind)."""
        year = spec['default_year'] if year is None else _normalize_year(year)
        allowed = spec.get('years')
        if allowed and year not in allowed:
            raise ValueError('dataset %s supports years %s, got %s'
                             % (spec['kind'], list(allowed), year))
        return year

    # --- fetching ------------------------------------------------------------------------------
    def fetch(self, dataset_kind, bbox_wgs84, year=None, target_crs=None, resolution_m=None,
              force_refresh=False):
        """Return the raster covering bbox for dataset_kind, from cache, cloud or local fallback.

        Result (11 fields): status ("cache_hit" | "cloud_fetched" | "fallback_local"), dataset_kind,
        collection, path, cache_key, elapsed_ms, size_bytes, tile_count, source_urls (redacted),
        warning, meta. Invalid arguments raise InvalidBBoxError / ValueError before any network use.
        """
        started = time.perf_counter()
        requested = dataset_kind.strip().lower() if isinstance(dataset_kind, str) else dataset_kind
        spec = resolve_collection(requested)
        kind = spec['kind']
        bbox = validate_bbox(bbox_wgs84)
        crs = normalize_target_crs(target_crs)
        res = _normalize_resolution(resolution_m, crs)
        year = self._resolve_year(spec, year)
        key = self.cache_key(kind, bbox, year, target_crs=crs, resolution_m=res)
        tif, meta_path = self.cache_paths(key)

        if not force_refresh:
            cached = self._load_cache(key, tif, meta_path)
            if cached is not None:
                with self._lock:
                    self._hits += 1
                cached = self._touch(cached, tif, meta_path)
                return self._result('cache_hit', spec, str(tif), key, started, tif.stat().st_size,
                                    int(cached.get('tile_count') or 0), cached.get('source_urls') or [],
                                    None, cached)
        with self._lock:
            self._misses += 1

        warning = None
        try:
            urls, provider = self._acquire(spec, bbox, year)
            gdal_config = dict(PROVIDERS.get(provider, {}).get('gdal_config') or {})
            gdal_config.update(self._extra_gdal_config)
            self._clip(urls, bbox, tif, target_crs=crs, resolution_m=res,
                       resampling=spec['resampling'], extra_gdal_config=gdal_config)
        except CloudDataError as exc:
            fallback = self._fallback_path(requested, kind)
            if fallback is None:
                raise
            warning = '%s: %s' % (type(exc).__name__, exc)
            path = Path(fallback)
            meta = {'fallback_path': str(path), 'fallback_kind': kind, 'reason': warning}
            return self._result('fallback_local', spec, str(path), key, started, path.stat().st_size, 0,
                                [], warning, meta)
        redacted = [redact_url(url) for url in urls]
        meta = {
            'cache_version': CACHE_VERSION,
            'cache_key': key,
            'dataset_kind': kind,
            'collection': spec['collection'],
            'provider': provider,
            'asset': spec['asset'],
            'bbox': list(bbox),
            'year': year,
            'target_crs': crs,
            'resolution_m': res,
            'resampling': spec['resampling'],
            'tile_count': len(urls),
            'source_urls': redacted,
            'size_bytes': tif.stat().st_size,
            'created': datetime.fromtimestamp(self._now(), tz=None).isoformat(timespec='seconds'),
            'last_access_epoch': float(self._now()),
            'hits': 0,
        }
        self._write_json(meta_path, meta)
        # Keep the fresh entry even when it alone exceeds the budget: evicting it would return a dead path.
        self.prune_cache(protect_keys={key})
        return self._result('cloud_fetched', spec, str(tif), key, started, meta['size_bytes'],
                            len(urls), redacted, None, meta)

    def _result(self, status, spec, path, key, started, size, tile_count, urls, warning, meta):
        return {
            'status': status,
            'dataset_kind': spec['kind'],
            'collection': spec['collection'],
            'path': path,
            'cache_key': key,
            'elapsed_ms': round(max(0.0, (time.perf_counter() - started) * 1000.0), 3),
            'size_bytes': int(size),
            'tile_count': int(tile_count),
            'source_urls': list(urls),
            'warning': warning,
            'meta': dict(meta),
        }

    def _resolve_custom_cog(self, spec, year):
        """Return a list of domestic/custom COG URLs (e.g. Aliyun OSS / Tencent COS) if configured."""
        if not self.custom_cog_catalog:
            return None
        entry = None
        for key in (spec['kind'], spec['collection']):
            if key in self.custom_cog_catalog:
                entry = self.custom_cog_catalog[key]
                break
        if entry is None:
            return None
        if isinstance(entry, dict):
            year_key = str(year) if year is not None else 'default'
            chosen = entry.get(year_key) or entry.get('default') or next(iter(entry.values()), None)
            entry = chosen
        if isinstance(entry, str) and entry.strip():
            return [entry.strip()]
        if isinstance(entry, (list, tuple)):
            urls = [str(u).strip() for u in entry if isinstance(u, str) and u.strip()]
            return urls or None
        return None

    def _resolve_local_root_sources(self, spec, year):
        """Return matching local raster paths from ``self.local_data_root`` (zero-VPN L1 tier)."""
        if self.local_data_root is None or not self.local_data_root.is_dir():
            return None
        discovered = discover_local_data_sources(self.local_data_root)
        bucket = 'landcover' if spec['kind'].startswith('landcover') else spec['kind']
        items = discovered.get(bucket) or []
        if not items:
            return None
        if year is not None:
            year_matches = [item['path'] for item in items if item.get('year') == int(year)]
            if year_matches:
                return year_matches
        return [item['path'] for item in items]

    def _acquire(self, spec, bbox, year):
        """Three-tier China-friendly acquisition:
        L1 local_data_root (offline) -> L2 domestic/custom COG (OSS/COS) -> L3 public STAC/COG.
        """
        local_sources = self._resolve_local_root_sources(spec, year)
        if local_sources:
            return local_sources, 'local_data_root'
        custom_urls = self._resolve_custom_cog(spec, year)
        if custom_urls:
            return custom_urls, 'custom_cog'
        sources = [{'provider': spec['provider'], 'collection': spec['collection'], 'asset': spec['asset']}]
        sources.extend(spec.get('backup_sources') or [])
        failures, first = [], None
        for index, source in enumerate(sources):
            provider = PROVIDERS.get(source['provider'])
            if provider is None:
                raise ValueError('source %r is not a registered provider' % source['provider'])
            try:
                urls = search_stac_items(
                    source['collection'], bbox, year=year, stac_url=provider['stac_url'],
                    timeout=self._stac_timeout, max_retries=self._stac_retries, http_client=self._http,
                    asset_key=source.get('asset'), backoff_base=self._backoff, sleep_fn=self._sleep)
                if provider.get('signing') == 'planetary_computer':
                    urls = [sign_planetary_computer_url(
                        url, source['collection'], token_url=provider.get('token_url'),
                        http_client=self._http, now_fn=self._now, token_cache=self._tokens,
                        timeout=self._stac_timeout, max_retries=self._stac_retries,
                        backoff_base=self._backoff, sleep_fn=self._sleep) for url in urls]
                return urls, source['provider']
            except (StacQueryError, SasSignError) as exc:
                failures.append('%s (%s): %s' % (source['collection'], source['provider'], exc))
                if first is None:
                    first = exc
        message = failures[0] if len(failures) == 1 else \
            failures[0] + ' | backup sources failed: ' + '; '.join(failures[1:])
        raise type(first)(message) from first

    def _fallback_path(self, requested, kind):
        for name in (requested, kind):
            candidate = self.fallback_paths.get(name)
            if candidate:
                path = Path(candidate)
                if path.is_file() and path.stat().st_size > 0:
                    return str(path)
        return None

    # --- cache files --------------------------------------------------------------------------
    def _load_cache(self, key, tif, meta_path):
        """Cached record when data file and sidecar are intact; damaged entries are discarded (None)."""
        try:
            if not tif.is_file():
                return None
            size = tif.stat().st_size
            meta = None if size == 0 else json.loads(meta_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self._discard(tif, meta_path)
            return None
        if (not isinstance(meta, dict) or meta.get('cache_version') != CACHE_VERSION
                or meta.get('cache_key') != key or meta.get('size_bytes') != size):
            self._discard(tif, meta_path)
            return None
        if self._validate_raster and not raster_looks_valid(tif):
            self._discard(tif, meta_path)
            return None
        return meta

    @staticmethod
    def _discard(*paths):
        """Delete cache files; returns the paths that could not be removed (normally none)."""
        return [path for path in paths if not _unlink(path)]

    def _touch(self, meta, tif, meta_path):
        """Record a cache hit (access time + counter) and return the updated sidecar payload.

        The persisted sidecar and the fetch result therefore carry the same ``hits`` value (1 on the
        first hit); failing to persist the bookkeeping is harmless.
        """
        meta = dict(meta)
        meta['last_access_epoch'] = float(self._now())
        meta['hits'] = int(meta.get('hits') or 0) + 1
        self._write_json(meta_path, meta)
        try:
            os.utime(tif, (meta['last_access_epoch'], meta['last_access_epoch']))
        except OSError:
            pass  # the sidecar timestamp is authoritative; mtime is only a fallback
        return meta

    @staticmethod
    def _write_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
                             encoding='utf-8')
        os.replace(temporary, path)

    def _cache_files(self):
        """Data files of the cache directory (hidden temporary files excluded), sorted by name."""
        if not self.cache_dir.is_dir():
            return []
        return [tif for tif in sorted(self.cache_dir.glob('*' + CACHE_TIF_SUFFIX))
                if not tif.name.startswith('.')]

    def _entries(self):
        """Cache entries sorted newest-access first (sidecar access time, else file mtime)."""
        entries = []
        for tif in self._cache_files():
            meta_path = tif.with_name(tif.stem + CACHE_META_SUFFIX)
            access = tif.stat().st_mtime
            try:
                access = float(json.loads(meta_path.read_text(encoding='utf-8'))['last_access_epoch'])
            except (OSError, ValueError, KeyError, TypeError):
                pass
            entries.append({'key': tif.stem, 'tif': tif, 'meta': meta_path,
                            'size': tif.stat().st_size, 'access': access})
        entries.sort(key=lambda e: (-e['access'], e['key']))
        return entries

    def cache_stats(self):
        """Snapshot of the cache: file_count, total_bytes/total_mb, hits, misses, hit_rate, budget use.

        hits/misses are counted since this engine was constructed.
        """
        with self._lock:
            hits, misses = self._hits, self._misses
        total = sum(entry['size'] for entry in self._entries())
        file_count = len(self._cache_files())
        budget = self.max_cache_mb * MB
        return {
            'file_count': file_count,
            'total_bytes': total,
            'total_mb': round(total / MB, 3),
            'hits': hits,
            'misses': misses,
            'hit_rate': round(hits / (hits + misses), 4) if hits + misses else 0.0,
            'max_cache_mb': self.max_cache_mb,
            'usage_ratio': round(total / budget, 4) if budget else 0.0,
        }

    def prune_cache(self, max_cache_mb=None, protect_keys=None):
        """Evict least-recently-used entries until the cache fits ``max_cache_mb`` (default: the
        engine budget). ``protect_keys`` marks entries that must never be evicted (e.g. the entry a
        concurrent fetch just wrote) and still count towards ``kept_bytes``. Each eviction removes the
        .tif, its .meta.json and GDAL side files, plus sidecars that lost their data file. Returns a
        summary dict.
        """
        limit_mb = self.max_cache_mb if max_cache_mb is None else max_cache_mb
        if (isinstance(limit_mb, bool) or not isinstance(limit_mb, numbers.Real)
                or not math.isfinite(float(limit_mb)) or limit_mb <= 0):
            raise ValueError('max_cache_mb must be a positive number')
        protected = set(protect_keys or ())
        with self._lock:
            limit = float(limit_mb) * MB
            kept_bytes, removed, removed_bytes, locked = 0, [], 0, []
            for entry in self._entries():
                if entry['key'] in protected:
                    kept_bytes += entry['size']
                elif kept_bytes + entry['size'] <= limit:
                    kept_bytes += entry['size']
                elif self._remove_entry(entry):
                    locked.append(entry['key'])  # still on disk (in use by another process)
                else:
                    removed.append(entry['key'])
                    removed_bytes += entry['size']
            orphans = 0
            if self.cache_dir.is_dir():
                for meta_path in self.cache_dir.glob('*' + CACHE_META_SUFFIX):
                    if not meta_path.with_name(meta_path.name[:-len(CACHE_META_SUFFIX)] + CACHE_TIF_SUFFIX).exists():
                        self._discard(meta_path)
                        orphans += 1
        return {'removed': removed, 'removed_bytes': removed_bytes, 'removed_count': len(removed),
                'locked': locked, 'protected': sorted(protected), 'kept_bytes': kept_bytes,
                'max_cache_mb': float(limit_mb), 'orphan_sidecars': orphans}

    def _remove_entry(self, entry):
        """Remove an entry's files; returns the data path when it could not be deleted, else None."""
        aux = entry['tif'].with_name(entry['tif'].name + '.aux.xml')
        overview = entry['tif'].with_name(entry['tif'].name + '.ovr')
        return entry['tif'] if self._discard(entry['meta'], aux, overview, entry['tif']) else None



# ----------------------------------------------------------------------------------------------
# Domestic China / Offline-first helpers (local data root, custom OSS/COS COG, GDAL hillshade)
# ----------------------------------------------------------------------------------------------
_YEAR_RE = re.compile(r'(?<!\d)(19\d{2}|20\d{2})(?!\d)')


def load_custom_cog_catalog(source):
    """Load a custom/domestic COG catalog (dict or JSON file path) mapping dataset_kind -> URL(s).

    Example JSON for Alibaba Cloud OSS / Tencent Cloud COS / campus HTTP server::

        {
          "dem": "https://your-bucket.oss-cn-hangzhou.aliyuncs.com/china_dem_cog.tif",
          "landcover": {
            "2023": "https://your-bucket.oss-cn-hangzhou.aliyuncs.com/clcd_2023_cog.tif"
          }
        }
    """
    if isinstance(source, dict):
        return {str(k).strip().lower(): v for k, v in source.items()}
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        if not path.is_file():
            raise ValueError('custom_cog_catalog file does not exist: %s' % path)
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('custom_cog_catalog JSON must be an object')
        return {str(k).strip().lower(): v for k, v in data.items()}
    raise ValueError('custom_cog_catalog must be a dict or JSON file path')


def discover_local_data_sources(data_root):
    """Scan a local data directory (e.g. ``GEOCARTO_DATA_ROOT``) for offline GIS datasets.

    Classifies discovered ``.tif`` / ``.tiff`` / ``.shp`` files into ``dem``, ``landcover``,
    ``population``, ``admin`` and ``other`` buckets with extracted year metadata. Zero network use.
    """
    root = Path(data_root)
    if not root.is_dir():
        raise ValueError('data_root is not an existing directory: %s' % root)
    buckets = {'dem': [], 'landcover': [], 'population': [], 'admin': [], 'other': []}
    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix not in ('.tif', '.tiff', '.shp'):
            continue
        lowered = str(path.relative_to(root)).lower()
        years = _YEAR_RE.findall(path.stem)
        year = int(years[-1]) if years else None
        entry = {
            'path': str(path),
            'name': path.name,
            'size_bytes': path.stat().st_size,
            'year': year,
        }
        if suffix == '.shp':
            if any(tok in lowered for tok in ('省', '市', '县', '区划', '国界', '十段线', 'admin', 'boundary', 'province', 'city', 'county')):
                buckets['admin'].append(entry)
            else:
                buckets['other'].append(entry)
        else:
            if any(tok in lowered for tok in ('dem', 'srtm', 'aster', 'cop_dem', '高程', '地形')):
                buckets['dem'].append(entry)
            elif any(tok in lowered for tok in ('clcd', 'cnlucc', 'lulc', 'worldcover', 'landcover', '土地利用')):
                buckets['landcover'].append(entry)
            elif any(tok in lowered for tok in ('ppp', 'worldpop', 'pop', '人口')):
                buckets['population'].append(entry)
            else:
                buckets['other'].append(entry)
    return {
        'data_root': str(root),
        'counts': {k: len(v) for k, v in buckets.items()},
        **buckets,
    }


def convert_to_cog(src_tif, dst_cog, compress='DEFLATE', overview_resampling='NEAREST'):
    """Convert any local GeoTIFF into a standard Cloud Optimized GeoTIFF (COG) via GDAL.

    The output can be uploaded directly to domestic object storage (Aliyun OSS, Tencent COS,
    Huawei OBS, or an internal Nginx/HTTP server) for VPN-free ``/vsicurl/`` streaming clipping.
    """
    src = Path(src_tif)
    if not src.is_file():
        raise ValueError('src_tif does not exist: %s' % src)
    dst = Path(dst_cog)
    dst.parent.mkdir(parents=True, exist_ok=True)
    gdal, _ = _import_gdal()
    options = gdal.TranslateOptions(
        format='COG',
        creationOptions=[
            'COMPRESS=%s' % str(compress).upper(),
            'OVERVIEW_RESAMPLING=%s' % str(overview_resampling).upper(),
            'BIGTIFF=IF_SAFER',
        ],
    )
    ds = gdal.Translate(str(dst), str(src), options=options)
    if ds is None:
        raise CogClipError('Failed to convert %s to COG at %s' % (src, dst))
    width, height = ds.RasterXSize, ds.RasterYSize
    ds = None
    return {
        'source': str(src),
        'path': str(dst),
        'size_bytes': dst.stat().st_size,
        'width': width,
        'height': height,
        'format': 'COG',
    }


def build_local_hillshade(dem_tif, dst_hillshade, z_factor=1.0, azimuth=315.0, altitude=45.0):
    """Generate a publication-grade offline hillshade GeoTIFF from a local DEM using pure GDAL.

    Requires zero internet access and zero ArcGIS 3D Analyst license, providing an instant offline
    relief basemap fallback for air-gapped or intranet Windows machines.
    """
    src = Path(dem_tif)
    if not src.is_file():
        raise ValueError('dem_tif does not exist: %s' % src)
    dst = Path(dst_hillshade)
    dst.parent.mkdir(parents=True, exist_ok=True)
    gdal, _ = _import_gdal()
    options = gdal.DEMProcessingOptions(
        format='GTiff',
        zFactor=float(z_factor),
        azimuth=float(azimuth),
        altitude=float(altitude),
        computeEdges=True,
        combined=True,
        creationOptions=['COMPRESS=LZW', 'TILED=YES'],
    )
    ds = gdal.DEMProcessing(str(dst), str(src), 'hillshade', options=options)
    if ds is None:
        raise CogClipError('gdal.DEMProcessing hillshade failed for %s' % src)
    width, height = ds.RasterXSize, ds.RasterYSize
    ds = None
    return {
        'dem': str(src),
        'path': str(dst),
        'size_bytes': dst.stat().st_size,
        'width': width,
        'height': height,
    }
