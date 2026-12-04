"""Deterministic quantitative experiments for the graduation thesis (T08).

Three experiments are produced from the merged T01/T04/T05 modules plus the measured storage
baseline from T03:

1. :func:`benchmark_classifiers` compares four classic classifiers with T01 ``auto_breaks`` on four
   representative synthetic geographic samples and reports GVF, normalised Shannon entropy, the
   signed-zero split flag and a readability score.
2. :func:`benchmark_layout_optimizer` runs T05 on seven region shapes and hands every
   ``qa_layout_meta`` to T04 ``run_map_qa``.
3. :func:`benchmark_storage_comparison` turns the measured 50 GB local package and cloud/local clip
   numbers into storage-reduction and cache-speedup tables.

Everything is deterministic (fixed NumPy PCG64 seed), offline and standard-library + NumPy only.
``run_all_benchmarks`` optionally writes three CSV files and ``benchmark_report.md``.
"""

import argparse
import csv
import importlib
import math
import sys
import time
from pathlib import Path

import numpy as np

__all__ = [
    'SAMPLE_NAMES', 'CLASSIFICATION_METHODS', 'REGION_NAMES', 'DEFAULT_STORAGE_RECORDS',
    'build_sample', 'gvf', 'norm_entropy', 'normalized_entropy', 'zero_split_ok',
    'readability_score', 'benchmark_classifiers', 'benchmark_layout_optimizer',
    'benchmark_storage_comparison', 'run_all_benchmarks', 'main',
]

SAMPLE_NAMES = (
    'population_right_skew', 'dem_normal', 'gwr_signed', 'nightlight_zero_inflated',
)
CLASSIFICATION_METHODS = ('equal_interval', 'quantile', 'stddev', 'jenks', 'auto')
REGION_NAMES = (
    'compact', 'wide', 'tall', 'diagonal', 'multi_part', 'sw_ne_diagonal', 'dumbbell',
)
DEFAULT_STORAGE_RECORDS = (
    {'name': 'local_offline_package', 'size_mb': 50.0 * 1024.0,
     'cold_seconds': None, 'warm_ms': None, 'is_baseline': True},
    {'name': 'lightweight_boundary', 'size_mb': 45.0,
     'cold_seconds': None, 'warm_ms': None},
    {'name': 'qingyang_dem30_local', 'size_mb': 3.13,
     'cold_seconds': 10.67, 'warm_ms': 3.42},
    {'name': 'qingyang_dem60_full', 'size_mb': 45.87,
     'cold_seconds': 31.96, 'warm_ms': None},
    {'name': 'qingyang_esa10_local', 'size_mb': 0.23,
     'cold_seconds': 7.82, 'warm_ms': 3.44},
)

CSV_HEADERS = {
    'classification': ('sample', 'method', 'method_used', 'gvf', 'norm_entropy',
                       'zero_split_ok', 'readability_score', 'break_count', 'breaks', 'labels'),
    'layout': ('region', 'geometry_type', 'aspect_ratio', 'baseline_overlap_ratio',
               'optimized_overlap_ratio', 'overlap_reduction', 'relative_reduction_pct',
               'fill_ratio', 'shift_ratio', 'elapsed_ms', 'qa_passed', 'qa_score'),
    'storage': ('name', 'size_mb', 'cold_seconds', 'warm_ms',
                'storage_reduction_pct', 'cache_speedup_x'),
}


def _import_sibling(module_name):
    """Import a sibling module, preferring this package over same-named cwd files."""
    package = __package__
    if package:
        qualified = package + '.' + module_name
        try:
            return importlib.import_module('.' + module_name, package)
        except ModuleNotFoundError as exc:
            if exc.name != qualified:
                raise
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
    sibling_dir = str(Path(__file__).resolve().parent)
    if sibling_dir not in sys.path:
        sys.path.insert(0, sibling_dir)
    return importlib.import_module(module_name)


def _as_array(values, name='values'):
    try:
        array = np.asarray(values, dtype=float).ravel()
    except (TypeError, ValueError) as exc:
        raise ValueError('%s must contain finite numbers' % name) from exc
    if array.size == 0:
        raise ValueError('%s must not be empty' % name)
    if not np.all(np.isfinite(array)):
        raise ValueError('%s must contain only finite numbers' % name)
    return array


def _clean_number(value, decimals=12):
    value = float(value)
    if abs(value) < 1e-12:
        return 0.0
    if abs(value - round(value)) < 1e-9 * max(1.0, abs(value)):
        return float(round(value))
    return round(value, decimals)


def _sanitize_breaks(values, breaks):
    """Return a sorted, finite, min/max-covering boundary list for metric calculation."""
    array = _as_array(values)
    lo, hi = float(array.min()), float(array.max())
    try:
        boundaries = np.asarray(breaks, dtype=float).ravel()
    except (TypeError, ValueError) as exc:
        raise ValueError('breaks must be a numeric sequence') from exc
    boundaries = boundaries[np.isfinite(boundaries)]
    boundaries = np.unique(np.sort(boundaries))
    if boundaries.size == 0:
        boundaries = np.array([lo, hi], dtype=float)
    elif boundaries.size == 1:
        boundaries = np.array([lo, hi], dtype=float)
    else:
        if boundaries[0] > lo:
            boundaries = np.insert(boundaries, 0, lo)
        if boundaries[-1] < hi:
            boundaries = np.append(boundaries, hi)
        boundaries = np.unique(boundaries)
    return [_clean_number(value) for value in boundaries]


def _assignments(values, breaks):
    array = _as_array(values)
    boundaries = _sanitize_breaks(array, breaks)
    internal = np.asarray(boundaries[1:-1], dtype=float)
    if internal.size == 0:
        return np.zeros(array.size, dtype=int), boundaries
    return np.searchsorted(internal, array, side='right').astype(int), boundaries


def gvf(values, breaks):
    """Goodness of Variance Fit: ``1 - SDCM / SDAM``.

    SDAM is the sum of squared deviations from the global mean; SDCM is the sum, over classes, of
    squared deviations from each class mean.  The result is clamped to ``[0, 1]``.  Constant data
    and a single class have ``SDAM == 0`` or ``SDCM == 0`` and return ``1.0`` without dividing by
    zero.
    """
    array = _as_array(values)
    assignments, _ = _assignments(array, breaks)
    global_mean = float(array.mean())
    sdam = float(np.sum((array - global_mean) ** 2))
    if sdam <= 0.0:
        return 1.0
    sdcm = 0.0
    for index in range(int(assignments.max()) + 1):
        members = array[assignments == index]
        if members.size:
            sdcm += float(np.sum((members - members.mean()) ** 2))
    return float(min(1.0, max(0.0, 1.0 - sdcm / sdam)))


def norm_entropy(values, breaks):
    """Normalised Shannon entropy ``-sum(p*log2(p)) / log2(k)`` in ``[0, 1]``.

    ``k`` is the number of classes implied by ``breaks``.  With fewer than two classes the index is
    defined as ``0.0``; the denominator never becomes zero.
    """
    array = _as_array(values)
    assignments, boundaries = _assignments(array, breaks)
    k = len(boundaries) - 1
    if k <= 1:
        return 0.0
    counts = np.bincount(assignments, minlength=k).astype(float)
    probabilities = counts[counts > 0] / float(array.size)
    if probabilities.size == 0:
        return 0.0
    entropy = float(-np.sum(probabilities * np.log2(probabilities)))
    denominator = math.log2(k)
    if denominator <= 0:
        return 0.0
    return float(min(1.0, max(0.0, entropy / denominator)))


normalized_entropy = norm_entropy


def zero_split_ok(values, breaks):
    """Whether signed data has an exact zero boundary; ``None`` for non-cross-zero data."""
    array = _as_array(values)
    lo, hi = float(array.min()), float(array.max())
    if not (lo < 0.0 < hi):
        return None
    boundaries = _sanitize_breaks(array, breaks)
    return any(abs(value) <= 1e-12 for value in boundaries)


def _is_tidy_boundary(value):
    if abs(value) <= 1e-12:
        return True
    if abs(value - round(value)) <= 1e-9 * max(1.0, abs(value)):
        return True
    magnitude = 10.0 ** math.floor(math.log10(abs(value)))
    scaled = abs(value) / magnitude
    return any(abs(scaled - nice) <= 1e-6 for nice in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 7.5, 10.0))


def _is_right_skewed(values):
    array = _as_array(values)
    lo, hi = float(array.min()), float(array.max())
    if lo < 0 or hi <= 0:
        return False
    mean = float(array.mean())
    std = float(array.std())
    skew = float(np.mean(((array - mean) / std) ** 3)) if std > 0 else 0.0
    q99 = float(np.quantile(array, 0.99))
    tail_ratio = q99 / hi if hi else 1.0
    median_ratio = float(np.median(array)) / mean if mean > 0 else 1.0
    return ((tail_ratio <= 0.35 and (skew >= 2.5 or median_ratio <= 0.5))
            or tail_ratio <= 0.05)


def _decimals(values):
    span = max(values) - min(values) if values else 0.0
    if span >= 50:
        return 0
    if span >= 2:
        return 1
    if span >= 0.2:
        return 2
    if span <= 0:
        return 0
    return min(8, max(0, int(math.ceil(-math.log10(span))) + 1))


def _format_number(value, decimals):
    value = 0.0 if abs(value) < 1e-12 else value
    sign = '-' if value < 0 else ''
    if decimals == 0:
        text = '{:,.0f}'.format(abs(value)).replace(',', ' ')
    else:
        text = ('{:,.%df}' % decimals).format(abs(value)).rstrip('0').rstrip('.')
    return sign + text.replace(',', ' ')


def _labels_for_breaks(breaks):
    numbers = [float(value) for value in breaks]
    decimals = _decimals(numbers)
    labels = []
    for index in range(len(numbers) - 1):
        lower, upper = numbers[index], numbers[index + 1]
        if index == 0 and lower <= 0 < upper:
            labels.append('< ' + _format_number(upper, decimals))
        else:
            labels.append('%s–%s' % (_format_number(lower, decimals),
                                     _format_number(upper, decimals)))
    return labels


def readability_score(values, breaks, labels=None):
    """0–100 visual/readability score for one classification.

    Scoring rules (documented for the thesis):

    * 40 points × tidy-boundary ratio: a boundary counts as tidy when it is an integer or a
      1/1.5/2/2.5/3/4/5/7.5/10 multiple of a power of ten.
    * 20 points × unique-label ratio: repeated class labels reduce the score proportionally.
    * 40 points × tail handling: non-skewed data receive full marks; for right-skewed data a capped
      top label (``> cap``) or a tail span <= 35 % receives full marks, 35–60 % receives 24 points,
      and a huge uncapped tail receives 0.

    The result is clamped to ``[0, 100]`` and rounded to one decimal.
    """
    array = _as_array(values)
    boundaries = _sanitize_breaks(array, breaks)
    k = len(boundaries) - 1
    if labels is None or len(labels) != k:
        labels = _labels_for_breaks(boundaries)
    internal = boundaries[1:-1]
    tidy_ratio = (sum(1 for value in internal if _is_tidy_boundary(value)) / len(internal)
                  if internal else 1.0)
    unique_ratio = len(set(labels)) / float(len(labels)) if labels else 1.0
    tail_score = 1.0
    if _is_right_skewed(array):
        capped = bool(labels and str(labels[-1]).strip().startswith('>'))
        span = boundaries[-1] - boundaries[0]
        tail_fraction = (boundaries[-1] - boundaries[-2]) / span if span > 0 else 0.0
        if capped or tail_fraction <= 0.35:
            tail_score = 1.0
        elif tail_fraction <= 0.60:
            tail_score = 0.6
        else:
            tail_score = 0.0
    score = 40.0 * tidy_ratio + 20.0 * unique_ratio + 40.0 * tail_score
    return float(round(min(100.0, max(0.0, score)), 1))


def build_sample(name, seed=42):
    """Build one deterministic synthetic sample by name.

    ``population_right_skew``: 60 zeros, log-normal core, 300 mid values, 38 tail values and the
    explicit extremes 10,000/20,000.  ``dem_normal`` is Normal(1500, 180) clipped to 850..2100.
    ``gwr_signed`` mixes negative and positive local coefficients asymmetrically.  The
    ``nightlight_zero_inflated`` sample is 80 % zeros/low values with 150 bright city-core pixels.
    """
    name = str(name).strip().lower()
    if name not in SAMPLE_NAMES:
        raise ValueError('sample must be one of %s' % (', '.join(SAMPLE_NAMES),))
    if isinstance(seed, bool) or not isinstance(seed, (int, np.integer)):
        raise ValueError('seed must be an integer')
    seed = int(seed)
    if name == 'population_right_skew':
        rng = np.random.default_rng(seed)
        core = rng.lognormal(mean=1.2, sigma=0.9, size=1600)
        mid = rng.uniform(50.0, 300.0, size=300)
        tail = rng.uniform(500.0, 5000.0, size=38)
        return np.concatenate([np.zeros(60), core, mid, tail, [10000.0, 20000.0]])
    if name == 'dem_normal':
        rng = np.random.default_rng(seed + 1)
        normal = np.clip(rng.normal(1500.0, 180.0, size=1998), 850.0, 2100.0)
        return np.concatenate([normal, [850.0, 2100.0]])
    if name == 'gwr_signed':
        rng = np.random.default_rng(seed + 2)
        negative = rng.normal(-0.7, 0.35, size=700)
        positive = rng.normal(1.0, 0.5, size=1200)
        return np.concatenate([negative, np.zeros(100), positive])
    rng = np.random.default_rng(seed + 3)
    zeros = np.zeros(1000)
    low = rng.uniform(0.1, 2.0, size=650)
    mid = rng.uniform(5.0, 30.0, size=200)
    high = rng.uniform(100.0, 1200.0, size=150)
    return np.concatenate([zeros, low, mid, high])


def _sample_stats(values):
    array = _as_array(values)
    mean = float(array.mean())
    std = float(array.std())
    skew = float(np.mean(((array - mean) / std) ** 3)) if std > 0 else 0.0
    return {
        'n': int(array.size),
        'min': float(array.min()),
        'max': float(array.max()),
        'mean': round(mean, 6),
        'median': round(float(np.median(array)), 6),
        'zero_share': round(float(np.mean(array == 0.0)), 6),
        'skewness': round(skew, 6),
    }


def _equal_interval(values, classes):
    array = _as_array(values)
    lo, hi = float(array.min()), float(array.max())
    if hi <= lo:
        return [lo, hi]
    return [float(value) for value in np.linspace(lo, hi, classes + 1)]


def _quantile(values, classes):
    array = _as_array(values)
    boundaries = np.quantile(array, np.linspace(0.0, 1.0, classes + 1))
    unique = np.unique(boundaries)
    if unique.size < 2:
        return [float(array.min()), float(array.max())]
    return [float(value) for value in unique]


def _stddev(values, classes):
    array = _as_array(values)
    lo, hi = float(array.min()), float(array.max())
    mean, std = float(array.mean()), float(array.std())
    if std <= 0 or hi <= lo:
        return [lo, hi]
    negative_count = (classes - 1) // 2
    positive_count = (classes - 1) - negative_count
    offsets = list(range(-negative_count, 0)) + list(range(1, positive_count + 1))
    boundaries = [lo]
    for offset in offsets:
        value = mean + offset * std
        if lo < value < hi:
            boundaries.append(float(value))
    boundaries.append(hi)
    unique = np.unique(boundaries)
    return [float(value) for value in unique]


def _classifier_breaks(method, values, classes):
    """Return ``(breaks, labels, method_used)`` for a baseline or T01 classifier."""
    if method == 'equal_interval':
        breaks = _equal_interval(values, classes)
        return breaks, _labels_for_breaks(breaks), method
    if method == 'quantile':
        breaks = _quantile(values, classes)
        return breaks, _labels_for_breaks(breaks), method
    if method == 'stddev':
        breaks = _stddev(values, classes)
        return breaks, _labels_for_breaks(breaks), method
    engine = _import_sibling('classify_engine')
    result = engine.auto_breaks(_as_array(values).tolist(), classes=classes, method=method)
    return [float(value) for value in result['breaks']], list(result['labels']), result['method_used']


def benchmark_classifiers(seed=42, classes=7):
    """Compare four classic classifiers with T01 ``auto_breaks`` on four samples.

    Returns a dict with ``seed``, ``classes``, ``methods``, ``samples`` (statistics), ``rows``
    (one row per sample × method) and ``summary`` (per-method means plus the best readability
    method).  All metrics are computed with :func:`gvf`, :func:`norm_entropy`,
    :func:`zero_split_ok` and :func:`readability_score`.
    """
    if isinstance(classes, bool) or not isinstance(classes, (int, np.integer)) or classes < 2:
        raise ValueError('classes must be an integer >= 2')
    classes = int(classes)
    samples = {name: build_sample(name, seed) for name in SAMPLE_NAMES}
    rows = []
    for name, values in samples.items():
        for method in CLASSIFICATION_METHODS:
            breaks, labels, method_used = _classifier_breaks(method, values, classes)
            rows.append({
                'sample': name,
                'method': method,
                'method_used': method_used,
                'gvf': round(gvf(values, breaks), 6),
                'norm_entropy': round(norm_entropy(values, breaks), 6),
                'zero_split_ok': zero_split_ok(values, breaks),
                'readability_score': readability_score(values, breaks, labels),
                'break_count': len(breaks) - 1,
                'breaks': [_clean_number(value) for value in breaks],
                'labels': labels,
            })
    summary = []
    for method in CLASSIFICATION_METHODS:
        method_rows = [row for row in rows if row['method'] == method]
        summary.append({
            'method': method,
            'mean_gvf': round(float(np.mean([row['gvf'] for row in method_rows])), 6),
            'mean_norm_entropy': round(float(np.mean([row['norm_entropy'] for row in method_rows])), 6),
            'mean_readability_score': round(float(np.mean([row['readability_score'] for row in method_rows])), 3),
            'zero_split_pass_count': sum(1 for row in method_rows if row['zero_split_ok'] is True),
        })
    best = max(summary, key=lambda item: (item['mean_readability_score'], item['mean_gvf']))
    return {
        'seed': int(seed),
        'classes': classes,
        'methods': list(CLASSIFICATION_METHODS),
        'samples': {name: _sample_stats(values) for name, values in samples.items()},
        'rows': rows,
        'summary': {
            'by_method': summary,
            'best_method_by_readability': best['method'],
        },
    }


# ---------------------------------------------------------------------------
# Experiment 2: layout optimizer
# ---------------------------------------------------------------------------

def _sw_ne_diagonal():
    t = np.linspace(0.0, 1.0, 60)
    centre_x = 0.12 + 0.76 * t
    centre_y = 0.12 + 0.76 * t
    half_width = 0.035 + 0.018 * np.sin(np.pi * t)
    normal = (-1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0))
    upper = np.column_stack([centre_x + normal[0] * half_width,
                             centre_y + normal[1] * half_width])
    lower = np.column_stack([centre_x - normal[0] * half_width,
                             centre_y - normal[1] * half_width])[::-1]
    return [np.vstack([upper, lower]).tolist()]


def _circle(centre_x, centre_y, radius, count=48):
    angles = np.linspace(0.0, 2.0 * np.pi, count, endpoint=False)
    return np.column_stack([centre_x + radius * np.cos(angles),
                            centre_y + radius * np.sin(angles)]).tolist()


def _dumbbell():
    # Two lobes joined by a narrow bridge; expressed as multiple rings so the optimizer can
    # rasterize the union just like a multi-island region.
    left = _circle(0.28, 0.50, 0.16)
    right = _circle(0.72, 0.50, 0.16)
    bridge = [[0.28, 0.44], [0.72, 0.44], [0.72, 0.56], [0.28, 0.56]]
    return [left, right, bridge]


def _region_polygons(region, optimizer):
    if region in optimizer.GEOMETRY_TYPES:
        return optimizer.sample_region_polygons(region)
    if region == 'sw_ne_diagonal':
        return _sw_ne_diagonal()
    if region == 'dumbbell':
        return _dumbbell()
    raise ValueError('unknown benchmark region %r' % (region,))


def benchmark_layout_optimizer():
    """Run T05 on seven region shapes and T04 QA on every resulting layout.

    Returns ``{'records': [...], 'summary': {...}}``.  Each record contains the fields required by
    the thesis table; the summary averages baseline/optimized occlusion, reduction and elapsed time
    and asserts that every optimized layout is not worse than its baseline and every QA run passes.
    """
    optimizer = _import_sibling('layout_optimizer')
    qa_checker = _import_sibling('map_qa_checker')
    records = []
    for region in REGION_NAMES:
        polygons = _region_polygons(region, optimizer)
        result = optimizer.optimize_journal_layout(polygons)
        metrics = result['metrics']
        qa_report = qa_checker.run_map_qa(
            {'export_dpi': 300, 'title': 'Layout benchmark', 'font': 'SimSun'},
            result['qa_layout_meta'],
        )
        records.append({
            'region': region,
            'geometry_type': result['geometry_type'],
            'aspect_ratio': round(float(result['aspect_ratio']), 6),
            'baseline_overlap_ratio': round(float(metrics['baseline_overlap_ratio']), 6),
            'optimized_overlap_ratio': round(float(metrics['overlap_ratio']), 6),
            'overlap_reduction': round(float(metrics['overlap_reduction']), 6),
            'relative_reduction_pct': round(float(metrics['relative_reduction_pct']), 3),
            'fill_ratio': round(float(metrics['fill_ratio']), 6),
            'shift_ratio': [round(float(value), 6) for value in result['shift_ratio']],
            'elapsed_ms': round(float(metrics['elapsed_ms']), 3),
            'qa_passed': bool(qa_report['passed']),
            'qa_score': float(qa_report['score']),
        })
    summary = {
        'mean_baseline_overlap_ratio': round(float(np.mean(
            [record['baseline_overlap_ratio'] for record in records])), 6),
        'mean_optimized_overlap_ratio': round(float(np.mean(
            [record['optimized_overlap_ratio'] for record in records])), 6),
        'mean_overlap_reduction': round(float(np.mean(
            [record['overlap_reduction'] for record in records])), 6),
        'mean_relative_reduction_pct': round(float(np.mean(
            [record['relative_reduction_pct'] for record in records])), 3),
        'mean_elapsed_ms': round(float(np.mean(
            [record['elapsed_ms'] for record in records])), 3),
        'all_optimized_not_worse': all(
            record['optimized_overlap_ratio'] <= record['baseline_overlap_ratio'] + 1e-12
            for record in records),
        'all_qa_passed': all(record['qa_passed'] for record in records),
        'region_count': len(records),
    }
    return {'records': records, 'summary': summary}


# ---------------------------------------------------------------------------
# Experiment 3: storage and cache comparison
# ---------------------------------------------------------------------------

def _normalise_storage_records(records):
    if records is None:
        raw = [dict(record) for record in DEFAULT_STORAGE_RECORDS]
        baseline_mb = None
    elif isinstance(records, dict):
        raw = [dict(record) for record in records.get('records', [])]
        baseline_mb = records.get('baseline_mb')
    elif isinstance(records, (list, tuple)):
        raw = [dict(record) for record in records]
        baseline_mb = None
    else:
        raise ValueError('records must be a list of dicts or None')
    if not raw:
        raise ValueError('records must not be empty')
    for index, record in enumerate(raw):
        if not isinstance(record, dict):
            raise ValueError('record %d must be a dict' % index)
        name = record.get('name')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('record %d needs a non-empty name' % index)
        size = record.get('size_mb')
        if not isinstance(size, (int, float)) or isinstance(size, bool) or not math.isfinite(size) \
                or size <= 0:
            raise ValueError('record %s size_mb must be positive' % name)
        for key in ('cold_seconds', 'warm_ms'):
            value = record.get(key)
            if value is not None and (not isinstance(value, (int, float))
                                      or isinstance(value, bool) or not math.isfinite(value)
                                      or value <= 0):
                raise ValueError('record %s %s must be positive or None' % (name, key))
    baseline_index = next((index for index, record in enumerate(raw)
                           if record.get('is_baseline')), None)
    if baseline_index is None:
        # Custom callers usually put the baseline first; fall back to the largest dataset so an
        # unordered custom list still compares every clip against a sensible baseline.
        baseline_index = max(range(len(raw)), key=lambda index: float(raw[index]['size_mb']))
    if baseline_mb is None:
        baseline_mb = float(raw[baseline_index]['size_mb'])
    if not isinstance(baseline_mb, (int, float)) or isinstance(baseline_mb, bool) \
            or not math.isfinite(baseline_mb) or baseline_mb <= 0:
        raise ValueError('baseline_mb must be positive')
    return raw, baseline_index, float(baseline_mb)


def benchmark_storage_comparison(records=None):
    """Compute storage reduction and warm-cache speedup against the 50 GB local baseline.

    ``storage_reduction_pct = (baseline_mb - size_mb) / baseline_mb * 100`` and
    ``cache_speedup_x = cold_seconds * 1000 / warm_ms``.  The record with ``is_baseline=True``
    is the denominator; without that flag the largest record is used (the built-in 50 GB package is
    the first and largest).  ``records`` accepts a custom list of
    ``{'name', 'size_mb', 'cold_seconds', 'warm_ms'}`` dicts.
    """
    raw, baseline_index, baseline_mb = _normalise_storage_records(records)
    computed = []
    for index, record in enumerate(raw):
        size_mb = float(record['size_mb'])
        reduction = (baseline_mb - size_mb) / baseline_mb * 100.0
        cold = record.get('cold_seconds')
        warm = record.get('warm_ms')
        speedup = (float(cold) * 1000.0 / float(warm)) if cold is not None and warm is not None else None
        computed.append({
            'name': record['name'],
            'size_mb': round(size_mb, 6),
            'cold_seconds': None if cold is None else round(float(cold), 6),
            'warm_ms': None if warm is None else round(float(warm), 6),
            'storage_reduction_pct': round(reduction, 4),
            'cache_speedup_x': None if speedup is None else round(speedup, 2),
            'is_baseline': index == baseline_index,
        })
    non_baseline = [record for record in computed if not record['is_baseline']]
    speedups = [record['cache_speedup_x'] for record in computed
                if record['cache_speedup_x'] is not None]
    return {
        'baseline_mb': round(baseline_mb, 6),
        'records': computed,
        'summary': {
            'best_storage_reduction_pct': max(
                (record['storage_reduction_pct'] for record in non_baseline), default=0.0),
            'mean_storage_reduction_pct': round(float(np.mean(
                [record['storage_reduction_pct'] for record in non_baseline])), 4)
            if non_baseline else 0.0,
            'best_cache_speedup_x': max(speedups) if speedups else None,
            'all_storage_reduction_gt_99': bool(non_baseline) and all(
                record['storage_reduction_pct'] > 99.0 for record in non_baseline),
            'all_cache_speedup_gt_2000': bool(speedups) and all(value > 2000.0 for value in speedups),
        },
    }


# ---------------------------------------------------------------------------
# Report and CLI
# ---------------------------------------------------------------------------

def _value_text(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        return ('%.6f' % value).rstrip('0').rstrip('.')
    if isinstance(value, (list, tuple)):
        return ' | '.join(_value_text(item) for item in value)
    return str(value)


def _csv_value(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (list, tuple)):
        return ' | '.join(_value_text(item) for item in value)
    return value


def _markdown_table(headers, rows):
    escape = lambda value: str(value).replace('|', '\\|').replace('\n', '<br>')
    lines = ['| ' + ' | '.join(escape(header) for header in headers) + ' |',
             '| ' + ' | '.join('---' for _ in headers) + ' |']
    for row in rows:
        lines.append('| ' + ' | '.join(escape(row.get(header, '')) for header in headers) + ' |')
    return '\n'.join(lines)


def _classification_rows(result):
    rows = []
    for row in result['rows']:
        copy = dict(row)
        copy['zero_split_ok'] = '' if row['zero_split_ok'] is None else row['zero_split_ok']
        copy['breaks'] = ' | '.join(_value_text(value) for value in row['breaks'])
        copy['labels'] = ' | '.join(row['labels'])
        rows.append(copy)
    return rows


def _layout_rows(result):
    rows = []
    for record in result['records']:
        copy = dict(record)
        copy['shift_ratio'] = '%.6f;%.6f' % tuple(record['shift_ratio'])
        rows.append(copy)
    return rows


def _build_report(classification, layout, storage):
    best = classification['summary']['best_method_by_readability']
    layout_summary = layout['summary']
    storage_summary = storage['summary']
    lines = [
        '# 毕设定量对比实验报告',
        '',
        '> 本报告由 `scripts/benchmark_experiments.py` 自动生成，固定随机种子，离线可复现。',
        '',
        '## 核心结论摘要',
        '',
        '- 分级实验：%d 个样本 × %d 种方法，共 %d 行；按平均可读性得分最优方法为 `%s`。'
        % (len(classification['samples']), len(classification['methods']),
           len(classification['rows']), best),
        '- 布局实验：%d 个区域，平均基线遮挡率 %.4f，平均优化后遮挡率 %.4f，平均相对降幅 %.2f%%，T04 QA 全部通过=%s。'
        % (layout_summary['region_count'],
           layout_summary['mean_baseline_overlap_ratio'],
           layout_summary['mean_optimized_overlap_ratio'],
           layout_summary['mean_relative_reduction_pct'],
           '是' if layout_summary['all_qa_passed'] else '否'),
        '- 存储实验：最佳存储压缩率 %.4f%%，最佳热缓存加速比 %s×；全部非基线的压缩率>99%%=%s，'
        '全部热缓存加速比>2000×=%s。'
        % (storage_summary['best_storage_reduction_pct'],
           'N/A' if storage_summary['best_cache_speedup_x'] is None
           else _value_text(storage_summary['best_cache_speedup_x']),
           '是' if storage_summary['all_storage_reduction_gt_99'] else '否',
           '是' if storage_summary['all_cache_speedup_gt_2000'] else '否'),
        '',
        '## 实验 1：分级算法对比',
        '',
        _markdown_table(CSV_HEADERS['classification'], _classification_rows(classification)),
        '',
        '## 实验 2：异形研究区自适应防碰撞构图',
        '',
        _markdown_table(CSV_HEADERS['layout'], _layout_rows(layout)),
        '',
        '## 实验 3：云原生按需裁剪 vs 50 GB 本地离线包',
        '',
        _markdown_table(CSV_HEADERS['storage'], storage['records']),
        '',
    ]
    return '\n'.join(lines)


def _write_csv(path, headers, rows):
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow({header: _csv_value(row.get(header)) for header in headers})


def run_all_benchmarks(output_dir=None, seed=42):
    """Run all three experiments; optionally write CSVs and the Markdown thesis report.

    Returns ``{'classification', 'layout', 'storage', 'report_markdown', 'artifacts'}`` (plus
    ``exp1``/``exp2``/``exp3`` aliases).  When ``output_dir`` is given it is created if needed and
    the three CSVs and ``benchmark_report.md`` are written there.
    """
    classification = benchmark_classifiers(seed=seed)
    layout = benchmark_layout_optimizer()
    storage = benchmark_storage_comparison()
    report = _build_report(classification, layout, storage)
    artifacts = {}
    if output_dir is not None:
        directory = Path(output_dir)
        if directory.exists() and not directory.is_dir():
            raise ValueError('output_dir exists but is not a directory: %s' % directory)
        directory.mkdir(parents=True, exist_ok=True)
        files = {
            'exp1_classification.csv': (CSV_HEADERS['classification'],
                                         _classification_rows(classification)),
            'exp2_layout.csv': (CSV_HEADERS['layout'], _layout_rows(layout)),
            'exp3_storage.csv': (CSV_HEADERS['storage'], storage['records']),
        }
        for filename, (headers, rows) in files.items():
            path = directory / filename
            _write_csv(path, headers, rows)
            artifacts[filename] = str(path)
        report_path = directory / 'benchmark_report.md'
        report_path.write_text(report, encoding='utf-8', newline='\n')
        artifacts['benchmark_report.md'] = str(report_path)
    return {
        'classification': classification,
        'layout': layout,
        'storage': storage,
        'exp1': classification,
        'exp2': layout,
        'exp3': storage,
        'report_markdown': report,
        'artifacts': artifacts,
    }


def main(argv=None):
    """CLI: ``python scripts/benchmark_experiments.py --out <dir> [--seed 42]``."""
    parser = argparse.ArgumentParser(description='Run the GeoCarto graduation thesis benchmarks.')
    parser.add_argument('--out', default=None, help='Directory for CSV and Markdown artifacts.')
    parser.add_argument('--seed', type=int, default=42, help='Random seed (default 42).')
    args = parser.parse_args(argv)
    result = run_all_benchmarks(args.out, seed=args.seed)
    if args.out:
        for name, path in result['artifacts'].items():
            print('%s: %s' % (name, path))
    else:
        print(result['report_markdown'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
