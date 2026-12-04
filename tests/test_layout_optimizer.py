"""Unit tests for the adaptive anti-collision layout optimizer (T05).

Pure NumPy: every sample region, the baseline invariant, the union-mask overlap statistics, the
viewport clamping, the T04 ``run_map_qa`` hand-over and the < 150 ms budget are checked offline.
"""
import math
import random
import re
import sys
import time
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import layout_optimizer as lo  # noqa: E402
from map_qa_checker import run_map_qa  # noqa: E402

FRAME = lo.DEFAULT_FRAME_RECT
KINDS = lo.GEOMETRY_TYPES
RESULTS = {}
QA_STATUS = {}


def setUpModule():
    """One optimization per sample kind shared by the whole module (each takes ~25 ms)."""
    for kind in KINDS:
        result = lo.optimize_journal_layout(lo.sample_region_polygons(kind))
        RESULTS[kind] = result
        QA_STATUS[kind] = {check['id']: check for check in run_map_qa({'export_dpi': 300},
                                                                       result['qa_layout_meta'])['checks']}


def to_frame(point, extent):
    """Map a map coordinate to page mm inside FRAME for the given data extent."""
    xmin, ymin, xmax, ymax = extent
    return (FRAME[0] + (point[0] - xmin) / (xmax - xmin) * FRAME[2],
            FRAME[1] + (point[1] - ymin) / (ymax - ymin) * FRAME[3])


def assert_study_area_in_frame(case, mbr, extent, margin_fraction=lo.MIN_EDGE_FRACTION):
    """Every corner of the mbr lies inside FRAME with the 2 % edge margin."""
    low_x = FRAME[0] + margin_fraction * FRAME[2]
    high_x = FRAME[0] + (1.0 - margin_fraction) * FRAME[2]
    low_y = FRAME[1] + margin_fraction * FRAME[3]
    high_y = FRAME[1] + (1.0 - margin_fraction) * FRAME[3]
    for x in mbr[::2]:
        for y in mbr[1::2]:
            px, py = to_frame((x, y), extent)
            case.assertGreaterEqual(px + 1e-6, low_x)
            case.assertLessEqual(px - 1e-6, high_x)
            case.assertGreaterEqual(py + 1e-6, low_y)
            case.assertLessEqual(py - 1e-6, high_y)


def assert_layout_is_legal(case, placements, margin=6.0, frame=FRAME):
    """The four elements keep >= 2 mm from each other and sit inside ``frame`` with ``margin``."""
    rects = {name: placements[name]['rect'] for name in lo.ELEMENTS}
    names = list(rects)
    for index, a in enumerate(names):
        case.assertTrue(lo._inside(rects[a], frame, margin), '%s outside the frame: %r' % (a, rects[a]))
        for b in names[index + 1:]:
            case.assertTrue(lo._pair_legal([(None, None, None, rects[a])], [(None, None, None, rects[b])],
                                           lo.MIN_ELEMENT_GAP)[0, 0], '%s and %s are closer than 2 mm' % (a, b))


def random_regions(count, seed=11):
    """Seeded multi-part blobs of varied shape."""
    generator = random.Random(seed)
    regions = []
    for _ in range(count):
        rings = []
        for _ in range(generator.randint(1, 8)):
            centre_x, centre_y = generator.uniform(0, 3e5), generator.uniform(0, 3e5)
            radius = generator.uniform(1e4, 1.6e5)
            angles = np.linspace(0.0, 2.0 * np.pi, generator.randint(4, 36), endpoint=False)
            radii = radius * (1.0 + 0.3 * np.sin(generator.randint(2, 6) * angles + generator.uniform(0, 6)))
            squash = generator.uniform(0.4, 1.6)
            rings.append([(centre_x + radii[k] * squash * math.cos(angles[k]),
                           centre_y + radii[k] * math.sin(angles[k])) for k in range(len(angles))])
        regions.append(rings)
    return regions


# ==============================================================================================
# Sample regions
# ==============================================================================================
class SampleRegionTests(unittest.TestCase):
    def test_each_sample_is_classified_as_its_kind(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                analysis = lo.analyze_geometry(lo.sample_region_polygons(kind))
                self.assertEqual(analysis['geometry_type'], kind)

    def test_sample_shapes_have_the_expected_proportions(self):
        diagonal = lo.analyze_geometry(lo.sample_region_polygons('diagonal'))
        self.assertGreaterEqual(diagonal['diagonal_corr'], 0.6)
        wide = lo.analyze_geometry(lo.sample_region_polygons('wide'))
        self.assertGreaterEqual(wide['aspect_ratio'], lo.WIDE_ASPECT_MIN)
        self.assertLess(wide['diagonal_corr'], lo.DIAGONAL_CORR_MIN)
        tall = lo.analyze_geometry(lo.sample_region_polygons('tall'))
        self.assertLessEqual(tall['aspect_ratio'], lo.TALL_ASPECT_MAX)
        self.assertLess(tall['diagonal_corr'], lo.DIAGONAL_CORR_MIN)
        compact = lo.analyze_geometry(lo.sample_region_polygons('compact'))
        self.assertTrue(lo.TALL_ASPECT_MAX < compact['aspect_ratio'] < lo.WIDE_ASPECT_MIN)
        self.assertLess(compact['diagonal_corr'], lo.DIAGONAL_CORR_MIN)
        multi = lo.analyze_geometry(lo.sample_region_polygons('multi_part'))
        self.assertEqual(multi['part_count'], 9)

    def test_samples_are_deterministic_lists_of_rings(self):
        for kind in KINDS:
            first, second = lo.sample_region_polygons(kind), lo.sample_region_polygons(kind)
            self.assertEqual(first, second)
            self.assertIsInstance(first, list)
            self.assertTrue(all(isinstance(ring, list) and len(ring) >= 3 for ring in first))
            self.assertTrue(all(len(point) == 2 for ring in first for point in ring))

    def test_unknown_kind_is_rejected(self):
        for bad in ('square', '', None, 3):
            with self.assertRaises(lo.LayoutInputError, msg=repr(bad)):
                lo.sample_region_polygons(bad)
        self.assertEqual(len(lo.sample_region_polygons(' Compact ')[0]), 72)


# ==============================================================================================
# analyze_geometry
# ==============================================================================================
class AnalyzeGeometryTests(unittest.TestCase):
    def test_contract_keys_and_value_ranges(self):
        required = ('mbr', 'aspect_ratio', 'part_count', 'centroid_norm', 'diagonal_corr', 'geometry_type',
                    'corner_empty_scores', 'occupancy_grid')
        for kind in KINDS:
            analysis = lo.analyze_geometry(lo.sample_region_polygons(kind))
            for key in required:
                self.assertIn(key, analysis)
            min_x, min_y, max_x, max_y = analysis['mbr']
            self.assertLess(min_x, max_x)
            self.assertLess(min_y, max_y)
            self.assertAlmostEqual(analysis['aspect_ratio'], (max_x - min_x) / (max_y - min_y))
            self.assertIsInstance(analysis['part_count'], int)
            self.assertGreaterEqual(analysis['part_count'], 1)
            cx, cy = analysis['centroid_norm']
            self.assertTrue(0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0)
            self.assertTrue(0.0 <= analysis['diagonal_corr'] <= 1.0)
            self.assertEqual(set(analysis['corner_empty_scores']), {'TL', 'TR', 'BL', 'BR'})
            for score in analysis['corner_empty_scores'].values():
                self.assertTrue(0.0 <= score <= 1.0)
            grid = analysis['occupancy_grid']
            self.assertIsInstance(grid, np.ndarray)
            self.assertEqual(grid.shape, (80, 80))
            self.assertIn(grid.dtype.kind, ('b', 'u', 'i'))
            self.assertGreater(grid.sum(), 0)

    def test_accepts_every_documented_input_form(self):
        rings = lo.sample_region_polygons('compact')
        bbox = lo.analyze_geometry(rings)['mbr']
        nested = lo.analyze_geometry(rings)
        single = lo.analyze_geometry(rings[0])
        as_array = lo.analyze_geometry(np.array(rings[0]))
        as_bbox = lo.analyze_geometry(bbox)
        self.assertEqual(nested['mbr'], single['mbr'])
        self.assertEqual(single['mbr'], as_array['mbr'])
        self.assertAlmostEqual(nested['aspect_ratio'], single['aspect_ratio'])
        self.assertEqual(as_bbox['part_count'], 1)
        self.assertEqual(as_bbox['mbr'], tuple(float(value) for value in bbox))
        closed = [rings[0] + [rings[0][0]]]
        self.assertEqual(lo.analyze_geometry(closed)['mbr'], nested['mbr'])
        self.assertEqual(lo.analyze_geometry(tuple(rings[0]))['mbr'], nested['mbr'])
        multi = lo.analyze_geometry(lo.sample_region_polygons('multi_part'))
        self.assertEqual(multi['part_count'], 9)

    def test_rejects_empty_and_malformed_input(self):
        bad_inputs = ([], (), None, 'polygon', 42, [[(0, 0), (1, 1)]], [(0, 0), (1, 1)],
                      [(0, 0, 0), (1, 1, 1), (2, 2, 2)], [(0, 0), (1, 'a'), (2, 2)],
                      [[(0, 0)], [(1, 1), (2, 2), (3, 3)]], [None, (1, 1), (2, 2)],
                      [(0, 0, 0, 1)], [(0, 0, 1, 0)])
        for bad in bad_inputs:
            with self.assertRaises(lo.LayoutInputError, msg=repr(bad)):
                lo.analyze_geometry(bad)

    def test_rejects_degenerate_rings(self):
        degenerate = (
            [[(0, 0), (1, 0), (2, 0)]],                       # collinear
            [[(0, 0), (1, 1), (2, 2), (3, 3)]],               # collinear, more points
            [[(5, 5), (5, 5), (5, 5)]],                       # all identical
            [[(0, 0), (1, 1), (0, 0)]],                     # repeated closing point leaves 2 points
            [[(0, 0), (float('nan'), 1), (1, 1)]],            # NaN
            [[(0, 0), (float('inf'), 1), (1, 1)]],            # Inf
            [[(0, 0), (1, 0), (1, 1)], [(2, 2), (3, 3), (4, 4)]],  # one good ring, one degenerate
        )
        for rings in degenerate:
            with self.assertRaises(lo.LayoutInputError, msg=repr(rings)):
                lo.analyze_geometry(rings)

    def test_invalid_frame_and_grid_parameters(self):
        rings = lo.sample_region_polygons('compact')
        for frame in ((0, 0, 0, 100), (0, 0, 100, -5), (0, 0, 100), (0, 0, 100, float('nan')),
                      (0, 0, 'a', 10), None):
            with self.assertRaises(lo.LayoutInputError, msg=repr(frame)):
                lo.analyze_geometry(rings, frame_rect=frame)
        for grid in (0, 1, -5, 2.5, True, '80'):
            with self.assertRaises(lo.LayoutInputError, msg=repr(grid)):
                lo.analyze_geometry(rings, grid_size=grid)

    def test_centroid_and_corner_scores_describe_the_shape(self):
        box = lo.analyze_geometry((0.0, 0.0, 10.0, 10.0))
        self.assertAlmostEqual(box['centroid_norm'][0], 0.5, places=2)
        self.assertAlmostEqual(box['centroid_norm'][1], 0.5, places=2)
        tall = lo.analyze_geometry(lo.sample_region_polygons('tall'))['corner_empty_scores']
        self.assertGreater(tall['TL'], 0.1)
        self.assertGreater(tall['TR'], 0.1)
        self.assertLess(tall['TR'], tall['BR'])     # the sample is widest at the top (like Shaanxi)
        self.assertLess(tall['TL'], tall['BL'])
        diagonal = lo.analyze_geometry(lo.sample_region_polygons('diagonal'))['corner_empty_scores']
        self.assertGreater(diagonal['TR'], 0.95)
        self.assertGreater(diagonal['BL'], 0.9)
        self.assertLess(diagonal['BR'], 0.9)        # the south-east end of the band sits in BR
        self.assertLess(diagonal['BR'], diagonal['BL'])

    def test_bottom_right_corner_score_is_not_a_copy_of_the_top_right(self):
        # Regression: 'BR' reused the 'TR' flag, so both corners always reported the same emptiness.
        corner_block = [(0.55, 0.0), (1.0, 0.0), (1.0, 0.5), (0.55, 0.5)]       # fills the BR quadrant
        marker = [(0.0, 0.97), (0.03, 0.97), (0.03, 1.0), (0.0, 1.0)]           # stretches the mbr to a square
        scores = lo.analyze_geometry([corner_block, marker])['corner_empty_scores']
        self.assertGreater(scores['TR'], 0.9)
        self.assertLess(scores['BR'], 0.2)
        self.assertGreater(scores['BL'], 0.9)
        self.assertGreater(scores['TL'], 0.9)
        self.assertNotEqual(scores['TR'], scores['BR'])

    def test_rasterization_equals_brute_force_ray_casting(self):
        generator = np.random.default_rng(3)
        extent, size = (3800.0, 3800.0, 6200.0, 6200.0), 60
        axis = 3800.0 + (np.arange(size) + 0.5) * 2400.0 / size
        px, py = np.meshgrid(axis, axis)
        for _ in range(25):
            ring_count = int(generator.integers(1, 4))
            rings = []
            for _ in range(ring_count):
                count = int(generator.integers(3, 12))
                angles = np.sort(generator.uniform(0.0, 2.0 * np.pi, count))
                radii = generator.uniform(0.3, 1.0, count)
                centre = generator.uniform(4400.0, 5600.0, 2)
                rings.append(np.column_stack([radii * np.cos(angles), radii * np.sin(angles)]) * 300.0 + centre)
            grid = lo.rasterize_occupancy(rings, extent, FRAME, size)
            inside = np.zeros((size, size), dtype=bool)     # even-odd over every ring
            for ring in rings:
                x, y = ring[:, 0], ring[:, 1]
                for index in range(len(ring)):
                    following = (index + 1) % len(ring)
                    crosses = (y[index] > py) != (y[following] > py)
                    crossing_x = x[index] + (py - y[index]) * (x[following] - x[index]) / (y[following] - y[index])
                    inside ^= crosses & (px < crossing_x)
            self.assertEqual(int((inside != grid).sum()), 0, '%d ring(s)' % ring_count)

    def test_hole_inside_a_ring_is_empty(self):
        outer = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
        hole = [(4.0, 4.0), (6.0, 4.0), (6.0, 6.0), (4.0, 6.0)]
        grid = lo.rasterize_occupancy([outer, hole], (0.0, 0.0, 10.0, 10.0), FRAME, 10)
        self.assertEqual(int(grid.sum()), 100 - 4)
        self.assertFalse(grid[5, 5])
        self.assertTrue(grid[1, 1])
        analysis = lo.analyze_geometry([outer, hole])
        self.assertEqual(analysis['part_count'], 2)   # rings, not holes, are counted


# ==============================================================================================
# compute_data_extent
# ==============================================================================================
class DataExtentTests(unittest.TestCase):
    def setUp(self):
        self.mbr = (0.0, 0.0, 300.0, 200.0)

    def test_shift_semantics(self):
        base = lo.compute_data_extent(self.mbr, FRAME)
        right = lo.compute_data_extent(self.mbr, FRAME, shift_ratio=(0.05, 0.0))
        up = lo.compute_data_extent(self.mbr, FRAME, shift_ratio=(0.0, 0.05))
        # dx > 0: the study area moves right in the frame (camera centre moves left)
        self.assertLess(right[0], base[0])
        self.assertGreater(to_frame((0, 0), right)[0], to_frame((0, 0), base)[0])
        self.assertEqual(to_frame((0, 0), right)[1], to_frame((0, 0), base)[1])
        # dy > 0: the study area moves up in the frame (camera centre moves down)
        self.assertLess(up[1], base[1])
        self.assertGreater(to_frame((0, 0), up)[1], to_frame((0, 0), base)[1])
        self.assertEqual(to_frame((0, 0), up)[0], to_frame((0, 0), base)[0])
        down = lo.compute_data_extent(self.mbr, FRAME, shift_ratio=(0.0, -0.05))
        self.assertLess(to_frame((0, 0), down)[1], to_frame((0, 0), base)[1])

    def test_unshifted_extent_is_centred_and_padded(self):
        extent = lo.compute_data_extent(self.mbr, FRAME, pad=1.08)
        self.assertAlmostEqual((extent[0] + extent[2]) / 2.0, 150.0)
        self.assertAlmostEqual((extent[1] + extent[3]) / 2.0, 100.0)
        # height is the dominant dimension of this mbr: it fills 1 / pad of the frame
        self.assertAlmostEqual(200.0 / (extent[3] - extent[1]), 1.0 / 1.08)
        self.assertAlmostEqual(300.0 / (extent[2] - extent[0]), (300.0 / 200.0) / (FRAME[2] / FRAME[3]) / 1.08)
        self.assertLess(extent[2] - extent[0], FRAME[2] * 0.9)

    def test_shift_is_clamped_so_no_vertex_leaves_the_frame(self):
        generator = random.Random(5)
        for _ in range(200):
            mbr = (generator.uniform(-5e5, 5e5), generator.uniform(-5e5, 5e5), 0.0, 0.0)
            mbr = (mbr[0], mbr[1], mbr[0] + generator.uniform(1e3, 8e5), mbr[1] + generator.uniform(1e3, 8e5))
            shift = (generator.uniform(-3, 3), generator.uniform(-3, 3))
            extent = lo.compute_data_extent(mbr, FRAME, shift_ratio=shift)
            assert_study_area_in_frame(self, mbr, extent)
            lo.compute_data_extent(mbr, FRAME, shift_ratio=(50, -50))
        # asking for more than allowed gives exactly the limit
        limit_x, limit_y = lo.shift_limits(self.mbr, FRAME)
        self.assertGreater(limit_x, 0.0)
        self.assertGreater(limit_y, 0.0)
        self.assertEqual(lo.compute_data_extent(self.mbr, FRAME, shift_ratio=(10, 10)),
                         lo.compute_data_extent(self.mbr, FRAME, shift_ratio=(limit_x, limit_y)))

    def test_tight_padding_leaves_no_room_to_shift(self):
        self.assertEqual(lo.shift_limits((0, 0, 368.4, 242.4), FRAME, pad=1.0), (0.0, 0.0))
        self.assertEqual(lo.compute_data_extent(self.mbr, FRAME, pad=1.0, shift_ratio=(0.2, -0.2)),
                         lo.compute_data_extent(self.mbr, FRAME, pad=1.0))

    def test_invalid_arguments(self):
        for pad in (0.9, 0.0, -1.0, float('inf'), float('nan'), 'x', None):
            with self.assertRaises(lo.LayoutInputError, msg=repr(pad)):
                lo.compute_data_extent(self.mbr, FRAME, pad=pad)
        for shift in ((1, 2, 3), (None, 0), ('a', 0), (float('nan'), 0), 0.5):
            with self.assertRaises(lo.LayoutInputError, msg=repr(shift)):
                lo.compute_data_extent(self.mbr, FRAME, shift_ratio=shift)
        for mbr in ((0, 0, 0, 1), (0, 0, 1, 0), (0, 0, 1), (0, 0, float('nan'), 1)):
            with self.assertRaises(lo.LayoutInputError, msg=repr(mbr)):
                lo.compute_data_extent(mbr, FRAME)
        with self.assertRaises(lo.LayoutInputError):
            lo.shift_limits(self.mbr, FRAME, edge_fraction=0.7)


# ==============================================================================================
# evaluate_overlap
# ==============================================================================================
class EvaluateOverlapTests(unittest.TestCase):
    def setUp(self):
        self.rings = lo.sample_region_polygons('compact')

    def test_union_mask_never_counts_a_pixel_twice(self):
        base = {'legend': (250.0, 150.0, 90.0, 60.0)}
        doubled = dict(base, copy=(250.0, 150.0, 90.0, 60.0))
        single = lo.evaluate_overlap(self.rings, FRAME, base)
        double = lo.evaluate_overlap(self.rings, FRAME, doubled)
        self.assertEqual(single['overlap_ratio'], double['overlap_ratio'])
        self.assertEqual(single['per_element_overlap']['legend'], single['overlap_ratio'])
        self.assertEqual(double['per_element_overlap']['copy'], single['overlap_ratio'])
        self.assertGreater(sum(double['per_element_overlap'].values()), double['overlap_ratio'])
        whole = {'all': (FRAME[0], FRAME[1], FRAME[2], FRAME[3])}
        self.assertEqual(lo.evaluate_overlap(self.rings, FRAME, whole)['overlap_ratio'], 1.0)
        stacked = dict(whole, again=(FRAME[0], FRAME[1], FRAME[2], FRAME[3]))
        self.assertEqual(lo.evaluate_overlap(self.rings, FRAME, stacked)['overlap_ratio'], 1.0)
        self.assertEqual(lo.evaluate_overlap(self.rings, FRAME, {})['overlap_ratio'], 0.0)

    def test_result_contract(self):
        boxes = {'locator': (320.2, 201.2, 68.0, 58.0), 'legend': (320.2, 28.8, 68.0, 72.0)}
        result = lo.evaluate_overlap(self.rings, FRAME, boxes)
        self.assertEqual(sorted(result), ['element_collisions', 'fill_ratio', 'out_of_frame',
                                          'overlap_ratio', 'per_element_overlap'])
        self.assertTrue(0.0 <= result['overlap_ratio'] <= 1.0)
        self.assertEqual(sorted(result['per_element_overlap']), ['legend', 'locator'])
        self.assertAlmostEqual(result['fill_ratio'], 1.0 / 1.08)
        self.assertEqual(result['element_collisions'], [])
        self.assertEqual(result['out_of_frame'], [])
        custom = lo.evaluate_overlap(self.rings, FRAME, boxes, data_extent=(0, 0, 1, 1), grid_size=40)
        self.assertEqual(custom['fill_ratio'], 1.0)  # the study area is far larger than the extent

    def test_touching_edges_are_not_collisions_but_overlaps_are(self):
        boxes = {'a': (10.0, 10.0, 10.0, 10.0), 'b': (20.0, 10.0, 10.0, 10.0), 'c': (15.0, 15.0, 5.0, 5.0)}
        result = lo.evaluate_overlap(self.rings, FRAME, boxes)
        pairs = sorted((item['a'], item['b']) for item in result['element_collisions'])
        self.assertEqual(pairs, [('a', 'c')])      # c only touches b along x = 20
        self.assertTrue(all(abs(item['area'] - 25.0) < 1e-9 for item in result['element_collisions']))
        stacked = {'a': (10.0, 10.0, 10.0, 10.0), 'top': (10.0, 20.0, 10.0, 10.0)}
        self.assertEqual(lo.evaluate_overlap(self.rings, FRAME, stacked)['element_collisions'], [])
        overlap = lo.evaluate_overlap(self.rings, FRAME, {'a': stacked['a'], 'top': (10.0, 19.0, 10.0, 10.0)})
        self.assertAlmostEqual(overlap['element_collisions'][0]['area'], 10.0)

    def test_out_of_frame_elements_are_reported(self):
        boxes = {'inside': (30.0, 30.0, 10.0, 10.0), 'left': (20.0, 30.0, 10.0, 10.0),
                 'right': (380.0, 30.0, 20.0, 10.0), 'top': (30.0, 260.0, 10.0, 10.0)}
        result = lo.evaluate_overlap(self.rings, FRAME, boxes)
        self.assertEqual(sorted(result['out_of_frame']), ['left', 'right', 'top'])

    def test_invalid_boxes_and_extent(self):
        for boxes in ([], 'x', 3, {'a': (1, 2, 3)}, {'a': (1, 2, 0, 4)}, {'a': (1, 2, 3, -4)},
                      {'a': (1, 2, float('nan'), 4)}, {3: (1, 2, 3, 4)}, {'': (1, 2, 3, 4)}):
            with self.assertRaises(lo.LayoutInputError, msg=repr(boxes)):
                lo.evaluate_overlap(self.rings, FRAME, boxes)
        for extent in ((1, 1, 1, 1), (1, 0, 0, 1), (0, 0, 1), 'abcd'):
            with self.assertRaises(lo.LayoutInputError, msg=repr(extent)):
                lo.evaluate_overlap(self.rings, FRAME, {}, data_extent=extent)
        with self.assertRaises(lo.LayoutInputError):
            lo.evaluate_overlap([], FRAME, {})


# ==============================================================================================
# optimize_journal_layout
# ==============================================================================================
class OptimizeLayoutTests(unittest.TestCase):
    def test_result_contract(self):
        for kind in KINDS:
            result = RESULTS[kind]
            self.assertEqual(sorted(result), ['analysis', 'aspect_ratio', 'baseline_is_legal',
                                              'baseline_placements', 'data_extent', 'geometry_type',
                                              'metrics', 'placements', 'qa_layout_meta', 'shift_limits',
                                              'shift_ratio'])
            self.assertTrue(result['baseline_is_legal'])
            self.assertIn(result['geometry_type'], KINDS)
            self.assertIsInstance(result['aspect_ratio'], float)
            self.assertEqual(len(result['shift_ratio']), 2)
            self.assertEqual(len(result['data_extent']), 4)
            self.assertEqual(sorted(result['metrics']), ['baseline_overlap_ratio', 'candidates_evaluated',
                                                         'elapsed_ms', 'fill_ratio', 'overlap_ratio',
                                                         'overlap_reduction', 'relative_reduction_pct'])
            self.assertEqual(sorted(result['placements']), sorted(lo.ELEMENTS))
            for name, placement in result['placements'].items():
                self.assertEqual(sorted(placement), ['anchor', 'corner', 'rect'])
                self.assertIn(placement['corner'], ('TL', 'TR', 'BL', 'BR'))
                self.assertEqual(len(placement['rect']), 4)
            meta = result['qa_layout_meta']
            self.assertEqual(sorted(meta), ['elements', 'fill_ratio', 'overlap_ratio', 'page_mm'])
            self.assertEqual(meta['page_mm'], (420.0, 297.0))
            self.assertEqual(sorted(meta['elements']), sorted(lo.ELEMENTS))
            self.assertEqual(meta['overlap_ratio'], result['metrics']['overlap_ratio'])
            self.assertEqual(meta['fill_ratio'], result['metrics']['fill_ratio'])

    def test_optimized_overlap_never_exceeds_the_baseline(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                metrics = RESULTS[kind]['metrics']
                self.assertLessEqual(metrics['overlap_ratio'], metrics['baseline_overlap_ratio'])
                self.assertGreaterEqual(metrics['overlap_reduction'], 0.0)
                self.assertTrue(0.0 <= metrics['overlap_ratio'] <= 1.0)
                expected = (metrics['baseline_overlap_ratio'] - metrics['overlap_ratio']) \
                    / metrics['baseline_overlap_ratio'] * 100.0 if metrics['baseline_overlap_ratio'] else 0.0
                self.assertAlmostEqual(metrics['relative_reduction_pct'], expected)

    def test_diagonal_wide_and_multi_part_regions_are_relieved(self):
        for kind, minimum_baseline in (('diagonal', 0.10), ('wide', 0.01), ('multi_part', 0.02)):
            with self.subTest(kind=kind):
                metrics = RESULTS[kind]['metrics']
                self.assertGreaterEqual(metrics['baseline_overlap_ratio'], minimum_baseline)
                self.assertGreaterEqual(metrics['relative_reduction_pct'], 90.0)
                self.assertLess(metrics['overlap_ratio'], 0.005)
        self.assertEqual(RESULTS['diagonal']['metrics']['overlap_ratio'], 0.0)

    def test_baseline_layout_is_reported_and_was_measured_at_zero_shift(self):
        for kind in KINDS:
            baseline = RESULTS[kind]['baseline_placements']
            self.assertEqual({name: item['corner'] for name, item in baseline.items()}, lo.BASELINE_LAYOUT)
            measured = lo.evaluate_overlap(lo.sample_region_polygons(kind), FRAME,
                                           {name: item['rect'] for name, item in baseline.items()})
            self.assertEqual(measured['overlap_ratio'], RESULTS[kind]['metrics']['baseline_overlap_ratio'])
        self.assertEqual(RESULTS['compact']['baseline_placements']['locator']['rect'], (320.2, 201.2, 68.0, 58.0))

    def test_tall_region_keeps_the_classic_template(self):
        # A tall study area leaves both side columns empty: the classic template already covers
        # nothing, so the optimizer keeps it without any shift (nothing can be improved).
        result = RESULTS['tall']
        self.assertEqual(result['shift_ratio'], (0.0, 0.0))
        self.assertEqual(result['metrics']['baseline_overlap_ratio'], 0.0)
        self.assertEqual(result['metrics']['overlap_ratio'], 0.0)
        self.assertEqual(result['metrics']['relative_reduction_pct'], 0.0)
        self.assertEqual({name: item['anchor'] for name, item in result['placements'].items()}, lo.BASELINE_LAYOUT)

    def test_elements_never_collide_and_stay_inside_the_frame(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                assert_layout_is_legal(self, RESULTS[kind]['placements'])
                boxes = {name: item['rect'] for name, item in RESULTS[kind]['placements'].items()}
                evaluation = lo.evaluate_overlap(lo.sample_region_polygons(kind), FRAME, boxes,
                                                 data_extent=RESULTS[kind]['data_extent'])
                self.assertEqual(evaluation['element_collisions'], [])
                self.assertEqual(evaluation['out_of_frame'], [])

    def test_shifted_study_area_is_never_clipped(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                result = RESULTS[kind]
                assert_study_area_in_frame(self, result['analysis']['mbr'], result['data_extent'])
                self.assertEqual(result['data_extent'],
                                 lo.compute_data_extent(result['analysis']['mbr'], FRAME, pad=lo.ANALYZE_PAD,
                                                        shift_ratio=result['shift_ratio']))
                limit_x, limit_y = result['shift_limits']
                self.assertLessEqual(abs(result['shift_ratio'][0]), limit_x + 1e-9)
                self.assertLessEqual(abs(result['shift_ratio'][1]), limit_y + 1e-9)

    def test_metrics_are_exactly_what_evaluate_overlap_reports(self):
        for kind in KINDS:
            result = RESULTS[kind]
            boxes = {name: item['rect'] for name, item in result['placements'].items()}
            evaluation = lo.evaluate_overlap(lo.sample_region_polygons(kind), FRAME, boxes,
                                             data_extent=result['data_extent'])
            self.assertEqual(evaluation['overlap_ratio'], result['metrics']['overlap_ratio'])
            self.assertAlmostEqual(evaluation['fill_ratio'], result['metrics']['fill_ratio'])
            self.assertAlmostEqual(result['metrics']['fill_ratio'], 1.0 / 1.08)

    def test_wide_region_is_pushed_away_from_the_scale_bar_side(self):
        # The wide band is shifted up (dy > 0) so the legend and scale bar fit below it.
        self.assertGreater(RESULTS['wide']['shift_ratio'][1], 0.0)
        self.assertEqual(RESULTS['wide']['metrics']['overlap_ratio'], 0.0)

    def test_qa_layout_meta_passes_the_t04_checker(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                status = QA_STATUS[kind]
                self.assertEqual(status['QA10_ELEMENT_IN_BOUNDS']['status'], 'pass')
                self.assertEqual(status['QA11_ELEMENT_NON_OVERLAP']['status'], 'pass')
                self.assertEqual(status['QA12_DATA_OVERLAP_RATIO']['status'], 'pass')
                self.assertEqual(status['QA09_FRAME_FILL_RATIO']['status'], 'pass')

    def test_deterministic_and_independent_of_input_form(self):
        rings = lo.sample_region_polygons('multi_part')
        first = lo.optimize_journal_layout(rings)
        second = lo.optimize_journal_layout([np.array(ring) for ring in rings])
        self.assertEqual(first['shift_ratio'], second['shift_ratio'])
        self.assertEqual(first['placements'], second['placements'])
        self.assertEqual(first['metrics']['overlap_ratio'], second['metrics']['overlap_ratio'])
        bbox_only = lo.optimize_journal_layout(first['analysis']['mbr'])
        self.assertIn(bbox_only['geometry_type'], lo.GEOMETRY_TYPES)
        self.assertLessEqual(bbox_only['metrics']['overlap_ratio'], bbox_only['metrics']['baseline_overlap_ratio'])

    def test_random_regions_respect_every_hard_constraint(self):
        for index, rings in enumerate(random_regions(14)):
            with self.subTest(index=index):
                result = lo.optimize_journal_layout(rings)
                metrics = result['metrics']
                self.assertLessEqual(metrics['overlap_ratio'], metrics['baseline_overlap_ratio'])
                assert_layout_is_legal(self, result['placements'])
                assert_study_area_in_frame(self, result['analysis']['mbr'], result['data_extent'])
                report = run_map_qa({'export_dpi': 300}, result['qa_layout_meta'])
                layout_rules = ('QA09_FRAME_FILL_RATIO', 'QA10_ELEMENT_IN_BOUNDS',
                                'QA11_ELEMENT_NON_OVERLAP', 'QA12_DATA_OVERLAP_RATIO')
                failed = [check['id'] for check in report['checks']
                          if check['id'] in layout_rules and not check['passed']]
                self.assertEqual(failed, [])

    def test_single_optimization_runs_within_150_ms(self):
        lo.optimize_journal_layout(lo.sample_region_polygons('compact'))  # warm up NumPy
        for kind in KINDS:
            rings = lo.sample_region_polygons(kind)
            started = time.perf_counter()
            first = lo.optimize_journal_layout(rings)['metrics']['elapsed_ms']
            wall = (time.perf_counter() - started) * 1000.0
            best = min(first, min(lo.optimize_journal_layout(rings)['metrics']['elapsed_ms'] for _ in range(2)))
            with self.subTest(kind=kind):
                self.assertLess(wall, 150.0)
                self.assertLess(best, 150.0)
                self.assertGreater(RESULTS[kind]['metrics']['candidates_evaluated'], 1000)

    def test_invalid_parameters_raise_layout_input_errors(self):
        rings = lo.sample_region_polygons('compact')
        bad_calls = [
            lambda: lo.optimize_journal_layout(rings, locator_size=(0.0, 58.0)),
            lambda: lo.optimize_journal_layout(rings, legend_size=(68.0, -1.0)),
            lambda: lo.optimize_journal_layout(rings, scalebar_size=(float('nan'), 16.0)),
            lambda: lo.optimize_journal_layout(rings, north_arrow_size=(12.0)),
            lambda: lo.optimize_journal_layout(rings, margin=-1.0),
            lambda: lo.optimize_journal_layout(rings, pad=0.99),
            lambda: lo.optimize_journal_layout(rings, grid_size=0),
            lambda: lo.optimize_journal_layout(rings, frame_rect=(0, 0, 0, 100)),
            lambda: lo.optimize_journal_layout([]),
            lambda: lo.optimize_journal_layout([[(0, 0), (1, 1), (2, 2)]]),
        ]
        for call in bad_calls:
            with self.assertRaises(lo.LayoutInputError):
                call()

    def test_tight_frame_where_the_classic_template_collides_still_optimizes(self):
        # Regression: the TR locator + BR legend column is 2 mm too tall for this frame; the template
        # is then only a reference and must not crash the optimizer with an IndexError.
        frame, sizes = (10.0, 10.0, 260.0, 130.0), dict(locator_size=(60.0, 55.0), legend_size=(60.0, 65.0))
        rings = lo.sample_region_polygons('compact')
        result = lo.optimize_journal_layout(rings, frame_rect=frame, **sizes)
        self.assertFalse(result['baseline_is_legal'])
        assert_layout_is_legal(self, result['placements'], frame=frame)
        boxes = {name: item['rect'] for name, item in result['placements'].items()}
        evaluation = lo.evaluate_overlap(rings, frame, boxes, data_extent=result['data_extent'])
        self.assertEqual(evaluation['element_collisions'], [])
        self.assertEqual(evaluation['out_of_frame'], [])
        self.assertEqual(evaluation['overlap_ratio'], result['metrics']['overlap_ratio'])
        # the reference overlap is the union mask of the four template rectangles, overlaps counted once
        template = {name: item['rect'] for name, item in result['baseline_placements'].items()}
        reference = lo.evaluate_overlap(rings, frame, template)
        self.assertTrue(reference['element_collisions'])       # the template really does not fit
        self.assertEqual(reference['overlap_ratio'], result['metrics']['baseline_overlap_ratio'])
        self.assertGreater(result['metrics']['baseline_overlap_ratio'], 0.0)
        self.assertEqual({name: item['corner'] for name, item in result['baseline_placements'].items()},
                         lo.BASELINE_LAYOUT)
        report = run_map_qa({'export_dpi': 300}, result['qa_layout_meta'])
        statuses = {check['id']: check['status'] for check in report['checks']}
        self.assertEqual(statuses['QA10_ELEMENT_IN_BOUNDS'], 'pass')
        self.assertEqual(statuses['QA11_ELEMENT_NON_OVERLAP'], 'pass')
        # with a little more height the template fits again and is eligible as usual
        roomy = lo.optimize_journal_layout(rings, frame_rect=(10.0, 10.0, 260.0, 136.0), **sizes)
        self.assertTrue(roomy['baseline_is_legal'])
        self.assertLessEqual(roomy['metrics']['overlap_ratio'], roomy['metrics']['baseline_overlap_ratio'])

    def test_page_size_grows_with_a_custom_frame(self):
        # Regression: page_mm was hard-coded to A3, so a larger frame failed QA10 in the T04 checker.
        rings = lo.sample_region_polygons('compact')
        big = lo.optimize_journal_layout(rings, frame_rect=(20.0, 20.0, 500.0, 350.0))
        self.assertEqual(big['qa_layout_meta']['page_mm'], (520.0, 370.0))
        report = run_map_qa({'export_dpi': 300}, big['qa_layout_meta'])
        statuses = {check['id']: check['status'] for check in report['checks']}
        self.assertEqual(statuses['QA10_ELEMENT_IN_BOUNDS'], 'pass')
        self.assertEqual(statuses['QA11_ELEMENT_NON_OVERLAP'], 'pass')
        assert_layout_is_legal(self, big['placements'], frame=(20.0, 20.0, 500.0, 350.0))
        # a frame inside the A3 page keeps the page size
        self.assertEqual(RESULTS['compact']['qa_layout_meta']['page_mm'], (420.0, 297.0))
        offset = lo.optimize_journal_layout(rings, frame_rect=(300.0, 200.0, 100.0, 90.0),
                                            margin=2.0, locator_size=(40.0, 30.0), legend_size=(40.0, 30.0),
                                            scalebar_size=(40.0, 10.0), north_arrow_size=(10.0, 12.0))
        self.assertEqual(offset['qa_layout_meta']['page_mm'], (420.0, 297.0))
        report = run_map_qa({'export_dpi': 300}, offset['qa_layout_meta'])
        self.assertTrue(all(check['passed'] for check in report['checks']
                            if check['id'] in ('QA10_ELEMENT_IN_BOUNDS', 'QA11_ELEMENT_NON_OVERLAP')))

    def test_frames_too_small_for_the_elements_are_rejected(self):
        rings = lo.sample_region_polygons('compact')
        with self.assertRaisesRegex(lo.LayoutInputError, 'does not fit'):
            lo.optimize_journal_layout(rings, frame_rect=(0.0, 0.0, 300.0, 60.0))    # locator is 58 high + margin
        with self.assertRaisesRegex(lo.LayoutInputError, 'no collision-free arrangement'):
            lo.optimize_journal_layout(rings, frame_rect=(0.0, 0.0, 140.0, 100.0))
        with self.assertRaisesRegex(lo.LayoutInputError, 'no free area'):
            lo.optimize_journal_layout(rings, frame_rect=(0.0, 0.0, 300.0, 200.0), margin=110.0)
        # a frame that fits everything still works
        result = lo.optimize_journal_layout(rings, frame_rect=(0.0, 0.0, 368.4, 242.4))
        assert_layout_is_legal(self, result['placements'], frame=(0.0, 0.0, 368.4, 242.4))

    def test_pad_and_grid_size_are_honoured(self):
        rings = lo.sample_region_polygons('wide')
        tight = lo.optimize_journal_layout(rings, pad=1.0)
        self.assertEqual(tight['shift_ratio'][0], 0.0)             # the dominant (x) axis cannot move
        self.assertEqual(tight['shift_limits'][0], 0.0)
        self.assertGreater(tight['shift_limits'][1], 0.0)
        self.assertAlmostEqual(tight['metrics']['fill_ratio'], 1.0)
        coarse = lo.optimize_journal_layout(rings, grid_size=32)
        self.assertLessEqual(coarse['metrics']['overlap_ratio'], coarse['metrics']['baseline_overlap_ratio'])
        self.assertEqual(coarse['analysis']['grid_size'], 32)

    def test_no_forbidden_dependencies(self):
        pattern = re.compile(r'^\s*(?:import|from)\s+(shapely|scipy|matplotlib|arcpy|rasterio|pyproj)\b', re.M)
        for name in ('src/geocarto_pro/layout_optimizer.py', 'tests/test_layout_optimizer.py'):
            self.assertIsNone(pattern.search((ROOT / name).read_text(encoding='utf-8')), name)


if __name__ == '__main__':
    unittest.main()
