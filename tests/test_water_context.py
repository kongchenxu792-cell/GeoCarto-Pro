"""Unit tests for automatic water/coastal scene detection (scripts/water_context.py)."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import water_context as wc


class WaterContextTests(unittest.TestCase):
    def test_coastal_cities_detected_automatically(self):
        # Qingdao (Yellow Sea + Jiaozhou Bay)
        qd = wc.analyze_water_context([119.3, 35.5, 121.3, 37.2])
        self.assertEqual(qd['scene_type'], 'coastal_ocean')
        self.assertTrue(qd['is_coastal'])
        self.assertGreater(qd['ocean_ratio'], 0.25)
        self.assertIn('黄海', qd['sea_names'])
        self.assertEqual([b['name'] for b in qd['recommended_basemaps']],
                         ['World Ocean Base', 'World Hillshade'])

        # Xiamen / Quanzhou (Taiwan Strait)
        xm = wc.analyze_water_context([117.7, 24.1, 118.9, 25.1])
        self.assertEqual(xm['scene_type'], 'coastal_ocean')
        self.assertTrue(xm['is_coastal'])
        self.assertIn('台湾海峡', xm['sea_names'])

        # Hainan / Sanya (South China Sea)
        sy = wc.analyze_water_context([108.8, 18.0, 110.2, 18.9])
        self.assertEqual(sy['scene_type'], 'coastal_ocean')
        self.assertIn('南海', sy['sea_names'])

        # Dalian (Bohai / Yellow Sea)
        dl = wc.analyze_water_context([120.8, 38.6, 123.2, 40.2])
        self.assertEqual(dl['scene_type'], 'coastal_ocean')

        # Hangzhou (deep inland extent + Hangzhou Bay / East China Sea + Qiandao Lake)
        hz = wc.analyze_water_context([118.23, 28.78, 121.47, 30.78])
        self.assertEqual(hz['scene_type'], 'coastal_ocean')
        self.assertTrue(hz['is_coastal'])
        self.assertIn('东海', hz['sea_names'])
        self.assertIn('千岛湖', hz['lake_names'])

    def test_inland_cities_detected_as_terrestrial(self):
        # Qingyang, Gansu (Loess Plateau inland)
        qy = wc.analyze_water_context([106.3, 35.2, 108.7, 37.2])
        self.assertEqual(qy['scene_type'], 'inland_terrestrial')
        self.assertFalse(qy['is_coastal'])
        self.assertLess(qy['ocean_ratio'], 0.05)
        self.assertEqual([b['name'] for b in qy['recommended_basemaps']], ['World Hillshade'])

        # Xi'an, Shaanxi
        xa = wc.analyze_water_context([108.1, 33.7, 109.8, 34.8])
        self.assertEqual(xa['scene_type'], 'inland_terrestrial')
        self.assertFalse(xa['is_coastal'])

        # Chengdu, Sichuan
        cd = wc.analyze_water_context([103.0, 30.1, 104.9, 31.4])
        self.assertEqual(cd['scene_type'], 'inland_terrestrial')

    def test_major_inland_lakes_trigger_water_rich_scene(self):
        # Qinghai Lake
        qh = wc.analyze_water_context([99.3, 36.4, 101.0, 37.4])
        self.assertEqual(qh['scene_type'], 'inland_water_rich')
        self.assertFalse(qh['is_coastal'])
        self.assertIn('青海湖', qh['lake_names'])
        self.assertGreaterEqual(qh['inland_water_ratio'], 0.05)
        self.assertEqual([b['name'] for b in qh['recommended_basemaps']],
                         ['World Topographic Map', 'World Hillshade'])

        # Lake Tai
        th = wc.analyze_water_context([119.6, 30.8, 120.8, 31.7])
        self.assertEqual(th['scene_type'], 'inland_water_rich')
        self.assertIn('太湖', th['lake_names'])

    def test_validation_and_deep_copy_cache(self):
        d1 = wc.load_water_index()
        d1['land_rings'].clear()
        d2 = wc.load_water_index()
        self.assertGreater(len(d2['land_rings']), 20)

        with self.assertRaises(wc.WaterContextError):
            wc.analyze_water_context([120, 36, 119, 37])
        with self.assertRaises(wc.WaterContextError):
            wc.analyze_water_context([119, 36, 120])
        with self.assertRaises(wc.WaterContextError):
            wc.analyze_water_context([119, 36, 120, 37], grid_size=4)
        with self.assertRaises(wc.WaterContextError):
            wc.recommend_basemaps('unknown_scene')

    def test_out_of_coverage_falls_back_safely(self):
        res = wc.analyze_water_context([-105.5, 39.5, -104.5, 40.5])
        self.assertFalse(res['in_coverage'])
        self.assertEqual(res['scene_type'], 'inland_terrestrial')

    def test_offline_hillshade_fallback_replaces_online_basemaps(self):
        res = wc.analyze_water_context(
            [119.3, 35.5, 121.3, 37.2],
            offline_hillshade_path='C:/offline/local_hs.tif',
        )
        self.assertEqual(res['scene_type'], 'coastal_ocean')
        self.assertEqual(len(res['recommended_basemaps']), 1)
        self.assertEqual(res['recommended_basemaps'][0]['url'], 'C:/offline/local_hs.tif')


if __name__ == '__main__':
    unittest.main()
