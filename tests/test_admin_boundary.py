"""Offline unit tests for the VPN-free administrative boundary engine (T17).

Every network call is replaced by an injected fetcher; no test touches the real DataV endpoint.
GDAL-only cases (Shapefile / GeoPackage / projected outputs) are skipped when ``osgeo`` is absent,
mirroring ``tests/test_cloud_cog.py``; all resolution, cache and WGS84 GeoJSON cases run anywhere.
"""

import ast
import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import admin_boundary_engine as ab

try:  # optional: ArcGIS Pro Python ships GDAL, plain CI Python does not
    from osgeo import ogr, osr
    HAS_GDAL = True
except ImportError:  # pragma: no cover - exercised on GDAL-less CI runners
    ogr = osr = None
    HAS_GDAL = False

HANGZHOU_URL = 'https://geo.datav.aliyun.com/areas_v3/bound/330100_full.json'
HANGZHOU_URL_PLAIN = 'https://geo.datav.aliyun.com/areas_v3/bound/330100.json'


# ----------------------------------------------------------------------------------------------
# Fixtures and fakes
# ----------------------------------------------------------------------------------------------
def _feature(adcode, name, level, minx, miny, maxx, maxy, parent=None):
    properties = {
        'adcode': adcode,
        'name': name,
        'level': level,
        'center': [round((minx + maxx) / 2.0, 6), round((miny + maxy) / 2.0, 6)],
        'childrenNum': 0,
    }
    if parent is not None:
        properties['parent'] = {'adcode': parent}
    return {
        'type': 'Feature',
        'properties': properties,
        'geometry': {
            'type': 'Polygon',
            'coordinates': [[
                [minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny],
            ]],
        },
    }


def hangzhou_full():
    """Hangzhou city plus two districts: bbox 118.3/29.1/120.8/30.6."""
    return {
        'type': 'FeatureCollection',
        'features': [
            _feature(330100, '杭州市', 'city', 118.3, 29.1, 120.8, 30.6),
            _feature(330105, '拱墅区', 'district', 120.1, 30.2, 120.35, 30.45, parent=330100),
            _feature(330106, '西湖区', 'district', 119.9, 30.0, 120.2, 30.2, parent=330100),
        ],
    }


def gansu_single():
    return {
        'type': 'FeatureCollection',
        'features': [_feature(620000, '甘肃省', 'province', 92.3, 32.6, 108.7, 42.8)],
    }


class FakeFetcher:
    """URL-routed fetcher that records calls and can raise or return a sequence."""

    def __init__(self, routes=None, sequence=None):
        self.routes = dict(routes or {})
        self.sequence = list(sequence or [])
        self.calls = []
        self.timeouts = []

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        self.timeouts.append(timeout)
        if self.sequence:
            value = self.sequence.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError('unexpected URL %s' % url)


def _write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path


class AdminBoundaryTestCase(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.tmp = Path(self._temporary.name)
        self.cache = self.tmp / 'cache'


# ----------------------------------------------------------------------------------------------
# Static registry and query resolution
# ----------------------------------------------------------------------------------------------
class RegionResolutionTests(AdminBoundaryTestCase):
    def test_static_registry_covers_34_province_level_units(self):
        provinces = [code for code in ab.ADCODE_NAMES if code.endswith('0000')]
        self.assertEqual(len(provinces), 34)
        self.assertEqual(ab.ADCODE_NAMES['620000'], '甘肃省')
        self.assertEqual(ab.ADCODE_NAMES['330100'], '杭州市')
        self.assertEqual(ab.ADCODE_NAMES['440100'], '广州市')
        self.assertEqual(ab.ADCODE_NAMES['620100'], '兰州市')

    def test_normalize_region_name_strips_generic_suffixes(self):
        self.assertEqual(ab.normalize_region_name(' 甘肃省 '), '甘肃')
        self.assertEqual(ab.normalize_region_name('广西壮族自治区'), '广西')
        self.assertEqual(ab.normalize_region_name('内蒙古自治区'), '内蒙古')
        self.assertEqual(ab.normalize_region_name('香港特别行政区'), '香港')

    def test_resolve_region_accepts_names_short_forms_and_adcodes(self):
        for query in ('甘肃', '甘肃省', '620000', 620000, ' 620000 '):
            resolved = ab.resolve_region(query, cache_dir=str(self.cache))
            self.assertEqual(resolved['adcode'], 620000, query)
            self.assertEqual(resolved['name'], '甘肃省')
            self.assertEqual(resolved['level'], 'province')

        self.assertEqual(ab.resolve_region('杭州', cache_dir=self.cache)['adcode'], 330100)
        self.assertEqual(ab.resolve_region('杭州市', cache_dir=self.cache)['adcode'], 330100)
        self.assertEqual(ab.resolve_region('广东省', cache_dir=self.cache)['adcode'], 440000)

    def test_resolve_region_infers_levels_for_arbitrary_adcodes(self):
        self.assertEqual(ab.resolve_region('330106', cache_dir=self.cache)['level'], 'district')
        self.assertEqual(ab.resolve_region('330100', cache_dir=self.cache)['level'], 'city')
        self.assertEqual(ab.resolve_region('330000', cache_dir=self.cache)['level'], 'province')
        self.assertIsNone(ab.resolve_region('330106', cache_dir=self.cache)['name'])

    def test_resolve_region_rejects_bad_input(self):
        with self.assertRaises(ab.AdminBoundaryError):
            ab.resolve_region('', cache_dir=self.cache)
        with self.assertRaises(ab.AdminBoundaryError):
            ab.resolve_region(None, cache_dir=self.cache)
        with self.assertRaises(ab.AdminBoundaryError):
            ab.resolve_region('33010', cache_dir=self.cache)
        with self.assertRaises(ab.AdminBoundaryError):
            ab.resolve_region(True, cache_dir=self.cache)
        with self.assertRaises(ab.AdminBoundaryError):
            ab.resolve_region('火星省', cache_dir=self.cache)

    def test_unknown_district_error_explains_the_full_fetch_hint(self):
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.resolve_region('西湖区', cache_dir=self.cache)
        self.assertIn('include_sub_districts=True', str(caught.exception))

    def test_district_name_resolves_after_parent_full_fetch(self):
        fetcher = FakeFetcher({HANGZHOU_URL: hangzhou_full()})
        ab.fetch_admin_boundary('杭州', include_sub_districts=True, cache_dir=self.cache,
                                fetcher=fetcher)
        resolved = ab.resolve_region('西湖区', cache_dir=self.cache)
        self.assertEqual(resolved['adcode'], 330106)
        self.assertEqual(resolved['name'], '西湖区')
        self.assertEqual(resolved['matched_by'], 'name')
        self.assertEqual(ab.resolve_region('330106', cache_dir=self.cache)['matched_by'],
                         'cache_index')

    def test_compound_name_prefers_the_longest_match(self):
        fetcher = FakeFetcher({HANGZHOU_URL: hangzhou_full()})
        ab.fetch_admin_boundary('330100', include_sub_districts=True, cache_dir=self.cache,
                                fetcher=fetcher)
        resolved = ab.resolve_region('杭州市西湖区', cache_dir=self.cache)
        self.assertEqual(resolved['adcode'], 330106)


# ----------------------------------------------------------------------------------------------
# Priority chain: remote fetch -> cache hit -> explicit local file
# ----------------------------------------------------------------------------------------------
class FetchPriorityTests(AdminBoundaryTestCase):
    def test_remote_fetch_writes_cache_meta_and_name_index(self):
        fetcher = FakeFetcher({HANGZHOU_URL: hangzhou_full()})
        result = ab.fetch_admin_boundary('杭州', include_sub_districts=True,
                                         cache_dir=self.cache, fetcher=fetcher)

        self.assertEqual(result['status'], 'remote_fetched')
        self.assertEqual(result['source'], HANGZHOU_URL)
        self.assertEqual(result['adcode'], 330100)
        self.assertEqual(result['name'], '杭州市')
        self.assertEqual(result['level'], 'city')
        self.assertTrue(result['ok'])
        self.assertEqual(result['feature_count'], 3)
        self.assertEqual(result['bbox_wgs84'], [118.3, 29.1, 120.8, 30.6])
        self.assertEqual(fetcher.calls, [HANGZHOU_URL])

        cache_file = self.cache / '330100_full.json'
        self.assertTrue(cache_file.is_file())
        self.assertEqual(json.loads(cache_file.read_text(encoding='utf-8')), hangzhou_full())

        meta = json.loads((self.cache / '330100_full.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['adcode'], 330100)
        self.assertEqual(meta['feature_count'], 3)
        self.assertEqual(meta['source_url'], HANGZHOU_URL)
        self.assertEqual(meta['bbox_wgs84'], [118.3, 29.1, 120.8, 30.6])
        self.assertEqual(len(meta['sha256']), 64)
        self.assertEqual(meta['crs'], 'EPSG:4326')

        index = json.loads((self.cache / '_name_index.json').read_text(encoding='utf-8'))
        self.assertEqual(index['西湖区'], 330106)
        self.assertNotIn('杭州市', index)  # already in the static table

    def test_cache_hit_never_calls_the_network(self):
        ab.fetch_admin_boundary('杭州', include_sub_districts=True, cache_dir=self.cache,
                                fetcher=FakeFetcher({HANGZHOU_URL: hangzhou_full()}))
        offline = FakeFetcher({HANGZHOU_URL: AssertionError('network must not be used')})
        result = ab.fetch_admin_boundary('330100', include_sub_districts=True,
                                         cache_dir=self.cache, fetcher=offline)
        self.assertEqual(result['status'], 'cache_hit')
        self.assertEqual(offline.calls, [])
        self.assertEqual(result['name'], '杭州市')

    def test_cache_filename_tracks_include_sub_districts(self):
        plain = FakeFetcher({'bound/620000.json': gansu_single()})
        ab.fetch_admin_boundary('甘肃', cache_dir=self.cache, fetcher=plain)
        self.assertTrue((self.cache / '620000.json').is_file())
        self.assertFalse((self.cache / '620000_full.json').exists())

        full = FakeFetcher({'620000_full.json': gansu_single()})
        ab.fetch_admin_boundary('甘肃', include_sub_districts=True, cache_dir=self.cache,
                                fetcher=full)
        self.assertTrue((self.cache / '620000_full.json').is_file())
        self.assertIn('620000_full.json', full.calls[0])

    def test_corrupted_cache_is_overwritten_by_a_fresh_download(self):
        cache_file = self.cache / '330100.json'
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text('{not json', encoding='utf-8')
        result = ab.fetch_admin_boundary('330100', cache_dir=self.cache,
                                         fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
        self.assertEqual(result['status'], 'remote_fetched')
        self.assertEqual(json.loads(cache_file.read_text(encoding='utf-8')), hangzhou_full())

    def test_explicit_local_geojson_bypasses_cache_and_network(self):
        local = _write_json(self.tmp / 'study.geojson', {
            'type': 'FeatureCollection',
            'features': [_feature(330100, '我的研究区', 'city', 119.0, 29.5, 120.0, 30.5)],
        })
        explosive = FakeFetcher({'geo.datav.aliyun.com': AssertionError('network must not be used')})
        result = ab.fetch_admin_boundary('杭州市', local_path=local, cache_dir=self.cache,
                                         fetcher=explosive)

        self.assertEqual(result['status'], 'local_explicit')
        self.assertEqual(result['source'], str(local))
        self.assertEqual(result['name'], '我的研究区')
        self.assertEqual(result['adcode'], 330100)
        self.assertEqual(result['bbox_wgs84'], [119.0, 29.5, 120.0, 30.5])
        self.assertEqual(result['output_path'], str(local))
        self.assertEqual(result['geojson_path'], str(local))
        self.assertEqual(explosive.calls, [])
        self.assertFalse(self.cache.exists())

    def test_local_file_without_query_derives_identity_from_filename(self):
        local = _write_json(self.tmp / 'study_330106.geojson', {
            'type': 'FeatureCollection',
            'features': [_feature(None, '自定义边界', 'district', 120.0, 30.0, 120.1, 30.1)],
        })
        # Strip the adcode-less properties entirely to prove the filename fallback.
        payload = json.loads(local.read_text(encoding='utf-8'))
        payload['features'][0]['properties'] = {'name': '自定义边界'}
        _write_json(local, payload)

        result = ab.fetch_admin_boundary(None, local_path=local, cache_dir=self.cache)
        self.assertEqual(result['adcode'], 330106)
        self.assertEqual(result['name'], '自定义边界')
        self.assertEqual(result['level'], 'district')

    def test_local_missing_or_unsupported_path_raises(self):
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.fetch_admin_boundary('杭州', local_path=self.tmp / 'nope.geojson',
                                    cache_dir=self.cache)
        self.assertIn('does not exist', str(caught.exception))

        text = self.tmp / 'study.txt'
        text.write_text('x', encoding='utf-8')
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.fetch_admin_boundary('杭州', local_path=text, cache_dir=self.cache)
        self.assertIn('unsupported local boundary', str(caught.exception))

    def test_bare_feature_file_is_wrapped(self):
        local = _write_json(self.tmp / 'one.geojson',
                            _feature(620100, '兰州市', 'city', 102.5, 35.5, 104.5, 37.0))
        result = ab.fetch_admin_boundary('兰州市', local_path=local, cache_dir=self.cache)
        self.assertEqual(result['feature_count'], 1)
        self.assertEqual(result['name'], '兰州市')
        self.assertEqual(result['adcode'], 620100)

    def test_output_path_must_differ_from_local_input(self):
        local = _write_json(self.tmp / 'study.geojson', hangzhou_full())
        with self.assertRaises(ab.AdminBoundaryError):
            ab.fetch_admin_boundary('杭州', local_path=local, output_path=local,
                                    cache_dir=self.cache)


# ----------------------------------------------------------------------------------------------
# HTTP behaviour
# ----------------------------------------------------------------------------------------------
class HttpBehaviourTests(AdminBoundaryTestCase):
    def test_transient_failures_are_retried(self):
        fetcher = FakeFetcher(sequence=[RuntimeError('boom'), RuntimeError('boom'), hangzhou_full()])
        result = ab.fetch_admin_boundary('330100', cache_dir=self.cache, fetcher=fetcher,
                                         max_retries=2, sleep_fn=lambda seconds: None)
        self.assertEqual(result['status'], 'remote_fetched')
        self.assertEqual(len(fetcher.calls), 3)

    def test_permanent_failure_reports_attempt_count(self):
        fetcher = FakeFetcher(sequence=[RuntimeError('boom')] * 3)
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.fetch_admin_boundary('330100', cache_dir=self.cache, fetcher=fetcher,
                                    max_retries=2, sleep_fn=lambda seconds: None)
        self.assertIn('after 3 attempt(s)', str(caught.exception))
        self.assertEqual(len(fetcher.calls), 3)
        self.assertFalse((self.cache / '330100.json').exists())

    def test_fetcher_receives_the_configured_timeout(self):
        fetcher = FakeFetcher({HANGZHOU_URL: hangzhou_full()})
        ab.fetch_admin_boundary('杭州', include_sub_districts=True, cache_dir=self.cache,
                                fetcher=fetcher, timeout=7.5)
        self.assertEqual(fetcher.timeouts, [7.5])

    def test_bad_payloads_are_rejected(self):
        fetcher = FakeFetcher({HANGZHOU_URL_PLAIN: {'type': 'Feature', 'properties': {}}})
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.fetch_admin_boundary('330100', cache_dir=self.cache, fetcher=fetcher)
        self.assertIn('FeatureCollection', str(caught.exception))

    def test_negative_max_retries_is_rejected(self):
        with self.assertRaises(ab.AdminBoundaryError):
            ab.fetch_admin_boundary('330100', cache_dir=self.cache, max_retries=-1)

    def test_default_fetcher_parses_text_and_bytes(self):
        fetcher = FakeFetcher({HANGZHOU_URL: json.dumps(hangzhou_full(), ensure_ascii=False)})
        result = ab.fetch_admin_boundary('杭州', include_sub_districts=True,
                                         cache_dir=self.cache, fetcher=fetcher)
        self.assertEqual(result['feature_count'], 3)

        fetcher_bytes = FakeFetcher({HANGZHOU_URL: json.dumps(hangzhou_full()).encode('utf-8')})
        result = ab.fetch_admin_boundary('杭州', include_sub_districts=True,
                                         cache_dir=self.cache / 'bytes', fetcher=fetcher_bytes)
        self.assertEqual(result['status'], 'remote_fetched')


# ----------------------------------------------------------------------------------------------
# Result contract, sub districts and output selection
# ----------------------------------------------------------------------------------------------
class OutputContractTests(AdminBoundaryTestCase):
    def test_geojson_result_is_json_serializable_and_complete(self):
        result = ab.fetch_admin_boundary('杭州', include_sub_districts=True,
                                         cache_dir=self.cache,
                                         fetcher=FakeFetcher({HANGZHOU_URL: hangzhou_full()}))
        required = ('ok', 'status', 'source', 'adcode', 'name', 'level',
                    'include_sub_districts', 'feature_count', 'bbox_wgs84', 'crs',
                    'output_format', 'geojson_path', 'output_path', 'sub_districts')
        for key in required:
            self.assertIn(key, result)
        self.assertIsInstance(json.dumps(result), str)
        self.assertEqual(result['crs'], 'EPSG:4326')
        self.assertEqual(result['output_format'], 'geojson')

    def test_sub_districts_are_sorted_and_exclude_the_parent(self):
        result = ab.fetch_admin_boundary('330100', include_sub_districts=True,
                                         cache_dir=self.cache,
                                         fetcher=FakeFetcher({HANGZHOU_URL: hangzhou_full()}))
        self.assertEqual(result['sub_districts'], [
            {'name': '拱墅区', 'adcode': 330105, 'level': 'district'},
            {'name': '西湖区', 'adcode': 330106, 'level': 'district'},
        ])

    def test_sub_districts_are_empty_when_flag_is_false(self):
        result = ab.fetch_admin_boundary('330100', cache_dir=self.cache,
                                         fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
        self.assertEqual(result['sub_districts'], [])
        self.assertFalse(result['include_sub_districts'])

    def test_explicit_output_path_and_directory(self):
        file_target = self.tmp / 'nested' / 'hangzhou.geojson'
        result = ab.fetch_admin_boundary('杭州', cache_dir=self.cache,
                                         output_path=file_target,
                                         fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
        self.assertEqual(Path(result['output_path']), file_target)
        self.assertTrue(file_target.is_file())
        self.assertEqual(result['geojson_path'], str(self.cache / '330100.json'))
        self.assertNotEqual(Path(result['geojson_path']), file_target)

        directory = self.tmp / 'outdir'
        directory.mkdir()
        second = ab.fetch_admin_boundary('杭州', cache_dir=self.cache / 'second',
                                         output_path=directory,
                                         fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
        self.assertEqual(Path(second['output_path']), directory / '330100.geojson')
        self.assertTrue((directory / '330100.geojson').is_file())

    def test_output_path_suffix_must_match_the_format(self):
        with self.assertRaises(ab.AdminBoundaryError):
            ab.fetch_admin_boundary('杭州', cache_dir=self.cache, output_format='shapefile',
                                    output_path=self.tmp / 'x.geojson',
                                    fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))

    def test_output_format_aliases(self):
        self.assertEqual(ab.normalize_output_format('shp'), 'shapefile')
        self.assertEqual(ab.normalize_output_format('GeoJSON'), 'geojson')
        self.assertEqual(ab.normalize_output_format('GeoPackage'), 'gpkg')
        with self.assertRaises(ab.AdminBoundaryError):
            ab.normalize_output_format('kml')

    def test_target_crs_aliases(self):
        self.assertEqual(ab.normalize_target_crs('wgs84'), 'EPSG:4326')
        self.assertEqual(ab.normalize_target_crs('4326'), 'EPSG:4326')
        self.assertEqual(ab.normalize_target_crs('CGCS2000'), 'EPSG:4490')
        self.assertEqual(ab.normalize_target_crs('albers'), 'ALBERS_CHINA')
        self.assertEqual(ab.normalize_target_crs('LCC'), 'ESRI:102012')
        self.assertEqual(ab.normalize_target_crs(102012), 'ESRI:102012')
        self.assertEqual(ab.normalize_target_crs('EPSG:3857'), 'EPSG:3857')
        with self.assertRaises(ab.AdminBoundaryError):
            ab.normalize_target_crs('')

    def test_no_temporary_files_remain_in_the_cache(self):
        ab.fetch_admin_boundary('杭州', cache_dir=self.cache,
                                fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}),
                                output_path=self.tmp / 'out.geojson')
        leftovers = [path.name for path in self.cache.iterdir() if path.name.startswith('.')]
        self.assertEqual(leftovers, [])

    def test_geojson_bbox_handles_multipolygon_and_geometry_collection(self):
        payload = {'type': 'FeatureCollection', 'features': [{
            'type': 'Feature',
            'properties': {},
            'geometry': {'type': 'GeometryCollection', 'geometries': [
                {'type': 'MultiPolygon', 'coordinates': [
                    [[[100.0, 20.0], [101.0, 20.0], [101.0, 21.0], [100.0, 20.0]]],
                ]},
                {'type': 'Point', 'coordinates': [105.5, 25.5]},
            ]},
        }]}
        self.assertEqual(ab.geojson_bbox(payload), [100.0, 20.0, 105.5, 25.5])

    def test_full_payload_with_children_only_keeps_parent_identity(self):
        """Real DataV ``<adcode>_full.json`` only contains child features, never the parent."""
        gansu_children_only = {
            'type': 'FeatureCollection',
            'features': [
                _feature(620100, '兰州市', 'city', 102.6, 35.6, 104.6, 37.1, parent=620000),
                _feature(620900, '酒泉市', 'city', 92.3, 38.1, 100.3, 42.8, parent=620000),
            ],
        }
        url = 'https://geo.datav.aliyun.com/areas_v3/bound/620000_full.json'
        result = ab.fetch_admin_boundary(
            '甘肃省', include_sub_districts=True, cache_dir=self.cache,
            fetcher=FakeFetcher({url: gansu_children_only}))
        self.assertEqual(result['adcode'], 620000)
        self.assertEqual(result['name'], '甘肃省')
        self.assertEqual(result['level'], 'province')
        self.assertEqual([d['adcode'] for d in result['sub_districts']], [620100, 620900])


# ----------------------------------------------------------------------------------------------
# Dependency discipline and MCP contract
# ----------------------------------------------------------------------------------------------
class ContractTests(unittest.TestCase):
    def test_module_has_no_top_level_gdal_requests_or_third_party_imports(self):
        source = Path(ab.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        forbidden = ('osgeo', 'requests', 'numpy', 'rasterio', 'shapely', 'pyproj',
                     'pystac_client', 'scipy', 'sklearn', 'geopandas')
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split('.')[0]
                    self.assertNotIn(root, forbidden, 'top-level import of %s' % alias.name)
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or '').split('.')[0]
                self.assertNotIn(root, forbidden, 'top-level from-import of %s' % node.module)

    def test_tool_schema_contract(self):
        schema = ab.FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA
        self.assertEqual(schema['name'], 'fetch_admin_boundary')
        self.assertIn('DataV', schema['description'])
        self.assertIn('VPN', schema['description'])
        input_schema = schema['inputSchema']
        self.assertEqual(input_schema['type'], 'object')
        self.assertEqual(input_schema['required'], ['query'])
        self.assertFalse(input_schema['additionalProperties'])
        self.assertEqual(sorted(input_schema['properties']), [
            'cache_dir', 'include_sub_districts', 'local_path', 'output_format',
            'output_path', 'query', 'target_crs',
        ])
        self.assertEqual(input_schema['properties']['output_format']['enum'],
                         ['geojson', 'shapefile', 'gpkg'])
        self.assertIsInstance(json.dumps(schema), str)

    def test_cgcs2000_without_gdal_degrades_with_warning(self):
        """CGCS2000 without GDAL keeps the WGS84 coordinates and says so in warnings."""
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.object(
                    ab, '_import_ogr_osr',
                    side_effect=ab.AdminBoundaryError('osgeo.ogr/osr is not importable here')):
                result = ab.fetch_admin_boundary(
                    '330100', cache_dir=tmp, target_crs='CGCS2000',
                    fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
                self.assertEqual(result['crs'], 'EPSG:4490')
                self.assertFalse(result['crs_applied'])
                self.assertTrue(result['warnings'])
                self.assertIn('WGS84', result['warnings'][0])

                with self.assertRaises(ab.AdminBoundaryError) as caught:
                    ab.fetch_admin_boundary(
                        '330100', cache_dir=tmp, target_crs='Albers',
                        fetcher=FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
                self.assertIn('osgeo', str(caught.exception))


# ----------------------------------------------------------------------------------------------
# GDAL-backed export (skipped on machines without osgeo)
# ----------------------------------------------------------------------------------------------
@unittest.skipUnless(HAS_GDAL, 'osgeo.ogr/osr is required for Shapefile/GeoPackage/projected export')
class GdalExportTests(AdminBoundaryTestCase):
    def _fetch(self, **kwargs):
        kwargs.setdefault('cache_dir', self.cache)
        kwargs.setdefault('fetcher', FakeFetcher({HANGZHOU_URL_PLAIN: hangzhou_full()}))
        return ab.fetch_admin_boundary('330100', **kwargs)

    def test_shapefile_output_has_utf8_fields_and_projected_geometry(self):
        result = self._fetch(output_format='shapefile', target_crs='Albers')
        target = Path(result['output_path'])
        self.assertEqual(target.suffix, '.shp')
        for suffix in ('.shp', '.shx', '.dbf', '.prj'):
            self.assertTrue(target.with_suffix(suffix).is_file(), suffix)
        self.assertFalse((self.cache / '330100_albers.geojson').exists())

        dataset = ogr.Open(str(target))
        self.addCleanup(dataset.Close)
        layer = dataset.GetLayer(0)
        self.assertEqual(layer.GetFeatureCount(), 3)
        definition = layer.GetLayerDefn()
        field_names = [definition.GetFieldDefn(i).GetName() for i in range(definition.GetFieldCount())]
        self.assertTrue(all(len(name) <= 10 for name in field_names), field_names)
        self.assertIn('adcode', field_names)
        feature = layer.GetNextFeature()
        envelope = feature.GetGeometryRef().GetEnvelope()
        self.assertGreater(abs(envelope[0]), 180.0)  # metres, not degrees
        self.assertEqual(feature.GetField('name'), '杭州市')

    def test_gpkg_output_keeps_wgs84(self):
        result = self._fetch(output_format='gpkg')
        target = Path(result['output_path'])
        self.assertEqual(target.suffix, '.gpkg')
        dataset = ogr.Open(str(target))
        self.addCleanup(dataset.Close)
        layer = dataset.GetLayer(0)
        self.assertEqual(layer.GetFeatureCount(), 3)
        authority = layer.GetSpatialRef().GetAuthorityCode(None)
        self.assertEqual(authority, '4326')

    def test_albers_geojson_reprojects_coordinates_only(self):
        result = self._fetch(output_format='geojson', target_crs='Albers')
        path = Path(result['output_path'])
        self.assertNotEqual(path, Path(result['geojson_path']))
        self.assertIn('_albers', path.name)
        payload = json.loads(path.read_text(encoding='utf-8'))
        x, y = payload['features'][0]['geometry']['coordinates'][0][0]
        self.assertGreater(abs(x), 180.0)
        self.assertGreater(abs(y), 180.0)
        # Properties survive untouched and the WGS84 bbox stays authoritative.
        self.assertEqual(payload['features'][0]['properties']['name'], '杭州市')
        self.assertEqual(result['bbox_wgs84'], [118.3, 29.1, 120.8, 30.6])
        self.assertTrue(result['crs_applied'])

    def test_local_shapefile_is_converted_to_cached_geojson(self):
        first = self._fetch(output_format='shapefile')
        second = ab.fetch_admin_boundary('杭州市', local_path=first['output_path'],
                                         cache_dir=self.cache,
                                         fetcher=FakeFetcher({'geo.datav.aliyun.com':
                                                              AssertionError('no network')}))
        self.assertEqual(second['status'], 'local_explicit')
        self.assertEqual(second['name'], '杭州市')
        self.assertEqual(second['feature_count'], 3)
        self.assertEqual(second['bbox_wgs84'], [118.3, 29.1, 120.8, 30.6])
        self.assertTrue(Path(second['geojson_path']).is_file())
        self.assertIn('derived', Path(second['geojson_path']).parts)


if __name__ == '__main__':
    unittest.main()
