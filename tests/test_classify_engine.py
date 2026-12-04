"""Unit tests for the adaptive classification engine (T01)."""

import math
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from classify_engine import auto_breaks  # noqa: E402

try:  # NumPy is available in ArcGIS Pro but not required by the engine.
    import numpy as np
except ImportError:  # pragma: no cover - depends on the test machine
    np = None


def assert_contract(case, result, values=None):
    """Shared structural checks for every result."""
    for key in ('breaks', 'labels', 'method_used', 'skewness', 'capped'):
        case.assertIn(key, result)
    breaks, labels = result['breaks'], result['labels']
    case.assertGreaterEqual(len(breaks), 2)
    case.assertEqual(len(labels), len(breaks) - 1)
    case.assertTrue(all(a < b for a, b in zip(breaks, breaks[1:])))
    case.assertTrue(all(isinstance(label, str) and label for label in labels))
    case.assertIsInstance(result['method_used'], str)
    case.assertTrue(result['method_used'])
    case.assertIsInstance(result['skewness'], float)
    case.assertIsInstance(result['capped'], bool)
    if values is not None:
        case.assertLessEqual(breaks[0], min(values))
        case.assertGreaterEqual(breaks[-1], max(values))
        if not result['capped']:
            case.assertFalse(labels[-1].startswith('> '))


class ExtremeRightSkewTests(unittest.TestCase):
    def setUp(self):
        # Population-density style: a dense low core, a thin high tail, one very large maximum.
        self.values = ([0.0] * 20
                       + [1.0 + (i % 50) for i in range(700)]
                       + [50.0 + (i % 150) for i in range(240)]
                       + [500.0, 800.0, 1000.0, 1200.0, 3000.0, 8000.0, 20000.0])

    def test_population_uses_capped_log_ladder(self):
        result = auto_breaks(self.values, classes=7)
        assert_contract(self, result, self.values)
        self.assertEqual(result['method_used'], 'log_ladder_capped')
        self.assertTrue(result['capped'])
        self.assertGreater(result['skewness'], 3.0)
        self.assertEqual(result['breaks'][-1], max(self.values))
        self.assertEqual(result['breaks'][-2], 1000.0)
        self.assertEqual(result['labels'][-1], '> 1 000')
        self.assertIn('1 000', result['labels'][-2])
        self.assertNotIn('20 000', result['labels'][-1])
        self.assertTrue(all(not label.startswith('> ') for label in result['labels'][:-1]))

    def test_cap_keeps_a_limited_top_fraction(self):
        result = auto_breaks(self.values, classes=7)
        cap = result['breaks'][-2]
        above = sum(1 for value in self.values if value > cap)
        self.assertGreater(above, 0)
        self.assertLess(above, len(self.values) * 0.02)

    def test_forced_jenks_does_not_cap(self):
        result = auto_breaks(self.values, classes=7, method='jenks')
        assert_contract(self, result, self.values)
        self.assertEqual(result['method_used'], 'jenks')
        self.assertFalse(result['capped'])
        self.assertFalse(result['labels'][-1].startswith('> '))

    def test_zero_heavy_tail_is_not_split_into_slivers(self):
        values = [0] * 950 + [1] * 40 + [10000]
        result = auto_breaks(values, classes=7)
        assert_contract(self, result, values)
        self.assertTrue(result['capped'])
        self.assertEqual(result['breaks'][-1], 10000.0)
        self.assertGreater(result['breaks'][-2], 1.0)

    def test_positive_float_min_uses_clean_open_low_label(self):
        values = ([1.818412] * 30
                  + [20.0 + (i % 80) for i in range(600)]
                  + [200.0 + (i % 500) for i in range(250)]
                  + [1000.0, 2500.0, 5000.0, 10000.0, 28000.0])
        result = auto_breaks(values, classes=7)
        assert_contract(self, result, values)
        self.assertEqual(result['method_used'], 'log_ladder_capped')
        self.assertTrue(result['labels'][0].startswith('< '), result['labels'])
        self.assertNotIn('1.8184', result['labels'][0])


class OrdinaryDataTests(unittest.TestCase):
    def setUp(self):
        rng = random.Random(1234)
        self.values = [rng.gauss(100.0, 15.0) for _ in range(2000)]

    def test_normal_data_uses_tidy_natural_breaks(self):
        result = auto_breaks(self.values, classes=7)
        assert_contract(self, result, self.values)
        self.assertEqual(result['method_used'], 'jenks')
        self.assertFalse(result['capped'])
        self.assertEqual(len(result['labels']), 7)
        self.assertEqual(len(result['breaks']), 8)
        self.assertLess(abs(result['skewness']), 1.0)
        self.assertTrue(all('-' not in label for label in result['labels']))
        self.assertEqual(len(set(result['labels'])), len(result['labels']))

    def test_explicit_nice_method(self):
        result = auto_breaks(self.values, classes=5, method='nice')
        assert_contract(self, result, self.values)
        self.assertEqual(result['method_used'], 'nice')
        self.assertEqual(len(result['labels']), 5)
        self.assertFalse(result['capped'])

    def test_tiny_values_keep_readable_precision(self):
        values = [0.0001 + i * 0.00001 for i in range(20)]
        result = auto_breaks(values, classes=5)
        assert_contract(self, result, values)
        self.assertGreater(len(set(result['labels'])), 3)
        self.assertLess(result['breaks'][1], 0.001)


class SignedDataTests(unittest.TestCase):
    def setUp(self):
        self.values = ([-5.0 + i * 0.01 for i in range(500)]
                       + [0.01 + i * 0.01 for i in range(500)])

    def test_zero_is_forced_to_a_class_boundary(self):
        result = auto_breaks(self.values, classes=7)
        assert_contract(self, result, self.values)
        self.assertEqual(result['method_used'], 'zero_centered')
        self.assertTrue(any(abs(value) < 1e-12 for value in result['breaks']))
        index = next(i for i, value in enumerate(result['breaks']) if abs(value) < 1e-12)
        self.assertGreater(index, 0)
        self.assertLess(index, len(result['breaks']) - 1)
        self.assertTrue(any('-' in label for label in result['labels'][:index]))
        self.assertTrue(any('-' not in label for label in result['labels'][index:]))

    def test_no_label_mixes_signs(self):
        result = auto_breaks(self.values, classes=7)
        index = next(i for i, value in enumerate(result['breaks']) if abs(value) < 1e-12)
        for label in result['labels'][:index]:
            self.assertNotIn('0\u2013', label)
        for label in result['labels'][index:]:
            self.assertNotIn('\u20130', label)

    def test_forced_log_rejects_negative_data(self):
        with self.assertRaises(ValueError):
            auto_breaks(self.values, classes=5, method='log')


class BoundaryAndInputTests(unittest.TestCase):
    def test_constant_data(self):
        result = auto_breaks([42.0] * 100)
        self.assertEqual(result['breaks'], [42.0, 42.0])
        self.assertEqual(result['labels'], ['= 42'])
        self.assertEqual(result['method_used'], 'constant')
        self.assertEqual(result['skewness'], 0.0)
        self.assertFalse(result['capped'])

    def test_zero_constant(self):
        result = auto_breaks([0.0] * 50)
        self.assertEqual(result['labels'], ['= 0'])
        self.assertEqual(result['method_used'], 'constant')

    def test_single_class(self):
        result = auto_breaks([1, 2, 3, 4], classes=1)
        self.assertEqual(result['breaks'], [1.0, 4.0])
        self.assertEqual(len(result['labels']), 1)

    def test_empty_and_non_finite_input(self):
        for values in ([], [float('nan')], [None], [float('inf')], ['x'], ['x', None]):
            with self.assertRaises(ValueError):
                auto_breaks(values)

    def test_invalid_method_and_class_count(self):
        with self.assertRaises(ValueError):
            auto_breaks([1, 2, 3], method='bogus')
        with self.assertRaises(ValueError):
            auto_breaks([1, 2, 3], classes=0)
        with self.assertRaises(ValueError):
            auto_breaks([1, 2, 3], classes=-2)

    def test_method_names_are_case_insensitive(self):
        result = auto_breaks([1, 2, 3, 4, 5], classes=2, method=' AUTO ')
        self.assertIn(result['method_used'], ('jenks', 'zero_centered'))

    def test_non_finite_values_are_ignored(self):
        result = auto_breaks([None, 1.0, float('nan'), 2.0, float('inf'), 3.0], classes=2)
        assert_contract(self, result, [1.0, 2.0, 3.0])
        self.assertEqual(result['breaks'][0], 1.0)
        self.assertEqual(result['breaks'][-1], 3.0)

    def test_generator_and_nested_values(self):
        result = auto_breaks((value for value in [1.0, 2.0, 3.0, 4.0]), classes=2)
        assert_contract(self, result, [1.0, 2.0, 3.0, 4.0])
        result = auto_breaks([[1.0, 2.0], [3.0, 4.0]], classes=2)
        assert_contract(self, result, [1.0, 2.0, 3.0, 4.0])

    @unittest.skipUnless(np is not None, 'NumPy is not installed')
    def test_numpy_arrays(self):
        values = np.array([1.0, np.nan, 2.0, np.inf, 3.0, 4.0])
        result = auto_breaks(values, classes=2)
        assert_contract(self, result, [1.0, 2.0, 3.0, 4.0])

    @unittest.skipUnless(np is not None, 'NumPy is not installed')
    def test_two_dimensional_numpy_array(self):
        values = np.arange(12, dtype=float).reshape(3, 4)
        result = auto_breaks(values, classes=3)
        assert_contract(self, result, list(range(12)))


if __name__ == '__main__':
    unittest.main()
