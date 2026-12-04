"""Adaptive anti-collision layout optimizer for irregular study areas (T05).

Pure NumPy + standard library (no shapely / scipy / matplotlib / arcpy). It answers one question for
the journal template: given the shape of a study area, where should the locator, the legend, the
scale bar and the north arrow go, and how should the map camera be shifted, so that the auxiliary
elements cover as little of the study area as possible?

Pipeline of :func:`optimize_journal_layout`:

1. :func:`analyze_geometry` normalizes the input (rings / single polygon / bbox), rasterizes the
   study area into the main map frame with a vectorized scan-line algorithm and classifies its shape
   (``compact`` | ``wide`` | ``tall`` | ``diagonal`` | ``multi_part``).
2. :func:`compute_data_extent` fits the minimum bounding rectangle into ``frame_rect`` with padding
   and a viewport shift that is clamped so the study area always keeps a 2 % margin inside the frame.
3. :func:`evaluate_overlap` measures how much of the study area a set of element rectangles covers
   (union mask, never counted twice) and reports element collisions and out-of-frame elements.
4. The optimizer enumerates every collision-free arrangement of the four elements over 16 anchor
   positions, crosses it with a grid of viewport shifts and picks the arrangement with the smallest
   overlap (ties: smaller shift, then classic cartographic reading order). The fixed journal template
   (locator TR, legend BR, scale bar BL, north arrow TL, no shift) is one of the candidates, so the
   result is never worse than that baseline.

Coordinates are page millimetres with the origin at the bottom-left corner, as in ArcGIS Pro layouts;
a rectangle is always ``(x, y, width, height)``.
"""
import math
import numbers
import time

import numpy as np

__all__ = [
    'LayoutInputError', 'ELEMENTS', 'GEOMETRY_TYPES', 'BASELINE_LAYOUT', 'DEFAULT_FRAME_RECT',
    'PAGE_MM', 'ANALYZE_PAD', 'analyze_geometry', 'compute_data_extent', 'shift_limits',
    'evaluate_overlap', 'optimize_journal_layout', 'sample_region_polygons', 'rasterize_occupancy',
]

DEFAULT_FRAME_RECT = (25.8, 22.8, 368.4, 242.4)  # inner neatline of the journal template (mm)
PAGE_MM = (420.0, 297.0)                        # A3 landscape
ANALYZE_PAD = 1.08                              # default padding of the study area in the frame
ELEMENTS = ('locator', 'legend', 'scalebar', 'north_arrow')
GEOMETRY_TYPES = ('compact', 'wide', 'tall', 'diagonal', 'multi_part')
BASELINE_LAYOUT = {'locator': 'TR', 'legend': 'BR', 'scalebar': 'BL', 'north_arrow': 'TL'}
MIN_ELEMENT_GAP = 2.0      # mm: auxiliary elements keep at least this distance from each other
MIN_EDGE_FRACTION = 0.02   # the study area keeps 2 % of the frame free on every side when shifted
SHIFT_LIMIT = 0.18         # largest viewport shift searched, as a fraction of the frame size
SHIFT_STEP = 0.045         # grid step of the shift search
DIAGONAL_CORR_MIN = 0.5    # |Pearson r| of the occupied pixels that marks a diagonal band
WIDE_ASPECT_MIN = 1.5      # width / height from which a region is "wide"
TALL_ASPECT_MAX = 1.0 / WIDE_ASPECT_MIN
SUB_BINS = 8               # sub-cell bins per grid column used by the scan-line parity count
OVERLAP_TOLERANCE = 0.002  # overlaps within 0.2 % of the study area count as a tie
_EPS = 1e-9

# Anchor positions: name, horizontal side (L left, R right, C centred, l left quarter, r right
# quarter), vertical side (T top, B bottom, C centred, U upper quarter, D lower quarter).
_ANCHORS = (
    ('TL', 'L', 'T'), ('TR', 'R', 'T'), ('BL', 'L', 'B'), ('BR', 'R', 'B'),
    ('TC', 'C', 'T'), ('BC', 'C', 'B'), ('LC', 'L', 'C'), ('RC', 'R', 'C'),
    ('LU', 'L', 'U'), ('LD', 'L', 'D'), ('RU', 'R', 'U'), ('RD', 'R', 'D'),
    ('TLq', 'l', 'T'), ('TRq', 'r', 'T'), ('BLq', 'l', 'B'), ('BRq', 'r', 'B'),
)
# Cartographic reading habits, used only to break overlap ties (lower = more conventional).
_VERTICAL_PREFERENCE = {
    'locator':     {'T': 0.0, 'U': 0.6, 'C': 1.2, 'D': 2.2, 'B': 2.8},
    'legend':      {'T': 1.4, 'U': 1.0, 'C': 0.6, 'D': 0.1, 'B': 0.0},
    'scalebar':    {'T': 3.0, 'U': 1.4, 'C': 0.9, 'D': 0.3, 'B': 0.0},
    'north_arrow': {'T': 0.0, 'U': 0.2, 'C': 0.9, 'D': 1.8, 'B': 2.6},
}
_HORIZONTAL_PREFERENCE = {
    'locator':     {'L': 0.4, 'l': 0.2, 'C': 0.5, 'r': 0.0, 'R': 0.0},
    'legend':      {'L': 0.4, 'l': 0.2, 'C': 1.0, 'r': 0.0, 'R': 0.0},
    'scalebar':    {'L': 0.0, 'l': 0.0, 'C': 0.4, 'r': 0.3, 'R': 0.5},
    'north_arrow': {'L': 0.0, 'l': 0.0, 'C': 1.2, 'r': 0.2, 'R': 0.4},
}
_BASELINE_BONUS = -0.6    # the classic template wins an otherwise equal contest
_SHIFT_WEIGHT = 2.0       # tie-break penalty per unit of |dx| + |dy|


class LayoutInputError(ValueError):
    """Invalid or degenerate geometry, frame, element size or layout parameter."""


# ----------------------------------------------------------------------------------------------
# Small validation helpers
# ----------------------------------------------------------------------------------------------
def _is_number(value):
    return (isinstance(value, numbers.Real) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _is_point(value):
    try:
        items = list(value)
    except TypeError:
        return False
    return len(items) == 2 and all(_is_number(item) for item in items)


def _validate_frame(frame_rect):
    try:
        items = list(frame_rect)
    except TypeError:
        raise LayoutInputError('frame_rect must be (x, y, width, height)') from None
    if len(items) != 4 or not all(_is_number(item) for item in items):
        raise LayoutInputError('frame_rect must be 4 finite numbers (x, y, width, height), got %r'
                               % (frame_rect,))
    x, y, width, height = (float(item) for item in items)
    if width <= 0 or height <= 0:
        raise LayoutInputError('frame_rect width and height must be positive, got %r' % (frame_rect,))
    return x, y, width, height


def _validate_grid(grid_size):
    if isinstance(grid_size, bool) or not isinstance(grid_size, numbers.Integral) \
            or not 2 <= grid_size <= 2048:
        raise LayoutInputError('grid_size must be an integer in 2..2048, got %r' % (grid_size,))
    return int(grid_size)


def _validate_pad(pad):
    if not _is_number(pad) or pad < 1.0:
        raise LayoutInputError('pad must be a finite number >= 1.0, got %r' % (pad,))
    return float(pad)


def _validate_margin(margin):
    if not _is_number(margin) or margin < 0.0:
        raise LayoutInputError('margin must be a finite number >= 0, got %r' % (margin,))
    return float(margin)


def _validate_size(name, size):
    try:
        width, height = size
    except (TypeError, ValueError):
        raise LayoutInputError('%s_size must be (width, height)' % name) from None
    if not (_is_number(width) and _is_number(height)) or width <= 0 or height <= 0:
        raise LayoutInputError('%s_size must be two positive finite numbers, got %r' % (name, size))
    return float(width), float(height)


def _validate_extent(data_extent):
    try:
        xmin, ymin, xmax, ymax = data_extent
    except (TypeError, ValueError):
        raise LayoutInputError('data_extent must be (xmin, ymin, xmax, ymax)') from None
    if not all(_is_number(item) for item in (xmin, ymin, xmax, ymax)) \
            or not (xmax > xmin and ymax > ymin):
        raise LayoutInputError('data_extent must satisfy xmin < xmax and ymin < ymax, got %r'
                               % (data_extent,))
    return float(xmin), float(ymin), float(xmax), float(ymax)


def _validate_boxes(boxes):
    """``{name: (x, y, width, height)}`` with positive sizes; None is accepted as an empty dict."""
    if boxes is None:
        return {}
    if not isinstance(boxes, dict):
        raise LayoutInputError('boxes must be a dict {name: (x, y, width, height)}')
    result = {}
    for name, rect in boxes.items():
        if not isinstance(name, str) or not name:
            raise LayoutInputError('box names must be non-empty strings, got %r' % (name,))
        try:
            x, y, width, height = rect
        except (TypeError, ValueError):
            raise LayoutInputError('box %r must be (x, y, width, height)' % name) from None
        if not all(_is_number(item) for item in (x, y, width, height)) or width <= 0 or height <= 0:
            raise LayoutInputError('box %r must have finite values and a positive width/height, got %r'
                                   % (name, rect))
        result[name] = (float(x), float(y), float(width), float(height))
    return result


# ----------------------------------------------------------------------------------------------
# Input normalization and geometry
# ----------------------------------------------------------------------------------------------
def _as_points(ring, index):
    """One ring as an (n, 2) float array without its closing point."""
    try:
        points = np.asarray(ring, dtype=float)
    except (TypeError, ValueError):
        raise LayoutInputError('ring %d is not a sequence of (x, y) points' % index) from None
    if points.ndim != 2 or points.shape[1] != 2:
        raise LayoutInputError('ring %d must be a 2-D sequence of (x, y) points, got shape %s'
                               % (index, points.shape))
    if not np.all(np.isfinite(points)):
        raise LayoutInputError('ring %d contains NaN or infinite coordinates' % index)
    if len(points) > 1 and np.array_equal(points[0], points[-1]):
        points = points[:-1]
    if len(points) < 3:
        raise LayoutInputError('ring %d has only %d distinct point(s); at least 3 are needed'
                               % (index, len(points)))
    return points


def _ring_cross(ring):
    """Per-edge cross products x_i*y_j - x_j*y_i (their sum is twice the signed area)."""
    return ring[:, 0] * np.roll(ring[:, 1], -1) - np.roll(ring[:, 0], -1) * ring[:, 1]


def normalize_polygons(polygons):
    """Validate the input and return it as a list of (n, 2) float arrays (one per ring).

    Accepted: ``list[list[(x, y)]]`` (several rings / polygons), ``list[(x, y)]`` or an (n, 2) array
    (one polygon) and a 4-number bbox ``(min_x, min_y, max_x, max_y)``. A ring may repeat its first
    point at the end. The occupancy grid uses the even-odd rule over all rings, so a ring inside
    another one is a hole; ``part_count``, ``area`` and ``centroid`` treat every ring as a solid part.
    Raises LayoutInputError (a ValueError) for empty input, rings with fewer than 3 points, NaN/Inf
    or non-numeric coordinates and zero-area rings (collinear / identical points).
    """
    if polygons is None:
        raise LayoutInputError('polygons is None')
    if isinstance(polygons, np.ndarray):
        items = list(polygons) if polygons.ndim == 1 else [polygons]
    else:
        try:
            items = list(polygons)
        except TypeError:
            raise LayoutInputError('polygons must be a sequence of rings, of points or a 4-number '
                                   'bbox, got %s' % type(polygons).__name__) from None
    if not items:
        raise LayoutInputError('polygons is empty')
    if all(_is_number(item) for item in items):
        if len(items) != 4:
            raise LayoutInputError('a bbox must have exactly 4 numbers (min_x, min_y, max_x, max_y), '
                                   'got %d' % len(items))
        min_x, min_y, max_x, max_y = (float(item) for item in items)
        if max_x <= min_x or max_y <= min_y:
            raise LayoutInputError('bbox must satisfy min_x < max_x and min_y < max_y, got %r' % (items,))
        items = [[(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)]]
    elif _is_point(items[0]):
        items = [items]
    rings = []
    for index, ring in enumerate(items):
        if isinstance(ring, (str, bytes, dict)) or _is_number(ring):
            raise LayoutInputError('ring %d is not a sequence of (x, y) points' % index)
        rings.append(_as_points(ring, index))
    all_points = np.vstack(rings)
    extent = float((all_points.max(axis=0) - all_points.min(axis=0)).max())
    if not extent > 0:
        raise LayoutInputError('all points are identical; the geometry has no extent')
    for index, ring in enumerate(rings):
        if abs(float(_ring_cross(ring).sum())) <= 1e-12 * extent * extent:
            raise LayoutInputError('ring %d has zero area (collinear or identical points)' % index)
    return rings


def _geometry(rings):
    """Edge arrays and summary metrics of normalized rings (every ring counts as a solid part).

    Edges never connect different rings: each ring closes on itself.
    """
    xi = np.concatenate([ring[:, 0] for ring in rings])
    yi = np.concatenate([ring[:, 1] for ring in rings])
    areas2 = np.array([float(_ring_cross(ring).sum()) for ring in rings])
    weights = np.abs(areas2)
    centres = []
    for ring, area2 in zip(rings, areas2):
        if area2 == 0.0:
            centres.append(ring.mean(axis=0))
        else:
            cross = _ring_cross(ring) / (3.0 * area2)
            centres.append(np.array([(ring[:, 0] + np.roll(ring[:, 0], -1)) * cross,
                                     (ring[:, 1] + np.roll(ring[:, 1], -1)) * cross]).sum(axis=1))
    centres = np.array(centres)
    total = weights.sum()
    centre = (centres * weights[:, None]).sum(axis=0) / total if total > 0 else centres.mean(axis=0)
    points = np.vstack(rings)
    return {
        'xi': xi, 'yi': yi,
        'xj': np.concatenate([np.roll(ring[:, 0], -1) for ring in rings]),
        'yj': np.concatenate([np.roll(ring[:, 1], -1) for ring in rings]),
        'mbr': (float(points[:, 0].min()), float(points[:, 1].min()),
                float(points[:, 0].max()), float(points[:, 1].max())),
        'part_count': len(rings),
        'area': float(total / 2.0),
        'centroid': (float(centre[0]), float(centre[1])),
    }


# ----------------------------------------------------------------------------------------------
# Occupancy grid (vectorized scan-line rasterization)
# ----------------------------------------------------------------------------------------------
def _rasterize(geometry, data_extent, grid_size):
    """Even-odd scan-line fill of all rings on a ``grid_size x grid_size`` lattice of cell centres.

    For every scan line (one per grid row) the edges crossing it are found with two ``searchsorted``
    calls, their crossing x positions are histogrammed into fine sub-column bins, and the parity of
    the crossings left of each cell centre gives the inside test. The cost is proportional to the
    number of edge/row intersections, not to cells x edges.
    """
    xmin, ymin, xmax, ymax = data_extent
    size = grid_size
    grid = np.zeros((size, size), dtype=bool)
    xi, yi, xj, yj = (geometry[key] for key in ('xi', 'yi', 'xj', 'yj'))
    if xi.size == 0:
        return grid
    width, height = xmax - xmin, ymax - ymin
    row_y = ymin + (np.arange(size) + 0.5) * height / size
    low, high = np.minimum(yi, yj), np.maximum(yi, yj)
    # An edge crosses the scan line y exactly when min(y_i, y_j) <= y < max(y_i, y_j).
    starts = np.searchsorted(row_y, low, side='left')
    ends = np.searchsorted(row_y, high, side='left')
    counts = ends - starts
    total = int(counts.sum())
    if total == 0:
        return grid
    with np.errstate(divide='ignore', invalid='ignore'):
        slope = (xj - xi) / (yj - yi)  # dx / dy; horizontal edges never cross a scan line
    edge = np.repeat(np.arange(xi.size), counts)
    first = np.cumsum(counts) - counts
    row = np.repeat(starts, counts) + np.arange(total) - np.repeat(first, counts)
    crossing_y = row_y[row]
    crossing_x = xi[edge] + (crossing_y - yi[edge]) * slope[edge]
    bins = size * SUB_BINS
    sub = np.floor((crossing_x - xmin) / width * bins).astype(np.int64)
    np.clip(sub, 0, bins - 1, out=sub)
    histogram = np.bincount(row * bins + sub, minlength=size * bins).reshape(size, bins)
    centre_bin = np.arange(size) * SUB_BINS + SUB_BINS // 2
    left_of_centre = histogram.cumsum(axis=1)[:, centre_bin - 1]
    return (left_of_centre & 1).astype(bool)


def rasterize_occupancy(polygons, data_extent, frame_rect=DEFAULT_FRAME_RECT, grid_size=80):
    """Boolean occupancy grid of ``polygons`` for the map extent shown in ``frame_rect``.

    ``grid[i, j]`` is True when the cell in row ``i`` (counted from the bottom of the frame) and
    column ``j`` (counted from the left) has its centre inside the study area.
    """
    data_extent = _validate_extent(data_extent)
    _validate_frame(frame_rect)
    grid_size = _validate_grid(grid_size)
    return _rasterize(_geometry(normalize_polygons(polygons)), data_extent, grid_size)


def _cell_centres(frame_rect, grid_size):
    fx, fy, fw, fh = frame_rect
    columns = fx + (np.arange(grid_size) + 0.5) * fw / grid_size
    rows = fy + (np.arange(grid_size) + 0.5) * fh / grid_size
    return columns, rows


def _corner_scores(grid, mbr, extent, frame_rect, grid_size):
    """Fraction of empty cells in each quadrant of the projected minimum bounding rectangle."""
    columns, rows = _cell_centres(frame_rect, grid_size)
    fx, fy, fw, fh = frame_rect
    xmin, ymin, xmax, ymax = extent
    origin, to_mm = np.array([fx, fy]), np.array([fw / (xmax - xmin), fh / (ymax - ymin)])
    low = origin + (np.array(mbr[:2]) - np.array([xmin, ymin])) * to_mm
    high = origin + (np.array(mbr[2:]) - np.array([xmin, ymin])) * to_mm
    centre = (low + high) / 2.0
    in_x = (columns >= low[0] - _EPS) & (columns <= high[0] + _EPS)
    in_y = (rows >= low[1] - _EPS) & (rows <= high[1] + _EPS)
    scores = {}
    for name, right, top in (('TL', False, True), ('TR', True, True), ('BL', False, False), ('BR', True, False)):
        left_half = columns >= centre[0] if right else columns <= centre[0]
        upper_half = rows >= centre[1] if top else rows <= centre[1]
        quadrant = np.ix_(in_y & upper_half, in_x & left_half)
        cells = quadrant[0].size * quadrant[1].size
        scores[name] = 1.0 - float(grid[quadrant].sum() / cells) if cells else 1.0
    return scores


# ----------------------------------------------------------------------------------------------
# Geometry analysis
# ----------------------------------------------------------------------------------------------
def analyze_geometry(polygons, frame_rect=DEFAULT_FRAME_RECT, grid_size=80):
    """Analyze the shape of a study area and rasterize it into the main map frame.

    polygons: rings (``list[list[(x, y)]]``), one polygon (``list[(x, y)]`` / (n, 2) array) or a
    4-number bbox. frame_rect: ``(x, y, width, height)`` of the map frame in page mm. grid_size:
    cells per frame side. Raises LayoutInputError (a ValueError) for empty, degenerate (fewer than
    3 points, collinear, identical points) or non-finite input and for bad parameters.

    Returns a dict with ``mbr``, ``aspect_ratio`` (width / height), ``part_count``,
    ``centroid_norm`` (area-weighted centroid inside the mbr, 0..1 on each axis), ``diagonal_corr``
    (|Pearson r| of the occupied cell coordinates), ``geometry_type``, ``corner_empty_scores``
    (``TL/TR/BL/BR``: fraction of each mbr quadrant that is empty, 0..1, higher = emptier) and
    ``occupancy_grid`` (bool array, rows counted from the bottom), plus ``width``, ``height``,
    ``area``, ``frame_rect`` and ``grid_size``.
    """
    rings = normalize_polygons(polygons)
    frame_rect = _validate_frame(frame_rect)
    grid_size = _validate_grid(grid_size)
    geometry = _geometry(rings)
    min_x, min_y, max_x, max_y = geometry['mbr']
    width, height = max_x - min_x, max_y - min_y
    extent = compute_data_extent(geometry['mbr'], frame_rect, pad=ANALYZE_PAD)
    grid = _rasterize(geometry, extent, grid_size)
    rows, cols = np.nonzero(grid)
    if rows.size >= 2 and cols.std() > 0 and rows.std() > 0:
        diagonal_corr = float(abs(np.corrcoef(cols.astype(float), rows.astype(float))[0, 1]))
    else:
        diagonal_corr = 0.0
    aspect = width / height
    if geometry['part_count'] >= 2:
        kind = 'multi_part'
    elif diagonal_corr >= DIAGONAL_CORR_MIN:
        kind = 'diagonal'
    elif aspect >= WIDE_ASPECT_MIN:
        kind = 'wide'
    elif aspect <= TALL_ASPECT_MAX:
        kind = 'tall'
    else:
        kind = 'compact'
    centroid = geometry['centroid']
    return {
        'mbr': geometry['mbr'],
        'aspect_ratio': aspect,
        'part_count': geometry['part_count'],
        'centroid_norm': ((centroid[0] - min_x) / width, (centroid[1] - min_y) / height),
        'diagonal_corr': diagonal_corr,
        'geometry_type': kind,
        'corner_empty_scores': _corner_scores(grid, geometry['mbr'], extent, frame_rect, grid_size),
        'occupancy_grid': grid,
        'width': width,
        'height': height,
        'area': geometry['area'],
        'frame_rect': frame_rect,
        'grid_size': grid_size,
        'rings': rings,
    }


# ----------------------------------------------------------------------------------------------
# Viewport (data extent)
# ----------------------------------------------------------------------------------------------
def shift_limits(mbr, frame_rect, pad=ANALYZE_PAD, edge_fraction=MIN_EDGE_FRACTION):
    """Largest viewport shift ``(dx_limit, dy_limit)``, as fractions of the frame size, that keeps
    the whole study area inside ``frame_rect`` with ``edge_fraction`` of the frame free on each side."""
    min_x, min_y, max_x, max_y = _validate_extent(mbr)
    fx, fy, fw, fh = _validate_frame(frame_rect)
    pad = _validate_pad(pad)
    if not _is_number(edge_fraction) or not 0.0 <= edge_fraction < 0.5:
        raise LayoutInputError('edge_fraction must be in [0, 0.5), got %r' % (edge_fraction,))
    scale = max((max_x - min_x) * pad / fw, (max_y - min_y) * pad / fh)  # map units per mm
    limit_x = 0.5 - (max_x - min_x) / (fw * scale) / 2.0 - edge_fraction
    limit_y = 0.5 - (max_y - min_y) / (fh * scale) / 2.0 - edge_fraction
    return max(0.0, limit_x), max(0.0, limit_y)


def compute_data_extent(mbr, frame_rect, pad=ANALYZE_PAD, shift_ratio=(0.0, 0.0)):
    """Map extent ``(xmin, ymin, xmax, ymax)`` shown in ``frame_rect`` for a study area's mbr.

    The mbr is fitted into the frame with the padding factor ``pad`` (>= 1.0) and centred. The
    viewport shift moves the study area inside the frame: ``dx > 0`` pushes it to the RIGHT (freeing
    space on the left), ``dy > 0`` pushes it UP (freeing space below); both are fractions of the
    frame width / height. The shift is clamped to :func:`shift_limits`, so every point of the mbr
    stays inside ``frame_rect`` with at least 2 % of the frame free on each side.
    Raises LayoutInputError for a bad mbr, frame, pad or shift.
    """
    min_x, min_y, max_x, max_y = _validate_extent(mbr)
    fx, fy, fw, fh = _validate_frame(frame_rect)
    pad = _validate_pad(pad)
    try:
        dx, dy = shift_ratio
    except (TypeError, ValueError):
        raise LayoutInputError('shift_ratio must be (dx, dy)') from None
    if not (_is_number(dx) and _is_number(dy)):
        raise LayoutInputError('shift_ratio must be two finite numbers, got %r' % (shift_ratio,))
    limit_x, limit_y = shift_limits((min_x, min_y, max_x, max_y), (fx, fy, fw, fh), pad)
    dx = min(max(float(dx), -limit_x), limit_x)
    dy = min(max(float(dy), -limit_y), limit_y)
    scale = max((max_x - min_x) * pad / fw, (max_y - min_y) * pad / fh)
    extent_w, extent_h = fw * scale, fh * scale
    centre_x = (min_x + max_x) / 2.0 - dx * extent_w   # the camera moves opposite to the study area
    centre_y = (min_y + max_y) / 2.0 - dy * extent_h
    return (centre_x - extent_w / 2.0, centre_y - extent_h / 2.0,
            centre_x + extent_w / 2.0, centre_y + extent_h / 2.0)


# ----------------------------------------------------------------------------------------------
# Overlap evaluation
# ----------------------------------------------------------------------------------------------
def _overlap_area(a, b):
    """Intersection area of two (x, y, w, h) rectangles; 0.0 when they merely touch."""
    width = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    height = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return width * height if width > _EPS and height > _EPS else 0.0


def _inside(rect, frame_rect, margin):
    x, y, width, height = rect
    fx, fy, fw, fh = frame_rect
    return (x >= fx + margin - _EPS and y >= fy + margin - _EPS
            and x + width <= fx + fw - margin + _EPS and y + height <= fy + fh - margin + _EPS)


def _collisions(boxes):
    names = list(boxes)
    found = []
    for index, a in enumerate(names):
        for b in names[index + 1:]:
            area = _overlap_area(boxes[a], boxes[b])
            if area > 0.0:
                found.append({'a': a, 'b': b, 'area': area})
    return found


def _rect_mask(rect, frame_rect, grid_size):
    """Grid mask of the cells whose centre lies inside ``rect``."""
    columns, rows = _cell_centres(frame_rect, grid_size)
    x, y, width, height = rect
    mask = np.zeros((grid_size, grid_size), dtype=bool)
    in_rows = (rows >= y - _EPS) & (rows <= y + height + _EPS)
    in_columns = (columns >= x - _EPS) & (columns <= x + width + _EPS)
    mask[np.ix_(in_rows, in_columns)] = True
    return mask


def evaluate_overlap(polygons, frame_rect=DEFAULT_FRAME_RECT, boxes=None, data_extent=None, grid_size=80):
    """Measure how much of the study area is covered by auxiliary element rectangles.

    polygons: study area (any form accepted by :func:`analyze_geometry`). frame_rect: map frame.
    boxes: ``{name: (x, y, width, height)}`` in page mm (same coordinates as frame_rect).
    data_extent: map extent shown in the frame; defaults to the unshifted padded fit. grid_size:
    cells per frame side. Raises LayoutInputError for invalid input.

    Returns ``overlap_ratio`` (covered study-area pixels / all study-area pixels, 0..1, counted on
    the union of all elements so overlaps between elements are not counted twice),
    ``per_element_overlap`` (``{name: ratio}``), ``element_collisions`` (``[{'a', 'b', 'area'}]`` for
    pairs whose intersection area is > 0; merely touching edges are not collisions),
    ``out_of_frame`` (names of elements not inside frame_rect) and ``fill_ratio``
    (``max(proj_w / fw, proj_h / fh)`` of the mbr in the frame, 0..1, the QA09 definition).
    """
    rings = normalize_polygons(polygons)
    frame_rect = _validate_frame(frame_rect)
    grid_size = _validate_grid(grid_size)
    boxes = _validate_boxes(boxes)
    geometry = _geometry(rings)
    if data_extent is None:
        data_extent = compute_data_extent(geometry['mbr'], frame_rect, pad=ANALYZE_PAD)
    else:
        data_extent = _validate_extent(data_extent)
    grid = _rasterize(geometry, data_extent, grid_size)
    total = int(grid.sum())
    union = np.zeros_like(grid)
    per_element = {}
    for name, rect in boxes.items():
        mask = _rect_mask(rect, frame_rect, grid_size)
        union |= mask
        per_element[name] = float((grid & mask).sum() / total) if total else 0.0
    min_x, min_y, max_x, max_y = geometry['mbr']
    fill = max((max_x - min_x) / (data_extent[2] - data_extent[0]),
               (max_y - min_y) / (data_extent[3] - data_extent[1]))
    return {
        'overlap_ratio': float((grid & union).sum() / total) if total else 0.0,
        'per_element_overlap': per_element,
        'element_collisions': _collisions(boxes),
        'out_of_frame': [name for name, rect in boxes.items() if not _inside(rect, frame_rect, 0.0)],
        'fill_ratio': float(min(1.0, max(0.0, fill))),
    }


# ----------------------------------------------------------------------------------------------
# Candidate arrangements
# ----------------------------------------------------------------------------------------------
def _anchor_positions(name, size, frame_rect, margin):
    """Legal anchor positions of one element: list of ``(anchor, x_side, y_side, rect)``."""
    width, height = size
    fx, fy, fw, fh = frame_rect
    left, bottom, right, top = fx + margin, fy + margin, fx + fw - margin, fy + fh - margin
    free_w, free_h = right - left, top - bottom
    if free_w <= 0 or free_h <= 0:
        raise LayoutInputError('margin %.3f mm leaves no free area inside frame_rect %r' % (margin, frame_rect))
    if width > free_w + _EPS or height > free_h + _EPS:
        raise LayoutInputError('%s (%.1f x %.1f mm) does not fit into frame_rect %r with margin %.1f mm '
                               '(free area %.1f x %.1f mm)' % (name, width, height, frame_rect, margin, free_w, free_h))
    centre_x, centre_y = (left + right) / 2.0, (bottom + top) / 2.0
    x_of = {'L': left, 'R': right - width, 'C': centre_x - width / 2.0,
            'l': left + 0.25 * free_w - width / 2.0, 'r': left + 0.75 * free_w - width / 2.0}
    y_of = {'T': top - height, 'B': bottom, 'C': centre_y - height / 2.0,
            'U': bottom + 0.75 * free_h - height / 2.0, 'D': bottom + 0.25 * free_h - height / 2.0}
    positions, seen = [], set()
    for anchor, x_side, y_side in _ANCHORS:
        x, y = x_of[x_side], y_of[y_side]
        if (round(x, 6), round(y, 6)) in seen:
            continue
        seen.add((round(x, 6), round(y, 6)))
        positions.append((anchor, x_side, y_side, (x, y, width, height)))
    return positions


def _pair_legal(a_positions, b_positions, gap):
    """(n_a, n_b) bool matrix: rectangles keep at least ``gap`` mm distance from each other."""
    a = np.array([item[3] for item in a_positions])
    b = np.array([item[3] for item in b_positions])
    ax, ay, aw, ah = (a[:, i][:, None] for i in range(4))
    bx, by, bw, bh = (b[:, i][None, :] for i in range(4))
    apart_x = (ax + aw + gap <= bx + _EPS) | (bx + bw + gap <= ax + _EPS)
    apart_y = (ay + ah + gap <= by + _EPS) | (by + bh + gap <= ay + _EPS)
    return apart_x | apart_y


def _preference(element, x_side, y_side):
    return _VERTICAL_PREFERENCE[element][y_side] + _HORIZONTAL_PREFERENCE[element][x_side]


def _adjacency_penalty(legend_side, locator_side):
    """Legend next to the locator's side is the classic reading order."""
    if 'C' in (legend_side, locator_side):
        return 0.8
    return 0.0 if legend_side[0] == locator_side[0] else 1.5


def _candidate_arrangements(sizes, frame_rect, margin):
    """Every collision-free assignment of the four elements to anchor positions.

    Returns ``positions`` (per element list of anchor tuples), ``combos`` (n x 4 int array of anchor
    indices), ``penalty`` (n,) reading-habit penalty per arrangement and the ``baseline`` anchors.
    """
    positions = {name: _anchor_positions(name, sizes[name], frame_rect, margin) for name in ELEMENTS}
    counts = [len(positions[name]) for name in ELEMENTS]
    legal = np.ones((counts[0], counts[1], counts[2], counts[3]), dtype=bool)
    for i in range(4):
        for j in range(i + 1, 4):
            pair = _pair_legal(positions[ELEMENTS[i]], positions[ELEMENTS[j]], MIN_ELEMENT_GAP)
            shape = [1, 1, 1, 1]
            shape[i], shape[j] = counts[i], counts[j]
            legal &= pair.reshape(shape)
    combos = np.argwhere(legal)
    if combos.shape[0] == 0:
        raise LayoutInputError('no collision-free arrangement of %r fits into frame_rect %r with margin %.1f mm'
                               % (sizes, frame_rect, margin))
    penalty = np.zeros(combos.shape[0])
    for column, element in enumerate(ELEMENTS):
        anchors = positions[element]
        preference = np.array([_preference(element, item[1], item[2]) for item in anchors])
        penalty += preference[combos[:, column]]
    adjacency = np.array([[_adjacency_penalty(legend[1], locator[1]) for locator in positions['locator']]
                          for legend in positions['legend']])
    penalty += adjacency[combos[:, 1], combos[:, 0]]
    baseline = tuple(_anchor_index(positions[element], BASELINE_LAYOUT[element]) for element in ELEMENTS)
    is_baseline = np.all(combos == np.array(baseline)[None, :], axis=1)
    penalty += np.where(is_baseline, _BASELINE_BONUS, 0.0)
    return positions, combos, penalty, baseline


def _anchor_index(positions, anchor):
    for index, item in enumerate(positions):
        if item[0] == anchor:
            return index
    raise LayoutInputError('baseline anchor %s is not available' % anchor)


def _corner_label(rect, frame_rect):
    x, y, width, height = rect
    fx, fy, fw, fh = frame_rect
    horizontal = 'R' if x + width / 2.0 >= fx + fw / 2.0 else 'L'
    vertical = 'T' if y + height / 2.0 >= fy + fh / 2.0 else 'B'
    return vertical + horizontal


def _shift_values(limit, step=SHIFT_STEP):
    """Shift grid on one axis: the signed search range in steps of ``step``, clipped to the allowed
    limit, always containing 0 and (when the limit allows) the limit itself."""
    reach = min(limit, SHIFT_LIMIT)
    values = np.sort(np.round(np.concatenate([np.arange(-reach, reach + step / 2.0, step), [0.0, reach, -reach]]), 6))
    return values[np.concatenate([[True], np.diff(values) > 0])]   # sorted unique (np.unique is slow on first use)


# ----------------------------------------------------------------------------------------------
# Optimizer
# ----------------------------------------------------------------------------------------------
def optimize_journal_layout(
        polygons,
        frame_rect=DEFAULT_FRAME_RECT,
        locator_size=(68.0, 58.0),
        legend_size=(68.0, 72.0),
        scalebar_size=(72.0, 16.0),
        north_arrow_size=(12.0, 22.0),
        margin=6.0,
        pad=ANALYZE_PAD,
        grid_size=80,
):
    """Jointly place the four auxiliary elements and shift the viewport to minimize occlusion.

    Every collision-free arrangement (elements at least ``MIN_ELEMENT_GAP`` apart, all inside
    ``frame_rect`` with ``margin``) is crossed with viewport shifts inside the range that keeps the
    study area in the frame (2 % margin): a coarse grid over the whole range, then one fine step
    around the coarse optimum. The arrangement with the smallest ``overlap_ratio`` wins; overlaps
    within ``OVERLAP_TOLERANCE`` are ties broken by the smaller shift and by cartographic reading
    habits (locator top, legend beside the locator or on the empty side, scale bar bottom, north
    arrow top corner). When the classic template (shift 0) fits the frame it is one of the
    candidates and only arrangements never worse than it are eligible, so
    ``metrics['overlap_ratio'] <= metrics['baseline_overlap_ratio']`` holds; when the template's
    elements collide in a tight frame (``baseline_is_legal`` False) it is only the reference number
    and every legal arrangement is eligible.

    Returns a dict with ``geometry_type``, ``aspect_ratio``, ``shift_ratio``, ``data_extent``,
    ``placements`` (``{name: {'corner', 'rect', 'anchor'}}``), ``metrics`` (``overlap_ratio``,
    ``baseline_overlap_ratio``, ``overlap_reduction``, ``relative_reduction_pct``, ``fill_ratio``,
    ``candidates_evaluated``, ``elapsed_ms``), ``qa_layout_meta`` (for T04 ``run_map_qa``) and, for
    transparency, ``analysis``, ``baseline_placements``, ``baseline_is_legal`` and ``shift_limits``.
    ``qa_layout_meta['page_mm']`` is the A3 page, grown to contain ``frame_rect``.
    Raises LayoutInputError (a ValueError) for invalid or degenerate input, for elements that do not
    fit into the frame and when no collision-free arrangement exists.
    """
    started = time.perf_counter()
    frame_rect = _validate_frame(frame_rect)
    margin = _validate_margin(margin)
    pad = _validate_pad(pad)
    grid_size = _validate_grid(grid_size)
    sizes = {'locator': _validate_size('locator', locator_size),
             'legend': _validate_size('legend', legend_size),
             'scalebar': _validate_size('scalebar', scalebar_size),
             'north_arrow': _validate_size('north_arrow', north_arrow_size)}
    rings = normalize_polygons(polygons)
    geometry = _geometry(rings)
    min_x, min_y, max_x, max_y = geometry['mbr']
    width, height = max_x - min_x, max_y - min_y
    aspect = width / height

    positions, combos, penalty, baseline = _candidate_arrangements(sizes, frame_rect, margin)
    # Per (element, anchor) masks of the grid cells each rectangle covers, as one flat matrix.
    # Grid cells covered by every (element, anchor) rectangle, as one flat matrix.
    masks = np.stack([_rect_mask(item[3], frame_rect, grid_size).ravel()
                      for name in ELEMENTS for item in positions[name]]).astype(np.float32)
    offsets, offset = {}, 0
    for name in ELEMENTS:
        offsets[name] = offset
        offset += len(positions[name])

    limit_x, limit_y = shift_limits(geometry['mbr'], frame_rect, pad)

    def score(shift_values):
        """Covered cells of every arrangement for each shift, and the occupied cells per shift."""
        grids = np.stack([_rasterize(geometry, compute_data_extent(geometry['mbr'], frame_rect, pad, (dx, dy)),
                                     grid_size).ravel() for dx, dy in shift_values]).astype(np.float32)
        covered = np.rint(grids @ masks.T)
        result = np.zeros((len(shift_values), combos.shape[0]), dtype=np.float32)
        for column, name in enumerate(ELEMENTS):
            # elements never overlap each other, so the union coverage is the sum of the parts
            start = offsets[name]
            result += covered[:, start:start + len(positions[name])][:, combos[:, column]]
        return result.astype(np.float64), np.maximum(grids.sum(axis=1), 1.0).astype(np.float64)

    def best_of(shift_list, totals, occupied, baseline_ratio):
        """The best (shift, arrangement) under the objective and tie rules of the docstring.

        When ``baseline_ratio`` is None (the classic template does not fit this frame) every legal
        arrangement is eligible; otherwise only arrangements never worse than the template.
        """
        ratios = totals / occupied[:, None]                                   # covered / study-area cells
        tolerance = np.maximum(OVERLAP_TOLERANCE, 1.0 / occupied)[:, None]    # never below one cell
        bucket = np.floor(ratios / tolerance)
        if baseline_ratio is not None:
            bucket[ratios > baseline_ratio + 1e-12] = np.inf
        best_bucket = float(bucket.min())
        shift_index, combo_index = np.nonzero(bucket == best_bucket)
        key = penalty[combo_index] + _SHIFT_WEIGHT * np.abs(np.asarray(shift_list)[shift_index]).sum(axis=1)
        best = int(np.argmin(key))          # first minimum: deterministic in shift-then-arrangement order
        return int(shift_index[best]), int(combo_index[best])

    baseline_rects = {name: positions[name][baseline[column]][3] for column, name in enumerate(ELEMENTS)}
    template_legal = bool(np.any(np.all(combos == np.array(baseline)[None, :], axis=1)))
    # Stage 1: coarse shift grid over the whole allowed range (0, the baseline shift, included).
    shifts = [(float(dx), float(dy)) for dy in _shift_values(limit_y, 2 * SHIFT_STEP)
              for dx in _shift_values(limit_x, 2 * SHIFT_STEP)]
    totals, occupied = score(shifts)
    zero_shift = shifts.index((0.0, 0.0))
    if template_legal:
        template_index = int(np.flatnonzero(np.all(combos == np.array(baseline)[None, :], axis=1))[0])
        baseline_ratio = float(totals[zero_shift, template_index] / occupied[zero_shift])
    else:
        # The classic template collides in this frame: it is only a reference number, measured with
        # the unshifted viewport and the union of its four rectangles (overlaps counted once).
        baseline_ratio = float(evaluate_overlap(rings, frame_rect, baseline_rects,
                                                grid_size=grid_size)['overlap_ratio'])
    eligible_ratio = baseline_ratio if template_legal else None
    coarse_shift, _ = best_of(shifts, totals, occupied, eligible_ratio)
    # Stage 2: refine one fine step around the coarse optimum.
    centre_x, centre_y = shifts[coarse_shift]
    refinement = sorted({(round(min(max(centre_x + step_x * SHIFT_STEP, -limit_x), limit_x), 6),
                          round(min(max(centre_y + step_y * SHIFT_STEP, -limit_y), limit_y), 6))
                         for step_x in (-1, 0, 1) for step_y in (-1, 0, 1)} - set(shifts))
    if refinement:
        more, more_occupied = score(refinement)
        shifts = shifts + refinement
        totals = np.vstack([totals, more])
        occupied = np.concatenate([occupied, more_occupied])
    shift_index, combo_index = best_of(shifts, totals, occupied, eligible_ratio)
    dx, dy = (float(value) + 0.0 for value in shifts[shift_index])         # 0.0, never -0.0
    chosen = combos[combo_index]
    total = float(totals[shift_index, combo_index])

    data_extent = compute_data_extent(geometry['mbr'], frame_rect, pad, (dx, dy))
    placements = {}
    for column, name in enumerate(ELEMENTS):
        anchor, x_side, y_side, rect = positions[name][chosen[column]]
        placements[name] = {'corner': _corner_label(rect, frame_rect), 'rect': rect, 'anchor': anchor}
    baseline_placements = {name: {'corner': BASELINE_LAYOUT[name], 'rect': baseline_rects[name],
                                  'anchor': BASELINE_LAYOUT[name]} for name in ELEMENTS}

    # The same numbers evaluate_overlap() reports for these boxes and extents.
    overlap_ratio = float(total / occupied[shift_index])   # exact: both are small integers
    baseline_overlap = float(baseline_ratio)
    reduction = max(0.0, baseline_overlap - overlap_ratio)
    analysis = analyze_geometry(rings, frame_rect, grid_size)
    element_rects = {name: placements[name]['rect'] for name in ELEMENTS}
    fill_ratio = float(min(1.0, max(0.0, max(width / (data_extent[2] - data_extent[0]),
                                             height / (data_extent[3] - data_extent[1])))))
    # The QA checker tests the elements against the page: never report a page smaller than the frame.
    page_mm = (max(PAGE_MM[0], frame_rect[0] + frame_rect[2]), max(PAGE_MM[1], frame_rect[1] + frame_rect[3]))
    result = {
        'geometry_type': analysis['geometry_type'],
        'aspect_ratio': aspect,
        'shift_ratio': (dx, dy),
        'data_extent': data_extent,
        'placements': placements,
        'metrics': {
            'overlap_ratio': overlap_ratio,
            'baseline_overlap_ratio': baseline_overlap,
            'overlap_reduction': reduction,
            'relative_reduction_pct': reduction / baseline_overlap * 100.0 if baseline_overlap > 0 else 0.0,
            'fill_ratio': fill_ratio,
            'candidates_evaluated': int(totals.shape[0] * totals.shape[1]),   # shifts x arrangements
            'elapsed_ms': 0.0,
        },
        'qa_layout_meta': {
            'fill_ratio': fill_ratio,
            'page_mm': page_mm,
            'elements': element_rects,
            'overlap_ratio': overlap_ratio,
        },
        'analysis': dict((k, v) for k, v in analysis.items() if k not in ('occupancy_grid', 'rings')),
        'baseline_placements': baseline_placements,
        'baseline_is_legal': template_legal,   # False: the classic template collides in this frame
        'shift_limits': (limit_x, limit_y),
    }
    result['metrics']['elapsed_ms'] = round((time.perf_counter() - started) * 1000.0, 3)
    return result


# ----------------------------------------------------------------------------------------------
# Standard test regions
# ----------------------------------------------------------------------------------------------
_SAMPLE_ORIGIN = (360000.0, 4250000.0)   # looks like a projected CRS, in metres
_SAMPLE_SIZE = 300000.0


def _ring(points):
    """(n, 2) array -> closed list of (x, y) tuples in map units."""
    return [(float(x + _SAMPLE_ORIGIN[0]), float(y + _SAMPLE_ORIGIN[1])) for x, y in points]


def _blob(centre_x, centre_y, radius_x, radius_y, wobble=0.16, count=72, phase=0.6):
    """Irregular island-like blob around a centre."""
    angle = np.linspace(0.0, 2.0 * np.pi, count, endpoint=False)
    radius = 1.0 + wobble * np.sin(3.0 * angle + phase) + 0.08 * np.cos(5.0 * angle + phase + 0.5)
    return _ring(np.column_stack([centre_x + radius_x * radius * np.cos(angle),
                                  centre_y + radius_y * radius * np.sin(angle)]))


def _band(centre_x, centre_y, half_width):
    """Polygon along a centre line with a varying half width (both edges offset along the normal)."""
    centre = np.column_stack([centre_x, centre_y])
    tangent = np.gradient(centre, axis=0)
    tangent /= np.linalg.norm(tangent, axis=1)[:, None]
    normal = np.column_stack([-tangent[:, 1], tangent[:, 0]])
    half_width = half_width[:, None]
    return _ring(np.vstack([centre + normal * half_width, (centre - normal * half_width)[::-1]]))


def sample_region_polygons(kind):
    """Deterministic standard test regions (map units = metres) as ``list[list[(x, y)]]``.

    kinds: ``compact`` (blob like Qingyang / Jiangxi), ``wide`` (horizontal band like Inner
    Mongolia), ``tall`` (vertical band like Shaanxi), ``diagonal`` (NW-SE band like Gansu) and
    ``multi_part`` (a main island with scattered islets like Hainan / Zhoushan).
    Raises LayoutInputError for any other kind.
    """
    if not isinstance(kind, str) or kind.strip().lower() not in GEOMETRY_TYPES:
        raise LayoutInputError('kind must be one of %s, got %r' % (', '.join(GEOMETRY_TYPES), kind))
    kind = kind.strip().lower()
    size = _SAMPLE_SIZE
    if kind == 'compact':
        return [_blob(0.0, 0.0, 1.55 * size, 1.20 * size, wobble=0.12, count=72)]
    if kind == 'wide':
        t = np.linspace(0.0, 1.0, 48)
        centre_x = size * (t + 0.5)
        centre_y = size * (0.10 * np.sin(np.pi * t) - 0.05 * t) + 0.5 * size
        half_width = size * (0.13 + 0.03 * np.sin(2.0 * np.pi * t + 0.4))
        return [_band(centre_x, centre_y, half_width)]
    if kind == 'tall':
        t = np.linspace(0.0, 1.0, 52)
        centre_x = size * (0.10 * np.sin(3.0 * np.pi * t + 0.3) + 0.05 * (t - 0.5)) + 0.5 * size
        centre_y = size * t
        half_width = size * (0.14 + 0.05 * t + 0.03 * np.cos(3.0 * np.pi * t))
        return [_band(centre_x, centre_y, half_width)]
    if kind == 'diagonal':
        t = np.linspace(0.0, 1.0, 60)
        height = size / 1.45
        centre_x = size * (t + 0.06 * np.sin(3.0 * np.pi * t)) + 0.5 * size
        centre_y = height * (1.0 - t + 0.05 * np.sin(2.0 * np.pi * t)) + 0.5 * size
        half_width = size * (0.035 + 0.05 * np.exp(-((t - 0.85) / 0.12) ** 2)
                             + 0.035 * np.exp(-((t - 0.08) / 0.10) ** 2) + 0.012 * np.sin(5.0 * np.pi * t) ** 2)
        return [_band(centre_x, centre_y, half_width)]
    # multi_part: a main island and eight islets
    rings = [_blob(0.38 * size, 0.50 * size, 0.30 * size, 0.25 * size, wobble=0.10, count=64, phase=1.4)]
    for centre_x, centre_y, radius in ((1.05, 0.74, 0.085), (1.23, 0.62, 0.050), (1.15, 0.40, 0.060),
                                        (0.95, 0.24, 0.040), (1.31, 0.86, 0.035), (1.39, 0.55, 0.030),
                                        (1.20, 0.14, 0.045), (0.80, 0.11, 0.030)):
        rings.append(_blob(centre_x * size, centre_y * size, radius * size, 0.8 * radius * size,
                           wobble=0.18, count=28, phase=centre_x * 3.0))
    return rings
