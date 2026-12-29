"""Regress query and strict Word publication in a throwaway workspace."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from docx.oxml import parse_xml

from _test_setup import IGNORE_LOCAL, ROOT
from omml import M_NS


BROKEN_ROOT = (f'<m:oMath {M_NS}><m:rad><m:deg/><m:e><m:r><m:t>[</m:t></m:r></m:e></m:rad>'
               '<m:r><m:t>3]m</m:t></m:r></m:oMath>')


def check_formulas():
    from ingest_docx import paragraph
    from merge_solutions import formula_issue
    from omml import mdelim, mr, mrad, msub, msup, omml

    table = dict(kind='table', rows=[[[[dict(kind='omml', xml=BROKEN_ROOT)]]]])
    card = dict(stem=[], parts=[dict(blocks=[], options=[dict(blocks=[table])])], answer=[], solution=[])
    assert '题面公式待核' in formula_issue(card)
    assert '答案公式待核' in formula_issue(dict(card, parts=[], answer=[table]))
    proof = paragraph([dict(kind='text', value=r'票价 $5。')])
    expression = paragraph([dict(kind='text', value=r'速度比 $\sqrt{\frac{x^2}{y^2}}$，半径比 $\sqrt[3]{\frac mn}$。')])
    valid = dict(card, parts=[], solution=[proof, expression])
    assert not formula_issue(valid)
    with patch('omml.omml', side_effect=AssertionError()):
        assert '解析公式待核' in formula_issue(valid)
    for raw, expected in ((omml(r'\sqrt{x=}'), '等号'), (omml(r'\sqrt{\sum_{i=1}^{n}i^2}'), None),
                          (f'<m:oMath {M_NS}><m:f><m:num><m:r><m:t>1</m:t></m:r></m:num>'
                           '<m:den><m:ctrlPr/></m:den></m:f></m:oMath>', '分母'),
                          (f'<m:oMath {M_NS}><m:r><m:t>kg\\cdot m</m:t></m:r></m:oMath>', '残留')):
        block = paragraph([dict(kind='omml', xml=raw)])
        issue = formula_issue(dict(valid, solution=[block]))
        assert (expected in (issue or '')) if expected else issue is None

    # Reconstruct the former malformed XML independently of the LaTeX parser.
    power = msup(mr('u'), mr('2'))
    odd_fence = mdelim(mr('3u') + msup(mr('）'), mr('2')) + power, end='')
    for expr, expected in (
            (msup(mr('m', upright=True), mr('3/mol')), '单位分母'),
            (msup(mr('m', upright=True), mr('2/s^2')), '字面上标'),
            (msub(mr('x'), mr('mathrm') + mr('±')), '下标'),
            (mr('kg\\') + mr('cdot m'), '残留'),
            (mrad(odd_fence), '运算符'),
            (mrad(msup(mdelim(mr('3u')), mr('2')) + power), None)):
        block = paragraph([dict(kind='omml', xml=f'<m:oMath {M_NS}>{expr}</m:oMath>')])
        issue = formula_issue(dict(valid, answer=[block]))
        assert (expected in (issue or '')) if expected else issue is None

    def inline(value):
        return formula_issue(dict(valid, solution=[paragraph([dict(kind='text', value=value)])]))

    for expr in ('$v^2t$', '$v_0t$'):
        assert '花括号' in inline(expr)
    for expr in (r'E_{mathrm{pm}}', r'\mathrm{kg}', r'$\mathrm{kg}', r'$x$ 后接 $\mathrm{kg}'):
        assert '美元符号' in inline(expr)
    for expr in ('$v^{2}t+v_{0}t$', r'$x^{3/2}m^{t/\tau}m^{2/s}$', r'$x^{\frac{3}{2}}$',
                 r'$E_{\mathrm{pm}}$', r'$\mathrm{m^2/s^2}$', '票价 $5', '$x^{2.5}$'):
        assert not inline(expr), expr
    fig = dict(kind='image')
    for label, expected in [('（3）\\', True), ('（3）', False), ('图中斜线 \\ 表示反射面', False)]:
        block = paragraph([dict(kind='text', value=label), fig])
        assert bool(formula_issue(dict(valid, answer=[block]))) is expected


def check_unit_stops():
    from io import BytesIO
    from zipfile import ZipFile
    from ingest_docx import Source, card_identity, paragraph, rich_text
    from merge_solutions import formula_issue

    doc = Document()
    with ZipFile(BytesIO(), 'w') as z:
        source = Source(z, {})

        def extract(*pieces, prefix='加速度为8.5 m/s', tail='求时间'):
            p = doc.add_paragraph(prefix)
            for text in pieces:
                p.add_run(text).font.superscript = True
            if tail:
                p.add_run(tail)
            source.issues.clear()
            return source.runs(p._p)

        for parts in [('2.',), ('2', '．'), ('2', '。')]:
            runs = extract(*parts)
            stop = parts[-1][-1]
            assert runs[1] == dict(kind='text', value='2', style=dict(align='superscript'))
            assert runs[2] == dict(kind='text', value=stop) and not source.issues
            clean = extract('2', tail=stop+'求时间')
            assert card_identity([paragraph(runs)], [], []) == card_identity([paragraph(clean)], [], [])
        assert extract('2.', tail='')[-1] == dict(kind='text', value='.')
        for tail in ('5', ' 5秒', '..', '…', '5×10'):
            runs = extract('2.', tail=tail)
            assert runs[1]['value'] == '2.' and not source.issues
        assert extract('2.', prefix='10')[1]['value'] == '2.'
        assert extract('2.5')[1]['value'] == '2.5'
        runs = extract('2.', tail='，计算时间')
        assert rich_text(runs).endswith('2.，计算时间') and source.issues
        # Previously extracted shards still go through the publication check.
        for tail in ('求时间', ',计算时间'):
            old = [runs[0], runs[1], dict(kind='text', value=tail)]
            assert '单位平方' in formula_issue(dict(stem=[paragraph(old)], parts=[], answer=[], solution=[]))


def check_word_classification():
    from ingest_docx import make_card, paragraph

    def text(value):
        return paragraph([dict(kind='text',value=value)])

    case = dict(section='非选择题', question=[text('某小组用电阻箱测量待测电阻。'),text('（1）连接电路并调节电阻箱。'),
                                              text('（2）记录读数并计算电阻。')],
                answer=[text('（1）见图（2）5 Ω')], solution=[text('按等效电阻法测量。')],
                issues=[],multi=False,source_no='12',position=12,year=2026,region='广东',star=None)
    topic = dict(code='P10',name='恒定电流')
    experiment = make_card(case,'04','原卷解析版.docx',topic)
    assert experiment['question_type']=='实验' and experiment['solution_source']=='official'
    choice = dict(case, section='实验题', answer=[text('AC')],
                  question=[text('A、B两物体做圆周运动，正确的是（  ）'),
                            text('A. 甲 B. 乙 C. 丙 D. 丁')])
    parsed = make_card(choice,'04','分类汇编.docx',topic)
    assert parsed['question_type']=='多选' and parsed['stem']==choice['question'][:1]
    assert [option['label'] for option in parsed['options']]==list('ABCD')
    mechanical = make_card(dict(case,question=[text('实验室内一个小球由静止释放。'),text('（1）求末速度。')]),
                           '04','原卷解析版.docx',topic)
    assert mechanical['question_type']=='计算'
    pending = make_card(case,'04','试卷_AI生成解析.docx',topic)
    assert pending['solution_source']=='missing' and pending['status']=='incomplete'
    assert pending['pending_solution']==case['solution'] and not pending['solution']
    for field, value in [('question', '待补'), ('answer', '待核'), ('solution', '见原卷评分解答。')]:
        parsed = make_card(dict(case, **{field:[text(value)]}), '04', '原卷解析版.docx', topic)
        assert parsed['status'] == 'incomplete', field


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def write_jsonl(path, rows):
    path.write_text(''.join(json.dumps(r, ensure_ascii=False)+'\n' for r in rows))


def make_docx(path, questions):
    doc = Document()
    doc.add_paragraph('一、单选题')
    for number, (stem, options, answer, explanation) in enumerate(questions, 1):
        doc.add_paragraph(f'{number}．{stem}')
        doc.add_paragraph(' '.join(f'{letter}．{option}' for letter, option in zip('ABCD', options)))
        doc.add_paragraph(f'【答案】{answer}')
        if explanation:
            doc.add_paragraph(f'【解析】{explanation}')
    doc.save(path)


def profile(ident):
    return dict(question_id=ident, part_id='', rubric_version='4d-v1', info=1, insight=2,
                integration=1, reasoning_load=2, math_load=1, context_role='functional',
                facts='小球在匀强场中运动', key_move='选择受力平衡作为判据',
                after_hint='列出两个力并比较方向', skill_tags=['回归复合场平衡'],
                overall_level='L3', review_status='reviewed')


def check_interrupted_publication(root):
    import card_store
    import init_db
    import ready_merge
    from ingest_docx import digest, make_card, paragraph, write_card

    shard = root/'shard'
    raw = (ROOT/'tests/fixtures/vision/scans/question.png').read_bytes()
    image = paragraph([dict(kind='image', path='assets/figure.png', sha256=digest(raw))])
    records = []
    for n in (1, 2):
        case = dict(section='填空题', question=[paragraph([dict(kind='text', value=f'第{n}组求加速度。')])],
                    answer=[paragraph([dict(kind='text', value='2')])], solution=[image],
                    issues=[], multi=False, source_no=str(n), position=n, year=2026, region='广东', star=None)
        card = make_card(case, '04', '模拟卷.docx', dict(code='P1', name='直线运动'))
        ident = card['id']
        write_card(card, {'figure.png':raw}, shard)
        records.append(dict(question_id=ident, card_relpath=f'{ident}/card.json', source=card['source']))
    write_jsonl(shard/'cards.jsonl', records)
    ids = [record['question_id'] for record in records]
    write_jsonl(shard/'profiles.jsonl', [dict(profile(key), rubric_version='4d-v2', overall_level='L4') for key in ids])

    def publish(preview=False):
        return ready_merge.merge_ready([shard], {}, [shard/'profiles.jsonl'], [], preview=preview)

    def concurrent_write(card, assets, destination):
        if card['id'] == ids[0]:
            assert write_card(card, assets, destination)
        return write_card(card, assets, destination)

    with (patch.object(init_db, 'DB', root/'test.sqlite3'), patch.object(ready_merge, 'ROOT', root),
          patch.object(card_store, 'ROOT', root)):
        with init_db.connect(create=True) as db:
            db.executescript(init_db.SCHEMA)
            db.execute(init_db.BANK_META)
            db.execute("INSERT INTO bank_meta VALUES('active_rubric_version','4d-v2')")
        folder = root/'cards'/ids[0]
        # The first installation belongs to another writer. Only the second is ours.
        with (patch.object(ready_merge, 'write_card', concurrent_write),
              patch.object(ready_merge, 'record_source', side_effect=RuntimeError('interrupt'))):
            try:
                publish()
            except RuntimeError as exc:
                assert str(exc) == 'interrupt'
            else:
                raise AssertionError('未模拟提交前中断')
        assert list((root/'cards').iterdir()) == [folder]
        with init_db.connect(readonly=True) as db:
            assert db.execute('SELECT COUNT(*) FROM questions').fetchone()[0] == 0
        original = (folder/'card.json').stat()
        for path in (folder/'extra', folder/'assets/extra', folder/'assets/figure.png', folder/'card.json'):
            before = path.read_bytes() if path.exists() else None
            path.write_bytes(b'corrupted')
            for preview in (True, False):
                try:
                    publish(preview)
                except ValueError as exc:
                    assert '待发布题卡' in str(exc), exc
                else:
                    raise AssertionError(f'未拒绝冲突目录 {path}')
                assert path.read_bytes() == b'corrupted' and not (root/'cards'/ids[1]).exists()
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        assert publish(True)['new_cards'] == 2
        # RAISE(ROLLBACK) releases SQLite's write lock before Python receives the error.
        with init_db.connect() as db:
            db.execute("""CREATE TRIGGER interrupted BEFORE INSERT ON question_sources
                          BEGIN SELECT RAISE(ROLLBACK, 'auto-rollback'); END""")
        try:
            publish()
        except sqlite3.IntegrityError as exc:
            assert 'auto-rollback' in str(exc)
        else:
            raise AssertionError('SQLite 未自动回滚')
        with init_db.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM questions').fetchone()[0] == 0
            db.execute('DROP TRIGGER interrupted')
        assert all((root/'cards'/key/'assets/figure.png').read_bytes() == raw for key in ids)
        assert publish()['new_cards'] == 2
        assert (folder/'card.json').stat().st_ino == original.st_ino
        assert publish()['sources_added'] == 0


def main():
    assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'
    check_word_classification()
    check_formulas()
    check_unit_stops()
    with TemporaryDirectory(prefix='physics-interrupted-') as temporary:
        check_interrupted_publication(Path(temporary).resolve())
    with TemporaryDirectory(prefix='physics-ready-word-') as temporary:
        box = Path(temporary)
        for directory in ('tools','config'):
            shutil.copytree(ROOT/directory, box/directory, ignore=IGNORE_LOCAL)
        for directory in ('cards','db','shards','sources'):
            (box/directory).mkdir()
        path = box/'db/physics_bank.sqlite3'
        with sqlite3.connect(path) as db, sqlite3.connect(
                (ROOT/'db/physics_bank.sqlite3').as_uri()+'?mode=ro', uri=True) as live:
            live.backup(db)
            # Both the recall comparison and the Word fixtures use V1 profiles.
            db.execute("UPDATE bank_meta SET value='4d-v1' WHERE key='active_rubric_version'")

        def run(tool, *args):
            process = subprocess.run([sys.executable, f'tools/{tool}.py', *args], cwd=box,
                                     check=True, capture_output=True, text=True)
            return json.loads(process.stdout)

        def snapshot():
            with sqlite3.connect(path) as db:
                return tuple(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in (
                    'questions', 'question_sources', 'question_profiles'))

        db_before = path.read_bytes()
        base = snapshot()
        qargs = ('--topic','P11','--insight-min','2','--math-max','1','--limit','1000','--json')
        full = run('query_bank', *qargs)
        keywords = run('query_bank', *qargs, '--keyword','复合场')
        skills = run('query_bank', *qargs, '--skill','复合场')
        union = run('query_bank', *qargs, '--keyword','复合场','--skill','复合场','--unique-family')
        recall = {r['family_id'] for r in keywords+skills}
        assert len(recall) > len({r['family_id'] for r in keywords})
        assert {r['family_id'] for r in union} == recall
        assert all(any('复合场' in t for t in json.loads(r['skill_tags_json'])) for r in skills)
        unique = run('query_bank', *qargs, '--unique-family')
        first = {}
        for row in full:
            first.setdefault(row['family_id'],row)
        assert unique == list(first.values()) and len(unique) < len(full)
        assert run('query_bank', *qargs, '--unique-family','--limit','8') == unique[:8]

        options = ('保持平衡','向右偏转','向上偏转','立即停止')
        seed = ('验收样卷蓝色小球进入匀强电磁场，哪项描述正确？', options, 'A', '电场力和磁场力抵消。')
        make_docx(box/'sources/seed.docx',[seed])
        # Keep the duplicate and the conflict in separate sources to exercise both outcomes.
        make_docx(box/'sources/duplicate.docx',[seed])
        make_docx(box/'sources/batch.docx',[
            (seed[0], options, 'B', '分析参考答案差异。'),
            ('验收样卷橙色小球保持速度，哪项描述正确？', options, 'A', '两力大小相等、方向相反。'),
            ('验收样卷黄色小球保持速度，哪项描述正确？', options, 'A', '合力为零。'),
            ('验收样卷紫色小球保持速度，哪项描述正确？', options, 'A', None),
            ('验收样卷白色小球保持速度，哪项描述正确？', options, 'A', None),
        ])
        broken = box/'sources/broken.docx'
        make_docx(broken,[('验收样卷黑色小球的速度大小为多少？', options, 'A', '合力为零。')])
        document = Document(broken)
        document.paragraphs[2]._p.append(parse_xml(BROKEN_ROOT))
        document.save(broken)
        for name in ('seed','batch','duplicate','broken'):
            run('ingest_docx', '--pool','04','--source-root','sources','--shard',f'shards/{name}',
                '--allow-pending-topics',f'sources/{name}.docx')
        before_stage = run('merge_cards','--ready-only','--preview','shards/seed')
        assert before_stage['outcomes'] == {'needs_review':1}
        assert '主板块待核' in before_stage['items'][0]['issues']
        assert path.read_bytes() == db_before and not list((box/'cards').iterdir())

        def by_number(name):
            return {int(r['source']['source_question_no']):r['question_id']
                    for r in lines(box/f'shards/{name}/cards.jsonl')}

        def inputs(name, topics, profiled, solutions=()):
            folder = box/f'shards/{name}'
            (folder/'topics.json').write_text(json.dumps(dict.fromkeys(topics,'P11')))
            write_jsonl(folder/'reviewed_profiles.jsonl',[profile(q) for q in profiled])
            command = [f'shards/{name}', '--topics', str(folder/'topics.json'),
                       '--profiles', str(folder/'reviewed_profiles.jsonl')]
            if solutions:
                write_jsonl(folder/'solutions.jsonl',solutions)
                command += ['--solutions', str(folder/'solutions.jsonl')]
            return command

        rejected, = by_number('broken').values()
        for mode in (['--preview'], []):
            result = run('merge_cards', *inputs('broken',[rejected],[rejected]), *mode)
            assert result['outcomes'] == {'needs_review':1} and '题面公式待核' in result['items'][0]['issues'][0]
            assert snapshot() == base and not list((box/'cards').iterdir())
        original, = by_number('seed').values()
        seed_args = inputs('seed',[original],[original])
        assert run('merge_cards',*seed_args)['outcomes'] == {'new_ready':1}
        card_path = box/'cards'/original/'card.json'
        card_before = card_path.read_bytes()
        with sqlite3.connect(path) as db:
            live_before = db.execute('SELECT * FROM questions WHERE id=?',(original,)).fetchone()

        assert run('merge_cards','--ready-only','--preview','shards/duplicate')['outcomes'] == {'attach_source':1}
        assert run('merge_cards','--ready-only','shards/duplicate')['outcomes'] == {'attach_source':1}
        assert run('merge_cards','--ready-only','shards/duplicate')['outcomes'] == {'already_attached':1}
        batch = by_number('batch')
        assert batch[1] == original and len(batch) == 5
        explanation = ['两力平衡，合力为零。'] + [f'第 {n} 步的方向判据。' for n in range(1, 11)]
        batch_args = inputs('batch',[batch[n] for n in (2,3,4,5)], [batch[n] for n in (2,4,5)],
                            [dict(question_id=batch[5], answer_matched=True,
                                  derived_answer='A', solution_blocks=explanation)])
        before_preview = path.read_bytes()
        preview = run('merge_cards', *batch_args, '--preview')
        assert path.read_bytes() == before_preview
        assert preview['outcomes'] == {'new_ready':2,'answer_conflict':1,'needs_review':2}, preview
        report = run('merge_cards', *batch_args)
        assert report['items'] == preview['items']
        results = {r['question_id']:r for r in report['items']}
        assert 'PROFILE_MISSING: 缺少 4d-v1 整题画像' in results[batch[3]]['issues']
        assert '解析缺失' in results[batch[4]]['issues']
        assert card_path.read_bytes() == card_before
        assert snapshot() == (base[0]+3, base[1]+4, base[2]+3)
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT * FROM questions WHERE id=?',(original,)).fetchone() == live_before
            assert db.execute('SELECT status,solution_source FROM questions WHERE id=?',(batch[5],)).fetchone() == (
                'ready','ai_verified')
            assert db.execute("SELECT count(*) FROM questions WHERE status!='ready'").fetchone()[0] == 0
            assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert {p.name for p in (box/'cards').iterdir()} == {original,batch[2],batch[5]}
        published = json.loads((box/'cards'/batch[5]/'card.json').read_text(encoding='utf-8'))
        assert len(published['solution']) == len(explanation)
        assert run('merge_cards', *batch_args)['sources_added'] == 0
        assert snapshot() == (base[0]+3, base[1]+4, base[2]+3)
        print(json.dumps(dict(query=dict(all=len(full), unique=len(unique), keyword=len(keywords),
                                        skill=len(skills), combined=len(union)),
                              batch=report['outcomes'], duplicate='attach_source', retry='already_attached',
                              ready_only=True, preview_readonly=True),ensure_ascii=False))


if __name__ == '__main__':
    main()
