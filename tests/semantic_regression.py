"""Verify semantic ranking, hard-filter order and offline fallback in an isolated bank."""
from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from _test_setup import IGNORE_LOCAL, ROOT
import build_semantic_index as semantic
import card_store
import init_db
from build_concepts import read_vocab, sync_vocab
from build_semantic_index import bigrams, fts5_available
from init_db import BANK_META, SCHEMA

FIRST_LAW = 'P3.newtons_first_law'
ROWS = [
    # Name, topic, level, type, stem, scope, required topics
    ('momentum', 'P7', 'L3', '计算', '碰撞中动量守恒', 'complete', ['P7']),
    ('electric', 'P9', 'L3', '计算', '匀强电场中的粒子', 'complete', ['P9']),
    ('board', 'P2', 'L3', '计算', '粗糙木板和滑块', 'complete', ['P2']),
    ('board_best', 'P2', 'L3', '计算', '木板 木板 木板 木板 木板 木板', 'complete', ['P2']),
    ('board_two', 'P2', 'L3', '计算', '光滑细杆和木板', 'complete', ['P2']),
    ('board_late', 'P11', 'L3', '计算', '木板 木板 木板', 'complete', ['P11']),
    ('board_easy', 'P2', 'L1', '计算', '木板 木板 木板', 'complete', ['P2']),
    ('board_experiment', 'P2', 'L3', '实验', '木板 木板 木板', 'complete', ['P2']),
    ('board_unverified', 'P2', 'L3', '计算', '木板 木板 木板', 'unverified', []),
    ('board_cross', 'P2', 'L3', '计算', '木板 木板 木板', 'complete', ['P2', 'P11']),
    ('alias', 'P3', 'L3', '单选', '乘客随着公共汽车前行', 'complete', ['P3']),
    ('alias_decoy', 'P3', 'L3', '单选', '惯性 惯性 惯性 惯性', 'complete', ['P3']),
    ('options', 'P1', 'L2', '单选', '哪种仪器可用于本实验', 'complete', ['P1']),
    ('inline', 'P1', 'L2', '单选', '选择器材\nA . 真空管\nB. 酒精灯', 'complete', ['P1']),
]
IDS = {row[0]: f'Q{index:024x}' for index, row in enumerate(ROWS, 1)}
LEGACY_CASES = (
    ('--id', IDS['board'], '--id', IDS['board_two'], '--json'),
    ('--id', IDS['board'], '--up-to', 'P6', '--json', '--with-meta'),
    ('--id', IDS['board']),
)
# Recorded from the pre-semantic query CLI on this fixture.
LEGACY_SHA256 = (
    '116b2c38e064173f76bc0f82aa33500ea3d0826f935d57f5c3d3e6dc0b062558',
    'bde9b0b45d5c334b6b0630bdfe1dbfc7b46622b1e0eb649928f787e1cedb8fe5',
    '40d61f66b18e5d1a2d2393940742af4dee03eb268c53e1521ef8452498564ea8',
)


def legacy_shape(output, args):
    """Project current query output onto the format used by the recorded digests."""
    output = output.replace(b'\r\n', b'\n')
    if '--json' in args:
        data = json.loads(output)
        for item in data['items'] if isinstance(data, dict) else data:
            assert item.pop('rubric_version') == '4d-v1'
            assert item.pop('family_algo_version') == 'legacy'
        return (json.dumps(data, ensure_ascii=False, indent=2)+'\n').encode()
    assert '4d-v1 · ' in output.decode() and '（推理 1，数学 1）' in output.decode()
    return output.replace('4d-v1 · '.encode(), b'').replace('（推理 1，数学 1）'.encode(), b'')


def seed(root, db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(SCHEMA)
        db.execute(BANK_META)
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v1')")
        sync_vocab(db, read_vocab()[0])
        for name, topic, level, kind, stem, status, required in ROWS:
            ident = IDS[name]
            relpath = f'cards/{ident}/card.json'
            active = f'cards/{ident}/revisions/current/card.json' if name == 'options' else relpath
            db.execute("""
                INSERT INTO questions(id,family_id,content_hash,topic_code,topic_name,question_type,
                    stem_text,has_images,has_solution,card_relpath,status,created_at)
                VALUES (?,?,?,?,?,?,?,0,0,?,'ready','2026-01-01 00:00:00')
            """, (ident, IDS['board'] if name == 'board_best' else ident, ident, topic, topic, kind, stem, active))
            db.execute("""
                INSERT INTO question_profiles (question_id,rubric_version,info,insight,integration,reasoning_load,
                    math_load,context_role,facts,key_move,after_hint,skill_tags_json,derived_tags_json,overall_level,
                    review_status)
                VALUES (?,'4d-v1',1,2,1,1,1,'none','','','','[]','[]',?,'reviewed')
            """, (ident, level))
            db.execute("""
                INSERT INTO question_concept_scopes (question_id,scope_status,required_topics_json)
                VALUES (?,?,?)
            """, (ident, status, json.dumps(required)))
            if name != 'inline':
                for path, word in ((relpath, '旧版量筒'), (active, '新版光电门')) if active != relpath else (
                    (active, ''),):
                    dest = root/path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    blocks = [dict(kind='paragraph', runs=[dict(kind='text', value=word)])] if word else []
                    # The active option is in a subpart.
                    dest.write_text(json.dumps(dict(id=ident, parts=[dict(options=[dict(blocks=blocks)])]),
                                               ensure_ascii=False), encoding='utf-8')
        db.execute("""
            INSERT INTO question_concepts (question_id,concept_id,role,confidence)
            VALUES (?,?,'primary','reviewed')
        """, (IDS['alias'], FIRST_LAW))
        db.execute("""
            INSERT INTO student_history (student,question_id,pack_number,theme)
            VALUES ('学生',?,'1','测试')
        """, (IDS['board'],))
        db.executemany("""
            INSERT INTO question_sources VALUES (?,'04','例卷','1',?,NULL,NULL,1)
        """, [(IDS['board'], 2026), (IDS['board_best'], 2024), (IDS['board_two'], 2025)])


def cli(root, tool, *args, force=False):
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    env.pop('PHYSICS_SEMANTIC_FORCE_PYTHON', None)
    if force:
        env['PHYSICS_SEMANTIC_FORCE_PYTHON'] = '1'
    return subprocess.run([sys.executable, f'tools/{tool}.py', *args],
                          cwd=root, env=env, capture_output=True, check=True)


def test_queries(root, force):
    def query(text, *args, limit=5):
        result = cli(root, 'query_bank', '--semantic', text, '--json', '--with-meta',
                     '--limit', str(limit), *args, force=force)
        if force:
            assert '纯 Python bigram BM25' in result.stderr.decode()
        elif fts5_available():
            assert not result.stderr
        return json.loads(result.stdout)

    assert query('动量')['items'][0]['id'] == IDS['momentum']
    # A positive shortlist must preserve all ties, counts and zero-score fallback rows.
    from query_bank import semantic_candidates
    pool = {str(i): 1.0 for i in range(40)}
    assert set(semantic_candidates(dict(pool, absent=0.0), 1)) == set(pool)
    assert not semantic_candidates(pool, 41)
    for args in ((), ('--unique-family',), ('--offset', '1'), ('--topic', 'P2'), ('--up-to', 'P6')):
        expected = query('木板', *args, limit=1)
        plain = cli(root, 'query_bank', '--semantic', '木板', '--limit', '1', *args, force=force)
        assert f"共命中 {expected['total']} 题" in plain.stdout.decode()
        compact = cli(root, 'query_bank', '--semantic', '木板', '--limit', '1', '--json', *args, force=force)
        assert json.loads(compact.stdout) == expected['items']
    assert query('电场')['items'][0]['id'] == IDS['electric']
    assert query('木板')['items'][0]['id'] in {IDS[name] for name in IDS if name.startswith('board')}
    assert query('惯性')['items'][0]['id'] == IDS['alias']
    assert query('惯性', '--term', '惯性')['semantic_matches'] == 1
    assert query('新版光电门')['items'][0]['id'] == IDS['options']
    assert query('酒精灯')['items'][0]['id'] == IDS['inline']
    assert query('水银柱', '--id', IDS['options'])['semantic_matches'] == 0
    assert query('量筒', '--id', IDS['options'])['semantic_matches'] == 0

    filters = ('--up-to', 'P6', '--level', 'L3', '--type', '计算', '--sort', 'year_desc')
    assert json.loads(cli(root, 'query_bank', '--json', '--limit', '1', *filters).stdout)[0]['id'] == IDS['board']
    full = query('木板', *filters)
    ids = [row['id'] for row in full['items']]
    assert ids[0] == IDS['board_best']
    assert set(ids) == {IDS['board'], IDS['board_best'], IDS['board_two']}
    assert all(row['scope_status'] == 'complete' for row in full['items'])
    assert full['total'] == full['semantic_matches'] == 3
    assert full['scope_summary'] == dict(eligible=3, out_of_scope=4, unverified=1)
    ordered = query('木板', *filters, '--unique-family')
    assert [row['id'] for row in ordered['items']] == [IDS['board_best'], IDS['board_two']]
    page = query('木板', *filters, '--unique-family', '--offset', '1', limit=1)
    assert page['items'] == ordered['items'][1:] and page['total'] == page['semantic_matches'] == 2
    empty = query('木板', *filters, '--unique-family', '--offset', '99')
    assert empty['items'] == [] and empty['semantic_matches'] == 2
    allowed = ('--allowed-topic', 'P2', '--type', '计算', '--level', 'L3', '--student', '学生')
    assert [row['id'] for row in query('木板', *allowed)['items']] == [IDS['board_two']]
    assert query('动量', '--up-to', 'P6', '--id', IDS['momentum'])['items'] == []


def test_card_recovery(root):
    db_path = root/'db/physics_bank.sqlite3'
    index = db_path.with_name('semantic_index.sqlite3')
    active = root/f"cards/{IDS['options']}/revisions/current/card.json"
    hidden = active.rename(active.with_suffix('.saved'))
    cli(root, 'build_semantic_index')
    with closing(sqlite3.connect(index)) as sidecar:
        missing = json.loads(sidecar.execute("SELECT value FROM metadata WHERE key='missing_cards'").fetchone()[0])
    assert set(missing) == {active.relative_to(root).as_posix(), f"cards/{IDS['inline']}/card.json"}
    # On an unchanged revision only the two missing paths may need a filesystem probe.
    probes = []
    is_file = Path.is_file

    def probe(path):
        if path.is_relative_to(root/'cards'):
            probes.append(path.relative_to(root).as_posix())
        return is_file(path)

    with (closing(sqlite3.connect(db_path)) as db, patch.object(Path, 'is_file', probe),
          patch.object(semantic, 'read_card', side_effect=AssertionError('unexpected card read')),
          patch.object(semantic, 'corpus_digest', side_effect=AssertionError('unexpected corpus scan'))):
        assert IDS['inline'] in semantic.semantic_scores(db, '酒精灯', False)
        assert sorted(probes) == sorted(missing)
    hidden.rename(active)
    restored = cli(root, 'query_bank', '--semantic', '光电门', '--json', '--limit', '1')
    assert '已恢复' in restored.stderr.decode() and json.loads(restored.stdout)[0]['id'] == IDS['options']
    cli(root, 'build_semantic_index')
    inline = root/f"cards/{IDS['inline']}/card.json"
    inline.parent.mkdir()
    block = dict(kind='paragraph', runs=[dict(kind='text', value='游标卡尺')])
    inline.write_text(json.dumps(dict(id=IDS['inline'], options=[dict(blocks=[block])])), encoding='utf-8')
    restored = cli(root, 'query_bank', '--semantic', '游标卡尺', '--json', '--limit', '1', force=True)
    assert '已恢复' in restored.stderr.decode() and json.loads(restored.stdout)[0]['id'] == IDS['inline']
    cli(root, 'build_semantic_index')
    assert '过期' not in cli(root, 'query_bank', '--semantic', '游标卡尺').stderr.decode()


def test_bank_binding(base):
    from build_exam import load_items, render_word
    from check_env import report_paths
    from check_pack import freeze_manual
    from pack_lock import PackError, delivery_root, validated_snapshot
    from pack_selection_regression import paragraph, question

    a, b, lock = base/'甲库', base/'乙库', base/'只读重印'
    for root, word in ((a, '烧杯'), (b, '秒表')):
        (root/'db').mkdir(parents=True)
        with closing(sqlite3.connect(root/'db/alternate.sqlite3')) as db, db:
            db.executescript(SCHEMA)
            db.execute(BANK_META)
            db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v2')")
            ident = question(db, root, 1, 'family', image=root == b)
            db.execute("UPDATE questions SET stem_text='器材 A. 量筒 B. 弹簧秤'")
            file = root/'cards'/ident/'card.json'
            card = json.loads(file.read_bytes())
            card['options'] = [dict(label='A', blocks=[paragraph(word)])]
            file.write_text(json.dumps(card), encoding='utf-8')

    path = b/'db/alternate.sqlite3'
    other = a/'db/alternate.sqlite3'
    default_index = path.with_name('semantic_index.sqlite3')
    default_index.write_bytes(b'default bank index')
    with patch.object(card_store, 'ROOT', a), patch.object(init_db, 'DB', path):
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('ATTACH DATABASE ? AS other', (other.as_uri()+'?mode=ro',))
            assert init_db.bank_root(db.cursor()) == b
            with redirect_stderr(StringIO()):
                assert ident in semantic.semantic_scores(db, '秒表', False)
                assert not semantic.semantic_scores(db, '烧杯', False)
            report = semantic.build_index()
            assert Path(report['index']) == b/'db/alternate.sqlite3.semantic_index.sqlite3'
            assert default_index.read_bytes() == b'default bank index'
            assert not list((a/'db').glob('*semantic_index.sqlite3'))
            with patch.object(semantic, 'read_card', side_effect=AssertionError('expected cached options')):
                assert ident in semantic.semantic_scores(db, '秒表', False)
                assert not semantic.semantic_scores(db, '烧杯', False)
            with redirect_stdout(StringIO()) as output:
                report_paths(db)
            for value in (ROOT, path, b/'cards', report['index'], delivery_root(ROOT), '4d-v2',
                          sys.executable, sys.base_prefix):
                assert str(value) in output.getvalue()
            [(loaded, folder)] = load_items(db, [ident], set())
            assert loaded['options'] == card['options'] and folder == b/'cards'/ident
            freeze_manual(db, [ident], lock, theme='归属验证', pack_number='01')
            for target in (':memory:', base/'loose.sqlite3'):
                with closing(sqlite3.connect(target)) as loose, redirect_stderr(StringIO()):
                    db.backup(loose)
                    assert ident in semantic.semantic_scores(loose, '量筒', False)
                    assert not semantic.semantic_scores(loose, '烧杯', False)
                    with TestCase().assertRaisesRegex(ValueError, '题卡目录'):
                        load_items(loose, [ident], set())
                    with TestCase().assertRaisesRegex(PackError, '题卡目录'):
                        freeze_manual(loose, [ident], base/'invalid', theme='无根目录')
                    assert not (base/'invalid').exists()
    a.rename(base/'offline-a')
    b.rename(base/'offline-b')
    _, items = validated_snapshot(lock/'pack_lock.json')
    render_word(items, '归属验证', base/'offline.docx', False, number=1)
    with ZipFile(base/'offline.docx') as archive:
        xml = archive.read('word/document.xml').decode()
        assert '秒表' in xml and '烧杯' not in xml and any(p.startswith('word/media/') for p in archive.namelist())


def main():
    assert list(bigrams('动量守恒')) == ['动量', '量守', '守恒']
    assert list(bigrams('力；ELISA 0.5 × Ω')) == ['力', 'elisa', '0d5', 'symd7', 'ω']
    with TemporaryDirectory(prefix='physics-semantic-') as folder:
        root = Path(folder).resolve()
        (root/'tools').mkdir()
        (root/'db').mkdir()
        for tool in ('init_db', 'profile_rules', 'card_store', 'build_concepts', 'build_semantic_index', 'query_bank',
                     'student_identity'):
            shutil.copyfile(ROOT/f'tools/{tool}.py', root/f'tools/{tool}.py')
        shutil.copytree(ROOT/'config', root/'config', ignore=IGNORE_LOCAL)
        db_path = root/'db/physics_bank.sqlite3'
        seed(root, db_path)
        index = db_path.with_name('semantic_index.sqlite3')
        baseline = [cli(root, 'query_bank', *args).stdout for args in LEGACY_CASES]
        assert tuple(sha256(legacy_shape(output, args)).hexdigest()
                     for output, args in zip(baseline, LEGACY_CASES, strict=True)) == LEGACY_SHA256
        index.write_bytes(b'not an SQLite database')
        for args, original in zip(LEGACY_CASES, baseline):
            unchanged = cli(root, 'query_bank', *args, force=True)
            assert unchanged.stdout == original and unchanged.stderr == b''
            empty = cli(root, 'query_bank', '--semantic', '？！…', *args)
            assert empty.stdout == original and empty.stderr == b''
        before = db_path.read_bytes()
        for _ in range(2):
            result = json.loads(cli(root, 'build_semantic_index').stdout)
            assert result['source_rows'] == len(ROWS) and result['bytes'] == index.stat().st_size
        assert db_path.read_bytes() == before
        test_queries(root, force=False)
        test_queries(root, force=True)

        # Upgrade only the disposable database. A normal index build stays read-only.
        upgraded = json.loads(cli(root, 'build_semantic_index', '--enable-revision').stdout)
        revision = upgraded['corpus_revision']
        assert revision and upgraded['rubric_version'] == '4d-v1'
        with closing(sqlite3.connect(db_path)) as db:
            token = lambda: db.execute("SELECT value FROM bank_meta WHERE key='corpus_revision'").fetchone()[0]
            db.execute("UPDATE questions SET stem_text='回滚测试'")
            assert token() != revision
            db.rollback()
            assert token() == revision
        # Student records share the same SQLite file and do not alter the corpus.
        query = ('--semantic', '碰撞', '--json', '--with-meta')
        unchanged = cli(root, 'query_bank', *query)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO students(student, updated_at) VALUES ('新学生','2026-01-02')")
        indexed = cli(root, 'query_bank', *query)
        assert indexed.stdout == unchanged.stdout and indexed.stderr == unchanged.stderr
        assert '过期' not in indexed.stderr.decode()
        test_card_recovery(root)

        # With no FTS5 table, automatically take the Python route without the test flag.
        with closing(sqlite3.connect(index)) as sidecar, sidecar:
            if fts5_available():
                sidecar.execute('DROP TABLE semantic_fts')
            sidecar.execute("UPDATE metadata SET value='false' WHERE key='fts5'")
        offline = cli(root, 'query_bank', '--semantic', '木板', '--json', '--limit', '1')
        assert '纯 Python bigram BM25' in offline.stderr.decode()
        assert json.loads(offline.stdout)[0]['id'] == IDS['board_best']

        # Each change is made against a current index, to exercise staleness separately.
        card = root / f"cards/{IDS['options']}/revisions/next/card.json"
        card.parent.mkdir()
        card.write_text(json.dumps(dict(id=IDS['options'], parts=[dict(options=[dict(blocks=[
            dict(kind='paragraph', runs=[dict(kind='text', value='频闪照相机')])
        ])])]), ensure_ascii=False), encoding='utf-8')
        changes = (
            ('UPDATE questions SET card_relpath=? WHERE id=?',
             (card.relative_to(root).as_posix(), IDS['options']), '频闪照相机', 'options'),
            ("UPDATE question_profiles SET key_move=? WHERE question_id=? AND rubric_version='4d-v1'",
             ('多普勒效应', IDS['electric']), '多普勒效应', 'electric'),
            ("INSERT INTO question_concepts (question_id,concept_id,role,confidence) VALUES (?,?,'primary','reviewed')",
             (IDS['momentum'], FIRST_LAW), '牛顿第一定律', None),
        )
        for sql, params, description, expected in changes:
            cli(root, 'build_semantic_index')
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute(sql, params)
            fresh = cli(root, 'query_bank', '--semantic', description, '--json', '--limit', '1')
            assert '过期' in fresh.stderr.decode()
            if expected:
                assert json.loads(fresh.stdout)[0]['id'] == IDS[expected]

        cli(root, 'build_semantic_index')
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('UPDATE questions SET stem_text=? WHERE id=?', ('真空镊子', IDS['electric']))
        fresh = cli(root, 'query_bank', '--semantic', '真空镊子', '--json', '--limit', '1')
        assert '过期' in fresh.stderr.decode() and json.loads(fresh.stdout)[0]['id'] == IDS['electric']
        test_bank_binding(root/'dual')

    print('semantic bigrams, alias and option recall, byte compatibility, strict filters, pagination and Python BM25 passed')


if __name__ == '__main__':
    main()
