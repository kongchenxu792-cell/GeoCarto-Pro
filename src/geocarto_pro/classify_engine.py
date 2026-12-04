"""Adaptive classification breaks for skewed, ordinary and signed data.

The engine uses only the Python standard library.  NumPy arrays and any iterable of numbers are
accepted, so it runs inside ArcGIS Pro without ArcPy, pandas, scikit-learn or SciPy.

Contract
--------
``auto_breaks(values, classes=7, method='auto')`` returns a dict:

* ``breaks``     -- ascending class boundaries, including the lower and the upper bound, so the
                    number of classes is ``len(breaks) - 1``.  This matches ``builtin_figure``'s
                    ``breaks`` argument, which also includes the lower bound.
* ``labels``     -- one human-readable label per class.
* ``method_used``-- ``constant``, ``log_ladder``, ``log_ladder_capped``, ``jenks``, ``nice`` or
                    ``zero_centered`` (or the explicitly requested method).
* ``skewness``   -- sample skewness (third standardised moment); 0.0 for constant data.
* ``capped``     -- True when the top class is printed as ``> cap`` instead of a huge span.

Automatic behaviour
-------------------
**Extremely right-skewed non-negative data** (population density, night lights) switches to a
log-style ladder of round numbers and caps the top class, e.g.::

    breaks = [0, 10, 25, 50, 100, 200, 500, 1000, 20000]
    labels = ['< 10', '10-25', ..., '500-1 000', '> 1 000']

The final boundary is still the true maximum, so values above the cap are not lost; only the
label is shortened.  **Signed data that straddles zero** (GWR coefficients) keeps 0 as a class
boundary.  **Ordinary continuous data** uses Jenks natural breaks rounded to tidy values.  The
explicit ``method='nice'`` uses equal intervals on a 1/2/2.5/5 step, and ``method='log'`` forces
the log ladder.

This module deliberately does not import ArcPy; the central integration layer can mount it in
``builtin_figure`` once reviewed.
"""

import math

__all__ = ['auto_breaks']

_METHODS = ('auto', 'jenks', 'nice', 'log')
_NICE = (1.0, 2.0, 2.5, 5.0, 10.0)
_DASH = '\u2013'
_MINUS = '-'
_TINY = 1e-15


# ---------------------------------------------------------------------------
# input handling and basic statistics
# ---------------------------------------------------------------------------

def _numbers(values):
    """Flatten an iterable (or NumPy array) into finite floats; skip None/NaN/Inf."""
    if values is None:
        return []
    if hasattr(values, 'ravel') and not isinstance(values, (list, tuple)):
        values = values.ravel()
    if hasattr(values, 'tolist') and not isinstance(values, (list, tuple)):
        values = values.tolist()
    try:
        iterator = iter(values)
    except TypeError:
        values = [values]
        iterator = iter(values)
    out = []
    for item in iterator:
        if item is None:
            continue
        if hasattr(item, 'tolist') and not isinstance(item, (str, bytes)):
            item = item.tolist()
        if isinstance(item, (list, tuple, set)) or (
                hasattr(item, '__iter__') and not isinstance(item, (str, bytes))):
            out.extend(_numbers(item))
            continue
        try:
            number = float(item)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            out.append(number)
    return out


def _sample(values, limit=1200):
    """Evenly spaced sample of already sorted data (keeps Jenks/statistics fast)."""
    if len(values) <= limit:
        return values
    step = (len(values) - 1) / float(limit - 1)
    return [values[int(round(i * step))] for i in range(limit)]


def _quantile(sorted_values, q):
    if not sorted_values:
        raise ValueError('quantile of empty data')
    if q <= 0:
        return sorted_values[0]
    if q >= 1:
        return sorted_values[-1]
    position = (len(sorted_values) - 1) * q
    low = int(math.floor(position))
    high = int(math.ceil(position))
    fraction = position - low
    return sorted_values[low] * (1.0 - fraction) + sorted_values[high] * fraction


def _skewness(values):
    """Population skewness of a sample; 0.0 when the variance is zero."""
    count = len(values)
    if count < 2:
        return 0.0
    mean = sum(values) / count
    second = sum((value - mean) ** 2 for value in values) / count
    if second <= 0.0:
        return 0.0
    deviation = math.sqrt(second)
    return sum(((value - mean) / deviation) ** 3 for value in values) / count


# ---------------------------------------------------------------------------
# tidy numbers and labels
# ---------------------------------------------------------------------------

def _clean(value):
    """Remove floating noise and normalise exact zero."""
    value = float(value)
    if abs(value) < _TINY:
        return 0.0
    if abs(value - round(value)) < max(_TINY, 1e-12 * abs(value)):
        return float(round(value))
    return round(value, 12)


def _nice_step(value):
    """Smallest 1/2/2.5/5/10 multiple of a power of ten that is >= value."""
    if not math.isfinite(value) or value <= 0:
        return 1.0
    exponent = int(math.floor(math.log10(value)))
    base = 10.0 ** exponent
    tolerance = 1e-9 * max(base, abs(value))
    for multiple in _NICE:
        if multiple * base >= value - tolerance:
            return _clean(multiple * base)
    return _clean(10.0 * base)


def _nice_ceil(value):
    """Smallest round number >= value."""
    if not math.isfinite(value) or value <= 0:
        return 0.0
    exponent = int(math.floor(math.log10(value)))
    base = 10.0 ** exponent
    tolerance = 1e-9 * max(base, abs(value))
    for multiple in _NICE:
        if multiple * base >= value - tolerance:
            return _clean(multiple * base)
    return _clean(10.0 * base)


def _nice_floor(value):
    """Largest round number <= value."""
    if not math.isfinite(value) or value <= 0:
        return 0.0
    exponent = int(math.floor(math.log10(value)))
    base = 10.0 ** exponent
    tolerance = 1e-9 * max(base, abs(value))
    for multiple in reversed(_NICE):
        if multiple * base <= value + tolerance:
            return _clean(multiple * base)
    return _clean(base)


def _span_decimals(span):
    """Decimal places that keep a class step visible for the data's actual magnitude."""
    if not math.isfinite(span) or span <= 0:
        return 0
    if span >= 50:
        return 0
    return min(8, max(0, int(math.ceil(-math.log10(span))) + 1))


def _decimal_places(values):
    decimals = 0
    for value in values:
        if not math.isfinite(value) or abs(value) < _TINY:
            continue
        for place in range(0, 7):
            if abs(value - round(value, place)) <= max(_TINY, 1e-9 * abs(value)):
                decimals = max(decimals, place)
                break
        else:
            decimals = max(decimals, 4)
    return decimals


def _format_number(value, decimals):
    value = 0.0 if abs(value) < _TINY else value
    sign = _MINUS if value < 0 else ''
    text = ('{:,.%df}' % decimals).format(abs(value))
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return sign + text.replace(',', ' ')


def _labels(breaks, capped=False, decimals=None, open_low=False):
    """One label per interval; the capped top class is printed as '> cap'."""
    classes = len(breaks) - 1
    use_open_low = (
        open_low and classes >= 2 and breaks[0] >= 0 < breaks[1]
        and breaks[0] < breaks[1] * 0.25
    )
    if decimals is None:
        start = 1 if use_open_low else 0
        end = len(breaks) - 1 if (capped and classes >= 2) else len(breaks)
        shown = breaks[start:end] if end > start else breaks
        decimals = _decimal_places(shown)
    fmt = lambda value: _format_number(value, decimals)
    labels = []
    for index in range(classes):
        lower, upper = breaks[index], breaks[index + 1]
        if capped and index == classes - 1:
            labels.append('> ' + fmt(breaks[-2]))
        elif index == 0 and (lower <= 0 < upper or use_open_low):
            labels.append('< ' + fmt(upper))
        else:
            separator = (' ' + _DASH + ' ') if (lower < 0 or upper < 0) else _DASH
            labels.append(fmt(lower) + separator + fmt(upper))
    return labels


def _result(breaks, method, skewness, capped=False, decimals=None, open_low=False):
    return {
        'breaks': [_clean(value) for value in breaks],
        'labels': _labels(breaks, capped, decimals, open_low=open_low),
        'method_used': method,
        'skewness': round(float(skewness), 6),
        'capped': bool(capped),
    }


def _constant_result(value):
    return {
        'breaks': [_clean(value), _clean(value)],
        'labels': ['= ' + _format_number(value, _decimal_places([value]))],
        'method_used': 'constant',
        'skewness': 0.0,
        'capped': False,
    }


def _single_result(lower, upper, method, skewness):
    return _result([lower, upper], method, skewness, False)


# ---------------------------------------------------------------------------
# natural breaks (Jenks)
# ---------------------------------------------------------------------------

def _jenks_upper(values, classes):
    """Jenks natural breaks (Fisher's dynamic programme); returns class upper bounds.

    Values must be sorted; a sample is used so the O(n^2 k) programme stays fast on rasters.
    """
    data = sorted(values)
    sample = _sample(data)
    if len(sample) > 1200:  # defensive: _sample already caps at 1200
        step = (len(sample) - 1) / 1199.0
        sample = [sample[int(round(i * step))] for i in range(1200)]
    n = len(sample)
    unique = len(set(sample))
    k = max(1, min(int(classes), unique))
    if k <= 1:
        return [sample[-1]]

    lower = [[0] * (k + 1) for _ in range(n + 1)]
    cost = [[0.0] * (k + 1) for _ in range(n + 1)]
    for j in range(1, k + 1):
        lower[1][j] = 1
        for i in range(2, n + 1):
            cost[i][j] = float('inf')
    for length in range(2, n + 1):
        first_sum = second_sum = count = 0.0
        variance = 0.0
        for offset in range(1, length + 1):
            index = length - offset + 1
            value = sample[index - 1]
            first_sum += value
            second_sum += value * value
            count += 1
            variance = second_sum - first_sum * first_sum / count
            previous = index - 1
            if previous:
                for j in range(2, k + 1):
                    candidate = variance + cost[previous][j - 1]
                    if cost[length][j] >= candidate:
                        lower[length][j] = index
                        cost[length][j] = candidate
        lower[length][1] = 1
        cost[length][1] = variance

    bounds = [0.0] * k
    bounds[k - 1] = sample[-1]
    index = n
    for j in range(k, 1, -1):
        cut = lower[index][j] - 2
        bounds[j - 2] = sample[cut]
        index = lower[index][j] - 1
    return bounds


def _jenks_result(values, lower, upper, classes, skewness):
    if classes <= 1:
        return _single_result(lower, upper, 'jenks', skewness)
    span = upper - lower
    decimals = _span_decimals(span)
    step = 10.0 ** -decimals
    start = _clean(math.floor(lower / step) * step)
    raw = [_clean(round(value, decimals)) for value in _jenks_upper(values, classes)]
    bounds = []
    for index, value in enumerate(raw):
        floor = start if not bounds else bounds[-1]
        if value <= floor:
            if index == 0 and len(raw) > 1:
                value = _clean(round(start + (raw[1] - start) / 2.0, decimals))
            if value <= floor:
                value = _clean(floor + step)
        bounds.append(value)
    if bounds[-1] < upper:
        target = _clean(math.ceil(upper / step - 1e-9) * step)
        if len(bounds) > 1 and target <= bounds[-2]:
            target = _clean(bounds[-2] + step)
        bounds[-1] = target
    return _result([start] + bounds, 'jenks', skewness, False, decimals)


# ---------------------------------------------------------------------------
# equal intervals on a tidy step
# ---------------------------------------------------------------------------

def _nice_result(lower, upper, classes, skewness):
    if classes <= 1:
        return _single_result(lower, upper, 'nice', skewness)
    span = upper - lower
    step = _nice_step(span / float(classes))
    if step <= 0:
        step = span / float(classes)
    start = _clean(math.floor(lower / step) * step)
    bounds = []
    for index in range(1, classes + 1):
        value = _clean(start + index * step)
        if bounds and value <= bounds[-1]:
            value = _clean(bounds[-1] + step)
        bounds.append(value)
    if bounds[-1] < upper:
        target = _clean(math.ceil(upper / step - 1e-9) * step)
        if len(bounds) > 1 and target <= bounds[-2]:
            target = _clean(bounds[-2] + step)
        bounds[-1] = target
    decimals = _decimal_places([start, step])
    return _result([start] + bounds, 'nice', skewness, False, decimals)


# ---------------------------------------------------------------------------
# log ladder for extremely right-skewed data
# ---------------------------------------------------------------------------

def _log_anchor(values, lower, upper):
    """First round value where the ladder starts: a low positive quantile, never tiny."""
    anchor = 0.0
    for q in (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.99):
        value = _quantile(values, q)
        if value > lower:
            anchor = _nice_floor(value)
            break
    if anchor <= lower:
        positive = next((value for value in values if value > lower), upper)
        anchor = positive
    if anchor >= upper * 0.75:
        # The first positive quantile is already at the cap (zero-heavy sample); start lower so the
        # ladder still has readable rungs below the cap.
        anchor = max(lower, _nice_ceil(upper / 100.0))
    if upper > 0:
        anchor = max(anchor, upper * 1e-9)
    return min(max(anchor, lower), upper)


def _ladder_candidates(values, lower, upper, anchor):
    if upper <= anchor:
        return []
    low_exponent = int(math.floor(math.log10(anchor))) if anchor > 0 else int(math.floor(math.log10(upper)))
    high_exponent = int(math.floor(math.log10(upper)))
    candidates = set()
    for exponent in range(high_exponent, low_exponent - 1, -1):
        base = 10.0 ** exponent
        for multiple in (1.0, 2.0, 2.5, 5.0):
            value = _clean(multiple * base)
            if lower < value and value >= anchor and value < upper:
                candidates.add(value)
    return sorted(candidates)


def _ladder_thresholds(values, lower, upper, count):
    if count <= 0 or upper <= lower:
        return []
    anchor = _log_anchor(values, lower, upper)
    candidates = _ladder_candidates(values, lower, upper, anchor)
    if not candidates:
        return []
    if len(candidates) > count:
        if count == 1:
            chosen = [candidates[len(candidates) // 2]]
        else:
            indices = [int(round(i * (len(candidates) - 1) / float(count - 1))) for i in range(count)]
            chosen = [candidates[index] for index in sorted(set(indices))]
    else:
        chosen = list(candidates)
    return [_clean(value) for value in chosen[:count]]


def _choose_cap(values, lower, upper, classes):
    """Choose a round cap so the extreme top is labelled '> cap' instead of a huge span."""
    if classes < 2 or upper <= 0 or lower >= upper:
        return upper, False
    # Never cap below the round value that splits off the top 0.1% of the data range; this keeps a
    # zero-heavy sample from producing empty classes below a cap that sits on the bulk value.
    minimum = _nice_floor(lower + (upper - lower) / 1000.0)
    # A high quantile normally gives the cap; for very small/zero-heavy samples where even the
    # high quantiles reach the maximum, step down until the cap is meaningfully below it.
    for q in (0.995, 0.99, 0.975, 0.95, 0.90, 0.75):
        value = _quantile(values, q)
        if value <= lower:
            continue
        cap = max(_nice_ceil(value), minimum)
        if lower < cap <= upper * 0.75:
            return cap, True
    fallback = max(_nice_ceil(upper / 10.0), minimum)
    if lower < fallback <= upper * 0.75:
        return fallback, True
    return upper, False


def _log_result(values, lower, upper, classes, skewness):
    if lower < 0:
        raise ValueError('method="log" requires non-negative values')
    if classes <= 1:
        return _single_result(lower, upper, 'log_ladder', skewness)
    cap, capped = _choose_cap(values, lower, upper, classes)
    internal_count = classes - 2 if capped else classes - 1
    internals = _ladder_thresholds(values, lower, cap if capped else upper, internal_count)
    if capped:
        uppers = internals + [cap, upper]
    else:
        uppers = internals + [upper]
    # A narrow range can yield fewer round thresholds than requested; keep a valid ladder.
    uppers = sorted(set(_clean(value) for value in uppers if lower < value <= upper))
    method = 'log_ladder_capped' if capped else 'log_ladder'
    return _result([lower] + uppers, method, skewness, capped, open_low=True)


# ---------------------------------------------------------------------------
# signed data: force zero as a boundary
# ---------------------------------------------------------------------------

def _crosses_zero(lower, upper):
    """Any field that spans zero is treated as signed: 0 must always be a break."""
    return lower < 0 < upper


def _zero_centered_result(values, lower, upper, classes, skewness):
    if classes <= 1:
        return _single_result(lower, upper, 'zero_centered', skewness)
    amplitude = max(abs(lower), abs(upper))
    raw = 2.0 * amplitude / float(classes)
    step = _nice_step(raw)
    if step <= 0:
        step = raw if raw > 0 else max(amplitude, 1.0)
    negative_index = int(math.floor(lower / step))
    positive_index = int(math.ceil(upper / step))
    # Keep the symmetric palette close to the requested class count.
    while positive_index - negative_index > classes * 2:
        bigger = _nice_step(step * 1.01)
        if bigger <= step:
            step *= 2.0
        else:
            step = bigger
        negative_index = int(math.floor(lower / step))
        positive_index = int(math.ceil(upper / step))
    breaks = [_clean(index * step) for index in range(negative_index, positive_index + 1)]
    breaks = [value for index, value in enumerate(breaks) if index == 0 or value > breaks[index - 1]]
    if breaks[0] > lower:
        breaks.insert(0, _clean(breaks[0] - step))
    if breaks[-1] < upper:
        breaks.append(_clean(breaks[-1] + step))
    if 0.0 not in breaks:
        breaks.append(0.0)
        breaks = sorted(set(breaks))
    return _result(breaks, 'zero_centered', skewness, False)


# ---------------------------------------------------------------------------
# automatic method choice
# ---------------------------------------------------------------------------

def _is_extreme_right(values, lower, upper, skewness):
    if lower < 0 or upper <= 0:
        return False
    p99 = _quantile(values, 0.99)
    ratio = p99 / upper if upper else 1.0
    mean = sum(values) / float(len(values))
    median = _quantile(values, 0.5)
    median_ratio = median / mean if mean > 0 else 1.0
    return ((ratio <= 0.35 and (skewness >= 2.5 or median_ratio <= 0.5))
            or ratio <= 0.05
            or (median_ratio <= 0.1 and skewness >= 1.0))


def auto_breaks(values, classes=7, method='auto'):
    """Return adaptive class breaks and labels for a numeric sample.

    Parameters
    ----------
    values : iterable of numbers or NumPy array
        Finite values are used; None/NaN/Inf are ignored.
    classes : int
        Target number of classes (>= 1).  The actual count can be lower when the data has fewer
        distinct values or the ladder has too few round thresholds.
    method : {'auto', 'jenks', 'nice', 'log'}
        ``auto`` detects extreme right skew and zero-crossing signed data; the others force a
        specific classifier.

    Returns
    -------
    dict
        ``breaks`` (ascending, includes both ends), ``labels`` (one per class), ``method_used``,
        ``skewness`` and ``capped``.

    Raises
    ------
    ValueError
        For empty/non-numeric input, an invalid method, or ``classes < 1``.
    """
    method = 'auto' if method is None else str(method).strip().lower()
    if method not in _METHODS:
        raise ValueError('method must be one of %s' % (', '.join(_METHODS),))
    try:
        classes = int(classes)
    except (TypeError, ValueError):
        raise ValueError('classes must be a positive integer')
    if classes < 1:
        raise ValueError('classes must be a positive integer')

    data = _numbers(values)
    if not data:
        raise ValueError('auto_breaks needs at least one finite numeric value')
    data.sort()
    lower, upper = data[0], data[-1]
    if lower == upper:
        return _constant_result(lower)

    sample = _sample(data)
    skewness = _skewness(sample)
    if classes == 1:
        return _single_result(lower, upper, method, skewness)

    if method == 'auto':
        if _crosses_zero(lower, upper):
            return _zero_centered_result(sample, lower, upper, classes, skewness)
        if _is_extreme_right(sample, lower, upper, skewness):
            return _log_result(sample, lower, upper, classes, skewness)
        return _jenks_result(sample, lower, upper, classes, skewness)
    if method == 'log':
        return _log_result(sample, lower, upper, classes, skewness)
    if method == 'nice':
        return _nice_result(lower, upper, classes, skewness)
    return _jenks_result(sample, lower, upper, classes, skewness)
