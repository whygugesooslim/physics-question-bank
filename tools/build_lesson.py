"""Build printable lesson editions. Prepare at least 20 classroom questions for 120 minutes,
or about 14–16 for 90 minutes, plus separate homework.
"""
import argparse
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Pt
from pdf_io import pdf_page_texts_and_images

from build_exam import (configure, fit_inline_images, freeze_draft, paper_date, render_locked, reprint_output, safe_name,
                        scope_arguments, selected_scope, write_answer, write_question, write_runs)
from card_store import CARD_ID
from card_content import all_runs, card_blocks
from init_db import json_line
from layout import check_answer_space, check_header, header_directory, layout
from omml import omml
from pack_lock import PackError, validated_snapshot
from pack_publish import locked_source

PLAN = '本节总作战图'
FOUNDATION = '基础知识与核心模型要点'
PRACTICE = '分模块课堂例练'
HOMEWORK = '课后巩固作业'
MARKERS = ('【答案】','【解析】','【教学提示】')
EDITION_NAMES = ('教师全本','学生全本')
LESSON_EDITIONS = dict(student=EDITION_NAMES[1], teacher=EDITION_NAMES[0])


def check_object(item, path, required, optional=()):
    if not isinstance(item,dict) or not set(required) <= item.keys() <= set(required) | set(optional):
        raise ValueError(f'{path} 须包含 {", ".join(required)}，可选字段为 {", ".join(optional) or "无"}')


def check_list(items, path):
    if not isinstance(items, list) or not items:
        raise ValueError(f'{path} 须为非空数组')


@cache
def markup_runs(text):
    parts = text.split('$')
    if len(parts)%2 == 0:
        raise ValueError('内联公式的美元符号须成对')
    runs = []
    for i, part in enumerate(parts):
        if i%2:
            if not part.strip():
                raise ValueError('内联公式为空')
            raw = omml(part.strip(),size=layout()['sizes_pt']['body'],strict=True)
            if not ''.join(parse_xml(raw).xpath('.//*[local-name()="t"]/text()')).strip():
                raise ValueError('内联公式须含可见内容')
            runs.append(dict(kind='omml',xml=raw))
        elif part:
            runs.append(dict(kind='text',value=part))
    return runs


def check_text(text, path, *, plain=False):
    if not isinstance(text,str) or not text.strip() or len(text.splitlines())!=1:
        raise ValueError(f'{path} 须为非空单行文本')
    if any(marker in text for marker in MARKERS):
        raise ValueError(f'{path} 含有保留的段落标记')
    if plain and '$' in text:
        raise ValueError(f'{path} 须为纯文字')
    try:
        markup_runs(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{path} 公式语法错误：{exc}') from exc


def check_text_list(lines, path):
    check_list(lines,path)
    for i,line in enumerate(lines,1):
        check_text(line,f'{path}[{i}]')


def check_item(item, path, *, classroom):
    required = ('id','priority','teaching') if classroom else ('id',)
    check_object(item,path,required,('answer_space_cm',))
    if not isinstance(item['id'],str) or not CARD_ID.fullmatch(item['id']):
        raise ValueError(f'{path} 题卡 ID 格式无效：{item["id"]!r}')
    space = item.get('answer_space_cm', layout()['answer_space']['default_cm'])
    try:
        check_answer_space(space, f'{path}.answer_space_cm')
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if classroom:
        if item['priority'] not in ('必讲','机动'):
            raise ValueError(f'{path}.priority 须为必讲或机动')
        teaching = item['teaching']
        check_object(teaching,f'{path}.teaching',('intent','questions','pitfall'),('mnemonic',))
        for field in ('intent','pitfall'):
            check_text(teaching[field],f'{path}.teaching.{field}')
        if 'mnemonic' in teaching:
            check_text(teaching['mnemonic'],f'{path}.teaching.mnemonic')
        check_text_list(teaching['questions'],f'{path}.teaching.questions')


def load_spec(path):
    return validate_spec(json.loads(path.read_text(encoding='utf-8')))


def validate_spec(spec):
    check_object(spec,'教案卷单',('title','grade','battle_plan','foundation','modules','homework'),
                 ('duration_minutes','kind','number','show_source'))
    if type(spec.get('show_source', True)) is not bool:
        raise ValueError('show_source 须为布尔值')
    for field in ('title','grade'):
        check_text(spec[field],field,plain=True)
    kind = spec.get('kind','教案')
    if not isinstance(kind,str) or not kind.strip():
        raise ValueError('kind 须为非空字符串')
    number = spec.get('number')
    if number is not None and (type(number) is not int or number < 0):
        raise ValueError('number 须为非负整数')
    duration = spec.setdefault('duration_minutes',120)
    if type(duration) is not int or duration < 1:
        raise ValueError('duration_minutes 须为正整数')
    plan = spec['battle_plan']
    check_object(plan,'battle_plan',('goals','timeline','board','pitfalls'))
    for field in ('goals','board','pitfalls'):
        check_text_list(plan[field],f'battle_plan.{field}')
    check_list(plan['timeline'],'battle_plan.timeline')
    elapsed = 0
    for i,row in enumerate(plan['timeline'],1):
        field = f'battle_plan.timeline[{i}]'
        check_object(row,field,('minutes','activity'))
        if type(row['minutes']) is not int or row['minutes']<1:
            raise ValueError(f'{field}.minutes 须为正整数')
        check_text(row['activity'],f'{field}.activity')
        elapsed += row['minutes']
    if elapsed != duration:
        raise ValueError(f'时间轴合计 {elapsed} 分钟，须等于课时 {duration} 分钟')
    check_list(spec['foundation'],'foundation')
    for i,section in enumerate(spec['foundation'],1):
        field = f'foundation[{i}]'
        check_object(section,field,('title','points'))
        check_text(section['title'],f'{field}.title',plain=True)
        check_text_list(section['points'],f'{field}.points')
    check_list(spec['modules'],'modules')
    for i,module in enumerate(spec['modules'],1):
        field = f'modules[{i}]'
        check_object(module,field,('title','items'))
        check_text(module['title'],f'{field}.title',plain=True)
        check_list(module['items'],f'{field}.items')
        for j,item in enumerate(module['items'],1):
            check_item(item,f'{field}.items[{j}]',classroom=True)
    check_list(spec['homework'],'homework')
    for i,item in enumerate(spec['homework'],1):
        check_item(item,f'homework[{i}]',classroom=False)
    return spec


def rich_paragraph(doc, text, label=''):
    p = doc.add_paragraph()
    if label:
        p.add_run(label+'　').bold = True
    write_runs(p,markup_runs(text),None)
    return p


def heading(doc, text, *, major=False, new_page=False):
    p = doc.add_paragraph(text,style='Heading 2')
    p.runs[0].bold = True
    if major:
        p.runs[0].font.size = Pt(layout()['sizes_pt']['lesson_major'])
        p.paragraph_format.space_before = Pt(layout()['heading']['major_space_before_pt'])
    if new_page:
        p.paragraph_format.page_break_before = True
    return p


def write_plan(doc, plan):
    heading(doc,PLAN,major=True)
    heading(doc,'核心目标')
    for i,line in enumerate(plan['goals'],1):
        rich_paragraph(doc,line,f'{i}.')
    heading(doc,'半场时间轴')
    elapsed = 0
    for row in plan['timeline']:
        end = elapsed + row['minutes']
        rich_paragraph(doc,row['activity'],f'{elapsed}–{end} 分钟')
        elapsed = end
    heading(doc,'核心板书骨架')
    for i,line in enumerate(plan['board'],1):
        rich_paragraph(doc,line,f'{i}.')
    heading(doc,'高频卡点预警')
    for line in plan['pitfalls']:
        rich_paragraph(doc,line,'•')


def write_teaching(doc, teaching):
    heading(doc,'【教学提示】')
    questions = teaching['questions']
    if len(questions) == 3:
        label = '三步追问'
        prompts = '　'.join(f'{number} {text}' for number, text in zip('①②③', questions))
    else:
        label = '课堂追问'
        prompts = '　'.join(f'{number}. {text}' for number, text in enumerate(questions, 1))
    rows = [('选题意图', teaching['intent']), (label, prompts), ('易错坑', teaching['pitfall'])]
    if 'mnemonic' in teaching:
        rows.append(('一句话口诀', teaching['mnemonic']))
    for i, (label, line) in enumerate(rows):
        p = rich_paragraph(doc,line,label)
        p.paragraph_format.keep_with_next = i + 1 < len(rows)
        shade = OxmlElement('w:shd')
        shade.set(qn('w:fill'),layout()['colors']['teaching_shade'])
        p._p.get_or_add_pPr().append(shade)


def render_lesson(spec, items, path, *, teacher, emitted=None, number=None, today=None, warnings=None):
    doc = Document()
    edition = EDITION_NAMES[0 if teacher else 1]
    _,_,title,subtitle,notes = check_header(spec.get('kind','教案'), spec['title'], number, today=today)
    if warnings is not None:
        warnings.extend(note for note in notes if note not in warnings)
    configure(doc,title,edition,subtitle)
    if teacher:
        write_plan(doc,spec['battle_plan'])
    heading(doc,FOUNDATION,major=True,new_page=teacher)
    for section in spec['foundation']:
        heading(doc,section['title'])
        for line in section['points']:
            rich_paragraph(doc,line,'•')
    heading(doc,PRACTICE,major=True,new_page=True)
    number = 0
    sections = [*spec['modules'], {'title':HOMEWORK,'items':spec['homework']}]
    for section in sections:
        homework = section['items'] is spec['homework']
        heading(doc,section['title'],major=homework)
        for item in section['items']:
            card,folder = items[number]
            number += 1
            title = f'第 {number} 题　{card["question_type"]}'
            if teacher and not homework:
                title += f'　【{item["priority"]}】'
            write_question(doc,card,folder,title,
                           answer_space_cm=None if teacher else item.get(
                               'answer_space_cm', layout()['answer_space']['default_cm']),
                           show_difficulty=teacher, show_source=spec.get('show_source', True))
            if teacher:
                write_answer(doc,card,folder)
                if not homework:
                    write_teaching(doc,item['teaching'])
            if emitted is not None:
                emitted.append(card['id'])
    fit_inline_images(doc)
    doc.save(path)


def review_pdf(path, count, classroom, *, teacher):
    footer = r'(?m)^(?:教师全本|学生全本)\s*·\s*第\s*\d+\s*页[ \t]*$'
    pages, images = pdf_page_texts_and_images(path, footer=footer)
    text = '\n'.join(pages)
    range_pattern = re.compile(r'(?m)^[ \t]*第\s*(\d+)\s*题\s*(?:单选|多选|实验|计算|填空)')
    positions = list(range_pattern.finditer(text))
    if [int(x[1]) for x in positions] != list(range(1,count+1)):
        raise ValueError(f'{path.name} 题号不连续或有题缺失')
    protected = re.compile('|'.join(map(re.escape,MARKERS)))
    segments = [text[a.end():b.start()] for a,b in zip(positions,positions[1:])] + [text[positions[-1].end():]]
    for i,segment in enumerate(segments):
        expected = MARKERS[:3 if i<classroom else 2] if teacher else ()
        if tuple(protected.findall(segment)) != expected:
            raise ValueError(f'{path.name} 第 {i+1} 题的答案、解析或教学提示异常')
    if protected.search(text[:positions[0].start()]):
        raise ValueError(f'{path.name} 第一题前出现保留段落标记')
    headings = ([PLAN] if teacher else []) + [FOUNDATION,PRACTICE,HOMEWORK]
    offsets = [text.find(label) for label in headings]
    if -1 in offsets or offsets!=sorted(offsets) or (not teacher and PLAN in text):
        raise ValueError(f'{path.name} 教案分节异常')
    if '作答区' in re.sub(r'\s+','',text):
        raise ValueError(f'{path.name} 残留旧式留白标签')
    return dict(pages=len(pages),questions=count,answers=count if teacher else 0,
                explanations=count if teacher else 0,teaching=classroom if teacher else 0,
                images=images)


def lesson_ids(spec):
    return [item['id'] for module in spec['modules'] for item in module['items']] + [
        item['id'] for item in spec['homework']]


@locked_source
def render_lesson_lock(path, output, soffice, spec=None, *, today=None, new_draft=False, input_spec=None):
    today = paper_date(path, today)
    snapshot = validated_snapshot(path)
    lock, items = snapshot
    if spec is None:
        rendering = lock['resolved_spec'].get('rendering', {})
        if rendering.get('template') != 'lesson':
            raise PackError('LESSON_SPEC_REQUIRED', '该锁没有教案结构，请同时指定 --spec')
        # Locks issued before source headings keep their original appearance.
        spec = dict(validate_spec(rendering['spec']), show_source=rendering.get('show_source', False))
    if lesson_ids(spec) != [card['id'] for card, _ in items]:
        raise PackError('LESSON_ORDER_MISMATCH', '教案卷单题目和顺序须与锁一致')
    for card, _ in items:
        if not card['solution']:
            raise ValueError(f'题卡缺少解析：{card["id"]}')
        for run in all_runs(card_blocks(card)):
            if run['kind'] == 'text' and '$' in run['value']:
                check_text(run['value'], f'题卡 {card["id"]}')

    naming = []
    number = spec.get('number') if spec.get('number') is not None else (lock['pack_number'] or None)

    def render(items, path, teacher, emitted):
        render_lesson(spec, items, path, teacher=teacher, emitted=emitted, number=number,
                      today=today, warnings=naming)

    directory = header_directory(spec.get('kind', '教案'), number, spec['title'], today=today)
    if not new_draft and output is None:
        output = reprint_output(path, lock['student'], directory)
    report = render_locked(path, snapshot, output, soffice, LESSON_EDITIONS, render, directory=directory,
                           rendering=dict(template='lesson', spec=spec), naming=naming, input_spec=input_spec)
    report['duration_minutes'] = spec['duration_minutes']
    return report


def build_lesson(path, output, soffice, student=None, no_record=False, *, number=None, scope=None,
                 today=None):
    spec = load_spec(path)
    ids = lesson_ids(spec)
    if student is not None:
        student = safe_name(student)
    if number is None and student is not None:
        number = 'lesson-' + sha256(json_line([spec['title'], ids]).encode()).hexdigest()[:16]
    with TemporaryDirectory(prefix='lesson-lock-') as temp:
        lock = freeze_draft(ids, Path(temp) / 'pack', theme=spec['title'], student=student,
                            pack_number=number or '', scope=scope, rendering=dict(
                                template='lesson', spec=spec, show_source=spec.get('show_source', True)))
        return render_lesson_lock(lock, output, soffice, today=today, new_draft=True, input_spec=path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec', type=Path, help='教案卷单 JSON')
    parser.add_argument('--lock', type=Path, help='从固定素材和题序重渲染教案')
    parser.add_argument('--output-dir', type=Path, help='默认按学生和卷次放入交付目录，重导默认在锁旁更新')
    parser.add_argument('--student', help='按学生的范围和历史冻结草稿')
    parser.add_argument('--number', help='包号，默认按教案标题与题序生成')
    scope_arguments(parser)
    parser.add_argument('--no-record', action='store_true', help='兼容旧命令，渲染始终为只读草稿')
    parser.add_argument('--soffice', type=Path, help='LibreOffice 可执行文件路径')
    args = parser.parse_args()
    scope = selected_scope(args)
    if args.spec is None and args.lock is None:
        parser.error('请指定 --spec 或 --lock')
    if args.lock and (scope or args.student is not None or args.number is not None):
        parser.error('--lock 使用已锁身份、进度及历史口径')
    try:
        if args.lock:
            spec = load_spec(args.spec) if args.spec else None
            result = render_lesson_lock(args.lock, args.output_dir, args.soffice, spec, input_spec=args.spec)
        else:
            result = build_lesson(args.spec, args.output_dir, args.soffice, args.student, args.no_record,
                                  number=args.number, scope=scope)
    except PackError as exc:
        parser.exit(1, json_line(exc.details) + '\n')
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json_line(result))


if __name__=='__main__':
    main()
