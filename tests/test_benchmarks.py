"""Tests for the T08 thesis benchmarks and the MCP layout tool integration."""

import csv
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import benchmark_experiments as bench  # noqa: E402


CLASSIFICATION_RESULT = None
LAYOUT_RESULT = None


def classification_result():
    global CLASSIFICATION_RESULT
    if CLASSIFICATION_RESULT is None:
        CLASSIFICATION_RESULT = bench.benchmark_classifiers(seed=42, classes=7)
    return CLASSIFICATION_RESULT


def layout_result():
    global LAYOUT_RESULT
    if LAYOUT_RESULT is None:
        LAYOUT_RESULT = bench.benchmark_layout_optimizer()
    return LAYOUT_RESULT


class MetricFormulaTests(unittest.TestCase):
    def test_gvf_hand_calculation(self):
        # SDAM = 82, SDCM = 0.5 + 0.5 = 1 -> 1 - 1/82.
        score = bench.gvf([0, 1, 9, 10], [0, 5, 10])
        self.assertAlmostEqual(score, 1.0 - 1.0 / 82.0, places=9)
        self.assertAlmostEqual(bench.gvf([0, 1, 2, 3], [0, 2, 4]), 0.8, places=9)

    def test_gvf_constant_and_single_class(self):
        self.assertEqual(bench.gvf([5.0, 5.0, 5.0], [5.0, 5.0]), 1.0)
        # One class has SDCM == SDAM, so GVF is 0; the point is that it does not divide by zero.
        self.assertEqual(bench.gvf([1.0, 2.0, 3.0], [1.0, 3.0]), 0.0)

    def test_gvf_is_clamped(self):
        for values, breaks in (([1, 2, 3], [0, 2, 4]), ([0, 100], [0, 50, 100]),
                               ([-5, 0, 5], [-5, 0, 5])):
            self.assertGreaterEqual(bench.gvf(values, breaks), 0.0)
            self.assertLessEqual(bench.gvf(values, breaks), 1.0)

    def test_entropy_equal_two_classes(self):
        self.assertAlmostEqual(bench.norm_entropy([0, 0, 1, 1], [0, 0.5, 1]), 1.0, places=9)

    def test_entropy_hand_skewed(self):
        expected = -(0.75 * math.log2(0.75) + 0.25 * math.log2(0.25))
        self.assertAlmostEqual(bench.norm_entropy([0, 0, 0, 1], [0, 0.5, 1]), expected, places=9)

    def test_entropy_three_equal_classes(self):
        self.assertAlmostEqual(bench.norm_entropy([0, 1, 2], [0, 1, 2, 3]), 1.0, places=9)

    def test_entropy_constant_and_single_class(self):
        self.assertEqual(bench.norm_entropy([4, 4, 4], [4, 4]), 0.0)
        self.assertEqual(bench.norm_entropy([0, 5, 10], [0, 10]), 0.0)

    def test_entropy_is_clamped(self):
        for values, breaks in (([0, 1, 2, 3], [0, 1, 2, 3, 4]),
                               ([0, 0, 0, 1], [0, 0.5, 1]),
                               ([5, 5, 5], [5, 5])):
            self.assertGreaterEqual(bench.norm_entropy(values, breaks), 0.0)
            self.assertLessEqual(bench.norm_entropy(values, breaks), 1.0)

    def test_zero_split_exact_zero(self):
        self.assertIs(bench.zero_split_ok([-1.0, 1.0], [-1.0, 0.0, 1.0]), True)

    def test_zero_split_missing_zero(self):
        self.assertIs(bench.zero_split_ok([-1.0, 1.0], [-1.0, 1.0]), False)

    def test_zero_split_non_signed_is_none(self):
        self.assertIsNone(bench.zero_split_ok([0.0, 1.0, 2.0], [0.0, 1.0, 2.0]))

    def test_readability_capped_tail_beats_huge_tail(self):
        population = bench.build_sample('population_right_skew')
        capped = bench.readability_score(
            population,
            [0, 10, 25, 50, 100, 200, 500, 1000, 20000],
            ['< 10', '10–25', '25–50', '50–100', '100–200', '200–500',
             '500–1 000', '> 1 000'],
        )
        uncapped = bench.readability_score(
            population,
            [0, 1000, 2000, 3000, 4000, 5000, 6000, 20000],
            ['0–1 000', '1 000–2 000', '2 000–3 000', '3 000–4 000',
             '4 000–5 000', '5 000–6 000', '6 000–20 000'],
        )
        self.assertGreater(capped, uncapped)
        self.assertEqual(capped, 100.0)

    def test_readability_range_and_duplicate_labels(self):
        score = bench.readability_score([0, 1, 2, 3], [0, 2, 4], ['A', 'A'])
        self.assertGreaterEqual(score, 0.0)
        self.assertLessEqual(score, 100.0)
        unique = bench.readability_score([0, 1, 2, 3], [0, 2, 4], ['A', 'B'])
        self.assertGreater(unique, score)


class SampleTests(unittest.TestCase):
    def test_all_samples_have_expected_size(self):
        for name in bench.SAMPLE_NAMES:
            values = bench.build_sample(name, seed=42)
            self.assertEqual(len(values), 2000, name)
            self.assertTrue(np.all(np.isfinite(values)), name)

    def test_population_is_right_skewed_with_extremes(self):
        values = bench.build_sample('population_right_skew')
        self.assertIn(0.0, values)
        self.assertEqual(float(values.max()), 20000.0)
        mean = float(values.mean())
        self.assertGreater(mean, float(np.median(values)))
        self.assertLess(float(np.quantile(values, 0.99)) / float(values.max()), 0.35)

    def test_dem_range(self):
        values = bench.build_sample('dem_normal')
        self.assertEqual(float(values.min()), 850.0)
        self.assertEqual(float(values.max()), 2100.0)
        self.assertTrue(1000 < float(values.mean()) < 2000)

    def test_gwr_is_signed_and_asymmetric(self):
        values = bench.build_sample('gwr_signed')
        self.assertLess(float(values.min()), 0.0)
        self.assertGreater(float(values.max()), 0.0)
        self.assertGreater(abs(float(values[values > 0].mean())),
                           abs(float(values[values < 0].mean())))

    def test_nightlight_is_zero_inflated(self):
        values = bench.build_sample('nightlight_zero_inflated')
        self.assertGreaterEqual(float(np.mean(values <= 2.0)), 0.80)
        self.assertGreater(float(values.max()), 500.0)

    def test_seed_is_deterministic(self):
        first = bench.build_sample('population_right_skew', seed=42)
        second = bench.build_sample('population_right_skew', seed=42)
        different = bench.build_sample('population_right_skew', seed=43)
        self.assertTrue(np.array_equal(first, second))
        self.assertFalse(np.array_equal(first, different))


class ClassifierBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = classification_result()

    def test_row_count_methods_and_samples(self):
        self.assertEqual(len(self.result['rows']), 20)
        self.assertEqual(self.result['methods'], list(bench.CLASSIFICATION_METHODS))
        self.assertEqual({row['sample'] for row in self.result['rows']},
                         set(bench.SAMPLE_NAMES))
        self.assertEqual({row['method'] for row in self.result['rows']},
                         set(bench.CLASSIFICATION_METHODS))

    def test_metrics_are_in_range_and_labels_match_breaks(self):
        for row in self.result['rows']:
            self.assertGreaterEqual(row['gvf'], 0.0)
            self.assertLessEqual(row['gvf'], 1.0)
            self.assertGreaterEqual(row['norm_entropy'], 0.0)
            self.assertLessEqual(row['norm_entropy'], 1.0)
            self.assertGreaterEqual(row['readability_score'], 0.0)
            self.assertLessEqual(row['readability_score'], 100.0)
            self.assertEqual(len(row['labels']), row['break_count'])

    def test_zero_split_only_on_signed_sample(self):
        for row in self.result['rows']:
            if row['sample'] == 'gwr_signed':
                self.assertIsNotNone(row['zero_split_ok'])
            else:
                self.assertIsNone(row['zero_split_ok'])

    def test_auto_splits_gwr_at_zero(self):
        row = next(row for row in self.result['rows']
                   if row['sample'] == 'gwr_signed' and row['method'] == 'auto')
        self.assertTrue(row['zero_split_ok'])
        self.assertTrue(any(abs(value) < 1e-12 for value in row['breaks']))

    def test_jenks_uses_t01_jenks(self):
        row = next(row for row in self.result['rows']
                   if row['sample'] == 'dem_normal' and row['method'] == 'jenks')
        self.assertEqual(row['method_used'], 'jenks')

    def test_summary_and_best_method(self):
        summary = self.result['summary']
        self.assertEqual(len(summary['by_method']), 5)
        self.assertEqual(summary['best_method_by_readability'], 'auto')
        for item in summary['by_method']:
            self.assertGreaterEqual(item['mean_gvf'], 0.0)
            self.assertLessEqual(item['mean_gvf'], 1.0)
            self.assertGreaterEqual(item['mean_readability_score'], 0.0)
            self.assertLessEqual(item['mean_readability_score'], 100.0)

    def test_auto_population_readability_beats_equal_interval(self):
        auto = next(row for row in self.result['rows']
                    if row['sample'] == 'population_right_skew' and row['method'] == 'auto')
        equal = next(row for row in self.result['rows']
                     if row['sample'] == 'population_right_skew'
                     and row['method'] == 'equal_interval')
        self.assertGreater(auto['readability_score'], equal['readability_score'])


class LayoutBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = layout_result()

    def test_seven_regions(self):
        self.assertEqual(len(self.result['records']), 7)
        self.assertEqual({record['region'] for record in self.result['records']},
                         set(bench.REGION_NAMES))

    def test_optimized_is_never_worse_than_baseline(self):
        for record in self.result['records']:
            self.assertLessEqual(record['optimized_overlap_ratio'],
                                 record['baseline_overlap_ratio'] + 1e-12,
                                 record['region'])
        self.assertTrue(self.result['summary']['all_optimized_not_worse'])

    def test_all_layouts_pass_t04_qa(self):
        for record in self.result['records']:
            self.assertTrue(record['qa_passed'], record['region'])
            self.assertEqual(record['qa_score'], 100.0)
        self.assertTrue(self.result['summary']['all_qa_passed'])

    def test_records_are_complete_and_json_safe(self):
        required = {
            'region', 'geometry_type', 'aspect_ratio', 'baseline_overlap_ratio',
            'optimized_overlap_ratio', 'overlap_reduction', 'relative_reduction_pct',
            'fill_ratio', 'shift_ratio', 'elapsed_ms', 'qa_passed', 'qa_score',
        }
        for record in self.result['records']:
            self.assertTrue(required.issubset(record), record['region'])
            self.assertEqual(len(record['shift_ratio']), 2)
        json.dumps(self.result, ensure_ascii=False)

    def test_summary_means(self):
        summary = self.result['summary']
        self.assertGreaterEqual(summary['mean_baseline_overlap_ratio'], 0.0)
        self.assertLessEqual(summary['mean_optimized_overlap_ratio'],
                             summary['mean_baseline_overlap_ratio'])
        self.assertGreaterEqual(summary['mean_relative_reduction_pct'], 0.0)
        self.assertGreater(summary['mean_elapsed_ms'], 0.0)
        self.assertEqual(summary['region_count'], 7)

    def test_extra_extreme_geometries_are_exercised(self):
        by_region = {record['region']: record for record in self.result['records']}
        self.assertIn(by_region['sw_ne_diagonal']['geometry_type'], ('diagonal', 'multi_part'))
        self.assertIn(by_region['dumbbell']['geometry_type'], ('multi_part', 'compact', 'wide'))


class StorageBenchmarkTests(unittest.TestCase):
    def test_default_baseline_and_values(self):
        result = bench.benchmark_storage_comparison()
        self.assertEqual(result['baseline_mb'], 51200.0)
        self.assertEqual(len(result['records']), 5)
        by_name = {record['name']: record for record in result['records']}
        self.assertEqual(by_name['qingyang_dem30_local']['size_mb'], 3.13)
        self.assertEqual(by_name['qingyang_dem30_local']['cold_seconds'], 10.67)
        self.assertEqual(by_name['qingyang_dem30_local']['warm_ms'], 3.42)
        self.assertEqual(by_name['qingyang_esa10_local']['size_mb'], 0.23)

    def test_storage_reduction_and_speedup(self):
        result = bench.benchmark_storage_comparison()
        by_name = {record['name']: record for record in result['records']}
        dem = by_name['qingyang_dem30_local']
        self.assertAlmostEqual(dem['storage_reduction_pct'],
                               (51200.0 - 3.13) / 51200.0 * 100.0, places=4)
        self.assertAlmostEqual(dem['cache_speedup_x'], 10.67 * 1000.0 / 3.42, places=2)
        self.assertGreater(dem['storage_reduction_pct'], 99.0)
        self.assertGreater(dem['cache_speedup_x'], 2000.0)

    def test_default_summary_thresholds(self):
        summary = bench.benchmark_storage_comparison()['summary']
        self.assertTrue(summary['all_storage_reduction_gt_99'])
        self.assertTrue(summary['all_cache_speedup_gt_2000'])
        self.assertGreater(summary['best_storage_reduction_pct'], 99.0)
        self.assertGreater(summary['best_cache_speedup_x'], 2000.0)

    def test_custom_records(self):
        result = bench.benchmark_storage_comparison([
            {'name': 'local', 'size_mb': 100.0, 'is_baseline': True},
            {'name': 'cloud', 'size_mb': 0.5, 'cold_seconds': 10.0, 'warm_ms': 1.0},
        ])
        cloud = result['records'][1]
        self.assertAlmostEqual(cloud['storage_reduction_pct'], 99.5, places=6)
        self.assertAlmostEqual(cloud['cache_speedup_x'], 10000.0, places=6)
        self.assertTrue(result['summary']['all_storage_reduction_gt_99'])

    def test_invalid_records(self):
        with self.assertRaises(ValueError):
            bench.benchmark_storage_comparison([])
        with self.assertRaises(ValueError):
            bench.benchmark_storage_comparison([{'name': 'x', 'size_mb': 0}])
        with self.assertRaises(ValueError):
            bench.benchmark_storage_comparison([{'name': 'x', 'size_mb': 1, 'warm_ms': 0}])


class ReportExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.output = Path(cls.temp.name)
        cls.result = bench.run_all_benchmarks(cls.output, seed=42)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def _read_csv(self, name):
        with open(self.output / name, 'r', encoding='utf-8', newline='') as handle:
            reader = csv.DictReader(handle)
            return reader.fieldnames, list(reader)

    def test_all_artifacts_exist(self):
        for name in ('exp1_classification.csv', 'exp2_layout.csv', 'exp3_storage.csv',
                     'benchmark_report.md'):
            self.assertTrue((self.output / name).exists(), name)
            self.assertIn(name, self.result['artifacts'])

    def test_csv_headers_and_row_counts(self):
        for name, headers, count in (
                ('exp1_classification.csv', bench.CSV_HEADERS['classification'], 20),
                ('exp2_layout.csv', bench.CSV_HEADERS['layout'], 7),
                ('exp3_storage.csv', bench.CSV_HEADERS['storage'], 5)):
            actual_headers, rows = self._read_csv(name)
            self.assertEqual(tuple(actual_headers), headers, name)
            self.assertEqual(len(rows), count, name)
            for header in headers:
                self.assertTrue(any(row[header] != '' for row in rows), (name, header))

    def test_csv_values_are_parseable(self):
        _, rows = self._read_csv('exp2_layout.csv')
        for row in rows:
            float(row['baseline_overlap_ratio'])
            float(row['optimized_overlap_ratio'])
            float(row['qa_score'])
            self.assertIn(row['qa_passed'], ('true', 'false'))

    def test_markdown_has_three_tables_with_aligned_columns(self):
        text = (self.output / 'benchmark_report.md').read_text(encoding='utf-8')
        self.assertIn('## 实验 1', text)
        self.assertIn('## 实验 2', text)
        self.assertIn('## 实验 3', text)
        lines = text.splitlines()
        separator_lines = [line for line in lines if line.strip().startswith('| --- |')]
        self.assertEqual(len(separator_lines), 3)
        table_headers = [line for line in lines if line.startswith('| sample |')
                         or line.startswith('| region |') or line.startswith('| name |')]
        self.assertEqual(len(table_headers), 3)
        widths = {len(line.split('|')) - 2 for line in table_headers}
        self.assertEqual(widths, {10, 12, 6})

    def test_markdown_summary(self):
        text = (self.output / 'benchmark_report.md').read_text(encoding='utf-8')
        self.assertIn('核心结论摘要', text)
        self.assertIn('分级实验', text)
        self.assertIn('布局实验', text)
        self.assertIn('存储实验', text)
        self.assertIn('T04 QA 全部通过=是', text)

    def test_run_without_output_dir(self):
        result = bench.run_all_benchmarks(None, seed=42)
        self.assertEqual(result['artifacts'], {})
        self.assertIn('## 实验 2', result['report_markdown'])

    def test_output_dir_must_be_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'file.txt'
            path.write_text('x', encoding='utf-8')
            with self.assertRaises(ValueError):
                bench.run_all_benchmarks(path, seed=42)

    def test_cli_subprocess(self):
        with tempfile.TemporaryDirectory() as folder:
            completed = subprocess.run(
                [sys.executable, str(ROOT / 'scripts' / 'benchmark_experiments.py'),
                 '--out', folder],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            for name in ('exp1_classification.csv', 'exp2_layout.csv',
                         'exp3_storage.csv', 'benchmark_report.md'):
                self.assertTrue((Path(folder) / name).exists(), name)

    def test_package_import_from_repository_root(self):
        code = (
            'import json\n'
            'from scripts import benchmark_experiments as b\n'
            'print(json.dumps({\n'
            '  "sample": len(b.build_sample("dem_normal")),\n'
            '  "baseline": b.benchmark_storage_comparison()["baseline_mb"],\n'
            '  "speedup": b.benchmark_storage_comparison()["summary"]["best_cache_speedup_x"],\n'
            '}))\n'
        )
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        completed = subprocess.run(
            [sys.executable, '-c', code], cwd=str(ROOT), env=env,
            capture_output=True, text=True, encoding='utf-8', timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(payload['sample'], 2000)
        self.assertEqual(payload['baseline'], 51200.0)
        self.assertGreater(payload['speedup'], 2000.0)


if __name__ == '__main__':
    unittest.main()
