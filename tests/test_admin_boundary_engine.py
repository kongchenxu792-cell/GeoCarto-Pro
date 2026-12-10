"""Regression tests for the offline prefecture-level registry (T32).

The public engine must resolve every one of the 333 prefecture-level divisions
(293 prefecture-level cities + 30 autonomous prefectures + 7 prefectures + 3 leagues)
from its Chinese name or common short form without touching the network or GDAL.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from geocarto_pro import admin_boundary_engine as ab  # noqa: E402


class StaticPrefectureRegistryTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.cache = Path(self._temporary.name) / "cache"

    def test_registry_covers_all_333_prefecture_level_units(self):
        provinces = [entry for entry in ab.STATIC_REGIONS if entry[0] % 10000 == 0]
        prefectures = [entry for entry in ab.STATIC_REGIONS if entry[0] % 10000 != 0]
        self.assertEqual(len(provinces), 34)
        self.assertEqual(len(prefectures), 333)
        self.assertEqual(len(ab.STATIC_REGIONS), 367)
        self.assertEqual(len({entry[0] for entry in ab.STATIC_REGIONS}), 367)

    def test_prefecture_counts_by_province(self):
        expected = {
            13: 11, 14: 11, 15: 12, 21: 14, 22: 9, 23: 13, 32: 13, 33: 11,
            34: 16, 35: 9, 36: 11, 37: 16, 41: 17, 42: 13, 43: 14, 44: 21,
            45: 14, 46: 4, 51: 21, 52: 9, 53: 16, 54: 7, 61: 10, 62: 14,
            63: 8, 64: 5, 65: 14,
        }
        actual = {}
        for adcode, _name, _aliases in ab.STATIC_REGIONS:
            if adcode % 10000:
                prefix = adcode // 10000
                actual[prefix] = actual.get(prefix, 0) + 1
        self.assertEqual(actual, expected)

    def test_required_examples_resolve_offline(self):
        cases = {
            "茂名市": 440900, "茂名": 440900,
            "延安市": 610600, "延安": 610600,
            "三亚市": 460200, "三亚": 460200,
            "大理白族自治州": 532900, "大理": 532900,
            "喀什地区": 653100, "喀什": 653100,
        }
        for query, expected in cases.items():
            resolved = ab.resolve_region(query, cache_dir=self.cache)
            self.assertEqual(resolved["adcode"], expected, query)
            self.assertEqual(resolved["level"], "city", query)

    def test_multiple_provinces_and_all_division_types(self):
        cases = {
            "唐山市": 130200, "包头市": 150200, "大连市": 210200,
            "苏州市": 320500, "温州市": 330300, "芜湖市": 340200,
            "泉州市": 350500, "赣州市": 360700, "烟台市": 370600,
            "洛阳市": 410300, "宜昌市": 420500, "衡阳市": 430400,
            "珠海市": 440400, "桂林市": 450300, "绵阳市": 510700,
            "遵义市": 520300, "曲靖市": 530300, "日喀则市": 540200,
            "宝鸡市": 610300, "天水市": 620500, "海东市": 630200,
            "吴忠市": 640300, "克拉玛依市": 650200,
            "延边朝鲜族自治州": 222400, "恩施土家族苗族自治州": 422800,
            "湘西土家族苗族自治州": 433100, "阿坝藏族羌族自治州": 513200,
            "黔东南苗族侗族自治州": 522600, "临夏回族自治州": 622900,
            "海西蒙古族藏族自治州": 632800, "伊犁哈萨克自治州": 654000,
            "大兴安岭地区": 232700, "阿里地区": 542500, "阿克苏地区": 652900,
            "和田地区": 653200, "塔城地区": 654200, "阿勒泰地区": 654300,
            "兴安盟": 152200, "锡林郭勒盟": 152500, "阿拉善盟": 152900,
        }
        for query, expected in cases.items():
            self.assertEqual(ab.resolve_region(query, cache_dir=self.cache)["adcode"],
                             expected, query)

    def test_every_prefecture_name_and_short_form_resolves(self):
        for adcode, name, aliases in ab.STATIC_REGIONS:
            if adcode % 10000 == 0:
                continue
            self.assertEqual(ab.resolve_region(name, cache_dir=self.cache)["adcode"],
                             adcode, name)
            for alias in aliases:
                resolved = ab.resolve_region(alias, cache_dir=self.cache)["adcode"]
                if name == "吉林市" and alias == "吉林":
                    # The province short form wins the deliberate "吉林" collision.
                    self.assertEqual(resolved, 220000)
                else:
                    self.assertEqual(resolved, adcode, "%s -> %s" % (name, alias))

    def test_province_collision_is_explicit_and_unambiguous(self):
        self.assertEqual(ab.resolve_region("吉林", cache_dir=self.cache)["adcode"], 220000)
        self.assertEqual(ab.resolve_region("吉林市", cache_dir=self.cache)["adcode"], 220200)
        self.assertEqual(ab.resolve_region("海南", cache_dir=self.cache)["adcode"], 460000)
        self.assertEqual(ab.resolve_region("海南州", cache_dir=self.cache)["adcode"], 632500)

    def test_unknown_region_error_mentions_the_expanded_table(self):
        with self.assertRaises(ab.AdminBoundaryError) as caught:
            ab.resolve_region("火星市", cache_dir=self.cache)
        self.assertIn("333", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
