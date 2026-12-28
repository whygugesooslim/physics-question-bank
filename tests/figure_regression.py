"""Verify visible figures, option conflicts and audit failures in memory."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import docx
from PIL import Image

import _test_setup  # Make sibling tools importable.
from build_exam import configure, export_pdfs
from card_content import block_text, has_content, has_prompt
from ingest_docx import embedded_choice, has_figures, missing_figure_reference, paragraph
from ingest_pdf import _crop_start, line_packets, parse_pdf
from init_db import config
from omml import omml
from pack_audit import _inspect_docx, _inspect_pdf


def png(color):
    stream = BytesIO()
    Image.new('RGB', (50, 50), color).save(stream, format='PNG')
    return stream.getvalue()


def write_import_pair(base):
    # A raised numerator on question 2 must stay out of question 1.
    paper = docx.Document()
    configure(paper, '计算练习', '学生版')
    paper.add_paragraph('一、计算题')
    paper.add_paragraph('1．汽车以 20 m/s 匀速行驶，求 5 s 内的路程。')
    row = paper.add_paragraph('2．物体由静止做匀加速直线运动，位移满足 ')
    row._p.append(docx.oxml.parse_xml(omml(r'x=\frac{1}{2}at^{2}', 11.5, strict=True)))
    row.add_run('，求其前 3 s 内的位移，加速度为 4 m/s²。')
    paper.save(base / 'questions.docx')
    answer = docx.Document()
    configure(answer, '参考答案', '答案版')
    for line in ('1．100 m', '【解析】路程等于速度大小与时间的乘积。', '2．18 m', '【解析】代入位移公式。'):
        answer.add_paragraph(line)
    answer.save(base / 'answers.docx')


def check_pdf_import(base):
    path = base / 'questions.pdf'
    task = (path, 'PDF', config()['topics'][0], path.name, {}, (base / 'answers.pdf', 'answers.pdf'), 2)
    cards, assets, stats = parse_pdf(task)
    assert stats['recognized'] == stats['paired_answers'] == 2
    assert all(c['source_visual'] and c['solution_visual'] and c['status'] == 'incomplete' for c in cards)
    first, second = (''.join(map(block_text, c['stem'])).replace(' ', '') for c in cards)
    assert first.endswith('路程。') and 'x=' in second and '学生版' not in second, (first, second)
    visual = cards[0]['source_visual'][0]['runs'][0]
    with Image.open(BytesIO(assets[Path(visual['path']).name])) as img:
        # No stray numerator or partial characters from the next question.
        assert img.crop((0, img.height - 2, img.width, img.height)).convert('L').getextrema()[0] > 220
    _, packets = line_packets(path)
    start = next(i for i, p in enumerate(packets) if p['position'] == cards[1]['source']['index_position'])
    assert _crop_start(packets, start) <= min(p['bbox'][1] for p in packets[start:])


def check():
    diagram, solution = png('navy'), png('green')
    run = dict(kind='image', sha256=sha256(diagram).hexdigest())
    label = paragraph([dict(kind='text', value='如图所示，读出刻度。')])
    card = dict(id='Q1', question_type='实验', stem=[label], options=[], parts=[],
                answer=[paragraph([dict(kind='image', sha256=sha256(solution).hexdigest())])],
                solution=[], source_visual=[paragraph([run])])
    assert not has_figures(card) and missing_figure_reference(card)
    assert not has_figures(card | dict(stem=[paragraph([run | dict(conversion='ole_preview')])]))
    table = dict(kind='table', rows=[[[[run]]]])
    equation = dict(kind='omml', text='F=ma')
    assert has_content([table]) and has_content([paragraph([equation])])
    assert has_prompt([], [dict(blocks=[label])])
    assert not has_prompt([], [dict(blocks=[], options=[dict(blocks=[label])])])
    assert not has_prompt([label], [dict(blocks=[label]), dict(blocks=[])])
    assert not has_content([paragraph([dict(kind='text', value=s)]) for s in ('见', '解析。')])
    none = dict(blocks=[paragraph([dict(kind='text', value='无')])])
    opt = dict(label='A', blocks=[table])
    assert has_prompt([label], [dict(blocks=[label], options=[none])], [none, opt])
    for value in ('待补', '待核'):
        bad = dict(blocks=[paragraph([dict(kind='text', value=value)])])
        assert not has_prompt([label], [], [opt, bad])
        assert not has_prompt([label], [dict(blocks=[label], options=[bad])])
    assert has_content([paragraph([dict(kind='text', value='无摩擦，速度略大于零。')])])
    pending = dict(kind='text', value='待 补。')
    assert not has_content([paragraph([pending, equation])])
    assert not has_content([paragraph([pending, run])])
    assert not has_content([paragraph([pending]), table])
    assert not has_content([dict(kind='table', rows=[[[[]], [[]]]])])
    example = card | dict(parts=[dict(blocks=[paragraph([run])], options=[opt])])
    assert has_figures(example) and not missing_figure_reference(example)
    assert has_figures(card | dict(options=[opt]))
    key = [paragraph([dict(kind='text', value='C')])]
    prompt = [paragraph([dict(kind='text', value='正确的是（  ） A.甲 B.乙 C.丙 D.丁')])]
    assert embedded_choice(card | dict(stem=prompt, answer=key))
    image_choices = [paragraph([dict(kind='text', value='正确的是（  ）'), run])]
    assert embedded_choice(card | dict(stem=image_choices, answer=key))
    assert not embedded_choice(example | dict(stem=prompt, answer=key))
    assert not embedded_choice(card | dict(answer=key, stem=[
        paragraph([dict(kind='text', value='按顺序填空____ A.甲 B.乙 C.丙 D.丁')])]))

    def word(first, second, student=True):
        document = docx.Document()
        document.add_heading('第 1 题  实验', level=2)
        for raw in first:
            document.add_picture(BytesIO(raw))
        document.add_heading('第 2 题  实验', level=2)
        for raw in second:
            document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0].add_run().add_picture(BytesIO(raw))
        out = BytesIO()
        document.save(out)
        failures = []
        _, counts = _inspect_docx(out.getvalue(), student, [1, 2], failures.append, [card, example])
        return failures, counts

    assert word([], [diagram, diagram]) == ([], [0, 2])
    assert word([solution], [diagram, diagram, solution], False) == ([], [1, 3])
    assert '第 2 题' in word([diagram], [diagram])[0][0]
    assert '答案或解析' in word([solution], [diagram, diagram])[0][0]

    with TemporaryDirectory(prefix='physics-figure-') as tmp:
        base = Path(tmp)
        document = docx.Document()
        document.add_heading('第 1 题  实验', level=2)
        document.add_paragraph('实验题和填空题将答案填在题目横线上。读取图中小车的位置。')
        document.add_picture(BytesIO(diagram))
        document.save(base / 'figure.docx')
        write_import_pair(base)
        export_pdfs(None, base, base, ('figure', 'questions', 'answers'))
        raw = (base / 'figure.pdf').read_bytes()
        check_pdf_import(base)
    errors, warnings = [], []
    report = _inspect_pdf(raw, '学生版', [(1, '实验')], [1], True, errors.append, warnings.append)
    assert report['images_by_question'] == [1] and not errors and not warnings, (report, errors, warnings)
    _inspect_pdf(raw, '学生版', [(1, '实验')], [2], True, errors.append, warnings.append)
    assert 'PDF 仅显示' in errors[0]


if __name__ == '__main__':
    check()
    print('figure_regression: OK')
