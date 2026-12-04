"""Tests for the GeoCarto-Pro academic template preset library."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import template_presets as tp  # noqa: E402


def minimal_template(name='demo', aliases=None):
    return {
        'name': name,
        'title': 'Demo template',
        'description': 'A test template.',
        'aliases': aliases or ['演示'],
        'page_mm': [420.0, 297.0],
        'frame_rect': [20.0, 20.0, 300.0, 200.0],
        'english': False,
        'font': 'SimSun',
        'latin_font': 'Times New Roman',
        'template_style': dict(tp.TEMPLATE_STYLE_DEFAULTS),
    }


class TemplateLibraryTests(unittest.TestCase):
    def setUp(self):
        tp._CACHE_KEY = None
        tp._CACHE_DOCUMENT = None

    def test_loads_four_original_templates(self):
        templates = tp.load_templates()
        self.assertEqual(list(templates), [
            'acta_geographica', 'sci_journal', 'watershed_terrain', 'compact_report'])
        for template in templates.values():
            self.assertEqual(set(template['template_style']), set(tp.TEMPLATE_STYLE_KEYS))

    def test_acta_contract_values(self):
        template = tp.get_template('acta_geographica')
        self.assertEqual(template['page_mm'], [420.0, 297.0])
        self.assertEqual(template['font'], 'SimSun')
        style = template['template_style']
        self.assertEqual(style['graticule_style'], 'grid')
        self.assertEqual(style['scalebar_unit'], 'kilometers')
        self.assertFalse(style['legend_show_layer_name'])
        self.assertFalse(style['legend_show_heading'])
        self.assertEqual(style['note_offset_mm'], 11.0)

    def test_sci_watershed_and_compact_templates(self):
        sci = tp.get_template('sci_journal')
        self.assertTrue(sci['english'])
        self.assertEqual(sci['font'], 'Times New Roman')
        self.assertEqual(sci['template_style']['graticule_style'], 'ticks_only')
        watershed = tp.get_template('watershed_terrain')
        self.assertEqual(watershed['template_style']['neatline_outer_pt'], 1.4)
        compact = tp.get_template('compact_report')
        self.assertEqual(compact['page_mm'], [297.0, 210.0])
        x, y, width, height = compact['frame_rect']
        self.assertLessEqual(x + width, compact['page_mm'][0])
        self.assertLessEqual(y + height, compact['page_mm'][1])
        self.assertGreater(compact['template_style']['legend_title_pt'], 11.0)

    def test_aliases_are_case_insensitive_and_trimmed(self):
        expected = {
            '地理学报': 'acta_geographica',
            ' ACTA ': 'acta_geographica',
            'sci': 'sci_journal',
            'watershed': 'watershed_terrain',
            'a4': 'compact_report',
            '汇报': 'compact_report',
        }
        for alias, canonical in expected.items():
            self.assertEqual(tp.get_template(alias)['name'], canonical)

    def test_unknown_template_raises_clear_error(self):
        with self.assertRaises(tp.TemplateNotFoundError) as caught:
            tp.get_template('not-a-template')
        self.assertIsInstance(caught.exception, ValueError)
        self.assertIn('available', str(caught.exception))
        for value in ('', '   ', None, 3):
            with self.assertRaises(tp.TemplateNotFoundError):
                tp.get_template(value)

    def test_list_templates_contains_summaries(self):
        summaries = tp.list_templates()
        self.assertEqual([item['name'] for item in summaries], [
            'acta_geographica', 'sci_journal', 'watershed_terrain', 'compact_report'])
        for item in summaries:
            for key in ('name', 'title', 'description', 'aliases', 'page_mm', 'frame_rect',
                        'english', 'font', 'latin_font', 'template_style'):
                self.assertIn(key, item)
            self.assertEqual(len(item['template_style']), 14)

    def test_deep_copy_isolation(self):
        first = tp.load_templates()
        first['acta_geographica']['page_mm'][0] = 1.0
        first['acta_geographica']['template_style']['title_pt'] = 1.0
        second = tp.load_templates()
        self.assertEqual(second['acta_geographica']['page_mm'][0], 420.0)
        self.assertEqual(second['acta_geographica']['template_style']['title_pt'], 22.0)
        got = tp.get_template('acta_geographica')
        got['aliases'].append('mutated')
        self.assertNotIn('mutated', tp.get_template('acta_geographica')['aliases'])

    def test_build_default_style(self):
        style = tp.build_template_style()
        self.assertEqual(style, tp.TEMPLATE_STYLE_DEFAULTS)
        self.assertEqual(set(style), set(tp.TEMPLATE_STYLE_KEYS))

    def test_build_template_style_and_overrides(self):
        style = tp.build_template_style('sci_journal')
        self.assertEqual(style['graticule_style'], 'ticks_only')
        overridden = tp.build_template_style('sci_journal', {
            'note_offset_mm': 14,
            'legend_show_heading': True,
            'scalebar_divisions': 5,
            'legend_title_pt': 12,
        })
        self.assertEqual(overridden['note_offset_mm'], 14.0)
        self.assertTrue(overridden['legend_show_heading'])
        self.assertEqual(overridden['scalebar_divisions'], 5)
        self.assertEqual(overridden['legend_title_pt'], 12.0)
        self.assertEqual(overridden['graticule_style'], 'ticks_only')

    def test_build_style_rejects_every_invalid_shape(self):
        invalid = [
            {'unknown_key': 1},
            {'scalebar_unit': 'miles'},
            {'graticule_style': 'dotted'},
            {'scalebar_divisions': 0},
            {'scalebar_divisions': 1.5},
            {'scalebar_divisions': True},
            {'scalebar_subdivisions': -1},
            {'legend_show_layer_name': 1},
            {'legend_show_heading': 'yes'},
            {'legend_title_pt': 0},
            {'legend_item_pt': -1},
            {'note_offset_mm': '11'},
            {'title_pt': None},
            {'title_offset_mm': float('nan')},
            {'neatline_outer_pt': 0},
            {'neatline_inner_pt': -0.1},
            {'neatline_gap_mm': 0},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    tp.build_template_style('acta_geographica', overrides)
        with self.assertRaises(ValueError):
            tp.build_template_style('acta_geographica', [])
        with self.assertRaises(ValueError):
            tp.build_template_style('acta_geographica', 'bad')

    def test_cache_invalidates_on_size_or_mtime(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'templates.json'
            document = {'schema_version': 1, 'templates': [minimal_template()]}
            path.write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')
            with mock.patch.object(tp, 'TEMPLATE_PATH', path):
                tp._CACHE_KEY = None
                tp._CACHE_DOCUMENT = None
                first = tp.load_templates()
                self.assertEqual(first['demo']['title'], 'Demo template')
                document['templates'][0]['title'] = 'Changed template with a longer title'
                path.write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')
                second = tp.load_templates()
                self.assertEqual(second['demo']['title'], 'Changed template with a longer title')
                # touch without changing content still invalidates by mtime
                os.utime(path, None)
                self.assertEqual(tp.load_templates()['demo']['title'],
                                 'Changed template with a longer title')
                tp._CACHE_KEY = None
                tp._CACHE_DOCUMENT = None

    def test_missing_or_malformed_library_raises(self):
        with mock.patch.object(tp, 'TEMPLATE_PATH', Path('missing-template-library.json')):
            tp._CACHE_KEY = None
            tp._CACHE_DOCUMENT = None
            with self.assertRaises(tp.TemplateDataError):
                tp.load_templates()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'templates.json'
            path.write_text('{not json', encoding='utf-8')
            with mock.patch.object(tp, 'TEMPLATE_PATH', path):
                tp._CACHE_KEY = None
                tp._CACHE_DOCUMENT = None
                with self.assertRaises(tp.TemplateDataError):
                    tp.load_templates()
            path.write_text('{"templates": "not-a-list"}', encoding='utf-8')
            tp._CACHE_KEY = None
            tp._CACHE_DOCUMENT = None
            with mock.patch.object(tp, 'TEMPLATE_PATH', path):
                with self.assertRaises(tp.TemplateDataError):
                    tp.load_templates()


if __name__ == '__main__':
    unittest.main()
