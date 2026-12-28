"""Single source of truth for page layout, fonts, sizes and answer space.

All three templates (practice pack, Guangdong mock, lesson) read the same values
from config/layout.json.  The module validates the file once and exposes plain
numbers in the units the renderers already use: centimetres for geometry and
answer space, points for type sizes.
"""
from functools import lru_cache
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
import sys


LAYOUT_PATH = Path(__file__).resolve().parents[1] / 'config/layout.json'
FONTS_PATH = Path(__file__).resolve().parents[1] / 'vendor/fonts'

# Bundled faces named in config/layout.json, each with the fallback the file declares.
FONT_FILES = {'chinese': 'NotoSerifCJKsc-Regular.otf',
              'latin': 'LiberationSerif-Regular.ttf',
              'math': 'DejaVuMathTeXGyre.ttf'}

SECTIONS = ('page', 'fonts', 'sizes_pt', 'colors', 'paragraph', 'heading',
            'choice', 'image', 'answer_space', 'header', 'pagination')

# Keys in config/layout.json that this module does not read. They stay allowed
# so the file can carry a few renderer constants that belong to one template.
UNREAD = frozenset()


class LayoutError(ValueError):
    """Raised when config/layout.json is missing, malformed or out of range."""


def _number(section, key, value, *, low, high=None, integer=False):
    if type(value) is bool or not isinstance(value, (int, float)) or not isfinite(value):
        raise LayoutError(f'{section}.{key} 须为有限数值')
    if integer and type(value) is not int:
        raise LayoutError(f'{section}.{key} 须为整数')
    if value < low or high is not None and value > high:
        raise LayoutError(f'{section}.{key} 超出允许范围 {low}–{high if high is not None else "∞"}')
    return value


def _text(section, key, value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise LayoutError(f'{section}.{key} 须为非空字符串')
    return value


def _hex(section, key, value):
    _text(section, key, value)
    if len(value) != 6 or any(c not in '0123456789ABCDEFabcdef' for c in value):
        raise LayoutError(f'{section}.{key} 须为 6 位十六进制颜色')
    return value.upper()


def _validate(raw):
    if not isinstance(raw, dict) or set(raw) != {'version', *SECTIONS}:
        raise LayoutError(f'layout.json 顶层键须为 version 与 {", ".join(SECTIONS)}')
    if type(raw['version']) is not int or raw['version'] != 1:
        raise LayoutError('layout.json version 须为 1')
    for name in SECTIONS:
        if not isinstance(raw[name], dict):
            raise LayoutError(f'layout.json 的 {name} 须为对象')

    page = raw['page']
    for key in ('width_cm', 'height_cm'):
        _number('page', key, page.get(key), low=5, high=60)
    for key in ('margin_top_cm', 'margin_bottom_cm', 'margin_left_cm', 'margin_right_cm'):
        _number('page', key, page.get(key), low=0.5, high=6)
    _number('page', 'footer_distance_cm', page.get('footer_distance_cm'), low=0.2, high=3)

    fonts = raw['fonts']
    for key in ('chinese', 'chinese_fallback', 'latin', 'latin_fallback', 'math', 'math_fallback'):
        _text('fonts', key, fonts.get(key))

    for key in ('chinese_macos', 'math_macos'):
        if key in fonts:
            _text('fonts', key, fonts[key])

    sizes = raw['sizes_pt']
    for key in ('body', 'title', 'section', 'lesson_major', 'footer', 'badge', 'inline_math'):
        _number('sizes_pt', key, sizes.get(key), low=5, high=48)

    colors = raw['colors']
    _hex('colors', 'badge', colors.get('badge'))
    _hex('colors', 'teaching_shade', colors.get('teaching_shade'))

    paragraph = raw['paragraph']
    _number('paragraph', 'line_spacing', paragraph.get('line_spacing'), low=0.8, high=3)
    _number('paragraph', 'space_after_pt', paragraph.get('space_after_pt'), low=0, high=24)
    _number('paragraph', 'subtitle_space_after_pt', paragraph.get('subtitle_space_after_pt'),
            low=0, high=48)

    _number('heading', 'space_before_pt', raw['heading'].get('space_before_pt'), low=0, high=48)
    _number('heading', 'major_space_before_pt', raw['heading'].get('major_space_before_pt'),
            low=0, high=72)

    choice = raw['choice']
    _number('choice', 'space_before_pt', choice.get('space_before_pt'), low=0, high=24)
    _number('choice', 'space_after_pt', choice.get('space_after_pt'), low=0, high=24)
    _number('choice', 'line_spacing', choice.get('line_spacing'), low=0.8, high=3)
    _number('choice', 'text_line_pt', choice.get('text_line_pt'), low=8, high=48)
    _number('choice', 'heading_space_before_pt', choice.get('heading_space_before_pt'),
            low=0, high=24)
    _number('choice', 'pair_max_width', choice.get('pair_max_width'), low=1, high=60)
    _number('choice', 'pair_ascii_width', choice.get('pair_ascii_width'), low=0.1, high=1)

    image = raw['image']
    for key in ('figure_max_width_cm', 'figure_max_height_cm', 'figure_fallback_width_cm',
                'option_max_height_cm'):
        _number('image', key, image.get(key), low=0.5, high=30)
    _number('image', 'preview_inline_pt', image.get('preview_inline_pt'), low=5, high=48)
    _number('image', 'preview_display_pt', image.get('preview_display_pt'), low=5, high=72)
    _number('image', 'preview_display_min_pt', image.get('preview_display_min_pt'), low=5, high=72)

    space = raw['answer_space']
    _number('answer_space', 'default_cm', space.get('default_cm'), low=0.5, high=30)
    _number('answer_space', 'min_cm', space.get('min_cm'), low=0.5, high=30)
    _number('answer_space', 'max_cm', space.get('max_cm'), low=0.5, high=30)
    _number('answer_space', 'min_visible_cm', space.get('min_visible_cm'), low=0, high=5)
    _number('answer_space', 'overflow_ratio', space.get('overflow_ratio'), low=0, high=1)
    if not space['min_cm'] <= space['default_cm'] <= space['max_cm']:
        raise LayoutError('answer_space.default_cm 须落在 min_cm 与 max_cm 之间')

    pagination = raw['pagination']
    _number('pagination', 'body_char_pt', pagination.get('body_char_pt'), low=5, high=24)
    _number('pagination', 'ascii_char_pt', pagination.get('ascii_char_pt'), low=3, high=24)
    _number('pagination', 'line_pt', pagination.get('line_pt'), low=8, high=48)
    _number('pagination', 'page_reserve_pt', pagination.get('page_reserve_pt'), low=0, high=144)

    header = raw['header']
    kinds = header.get('kinds')
    if (not isinstance(kinds, list) or not kinds
            or any(not isinstance(k, str) or not k.strip() or k != k.strip() for k in kinds)
            or len(set(kinds)) != len(kinds)):
        raise LayoutError('header.kinds 须为互不重复的非空字符串数组')
    _number('header', 'title_line_pt', header.get('title_line_pt'), low=12, high=48)
    _number('header', 'title_space_after_pt', header.get('title_space_after_pt'), low=0, high=24)
    _number('header', 'subtitle_line_spacing', header.get('subtitle_line_spacing'), low=0.8, high=2)
    _number('header', 'subtitle_space_after_pt', header.get('subtitle_space_after_pt'), low=0, high=24)
    _number('header', 'number_digits', header.get('number_digits'), low=1, high=4, integer=True)
    _number('header', 'topic_min_chars', header.get('topic_min_chars'), low=1, high=30, integer=True)
    _number('header', 'topic_max_chars', header.get('topic_max_chars'), low=1, high=30, integer=True)
    if header['topic_min_chars'] > header['topic_max_chars']:
        raise LayoutError('header.topic_min_chars 不得大于 topic_max_chars')
    _text('header', 'date_format', header.get('date_format'))
    return raw


@lru_cache(maxsize=1)
def _cached(path, stamp):
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise LayoutError(f'无法读取 {path.name}：{exc}') from exc
    return _validate(raw)


def layout():
    """Return the validated layout mapping, reloading when the file changes."""
    try:
        stamp = LAYOUT_PATH.stat().st_mtime_ns, LAYOUT_PATH.stat().st_size
    except OSError as exc:
        raise LayoutError(f'缺少版式配置 {LAYOUT_PATH}') from exc
    return _cached(LAYOUT_PATH, stamp)


def layout_digest():
    """Stable fingerprint of the effective layout, recorded in every audit."""
    return sha256(json.dumps(layout(), ensure_ascii=False, sort_keys=True,
                             separators=(',', ':')).encode('utf-8')).hexdigest()


def font(role):
    """Return the bundled face for a role, or the fallback declared in layout.json."""
    fonts = layout()['fonts']
    if (FONTS_PATH/FONT_FILES[role]).is_file() or sys.platform.startswith('linux'):
        return fonts[role]
    if sys.platform == 'darwin' and role + '_macos' in fonts:
        return fonts[role + '_macos']
    return fonts[role + '_fallback']


def check_answer_space(value, label='answer_space_cm'):
    """Validate one answer-space request in centimetres; return it unchanged."""
    space = layout()['answer_space']
    if type(value) is bool or not isinstance(value, (int, float)) or not isfinite(value):
        raise LayoutError(f'{label} 须为有限数值')
    if not space['min_cm'] <= value <= space['max_cm']:
        raise LayoutError(f'{label} 须为 {space["min_cm"]}–{space["max_cm"]} 厘米')
    return value


def resolve_spaces(values, count, label='answer_space_cm'):
    """Expand per-question answer space into one value per position.

    ``values`` may be None, a single number applied to every question, or a
    list with exactly ``count`` entries.  The result is always a list.
    """
    default = layout()['answer_space']['default_cm']
    if values is None:
        return [default] * count
    if isinstance(values, (int, float)) and not isinstance(values, bool):
        return [check_answer_space(values, label)] * count
    if isinstance(values, list):
        if len(values) != count:
            raise LayoutError(f'{label} 须给出 {count} 个值，当前为 {len(values)} 个')
        return [check_answer_space(value, label) for value in values]
    raise LayoutError(f'{label} 须为数值、逐题数组或省略')


# Topic text is free, but it must read as a topic and carry no layout characters.
TOPIC_FORBIDDEN = set(' 　\t\r\n/\\:*?"<>|_—…·•,，.。;；:：!！?？()（）[]【】{}$')


def practice_number(pack_number, number=None):
    """Use the display number or the numeric suffix of an older pack ID such as 练习05."""
    if number is not None:
        return number
    suffix = re.search(r'[0-9]+$', pack_number or '')
    return suffix[0] if suffix else pack_number or None


def check_header(kind, topic, number, *, today=None):
    """Validate one header request and return (kind, topic, title, subtitle, warnings).

    Naming breaches are reported as warnings rather than raised: a wrong name is
    worth flagging, not worth refusing to print a pack that is otherwise sound.
    """
    from datetime import date

    header = layout()['header']
    warnings = []
    if not isinstance(kind, str) or kind not in header['kinds']:
        warnings.append(f'卷种 {kind!r} 不在受控词表 {header["kinds"]} 内')
        kind = kind if isinstance(kind, str) and kind.strip() else header['kinds'][0]
    if not isinstance(topic, str) or not topic.strip():
        warnings.append('专题为空，已用卷种代替')
        topic = kind
    else:
        topic = topic.strip()
        if len(topic) < header['topic_min_chars'] or len(topic) > header['topic_max_chars']:
            warnings.append(f'专题 {topic!r} 长度 {len(topic)} 字，'
                            f'应在 {header["topic_min_chars"]}–{header["topic_max_chars"]} 字')
        bad = sorted({c for c in topic if c in TOPIC_FORBIDDEN})
        if bad:
            warnings.append(f'专题 {topic!r} 含排版或分隔字符 {"".join(bad)}')
    digits = header['number_digits']
    if type(number) is int and number >= 0:
        label = f'{number:0{digits}d}'
    elif isinstance(number, str) and number.strip().isdecimal():
        label = f'{int(number.strip()):0{digits}d}'
    else:
        warnings.append(f'卷号 {number!r} 不是非负整数，已省略编号')
        label = ''
    stamp = (today or date.today()).strftime(header['date_format'])
    title = f'{kind} {label}'.strip()
    return kind, topic, title, f'{topic}　{stamp}', warnings


def header_directory(kind, number, topic, *, today=None):
    """Shared folder and file stem, matching the visible title and subtitle."""
    from datetime import date

    header = layout()['header']
    if type(number) is int and number >= 0:
        label = f'{number:0{header["number_digits"]}d}'
    elif isinstance(number, str) and number.strip().isdecimal():
        label = f'{int(number.strip()):0{header["number_digits"]}d}'
    else:
        label = '未编号'
    stamp = (today or date.today()).strftime('%Y%m%d')

    def component(value):
        return re.sub(r'[<>:"/\\|?*\x00-\x1f_]+', ' ', value).strip(' .')

    title = (component(kind) or '试卷') + label
    subject = component(topic) or '未命名专题'
    stem = f'{title}_{subject}_{stamp}'
    if len((stem + '_教师全本.docx').encode()) > 255:
        raise ValueError('卷种或专题过长，请缩短后再出稿')
    return stem
