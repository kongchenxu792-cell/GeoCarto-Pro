"""Pre-export academic cartography QA checker.

``run_map_qa`` evaluates the twelve rules from the T04 specification against a figure spec and
optional layout metadata.  The module is pure standard library and does not import ArcPy, so it
can run offline in tests and before an ArcGIS Pro export.
"""

import math
import re

__all__ = ['QA_RULES', 'run_map_qa', 'format_qa_markdown']

QA_RULES = (
    {'id': 'QA01_EXPORT_DPI', 'name': '导出分辨率', 'severity': 'error'},
    {'id': 'QA02_TITLE_PRESENT', 'name': '主标题完整性', 'severity': 'error'},
    {'id': 'QA03_ENGLISH_NO_CJK', 'name': '英文模式无中文字符', 'severity': 'error'},
    {'id': 'QA04_CHINESE_FONT_CONSISTENCY', 'name': '字体一致性', 'severity': 'warning'},
    {'id': 'QA05_BREAKS_MONOTONIC', 'name': '分级断点单调性', 'severity': 'error'},
    {'id': 'QA06_SIGNED_ZERO_BREAK', 'name': '跨零断点包含 0', 'severity': 'error'},
    {'id': 'QA07_COLOR_RGB_VALID', 'name': 'RGB 颜色合法性', 'severity': 'error'},
    {'id': 'QA08_SOURCE_AND_CRS_NOTE', 'name': '来源与坐标系注记', 'severity': 'error'},
    {'id': 'QA09_FRAME_FILL_RATIO', 'name': '研究区填充率', 'severity': 'error'},
    {'id': 'QA10_ELEMENT_IN_BOUNDS', 'name': '图面元素边界', 'severity': 'error'},
    {'id': 'QA11_ELEMENT_NON_OVERLAP', 'name': '辅助元素不重叠', 'severity': 'error'},
    {'id': 'QA12_DATA_OVERLAP_RATIO', 'name': '研究区遮挡率', 'severity': 'error'},
)

_CJK_RE = re.compile('[\u4e00-\u9fff]')
_EPS = 1e-9
_MAX_TITLE = 120
_WARN_TITLE = 80

_CJK_FONT_TOKENS = (
    'simsun', 'simhei', '宋体', '黑体', 'yahei', '微软雅黑', 'kaiti', '楷体',
    'fangsong', '仿宋', 'dengxian', '等线', 'song', 'hei', '华文', '方正',
)
_LATIN_FONT_TOKENS = ('times new roman', 'times', 'latin', 'arial', 'helvetica', 'calibri')
_CHINESE_FONT_TOKENS = _CJK_FONT_TOKENS + ('song', 'hei')
_AUXILIARY_TOKENS = (
    'legend', 'locator', 'inset', 'scale', 'north', 'title',
    '图例', '区位', '比例尺', '指北针', '标题',
)


def _first(spec, names, default=None):
    for name in names:
        if name in spec and spec[name] is not None:
            return spec[name]
    return default


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_rgb(value):
    return (isinstance(value, (list, tuple)) and len(value) == 3
            and all(_is_int(channel) and 0 <= channel <= 255 for channel in value))


def _main_title(spec):
    title = _first(spec, ('title', 'main_title'))
    if title is None:
        titles = spec.get('titles')
        if isinstance(titles, (list, tuple)) and titles:
            title = titles[0]
    return title


def _as_text_values(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        values = []
        for item in value.values():
            values.extend(_as_text_values(item))
        return values
    if isinstance(value, (list, tuple, set)):
        values = []
        for item in value:
            values.extend(_as_text_values(item))
        return values
    return []


def _iter_display_texts(spec):
    """Yield (field path, text) for every text a reader can see on the figure."""
    scalar_keys = ('title', 'main_title', 'legend_title', 'source_note', 'crs_note',
                   'data_source', 'source', 'crs')
    for key in scalar_keys:
        if _nonempty_text(spec.get(key)):
            yield key, spec[key]
    list_keys = ('titles', 'legend_titles', 'class_labels', 'labels', 'texts')
    for key in list_keys:
        for index, text in enumerate(_as_text_values(spec.get(key))):
            if _nonempty_text(text):
                yield '%s[%d]' % (key, index), text
    unique_values = spec.get('unique_values')
    if isinstance(unique_values, (list, tuple)):
        for index, item in enumerate(unique_values):
            if isinstance(item, (list, tuple)) and len(item) >= 2 and _nonempty_text(item[1]):
                yield 'unique_values[%d]' % index, item[1]
            elif isinstance(item, dict) and _nonempty_text(item.get('label')):
                yield 'unique_values[%d]' % index, item['label']


def _font_values(spec):
    values = []
    for key in ('font', 'font_name', 'font_family', 'latin_font', 'chinese_font',
                'font_zh', 'font_en', 'fonts'):
        value = spec.get(key)
        if isinstance(value, str):
            if value.strip():
                values.append(value.strip().lower())
        elif isinstance(value, dict):
            for item in value.values():
                if isinstance(item, str) and item.strip():
                    values.append(item.strip().lower())
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    values.append(item.strip().lower())
    return list(dict.fromkeys(values))


def _parse_rect(value):
    if isinstance(value, (list, tuple)) and len(value) == 4:
        parts = value
        if all(_is_number(part) for part in parts):
            return tuple(float(part) for part in parts)
        return None
    if isinstance(value, dict):
        x = value.get('x')
        y = value.get('y')
        width = value.get('w', value.get('width'))
        height = value.get('h', value.get('height'))
        if all(_is_number(part) for part in (x, y, width, height)):
            return float(x), float(y), float(width), float(height)
    return None


def _parse_page(value):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        if all(_is_number(part) and part > 0 for part in value):
            return float(value[0]), float(value[1])
        return None
    if isinstance(value, dict):
        width = value.get('width', value.get('w'))
        height = value.get('height', value.get('h'))
        if _is_number(width) and _is_number(height) and width > 0 and height > 0:
            return float(width), float(height)
    return None


def _overlap_area(left, right):
    ax, ay, aw, ah = left
    bx, by, bw, bh = right
    width = min(ax + aw, bx + bw) - max(ax, bx)
    height = min(ay + ah, by + bh) - max(ay, by)
    if width <= _EPS or height <= _EPS:
        return 0.0
    return width * height


def _is_auxiliary(name):
    lowered = str(name).strip().lower()
    return any(token in lowered for token in _AUXILIARY_TOKENS)


def _check(rule, status, message, suggestion):
    if status not in ('pass', 'warn', 'fail'):
        status = 'fail'
    return {
        'id': rule['id'],
        'name': rule['name'],
        'severity': rule['severity'],
        'status': status,
        'passed': status != 'fail',
        'message': message,
        'suggestion': suggestion,
    }


def _qa01(spec):
    rule = QA_RULES[0]
    dpi = _first(spec, ('export_dpi', 'dpi'))
    if not _is_number(dpi):
        return _check(rule, 'fail', '未提供有效的导出分辨率 export_dpi。',
                      '设置 export_dpi >= 300 后重新导出。')
    if dpi >= 300:
        return _check(rule, 'pass', '导出分辨率为 %s DPI，满足出版要求。' % _number_text(dpi),
                      '保持 300 DPI 或更高。')
    if dpi >= 150:
        return _check(rule, 'warn', '导出分辨率为 %s DPI，低于 300 DPI。' % _number_text(dpi),
                      '正式出版建议提升到 300 DPI。')
    return _check(rule, 'fail', '导出分辨率为 %s DPI，低于 150 DPI。' % _number_text(dpi),
                  '提升到 300 DPI；至少不得低于 150 DPI。')


def _qa02(spec):
    rule = QA_RULES[1]
    title = _main_title(spec)
    if not _nonempty_text(title):
        return _check(rule, 'fail', '主标题缺失或为空。', '添加简洁明确的主标题。')
    length = len(title.strip())
    if length > _MAX_TITLE:
        return _check(rule, 'fail', '主标题长度 %d 字符，存在溢出风险。' % length,
                      '压缩到 %d 字符以内，或拆分为主副标题。' % _MAX_TITLE)
    if length > _WARN_TITLE:
        return _check(rule, 'warn', '主标题长度 %d 字符，建议检查版面宽度。' % length,
                      '确认标题未溢出图框；必要时缩短。')
    return _check(rule, 'pass', '主标题存在且长度合理（%d 字符）。' % length,
                  '保持标题简洁。')


def _qa03(spec):
    rule = QA_RULES[2]
    if not bool(spec.get('english')):
        return _check(rule, 'pass', '非英文模式，本规则不适用。', '无需处理。')
    bad = []
    for field, text in _iter_display_texts(spec):
        match = _CJK_RE.search(text)
        if match:
            bad.append('%s=%r' % (field, text[:40]))
    if bad:
        return _check(rule, 'fail', '英文模式仍含中文字符：%s。' % '；'.join(bad[:5]),
                      '将所有展示文本改为英文，确保标题、图例、类别、来源和 CRS 注记均无汉字。')
    return _check(rule, 'pass', '英文模式下未发现中文字符。', '保持英文展示文本一致。')


def _qa04(spec):
    rule = QA_RULES[3]
    all_fonts = _font_values(spec)
    if not all_fonts:
        return _check(rule, 'warn', '未提供字体信息，无法核验中英文字体规范。',
                      '补充 font/font_name，例如中文 SimSun、英文 Times New Roman。')
    explicit_latin = _font_values({'font': spec.get('latin_font') or spec.get('font_en')})
    explicit_chinese = _font_values({'font': spec.get('chinese_font') or spec.get('font_zh')})
    if bool(spec.get('english')):
        fonts = explicit_latin or all_fonts
        cjk = [font for font in fonts if any(token in font for token in _CJK_FONT_TOKENS)]
        if cjk:
            return _check(rule, 'fail', '英文模式使用了中文字体：%s。' % '、'.join(cjk),
                          '英文模式统一使用 Times New Roman 或 Latin 字体。')
        if all(any(token in font for token in _LATIN_FONT_TOKENS) for font in fonts):
            return _check(rule, 'pass', '英文模式字体符合 Latin/Times New Roman 规范。',
                          '保持字体一致。')
        return _check(rule, 'fail', '英文模式字体不在 Times New Roman/Latin 白名单：%s。'
                      % '、'.join(fonts), '统一改为 Times New Roman 或 Latin 字体。')
    fonts = explicit_chinese or all_fonts
    has_chinese = any(any(token in font for token in _CHINESE_FONT_TOKENS) for font in fonts)
    unknown = [font for font in fonts
               if not any(token in font for token in _CHINESE_FONT_TOKENS)
               and not any(token in font for token in _LATIN_FONT_TOKENS)]
    if has_chinese and not unknown:
        return _check(rule, 'pass', '中文模式使用宋体/黑体等中文字体（可搭配 Latin 数字字体）。',
                      '保持中文字体一致。')
    if not has_chinese:
        return _check(rule, 'fail', '中文模式未使用宋体/黑体等中文字体：%s。' % '、'.join(fonts),
                      '中文正文推荐 SimSun（宋体），标题可用 SimHei（黑体）。')
    return _check(rule, 'fail', '中文模式存在无法识别的字体：%s。' % '、'.join(unknown),
                  '使用 SimSun/SimHei 与 Times New Roman 的组合。')


def _qa05(spec):
    rule = QA_RULES[4]
    breaks = spec.get('breaks')
    if breaks is None:
        return _check(rule, 'pass', '未提供分级断点，本规则不适用。', '如需分级请提供 breaks。')
    if not isinstance(breaks, (list, tuple)) or len(breaks) < 2:
        return _check(rule, 'fail', 'breaks 必须为至少包含 2 个数值的序列。',
                      '提供递增的 breaks，例如 [0, 10, 100, 1000]。')
    if not all(_is_number(value) for value in breaks):
        return _check(rule, 'fail', 'breaks 中存在非数值或非有限值。',
                      '断点必须全部为有限数值。')
    if any(right <= left for left, right in zip(breaks, breaks[1:])):
        return _check(rule, 'fail', 'breaks 不是严格递增序列：%s。' % breaks,
                      '修正重复或逆序断点，确保严格递增。')
    expected = len(breaks) - 1
    labels = spec.get('class_labels')
    if labels is not None:
        if not isinstance(labels, (list, tuple)) or len(labels) != expected:
            return _check(rule, 'fail', 'class_labels 数量与分级数不一致（应为 %d）。' % expected,
                          '为每个区间提供一个标签。')
    colors = spec.get('colors')
    if colors is not None:
        if not isinstance(colors, (list, tuple)) or len(colors) != expected:
            return _check(rule, 'fail', 'colors 数量与分级数不一致（应为 %d）。' % expected,
                          '为每个区间提供一个 RGB 颜色。')
    return _check(rule, 'pass', 'breaks 严格递增，分级数量匹配。',
                  '保持断点与标签、颜色数量一致。')


def _qa06(spec):
    rule = QA_RULES[5]
    breaks = spec.get('breaks')
    if not isinstance(breaks, (list, tuple)) or len(breaks) < 2:
        return _check(rule, 'pass', '无有效断点，跨零规则不适用。', '无需处理。')
    if not all(_is_number(value) for value in breaks):
        return _check(rule, 'pass', '断点无效，跨零规则不适用。', '先修正 QA05 的断点。')
    if not (breaks[0] < 0 < breaks[-1]):
        return _check(rule, 'pass', '断点不跨零，本规则不适用。', '无需处理。')
    if any(abs(value) <= 1e-12 for value in breaks):
        return _check(rule, 'pass', '跨零断点包含 0，正负值不会混入同一色级。', '保持 0 为分界点。')
    return _check(rule, 'fail', '断点跨零但缺少 0：%s。' % breaks,
                  '把 0 显式加入 breaks，保证正负值分属不同色级。')


def _qa07(spec):
    rule = QA_RULES[6]
    problems = []
    colors = spec.get('colors')
    if colors is not None:
        if not isinstance(colors, (list, tuple)):
            problems.append('colors 不是列表')
        else:
            for index, color in enumerate(colors):
                if not _valid_rgb(color):
                    problems.append('colors[%d]=%r' % (index, color))
    unique_values = spec.get('unique_values')
    if unique_values is not None:
        if not isinstance(unique_values, (list, tuple)):
            problems.append('unique_values 不是列表')
        else:
            for index, item in enumerate(unique_values):
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    rgb = item[2]
                elif isinstance(item, dict):
                    rgb = item.get('rgb')
                else:
                    problems.append('unique_values[%d] 结构无效' % index)
                    continue
                if not _valid_rgb(rgb):
                    problems.append('unique_values[%d] RGB=%r' % (index, rgb))
    if problems:
        return _check(rule, 'fail', '非法 RGB：%s。' % '；'.join(problems[:6]),
                      '每个颜色必须为 3 个 0..255 的整数通道。')
    return _check(rule, 'pass', 'colors/unique_values 的 RGB 均合法。', '保持整数 RGB 0..255。')


def _qa08(spec):
    rule = QA_RULES[7]
    if not bool(spec.get('journal')):
        return _check(rule, 'pass', '非期刊模式，本规则不适用。', '无需处理。')
    source = _first(spec, ('source_note', 'data_source', 'source'))
    crs = _first(spec, ('crs_note', 'crs'))
    missing = []
    if not _nonempty_text(source):
        missing.append('数据来源')
    if not _nonempty_text(crs):
        missing.append('坐标系注记')
    if missing:
        return _check(rule, 'fail', '期刊模式缺少%s。' % '、'.join(missing),
                      '补充 source_note 与 crs_note（如 WKID 102012）。')
    return _check(rule, 'pass', '期刊模式已包含数据来源与坐标系注记。', '保持注记完整。')


def _qa09(layout_meta):
    rule = QA_RULES[8]
    if 'fill_ratio' not in layout_meta or layout_meta.get('fill_ratio') is None:
        return _check(rule, 'pass', '未提供 fill_ratio，本规则不适用。', '如有版面数据请提供填充率。')
    ratio = layout_meta.get('fill_ratio')
    if not _is_number(ratio) or ratio < 0 or ratio > 1:
        return _check(rule, 'fail', 'fill_ratio 无效：%r。' % (ratio,),
                      '提供 0~1 之间的研究区填充率。')
    if ratio >= 0.75:
        return _check(rule, 'pass', '研究区填充率为 %.3f，满足 >= 0.75 规范。' % ratio,
                      '保持研究区充满图框。')
    return _check(rule, 'fail', '研究区填充率为 %.3f，低于 0.75。' % ratio,
                  '放大主图或裁剪外围空白，使填充率 >= 0.75。')


def _qa10(layout_meta):
    rule = QA_RULES[9]
    page = layout_meta.get('page_mm')
    elements = layout_meta.get('elements')
    if page is None or elements is None:
        return _check(rule, 'pass', '未提供 page_mm 或 elements，本规则不适用。', '如需核验请提供版面框。')
    page_size = _parse_page(page)
    if page_size is None:
        return _check(rule, 'fail', 'page_mm 格式无效：%r。' % (page,),
                      '提供 (width, height) 或 {width, height}。')
    if not isinstance(elements, dict):
        return _check(rule, 'fail', 'elements 必须为 {名称: 矩形} 对象。',
                      '提供元素框字典后重试。')
    page_width, page_height = page_size
    outside = []
    for name, value in elements.items():
        rect = _parse_rect(value)
        if rect is None:
            outside.append('%s(格式无效)' % name)
            continue
        x, y, width, height = rect
        if (x < -_EPS or y < -_EPS or width < 0 or height < 0
                or x + width > page_width + _EPS or y + height > page_height + _EPS):
            outside.append('%s%s' % (name, rect))
    if outside:
        return _check(rule, 'fail', '元素超出画幅：%s。' % '；'.join(outside[:6]),
                      '把元素移入 0..page_mm 范围，或调整尺寸。')
    return _check(rule, 'pass', '所有元素均在画幅边界内。', '保持元素不越界。')


def _qa11(layout_meta):
    rule = QA_RULES[10]
    elements = layout_meta.get('elements')
    if not isinstance(elements, dict) or len(elements) < 2:
        return _check(rule, 'pass', '辅助元素不足两个，本规则不适用。', '无需处理。')
    rects = {}
    invalid = []
    for name, value in elements.items():
        rect = _parse_rect(value)
        if rect is None:
            invalid.append('%s(格式无效)' % name)
        elif rect[2] <= 0 or rect[3] <= 0:
            invalid.append('%s(宽高必须 > 0，当前 %.2f×%.2f)' % (name, rect[2], rect[3]))
        else:
            rects[name] = rect
    if invalid:
        return _check(rule, 'fail', '元素框非法：%s。' % '；'.join(invalid),
                      '使用 (x, y, w, h)，且 width > 0、height > 0。')
    names = [name for name in rects if _is_auxiliary(name)]
    if not names:
        names = list(rects)
    collisions = []
    total = 0.0
    for index, left_name in enumerate(names):
        for right_name in names[index + 1:]:
            area = _overlap_area(rects[left_name], rects[right_name])
            if area > _EPS:
                collisions.append('%s/%s=%.2fmm²' % (left_name, right_name, area))
                total += area
    if collisions:
        return _check(rule, 'fail', '辅助元素发生重叠：%s；合计 %.2fmm²。'
                      % ('；'.join(collisions[:6]), total),
                      '移动图例、区位图、比例尺、指北针或标题，矩形贴边不算重叠。')
    return _check(rule, 'pass', '辅助元素两两不重叠（贴边面积=0 视为通过）。',
                  '保持元素间距。')


def _qa12(layout_meta):
    rule = QA_RULES[11]
    if 'overlap_ratio' not in layout_meta or layout_meta.get('overlap_ratio') is None:
        return _check(rule, 'pass', '未提供 overlap_ratio，本规则不适用。', '如有版面数据请提供遮挡率。')
    ratio = layout_meta.get('overlap_ratio')
    if not _is_number(ratio) or ratio < 0 or ratio > 1:
        return _check(rule, 'fail', 'overlap_ratio 无效：%r。' % (ratio,),
                      '提供 0~1 之间的辅助元素遮挡率。')
    if ratio < 0.05:
        return _check(rule, 'pass', '辅助元素遮挡率为 %.3f，低于 5%%。' % ratio,
                      '保持遮挡率 < 5%。')
    if ratio < 0.15:
        return _check(rule, 'warn', '辅助元素遮挡率为 %.3f，处于 5%%~15%% 警告区间。' % ratio,
                      '尽量把辅助元素移到主体研究区之外。')
    return _check(rule, 'fail', '辅助元素遮挡率为 %.3f，达到或超过 15%%。' % ratio,
                  '重新布局辅助元素，避免遮挡研究区主体。')


def _number_text(value):
    if float(value).is_integer():
        return str(int(value))
    return ('%g' % value)


def run_map_qa(spec, layout_meta=None):
    """Run the twelve T04 QA rules against a figure specification.

    Parameters
    ----------
    spec : dict
        Figure specification.  Recognised keys include ``export_dpi``, ``title``, ``english``,
        ``font``/``font_name``, ``breaks``, ``class_labels``, ``colors``, ``unique_values``,
        ``journal``, ``source_note``/``crs_note`` and ``legend_title``.
    layout_meta : dict | None
        Optional layout metrics: ``fill_ratio``, ``page_mm``, ``elements`` and ``overlap_ratio``.

    Returns
    -------
    dict
        ``passed`` (no failures), ``score`` (0..100), ``pass_count``, ``fail_count``,
        ``warn_count`` and ``checks`` (one object per rule with id/name/severity/passed/message/
        suggestion, plus ``status`` = pass/warn/fail).  A warning has ``passed=True`` but is
        counted separately and lowers the score.
    """
    if not isinstance(spec, dict):
        raise TypeError('spec must be a dict')
    if layout_meta is None:
        layout_meta = {}
    if not isinstance(layout_meta, dict):
        raise TypeError('layout_meta must be a dict or None')

    checks = [
        _qa01(spec),
        _qa02(spec),
        _qa03(spec),
        _qa04(spec),
        _qa05(spec),
        _qa06(spec),
        _qa07(spec),
        _qa08(spec),
        _qa09(layout_meta),
        _qa10(layout_meta),
        _qa11(layout_meta),
        _qa12(layout_meta),
    ]
    pass_count = sum(1 for check in checks if check['status'] == 'pass')
    warn_count = sum(1 for check in checks if check['status'] == 'warn')
    fail_count = sum(1 for check in checks if check['status'] == 'fail')
    total = len(checks)
    score = round(100.0 * (pass_count + 0.5 * warn_count) / total, 1) if total else 0.0
    return {
        'passed': fail_count == 0,
        'score': score,
        'pass_count': pass_count,
        'fail_count': fail_count,
        'warn_count': warn_count,
        'checks': checks,
    }


def _escape_cell(value):
    text = str(value).replace('\r', ' ').replace('\n', '<br>')
    return text.replace('|', '\\|')


def format_qa_markdown(report):
    """Render a :func:`run_map_qa` report as a Markdown verification table."""
    if not isinstance(report, dict) or 'checks' not in report:
        raise TypeError('report must be a dict returned by run_map_qa')
    status_text = {'pass': '通过', 'warn': '警告', 'fail': '未通过'}
    severity_text = {'error': '错误', 'warning': '警告'}
    lines = [
        '# 学术制图规范 QA 报告',
        '',
        '- 总体结果：%s' % ('通过' if report.get('passed') else '未通过'),
        '- 得分：%.1f / 100' % float(report.get('score', 0.0)),
        '- 统计：通过 %d，警告 %d，未通过 %d' % (
            int(report.get('pass_count', 0)),
            int(report.get('warn_count', 0)),
            int(report.get('fail_count', 0)),
        ),
        '',
        '| 规则ID | 规则名称 | 严重级别 | 状态 | 说明 | 建议 |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for check in report['checks']:
        status = check.get('status') or ('pass' if check.get('passed') else 'fail')
        lines.append('| %s | %s | %s | %s | %s | %s |' % (
            _escape_cell(check.get('id', '')),
            _escape_cell(check.get('name', '')),
            _escape_cell(severity_text.get(check.get('severity'), check.get('severity', ''))),
            _escape_cell(status_text.get(status, status)),
            _escape_cell(check.get('message', '')),
            _escape_cell(check.get('suggestion', '')),
        ))
    return '\n'.join(lines) + '\n'
