"""Paper specification and PDF checks for the Guangdong physics mock exam."""
import re

from card_store import CARD_ID
from pack_lock import read_json

SECTIONS = (
    ('一、单项选择题', '本题共 7 小题，每小题 4 分，共 28 分。每小题只有一个选项符合题意。'),
    ('二、多项选择题', '本题共 3 小题，每小题 6 分，共 18 分。每小题有多个选项符合题意。'
                     '全部选对的得 6 分，选对但不全的得 3 分，有选错的得 0 分。'),
    ('三、非选择题', '本题共 5 小题，共 54 分。'),
)
PAPER_TOTAL = '页，15 小题，满分 100 分。考试用时 75 分钟。'
DEFAULT_POINTS = (7, 9, 10, 13, 15)
DEFAULT_SPACES = (3, 3.5, 4.5, 5, 6)
NON_CHOICE = {'实验', '计算', '填空'}
SCOPE_FIELDS = {'allowed_topics', 'up_to', 'scope_mode', 'history_policy', 'teaching_scope'}


def load_spec(path, *, student=None, pack_number=None, scope=None):
    raw = read_json(path)
    keys = {'title', 'subtitle', 'single_choice', 'multiple_choice', 'non_choice', 'kind', 'number',
            'show_source', 'student', 'pack_number'} | SCOPE_FIELDS
    if not isinstance(raw, dict) or raw.keys() - keys:
        raise ValueError('卷单须为对象，仅支持 ' + '、'.join(sorted(keys)))
    supplied = dict(scope or {})
    if supplied.keys() - SCOPE_FIELDS:
        raise ValueError('广东卷范围参数仅支持 ' + '、'.join(sorted(SCOPE_FIELDS)))
    if student is not None:
        supplied['student'] = student
    if pack_number is not None:
        supplied['pack_number'] = pack_number
    for field, value in supplied.items():
        if field in raw and raw[field] != value:
            raise ValueError(f'广东卷单与命令行的 {field} 冲突')
        raw[field] = value
    binding = {}
    if raw.keys() & (SCOPE_FIELDS | {'student', 'pack_number'}):
        for field in ('student', 'pack_number'):
            value = raw.get(field)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError('个人广东卷须同时提供 student 和 pack_number，均为无首尾空白的非空字符串')
            binding[field] = value
        binding['scope'] = {field: raw[field] for field in SCOPE_FIELDS if field in raw}
    show_source = raw.get('show_source', False)
    if type(show_source) is not bool:
        raise ValueError('show_source 须为布尔值')
    title = raw.get('title', '广东高考物理模拟卷')
    subtitle = raw.get('subtitle', '物理')
    if any(not isinstance(value,str) or not value.strip() or len(value.splitlines()) != 1
           for value in (title, subtitle)):
        raise ValueError('title 和 subtitle 须为非空单行文本')
    kind = raw.get('kind', '模拟卷')
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError('kind 须为非空字符串')
    display_number = raw.get('number')
    if display_number is not None and (type(display_number) is not int or display_number < 0):
        raise ValueError('number 须为非负整数')
    ids, points, spaces = [], [], []
    for key, label, count, value in (
        ('single_choice', '单项选择题', 7, 4), ('multiple_choice', '多项选择题', 3, 6),
        ('non_choice', '非选择题', 5, None),
    ):
        rows = raw.get(key)
        if not isinstance(rows, list) or len(rows) != count:
            raise ValueError(f'{label}须恰好 {count} 题（{key}）')
        for offset, row in enumerate(rows):
            number = len(ids)+1
            if value is None:
                if not isinstance(row,dict) or row.keys() - {'id','points','answer_space_cm'}:
                    raise ValueError(f'第 {number} 题须为包含 id、可选 points 与 answer_space_cm 的对象')
                ident = row.get('id')
                score = row.get('points', DEFAULT_POINTS[offset])
                space = row.get('answer_space_cm', DEFAULT_SPACES[offset])
                if type(score) is not int or not 1 <= score <= 54:
                    raise ValueError(f'第 {number} 题 points 须为 1 至 54 的整数')
                if type(space) not in (int,float) or not 1 <= space <= 18:
                    raise ValueError(f'第 {number} 题 answer_space_cm 须为 1 至 18 的有限数值')
            else:
                ident, score, space = row, value, 0
            if not isinstance(ident,str) or not CARD_ID.fullmatch(ident):
                raise ValueError(f'第 {number} 题 ID 无效：{ident!r}')
            if ident in ids:
                raise ValueError(f'第 {number} 题 ID 重复：{ident}')
            ids.append(ident)
            points.append(score)
            spaces.append(space)
    total = sum(points[10:])
    if total != 54:
        raise ValueError(f'非选择题分值合计为 {total} 分，须为 54 分')
    return dict(title=title.strip(), subtitle=subtitle.strip(), kind=kind.strip(),
                number=display_number, ids=ids, points=points, spaces=spaces, show_source=show_source, **binding)


def check_slot(n, ident, question_type, *, has_solution):
    """Only section type and solution availability are mandatory during swaps and rendering."""
    expected = {'单选'} if n <= 7 else {'多选'} if n <= 10 else NON_CHOICE
    if question_type not in expected:
        label = '单选' if n <= 7 else '多选' if n <= 10 else '实验、计算或填空'
        raise ValueError(f'第 {n} 题须为{label}，实际为{question_type}（{ident}）')
    if not has_solution:
        raise ValueError(f'第 {n} 题缺少解析（{ident}）')


def check_types(items):
    for n, (card, _) in enumerate(items, 1):
        check_slot(n, card['id'], card['question_type'], has_solution=bool(card['solution']))


def review_pdf(path, points, answer):
    from pdf_io import pdf_page_texts_and_images

    pages, images = pdf_page_texts_and_images(path)
    footer = r'(?m)^(?:学生版|答案版)\s*·\s*第\s*\d+\s*页[ \t]*$'
    if not pages or any(not re.sub(footer,'',page).strip() for page in pages):
        raise ValueError(f'{path.name} 有空页')
    text = '\n'.join(pages)
    compact = re.sub(r'\s+', '', text)
    first = re.sub(r'\s+', '', pages[0])
    if re.sub(r'\s+', '', f'本试卷共 {len(pages)} '+PAPER_TOTAL) not in first:
        raise ValueError(f'{path.name} 卷头页数或考试说明不符')
    headers = [title for title,_ in SECTIONS]
    found_sections = re.findall('|'.join(map(re.escape,headers)), compact)
    if found_sections != headers or any(re.sub(r'\s+','',rule) not in compact for _,rule in SECTIONS):
        raise ValueError(f'{path.name} 分节标题缺失或顺序异常')
    heading = re.compile(r'(?m)^[ \t]*第\s*(\d+)\s*题\s*（\s*(\d+)\s*分\s*）')
    matches = list(heading.finditer(text))
    labels = [m.groups() for m in matches]
    if [(int(n),int(p)) for n,p in labels] != list(enumerate(points,1)):
        raise ValueError(f'{path.name} 题号或分值异常：{labels}')
    marker = re.compile('【答案】|【解析】')
    markers = marker.findall(compact)
    sections = [text[a.end():b.start()] for a,b in zip(matches,matches[1:])]
    sections.append(text[matches[-1].end():])
    if marker.search(text[:matches[0].start()]) or any(
            marker.findall(section) != (['【答案】','【解析】'] if answer else [])
            for section in sections):
        raise ValueError(f'{path.name} 答案或解析段异常')
    if '作答区' in compact:
        raise ValueError(f'{path.name} 残留旧式留白标签')
    return dict(pages=len(pages), questions=len(labels), points=sum(points),
                answers=markers.count('【答案】'), explanations=markers.count('【解析】'),
                images=images)
