"""Verify visible figures, option conflicts and audit failures in memory."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import docx
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from build_exam import export_pdfs
from ingest_docx import embedded_choice, has_figures, missing_figure_reference, paragraph
from pack_audit import _inspect_docx, _inspect_pdf


def png(color):
    stream = BytesIO()
    Image.new('RGB', (50, 50), color).save(stream, format='PNG')
    return stream.getvalue()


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
    opt = dict(label='A', blocks=[table])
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
        export_pdfs(None, base, base, ('figure',))
        raw = (base / 'figure.pdf').read_bytes()
    errors, warnings = [], []
    report = _inspect_pdf(raw, '学生版', [(1, '实验')], [1], True, errors.append, warnings.append)
    assert report['images_by_question'] == [1] and not errors and not warnings, (report, errors, warnings)
    _inspect_pdf(raw, '学生版', [(1, '实验')], [2], True, errors.append, warnings.append)
    assert 'PDF 仅显示' in errors[0]


if __name__ == '__main__':
    check()
    print('figure_regression: OK')
