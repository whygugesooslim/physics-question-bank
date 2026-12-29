"""D2 milestone checks against a disposable bank, cards, and practice packs."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document

import _test_setup  # Make sibling tools importable.

import card_store
import build_exam
import check_pack
import init_db
import pack_lock
from pdf_io import pdf_page_texts
from pack_lock import digest, lock_digest, read_lock, validated_snapshot
from profile_rules import V1, V2, level_v2


STUDENT = '测试_虚构学生'
PNG = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
                    '0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082')


def paragraph(value):
    return dict(kind='paragraph', runs=[dict(kind='text', value=value)])


def profile(conn, ident, *, version=V2, math=0, unrated=False, level=None):
    evidence = ('给定运动状态', '确定加速度', '应用运动规律')
    score = (0, 0, 0, 0, math)
    if unrated:
        score = (None,) * 5
        evidence = ('unresolved:input_missing; run_id=fixture', '', '')
    conn.execute('''INSERT INTO question_profiles(question_id, rubric_version, info, insight,
        integration, reasoning_load, math_load, context_role, facts, key_move, after_hint,
        skill_tags_json, derived_tags_json, overall_level, review_status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', ?, 'draft')''',
        (ident, version, *score, None if unrated else 'none', *evidence,
         None if unrated else level or level_v2(*score)))


def question(conn, root, number, family, *, topic='P1', status='complete', kind='计算', math=0,
             rating=V2, image=False, year=None):
    ident = f'Q{number:024x}'
    folder = root / 'cards' / ident
    folder.mkdir(parents=True)
    stem = [paragraph(f'虚构练习 {number}')]
    if image:
        (folder / 'assets').mkdir()
        (folder / 'assets' / 'diagram.png').write_bytes(PNG)
        stem[0]['runs'].append(dict(kind='image', path='assets/diagram.png', sha256=sha256(PNG).hexdigest()))
    content = sha256(ident.encode()).hexdigest()
    card = dict(id=ident, family_id=family, status='ready', question_type=kind, sources=[],
                content_hash=content, topic_code=topic, stem=stem, options=[], parts=[],
                answer=[paragraph('答案为零')], solution=[paragraph('依据给定初态求解')])
    card_path = folder / 'card.json'
    card_path.write_text(json.dumps(card, ensure_ascii=False), encoding='utf-8')
    conn.execute('''INSERT INTO questions(id, family_id, content_hash, topic_code, topic_name,
        question_type, stem_text, has_images, has_solution, card_relpath, solution_source, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'official','ready')''',
        (ident, family, content, topic, topic, kind, f'虚构练习 {number}', image, str(card_path.relative_to(root))))
    conn.execute('''INSERT INTO question_concept_scopes(question_id,scope_status,required_topics_json)
        VALUES (?,?,?)''', (ident, status, json.dumps([topic])))
    if rating is not None:
        profile(conn, ident, version=V1 if rating == V1 else V2, math=math,
                unrated=rating == 'unrated', level='L5' if rating == 'invalid' else None)
    if year:
        conn.execute("INSERT INTO question_sources VALUES (?, '05', '虚构卷.docx', '1', ?, '广东', NULL, 1)",
                     (ident, year))
    return ident


def group(name, count, ids=None, **filters):
    if ids is not None:
        filters['id'] = ids
    return dict(id=name, count=count, filters=filters)


def spec(*groups, **options):
    return dict(schema_version=1, student=STUDENT, theme='虚构专题', pack_number='练习05',
                allowed_topics=['P1'], family_policy='strict', sort='level_asc', seed=17,
                groups=list(groups)) | options


def cli(*args, code='OK'):
    before = sha256(init_db.DB.read_bytes()).digest()
    output = StringIO()
    with redirect_stdout(output):
        status = check_pack.main([str(arg) for arg in args])
    result = json.loads(output.getvalue())
    assert status == (0 if code == 'OK' else 1) and result['code'] == code, result
    assert sha256(init_db.DB.read_bytes()).digest() == before
    return result


def check_revision(conn, root, a, b, extra):
    """Keep moves, changes to retained cards and explicit new requests separate."""
    first, last = root / 'first', root / 'last'
    check_pack.freeze_manual(conn, [a, b], first, theme='改稿对照', pack_number='练习05')
    originals = {}
    for ident, keys in ((a, ['stem', 'solution']), (b, ['answer'])):
        path = root / 'cards' / ident / 'card.json'
        originals[path] = path.read_bytes()
        card = json.loads(originals[path])
        for key in keys:
            card[key].append(paragraph('修订说明'))
        path.write_text(json.dumps(card), encoding='utf-8')
    check_pack.freeze_manual(conn, [b, a, extra], last, theme='修订专题', pack_number='练习06', spaces=4)
    for path, raw in originals.items():
        path.write_bytes(raw)
    args = ('--lock', last / 'pack_lock.json', '--compare', first / 'pack_lock.json')
    with patch.object(check_pack, 'connect', side_effect=AssertionError('改稿对照只读前后快照')):
        report = cli(*args, '--revision-reason', '新增要求=教师追加一题',
                     '--revision-reason', '原稿缺陷=原题缺条件')
        revision = report['revision']
        assert revision['reused_count'] == 2 and not revision['unchanged_positions']
        assert [(m['from'], m['to']) for m in revision['moves']] == [(2, 1), (1, 2)]
        assert revision['added'] == [dict(question_id=extra, position=3)] and not revision['removed']
        assert [(m['question_id'], m['fields']) for m in revision['changed']] == [
            (b, ['answer']), (a, ['prompt', 'solution'])]
        assert revision['layout']['changed_parameters'] == ['number', 'theme', 'spaces']
        assert revision['layout']['after']['status'] == 'unknown'
        assert revision['reasons'] == [dict(kind='新增要求', evidence='教师追加一题'),
                                       dict(kind='原稿缺陷', evidence='原题缺条件')]
        lock, items = validated_snapshot(first / 'pack_lock.json')

        def snapshot(lesson, **part):
            config = {'rendering': dict(template='lesson', spec=lesson)} if lesson is not None else {}
            question = dict(part_id='1', blocks=[paragraph('求位移')]) | part
            pair = (dict(items[0][0], parts=[question]), items[0][1])
            return first / 'pack_lock.json', dict(lock, resolved_spec=config), [pair, items[1]]

        def lesson(space=4, homework=5, note='提示'):
            row = dict(id=a, answer_space_cm=space, teaching=dict(intent=note))
            return dict(title='课堂专题', modules=[dict(items=[row])], homework=[dict(id=b, answer_space_cm=homework)])

        base = snapshot(lesson(), depends_on=[], max_points=1)
        meta = snapshot(lesson(note='新提示'), depends_on=['0'], max_points=2, options=[])
        same = pack_lock.compare_packs(base, meta, None)
        assert not same['changed'] and not same['layout']['changed_parameters']
        for spec in (lesson(space=6), lesson(homework=6)):
            change = pack_lock.compare_packs(base, snapshot(spec, part_id='2'), None)
            assert change['layout']['changed_parameters'] == ['spaces']
            assert change['changed'][0]['fields'] == ['prompt']
        for old in (None, {}):
            assert 'spaces' in pack_lock.compare_packs(snapshot(old), base, None)['layout']['unknown_parameters']
        (first / 'cards' / b / 'assets/diagram.png').write_bytes(b'changed')
        assert cli(*args, code='SNAPSHOT_INVALID')['position'] == 2


def check_delivery_routes(bank, delivery, root, draft, spec, result):
    """Check local delivery from a mounted bank, without using any live delivery path."""
    from shutil import copytree

    link = bank/'交付'
    assert pack_lock.delivery_root(bank) == delivery
    old = link/'_出卷工作稿'/STUDENT/'刷题包_05_20201231'
    copytree(Path(result['output'])/'cards', old/'cards')
    raw = Path(result['lock']).read_bytes()
    (old/'pack_lock.json').write_bytes(raw)
    with patch.object(sqlite3, 'connect', side_effect=AssertionError('旧锁重印不应连接主库')):
        report = draft('--lock', old/'pack_lock.json')
    expected = delivery/STUDENT/'刷题包05_虚构专题_20201231'
    assert Path(report['output']) == expected
    assert Path(report['lock']).read_bytes() == (old/'pack_lock.json').read_bytes() == raw
    assert not (old/'layout_audit.json').exists()
    assert report['files']['student']['pdf']['file'] == expected.name + '_学生版.pdf'
    assert '2020' in Document(expected/report['files']['student']['docx']['file']).paragraphs[1].text

    def reject():
        error = draft('--spec', spec, success=False)
        assert json.loads(error)['code'] == 'DELIVERY_PATH_INVALID', error

    with patch.object(Path, 'home', return_value=root/'其他用户'):
        reject()
    copied = root/'误带配置的副本'
    copytree(bank/'config', copied/'config')
    (copied/'交付').symlink_to(delivery, target_is_directory=True)
    with patch.object(build_exam, 'ROOT', copied), patch.object(pack_lock, 'ROOT', copied):
        reject()
        (copied/'config/delivery_local.json').unlink()
        reject()
        (copied/'交付').unlink()
        assert pack_lock.delivery_root(copied) == copied/'交付'
    local_copy = delivery.parent/bank.name
    error = draft('--spec', spec, '--output-dir', local_copy/'误建', success=False)
    assert json.loads(error)['code'] == 'DELIVERY_PATH_INVALID' and not local_copy.exists()
    wrong = root/'错误目录'
    wrong.mkdir()
    link.unlink()
    reject()
    assert not link.exists()
    link.mkdir()
    reject()
    link.rmdir()
    for target in (wrong, root/'缺失目录', Path('相对目录')):
        link.symlink_to(target, target_is_directory=True)
        reject()
        link.unlink()
    assert not any(wrong.iterdir()) and not (root/'缺失目录').exists()
    link.symlink_to(delivery, target_is_directory=True)
    (delivery/'转向').symlink_to(wrong, target_is_directory=True)
    error = draft('--spec', spec, '--output-dir', link/'转向'/'错卷', success=False)
    assert json.loads(error)['code'] == 'DELIVERY_PATH_INVALID' and not any(wrong.iterdir())
    missing = root/'未挂载'/'物理题库_v2'
    with patch.object(build_exam, 'ROOT', missing):
        reject()
    assert not missing.parent.exists()


def check_source_headings():
    # The scan's internal position can differ from the original exam number.
    source = dict(pool='03', source_file='manifest.json#scan', source_question_no='15')
    prompt = '（2020北京，13，3分）题干内容'
    card = dict(stem=[paragraph(prompt)], source=source)
    label, stem = build_exam.source_heading(card)
    assert label == '2020年北京 · 第13题（原题3分）' and stem == [paragraph('题干内容')]
    assert card['stem'] == [paragraph(prompt)]
    card['stem'] = [paragraph('（2024届江苏部分地区调研，8）题干内容')]
    assert build_exam.source_heading(card)[0] == '2024届江苏部分地区调研 · 第8题'
    card['stem'] = [paragraph('（2024年）题干内容')]
    assert build_exam.source_heading(card) == ('', card['stem'])
    card['source'] = dict(pool='04', source_file='私有目录/综合检测 恒定电流 教师版.docx')
    assert not build_exam.source_heading(card)[0]
    card['source'].update(source_file='私有目录/广州中学高一期中物理试卷（解析版）.docx', year=2025,
                          source_question_no='3')
    assert build_exam.source_heading(card)[0] == '2025年 · 广州中学高一期中 · 第3题'
    for term in ('上', '下'):
        card['source'].update(region='广东', source_file=f'广东省广州市广东广雅中学2024-2025学年高一{term}学期期中物理试卷.docx')
        assert build_exam.source_heading(card)[0] == f'2025年 · 广东广雅中学高一{term}期中 · 第3题'
    card['source'].update(year=2026, source_file='2026年高考广东卷物理高考真题（网络 收集版）.docx')
    assert build_exam.source_heading(card)[0] == '2026年高考广东卷 · 第3题'
    card['source'].update(year=2025, source_file='广东省广州市甲中学下学期高二第二次月考（4月）.docx')
    assert build_exam.source_heading(card)[0] == '2025年 · 广东广州市甲中学高二下4月第二次月考 · 第3题'
    card['source'] = source
    for prefix, expected in (
            ('［浙江2025年6月·14（1）］', '2025年6月浙江 · 第14（1）题'),
            ('［2022湖南，16(2)，8分］', '2022年湖南 · 第16(2)题（原题8分）'),
            ('（2024届北京二中开学考，4）', '2024届北京二中开学考 · 第4题'),
            ('（2024浙江1月，16-Ⅰ，7分）', '2024年浙江1月 · 第16-Ⅰ题（原题7分）'),
            ('［河南南阳一中2026开学考］', '河南南阳一中2026开学考')):
        card['stem'] = [paragraph(prefix + '原题内容')]
        assert build_exam.source_heading(card) == (expected, [paragraph('原题内容')])
        assert card['stem'][0] == paragraph(prefix + '原题内容')
    for prompt in ('［动能2025·7］正文', '（2024年进行的测试）正文', '（2024年专题测试）正文',
                   '［江苏2025·14］', '正文（2024年广东卷考题）'):
        card['stem'] = [paragraph(prompt)]
        assert build_exam.source_heading(card) == ('', card['stem'])


def run(root):
    check_source_headings()
    init_db.DB = root / 'bank.sqlite3'
    card_store.ROOT = root
    with closing(init_db.connect(create=True)) as conn:
        with conn:
            conn.executescript(init_db.SCHEMA)
            conn.execute(init_db.BANK_META)
            conn.execute('INSERT INTO bank_meta VALUES (?,?)', ('active_rubric_version', V2))
            init_db.ensure_student_history_schema(conn)
            conn.execute("INSERT INTO students(student,updated_at,history_status) VALUES (?,'fixture','complete')",
                         (STUDENT,))
            a = question(conn, root, 1, 'f1', year=2026)
            b = question(conn, root, 2, 'f2', math=1, image=True)
            sibling = question(conn, root, 3, 'f1', math=2)
            replacement = question(conn, root, 4, 'f3', math=1)
            outside = question(conn, root, 5, 'f4', topic='P2')
            difficult = question(conn, root, 6, 'f5', math=2)
            unverified = question(conn, root, 7, 'f6', status='partial')
            missing = question(conn, root, 8, 'f7', rating=None)
            v1_only = question(conn, root, 9, 'f8', rating=V1)
            null = question(conn, root, 10, 'f9', rating='unrated')
            invalid = question(conn, root, 11, 'f10', rating='invalid')
            used = question(conn, root, 12, 'old')
            repeat_a = question(conn, root, 13, 'old')
            repeat_b = question(conn, root, 14, 'old')
            result_used = question(conn, root, 15, 'old')
            old_null = question(conn, root, 16, 'old-null', rating='unrated')
            for n in range(100, 205):
                question(conn, root, n, 'paged', kind='实验')
            late = question(conn, root, 205, 'late', kind='实验', math=2)
            conn.executemany('INSERT INTO student_history(student,question_id,pack_number,theme) VALUES (?,?,?,?)',
                             [(STUDENT, ident, '旧包', '虚构历史') for ident in (used, old_null)])
            conn.execute('''INSERT INTO student_results(student,paper_number,question_id,score,max_score,
                status,error_reason,reviewed,recorded_at) VALUES (?,?,?,0,1,'wrong','',0,'fixture')''',
                (STUDENT, '虚构校内卷', result_used))

        def build(raw, name, code='OK', *, options=()):
            request = root / 'spec.json'
            request.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
            response = cli('--spec', request, '--out', root / name, *options, code=code)
            if code == 'OK':
                return read_lock(Path(response['lock']))
            assert not (root / name).exists()
            return response

        def order(lock):
            return [item['question_id'] for item in lock['ordered_items']]

        check_revision(conn, root, a, b, replacement)
        wide = group('wide', 1, [a, b, replacement, outside, difficult, unverified], math_max=1)
        narrow = group('narrow', 1, [a])
        original = build(spec(wide, narrow), 'original')
        assert original['resolved_spec']['rendering']['show_source']
        assert original['ordered_items'][1]['source_snapshot']['year'] == 2026
        hidden = build(spec(narrow, show_source=False), 'hidden')
        assert 'source_snapshot' not in hidden['ordered_items'][0]
        build(spec(narrow, show_source='false'), 'bad-source', 'SPEC_INVALID')
        with conn:
            conn.execute("INSERT INTO question_sources VALUES (?, '04', '匹配卷.docx', '9', 2023, '江苏', NULL, 3)",
                         (a,))
        match = build(spec(group('limited', 1, [a], pool=['04'])), 'matched-source')
        assert match['ordered_items'][0]['source_snapshot']['source_question_no'] == '9'
        match['ordered_items'][0]['source_snapshot']['region'] = '修改'
        assert lock_digest(match) != match['lock_hash']
        # A ranks before the harder wide-only candidate, forcing a reassignment.
        greedy_wide = group('wide', 1, [a, difficult])
        assert order(build(spec(greedy_wide, narrow), 'greedy')) == [difficult, a]
        assert order(original)[1] == a
        # Under strict matching A and its sibling cannot share the family capacity.
        # Retaining the sibling as a candidate makes [B, sibling] feasible.
        representative = build(spec(group('left', 1, [a, b]), group('right', 1, [sibling])), 'representative')
        assert order(representative) == [b, sibling]
        # Keep all 106 candidates for allocation, but only hydrate the two selected rows.
        with patch.object(check_pack.query_bank, 'hydrate_page', wraps=check_pack.query_bank.hydrate_page) as hydrate:
            paged = build(spec(group('experiment', 2, question_types=['实验'])), 'paged')
        assert order(paged)[-1] == late and len(order(paged)) == 2
        assert [row['id'] for call in hydrate.call_args_list for row in call.args[1]] == order(paged)

        shared = build(spec(group('left', 1, [a, sibling], year_min=2026),
                            group('right', 1, [a, sibling], year_min=2026)), 'shared', 'PACK_SHORTAGE')
        assert shared['maximum_fill'] == 1
        assert {item['code'] for item in shared['binding_constraints']} == {'SHARED_CAPACITY'}
        assert shared['relaxation_trials'] == []
        profile_gap = build(spec(group('gaps', 1, [null, v1_only, missing, invalid, unverified])),
                            'profiles', 'PACK_SHORTAGE')
        assert profile_gap['maximum_fill'] == 0
        assert 'profile_availability' not in profile_gap
        assert profile_gap['candidate_counts']['gaps']['scope_summary']['unverified'] == 1
        best_effort = build(spec(group('scope', 1, [unverified, outside]),
                                 scope_mode='best-effort'), 'best-effort')
        assert order(best_effort) == [unverified]
        assert best_effort['resolved_spec']['scope_mode'] == 'best-effort'
        build(spec(group('scope', 1, [outside]), scope_mode='best-effort'), 'outside', 'PACK_SHORTAGE')

        no_scope = spec(narrow)
        del no_scope['allowed_topics']
        build(no_scope, 'no-scope', 'SCOPE_REQUIRED')
        build({'question_type_counts': {'计算': 2}, 'level_counts': {'L1': 2}},
              'margins', 'SPEC_REQUIRES_JOINT_GROUPS')
        build(spec(group('unknown', 1, [a], misspelled=True)), 'bad-filter', 'SPEC_INVALID')
        build(spec(narrow, up_to='P2'), 'conflicting-scope', 'SPEC_INVALID')

        # P1 remains unknown and may be declared, P2 is subsequently recorded as not taught.
        check_pack.freeze_manual(conn, [a], root/'prior', theme='换题范围', student=STUDENT,
                                 pack_number='06', scope={'allowed_topics': ['P1', 'P2']})
        with conn:
            init_db.ensure_student_schema(conn)
            conn.execute("""INSERT INTO student_events
                          (event_id,student,occurred_at,kind,source,raw_text,created_at)
                          VALUES ('progress',?,'2025-01-01','note','manual','未授','2025-01-01')""", (STUDENT,))
            conn.execute("""INSERT INTO student_progress (student,topic_code,status,event_id)
                          VALUES (?,'P2','not_taught','progress')""", (STUDENT,))
        explicit = spec(group('mixed', 1, [outside, a]), allowed_topics=['P1', 'P2'])
        for name, request in (('explicit', explicit), ('prefix', dict(explicit, up_to='P2'))):
            if name == 'prefix':
                del request['allowed_topics']
            mixed = build(request, name)
            assert order(mixed) == [a]
            assert mixed['resolved_spec']['allowed_topics'] == ['P1']
            assert mixed['resolved_spec']['scope_basis'] == {'source': 'explicit', 'not_taught': ['P2']}
        denied = build(dict(explicit, allowed_topics=['P2'], scope_mode='best-effort'),
                       'denied', 'OUT_OF_SCOPE')
        assert denied['not_taught'] == ['P2']
        rejected = cli('--lock', root/'prior/pack_lock.json', '--swap', f'1={outside}',
                       '--out', root/'bad-swap', code='SWAP_INVALID')
        assert rejected['invalid_positions'][0]['code'] == 'OUT_OF_SCOPE'
        assert rejected['invalid_positions'][0]['allowed_topics'] == ['P1']

        repeats = group('repeats', 2, [used, result_used, repeat_a, repeat_b])
        strict = build(spec(repeats), 'strict', 'PACK_SHORTAGE')
        assert strict['maximum_fill'] == 0 and strict['relaxation_trials'][0]['maximum_fill_increase'] == 2
        with conn:
            report = dict(report='fixture/report.json', sources={'demo': dict(unresolved_count=3, sha256='mock')})
            conn.execute("UPDATE students SET history_status='partial',history_report=? WHERE student=?",
                         (json.dumps(report), STUDENT))
        partial = build(spec(repeats, family_policy='prefer_distinct'), 'partial')
        assert partial['history_coverage']['status'] == 'partial'
        assert partial['history_coverage']['unresolved_count'] == 3
        assert partial['history_coverage']['policy'] == 'strict'
        assert order(partial) and set(order(partial)) == {repeat_a, repeat_b}
        assert cli('--lock', root/'partial/pack_lock.json')['history_note'] == '仅排除已知历史'
        known = build(spec(repeats, family_policy='prefer_distinct', history_policy='known-only'), 'known')
        known_cli = build(spec(repeats, family_policy='prefer_distinct', history_policy='strict'), 'known-cli',
                          options=('--history-policy', 'known-only'))
        assert known_cli['resolved_spec'] == known['resolved_spec']
        assert order(known_cli) == order(known)
        assert set(order(known)) == {repeat_a, repeat_b}
        assert known['family_reuse'] == dict(second_pass=True, historical_families={'old': 2}, historical_count=2,
                                             repeated_families={'old': 1}, repeated_count=1)
        assert known['history_coverage']['sources'] == report['sources']
        assert cli('--lock', root/'known/pack_lock.json')['history_note'] == '仅排除已知历史'
        with conn:
            conn.execute("UPDATE students SET history_status='complete',history_report='{}' WHERE student=?",
                         (STUDENT,))
        assert {row[0] for row in conn.execute('SELECT question_id FROM student_history')} == {used, old_null}

        original_dir = root/'original'
        old_path = original_dir/'pack_lock.json'

        def draft(*args, success=True):
            stdout, stderr = StringIO(), StringIO()
            argv = ['build_exam.py', *map(str, args)]
            with patch.object(sys, 'argv', argv), redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    build_exam.main()
                except SystemExit as exc:
                    assert not success and exc.code == 1, stderr.getvalue()
                    return stderr.getvalue()
            assert success, stdout.getvalue()
            return json.loads(stdout.getvalue())

        draft_spec = root/'draft.json'
        draft_spec.write_text(json.dumps(spec(wide, narrow), ensure_ascii=False), encoding='utf-8')
        bank = root/'外置盘/教学题库'
        delivery = root/'工作区/交付'
        bank.mkdir(parents=True)
        delivery.mkdir(parents=True)
        if sys.platform != 'win32':
            (bank/'config').mkdir()
            (bank/'config/delivery_local.json').write_text(json.dumps(
                dict(project_root=str(bank), user_home=str(root), delivery_root=str(delivery))), encoding='utf-8')
            (bank/'交付').symlink_to(delivery, target_is_directory=True)
        else:
            bank, delivery = root, root/'交付'
        stem = f"刷题包05_虚构专题_{date.today():%Y%m%d}"
        with (patch.object(build_exam, 'ROOT', bank), patch.object(pack_lock, 'ROOT', bank),
              patch.object(Path, 'home', return_value=root)):
            result = draft('--spec', draft_spec)
            one_step_dir = Path(result['output'])
            assert one_step_dir == delivery/STUDENT/stem
            for invalid in ('_出卷工作稿/学生/卷子', STUDENT, '其他学生/卷子', f'{STUDENT}/随意命名'):
                error = draft('--spec', draft_spec, '--output-dir', bank/'交付'/invalid, success=False)
                assert json.loads(error)['code'] == 'DELIVERY_PATH_INVALID'
            assert not (one_step_dir.parent/'随意命名').exists()
            assert Path(cli('--lock', bank/'交付'/STUDENT/stem/'pack_lock.json')['lock']) == one_step_dir/'pack_lock.json'
            bad_dir = one_step_dir.parent/'错卷名'
            error = draft('--lock', result['lock'], '--output-dir', bad_dir, success=False)
            assert json.loads(error)['code'] == 'DELIVERY_PATH_INVALID' and not bad_dir.exists()
            pending = one_step_dir.parent/'刷题包05_虚构专题_20201231'/'pack_lock.json'
            assert build_exam.paper_date(pending, None) == date(2020, 12, 31)
            if sys.platform != 'win32':
                check_delivery_routes(bank, delivery, root, draft, draft_spec, result)
        for role, label in build_exam.EXAM_EDITIONS.items():
            for ext in ('pdf', 'docx'):
                assert result['files'][role][ext]['file'] == f'{stem}_{label}.{ext}'
                assert not (one_step_dir / f'{label}.{ext}').exists()
        assert result['pack_number'] == '练习05' and result['number'] == '05'
        one_step, _ = validated_snapshot(result['lock'])
        assert one_step['ordered_items'] == original['ordered_items']
        assert result['ids'] == order(original) and result['recorded'] is False
        for files in result['files'].values():
            doc = Document(one_step_dir / files['docx']['file'])
            sources = [p for p in doc.paragraphs if '2026年广东' in p.text]
            assert len(sources) == 1 and sources[0].style.style_id == 'Heading2'
            assert sources[0].text.startswith('第 2 题') and sources[0].runs[-1].text.startswith('　2026年广东')
            pdf = ''.join(''.join(pdf_page_texts(one_step_dir / files['pdf']['file'])).split())
            assert '2026年广东' in pdf and '出处' not in pdf
        assert Path(result['audit']).is_file()
        # A pre-number lock has only the original text ID, e.g. 练习05.
        original['resolved_spec']['rendering'].pop('number')
        original['spec_hash'] = digest(original['resolved_spec'])
        original['lock_hash'] = lock_digest(original)
        old_path.write_text(json.dumps(original, ensure_ascii=False), encoding='utf-8')
        # A test TMPDIR inside a deployed bank must never route a reprint to its live delivery.
        with patch.object(build_exam, 'ROOT', root), patch.object(pack_lock, 'ROOT', root):
            rendered = draft('--lock', old_path)
        assert (rendered['ids'], rendered['editions'], rendered['recorded']) == (
            result['ids'], result['editions'], False)
        same = cli('--lock', old_path, '--compare', result['lock'])['revision']
        assert same['layout']['before']['pages'] == same['layout']['after']['pages']
        assert same['unchanged_positions'] == [1, 2] and not same['changed']
        assert not same['layout']['changed_parameters']
        for edition in build_exam.EXAM_EDITIONS.values():
            word = f'{stem}_{edition}.docx'
            texts = [p.text for p in Document(one_step_dir/word).paragraphs]
            assert texts[0] == '刷题包 05'
            assert texts == [p.text for p in Document(original_dir/word).paragraphs]
            assert all(f'虚构练习 {int(ident[1:], 16)}' in texts for ident in result['ids']), texts
            pdf = f'{stem}_{edition}.pdf'
            assert pdf_page_texts(one_step_dir/pdf) == pdf_page_texts(original_dir/pdf)
        assert {row[0] for row in conn.execute('SELECT question_id FROM student_history')} == {used, old_null}

        numbered = root/'numbered.json'
        numbered.write_text(json.dumps(dict(explicit, kind='诊断卷', number=7)), encoding='utf-8')
        with patch.object(build_exam, 'ROOT', root), patch.object(pack_lock, 'ROOT', root):
            display = draft('--spec', numbered)
        assert Path(display['output']).name == f'诊断卷07_虚构专题_{date.today():%Y%m%d}'
        assert display['excluded_not_taught'] == ['P2']
        assert read_lock(display['lock'])['resolved_spec']['rendering']['number'] == 7
        for report in (display, draft('--lock', display['lock'], '--output-dir', root/'reprint')):
            assert report['number'] == 7 and report['pack_number'] == '练习05'
            for files in report['files'].values():
                assert files['docx']['file'].startswith('诊断卷07_虚构专题_')
                assert Document(Path(report['output'])/files['docx']['file']).paragraphs[0].text == '诊断卷 07'

        failed_dir = root/'failed-draft'
        failure = draft('--spec', draft_spec, '--output-dir', failed_dir,
                        '--soffice', root/'missing-libreoffice', success=False)
        assert 'missing-libreoffice' in failure
        failed_lock, _ = validated_snapshot(failed_dir/'pack_lock.json')
        assert failed_lock['ordered_items'] == original['ordered_items']
        assert not (failed_dir/'layout_audit.json').exists()

        def swap(value, code='SWAP_INVALID', *, base=old_path):
            return cli('--lock', base, '--swap', value, '--out', root/'new', code=code)

        manifest = original_dir/'archive.json'
        manifest.write_text(json.dumps(dict(student='虚构未登记旧生', number='旧卷01', theme='旧卷',
                                            ids=order(original), version_source='原卷存档', rubric_version=V2,
                                            ordered_items=original['ordered_items'])), encoding='utf-8')
        archived = cli('--import-legacy', manifest, '--rubric-version', V2, '--out', root/'archive')
        with patch.object(check_pack, 'connect', side_effect=AssertionError('旧档校验不应依赖题库')):
            assert cli('--lock', archived['lock'])['lock_hash'] == archived['lock_hash']
            failure = swap(f'1={replacement}', 'LEGACY_LOCK_READ_ONLY', base=archived['lock'])
        assert 'build_exam.py --lock' in failure['message'] and not (root/'new').exists()
        assert draft('--lock', archived['lock'], '--output-dir', root/'old-print')['ids'] == order(original)

        for ident, reason in ((outside, 'OUT_OF_SCOPE'), (a, 'DUPLICATE_QUESTION'),
                              (difficult, 'GROUP_FILTER_MISMATCH')):
            errors = swap(f'1={ident}')['invalid_positions']
            assert any(item['position'] == (2 if ident == a else 1) and item['code'] == reason for item in errors), errors
        assert swap(f'8={a}', 'SWAP_POSITION_INVALID')['position'] == 8

        # Preserve the real image-bearing locked card before moving its directory.
        image_path = root/'representative/pack_lock.json'
        image_lock, items = validated_snapshot(image_path)
        frozen = items[0][1]/'assets/diagram.png'
        live = root/'cards'/b/'assets/diagram.png'
        assert frozen.read_bytes() == PNG and frozen.stat().st_ino != live.stat().st_ino
        live.write_bytes(b'fixture source changed')
        assert validated_snapshot(image_path)[0] == image_lock
        frozen.write_bytes(b'fixture snapshot changed')
        assert cli('--lock', image_path, code='SNAPSHOT_INVALID')['position'] == 1
        frozen.write_bytes(PNG)
        (root/'representative').rename(root/'moved')
        assert cli('--lock', root/'moved/pack_lock.json')['lock_hash'] == image_lock['lock_hash']
        live.write_bytes(PNG)
        assert lock_digest(original | {'layout_audit': {'path': '/tmp/audit'}, 'generated_at': 'fixture'}) == original['lock_hash']
        changed = original | {'ordered_items': [original['ordered_items'][0] | {'family_id': 'edited'},
                                                 original['ordered_items'][1]]}
        assert lock_digest(changed) != original['lock_hash']

        chosen = next(ident for ident in (replacement, b) if ident != order(original)[0])
        with conn:
            conn.execute('UPDATE bank_meta SET value=? WHERE key=?', (V1, 'active_rubric_version'))
            profile(conn, chosen, version=V1, math=1)
        assert cli('--lock', old_path)['rubric_version'] == V2
        errors = swap(f'1={chosen}')['invalid_positions']
        assert [(item['position'], item['question_id'], item['code']) for item in errors] == [(2, a, 'PROFILE_MISSING')]
        with conn:
            profile(conn, a, version=V1)
            conn.execute("UPDATE questions SET family_id='f1-revised' WHERE id=?", (a,))
            conn.execute("INSERT INTO question_sources VALUES (?, '04', '补充出处.docx', '1', 2026, '广东', NULL, 1)",
                         (a,))
        changed_card_path = root/'cards'/a/'card.json'
        changed_card = json.loads(changed_card_path.read_text(encoding='utf-8'))
        changed_card.update(family_id='f1-revised', sources=[{'source_file': '补充出处.docx'}])
        changed_card_path.write_text(json.dumps(changed_card, ensure_ascii=False), encoding='utf-8')
        swapped = swap(f'1={chosen}', 'OK')
        revision = swapped['revision']
        assert revision['unchanged_positions'] == [2] and not revision['changed']
        assert revision['removed'] == [dict(question_id=order(original)[0], position=1)]
        assert revision['added'] == [dict(question_id=chosen, position=1)]
        assert revision['reasons'] == [dict(kind='未知')]
        new = read_lock(Path(swapped['lock']))
        assert order(new) == [chosen, a] and new['rubric_version'] == V1
        assert new['pack_id'] != original['pack_id'] and new['lock_hash'] != original['lock_hash']
        assert new['spec_hash'] == original['spec_hash'] == digest(original['resolved_spec'])
        new_last, old_last = new['ordered_items'][1], original['ordered_items'][1]
        assert new_last['family_id'] != old_last['family_id']
        assert new_last['card_render_digest'] == old_last['card_render_digest']
        assert read_lock(old_path) == original
        fields = ('pack_id', 'student', 'pack_number', 'theme', 'rubric_version', 'spec_hash', 'lock_hash')
        with conn:
            conn.execute('''INSERT INTO packs (pack_id, student, pack_number, theme, rubric_version,
                spec_hash, lock_hash, lock_json, audit_json, adopted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (*(original[key] for key in fields), old_path.read_text(encoding='utf-8'),
                 '{"fixture":true}', '2026-01-01 00:00:00'))
        swap(f'1={chosen}', 'PACK_ALREADY_ADOPTED')


if __name__ == '__main__':
    with TemporaryDirectory(prefix='pack-selection-') as temp:
        run(Path(temp).resolve())
    print('D2 pack selection regression passed')
