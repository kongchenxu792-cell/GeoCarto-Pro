"""Unit tests for the cartographic ruleset, multi-panel planner & spatial-stats symbology (T16)."""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import cartography_rules as cr


class CartographyRulesTests(unittest.TestCase):
    def test_load_rules_and_deep_copy_isolation(self):
        r1 = cr.load_rules()
        self.assertIn('spatial_statistics_palettes', r1)
        self.assertGreaterEqual(len(r1['operational_guardrails']), 8)
        r1['operational_guardrails'].clear()
        r2 = cr.load_rules()
        self.assertGreaterEqual(len(r2['operational_guardrails']), 8)

    def test_recommend_layout_family_decision_tree(self):
        self.assertEqual(
            cr.recommend_layout_family('study_area', has_landcover=True)['family'],
            'study_triple',
        )
        self.assertEqual(
            cr.recommend_layout_family('study_area', has_landcover=False, prefer_pair=True)['family'],
            'study_pair',
        )
        self.assertEqual(
            cr.recommend_layout_family('study_area', has_landcover=False)['family'],
            'study_inset',
        )
        self.assertEqual(
            cr.recommend_layout_family('time_series', panel_count=4)['family'],
            'small_multiples',
        )
        self.assertEqual(
            cr.recommend_layout_family('thematic', panel_count=1)['family'],
            'study_inset',
        )

    def test_panel_headings_single_and_multi(self):
        self.assertEqual(cr.panel_headings(['2020年']), ['2020年'])
        self.assertEqual(
            cr.panel_headings(['(a) 2000年', '2010年', '(c) 2020年']),
            ['(a) 2000年', '(b) 2010年', '(c) 2020年'],
        )

    def test_spatial_statistics_symbologies(self):
        gi = cr.gi_bin_symbology(english=False)
        self.assertEqual(gi['style_kind'], 'polygon_unique')
        self.assertEqual(gi['field'], 'Gi_Bin')
        self.assertEqual(len(gi['unique_values']), 7)
        self.assertEqual(gi['unique_values'][0][0], -3)
        self.assertEqual(gi['unique_values'][-1][0], 3)

        lisa = cr.lisa_cotype_symbology(english=True)
        self.assertEqual(lisa['style_kind'], 'polygon_unique')
        self.assertEqual([row[0] for row in lisa['unique_values']], ['HH', 'HL', 'LH', 'LL', 'NS'])

        gwr = cr.signed_diverging_symbology([-2.5, -1.0, -0.2, 0.3, 1.4, 2.8], field='coef_pop', classes=6)
        self.assertEqual(gwr['style_kind'], 'polygon_graduated')
        self.assertEqual(gwr['field'], 'coef_pop')
        self.assertIn(0.0, gwr['breaks'])
        self.assertEqual(len(gwr['colors']), len(gwr['breaks']) - 1)

        riv = cr.river_order_symbology()
        self.assertEqual(riv['style_kind'], 'line_symbol')
        self.assertEqual(len(riv['line_widths']), 4)
        self.assertGreater(riv['line_widths'][0], riv['line_widths'][-1])

        city = cr.admin_seat_symbology('city')
        self.assertEqual(city['marker_style'], 'city_seat')
        county = cr.admin_seat_symbology('county')
        self.assertEqual(county['marker_style'], 'circle')

        dash = cr.ten_dash_line_symbology()
        self.assertEqual(dash['style_kind'], 'line_symbol')
        self.assertEqual(len(dash['dash_pattern']), 2)

    def test_plan_study_area_layouts_triple_pair_inset(self):
        triple = cr.plan_study_area_layout('triple', include_south_sea=True)
        self.assertEqual(triple['family'], 'study_triple')
        self.assertEqual(len(triple['panels']), 4)
        self.assertEqual(len(triple['legends']), 2)
        elev = next(p for p in triple['panels'] if p['role'] == 'elevation')
        lc = next(p for p in triple['panels'] if p['role'] == 'landcover')
        self.assertEqual(elev['rect'][2:], lc['rect'][2:])  # equal width & height
        self.assertNotIn('right', elev['graticule_edges'])   # no central gutter overlap
        self.assertNotIn('left', lc['graticule_edges'])

        pair = cr.plan_study_area_layout('pair', include_south_sea=True)
        self.assertEqual(pair['family'], 'study_pair')
        self.assertEqual(len(pair['connector_lines']), 2)

        inset = cr.plan_study_area_layout('inset', include_south_sea=False)
        self.assertEqual(inset['family'], 'study_inset')
        self.assertTrue(inset['double_neatline'])
        self.assertEqual(len(inset['panels']), 2)
        json.dumps(triple, ensure_ascii=False)

    def test_plan_small_multiples_grids_and_outer_edges(self):
        # 3 panels -> 2x2 with legend in spare cell
        p3 = cr.plan_small_multiples(3, region_aspect=1.2, titles=['2000年', '2010年', '2020年'])
        self.assertEqual(p3['grid']['rows'], 2)
        self.assertEqual(p3['grid']['cols'], 2)
        self.assertEqual(p3['legend_mode'], 'cell')
        self.assertEqual([p['heading'] for p in p3['panels']], ['(a) 2000年', '(b) 2010年', '(c) 2020年'])

        # 4 panels -> 2x2 with right or below legend; panels fit inside page
        p4 = cr.plan_small_multiples(4, region_aspect=1.0)
        self.assertEqual(p4['grid']['rows'], 2)
        self.assertEqual(p4['grid']['cols'], 2)
        for panel in p4['panels']:
            x, y, w, h = panel['rect']
            self.assertGreater(x, 0)
            self.assertGreater(y, 0)
            self.assertLessEqual(x + w, 420.0)
            self.assertLessEqual(y + h, 297.0)

        # 9 panels forced 3x3
        p9 = cr.plan_small_multiples(9, region_aspect=1.1, columns=3)
        self.assertEqual((p9['grid']['rows'], p9['grid']['cols']), (3, 3))
        # Center panel (row=1, col=1) should have no outer graticule edges
        center = next(p for p in p9['panels'] if p['row'] == 1 and p['col'] == 1)
        self.assertEqual(center['graticule_edges'], [])

    def test_invalid_inputs_raise_clear_errors(self):
        with self.assertRaises(cr.CartographyRulesError):
            cr.plan_study_area_layout('unknown')
        with self.assertRaises(cr.CartographyRulesError):
            cr.plan_small_multiples(1)
        with self.assertRaises(cr.CartographyRulesError):
            cr.plan_small_multiples(3, titles=['only one'])
        with self.assertRaises(cr.CartographyRulesError):
            cr.gi_bin_symbology(field='  ')


if __name__ == '__main__':
    unittest.main()
