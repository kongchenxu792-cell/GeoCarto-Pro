"""Offline unit tests for the cloud-native STAC/COG engine (T03).

Everything network-related is faked (requests-like client, clip backend, clock, sleep). The last class
runs the real osgeo.gdal: it builds temporary tiled GeoTIFFs, clips them through local files and through
/vsicurl/ from a local HTTP server (with Range support), and reprojects to WKID 102012.
"""
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import cloud_data_engine as cde  # noqa: E402
import smoke_cloud_cog as smoke  # noqa: E402

try:  # real GDAL for the end-to-end clipping tests (always present in ArcGIS Pro Python)
    import numpy as np
    from osgeo import gdal, osr
    HAS_GDAL = True
except ImportError:  # pragma: no cover - depends on the test machine
    HAS_GDAL = False

BBOX = (107.5, 35.6, 107.8, 35.9)
BBOX2 = (107.6, 35.6, 107.9, 35.9)
BBOX3 = (107.4, 35.5, 107.7, 35.8)
HREF = 'https://elevationeuwest.blob.core.windows.net/copernicus-dem/COP30_hh/N35_00_E107_00_DEM.tif'
TOKEN = 'st=2026-01-01&se=2030-01-01T00%3A00%3A00Z&sp=r&sv=2020&sr=c&sig=SECRET%2BSIGNATURE%3D'
TOKEN_URL = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/cop-dem-glo-30'
TOKEN_EXPIRY = '2030-01-01T00:00:00Z'
PC_SEARCH = 'https://planetarycomputer.microsoft.com/api/stac/v1/search'
ES_SEARCH = 'https://earth-search.aws.element84.com/v1/search'
MB = 1024 * 1024


class FakeResponse:
    """requests-like response: status_code + json()."""

    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        if not isinstance(self._payload, (dict, list)):
            raise ValueError('no JSON in response')
        return self._payload


class FakeHttpClient:
    """Replays scripted outcomes (FakeResponse or an exception to raise) and records every call."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def _next(self, method, url, kwargs):
        self.calls.append(dict(method=method, url=url, **kwargs))
        if not self.outcomes:
            raise AssertionError('unexpected %s %s' % (method, url))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def post(self, url, json=None, timeout=None):
        return self._next('POST', url, {'json': json, 'timeout': timeout})

    def get(self, url, timeout=None):
        return self._next('GET', url, {'timeout': timeout})


def feature(item_id, href, bbox=(107.0, 35.0, 108.0, 36.0), asset_key='data', roles=('data',),
            start='2021-04-22T00:00:00Z', extra_assets=None):
    """A STAC item with one COG asset."""
    assets = {asset_key: {'href': href, 'type': 'image/tiff; application=geotiff; profile=cloud-optimized',
                          'roles': list(roles)}}
    for key, asset in (extra_assets or {}).items():
        assets[key] = asset
    return {'id': item_id, 'bbox': list(bbox), 'properties': {'datetime': start}, 'assets': assets}


def search_response(*features):
    return FakeResponse(200, {'type': 'FeatureCollection', 'features': list(features)})


def token_response(expiry=TOKEN_EXPIRY, token=TOKEN):
    return FakeResponse(200, {'token': token, 'msft:expiry': expiry})


class RecordingClip:
    """Injected clip backend: records calls and writes canned bytes instead of calling GDAL."""

    def __init__(self, content=b'GEOtifF-bytes'):
        self.content = content
        self.calls = []

    def __call__(self, urls, bbox, output_path, **kwargs):
        self.calls.append(dict(urls=list(urls), bbox=bbox, output_path=str(output_path), **kwargs))
        Path(output_path).write_bytes(self.content)
        return {'size_bytes': len(self.content)}


class FakeClock:
    def __init__(self, value=1_700_000_000.0):
        self.value = value

    def __call__(self):
        return self.value


def no_sleep(seconds):
    return None


def make_engine(outcomes, cache_dir, clip=None, **kwargs):
    """Engine wired to a fake HTTP client, a recording clip backend and isolated token cache."""
    client = FakeHttpClient(outcomes)
    clip = clip or RecordingClip()
    kwargs.setdefault('validate_raster', False)
    engine = cde.CloudDataEngine(cache_dir, http_client=client, clip_backend=clip,
                                 token_cache=cde.SasTokenCache(), sleep_fn=no_sleep, backoff_base=0, **kwargs)
    return engine, client, clip


def write_entry(cache_dir, key, size, access, extra=None):
    """Fabricate a cache entry (data file + sidecar) without going through fetch."""
    (cache_dir / (key + '.tif')).write_bytes(b'x' * size)
    meta = {'cache_version': cde.CACHE_VERSION, 'cache_key': key, 'size_bytes': size,
            'last_access_epoch': access, 'hits': 0, 'source_urls': []}
    meta.update(extra or {})
    (cache_dir / (key + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')


def _same_crs(dataset, user_input):
    """True when the dataset CRS is the CRS named by user_input (GDAL may omit authority ids in WKT;
    a geographic CRS is compared by its geodetic datum)."""
    srs = dataset.GetSpatialRef()
    reference = osr.SpatialReference()
    reference.SetFromUserInput(user_input)
    if reference.IsGeographic():
        return bool(srs.IsGeographic() and srs.IsSameGeogCS(reference))
    return bool(srs.IsSame(reference))


def read_meta(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


# ==============================================================================================
# BBox validation
# ==============================================================================================
class ValidateBboxTests(unittest.TestCase):
    def test_valid_bbox_is_rounded_to_5_decimals(self):
        self.assertEqual(cde.validate_bbox((107.123456789, 35.6, 107.8, 35.900001)),
                         (107.12346, 35.6, 107.8, 35.9))

    def test_accepts_lists_and_integer_bounds(self):
        self.assertEqual(cde.validate_bbox([-180, -90, 180, 90]), (-180.0, -90.0, 180.0, 90.0))
        self.assertEqual(cde.validate_bbox((107, 35, 108, 36)), (107.0, 35.0, 108.0, 36.0))

    def test_rejects_wrong_length(self):
        for bad in ((107, 35, 108), (107, 35, 108, 36, 100), (), '107,35,108,36'):
            with self.assertRaises(cde.InvalidBBoxError, msg=repr(bad)):
                cde.validate_bbox(bad)

    def test_rejects_non_numeric_values(self):
        for bad in ((107, 35, '108', 36), (107, None, 108, 36), (107, True, 108, 36), (107, 35, 108, float('nan')),
                    (107, 35, float('inf'), 36), (107, -float('inf'), 108, 36)):
            with self.assertRaises(cde.InvalidBBoxError, msg=repr(bad)):
                cde.validate_bbox(bad)

    def test_rejects_reversed_coordinates(self):
        for bad in ((107.8, 35.6, 107.5, 35.9), (107.5, 35.9, 107.8, 35.6), (107.5, 35.6, 107.5, 35.9)):
            with self.assertRaises(cde.InvalidBBoxError, msg=repr(bad)):
                cde.validate_bbox(bad)

    def test_rejects_out_of_range_coordinates(self):
        for bad in ((107, 35, 181, 36), (-181, 35, 108, 36), (107, -91, 108, 36), (107, 35, 108, 90.5)):
            with self.assertRaises(cde.InvalidBBoxError, msg=repr(bad)):
                cde.validate_bbox(bad)

    def test_rejects_degenerate_after_rounding(self):
        with self.assertRaises(cde.InvalidBBoxError):
            cde.validate_bbox((107.0000001, 35.0, 107.0000002, 36.0))

    def test_bbox_error_is_a_cloud_data_error(self):
        self.assertTrue(issubclass(cde.InvalidBBoxError, cde.CloudDataError))
        self.assertTrue(issubclass(cde.CloudDataError, RuntimeError))
        for name in ('StacQueryError', 'SasSignError', 'CogClipError'):
            self.assertTrue(issubclass(getattr(cde, name), cde.CloudDataError))


# ==============================================================================================
# Registry
# ==============================================================================================
class RegistryTests(unittest.TestCase):
    def test_registry_covers_the_three_datasets(self):
        dem = cde.COLLECTIONS['dem']
        self.assertEqual((dem['collection'], dem['asset'], dem['resampling']), ('cop-dem-glo-30', 'data', 'bilinear'))
        self.assertEqual(dem['provider'], 'planetary_computer')
        self.assertEqual(dem['backup_sources'][0]['provider'], 'earth_search')
        self.assertIsNone(dem['years'], 'a static DEM must not carry a year default')
        self.assertIsNone(dem['default_year'])
        esa = cde.COLLECTIONS['landcover']
        self.assertEqual((esa['collection'], esa['asset'], esa['resampling']), ('esa-worldcover', 'map', 'nearest'))
        self.assertEqual(set(esa['years']), {2020, 2021})
        self.assertIs(cde.COLLECTIONS['landcover_esa'], esa)
        esri = cde.COLLECTIONS['landcover_esri']
        self.assertEqual((esri['collection'], esri['asset'], esri['resampling']),
                         ('io-lulc-annual-v02', 'data', 'nearest'))
        self.assertIn(2020, esri['years'])
        self.assertIn(2023, esri['years'])
        for spec in cde.COLLECTIONS.values():
            self.assertIn(spec['provider'], cde.PROVIDERS)

    def test_providers_declare_stac_urls_and_signing(self):
        pc = cde.PROVIDERS['planetary_computer']
        self.assertEqual(pc['stac_url'], cde.PLANETARY_COMPUTER_STAC)
        self.assertEqual(pc['signing'], 'planetary_computer')
        self.assertIn('{collection}', pc['token_url'])
        earth = cde.PROVIDERS['earth_search']
        self.assertIsNone(earth['signing'])

    def test_asia_lcc_projection_constant(self):
        self.assertEqual(cde.ASIA_LCC_WKT_OR_PROJ,
                         '+proj=lcc +lat_1=15 +lat_2=65 +lat_0=30 +lon_0=95 +x_0=0 +y_0=0 '
                         '+datum=WGS84 +units=m +no_defs')

    def test_resolve_collection_rejects_unknown_kind(self):
        for bad in ('ndvi', '', None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                cde.resolve_collection(bad)
        self.assertEqual(cde.resolve_collection(' DEM ')['kind'], 'dem')

    def test_normalize_target_crs_shares_one_cache_entry(self):
        for same in (102012, '102012', 'WKID:102012', 'EPSG:102012', 'esri:102012'):
            self.assertEqual(cde.normalize_target_crs(same), 'ESRI:102012', repr(same))
        self.assertEqual(cde.normalize_target_crs('4326'), 'EPSG:4326')
        self.assertEqual(cde.normalize_target_crs(None), None)
        proj = cde.normalize_target_crs(cde.ASIA_LCC_WKT_OR_PROJ)
        self.assertTrue(proj.startswith('+proj=lcc'))
        for bad in ('', ' ', -1, True, []):
            with self.assertRaises(ValueError, msg=repr(bad)):
                cde.normalize_target_crs(bad)

    def test_redact_url_strips_sas_credentials(self):
        url = 'https://h.blob.core.windows.net/c/a.tif?st=2026&se=2030&sp=r&sv=2020&sig=SECRET%3D'
        clean = cde.redact_url(url)
        self.assertNotIn('sig', clean)
        self.assertNotIn('SECRET', clean)
        # the whole SAS query string goes (sig is the secret, the rest identifies the token)
        self.assertEqual(clean, 'https://h.blob.core.windows.net/c/a.tif?st=2026')
        self.assertEqual(cde.redact_url('https://h/c/a.tif?token=abc&x=1'), 'https://h/c/a.tif?x=1')
        self.assertEqual(cde.redact_url('https://h/c/a.tif'), 'https://h/c/a.tif')


# ==============================================================================================
# STAC search
# ==============================================================================================
class SearchStacItemsTests(unittest.TestCase):
    def test_posts_search_body_and_returns_sorted_deduplicated_hrefs(self):
        client = FakeHttpClient([search_response(
            feature('tile_b', 'https://blob/N36_00_E107_00.tif'),
            feature('tile_a', 'https://blob/N35_00_E107_00.tif'),
            feature('tile_a_dup', 'https://blob/N35_00_E107_00.tif'),
        )])
        hrefs = cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, sleep_fn=no_sleep)
        self.assertEqual(hrefs, ['https://blob/N35_00_E107_00.tif', 'https://blob/N36_00_E107_00.tif'])
        call = client.calls[0]
        self.assertEqual((call['method'], call['url']), ('POST', PC_SEARCH))
        self.assertEqual(call['json'], {'collections': ['cop-dem-glo-30'], 'bbox': list(BBOX), 'limit': 50})
        self.assertEqual(call['timeout'], 15)

    def test_year_filter_writes_the_datetime_range(self):
        client = FakeHttpClient([search_response(
            feature('ESA_2020', 'https://blob/2020.tif', asset_key='map', start='2020-10-01T00:00:00Z'),
            feature('ESA_2021', 'https://blob/2021.tif', asset_key='map', start='2021-08-01T00:00:00Z'),
        )])
        hrefs = cde.search_stac_items('esa-worldcover', BBOX, year=2021, http_client=client, sleep_fn=no_sleep)
        self.assertEqual(hrefs, ['https://blob/2021.tif'])
        self.assertEqual(client.calls[0]['json']['datetime'], '2021-01-01T00:00:00Z/2021-12-31T23:59:59Z')
        client = FakeHttpClient([search_response(feature('x', 'https://blob/a.tif'))])
        cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, sleep_fn=no_sleep)
        self.assertNotIn('datetime', client.calls[0]['json'])

    def test_annual_items_touching_the_year_are_dropped(self):
        # io-lulc items carry no datetime; the 2019 tile ends exactly when 2020 starts, so the STAC
        # search returns both for year 2020 and the client keeps only the 2020 tile.
        props = {'start_datetime': '2019-01-01T00:00:00Z', 'end_datetime': '2020-01-01T00:00:00Z'}
        old = dict(feature('48S-2019', 'https://blob/2019.tif', start=None), properties=props)
        new = dict(feature('48S-2020', 'https://blob/2020.tif', start=None),
                   properties={'start_datetime': '2020-01-01T00:00:00Z', 'end_datetime': '2021-01-01T00:00:00Z'})
        client = FakeHttpClient([search_response(old, new)])
        hrefs = cde.search_stac_items('io-lulc-annual-v02', BBOX, year=2020, http_client=client, sleep_fn=no_sleep)
        self.assertEqual(hrefs, ['https://blob/2020.tif'])
        self.assertEqual(client.calls[0]['json']['datetime'], '2020-01-01T00:00:00Z/2020-12-31T23:59:59Z')

    def test_picks_the_data_asset_and_skips_previews(self):
        esa = feature('ESA', 'https://blob/map.tif', asset_key='map', extra_assets={
            'input_quality': {'href': 'https://blob/quality.tif', 'type': 'image/tiff; application=geotiff',
                              'roles': ['metadata']},
            'rendered_preview': {'href': 'https://blob/preview.png', 'type': 'image/png', 'roles': ['overview']},
        })
        dem = {'id': 'dem', 'assets': {'data': {'href': 'https://blob/dem.tif', 'type': 'image/tiff'},
                                      'tilejson': {'href': 'https://pc/tile.json', 'type': 'application/json',
                                                   'roles': ['tiles']}}}
        client = FakeHttpClient([search_response(esa)])
        self.assertEqual(cde.search_stac_items('esa-worldcover', BBOX, http_client=client, sleep_fn=no_sleep),
                         ['https://blob/map.tif'])
        client = FakeHttpClient([search_response(esa)])
        self.assertEqual(cde.search_stac_items('esa-worldcover', BBOX, http_client=client, asset_key='input_quality',
                                                sleep_fn=no_sleep), ['https://blob/quality.tif'])
        client = FakeHttpClient([search_response(dem)])
        self.assertEqual(cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, sleep_fn=no_sleep),
                         ['https://blob/dem.tif'])

    def test_items_outside_the_bbox_are_ignored(self):
        client = FakeHttpClient([search_response(
            feature('far', 'https://blob/far.tif', bbox=(10.0, 10.0, 11.0, 11.0)),
            feature('near', 'https://blob/near.tif', bbox=(107.0, 35.0, 108.0, 36.0)))])
        self.assertEqual(cde.search_stac_items('c', BBOX, http_client=client, sleep_fn=no_sleep),
                         ['https://blob/near.tif'])

    def test_retries_429_and_503_with_exponential_backoff_then_succeeds(self):
        client = FakeHttpClient([FakeResponse(503), FakeResponse(429), search_response(feature('a', HREF))])
        sleeps = []
        hrefs = cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, max_retries=2,
                                      backoff_base=0.5, sleep_fn=sleeps.append)
        self.assertEqual(hrefs, [HREF])
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_gives_up_after_max_retries_on_503(self):
        client = FakeHttpClient([FakeResponse(503)] * 3)
        sleeps = []
        with self.assertRaises(cde.StacQueryError) as caught:
            cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, max_retries=2,
                                  backoff_base=0.2, sleep_fn=sleeps.append)
        self.assertIn('HTTP 503', str(caught.exception))
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(sleeps, [0.2, 0.4])

    def test_retries_network_errors_and_finally_raises_stac_query_error(self):
        client = FakeHttpClient([OSError('timed out'), OSError('connection reset')])
        with self.assertRaises(cde.StacQueryError) as caught:
            cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, max_retries=1,
                                  sleep_fn=no_sleep)
        self.assertIn('connection reset', str(caught.exception))
        self.assertEqual(len(client.calls), 2)
        client = FakeHttpClient([OSError('x'), search_response(feature('a', HREF))])
        self.assertEqual(cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, max_retries=1,
                                               sleep_fn=no_sleep), [HREF])

    def test_client_error_is_not_retried(self):
        client = FakeHttpClient([FakeResponse(404)])
        with self.assertRaises(cde.StacQueryError):
            cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, sleep_fn=no_sleep)
        self.assertEqual(len(client.calls), 1)

    def test_empty_or_malformed_results_raise_stac_query_error(self):
        for response in (search_response(), FakeResponse(200, {'links': []}), FakeResponse(200, 'not json')):
            client = FakeHttpClient([response])
            with self.assertRaises(cde.StacQueryError, msg=repr(response._payload)):
                cde.search_stac_items('cop-dem-glo-30', BBOX, http_client=client, sleep_fn=no_sleep)

    def test_invalid_arguments_fail_before_any_request(self):
        client = FakeHttpClient([])
        with self.assertRaises(cde.InvalidBBoxError):
            cde.search_stac_items('cop-dem-glo-30', (108, 36, 107, 35), http_client=client, sleep_fn=no_sleep)
        bad_calls = (
            dict(collection=''), dict(limit=0), dict(stac_url=''), dict(year='twenty'), dict(year=1.5),
        )
        for kwargs in bad_calls:
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                cde.search_stac_items(kwargs.pop('collection', 'cop-dem-glo-30'), BBOX, http_client=client,
                                      sleep_fn=no_sleep, **kwargs)
        self.assertEqual(client.calls, [])


# ==============================================================================================
# SAS token cache and URL signing
# ==============================================================================================
class SasSigningTests(unittest.TestCase):
    def setUp(self):
        self.cache = cde.SasTokenCache()

    def sign(self, client, href=HREF, **kwargs):
        clock = FakeClock(1_700_000_000.0)
        kwargs.setdefault('now_fn', clock)
        return cde.sign_planetary_computer_url(href, 'cop-dem-glo-30', http_client=client,
                                                token_cache=self.cache, sleep_fn=no_sleep, **kwargs)

    def test_first_call_fetches_a_token_and_appends_it(self):
        client = FakeHttpClient([token_response()])
        signed = self.sign(client)
        self.assertEqual(signed, HREF + '?' + TOKEN)
        self.assertEqual([(c['method'], c['url']) for c in client.calls], [('GET', TOKEN_URL)])
        self.assertEqual(client.calls[0]['timeout'], 15)
        self.assertTrue(self.cache.is_valid('cop-dem-glo-30', now=1_700_000_000.0))

    def test_token_is_reused_while_valid(self):
        client = FakeHttpClient([token_response(), token_response()])
        self.sign(client)
        again = cde.sign_planetary_computer_url(HREF, 'cop-dem-glo-30', http_client=client, token_cache=self.cache,
                                                 now_fn=FakeClock(1_700_000_000.0 + 3600), sleep_fn=no_sleep)
        self.assertEqual(again, HREF + '?' + TOKEN)
        self.assertEqual(len(client.calls), 1)

    def test_token_is_refreshed_inside_the_120s_window(self):
        expiry = 1_700_001_000.0  # 1000 s after the first call
        client = FakeHttpClient([token_response(str(expiry)), token_response(TOKEN_EXPIRY)])
        self.sign(client)
        with mock.patch.object(cde, 'time'):
            still_valid = cde.sign_planetary_computer_url(
                HREF, 'cop-dem-glo-30', http_client=client, token_cache=self.cache,
                now_fn=FakeClock(expiry - 121.0), sleep_fn=no_sleep)
        self.assertEqual(len(client.calls), 1)
        refreshed = cde.sign_planetary_computer_url(HREF, 'cop-dem-glo-30', http_client=client, token_cache=self.cache,
                                                    now_fn=FakeClock(expiry - 100.0), sleep_fn=no_sleep)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(still_valid, refreshed)

    def test_expires_at_the_boundary(self):
        expiry = 1_700_001_000.0
        client = FakeHttpClient([token_response(str(expiry)), token_response(str(expiry + 5000))])
        self.sign(client)
        cde.sign_planetary_computer_url(HREF, 'cop-dem-glo-30', http_client=client, token_cache=self.cache,
                                        now_fn=FakeClock(expiry - 120.0), sleep_fn=no_sleep)
        self.assertEqual(len(client.calls), 2, 'exactly 120 s left is inside the refresh window')

    def test_href_with_existing_query_uses_ampersand(self):
        client = FakeHttpClient([token_response()])
        self.assertEqual(self.sign(client, href=HREF + '?st=2026'), HREF + '?st=2026&' + TOKEN)
        # a fragment, when present, stays at the end
        self.assertEqual(self.sign(client, href=HREF + '?x=1#frag'), HREF + '?x=1&' + TOKEN + '#frag')

    def test_href_that_already_has_sig_is_returned_untouched(self):
        client = FakeHttpClient([])
        already = HREF + '?' + TOKEN
        self.assertEqual(self.sign(client, href=already), already)
        self.assertEqual(client.calls, [])

    def test_empty_token_means_public_container(self):
        client = FakeHttpClient([token_response(token='')])
        self.assertEqual(self.sign(client), HREF)
        self.assertTrue(self.cache.is_valid('cop-dem-glo-30'))

    def test_token_request_failure_raises_sas_sign_error_after_retries(self):
        client = FakeHttpClient([FakeResponse(500)] * 3)
        with self.assertRaises(cde.SasSignError) as caught:
            self.sign(client, max_retries=2)
        self.assertIn('HTTP 500', str(caught.exception))
        self.assertEqual(len(client.calls), 3)
        outcomes = (FakeResponse(200, {'expiry': '2030-01-01T00:00:00Z'}), FakeResponse(200, 'no json'),
                    token_response(expiry='not a date'), token_response(expiry=True), token_response(token=None),
                    OSError('down'))
        for outcome in outcomes:
            described = outcome._payload if isinstance(outcome, FakeResponse) else repr(outcome)
            with self.assertRaises(cde.SasSignError, msg=repr(described)):
                cde.sign_planetary_computer_url(HREF, 'cop-dem-glo-30', http_client=FakeHttpClient([outcome]),
                                                 token_cache=cde.SasTokenCache(), now_fn=FakeClock(),
                                                 sleep_fn=no_sleep, max_retries=0)
        with self.assertRaises(cde.SasSignError):
            cde.sign_planetary_computer_url(HREF, 'cop-dem-glo-30', http_client=FakeHttpClient([OSError('down')] * 3),
                                             token_cache=cde.SasTokenCache(), now_fn=FakeClock(), sleep_fn=no_sleep)

    def test_bad_arguments_raise_value_error(self):
        for href, collection in (('', 'cop-dem-glo-30'), ('https://blob/a.tif', ''), (None, 'cop-dem-glo-30')):
            with self.assertRaises(ValueError, msg=repr((href, collection))):
                cde.sign_planetary_computer_url(href, collection, http_client=FakeHttpClient([]),
                                                 token_cache=self.cache, sleep_fn=no_sleep)

    def test_custom_token_url_and_encoded_collection(self):
        client = FakeHttpClient([token_response()])
        cde.sign_planetary_computer_url(HREF, 'a b/c', token_url='https://host/token/{collection}',
                                        http_client=client, token_cache=self.cache, now_fn=FakeClock(), sleep_fn=no_sleep)
        self.assertEqual(client.calls[0]['url'], 'https://host/token/a%20b%2Fc')

    def test_sas_token_cache_api(self):
        cache = cde.SasTokenCache(lead_seconds=120, clock=FakeClock(1000.0))
        self.assertFalse(cache.is_valid('x'))
        cache.put('x', 'sig=1', 1100.0)  # only 100 s left
        self.assertFalse(cache.is_valid('x'))
        self.assertIsNone(cache.get('x'))
        cache.put('x', 'sig=2', 1300.0)
        self.assertEqual(cache.get('x'), 'sig=2')
        self.assertEqual(cache.snapshot(), {'x': {'expires_in_s': 300.0, 'age_s': 0.0}})
        cache.invalidate('x')
        self.assertIsNone(cache.get('x'))
        cache.put('y', 'sig=3', 1300.0)
        cache.invalidate()
        self.assertEqual(cache.snapshot(), {})
        with self.assertRaises(cde.SasSignError):
            cache.put('z', None, 1300.0)
        with self.assertRaises(cde.SasSignError):
            cache.put('z', 'sig=1', 'soon')
        with self.assertRaises(ValueError):
            cde.SasTokenCache(lead_seconds=-1)


# ==============================================================================================
# GDAL path handling and config scope (no GDAL needed)
# ==============================================================================================
class GdalPathAndConfigTests(unittest.TestCase):
    def test_to_vsicurl_prefixes_only_http_sources(self):
        self.assertEqual(cde.to_vsicurl('https://blob/a.tif?sig=1'), '/vsicurl/https://blob/a.tif?sig=1')
        self.assertEqual(cde.to_vsicurl('http://h/a.tif'), '/vsicurl/http://h/a.tif')
        self.assertEqual(cde.to_vsicurl('/vsicurl/https://h/a.tif'), '/vsicurl/https://h/a.tif')
        self.assertEqual(cde.to_vsicurl('s3://bucket/key.tif'), '/vsis3/bucket/key.tif')
        self.assertEqual(cde.to_vsicurl('/vsis3/bucket/key.tif'), '/vsis3/bucket/key.tif')
        self.assertEqual(cde.to_vsicurl('D:/data/dem.tif'), 'D:/data/dem.tif')
        self.assertEqual(cde.to_vsicurl(r'D:\data\dem.tif'), r'D:\data\dem.tif')
        self.assertEqual(cde.to_vsicurl('relative/dem.tif'), 'relative/dem.tif')

    def test_to_vsicurl_rejects_bad_sources(self):
        for bad in ('', '   ', None, 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                cde.to_vsicurl(bad)

    def test_cloud_config_contains_the_required_options(self):
        self.assertEqual(cde.GDAL_CLOUD_CONFIG, {
            'GDAL_DISABLE_READDIR_ON_OPEN': 'EMPTY_DIR',
            'CPL_VSIL_CURL_ALLOWED_EXTENSIONS': '.tif,.tiff,.vrt',
            'VSI_CACHE': 'TRUE',
            'GDAL_HTTP_MULTIRANGE': 'YES',
            'GDAL_HTTP_MERGE_CONSECUTIVE_RANGES': 'YES',
            'GDAL_HTTP_MAX_RETRY': '2',
        })

    def test_gdal_config_scope_sets_and_restores_even_on_error(self):
        class FakeGdal:
            def __init__(self):
                self.options = {'VSI_CACHE': 'FALSE', 'GDAL_HTTP_MAX_RETRY': '7'}

            def GetConfigOption(self, key, default=None):
                return self.options.get(key, default)

            def SetConfigOption(self, key, value):
                if value is None:
                    self.options.pop(key, None)
                else:
                    self.options[key] = value

        gdal = FakeGdal()
        before = dict(gdal.options)
        with self.assertRaises(RuntimeError):
            with cde.gdal_config_scope(gdal, dict(cde.GDAL_CLOUD_CONFIG, GDAL_HTTP_MAX_RETRY=2)) as seen:
                self.assertEqual(gdal.options['GDAL_DISABLE_READDIR_ON_OPEN'], 'EMPTY_DIR')
                self.assertEqual(gdal.options['GDAL_HTTP_MAX_RETRY'], '2')
                self.assertEqual(seen, {key: before.get(key) for key in cde.GDAL_CLOUD_CONFIG})
                raise RuntimeError('clip exploded')
        self.assertEqual(gdal.options, before)
        with cde.gdal_config_scope(gdal, {'GDAL_HTTP_MAX_RETRY': 2}):
            self.assertEqual(gdal.options['GDAL_HTTP_MAX_RETRY'], '2')
        self.assertEqual(gdal.options, before)

    def test_module_imports_without_gdal_or_requests(self):
        code = ("import sys; sys.path.insert(0, %r); import cloud_data_engine as c; "
                "assert not hasattr(c, 'gdal') and 'osgeo' not in sys.modules and 'requests' not in sys.modules; "
                "assert c.to_vsicurl('https://h/a.tif') == '/vsicurl/https://h/a.tif'" % str(ROOT / 'scripts'))
        completed = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_clip_reports_missing_gdal_clearly(self):
        real_import = __import__

        def no_gdal(name, *args, **kwargs):
            if name == 'osgeo' or name.startswith('osgeo.'):
                raise ImportError('No module named osgeo')
            return real_import(name, *args, **kwargs)

        with mock.patch('builtins.__import__', no_gdal):
            with self.assertRaises(cde.CogClipError) as caught:
                cde.clip_cog_to_geotiff(['https://h/a.tif'], BBOX, 'unused.tif')
        self.assertIn('osgeo.gdal', str(caught.exception))

    def test_clip_with_injected_gdal_module_skips_the_real_gdal_import(self):
        class DummyGdal:
            GA_ReadOnly = 0

            def __init__(self):
                self.options = {}

            def GetConfigOption(self, key, default=None):
                return self.options.get(key, default)

            def SetConfigOption(self, key, value):
                self.options[key] = value

            def PushErrorHandler(self, handler):
                pass

            def PopErrorHandler(self):
                pass

        real_import = __import__

        def no_osgeo(name, *args, **kwargs):
            if name == 'osgeo' or name.startswith('osgeo.'):
                raise ImportError('No module named osgeo')
            return real_import(name, *args, **kwargs)

        with mock.patch('builtins.__import__', no_osgeo):
            with self.assertRaises(cde.CogClipError) as caught:
                cde.clip_cog_to_geotiff(['https://h/a.tif'], BBOX, 'unused.tif', gdal_module=DummyGdal())
        message = str(caught.exception)
        self.assertIn('osgeo.osr', message, 'the failure comes from the source check, not _import_gdal')
        self.assertNotIn('osgeo.gdal', message)

    def test_error_messages_redact_credentials(self):
        client = FakeHttpClient([OSError('down'), OSError('down')])
        with self.assertRaises(cde.StacQueryError) as caught:
            cde.search_stac_items('c', BBOX, stac_url='https://h/stac?token=SECRET', http_client=client,
                                  max_retries=1, sleep_fn=no_sleep)
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertIn('https://h/stac', str(caught.exception))

    def test_clip_rejects_bad_arguments_before_gdal_is_used(self):
        class ExplodingGdal:
            def __getattr__(self, name):
                raise AssertionError('GDAL must not be touched for invalid arguments: ' + name)

        calls = [
            lambda: cde.clip_cog_to_geotiff([], BBOX, 'x.tif', gdal_module=ExplodingGdal()),
            lambda: cde.clip_cog_to_geotiff('https://h/a.tif', (108, 36, 107, 35), 'x.tif', gdal_module=ExplodingGdal()),
            lambda: cde.clip_cog_to_geotiff('https://h/a.tif', BBOX, 'x.tif', resolution_m=30, gdal_module=ExplodingGdal()),
            lambda: cde.clip_cog_to_geotiff('https://h/a.tif', BBOX, 'x.tif', target_crs='ESRI:102012', resolution_m=0,
                                            gdal_module=ExplodingGdal()),
            lambda: cde.clip_cog_to_geotiff('https://h/a.tif', BBOX, 'x.tif', resampling='spline', gdal_module=ExplodingGdal()),
            lambda: cde.clip_cog_to_geotiff('https://h/a.tif', BBOX, 'x.tif', extra_gdal_config=['X'],
                                          gdal_module=ExplodingGdal()),
        ]
        for call in calls:
            with self.assertRaises(ValueError, msg=repr(calls.index(call))):
                call()


# ==============================================================================================
# Engine: cache, contract, LRU, degradation (fake HTTP + fake clip)
# ==============================================================================================
class EngineCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))

    def test_cache_key_is_stable_readable_and_hashed(self):
        engine = cde.CloudDataEngine(self.tmp, validate_raster=False)
        key = engine.cache_key('dem', BBOX, year=2021, target_crs='WKID:102012', resolution_m=30)
        self.assertRegex(key, r'^dem_2021_30m_[0-9a-f]{12}$')
        self.assertEqual(key, engine.cache_key('DEM', (107.5000004, 35.6, 107.8, 35.9), year='2021',
                                               target_crs='ESRI:102012', resolution_m=30.0))
        self.assertNotEqual(key, engine.cache_key('dem', BBOX2, year=2021, target_crs='WKID:102012', resolution_m=30))
        self.assertNotEqual(key, engine.cache_key('dem', BBOX, year=2021, target_crs='WKID:102012', resolution_m=90))
        self.assertNotEqual(key, engine.cache_key('landcover', BBOX, year=2021, target_crs='WKID:102012', resolution_m=30))
        self.assertEqual(engine.cache_key('landcover', BBOX), engine.cache_key('landcover_esa', BBOX))
        self.assertRegex(engine.cache_key('landcover', BBOX), r'^landcover_na_[0-9a-f]{12}$')
        self.assertEqual(engine.cache_paths('k1'), (self.tmp / 'k1.tif', self.tmp / 'k1.meta.json'))
        with self.assertRaises(cde.InvalidBBoxError):
            engine.cache_key('dem', (0, 0, 0, 1))
        with self.assertRaises(ValueError):
            engine.cache_key('ndvi', BBOX)

    def test_miss_then_hit_with_zero_network_calls_and_redacted_meta(self):
        engine, client, clip = make_engine([search_response(feature('tile', HREF)), token_response()], self.tmp)
        first = engine.fetch('dem', BBOX, target_crs='WKID:102012', resolution_m=30)
        self.assertEqual(first['status'], 'cloud_fetched')
        self.assertEqual(sorted(first), sorted(cde.CloudDataEngine.FETCH_FIELDS))
        self.assertEqual(len(first), 11)
        self.assertEqual((first['dataset_kind'], first['collection']), ('dem', 'cop-dem-glo-30'))
        self.assertEqual(first['tile_count'], 1)
        self.assertEqual(first['size_bytes'], len(clip.content))
        self.assertGreaterEqual(first['elapsed_ms'], 0.0)
        self.assertIsNone(first['warning'])
        self.assertEqual(first['cache_key'], Path(first['path']).stem)
        self.assertEqual(Path(first['path']).parent, self.tmp)
        self.assertEqual(first['source_urls'], [HREF + '?st=2026-01-01'])
        self.assertNotIn('sig', first['source_urls'][0])
        self.assertEqual(first['source_urls'], [cde.redact_url(HREF + '?' + TOKEN)])
        self.assertIsNone(first['meta']['year'], 'cop-dem-glo-30 is static: no year filter by default')
        self.assertNotIn('datetime', client.calls[0]['json'])
        self.assertEqual(first['meta']['provider'], 'planetary_computer')
        self.assertEqual(first['meta']['target_crs'], 'ESRI:102012')
        # the clip got the signed URL (token present) and the collection resampling
        self.assertEqual(clip.calls[0]['urls'], [HREF + '?' + TOKEN])
        self.assertEqual(clip.calls[0]['resampling'], 'bilinear')
        self.assertEqual(clip.calls[0]['target_crs'], 'ESRI:102012')
        self.assertEqual(clip.calls[0]['resolution_m'], 30.0)
        self.assertEqual(clip.calls[0]['bbox'], BBOX)
        meta_text = (self.tmp / (first['cache_key'] + '.meta.json')).read_text(encoding='utf-8')
        self.assertNotIn('SECRET', meta_text)
        self.assertNotIn('sig=', meta_text)
        self.assertNotIn('se=', meta_text)
        self.assertNotIn('sp=', meta_text)
        self.assertEqual([c['method'] for c in client.calls], ['POST', 'GET'])

        second = engine.fetch('dem', BBOX, target_crs='WKID:102012', resolution_m=30)
        self.assertEqual(second['status'], 'cache_hit')
        self.assertEqual(second['path'], first['path'])
        self.assertEqual(second['cache_key'], first['cache_key'])
        self.assertEqual(second['source_urls'], first['source_urls'])
        self.assertEqual(second['tile_count'], 1)
        self.assertEqual(second['meta']['hits'], 1, 'a hit reports the counter it just persisted')
        self.assertEqual(len(client.calls), 2, 'cache hit must not touch the network')
        self.assertEqual(len(clip.calls), 1, 'cache hit must not clip again')
        self.assertEqual(read_meta(self.tmp / (first['cache_key'] + '.meta.json'))['hits'], 1)
        stats = engine.cache_stats()
        self.assertEqual((stats['file_count'], stats['total_bytes'], stats['hits'], stats['misses']),
                         (1, len(clip.content), 1, 1))
        self.assertEqual(stats['hit_rate'], 0.5)
        self.assertEqual(stats['max_cache_mb'], 1024.0)

    def test_force_refresh_refetches_and_replaces(self):
        outcomes = [search_response(feature('tile', HREF)), token_response()]
        engine, client, clip = make_engine(outcomes * 2, self.tmp)
        first = engine.fetch('dem', BBOX)
        clip.content = b'new-bytes-longer'
        again = engine.fetch('dem', BBOX, force_refresh=True)
        self.assertEqual(again['status'], 'cloud_fetched')
        self.assertEqual(len(clip.calls), 2)
        # the search runs again, the still-valid SAS token is reused
        self.assertEqual([c['method'] for c in client.calls], ['POST', 'GET', 'POST'])
        self.assertEqual(again['size_bytes'], len(clip.content))
        self.assertEqual(read_meta(self.tmp / (first['cache_key'] + '.meta.json'))['size_bytes'], len(clip.content))
        self.assertEqual(len(list(self.tmp.glob('*.tif'))), 1)
        self.assertEqual(engine.cache_stats()['hits'], 0)

    def test_zero_byte_and_unreadable_cache_entries_are_rebuilt(self):
        outcomes = [search_response(feature('tile', HREF)), token_response()]
        # one token request serves all four searches
        engine, client, clip = make_engine(outcomes + outcomes[:1] * 3, self.tmp)
        key = engine.fetch('dem', BBOX)['cache_key']
        tif, meta = engine.cache_paths(key)
        tif.write_bytes(b'')  # 0-byte cache file
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cloud_fetched')
        self.assertEqual(len(clip.calls), 2)
        meta.write_text('{not json', encoding='utf-8')  # unreadable sidecar
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cloud_fetched')
        self.assertEqual(len(clip.calls), 3)
        tif.write_bytes(b'truncated-longer-than-meta-says')
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cloud_fetched')
        self.assertEqual(len(clip.calls), 4)
        self.assertEqual(engine.cache_stats()['file_count'], 1)
        self.assertEqual(list(self.tmp.glob('*.tmp*')), [])

    @unittest.skipUnless(HAS_GDAL, 'osgeo.gdal is required to validate raster cache files')
    def test_non_raster_cache_file_is_rebuilt_when_validation_is_on(self):
        outcomes = [search_response(feature('tile', HREF)), token_response()]
        clip = RecordingClip(b'this is not a tiff at all')
        engine, client, _ = make_engine(outcomes * 2, self.tmp, clip=clip, validate_raster=True)
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cloud_fetched')
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cloud_fetched')
        self.assertEqual(len(clip.calls), 2)
        self.assertFalse(cde.raster_looks_valid(clip.calls[0]['output_path']))

    def test_prune_cache_evicts_least_recently_used_first(self):
        outcomes = [search_response(feature('t', HREF)), token_response()]
        engine, client, _ = make_engine(outcomes + outcomes[:1] * 2, self.tmp)
        keys = [engine.fetch('dem', bbox)['cache_key'] for bbox in (BBOX, BBOX2, BBOX3)]
        for index, key in enumerate(keys):
            meta = read_meta(self.tmp / (key + '.meta.json'))
            meta['last_access_epoch'] = 1000.0 * (index + 1)  # BBOX oldest, BBOX3 newest
            (self.tmp / (key + '.meta.json')).write_text(json.dumps(meta), encoding='utf-8')
        size = engine.cache_stats()['total_bytes'] // 3
        summary = engine.prune_cache(max_cache_mb=(2.5 * size) / MB)
        self.assertEqual(summary['removed'], [keys[0]])
        self.assertEqual(summary['removed_bytes'], size)
        self.assertFalse((self.tmp / (keys[0] + '.tif')).exists())
        self.assertFalse((self.tmp / (keys[0] + '.meta.json')).exists())
        self.assertTrue((self.tmp / (keys[2] + '.tif')).exists())
        self.assertEqual(engine.cache_stats()['file_count'], 2)
        # a cache hit makes an entry the most recently used one
        self.assertEqual(engine.fetch('dem', BBOX2)['status'], 'cache_hit')
        self.assertEqual(engine.prune_cache(max_cache_mb=(1.5 * size) / MB)['removed'], [keys[2]])
        # 3 searches + 1 token request (the token is re-used); pruning and hits add nothing
        self.assertEqual([c['method'] for c in client.calls], ['POST', 'GET', 'POST', 'POST'])

    def test_prune_removes_orphan_sidecars_and_orphans_only(self):
        write_entry(self.tmp, 'k1', 10, 1.0)
        (self.tmp / 'orphan.meta.json').write_text('{}', encoding='utf-8')
        engine, _, _ = make_engine([], self.tmp)
        summary = engine.prune_cache(max_cache_mb=1)
        self.assertEqual(summary['removed'], [])
        self.assertEqual(summary['orphan_sidecars'], 1)
        self.assertTrue((self.tmp / 'k1.tif').exists())
        self.assertFalse((self.tmp / 'orphan.meta.json').exists())
        with self.assertRaises(ValueError):
            engine.prune_cache(max_cache_mb=0)

    def test_year_defaults_and_validation(self):
        engine, client, _ = make_engine([search_response(feature('t', HREF)), token_response()], self.tmp)
        result = engine.fetch('dem', BBOX)
        self.assertIsNone(result['meta']['year'], 'static DEM: no year filter unless requested')
        self.assertNotIn('datetime', client.calls[0]['json'])
        self.assertEqual(result['cache_key'].split('_')[1], 'na')
        # an explicit year is passed through for the DEM even though it has no year table
        explicit_dir = self.tmp / 'explicit'
        explicit_dir.mkdir()
        explicit, explicit_client, _ = make_engine(
            [search_response(feature('t', HREF)), token_response()], explicit_dir)
        self.assertEqual(explicit.fetch('dem', BBOX, year=2020)['meta']['year'], 2020)
        self.assertEqual(explicit_client.calls[0]['json']['datetime'],
                         '2020-01-01T00:00:00Z/2020-12-31T23:59:59Z')
        for kind, year in (('landcover', 2019), ('landcover_esri', 2030)):
            with self.assertRaises(ValueError, msg=repr((kind, year))):
                engine.fetch(kind, BBOX, year=year)
        with self.assertRaises(ValueError):
            engine.fetch('ndvi', BBOX)
        self.assertEqual(len(client.calls), 2, 'invalid arguments must fail before any request')

    def test_prune_keeps_the_entry_just_written_even_over_budget(self):
        # Regression: a single fetch larger than the budget used to prune (delete) its own fresh file.
        big = RecordingClip(b'x' * (2 * MB))
        engine, client, clip = make_engine([search_response(feature('t', HREF)), token_response()], self.tmp,
                                           clip=big, max_cache_mb=1.0)
        write_entry(self.tmp, 'old_dem', 600 * 1024, access=1.0)  # an older entry that no longer fits
        result = engine.fetch('dem', BBOX)
        self.assertEqual(result['status'], 'cloud_fetched')
        self.assertTrue(Path(result['path']).is_file(), 'the fetched raster must survive its own prune')
        self.assertTrue((self.tmp / (result['cache_key'] + '.meta.json')).is_file())
        self.assertEqual(result['size_bytes'], 2 * MB)
        self.assertFalse((self.tmp / 'old_dem.tif').exists(), 'older entries are still evicted')
        self.assertEqual(engine.cache_stats()['file_count'], 1)
        self.assertEqual(engine.fetch('dem', BBOX)['status'], 'cache_hit', 'the file is usable afterwards')

    def test_prune_cache_protect_keys(self):
        write_entry(self.tmp, 'old', 10, access=1.0)
        write_entry(self.tmp, 'new', 10, access=2.0)
        engine, _, _ = make_engine([], self.tmp)
        summary = engine.prune_cache(max_cache_mb=1e-6, protect_keys=['old'])
        self.assertEqual(summary['removed'], ['new'])
        self.assertEqual(summary['protected'], ['old'])
        self.assertTrue((self.tmp / 'old.tif').exists())
        self.assertFalse((self.tmp / 'new.tif').exists())

    def test_constructor_validates_arguments(self):
        for kwargs in ({'max_cache_mb': 0}, {'fallback_paths': ['a.tif']}, {'clip_backend': 42},
                       {'extra_gdal_config': 'X=1'}):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                cde.CloudDataEngine(self.tmp, **kwargs)


class EngineRoutingAndFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))

    def test_primary_failure_routes_to_backup_source_without_signing(self):
        s3_href = 's3://cop-dem-glo-30m/Copernicus_DSM_COG_10_N35_00_E107_00_DEM_DEM.tif'
        outcomes = [OSError('primary down')] * 3 + [search_response(feature('es', s3_href))]
        engine, client, clip = make_engine(outcomes, self.tmp)
        result = engine.fetch('dem', BBOX)
        self.assertEqual(result['status'], 'cloud_fetched')
        self.assertEqual([c['url'] for c in client.calls], [PC_SEARCH] * 3 + [ES_SEARCH])
        self.assertTrue(all(c['method'] == 'POST' for c in client.calls), 'earth_search needs no SAS token')
        self.assertEqual(clip.calls[0]['urls'], [s3_href])
        self.assertEqual(clip.calls[0]['extra_gdal_config'], {'AWS_NO_SIGN_REQUEST': 'YES'})
        self.assertEqual(result['meta']['provider'], 'earth_search')
        self.assertEqual(result['source_urls'], [s3_href])

    def test_signing_failure_falls_back_to_backup_source(self):
        s3_href = 's3://cop-dem-glo-30m/a.tif'
        outcomes = [search_response(feature('pc', HREF)), FakeResponse(403)] + [search_response(feature('es', s3_href))]
        engine, client, clip = make_engine(outcomes, self.tmp)
        result = engine.fetch('dem', BBOX)
        self.assertEqual(result['meta']['provider'], 'earth_search')
        self.assertEqual(clip.calls[0]['urls'], [s3_href])

    def test_landcover_uses_map_asset_and_nearest_resampling(self):
        map_href = 'https://ai4edataeuwest.blob.core.windows.net/esa-worldcover/v200/2021/N33_00_Map.tif'
        outcomes = [search_response(feature('ESA_WorldCover_10m_2021_v200_N33_00', map_href, asset_key='map',
                                            start='2021-08-01T00:00:00Z')), token_response(token='')]
        engine, client, clip = make_engine(outcomes, self.tmp)
        result = engine.fetch('landcover_esa', BBOX)
        self.assertEqual((result['dataset_kind'], result['collection']), ('landcover', 'esa-worldcover'))
        self.assertEqual(client.calls[0]['json']['collections'], ['esa-worldcover'])
        self.assertEqual(client.calls[0]['json']['datetime'], '2021-01-01T00:00:00Z/2021-12-31T23:59:59Z')
        self.assertEqual(client.calls[1]['url'], 'https://planetarycomputer.microsoft.com/api/sas/v1/token/esa-worldcover')
        self.assertEqual(clip.calls[0]['resampling'], 'nearest')
        self.assertEqual(clip.calls[0]['urls'], [map_href])

    def test_cloud_failure_returns_fallback_local_file(self):
        (self.tmp / 'local').mkdir(exist_ok=True)
        local = self.tmp / 'local' / 'local_dem.tif'
        local.write_bytes(b'local-dem')
        for outcomes, error_name in (
                ([FakeResponse(503)] * 6, 'StacQueryError'),
                ([search_response(feature('t', HREF)), FakeResponse(403)] + [FakeResponse(503)] * 3, 'SasSignError'),
                ([search_response(feature('t', HREF)), token_response()], 'CogClipError')):
            engine, client, clip = make_engine(outcomes, self.tmp, fallback_paths={'dem': str(local)})
            if error_name == 'CogClipError':
                engine._clip = mock.Mock(side_effect=cde.CogClipError('gdal exploded'))
            result = engine.fetch('dem', BBOX)
            self.assertEqual(result['status'], 'fallback_local', error_name)
            self.assertEqual(result['path'], str(local))
            self.assertEqual(result['size_bytes'], len(b'local-dem'))
            self.assertIn(error_name, result['warning'])
            self.assertIsNone(result['source_urls'] or None, 'no source when falling back')
            self.assertEqual(result['tile_count'], 0)
            self.assertEqual(sorted(result), sorted(cde.CloudDataEngine.FETCH_FIELDS))
            self.assertEqual(engine.cache_stats()['file_count'], 0)
            self.assertFalse((self.tmp / (result['cache_key'] + '.tif')).exists())

    def test_missing_fallback_file_does_not_degrade(self):
        engine, _, _ = make_engine([FakeResponse(503)] * 6, self.tmp,
                                   fallback_paths={'dem': str(self.tmp / 'missing.tif')})
        with self.assertRaises(cde.StacQueryError):
            engine.fetch('dem', BBOX)

    def test_no_fallback_raises_the_original_error_subclass(self):
        for outcomes, expected in (([FakeResponse(404)] * 2, cde.StacQueryError),
                                   ([FakeResponse(429)] * 6, cde.StacQueryError),
                                   ([search_response(feature('t', HREF))] + [FakeResponse(500)] * 3 + [FakeResponse(503)] * 3,
                                    cde.SasSignError),
                                   ([OSError('offline')] * 6, cde.StacQueryError)):
            engine, _, _ = make_engine(outcomes, self.tmp)
            with self.assertRaises(expected):
                engine.fetch('dem', BBOX)

    def test_clip_failure_without_fallback_raises_cog_clip_error(self):
        engine, _, _ = make_engine([search_response(feature('t', HREF)), token_response()], self.tmp)
        engine._clip = mock.Mock(side_effect=cde.CogClipError('gdal exploded'))
        with self.assertRaisesRegex(cde.CogClipError, 'gdal exploded'):
            engine.fetch('dem', BBOX)

    def test_all_sources_failed_message_lists_every_provider(self):
        engine, _, _ = make_engine([FakeResponse(503)] * 6, self.tmp)
        with self.assertRaises(cde.StacQueryError) as caught:
            engine.fetch('dem', BBOX)
        message = str(caught.exception)
        self.assertIn('planetary_computer', message)
        self.assertIn('earth_search', message)

    def test_fallback_alias_lookup(self):
        (self.tmp / 'local').mkdir(exist_ok=True)
        local = self.tmp / 'local' / 'local_lc.tif'
        local.write_bytes(b'lc')
        engine, _, _ = make_engine([FakeResponse(503)] * 3, self.tmp, fallback_paths={'landcover': str(local)})
        # landcover has no backup source: three failed POSTs are the whole cloud chain
        self.assertEqual(engine.fetch('landcover_esa', BBOX)['status'], 'fallback_local')

    def test_engine_never_writes_credentials_from_fallback_warning(self):
        (self.tmp / 'local').mkdir(exist_ok=True)
        local = self.tmp / 'local' / 'local_dem.tif'
        local.write_bytes(b'x')
        outcomes = [search_response(feature('t', HREF))] + [FakeResponse(500)] * 3 + [FakeResponse(503)] * 3
        engine, _, _ = make_engine(outcomes, self.tmp, fallback_paths={'dem': str(local)})
        result = engine.fetch('dem', BBOX)
        self.assertNotIn(TOKEN, json.dumps(result))


# ==============================================================================================
# Command-line smoke tool (network replaced by fakes)
# ==============================================================================================
class SmokeCliTests(unittest.TestCase):
    def test_parse_bbox_and_fallback(self):
        self.assertEqual(smoke.parse_bbox('107.5,35.6,107.8,35.9'), (107.5, 35.6, 107.8, 35.9))
        for bad in ('107.5,35.6,107.8', 'a,b,c,d', '1,2,3,4,5'):
            with self.assertRaises(Exception, msg=bad):
                smoke.parse_bbox(bad)
        self.assertEqual(smoke.parse_fallback('dem=D:/d/dem.tif;landcover=D:/d/lc.tif'),
                         {'dem': 'D:/d/dem.tif', 'landcover': 'D:/d/lc.tif'})

    def test_main_prints_cold_and_warm_metrics(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        outcomes = [search_response(feature('t', HREF)), token_response()]
        client = FakeHttpClient(outcomes * 2)
        engine = cde.CloudDataEngine(tmp, http_client=client, clip_backend=RecordingClip(),
                                     token_cache=cde.SasTokenCache(), sleep_fn=no_sleep, backoff_base=0,
                                     validate_raster=False)

        class Factory:
            calls = 0

            def __new__(cls, cache_dir, **kwargs):
                cls.calls += 1
                return engine

        def run(argv):
            with mock.patch.object(smoke, 'CloudDataEngine', Factory), mock.patch('sys.stdout') as out:
                self.assertEqual(smoke.main(argv), 0)
            return ''.join(call.args[0] for call in out.write.call_args_list)

        argv = ['--dataset', 'dem', '--bbox', '107.5,35.6,107.8,35.9', '--cache-dir', str(tmp),
                '--target-crs', '102012']
        report = json.loads(run(argv + ['--json']))
        self.assertEqual(report['first_fetch']['status'], 'cloud_fetched')
        self.assertIsNone(report['first_fetch']['meta']['year'])
        self.assertEqual(report['second_fetch']['status'], 'cache_hit')
        self.assertEqual(report['request']['target_crs'], 'ESRI:102012')
        self.assertEqual(report['cache_stats']['hits'], 1)
        self.assertNotIn('SECRET', json.dumps(report))
        text = run(argv + ['--force-refresh'])
        self.assertIn('first fetch  : cloud_fetched', text)
        self.assertIn('second fetch : cache_hit', text)
        self.assertIn('speed-up', text)
        self.assertEqual(Factory.calls, 2)


# ==============================================================================================
# Real GDAL end to end: build tiled GeoTIFFs, clip / mosaic / reproject, stream over HTTP
# ==============================================================================================
@unittest.skipUnless(HAS_GDAL, 'osgeo.gdal is required for the end-to-end clipping tests')
class ClipRealGdalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.DontUseExceptions()  # explicit: failures come back as None, which the engine reports
        cls.tmp = Path(tempfile.mkdtemp())
        cls.tiles = [cls._make_tile(cls.tmp / 'N35_00_E107_00.tif', 107.0, 35.0),
                    cls._make_tile(cls.tmp / 'N35_00_E108_00.tif', 108.0, 35.0)]
        cls.server = None

    @classmethod
    def _make_tile(cls, path, lon0, lat0, pixels=200):
        """1 x 1 degree tiled DEFLATE GeoTIFF in EPSG:4326; value = 1000 + 100*lon + 10*lat."""
        driver = gdal.GetDriverByName('GTiff')
        dataset = driver.Create(str(path), pixels, pixels, 1, gdal.GDT_Float32,
                                options=['TILED=YES', 'BLOCKXSIZE=64', 'BLOCKYSIZE=64', 'COMPRESS=DEFLATE'])
        dataset.SetGeoTransform((lon0, 1.0 / pixels, 0.0, lat0 + 1.0, 0.0, -1.0 / pixels))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        dataset.SetProjection(srs.ExportToWkt())
        lons = lon0 + (np.arange(pixels) + 0.5) / pixels
        lats = lat0 + 1.0 - (np.arange(pixels) + 0.5) / pixels
        dataset.GetRasterBand(1).WriteArray(1000.0 + 100.0 * lons[None, :] + 10.0 * lats[:, None])
        dataset.FlushCache()
        return path

    @classmethod
    def tearDownClass(cls):
        if cls.server is not None and cls.server.thread.is_alive():
            cls.server.stop()
        __import__('shutil').rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.out = self.tmp / ('out_%s.tif' % self.id().rsplit('.', 1)[-1])
        self.config_before = {key: gdal.GetConfigOption(key) for key in cde.GDAL_CLOUD_CONFIG}

    def tearDown(self):
        after = {key: gdal.GetConfigOption(key) for key in cde.GDAL_CLOUD_CONFIG}
        self.assertEqual(after, self.config_before, 'GDAL global config must be restored')
        self.assertEqual([p.name for p in self.tmp.iterdir() if '.tmp.tif' in p.name], [], 'no temp file left')
        gdal.DontUseExceptions()

    @staticmethod
    def expected(lon, lat):
        return 1000.0 + 100.0 * lon + 10.0 * lat

    def _assert_matches_source(self, array, transform, to_lonlat):
        rows, cols = array.shape
        checked = 0
        for row, col in ((0, 0), (rows // 2, cols // 2), (rows - 1, cols - 1), (rows // 3, 2 * cols // 3)):
            lon, lat = to_lonlat(transform[0] + (col + 0.5) * transform[1], transform[3] + (row + 0.5) * transform[5])
            self.assertAlmostEqual(array[row, col], self.expected(lon, lat), delta=1.5, msg='pixel %s' % ((row, col),))
            checked += 1
        self.assertEqual(checked, 4)

    def test_clip_mosaics_two_local_tiles_in_4326(self):
        result = cde.clip_cog_to_geotiff(self.tiles, (107.5, 35.5, 108.5, 35.8), self.out, resampling='bilinear')
        self.assertTrue(self.out.is_file() and self.out.stat().st_size > 0)
        self.assertEqual(result['size_bytes'], self.out.stat().st_size)
        self.assertEqual((result['width'], result['height'], result['tile_count']), (200, 60, 2))
        dataset = gdal.Open(str(self.out))
        try:
            self.assertEqual((dataset.RasterXSize, dataset.RasterYSize), (200, 60))
            transform = dataset.GetGeoTransform()
            self.assertAlmostEqual(transform[0], 107.5)
            self.assertAlmostEqual(transform[3], 35.8)
            self.assertTrue(_same_crs(dataset, 'EPSG:4326'), 'output stays in EPSG:4326')
            self.assertEqual(dataset.GetMetadataItem('COMPRESSION', 'IMAGE_STRUCTURE'), 'DEFLATE')
            self.assertEqual(list(dataset.GetRasterBand(1).GetBlockSize()), [256, 256], 'output must be tiled')
            srs = dataset.GetSpatialRef()
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            to_lonlat = lambda x, y: (x, y)  # noqa: E731
            self._assert_matches_source(dataset.ReadAsArray(), transform, to_lonlat)
        finally:
            dataset = None

    def test_clip_reprojects_to_wkid_102012_at_500m(self):
        result = cde.clip_cog_to_geotiff(self.tiles, (107.5, 35.5, 108.5, 35.8), self.out,
                                         target_crs='WKID:102012', resolution_m=500, resampling='bilinear')
        self.assertEqual(result['target_crs'], 'ESRI:102012')
        self.assertEqual(result['resample_alg'], 'bilinear')
        dataset = gdal.Open(str(self.out))
        try:
            transform = dataset.GetGeoTransform()
            self.assertEqual((transform[1], transform[5]), (500.0, -500.0))
            self.assertEqual((transform[0] % 500.0, abs(transform[3]) % 500.0), (0.0, 0.0), 'pixels are aligned')
            srs = dataset.GetSpatialRef()
            self.assertTrue(_same_crs(dataset, 'ESRI:102012'),
                            'output CRS must be Asia Lambert Conformal Conic (WKID 102012)')
            self.assertEqual(srs.GetName(), 'Asia_Lambert_Conformal_Conic')
            # the registry PROJ4 constant drives the projection when given explicitly
            proj4_path = self.tmp / 'out_proj4.tif'
            cde.clip_cog_to_geotiff(self.tiles, (107.5, 35.5, 108.5, 35.8), proj4_path,
                                    target_crs=cde.ASIA_LCC_WKT_OR_PROJ, resolution_m=500)
            proj4_dataset = gdal.Open(str(proj4_path))
            try:
                self.assertAlmostEqual(proj4_dataset.GetGeoTransform()[1], 500.0)
                self.assertAlmostEqual(proj4_dataset.GetSpatialRef().GetProjParm('central_meridian'), 95.0)
                self.assertAlmostEqual(proj4_dataset.GetSpatialRef().GetProjParm('standard_parallel_1'), 15.0)
            finally:
                proj4_dataset = None
            wgs84 = osr.SpatialReference()
            wgs84.ImportFromEPSG(4326)
            wgs84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            transformation = osr.CoordinateTransformation(srs, wgs84)

            def to_lonlat(x, y):
                lon, lat, _ = transformation.TransformPoint(x, y)
                return lon, lat

            self._assert_matches_source(dataset.ReadAsArray(), transform, to_lonlat)
        finally:
            dataset = None

    def test_clip_streams_http_cog_through_vsicurl_with_range_requests(self):
        cls = type(self)
        cls.server = _RangeServer(self.tmp)
        cls.server.start()
        urls = ['http://127.0.0.1:%d/%s' % (cls.server.port, tile.name) for tile in self.tiles]
        result = cde.clip_cog_to_geotiff(urls, (107.5, 35.5, 108.5, 35.8), self.out)
        self.assertEqual((result['width'], result['height'], result['tile_count']), (200, 60, 2))
        remote = gdal.Open(str(self.out))
        local = cde.clip_cog_to_geotiff([str(tile) for tile in self.tiles], (107.5, 35.5, 108.5, 35.8),
                                        self.tmp / 'out_local_reference.tif')
        reference = gdal.Open(local['path'])
        try:
            np.testing.assert_array_equal(remote.ReadAsArray(), reference.ReadAsArray())
        finally:
            remote = None
            reference = None
        cls.server.stop()
        self.assertGreaterEqual(len(cls.server.requests), 1, 'GDAL must have requested the tiles')
        self.assertTrue(any('bytes=' in (request['range'] or '') for request in cls.server.requests),
                        'GDAL must issue HTTP Range requests (streaming), got %s' % cls.server.requests[:3])
        self.assertTrue(all('N35_00_E10' in request['path'] for request in cls.server.requests),
                        'only the two requested tiles are read: %s' % [r['path'] for r in cls.server.requests])

    def test_clip_failure_leaves_no_output(self):
        with self.assertRaises(cde.CogClipError):
            cde.clip_cog_to_geotiff(self.tiles, (10.0, 10.0, 10.5, 10.5), self.out)  # outside the tiles
        self.assertFalse(self.out.exists())
        with self.assertRaises(cde.CogClipError):
            cde.clip_cog_to_geotiff([str(self.tmp / 'missing_tile.tif')], (107.5, 35.5, 108.5, 35.8), self.out)
        self.assertFalse(self.out.exists())

    def test_clip_works_with_gdal_exceptions_enabled(self):
        gdal.UseExceptions()
        result = cde.clip_cog_to_geotiff(self.tiles[:1], (107.2, 35.2, 107.4, 35.4), self.out)
        self.assertEqual((result['width'], result['height']), (40, 40))
        with self.assertRaises(cde.CogClipError):
            cde.clip_cog_to_geotiff(self.tiles[:1], (10.0, 10.0, 10.5, 10.5), self.out)

    def test_nearest_resampling_keeps_classes_and_path_objects(self):
        result = cde.clip_cog_to_geotiff([Path(self.tiles[0])], (107.2, 35.2, 107.4, 35.4), self.out, resampling='nearest')
        self.assertEqual(result['resample_alg'], 'near')
        self.assertEqual(result['tile_count'], 1)
        with self.assertRaises(ValueError):
            cde.clip_cog_to_geotiff(self.tiles, (107.5, 35.5, 108.5, 35.8), self.out, target_crs='4326', resolution_m=-5)

    def test_no_forbidden_dependencies_in_new_files(self):
        pattern = re.compile(r'^\s*(import|from)\s+(rasterio|pystac_client|shapely|pyproj)\b', re.M)
        for name in ('src/geocarto_pro/cloud_data_engine.py',
                     'src/geocarto_pro/smoke_cloud_cog.py', 'tests/test_cloud_cog.py'):
            text = (ROOT / name).read_text(encoding='utf-8')
            self.assertIsNone(pattern.search(text), name)
            self.assertNotRegex(text, r'\b(rasterio|pystac_client|shapely|pyproj)[ \t]*\.[ \t]*\w', name)

    def test_china_zero_vpn_three_tier_routing_and_gdal_helpers(self):
        # 1. L1 local_data_root offline routing + discovery
        data_root = self.tmp / 'local_pack'
        data_root.mkdir()
        dem_copy = data_root / 'china_dem_30m.tif'
        shutil.copy2(self.tiles[0], dem_copy)
        discovered = cde.discover_local_data_sources(data_root)
        self.assertEqual(discovered['counts']['dem'], 1)

        engine_l1 = cde.CloudDataEngine(self.tmp / 'cache_l1', local_data_root=data_root)
        res_l1 = engine_l1.fetch('dem', (107.2, 35.2, 107.4, 35.4))
        self.assertEqual(res_l1['status'], 'cloud_fetched')
        self.assertEqual(res_l1['meta']['provider'], 'local_data_root')
        self.assertTrue(Path(res_l1['path']).is_file())

        # 2. L2 domestic/custom COG catalog routing (via local HTTP Range server)
        cls = type(self)
        cls.server = _RangeServer(self.tmp)
        cls.server.start()
        try:
            url = 'http://127.0.0.1:%d/%s' % (cls.server.port, self.tiles[0].name)
            cat_file = self.tmp / 'domestic_cog.json'
            cat_file.write_text(json.dumps({'dem': url}), encoding='utf-8')
            engine_l2 = cde.CloudDataEngine(self.tmp / 'cache_l2', custom_cog_catalog=cat_file)
            res_l2 = engine_l2.fetch('dem', (107.2, 35.2, 107.4, 35.4))
            self.assertEqual(res_l2['meta']['provider'], 'custom_cog')
            self.assertTrue(Path(res_l2['path']).is_file())
        finally:
            cls.server.stop()

        # 3. convert_to_cog & build_local_hillshade pure GDAL helpers
        cog = cde.convert_to_cog(self.tiles[0], self.tmp / 'converted_cog.tif')
        self.assertEqual(cog['format'], 'COG')
        self.assertGreater(cog['size_bytes'], 0)

        hs = cde.build_local_hillshade(self.tiles[0], self.tmp / 'offline_hillshade.tif')
        self.assertGreater(hs['size_bytes'], 0)
        self.assertEqual((hs['width'], hs['height']), (200, 200))


class _RangeServer:
    """Local HTTP server with single and multipart Range support, recording what GDAL requested."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def _serve(self, head=False):
            server = self.server
            path = server.root / urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).lstrip('/')
            range_header = self.headers.get('Range')
            server.requests.append({'path': self.path, 'range': range_header})
            if not path.is_file():
                self._respond(404, b'', 'text/plain', head)
                return
            data = path.read_bytes()
            spans = []
            if range_header and range_header.startswith('bytes='):
                for part in range_header[6:].split(','):
                    first, _, last = part.strip().partition('-')
                    spans.append((int(first), int(last) if last else len(data) - 1))
            if not spans:
                self._respond(200, data, 'application/octet-stream', head)
            elif len(spans) == 1:
                first, last = spans[0]
                self._respond(206, data[first:last + 1], 'application/octet-stream', head,
                              {'Content-Range': 'bytes %d-%d/%d' % (first, last, len(data))})
            else:
                boundary = 'clouddataenginetest'
                chunks = []
                for first, last in spans:
                    chunks.append(('--%s\r\nContent-Type: application/octet-stream\r\n'
                                   'Content-Range: bytes %d-%d/%d\r\n\r\n' % (boundary, first, last, len(data))).encode())
                    chunks.append(data[first:last + 1])
                    chunks.append(b'\r\n')
                chunks.append(('--%s--\r\n' % boundary).encode())
                self._respond(206, b''.join(chunks), 'multipart/byteranges; boundary=%s' % boundary, head)

        def _respond(self, status, body, content_type, head=False, extra=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Accept-Ranges', 'bytes')
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def do_GET(self):
            self._serve()

        def do_HEAD(self):
            self._serve(head=True)

        def log_message(self, *args):
            pass

    def __init__(self, root):
        self.root = Path(root)
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), self.Handler)
        self.server.root = self.root
        self.server.requests = []
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def requests(self):
        return self.server.requests

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
