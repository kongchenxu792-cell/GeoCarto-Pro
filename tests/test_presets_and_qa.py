"""Unit tests for assets/journal-presets.json, cartography_presets and map_qa_checker (T04)."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import cartography_presets as presets  # noqa: E402
from map_qa_checker import (  # noqa: E402
    QA_RULES, format_qa_markdown, run_map_qa,
)

DATA = presets.load_presets()
REPORT = presets.validate_preset_file(DATA)


def check(report, check_id):
    for item in report['checks']:
        if item['id'] == check_id:
            return item
    raise AssertionError('missing check %s' % check_id)


def good_spec():
    return {
        'export_dpi': 300,
        'title': 'Population density',
        'english': True,
        'font': 'Times New Roman',
        'breaks': [-5, 0, 5],
        'class_labels': ['Low', 'High'],
        'colors': [[33, 102, 172], [178, 24, 43]],
        'journal': True,
        'source_note': 'Data source: WorldPop 2020',
        'crs_note': 'CRS: Asia Lambert Conformal Conic (WKID 102012)',
        'legend_title': 'Population density',
    }


def good_layout():
    return {
        'fill_ratio': 0.8,
        'page_mm': [420, 297],
        'elements': {
            'legend': [10, 10, 50, 50],
            'title': [60, 10, 50, 50],
        },
        'overlap_ratio': 0.01,
    }


class PresetFileTests(unittest.TestCase):
    def test_file_is_structurally_valid(self):
        self.assertTrue(REPORT['valid'])
        self.assertEqual(REPORT['error_count'], 0)
        self.assertGreaterEqual(REPORT['stats']['palettes'], 12)

    def test_required_sections(self):
        for key in ('landcover_systems', 'thematic_presets', 'palettes'):
            self.assertIn(key, DATA)

    def test_landcover_system_counts_are_exact(self):
        expected = {'esa_worldcover': 11, 'esri_lulc': 9, 'clcd': 9, 'cnlucc': 31}
        for system, count in expected.items():
            self.assertEqual(len(DATA['landcover_systems'][system]['classes']), count)

    def test_landcover_codes_are_exact(self):
        expected = {
            'esa_worldcover': {10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100},
            'esri_lulc': {1, 2, 4, 5, 7, 8, 9, 10, 11},
            'clcd': set(range(1, 10)),
            'cnlucc': ({1, 2, 3, 4, 5, 6}
                       | {11, 12, 21, 22, 23, 24, 31, 32, 33}
                       | {41, 42, 43, 44, 45, 46, 51, 52, 53}
                       | {61, 62, 63, 64, 65, 66, 67}),
        }
        for system, codes in expected.items():
            actual = {entry['code'] for entry in DATA['landcover_systems'][system]['classes']}
            self.assertEqual(actual, codes, system)

    def test_academic_landcover_palette_is_exact(self):
        table = presets.get_landcover_table('esa_worldcover_academic')
        self.assertEqual(table, [
            [10, '深翠林地', [34, 110, 68]],
            [20, '暖橄榄灌木', [166, 148, 86]],
            [30, '嫩绿草地', [178, 212, 128]],
            [40, '麦穗暖黄耕地', [240, 210, 128]],
            [50, '砖红建设用地', [204, 62, 52]],
            [60, '温润沙灰裸地', [218, 206, 188]],
            [70, '冰川浅蓝白冰雪', [236, 245, 252]],
            [80, '清澈湖蓝水体', [56, 134, 198]],
            [90, '青碧湿地', [72, 168, 154]],
            [100, '浅卡其苔藓', [206, 196, 158]],
        ])
        self.assertEqual(table, presets.get_landcover_table('worldcover_academic'))
        self.assertEqual(table, presets.get_landcover_table('academic'))

    def test_official_esa_worldcover_palette_is_unchanged(self):
        table = presets.get_landcover_table('esa_worldcover')
        self.assertEqual(len(table), 11)
        self.assertEqual(table[0], [10, '乔木林地', [0, 100, 0]])
        self.assertEqual(table[3], [40, '耕地', [240, 150, 255]])
        self.assertEqual(table[9], [95, '红树林', [0, 207, 117]])
        self.assertEqual(table[-1], [100, '苔藓与地衣', [250, 230, 160]])

    def test_v050_curated_journal_and_chinese_palettes(self):
        expected = (
            'batlow', 'lajolla', 'bamako', 'roma', 'vik',
            'arid_brbg', 'qinglv_dem', 'hydro_indigo', 'morandi_12',
        )
        self.assertGreaterEqual(len(DATA['palettes']), 23)
        for name in expected:
            self.assertIn(name, DATA['palettes'], name)
            sampled = presets.sample_palette(name, 7)
            self.assertEqual(len(sampled), 7, name)
            for rgb in sampled:
                self.assertEqual(len(rgb), 3)
                self.assertTrue(all(0 <= c <= 255 for c in rgb), (name, rgb))

    def test_landcover_entries_have_bilingual_names_and_rgb(self):
        for system, block in DATA['landcover_systems'].items():
            for entry in block['classes']:
                self.assertIsInstance(entry['code'], int)
                self.assertTrue(entry['zh'].strip(), (system, entry['code']))
                self.assertTrue(entry['en'].strip(), (system, entry['code']))
                self.assertEqual(len(entry['rgb']), 3)
                for channel in entry['rgb']:
                    self.assertIsInstance(channel, int)
                    self.assertGreaterEqual(channel, 0)
                    self.assertLessEqual(channel, 255)

    def test_cnlucc_has_six_primary_and_twenty_five_secondary(self):
        classes = DATA['landcover_systems']['cnlucc']['classes']
        primary = [entry for entry in classes if 'parent_code' not in entry]
        secondary = [entry for entry in classes if 'parent_code' in entry]
        self.assertEqual(len(primary), 6)
        self.assertEqual(len(secondary), 25)
        self.assertEqual({entry['code'] for entry in primary}, set(range(1, 7)))
        for entry in secondary:
            self.assertIn(entry['parent_code'], range(1, 7))

    def test_no_duplicate_landcover_codes(self):
        for system, block in DATA['landcover_systems'].items():
            codes = [entry['code'] for entry in block['classes']]
            self.assertEqual(len(codes), len(set(codes)), system)

    def test_twelve_thematic_presets_are_complete(self):
        required = {
            'id', 'aliases', 'category', 'recommended_method', 'default_classes',
            'palette_name', 'colors_rgb', 'unit_zh', 'unit_en', 'legend_title_zh',
            'legend_title_en', 'source_note_zh', 'source_note_en', 'colorblind_safe',
        }
        self.assertEqual(len(DATA['thematic_presets']), 12)
        for topic_id, preset in DATA['thematic_presets'].items():
            self.assertEqual(preset['id'], topic_id)
            self.assertTrue(required.issubset(preset.keys()), topic_id)
            self.assertGreaterEqual(len(preset['aliases']), 2)
            self.assertIn(preset['category'], ('sequential', 'diverging', 'categorical'))
            self.assertIn(preset['recommended_method'], ('auto', 'log', 'jenks', 'nice', 'categorical'))
            self.assertGreaterEqual(len(preset['colors_rgb']), 7)
            self.assertIn(preset['palette_name'], DATA['palettes'])
            self.assertIsInstance(preset['colorblind_safe'], bool)
            for field in ('unit_zh', 'unit_en', 'legend_title_zh', 'legend_title_en',
                          'source_note_zh', 'source_note_en'):
                self.assertTrue(preset[field].strip(), (topic_id, field))

    def test_twelve_required_palettes_and_flags(self):
        required = {
            'ylorrd', 'ylgnbu', 'viridis', 'magma', 'greens', 'blues', 'terrain_dem',
            'rdbu', 'rdylbu', 'brbg', 'prgn', 'set2_qual',
        }
        self.assertTrue(required.issubset(DATA['palettes'].keys()))
        for name, palette in DATA['palettes'].items():
            self.assertGreaterEqual(len(palette['colors_rgb']), 2, name)
            self.assertIsInstance(palette['colorblind_safe'], bool, name)
            for color in palette['colors_rgb']:
                self.assertEqual(len(color), 3, name)
                self.assertTrue(all(0 <= channel <= 255 for channel in color), name)

    def test_validation_reports_duplicate_codes(self):
        broken = copy.deepcopy(DATA)
        broken['landcover_systems']['esa_worldcover']['classes'][1]['code'] = 10
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any('duplicate' in item['message'].lower() for item in result['errors']))

    def test_validation_reports_rgb_out_of_range(self):
        broken = copy.deepcopy(DATA)
        broken['landcover_systems']['clcd']['classes'][0]['rgb'] = [0, 0, 256]
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any(item['path'].endswith('.rgb') for item in result['errors']))

    def test_validation_reports_missing_bilingual_field(self):
        broken = copy.deepcopy(DATA)
        broken['landcover_systems']['esri_lulc']['classes'][0]['zh'] = ''
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any(item['path'].endswith('.zh') for item in result['errors']))

    def test_validation_reports_missing_palette_reference(self):
        broken = copy.deepcopy(DATA)
        broken['thematic_presets']['ndvi']['palette_name'] = 'missing_palette'
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any('missing palette' in item['message'] for item in result['errors']))

    def test_validation_reports_short_palette(self):
        broken = copy.deepcopy(DATA)
        broken['palettes']['ylorrd']['colors_rgb'] = [[1, 2, 3]]
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any('at least 2 colors' in item['message'] for item in result['errors']))

    def test_validation_reports_missing_thematic_field(self):
        broken = copy.deepcopy(DATA)
        del broken['thematic_presets']['population_density']['unit_en']
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any(item['path'].endswith('.unit_en') for item in result['errors']))

    def test_validation_reports_missing_required_topic(self):
        broken = copy.deepcopy(DATA)
        del broken['thematic_presets']['lisa_cluster']
        result = presets.validate_preset_file(broken)
        self.assertFalse(result['valid'])
        self.assertTrue(any('lisa_cluster' in item['path'] for item in result['errors']))

    def test_validation_does_not_raise_for_non_dict(self):
        result = presets.validate_preset_file(['not', 'a', 'dict'])
        self.assertFalse(result['valid'])

    def test_load_presets_invalid_json_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bad.json'
            path.write_text('{"landcover_systems": {}}', encoding='utf-8')
            with self.assertRaises(presets.PresetValidationError) as context:
                presets.load_presets(path)
            self.assertFalse(context.exception.report['valid'])

    def test_load_presets_missing_file_raises(self):
        with self.assertRaises(presets.PresetError):
            presets.load_presets(ROOT / 'assets' / 'does-not-exist.json')


class PresetCacheTests(unittest.TestCase):
    def _copy(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'journal-presets.json'
        path.write_bytes(presets.DEFAULT_PRESETS_PATH.read_bytes())
        return path

    def test_cache_hit_does_not_read_file_again(self):
        path = self._copy()
        first = presets.load_presets(path)
        with mock.patch('builtins.open', side_effect=AssertionError('unexpected file read')):
            second = presets.load_presets(path)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        self.assertIsNot(first['palettes'], second['palettes'])

    def test_cache_returns_isolated_copy(self):
        path = self._copy()
        first = presets.load_presets(path)
        original = first['thematic_presets']['ndvi']['legend_title_zh']
        first['thematic_presets']['ndvi']['legend_title_zh'] = 'mutated'
        first['palettes']['ylorrd']['colors_rgb'][0][0] = 0
        second = presets.load_presets(path)
        self.assertEqual(second['thematic_presets']['ndvi']['legend_title_zh'], original)
        self.assertNotEqual(second['palettes']['ylorrd']['colors_rgb'][0][0], 0)

    def test_cache_is_invalidated_when_file_changes(self):
        path = self._copy()
        presets.load_presets(path)
        data = json.loads(path.read_text(encoding='utf-8'))
        data['thematic_presets']['ndvi']['legend_title_zh'] = '变更后标题'
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        refreshed = presets.load_presets(path)
        self.assertEqual(refreshed['thematic_presets']['ndvi']['legend_title_zh'], '变更后标题')


class LandcoverQueryTests(unittest.TestCase):
    def test_esa_worldcover_table(self):
        table = presets.get_landcover_table('esa_worldcover')
        self.assertEqual(len(table), 11)
        self.assertEqual(table[0], [10, '乔木林地', [0, 100, 0]])
        self.assertEqual(table[-1], [100, '苔藓与地衣', [250, 230, 160]])

    def test_esri_lulc_table(self):
        table = presets.get_landcover_table('esri')
        self.assertEqual(len(table), 9)
        self.assertEqual(table[0], [1, '水体', [26, 91, 171]])
        self.assertEqual(table[-1], [11, '牧场草地', [198, 173, 141]])

    def test_clcd_table(self):
        table = presets.get_landcover_table('clcd')
        self.assertEqual(len(table), 9)
        self.assertEqual(table[0], [1, '耕地', [253, 238, 193]])
        self.assertEqual(table[-1], [9, '湿地', [55, 160, 153]])

    def test_cnlucc_levels(self):
        all_rows = presets.get_landcover_table('cnlucc', level='all')
        primary = presets.get_landcover_table('cnlucc', level='primary')
        secondary = presets.get_landcover_table('cnlucc', level='secondary')
        self.assertEqual(len(all_rows), 31)
        self.assertEqual(len(primary), 6)
        self.assertEqual(len(secondary), 25)
        self.assertEqual(primary[0], [1, '耕地', [255, 255, 0]])
        self.assertEqual(all_rows[5][0], 6)
        self.assertEqual(all_rows[6][0], 11)
        self.assertEqual(secondary[0], [11, '水田', [0, 255, 0]])
        self.assertEqual(secondary[-1], [67, '其他未利用土地', [220, 220, 220]])

    def test_english_labels(self):
        table = presets.get_landcover_table('cnlucc', english=True, level='secondary')
        self.assertEqual(table[0], [11, 'Paddy field', [0, 255, 0]])
        self.assertEqual(table[1], [12, 'Dryland', [255, 255, 0]])

    def test_non_cnlucc_primary_level_returns_all(self):
        self.assertEqual(len(presets.get_landcover_table('clcd', level='primary')), 9)
        self.assertEqual(presets.get_landcover_table('clcd', level='secondary'), [])

    def test_unknown_system_raises(self):
        with self.assertRaises(presets.PresetNotFoundError):
            presets.get_landcover_table('unknown')

    def test_invalid_level_raises(self):
        with self.assertRaises(ValueError):
            presets.get_landcover_table('clcd', level='tertiary')

    def test_system_aliases(self):
        self.assertEqual(len(presets.get_landcover_table('worldcover')), 11)
        self.assertEqual(len(presets.get_landcover_table('esri')), 9)
        self.assertEqual(len(presets.get_landcover_table('cn_lucc', level='primary')), 6)


class ThematicQueryTests(unittest.TestCase):
    def test_all_required_topics_resolve(self):
        for topic_id in presets.REQUIRED_THEMATIC:
            self.assertEqual(presets.get_thematic_preset(topic_id)['id'], topic_id)

    def test_chinese_aliases(self):
        self.assertEqual(presets.get_thematic_preset('人口')['id'], 'population_density')
        self.assertEqual(presets.get_thematic_preset('高程')['id'], 'dem_elevation')
        self.assertEqual(presets.get_thematic_preset('海拔')['id'], 'dem_elevation')
        self.assertEqual(presets.get_thematic_preset('夜光')['id'], 'nighttime_light')
        self.assertEqual(presets.get_thematic_preset('冷热点')['id'], 'hotspot_gi')

    def test_english_aliases_are_case_insensitive(self):
        self.assertEqual(presets.get_thematic_preset('WorldPop')['id'], 'population_density')
        self.assertEqual(presets.get_thematic_preset('POP')['id'], 'population_density')
        self.assertEqual(presets.get_thematic_preset('DEM')['id'], 'dem_elevation')
        self.assertEqual(presets.get_thematic_preset('NTL')['id'], 'nighttime_light')
        self.assertEqual(presets.get_thematic_preset('GWR')['id'], 'gwr_coefficient')
        self.assertEqual(presets.get_thematic_preset('hot spot')['id'], 'hotspot_gi')
        self.assertEqual(presets.get_thematic_preset('gi bin')['id'], 'hotspot_gi')
        self.assertEqual(presets.get_thematic_preset('local moran')['id'], 'lisa_cluster')

    def test_english_localisation_fields(self):
        preset = presets.get_thematic_preset('population', english=True)
        self.assertEqual(preset['language'], 'en')
        self.assertEqual(preset['legend_title'], preset['legend_title_en'])
        self.assertEqual(preset['unit'], preset['unit_en'])
        self.assertEqual(preset['source_note'], preset['source_note_en'])

    def test_chinese_localisation_fields(self):
        preset = presets.get_thematic_preset('population', english=False)
        self.assertEqual(preset['language'], 'zh')
        self.assertEqual(preset['legend_title'], preset['legend_title_zh'])
        self.assertEqual(preset['unit'], preset['unit_zh'])

    def test_result_is_a_copy(self):
        preset = presets.get_thematic_preset('ndvi')
        preset['legend_title_zh'] = 'changed'
        self.assertNotEqual(presets.get_thematic_preset('ndvi')['legend_title_zh'], 'changed')

    def test_unknown_topic_raises(self):
        with self.assertRaises(presets.PresetNotFoundError):
            presets.get_thematic_preset('not-a-topic')

    def test_empty_topic_raises(self):
        with self.assertRaises(ValueError):
            presets.get_thematic_preset('   ')


class PaletteTests(unittest.TestCase):
    def test_exact_class_count(self):
        for count in (2, 3, 7, 9, 13):
            colors = presets.sample_palette('ylorrd', count)
            self.assertEqual(len(colors), count)
            self.assertTrue(all(len(color) == 3 for color in colors))

    def test_channels_are_always_in_range(self):
        for palette in presets.REQUIRED_PALETTES:
            for count in (2, 7, 15):
                for color in presets.sample_palette(palette, count):
                    self.assertTrue(all(isinstance(channel, int) for channel in color))
                    self.assertTrue(all(0 <= channel <= 255 for channel in color))

    def test_reverse_flips_endpoints(self):
        normal = presets.sample_palette('ylorrd', 2)
        reversed_colors = presets.sample_palette('ylorrd', 2, reverse=True)
        self.assertEqual(normal, [normal[0], normal[1]])
        self.assertEqual(reversed_colors, [normal[1], normal[0]])

    def test_existing_length_returns_copy(self):
        colors = presets.sample_palette('set2_qual', 8)
        self.assertEqual(len(colors), 8)
        self.assertIsNot(colors[0], presets.sample_palette('set2_qual', 8)[0])

    def test_palette_name_is_case_insensitive(self):
        self.assertEqual(presets.sample_palette('RdYlBu', 7), presets.sample_palette('rdylbu', 7))

    def test_unknown_palette_raises(self):
        with self.assertRaises(presets.PresetNotFoundError):
            presets.sample_palette('missing', 7)

    def test_invalid_class_count_raises(self):
        for count in (0, 1, -2, '7', True):
            with self.assertRaises(ValueError):
                presets.sample_palette('ylorrd', count)


class MapQAContractTests(unittest.TestCase):
    def test_report_contains_all_twelve_checks(self):
        report = run_map_qa(good_spec(), good_layout())
        self.assertEqual(len(report['checks']), 12)
        self.assertEqual([item['id'] for item in report['checks']],
                         [rule['id'] for rule in QA_RULES])
        self.assertEqual(report['pass_count'] + report['warn_count'] + report['fail_count'], 12)
        self.assertTrue(report['passed'])
        self.assertEqual(report['score'], 100.0)

    def test_each_check_has_required_fields(self):
        report = run_map_qa(good_spec(), good_layout())
        for item in report['checks']:
            for field in ('id', 'name', 'severity', 'passed', 'message', 'suggestion'):
                self.assertIn(field, item)
            self.assertIn(item['status'], ('pass', 'warn', 'fail'))
            self.assertIsInstance(item['passed'], bool)

    def test_invalid_input_types_raise(self):
        with self.assertRaises(TypeError):
            run_map_qa('not-a-dict')
        with self.assertRaises(TypeError):
            run_map_qa({}, 'not-a-dict')

    def test_warning_counts_and_score(self):
        spec = good_spec()
        del spec['font']
        report = run_map_qa(spec, good_layout())
        self.assertEqual(report['warn_count'], 1)
        self.assertEqual(report['fail_count'], 0)
        self.assertLess(report['score'], 100.0)
        self.assertTrue(report['passed'])

    def test_minimal_spec_does_not_raise(self):
        report = run_map_qa({})
        self.assertFalse(report['passed'])
        self.assertEqual(len(report['checks']), 12)
        self.assertGreater(report['fail_count'], 0)


class QARuleTests(unittest.TestCase):
    def test_qa01_dpi_boundaries(self):
        expected = {149: 'fail', 150: 'warn', 299: 'warn', 300: 'pass', 600: 'pass'}
        for dpi, status in expected.items():
            report = run_map_qa({'export_dpi': dpi})
            self.assertEqual(check(report, 'QA01_EXPORT_DPI')['status'], status, dpi)

    def test_qa01_missing_dpi_fails(self):
        report = run_map_qa({})
        self.assertEqual(check(report, 'QA01_EXPORT_DPI')['status'], 'fail')

    def test_qa02_title_pass_and_empty_fail(self):
        self.assertEqual(check(run_map_qa({'title': 'Study area'}), 'QA02_TITLE_PRESENT')['status'], 'pass')
        self.assertEqual(check(run_map_qa({'title': '  '}), 'QA02_TITLE_PRESENT')['status'], 'fail')
        self.assertEqual(check(run_map_qa({}), 'QA02_TITLE_PRESENT')['status'], 'fail')

    def test_qa02_long_title_warn_and_fail(self):
        warn = run_map_qa({'title': 'A' * 100})
        self.assertEqual(check(warn, 'QA02_TITLE_PRESENT')['status'], 'warn')
        fail = run_map_qa({'title': 'A' * 121})
        self.assertEqual(check(fail, 'QA02_TITLE_PRESENT')['status'], 'fail')

    def test_qa03_english_without_cjk_passes(self):
        report = run_map_qa(good_spec())
        self.assertEqual(check(report, 'QA03_ENGLISH_NO_CJK')['status'], 'pass')

    def test_qa03_one_chinese_character_fails(self):
        spec = good_spec()
        spec['title'] = 'Population 密'
        report = run_map_qa(spec)
        self.assertEqual(check(report, 'QA03_ENGLISH_NO_CJK')['status'], 'fail')

    def test_qa03_detects_cjk_in_class_labels_and_notes(self):
        spec = good_spec()
        spec['class_labels'] = ['Low', '高']
        report = run_map_qa(spec)
        self.assertEqual(check(report, 'QA03_ENGLISH_NO_CJK')['status'], 'fail')
        spec = good_spec()
        spec['source_note'] = '数据来源'
        report = run_map_qa(spec)
        self.assertEqual(check(report, 'QA03_ENGLISH_NO_CJK')['status'], 'fail')

    def test_qa03_chinese_mode_is_not_applicable(self):
        spec = good_spec()
        spec['english'] = False
        spec['title'] = '人口密度'
        report = run_map_qa(spec)
        self.assertEqual(check(report, 'QA03_ENGLISH_NO_CJK')['status'], 'pass')

    def test_qa04_english_font_pass_and_cjk_font_fail(self):
        self.assertEqual(check(run_map_qa({'english': True, 'font': 'Times New Roman'}),
                              'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'pass')
        self.assertEqual(check(run_map_qa({'english': True, 'font': 'SimSun'}),
                              'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'fail')

    def test_qa04_chinese_font_pass_and_latin_only_fail(self):
        self.assertEqual(check(run_map_qa({'english': False, 'font': 'SimSun'}),
                              'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'pass')
        self.assertEqual(check(run_map_qa({'english': False, 'font': 'Times New Roman'}),
                              'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'fail')

    def test_qa04_missing_font_warns(self):
        report = run_map_qa({})
        self.assertEqual(check(report, 'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'warn')

    def test_qa04_explicit_mixed_font_fields(self):
        english = run_map_qa({'english': True, 'latin_font': 'Times New Roman',
                              'chinese_font': 'SimSun'})
        self.assertEqual(check(english, 'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'pass')
        chinese = run_map_qa({'english': False, 'latin_font': 'Times New Roman',
                              'chinese_font': 'SimSun'})
        self.assertEqual(check(chinese, 'QA04_CHINESE_FONT_CONSISTENCY')['status'], 'pass')

    def test_qa05_valid_breaks_pass(self):
        report = run_map_qa({'breaks': [0, 10, 20], 'class_labels': ['a', 'b'],
                             'colors': [[1, 2, 3], [4, 5, 6]]})
        self.assertEqual(check(report, 'QA05_BREAKS_MONOTONIC')['status'], 'pass')

    def test_qa05_non_monotonic_fails(self):
        report = run_map_qa({'breaks': [0, 10, 10]})
        self.assertEqual(check(report, 'QA05_BREAKS_MONOTONIC')['status'], 'fail')
        report = run_map_qa({'breaks': [10, 5]})
        self.assertEqual(check(report, 'QA05_BREAKS_MONOTONIC')['status'], 'fail')

    def test_qa05_too_short_and_count_mismatch_fail(self):
        self.assertEqual(check(run_map_qa({'breaks': [0]}), 'QA05_BREAKS_MONOTONIC')['status'], 'fail')
        self.assertEqual(check(run_map_qa({'breaks': [0, 10, 20], 'class_labels': ['only one']}),
                              'QA05_BREAKS_MONOTONIC')['status'], 'fail')
        self.assertEqual(check(run_map_qa({'breaks': [0, 10, 20], 'colors': [[1, 2, 3]]}),
                              'QA05_BREAKS_MONOTONIC')['status'], 'fail')

    def test_qa05_missing_breaks_passes(self):
        self.assertEqual(check(run_map_qa({}), 'QA05_BREAKS_MONOTONIC')['status'], 'pass')

    def test_qa06_zero_break_pass(self):
        report = run_map_qa({'breaks': [-5, 0, 5]})
        self.assertEqual(check(report, 'QA06_SIGNED_ZERO_BREAK')['status'], 'pass')

    def test_qa06_crossing_zero_without_zero_fails(self):
        report = run_map_qa({'breaks': [-5, -1, 1, 5]})
        self.assertEqual(check(report, 'QA06_SIGNED_ZERO_BREAK')['status'], 'fail')
        report = run_map_qa({'breaks': [-5, 1e-9, 5]})
        self.assertEqual(check(report, 'QA06_SIGNED_ZERO_BREAK')['status'], 'fail')

    def test_qa06_positive_only_passes(self):
        report = run_map_qa({'breaks': [1, 2, 3]})
        self.assertEqual(check(report, 'QA06_SIGNED_ZERO_BREAK')['status'], 'pass')

    def test_qa07_valid_colors_pass(self):
        report = run_map_qa({'colors': [[0, 0, 0], [255, 255, 255]]})
        self.assertEqual(check(report, 'QA07_COLOR_RGB_VALID')['status'], 'pass')

    def test_qa07_invalid_colors_fail(self):
        for colors in ([[0, 0, 256]], [[0, 0]], [[0, 0, 0], [1, 2, '3']], 'reds'):
            report = run_map_qa({'colors': colors})
            self.assertEqual(check(report, 'QA07_COLOR_RGB_VALID')['status'], 'fail', colors)

    def test_qa07_unique_values(self):
        valid = run_map_qa({'unique_values': [[1, 'Low', [1, 2, 3]], [2, 'High', [4, 5, 6]]]})
        self.assertEqual(check(valid, 'QA07_COLOR_RGB_VALID')['status'], 'pass')
        invalid = run_map_qa({'unique_values': [[1, 'Low', [1, 2, 300]]]})
        self.assertEqual(check(invalid, 'QA07_COLOR_RGB_VALID')['status'], 'fail')

    def test_qa08_journal_notes(self):
        report = run_map_qa(good_spec())
        self.assertEqual(check(report, 'QA08_SOURCE_AND_CRS_NOTE')['status'], 'pass')
        spec = good_spec()
        del spec['source_note']
        report = run_map_qa(spec)
        self.assertEqual(check(report, 'QA08_SOURCE_AND_CRS_NOTE')['status'], 'fail')
        non_journal = run_map_qa({'journal': False})
        self.assertEqual(check(non_journal, 'QA08_SOURCE_AND_CRS_NOTE')['status'], 'pass')

    def test_qa09_fill_ratio_boundary(self):
        self.assertEqual(check(run_map_qa({}, {'fill_ratio': 0.75}),
                              'QA09_FRAME_FILL_RATIO')['status'], 'pass')
        self.assertEqual(check(run_map_qa({}, {'fill_ratio': 0.749}),
                              'QA09_FRAME_FILL_RATIO')['status'], 'fail')
        for invalid in (1.01, 1.5, 85.0):
            self.assertEqual(check(run_map_qa({}, {'fill_ratio': invalid}),
                                  'QA09_FRAME_FILL_RATIO')['status'], 'fail', invalid)
        self.assertEqual(check(run_map_qa({}, {}),
                              'QA09_FRAME_FILL_RATIO')['status'], 'pass')

    def test_qa10_elements_in_bounds(self):
        report = run_map_qa({}, {'page_mm': [420, 297], 'elements': {'legend': [0, 0, 50, 50]}})
        self.assertEqual(check(report, 'QA10_ELEMENT_IN_BOUNDS')['status'], 'pass')
        report = run_map_qa({}, {'page_mm': [420, 297],
                                 'elements': {'legend': [370, 247, 50, 50]}})
        self.assertEqual(check(report, 'QA10_ELEMENT_IN_BOUNDS')['status'], 'pass')

    def test_qa10_out_of_bounds_fails(self):
        report = run_map_qa({}, {'page_mm': [420, 297],
                                 'elements': {'legend': [400, 0, 50, 50]}})
        self.assertEqual(check(report, 'QA10_ELEMENT_IN_BOUNDS')['status'], 'fail')

    def test_qa11_touching_is_not_overlap(self):
        report = run_map_qa({}, {'elements': {
            'legend': [0, 0, 10, 10],
            'title': [10, 0, 10, 10],
        }})
        self.assertEqual(check(report, 'QA11_ELEMENT_NON_OVERLAP')['status'], 'pass')

    def test_qa11_one_millimetre_overlap_fails(self):
        report = run_map_qa({}, {'elements': {
            'legend': [0, 0, 10, 10],
            'title': [9, 0, 10, 10],
        }})
        item = check(report, 'QA11_ELEMENT_NON_OVERLAP')
        self.assertEqual(item['status'], 'fail')
        self.assertIn('legend/title', item['message'])
        self.assertIn('10.00mm', item['message'])

    def test_qa11_disjoint_elements_pass(self):
        report = run_map_qa({}, {'elements': {
            'legend': [0, 0, 10, 10],
            'title': [20, 0, 10, 10],
        }})
        self.assertEqual(check(report, 'QA11_ELEMENT_NON_OVERLAP')['status'], 'pass')

    def test_qa11_missing_elements_passes(self):
        self.assertEqual(check(run_map_qa({}), 'QA11_ELEMENT_NON_OVERLAP')['status'], 'pass')

    def test_qa11_rejects_negative_or_zero_dimensions(self):
        for rect in ((-20, 20), (0, 20), (20, -20), (20, 0)):
            report = run_map_qa({}, {'elements': {
                'legend': (10, 10, rect[0], rect[1]),
                'locator': (10, 10, 20, 20),
            }})
            item = check(report, 'QA11_ELEMENT_NON_OVERLAP')
            self.assertEqual(item['status'], 'fail', rect)
            self.assertIn('宽高', item['message'])

    def test_qa12_overlap_ratio_boundaries(self):
        expected = {0.0: 'pass', 0.049: 'pass', 0.05: 'warn', 0.149: 'warn', 0.15: 'fail'}
        for ratio, status in expected.items():
            report = run_map_qa({}, {'overlap_ratio': ratio})
            self.assertEqual(check(report, 'QA12_DATA_OVERLAP_RATIO')['status'], status, ratio)
        self.assertEqual(check(run_map_qa({}), 'QA12_DATA_OVERLAP_RATIO')['status'], 'pass')


class MarkdownTests(unittest.TestCase):
    def test_format_contains_summary_and_all_rules(self):
        report = run_map_qa(good_spec(), good_layout())
        text = format_qa_markdown(report)
        self.assertIn('# 学术制图规范 QA 报告', text)
        self.assertIn('100.0 / 100', text)
        self.assertIn('| 规则ID |', text)
        for rule in QA_RULES:
            self.assertIn(rule['id'], text)
        self.assertEqual(text.count('| QA'), 12)

    def test_format_uses_status_labels(self):
        spec = good_spec()
        spec['export_dpi'] = 299
        report = run_map_qa(spec, good_layout())
        text = format_qa_markdown(report)
        self.assertIn('警告', text)
        self.assertIn('95.8', text)

    def test_format_rejects_bad_report(self):
        with self.assertRaises(TypeError):
            format_qa_markdown({})


if __name__ == '__main__':
    unittest.main()
