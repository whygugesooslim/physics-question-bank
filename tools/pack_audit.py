"""Audit the four rendered artifacts of a validated pack snapshot."""
from collections import Counter
from hashlib import file_digest, sha256
from io import BytesIO
import json
from pathlib import Path
import platform
import re
from tempfile import NamedTemporaryFile

import docx
from pdf_io import pdf_audit_pages, pdf_versions

from card_content import figures, formula_issues, missing_figure_reference, prompt_blocks
from layout import layout, layout_digest
from pack_lock import PackError, read_json


AUDIT_NAME = 'layout_audit.json'
AUDIT_VERSION = 2
ROLES = ('student', 'teacher')
FORMATS = ('docx', 'pdf')
# A source may follow the type or score. A bare question reference in prose is not a heading.
QUESTION = re.compile(r'第\s*([0-9]+)\s*题(?:\s*(单选|多选|实验|计算|填空|[（(]\s*[0-9]+\s*分\s*[）)])'
                      r'(?:\s*【(?:必讲|机动)】)?'
                      r'(?:\s+[^【】\r\n]+)?)?')
TEACHING_MARKERS = ('【答案】', '【解析】', '【教学提示】')
DIFFICULTY = re.compile(r'难度\s+L[1-5]\s*｜\s*提取\s+\d+\s*·\s*破题\s+\d+\s*·\s*'
                        r'整合\s+\d+\s*·\s*执行\s+\d+(?:\s*｜.+)?')
RAW_MARKUP = re.compile(r'##|\\(?:frac|sqrt|begin|left|right)\b|\$[^\n$]+\$')
BAD_TEXT = re.compile(r'\ufffd|\(cid:[0-9]+\)|[\ue000-\uf8ff]')


def _edition_names(editions):
    if not isinstance(editions, dict) or set(editions) != set(ROLES):
        raise ValueError('版名须包含 student 和 teacher')
    names = list(editions.values())
    if any(not isinstance(name, str) or not name or name != name.strip() or name in ('.', '..')
           or re.search(r'[/\\:\x00-\x1f]', name) for name in names):
        raise ValueError('版名须为有效的单个文件名')
    if names[0].casefold() == names[1].casefold():
        raise ValueError('学生版和教师版须使用不同文件名')


def _file(directory, name):
    # All names come from checked edition names and fixed extensions.
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'{name} 缺失、非普通文件或为符号链接')
    return path


def _question(line):
    match = QUESTION.fullmatch(line.strip())
    if match is not None:
        suffix = re.sub(r'\s+', '', match[2] or '').replace('（', '(').replace('）', ')')
        return int(match[1]), suffix


def _inspect_docx(raw, student, expected, hard, cards, warn=None, *, practice_header=None):
    document = docx.Document(BytesIO(raw))
    paragraphs = document.paragraphs
    if practice_header is not None and len(paragraphs) >= 2 and paragraphs[0].style.style_id == 'Title':
        practice_header.extend(p.text for p in paragraphs[:2])
    headings = []
    boundaries = {}
    for paragraph in paragraphs:
        line = paragraph.text.strip()
        heading = paragraph.style.style_id == 'Heading2'
        question = _question(line) if heading else None
        if question is not None:
            headings.append(question)
            boundaries[paragraph._p] = question[0]
        if student:
            bold_label = line in TEACHING_MARKERS and any(run.bold for run in paragraph.runs)
            if (bold_label or DIFFICULTY.fullmatch(line) or
                    heading and (line in (*TEACHING_MARKERS, '本节总作战图') or
                                 any(marker in line for marker in ('【必讲】', '【机动】')))):
                hard(f'学生稿出现教师专用段落「{line}」')
    numbers = [number for number, _ in headings]
    if numbers != expected:
        hard(f'DOCX 整题标题题序应为 {expected}，实际为 {numbers}')
    # Count placements (including table cells), not unique media files. Repeated images
    # share a DOCX relationship. Formula previews may also become native equations.
    actual = {n: Counter() for n in expected}
    formula_checks = {n: Counter() for n in expected}
    position = None
    for element in document.element.body:
        position = boundaries.get(element, position)
        if position in actual:
            for ref in element.xpath('.//a:blip/@r:embed'):
                actual[position][sha256(document.part.related_parts[ref].blob).hexdigest()] += 1
            formula_checks[position].update(formula_issues(element))
    for n, card in enumerate(cards, 1):
        if warn:
            for issue, count in formula_checks[n].items():
                warn(f'第 {n} 题 {card["id"]} 有 {count} 处{issue}，需核原式')
        required = Counter(r['sha256'] for r in figures(prompt_blocks(card)))
        teaching = Counter(r['sha256'] for r in figures(card['answer'] + card['solution']))
        if student:
            if (actual[n] - required) & teaching:
                hard(f'第 {n} 题 {card["id"]} 出现答案或解析专用图片')
        else:
            required.update(teaching)
        missing = required - actual[n]
        if missing:
            hard(f'第 {n} 题 {card["id"]} 缺少 {missing.total()} 处应显示的插图')
    return headings, [item.total() for item in actual.values()]


def _isolated_tail(boxes):
    """Flag a tiny continuation after a full line, not a freestanding answer or diagram."""
    em = layout()['sizes_pt']['body']
    for left, top, right, bottom, text in boxes:
        if right-left > 3*em or not 0 < bottom-top <= 2*em:
            continue
        if text is not None and not re.fullmatch(r'[)），,。；;：！？、]+|[=±+−√0-9a-zα-ωμΩπ²³]+', text.strip()):
            continue
        # A fraction or an inline picture may have its own PDF box on a shared baseline.
        if sum(t < bottom and b > top for _, t, _, b, _ in boxes) != 1:
            continue
        if any(s and abs(x-left) < 2*em and end-x >= 30*em and 0 <= top-b <= em
               for x, _, end, b, s in boxes):
            return True
    return False


def _inspect_pdf(raw, edition, headings, word_images, student, hard, warn, *, practice_header=None):
    footer = re.compile(rf'{re.escape(edition)}\s*·\s*第\s*[0-9]+\s*页')
    found = []
    images = 0
    placements = Counter()
    current = None
    has_marks = False
    extraction_uncertain = False
    first_question_page = 0
    header_only = False
    header_warning = None
    pdf_pages = pdf_audit_pages(raw)
    for page in pdf_pages:
        lines = page['lines']
        body = [line for line in lines if not footer.fullmatch(line)]
        image_tops = page['image_tops']
        page_images = len(image_tops)
        # Read coordinates without extracting or decoding all embedded bitmaps.
        events = [(top, 1, None) for top in image_tops]
        for top, text in page['line_items']:
            label = _question(text)
            if label in headings:
                events.append((top, 0, label[0]))
        for _, is_image, number in sorted(events):
            if is_image:
                placements[current] += 1
            else:
                if number == 1 and not first_question_page:
                    first_question_page = page['number'] + 1
                current = number
        images += page_images
        has_marks |= page['has_marks']
        if page['number'] == 0 and practice_header and body and not page_images and page['has_marks']:
            # Compare the actual title and subtitle, allowing PDF whitespace and line wrapping.
            header_only = re.sub(r'\s+', '', ''.join(body)) == re.sub(r'\s+', '', ''.join(practice_header))
        if _isolated_tail(page.get('boxes', ())):
            warn(f'第 {page["number"] + 1} 页长行后有单独的标点、短公式或小图，请核对换行')
        if len(''.join(body)) < 30:
            message = f'第 {page["number"] + 1} 页文字稀少或为空，可能为留白或图形内容'
            if page['number'] == 0 and header_only:
                header_warning = message
            else:
                warn(message)
        body_text = '\n'.join(body)
        if BAD_TEXT.search(body_text):
            extraction_uncertain = True
            warn(f'第 {page["number"] + 1} 页有疑似文字提取乱码')
        if not body and page_images:
            extraction_uncertain = True
        if RAW_MARKUP.search(body_text):
            warn(f'第 {page["number"] + 1} 页有疑似未渲染的 LaTeX 或 ##')
        if student and re.search(r'【(?:答案|解析|教学提示)】|(?:参考)?答案[：:]', re.sub(r'\s+', '', body_text)):
            warn(f'第 {page["number"] + 1} 页提取到答案或教师专用标记')
        found.extend(question for line in body if (question := _question(line)) is not None)
    pages = len(pdf_pages)
    if not has_marks:
        hard('PDF 各页均无可见绘制内容')
    known_suffixes = {suffix for _, suffix in headings}
    if any(not suffix for _, suffix in found) and '' not in known_suffixes:
        extraction_uncertain = True
    found = [question for question in found if question[1] in known_suffixes]
    numbers = [number for number, _ in found]
    expected = [number for number, _ in headings]
    observed_conflict = numbers != sorted(set(numbers)) or any(number not in expected for number in numbers)
    if found == headings and headings:
        heading_check = 'matched'
    elif observed_conflict or (found and not extraction_uncertain):
        heading_check = 'mismatch'
        hard(f'PDF 整题标题应为 {headings}，实际为 {found}')
    else:
        heading_check = 'inconclusive'
        warn('PDF 文字层不足以核对完整题序，已检查 DOCX 整题标题与渲染记录')
    if (header_only and first_question_page > 1 and not extraction_uncertain
            and heading_check == 'matched' and numbers == list(range(1, len(word_images) + 1))):
        header_warning = f'第 1 页仅有卷头，第 1 题从第 {first_question_page} 页开始，请核对首页分页'
    if header_warning:
        warn(header_warning)
    by_question = [placements[n] for n in range(1, len(word_images) + 1)]
    if images < sum(word_images):
        hard(f'PDF 仅显示 {images} 处图片，DOCX 有 {sum(word_images)} 处')
    elif heading_check == 'matched':
        for n, (placed, needed) in enumerate(zip(by_question, word_images), 1):
            if placed < needed:
                warn(f'第 {n} 题 PDF 定位到 {placed} 处图片，DOCX 有 {needed} 处，须核对跨页位置')
    return dict(pages=pages, images=images, images_by_question=by_question,
                headings=numbers, heading_check=heading_check)


def write_layout_audit(directory, lock, editions, emitted, *, rendering=None, tool_versions=None,
                       extra_warnings=(), snapshot_items=None):
    """Write and return an audit. Inspect each artifact's bytes before certifying its digest."""
    directory = Path(directory)
    _edition_names(editions)
    items = lock['ordered_items']
    ids = [item['question_id'] for item in items]
    positions = list(range(1, len(ids) + 1))
    cards = ([card for card, _ in snapshot_items] if snapshot_items is not None else
             [read_json(directory / item['card_relpath']) for item in items])
    if [card['id'] for card in cards] != ids:
        raise ValueError('审计题卡与锁定题序不符')
    audit = dict(audit_version=AUDIT_VERSION, pack_id=lock['pack_id'], lock_hash=lock['lock_hash'],
                 layout_sha256=layout_digest(), editions=editions, artifacts={}, checks={},
                 hard_failures=[], warnings=list(extra_warnings),
                 capabilities=['emitted_qids', 'docx_structure', 'pdf_text_layer', 'pdf_drawn_objects',
                               'question_figures'],
                 rendering=rendering if rendering is not None else {},
                 tool_versions={**(tool_versions or {}), 'python': platform.python_version(),
                                'python-docx': docx.__version__, **pdf_versions()})
    for n, card in enumerate(cards, 1):
        if missing_figure_reference(card):
            audit['warnings'].append(f'第 {n} 题 {card["id"]} 题面引用插图但学生版无图，须核对原题')
    for role in ROLES:
        edition = editions[role]
        trace = list(emitted.get(role, ()))
        checks = audit['checks'][role] = {'emitted': trace}
        artifacts = audit['artifacts'][role] = {}
        if trace != ids:
            audit['hard_failures'].append(f'{edition} 实际发题顺序应为 {ids}，实际为 {trace}')
        headings = []
        word_images = []
        practice_header = [] if trace == ids and audit['rendering'].get('template') == 'practice' else None
        for kind in FORMATS:
            name = f'{edition}.{kind}'

            def hard(message):
                audit['hard_failures'].append(f'{name}：{message}')

            def warn(message):
                audit['warnings'].append(f'{name}：{message}')

            try:
                raw = _file(directory, name).read_bytes()
                artifacts[kind] = dict(file=name, sha256=sha256(raw).hexdigest())
                if kind == 'docx':
                    headings, word_images = _inspect_docx(raw, role == 'student', positions, hard, cards, warn,
                                                         practice_header=practice_header)
                    checks[kind] = dict(headings=[number for number, _ in headings],
                                        images_by_question=word_images)
                else:
                    checks[kind] = _inspect_pdf(raw, edition.rsplit('_', 1)[-1], headings, word_images,
                                                role == 'student', hard, warn, practice_header=practice_header)
            except Exception as exc:
                # DOCX/PDF parsers can raise several library-specific format exceptions.
                hard(f'产物检查失败：{exc}')
    stream = NamedTemporaryFile(mode='w', dir=directory, encoding='utf-8', delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(audit, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
        temp.replace(directory / AUDIT_NAME)
    finally:
        temp.unlink(missing_ok=True)
    return audit


def archive_previous(directory, stem, names, lock, work):
    """Keep at most one prior edition. Nothing here implies that a draft was adopted."""
    from zipfile import BadZipFile, ZipFile

    audit = directory / AUDIT_NAME
    saved = {name for name in names if (directory / name).exists()}
    if any((directory / name).is_symlink() for name in (*names, AUDIT_NAME)):
        raise PackError('OUTPUT_EXISTS', '卷子或审计是符号链接，不能覆盖')
    if audit.exists():
        # Old layout digests and renamed files do not invalidate historical originals.
        # Only move additional names when their recorded bytes still match this pack.
        try:
            prior = read_json(audit)
            if not saved and prior.get('hard_failures'):
                return None  # A first failed conversion has diagnostics but no edition.
            _edition_names(prior['editions'])
            if prior['lock_hash'] == lock['lock_hash']:
                for role in ROLES:
                    for ext in FORMATS:
                        name = f"{prior['editions'][role]}.{ext}"
                        entry = prior['artifacts'][role][ext]
                        path = directory / name
                        if (name not in names and entry['file'] == name and not path.is_symlink()
                                and path.is_file() and sha256(path.read_bytes()).hexdigest() == entry['sha256']):
                            saved.add(name)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        saved.add(AUDIT_NAME)
    if not saved or all((work / name).is_file() and (work / name).read_bytes() == (directory / name).read_bytes()
                        for name in saved):
        return None

    previous = directory / f'{stem}_上一版.zip'

    def marker(archive):
        entries = [(i.filename, i.file_size, i.CRC) for i in archive.infolist()]
        return ('pack-previous-v1:' + lock['lock_hash'] + ':' +
                sha256(json.dumps(entries).encode()).hexdigest()).encode()

    if previous.is_symlink():
        raise PackError('OUTPUT_EXISTS', f'{previous.name} 是符号链接')
    if previous.exists():
        try:
            with ZipFile(previous) as archive:
                if archive.comment != marker(archive) or archive.testzip() is not None:
                    raise BadZipFile
        except BadZipFile as exc:
            raise PackError('OUTPUT_EXISTS', f'请先移开同名文件或已修改的备份 {previous.name}') from exc
    with ZipFile(previous, 'w') as archive:
        for name in sorted(saved):
            archive.write(_file(directory, name), name)
        archive.comment = marker(archive)
    with ZipFile(previous) as archive:
        if archive.testzip() is not None:
            raise PackError('ARCHIVE_INVALID', '上一版存档校验失败')
    for name in saved - set(names) - {AUDIT_NAME}:
        (directory / name).unlink()
    return previous.name


def verify_layout_audit(directory, lock):
    """Verify the audit's lock binding and all four current digests before adoption."""
    directory = Path(directory)
    try:
        audit = read_json(_file(directory, AUDIT_NAME))
        if type(audit['audit_version']) is not int or audit['audit_version'] != AUDIT_VERSION:
            raise ValueError('版面审计版本无效')
        if any(audit[key] != lock[key] for key in ('pack_id', 'lock_hash')):
            raise ValueError('版面审计绑定的 pack_id 或 lock_hash 与当前锁不同')
        if audit['layout_sha256'] != layout_digest():
            raise ValueError('版面审计的版式配置与当前 config/layout.json 不同，须重新渲染并审计')
        if not all(isinstance(audit[key], list) and all(isinstance(m, str) for m in audit[key])
                   for key in ('hard_failures', 'warnings')):
            raise ValueError('版面审计的失败或告警记录无效')
        if audit['hard_failures']:
            raise PackError('LAYOUT_AUDIT_FAILED', '版面审计存在硬失败',
                            hard_failures=audit['hard_failures'])
        editions = audit['editions']
        _edition_names(editions)
        for role in ROLES:
            for kind in FORMATS:
                artifact = audit['artifacts'][role][kind]
                name = f'{editions[role]}.{kind}'
                if artifact['file'] != name:
                    raise ValueError(f'版面审计产物文件名无效：{name}')
                with _file(directory, name).open('rb') as stream:
                    if file_digest(stream, 'sha256').hexdigest() != artifact['sha256']:
                        raise ValueError(f'{name} 摘要与版面审计不一致，须重新审计')
    except PackError:
        raise
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise PackError('LAYOUT_AUDIT_INVALID', str(exc)) from exc
    return audit
