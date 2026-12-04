"""Cartographic ruleset, multi-panel layout planner and spatial-statistics symbology library (T16).

Clean-room original implementation codifying publication-grade academic cartography conventions:
* Layout family recommendation (``study_triple``, ``study_pair``, ``study_inset``, ``small_multiples``)
* Multi-panel geometry planning for A3/A4 pages:
  - ``plan_study_area_layout('triple' | 'pair' | 'inset')`` with South China Sea inset and
    connector lines for paired callout layouts
  - ``plan_small_multiples(n_panels, region_aspect, columns=...)`` maximizing panel area across
    spare-cell / right-column / bottom-band legend modes, with outer-edge-only graticule affinity
* Spatial-statistics & thematic vector symbology builders ready for ``POST /layer/style``:
  - ``gi_bin_symbology`` (7-class Getis-Ord Gi* hot/cold spot standard)
  - ``lisa_cotype_symbology`` (5-class Anselin Local Moran's I HH/HL/LH/LL/NS)
  - ``signed_diverging_symbology`` (zero-split blue-to-red ramp for GWR / change detection)
  - ``river_order_symbology`` (graded blue river hierarchy)
  - ``admin_seat_symbology`` (prefecture double-ring / county dot)
  - ``ten_dash_line_symbology`` (dashed maritime boundary line)

Pure Python standard library (+ optional T01 ``classify_engine`` for signed diverging breaks).
"""

import copy
import json
import math
import re
from pathlib import Path

__all__ = [
    'RULES_PATH',
    'CartographyRulesError',
    'load_rules',
    'recommend_layout_family',
    'panel_headings',
    'gi_bin_symbology',
    'lisa_cotype_symbology',
    'signed_diverging_symbology',
    'river_order_symbology',
    'admin_seat_symbology',
    'ten_dash_line_symbology',
    'plan_study_area_layout',
    'plan_small_multiples',
]

RULES_PATH = Path(__file__).resolve().parents[1] / 'assets' / 'cartography-rules.json'
LETTERS = 'abcdefghijklmnopqrstuvwxyz'
_PREFIX_RE = re.compile(r'^\s*[(（][a-zA-Z][)）]\s*')
_CACHE = {'key': None, 'data': None}


class CartographyRulesError(ValueError):
    """Raised on invalid rule queries or malformed layout/symbology parameters."""


def load_rules(path=None):
    """Load and return a deep copy of ``assets/cartography-rules.json`` (stat-cached)."""
    target = Path(path) if path is not None else RULES_PATH
    if not target.is_file():
        raise CartographyRulesError('Cartography ruleset not found: %s' % target)
    stat = target.stat()
    key = (str(target.resolve()), stat.st_mtime_ns, stat.st_size)
    if _CACHE['key'] != key or _CACHE['data'] is None:
        raw = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or 'spatial_statistics_palettes' not in raw:
            raise CartographyRulesError('Malformed cartography ruleset: %s' % target)
        _CACHE['key'] = key
        _CACHE['data'] = raw
    return copy.deepcopy(_CACHE['data'])


def recommend_layout_family(task_kind='thematic', panel_count=1, has_landcover=False,
                            prefer_pair=False):
    """Recommend the academic layout family for a cartographic request.

    Parameters
    ----------
    task_kind : str
        ``'study_area'`` for research-area overview maps, or ``'thematic'`` / ``'statistics'`` /
        ``'time_series'`` / ``'factors'`` for ordinary analytical figures.
    panel_count : int
        Number of datasets / periods / factors (must be >= 1).
    has_landcover : bool
        For ``'study_area'`` tasks: True chooses ``study_triple`` (Location + DEM + Land cover).
    prefer_pair : bool
        For ``'study_area'`` tasks without land cover: True chooses ``study_pair`` (side-by-side
        locator + connector lines + elevation) instead of ``study_inset``.
    """
    if not isinstance(task_kind, str) or not task_kind.strip():
        raise CartographyRulesError('task_kind must be a non-empty string')
    if not isinstance(panel_count, int) or isinstance(panel_count, bool) or panel_count < 1:
        raise CartographyRulesError('panel_count must be an integer >= 1')
    kind = task_kind.strip().lower()
    if kind in ('study_area', 'study', 'research_area', 'overview'):
        if has_landcover:
            family = 'study_triple'
            reason = '研究区图同时具备高程与土地利用数据时，自动推荐经典三联图（区位 + 高程 + 土地利用）。'
        elif prefer_pair:
            family = 'study_pair'
            reason = '研究区图采用左右双联引线布局（区位图经折线引出至主图）。'
        else:
            family = 'study_inset'
            reason = '单专题研究区图采用大主图 + 最空角落嵌套区位图布局。'
    elif panel_count >= 2 or kind in ('time_series', 'multi_period', 'factors', 'comparison'):
        family = 'small_multiples'
        reason = '多期/多因子数据（%d 组）采用等大网格小倍图，共享范围、比例尺与统一图例。' % panel_count
    else:
        family = 'study_inset'
        reason = '单幅专题或空间统计图采用期刊单主图精装布局（含智能防碰撞图例、比例尺与可选区位图）。'
    rules = load_rules()
    meta = rules['layout_families'][family]
    return {
        'family': family,
        'title_zh': meta['title_zh'],
        'title_en': meta['title_en'],
        'reason': reason,
        'panel_count': panel_count,
    }


def panel_headings(titles):
    """Format panel headings: single panel gets no letter; multi-panel gets ``(a) ...``, ``(b) ...``."""
    if not isinstance(titles, (list, tuple)) or not titles:
        raise CartographyRulesError('titles must be a non-empty list of strings')
    cleaned = [_PREFIX_RE.sub('', str(t).strip()) for t in titles]
    if len(cleaned) == 1:
        return cleaned
    if len(cleaned) > len(LETTERS):
        raise CartographyRulesError('At most %d panels are supported' % len(LETTERS))
    return ['(%s) %s' % (LETTERS[i], text) for i, text in enumerate(cleaned)]


# ---------------------------------------------------------------------------
# spatial statistics & thematic vector symbology builders
# ---------------------------------------------------------------------------

def gi_bin_symbology(field='Gi_Bin', english=False, outline_rgb=None, outline_width_pt=0.45):
    """Build a ``POST /layer/style`` payload for 7-class Getis-Ord Gi* hot/cold spots."""
    if not isinstance(field, str) or not field.strip():
        raise CartographyRulesError('field must be a non-empty string')
    rules = load_rules()
    rows = rules['spatial_statistics_palettes']['gi_bin']['classes']
    unique_values = [
        [code, label_en if english else label_zh, list(rgb)]
        for code, label_zh, label_en, rgb in rows
    ]
    return {
        'style_kind': 'polygon_unique',
        'field': field.strip(),
        'unique_values': unique_values,
        'outline_rgb': list(outline_rgb) if outline_rgb is not None else [110, 110, 110],
        'outline_width_pt': float(outline_width_pt),
        'legend_title': 'Hot Spot Analysis (Gi*)' if english else '冷热点分析（Gi*）',
    }


def lisa_cotype_symbology(field='COType', english=False, outline_rgb=None, outline_width_pt=0.45):
    """Build a ``POST /layer/style`` payload for 5-class Anselin Local Moran's I (LISA)."""
    if not isinstance(field, str) or not field.strip():
        raise CartographyRulesError('field must be a non-empty string')
    rules = load_rules()
    rows = rules['spatial_statistics_palettes']['lisa_cotype']['classes']
    unique_values = [
        [code, label_en if english else label_zh, list(rgb)]
        for code, label_zh, label_en, rgb in rows
    ]
    return {
        'style_kind': 'polygon_unique',
        'field': field.strip(),
        'unique_values': unique_values,
        'outline_rgb': list(outline_rgb) if outline_rgb is not None else [110, 110, 110],
        'outline_width_pt': float(outline_width_pt),
        'legend_title': 'LISA Cluster Type' if english else '空间自相关聚类（LISA）',
    }


def _interpolate_ramp(ramp, n):
    if n < 1:
        raise CartographyRulesError('n must be >= 1')
    if n == 1:
        return [list(ramp[len(ramp) // 2])]
    out = []
    for i in range(n):
        t = i * (len(ramp) - 1) / float(n - 1)
        lo = int(math.floor(t))
        hi = min(len(ramp) - 1, lo + 1)
        frac = t - lo
        rgb = [int(round(ramp[lo][c] + (ramp[hi][c] - ramp[lo][c]) * frac)) for c in range(3)]
        out.append(rgb)
    return out


def signed_diverging_symbology(values, field, classes=7, english=False,
                               outline_rgb=None, outline_width_pt=0.45):
    """Build a zero-split diverging ``polygon_graduated`` payload (for GWR coefficients / changes)."""
    if not isinstance(field, str) or not field.strip():
        raise CartographyRulesError('field must be a non-empty string')
    if not isinstance(classes, int) or isinstance(classes, bool) or classes < 2:
        raise CartographyRulesError('classes must be an integer >= 2')
    try:
        from scripts import classify_engine as ce
    except ImportError:
        import classify_engine as ce  # type: ignore
    classified = ce.auto_breaks(values, classes=classes, method='auto')
    breaks = classified['breaks']
    labels = classified['labels']
    n_classes = len(breaks) - 1
    rules = load_rules()
    ramp = rules['spatial_statistics_palettes']['signed_diverging']['cold_to_warm_rgb']
    colors = _interpolate_ramp(ramp, n_classes)
    return {
        'style_kind': 'polygon_graduated',
        'field': field.strip(),
        'breaks': breaks,
        'labels': labels,
        'colors': colors,
        'method_used': classified['method_used'],
        'outline_rgb': list(outline_rgb) if outline_rgb is not None else [115, 115, 115],
        'outline_width_pt': float(outline_width_pt),
        'legend_title': 'Regression Coefficient' if english else '回归系数 / 变化量',
    }


def river_order_symbology(field='ORDER', english=False):
    """Build a graded ``line_symbol`` payload for Strahler/hierarchical river networks."""
    if not isinstance(field, str) or not field.strip():
        raise CartographyRulesError('field must be a non-empty string')
    rules = load_rules()
    items = sorted(rules['hydrology_and_admin_symbols']['river_orders']['classes'],
                   key=lambda row: row['order'])
    # Breaks map integer orders 1..4 to progressively thinner/lighter blues
    breaks = [0.5] + [row['order'] + 0.5 for row in items]
    labels = [row['label_en'] if english else row['label_zh'] for row in items]
    colors = [list(row['rgb']) for row in items]
    widths = [float(row['width_pt']) for row in items]
    return {
        'style_kind': 'line_symbol',
        'field': field.strip(),
        'breaks': breaks,
        'labels': labels,
        'colors': colors,
        'line_widths': widths,
    }


def admin_seat_symbology(level='city', english=False, label_field=None):
    """Build a ``point_symbol`` payload for prefecture (double-ring) or county (dot) seats."""
    key = 'city_seat' if str(level).strip().lower() in ('city', 'prefecture', 'city_seat') else 'county_seat'
    rules = load_rules()
    cfg = rules['hydrology_and_admin_symbols']['admin_seats'][key]
    payload = {
        'style_kind': 'point_symbol',
        'marker_style': cfg['marker_style'],
        'fill_rgb': list(cfg['fill_rgb']),
        'outline_rgb': list(cfg['outline_rgb']),
        'size_pt': float(cfg['size_pt']),
        'legend_label': cfg['label_en'] if english else cfg['label_zh'],
    }
    if label_field:
        payload['label_field'] = str(label_field).strip()
    return payload


def ten_dash_line_symbology(english=False):
    """Build a dashed ``line_symbol`` payload for the standard China ten-dash maritime line."""
    rules = load_rules()
    cfg = rules['hydrology_and_admin_symbols']['ten_dash_line']
    return {
        'style_kind': 'line_symbol',
        'outline_rgb': list(cfg['outline_rgb']),
        'outline_width_pt': float(cfg['outline_width_pt']),
        'dash_pattern': list(cfg['dash_pattern']),
        'legend_label': cfg['label_en'] if english else cfg['label_zh'],
    }


# ---------------------------------------------------------------------------
# multi-panel layout geometry planners (pure mm math -> POST /layout/assemble_multipanel)
# ---------------------------------------------------------------------------

def plan_study_area_layout(family='triple', page_mm=(420.0, 297.0), english=False,
                           include_south_sea=True):
    """Plan deterministic A3/A4 geometry for classic study-area layouts (triple / pair / inset).

    Returns a JSON-serializable blueprint directly consumable by ``POST /layout/assemble_multipanel``.
    """
    fam = str(family).strip().lower()
    if fam.startswith('study_'):
        fam = fam[len('study_'):]
    if fam not in ('triple', 'pair', 'inset'):
        raise CartographyRulesError("family must be 'triple', 'pair', or 'inset'")
    pw, ph = float(page_mm[0]), float(page_mm[1])
    if pw < 180.0 or ph < 140.0:
        raise CartographyRulesError('page_mm must be at least [180, 140] mm')
    sx, sy = pw / 420.0, ph / 297.0

    def r(x, y, w, h):
        return [round(x * sx, 2), round(y * sy, 2), round(w * sx, 2), round(h * sy, 2)]

    panels = []
    legends = []
    scalebars = []
    north_arrows = []
    connectors = []

    if fam == 'triple':
        # Left column: (a) national/provincial locator (+ South China Sea inset) on top,
        # dual legends stacked below; middle: (b) Elevation; right: (c) Land cover (shared extent).
        panels.append({
            'name': 'locator_frame',
            'role': 'locator',
            'heading': '(a) Location' if english else '(a) 研究区区位',
            'rect': r(10.0, 176.0, 118.0, 92.0),
            'graticule': False,
            'is_inset': False,
        })
        if include_south_sea:
            panels.append({
                'name': 'south_sea_frame',
                'role': 'south_sea',
                'heading': 'South China Sea' if english else '南海诸岛',
                'rect': r(104.0, 178.0, 22.0, 27.0),
                'graticule': False,
                'is_inset': True,
            })
        panels.append({
            'name': 'elevation_frame',
            'role': 'elevation',
            'heading': '(b) Elevation' if english else '(b) 高程',
            'rect': r(142.0, 26.0, 128.0, 242.0),
            'graticule': True,
            'graticule_edges': ['left', 'bottom', 'top'],
            'is_inset': False,
        })
        panels.append({
            'name': 'landcover_frame',
            'role': 'landcover',
            'heading': '(c) Land cover' if english else '(c) 土地利用',
            'rect': r(282.0, 26.0, 128.0, 242.0),
            'graticule': True,
            'graticule_edges': ['right', 'bottom', 'top'],
            'is_inset': False,
        })
        legends.append({
            'name': 'elevation_legend',
            'map_frame_name': 'elevation_frame',
            'title': 'Elevation (m)' if english else '高程 (m)',
            'rect': r(10.0, 102.0, 118.0, 62.0),
            'columns': 2,
            'draw_card': True,
        })
        legends.append({
            'name': 'landcover_legend',
            'map_frame_name': 'landcover_frame',
            'title': 'Land cover' if english else '土地利用',
            'rect': r(10.0, 26.0, 118.0, 70.0),
            'columns': 2,
            'draw_card': True,
        })
        scalebars.append({
            'name': 'shared_scalebar',
            'map_frame_name': 'elevation_frame',
            'rect': r(148.0, 32.0, 62.0, 14.0),
            'draw_card': True,
        })
        north_arrows.append({
            'name': 'shared_north_arrow',
            'map_frame_name': 'elevation_frame',
            'rect': r(148.0, 240.0, 14.0, 22.0),
            'style': 'default',
            'draw_card': False,
        })
    elif fam == 'pair':
        # Left: (a) Locator + South China Sea + Legend below; Right: (b) Main terrain/thematic panel;
        # Two crisp connector lines bridging locator right edge to main panel top-left & bottom-left.
        loc_rect = r(12.0, 126.0, 150.0, 140.0)
        main_rect = r(184.0, 26.0, 224.0, 240.0)
        panels.append({
            'name': 'locator_frame',
            'role': 'locator',
            'heading': '(a) Location' if english else '(a) 研究区区位',
            'rect': loc_rect,
            'graticule': False,
            'is_inset': False,
        })
        if include_south_sea:
            panels.append({
                'name': 'south_sea_frame',
                'role': 'south_sea',
                'heading': 'South China Sea' if english else '南海诸岛',
                'rect': r(136.0, 128.0, 24.0, 29.0),
                'graticule': False,
                'is_inset': True,
            })
        panels.append({
            'name': 'main_frame',
            'role': 'main',
            'heading': '(b) Study Area' if english else '(b) 研究区高程与地形',
            'rect': main_rect,
            'graticule': True,
            'graticule_edges': ['left', 'bottom', 'right', 'top'],
            'is_inset': False,
        })
        connectors = [
            [[round(loc_rect[0] + loc_rect[2], 2), round(loc_rect[1] + loc_rect[3] * 0.65, 2)],
             [main_rect[0], round(main_rect[1] + main_rect[3], 2)]],
            [[round(loc_rect[0] + loc_rect[2], 2), round(loc_rect[1] + loc_rect[3] * 0.35, 2)],
             [main_rect[0], main_rect[1]]],
        ]
        legends.append({
            'name': 'main_legend',
            'map_frame_name': 'main_frame',
            'title': 'Legend' if english else '图 例',
            'rect': r(12.0, 26.0, 150.0, 92.0),
            'columns': 2,
            'draw_card': True,
        })
        scalebars.append({
            'name': 'main_scalebar',
            'map_frame_name': 'main_frame',
            'rect': r(192.0, 32.0, 72.0, 15.0),
            'draw_card': True,
        })
        north_arrows.append({
            'name': 'main_north_arrow',
            'map_frame_name': 'main_frame',
            'rect': r(192.0, 238.0, 14.0, 22.0),
            'style': 'default',
            'draw_card': False,
        })
    else:
        # inset: single dominant map frame with top-right locator (+ optional South Sea) and bottom-right legend
        panels.append({
            'name': 'main_frame',
            'role': 'main',
            'heading': None,
            'rect': r(24.0, 22.0, 372.0, 244.0),
            'graticule': True,
            'graticule_edges': ['left', 'bottom', 'right', 'top'],
            'is_inset': False,
        })
        panels.append({
            'name': 'locator_frame',
            'role': 'locator',
            'heading': 'Location' if english else '区位示意图',
            'rect': r(310.0, 198.0, 78.0, 60.0),
            'graticule': False,
            'is_inset': True,
        })
        if include_south_sea:
            panels.append({
                'name': 'south_sea_frame',
                'role': 'south_sea',
                'heading': None,
                'rect': r(368.0, 200.0, 18.0, 22.0),
                'graticule': False,
                'is_inset': True,
            })
        legends.append({
            'name': 'main_legend',
            'map_frame_name': 'main_frame',
            'title': 'Legend' if english else '图 例',
            'rect': r(322.0, 30.0, 66.0, 94.0),
            'columns': 1,
            'draw_card': True,
        })
        scalebars.append({
            'name': 'main_scalebar',
            'map_frame_name': 'main_frame',
            'rect': r(32.0, 30.0, 76.0, 16.0),
            'draw_card': True,
        })
        north_arrows.append({
            'name': 'main_north_arrow',
            'map_frame_name': 'main_frame',
            'rect': r(32.0, 234.0, 15.0, 23.0),
            'style': 'default',
            'draw_card': False,
        })

    return {
        'family': 'study_' + fam,
        'page_mm': [round(pw, 2), round(ph, 2)],
        'double_neatline': fam == 'inset',
        'outer_neatline_rect': r(24.0, 22.0, 372.0, 244.0) if fam == 'inset' else None,
        'panels': panels,
        'legends': legends,
        'scalebars': scalebars,
        'north_arrows': north_arrows,
        'connector_lines': connectors,
    }


def plan_small_multiples(n_panels, region_aspect=1.0, titles=None, columns=None,
                         page_mm=(420.0, 297.0), legend_size=(70.0, 64.0),
                         english=False, shared_legend=True):
    """Plan optimal equal-size multi-panel grid (1x2, 1x3, 2x2, 2x3, 3x3, ...) maximizing panel area.

    Automatically tests placing the shared legend (plus shared north arrow and scale bar) in a
    spare grid cell (e.g. 3 panels in 2x2), a right column, or a bottom band, picks the layout
    that yields the largest readable map panels, and assigns outer-edge-only graticule affinity so
    interior panel gutters never overlap with duplicated degree labels.
    """
    if not isinstance(n_panels, int) or isinstance(n_panels, bool) or n_panels < 2 or n_panels > 16:
        raise CartographyRulesError('n_panels must be an integer in 2..16')
    aspect = float(region_aspect)
    if not math.isfinite(aspect) or aspect <= 0:
        raise CartographyRulesError('region_aspect must be a positive finite number')
    if columns is not None:
        if not isinstance(columns, int) or isinstance(columns, bool) or columns < 1 or columns > n_panels:
            raise CartographyRulesError('columns must be an integer in 1..n_panels')
    pw, ph = float(page_mm[0]), float(page_mm[1])
    leg_w, leg_h = float(legend_size[0]), float(legend_size[1])
    margin = 10.0
    title_band = 18.0
    footer_band = 12.0
    gutter_x = 12.0
    heading_h = 8.0
    gap_y = 10.0

    best = None
    col_candidates = [columns] if columns is not None else list(range(1, n_panels + 1))
    for cols in col_candidates:
        rows = int(math.ceil(n_panels / float(cols)))
        spare = rows * cols - n_panels
        if spare > 1 and columns is None:
            continue
        modes = ['cell'] if (shared_legend and spare >= 1) else (['right', 'below'] if shared_legend else ['none'])
        for mode in modes:
            extra_right = (leg_w + 8.0) if mode == 'right' else 0.0
            extra_below = (leg_h + 6.0) if mode == 'below' else 0.0
            avail_w = pw - 2 * margin - extra_right - (cols - 1) * gutter_x - 10.0
            avail_h = ph - title_band - footer_band - extra_below - rows * heading_h - (rows - 1) * gap_y - 6.0
            if avail_w <= 20.0 or avail_h <= 20.0:
                continue
            cell_w = avail_w / float(cols)
            cell_h = avail_h / float(rows)
            if cell_w / cell_h <= aspect:
                w, h = cell_w, cell_w / aspect
            else:
                w, h = cell_h * aspect, cell_h
            if mode == 'cell' and (w < leg_w * 0.72 or h < leg_h * 0.55):
                continue
            area = w * h
            if best is None or area > best[0] + 1e-6:
                best = (area, cols, rows, w, h, mode, extra_right, extra_below)

    if best is None:
        raise CartographyRulesError('Could not fit %d panels onto page %s' % (n_panels, list(page_mm)))

    _, cols, rows, w, h, mode, extra_right, extra_below = best
    block_w = cols * w + (cols - 1) * gutter_x
    block_h = rows * (h + heading_h) + (rows - 1) * gap_y
    x0 = margin + 5.0 + max(0.0, (pw - 2 * margin - 10.0 - block_w - extra_right) / 2.0)
    y_top = ph - title_band - max(0.0, (ph - title_band - footer_band - extra_below - block_h) / 2.0)

    raw_titles = list(titles) if titles else ['Panel %d' % (i + 1) for i in range(n_panels)]
    if len(raw_titles) != n_panels:
        raise CartographyRulesError('titles length (%d) must equal n_panels (%d)' % (len(raw_titles), n_panels))
    formatted_headings = panel_headings(raw_titles)

    panels = []
    for idx in range(n_panels):
        row, col = divmod(idx, cols)
        px = x0 + col * (w + gutter_x)
        py = y_top - (row + 1) * h - row * (heading_h + gap_y) - heading_h
        edges = []
        if col == 0:
            edges.append('left')
        if col == cols - 1 or idx == n_panels - 1:
            edges.append('right')
        if row == 0:
            edges.append('top')
        if row == rows - 1 or (idx + cols >= n_panels):
            edges.append('bottom')
        panels.append({
            'name': 'panel_%d' % (idx + 1),
            'row': row,
            'col': col,
            'heading': formatted_headings[idx],
            'rect': [round(px, 2), round(py, 2), round(w, 2), round(h, 2)],
            'graticule': True,
            'graticule_edges': edges,
            'is_inset': False,
        })

    legends, scalebars, north_arrows = [], [], []
    if shared_legend:
        if mode == 'cell':
            row, col = divmod(n_panels, cols)
            lx = x0 + col * (w + gutter_x)
            ly = y_top - (row + 1) * h - row * (heading_h + gap_y) - heading_h
            leg_rect = [round(lx, 2), round(ly + 18.0, 2), round(w, 2), round(max(24.0, h - 18.0), 2)]
            sb_rect = [round(lx, 2), round(ly, 2), round(min(w * 0.72, 68.0), 2), 14.0]
            na_rect = [round(lx + w - 16.0, 2), round(ly, 2), 14.0, 18.0]
        elif mode == 'right':
            lx = x0 + block_w + 8.0
            ly = y_top - block_h
            leg_rect = [round(lx, 2), round(ly + 24.0, 2), round(leg_w, 2), round(min(block_h - 24.0, 130.0), 2)]
            sb_rect = [round(lx, 2), round(ly, 2), round(leg_w, 2), 15.0]
            na_rect = [round(lx + leg_w / 2.0 - 7.5, 2), round(y_top - 28.0, 2), 15.0, 22.0]
        else:
            ly = footer_band + 2.0
            leg_rect = [round(x0, 2), round(ly, 2), round(min(block_w * 0.65, 220.0), 2), round(leg_h, 2)]
            sb_rect = [round(x0 + block_w - 76.0, 2), round(ly + 4.0, 2), 74.0, 15.0]
            na_rect = [round(x0 + block_w - 20.0, 2), round(ly + 24.0, 2), 15.0, 22.0]
        legends.append({
            'name': 'shared_legend',
            'map_frame_name': 'panel_1',
            'title': 'Legend' if english else '图 例',
            'rect': leg_rect,
            'columns': 2 if mode == 'below' else 1,
            'draw_card': True,
        })
        scalebars.append({
            'name': 'shared_scalebar',
            'map_frame_name': 'panel_1',
            'rect': sb_rect,
            'draw_card': True,
        })
        north_arrows.append({
            'name': 'shared_north_arrow',
            'map_frame_name': 'panel_1',
            'rect': na_rect,
            'style': 'default',
            'draw_card': False,
        })

    return {
        'family': 'small_multiples',
        'page_mm': [round(pw, 2), round(ph, 2)],
        'grid': {'rows': rows, 'cols': cols, 'panel_width_mm': round(w, 2), 'panel_height_mm': round(h, 2)},
        'legend_mode': mode,
        'double_neatline': False,
        'outer_neatline_rect': None,
        'panels': panels,
        'legends': legends,
        'scalebars': scalebars,
        'north_arrows': north_arrows,
        'connector_lines': [],
    }
