"""Exercise the history CLI against synthetic databases with the actual old DDL."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from _test_setup import IGNORE_LOCAL, ROOT

import card_store
import history_migration
import init_db
from history_migration import _complete_text_stem, backup_database, history_coverage, migrate_history
from init_db import BANK_META, PACKS_TABLE, _BANK_SCHEMA

STUDENT = '虚构甲'
PACK = ' 0007 '
USED_AT = '2001-01-02 03:04:05'
RECORDED_AT = '2001-02-03 04:05:06'
TEXT_ID = f'Q{97:024x}'
TEXT_PATH = Path('cards') / TEXT_ID / 'revisions' / 'fixture' / 'card.json'
LEGACY_STUDENTS = """
CREATE TABLE students (
 student TEXT PRIMARY KEY,
 grade TEXT NOT NULL DEFAULT '',
 level TEXT NOT NULL DEFAULT '',
 progress TEXT NOT NULL DEFAULT '',
 target TEXT NOT NULL DEFAULT '',
 notes TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL
);
"""


def question(db, ident, digest, stem, kind='单选'):
    db.execute('''INSERT INTO questions
        (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
         has_images,has_solution,card_relpath,status)
        VALUES (?,'family-fixture',?,'P1','运动',?,?,0,0,'fixture','incomplete')''',
               (ident, digest, kind, stem))


def locator(db, ident, path):
    db.execute('INSERT INTO question_sources VALUES (?,?,?,?,?,?,?,?)',
               (ident, '04', path, '007', 2000, '广东', None, 7))


def fixture(box):
    target = box / 'db/physics_bank.sqlite3'
    source = box / 'legacy.sqlite'
    second = box / 'other.sqlite'
    target.parent.mkdir()
    for path in (target, source, second):
        with sqlite3.connect(path) as db:
            db.executescript(_BANK_SCHEMA)
            db.execute('DROP TABLE students')
            db.execute(LEGACY_STUDENTS)
    with sqlite3.connect(target) as db:
        db.execute(BANK_META)
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v2')")
        db.execute('INSERT INTO students (student,grade,notes,updated_at) VALUES (?,?,?,?)',
                   (STUDENT, '高二', '原有档案', USED_AT))
        for i in range(1, 102):
            question(db, TEXT_ID if i == 97 else f'Q{i}', f'hash-{i}', f'完整题面 {i}',
                     '计算' if i in (97, 98, 101) else '单选')
        db.execute('UPDATE questions SET card_relpath=? WHERE id=?', (TEXT_PATH.as_posix(), TEXT_ID))
        locator(db, TEXT_ID, '甲校/完整旧卷.docx')
        locator(db, 'Q98', '甲校/完整旧卷.docx')
        db.execute("UPDATE questions SET stem_text='完整题面 97' WHERE id='Q101'")
        locator(db, 'Q101', '乙校/完整旧卷.docx')
    with sqlite3.connect(source) as db:
        # The source can have history even when the profile table has no row.
        for i in range(1, 101):
            ident = f'Q{i}' if i <= 95 or i == 99 else f'old-{i}'
            if i != 100:
                digest = f'hash-{i}' if i <= 96 else f'legacy-hash-{i}'
                stem = f'完整题面 {i}' if i != 98 else '不同题面'
                question(db, ident, digest, stem, '计算' if i in (97, 98) else '单选')
            if i in (97, 98):
                locator(db, ident, '甲校/完整旧卷.docx')
            db.execute('INSERT INTO student_history VALUES (?,?,?,?,?)',
                       (STUDENT, ident, PACK, '旧主题', USED_AT))
        db.execute('INSERT INTO student_results VALUES (?,?,?,?,?,?,?,?,?)',
                   (STUDENT, '0003', 'old-96', 1.5, 4, 'partial', '旧错因', 1, RECORDED_AT))
    with sqlite3.connect(second) as db:
        db.execute('INSERT INTO students (student,updated_at) VALUES (?,?)', ('旧档别名', USED_AT))
        db.executemany('INSERT INTO student_history VALUES (?,?,?,?,?)',
                       [(STUDENT, 'Q1', PACK, '另一来源的冲突主题', USED_AT),
                        ('旧档别名', 'Q2', '另一包', '另一来源', USED_AT)])
    return target, source, second


def check_text_fallback(box, source, migrate):
    # The target index has has_images=0 in every case. Only the active revision changes.
    path = box / TEXT_PATH
    path.parent.mkdir(parents=True)
    text = dict(kind='text', value='完整题面 97')
    line = dict(kind='paragraph', runs=[text])
    card = dict(id=TEXT_ID, question_type='计算', stem=[line], options=[], parts=[])
    option = dict(label='A', blocks=[line])
    for revision in (
        None,
        dict(card, stem=[dict(line, runs=[text, dict(kind='image', conversion='ole_preview')])]),
        dict(card, stem=[dict(line, runs=[dict(kind='omml', text=text['value'])])]),
        dict(card, options=[option]),
        dict(card, stem=[], parts=[dict(blocks=[line], options=[option])]),
        dict(card, stem=[dict(line, runs=[dict(text, value='索引未同步')])]),
    ):
        if revision:
            path.write_text(json.dumps(revision), encoding='utf-8')
        check = migrate(source, '--dry-run', 'guard')
        unresolved = {row['row']['question_id']: row['reason'] for row in check['unresolved']}
        assert '索引题干不足' in unresolved['old-97'], unresolved
    mapping = box / 'confirm-97.json'
    mapping.write_text(json.dumps({source.as_uri(): {'questions': {
        'old-97': {'target': TEXT_ID, 'evidence': '核对原卷与现库整题'}
    }}}), encoding='utf-8')
    check = migrate(source, '--dry-run', 'guard', '--mapping', mapping)
    assert all(row['row']['question_id'] != 'old-97' for row in check['unresolved'])
    # Solution images have no bearing on text-only prompt matching.
    card['solution'] = [dict(line, runs=[dict(kind='image')])]
    path.write_text(json.dumps(card), encoding='utf-8')
    with closing(sqlite3.connect(box/'db/physics_bank.sqlite3')) as bound:
        assert _complete_text_stem(bound, TEXT_ID, str(TEXT_PATH), '完整题面 97')
    with patch.object(card_store, 'ROOT', box), closing(sqlite3.connect(':memory:')) as unbound:
        assert not _complete_text_stem(unbound, TEXT_ID, str(TEXT_PATH), '完整题面 97')


def check_paper_numbers(root):
    source, target = root/'scores.sqlite', root/'destination.sqlite'

    def adopt(db, number):
        db.executescript(PACKS_TABLE)
        lock = dict(student=STUDENT, pack_number=number, ordered_items=[dict(position=1, question_id='Q1')])
        db.execute('INSERT INTO packs VALUES (?,?,?,?,?,?,?,?,?,?)',
                   ('pack', STUDENT, number, '主题', '4d-v2', 'spec', 'lock', json.dumps(lock), '{}', USED_AT))

    with closing(sqlite3.connect(source)) as db, db:
        db.executescript(_BANK_SCHEMA)
        db.execute('CREATE TABLE packs(lock_json TEXT)')  # Old table without adoption keys.
        db.executemany('INSERT INTO student_history VALUES (?,?,?,?,?)', [
            (STUDENT, 'Q2', number, '旧记录', USED_AT) for number in ('01', '02', '03')])
        db.executemany('INSERT INTO student_results VALUES (?,?,?,NULL,NULL,?,?,?,?)', [
            (student, number, ident, 'wrong', '', 0, RECORDED_AT) for student, number, ident in (
                (STUDENT, '01', 'Q1'), (STUDENT, '01', 'Q2'), ('虚构乙', '01', 'Q2'),
                (STUDENT, '02', 'Q2'), (STUDENT, '03', 'Q2'))])
    with closing(sqlite3.connect(target)) as db:
        db.executescript(_BANK_SCHEMA)
        adopt(db, '01')
        with db:
            for ident in ('Q1', 'Q2'):
                question(db, ident, ident, ident)
        def run(apply):
            with db:
                return migrate_history(db, database=target, root=root, source=source,
                                       mapping=None, report=root/'score-report', apply=apply)

        assert len(run(False)['unresolved']) == 2
        with closing(sqlite3.connect(source)) as old, old:
            old.execute('DROP TABLE packs')
            adopt(old, '02')
        dry = run(False)
        assert not db.execute('SELECT 1 FROM student_results').fetchone()
        result = run(True)
        assert result['unresolved'] == dry['unresolved']
        assert len(result['unresolved']) == 4
        assert {(r['table'], r['row'].get('paper_number') or r['row'].get('pack_number'))
                for r in result['unresolved']} == {
                    (table, number) for table in ('student_history', 'student_results') for number in ('01', '02')}
        assert db.execute('SELECT pack_number,question_id FROM student_history').fetchall() == [('03', 'Q2')]
        assert {tuple(row) for row in db.execute('SELECT student,paper_number,question_id FROM student_results')} == {
            (STUDENT, '01', 'Q1'), ('虚构乙', '01', 'Q2'), (STUDENT, '03', 'Q2')}
        assert result['students'][STUDENT]['status'] == 'partial'
        assert next(iter(run(False)['sources'].values()))['existing'] == 4


def check_recovery(root):
    check = TestCase()
    path = root / 'db' / '待核 #1.sqlite3'
    with patch.object(init_db, 'DB', path):
        path.parent.mkdir(parents=True)
        for state in ('missing', 'empty', 'other'):
            if state == 'empty':
                path.touch()
            elif state == 'other':
                with closing(sqlite3.connect(path)) as db:
                    db.execute('CREATE TABLE questions(id TEXT PRIMARY KEY)')
            original = path.read_bytes() if path.exists() else None
            for readonly in (False, True):
                with check.assertRaises((ValueError, sqlite3.Error)):
                    init_db.connect(readonly=readonly)
            if state == 'other':
                with check.assertRaises(ValueError):
                    init_db.initialize()
            assert (path.read_bytes() if path.exists() else None) == original
        path.unlink()
        init_db.initialize()
        with closing(init_db.connect()) as db, db:
            db.execute("INSERT INTO students(student,updated_at) VALUES ('虚构甲','首次写前')")

    folder = path.parent / 'history_backups'
    folder.mkdir()
    for days in range(1, 34):
        (folder / f'{path.name}.{date.today()-timedelta(days=days)}.sqlite3').touch()
    other = folder/'other.2020-01-01.sqlite3'
    other.touch()
    with patch.object(history_migration, '_install_backup', wraps=history_migration._install_backup) as install:
        with ThreadPoolExecutor(max_workers=6) as pool:
            targets = list(pool.map(backup_database, [path] * 6))
        assert len(set(targets)) == install.call_count == 1
    target = targets[0]
    assert other.exists() and len(list(folder.glob(f'{path.name}.*.sqlite3'))) == 30
    original = target.read_bytes()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE students SET updated_at='后续变更'")
    with patch.object(history_migration, '_valid_backup', side_effect=AssertionError('重复全库检查')):
        backup_database(path)
    (folder / f'.{path.name}.lock').unlink()
    backup_database(path)  # A prior version may have left a valid snapshot without a stamp.
    assert target.read_bytes() == original
    wrong = root / 'other.sqlite3'
    with closing(sqlite3.connect(wrong)) as db:
        db.execute('CREATE TABLE unrelated(x)')
    for damaged in (b'', b'invalid', wrong.read_bytes(), original[:len(original)//2]):
        target.write_bytes(damaged)
        backup_database(path)
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as saved:
            assert saved.execute('SELECT updated_at FROM students').fetchone() == ('后续变更',)
        assert any(p.read_bytes() == damaged for p in folder.glob(f'{target.name}.damaged-*'))
    target.write_bytes(b'keep')
    with patch.object(history_migration, '_valid_backup', return_value=False), check.assertRaises(ValueError):
        backup_database(path)
    assert target.read_bytes() == b'keep' and not list(folder.glob('*.tmp'))

    legacy = path.parent / 'legacy.sqlite3'
    with closing(sqlite3.connect(legacy)) as db:
        db.executescript(_BANK_SCHEMA)
    with patch.object(init_db, 'DB', legacy):
        init_db.initialize()
        with closing(init_db.connect(readonly=True)) as db:
            assert not init_db.student_upgrade_needed(db, packs=True)
    before, = folder.glob('legacy.sqlite3.*.sqlite3')
    with closing(sqlite3.connect(before.as_uri() + '?mode=ro', uri=True)) as db:
        assert init_db.student_upgrade_needed(db, packs=True)


def check_name_mapping(root):
    source = root / 'names.sqlite'
    with closing(sqlite3.connect(source)) as old, old:
        old.executescript(_BANK_SCHEMA)
        old.execute("INSERT INTO student_history VALUES ('旧名','Q1','01','原卷',?)", (USED_AT,))
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(init_db.SCHEMA)
        question(db, 'Q1', 'hash', '题干')
        db.execute('INSERT INTO students(student,updated_at) VALUES (?,?)', (STUDENT, USED_AT))
        db.execute("INSERT INTO student_aliases VALUES ('旧名',?)", (STUDENT,))
        db.execute("INSERT INTO student_history VALUES ('旧名','Q1','02','另卷',?,NULL)", (USED_AT,))
        pending, result = history_migration.plan_import(db, {'src': source}, {}, 'report.json', USED_AT)
        assert not pending and not result['students'] and result['unresolved'][0]['student'] is None
        mapping = {'src': {'students': {'旧名': {'target': STUDENT, 'evidence': '已核对原卷签名'}}}}
        pending, result = history_migration.plan_import(db, {'src': source}, mapping, 'report.json', USED_AT)
        assert not result['unresolved'] and ('student_history', (STUDENT, '01', 'Q1')) in pending


def check_writer_lock(root):
    # A second connection in this process is insufficient to test POSIX process locks.
    contender = """import sqlite3,sys
with sqlite3.connect(sys.argv[1], timeout=0) as db:
    try:
        db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as exc:
        assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
        print('SQLITE_BUSY')
    else:
        db.rollback()
        print('acquired')
"""
    for journal in ('delete', 'wal'):
        path = root / f'locks-{journal}.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.executescript(_BANK_SCHEMA)
            assert db.execute(f'PRAGMA journal_mode={journal}').fetchone()[0] == journal
            for _ in range(2):
                db.execute('BEGIN IMMEDIATE')
                backup_database(path)
                args = [sys.executable, '-B', '-c', contender, path]
                assert subprocess.check_output(args, text=True, timeout=10).strip() == 'SQLITE_BUSY'
                db.rollback()
            assert subprocess.check_output(args, text=True, timeout=10).strip() == 'acquired'


def main():
    with TemporaryDirectory(prefix='physics-history-') as directory:
        check_recovery(Path(directory).resolve() / 'recovery')
        check_writer_lock(Path(directory).resolve() / 'recovery')
        check_name_mapping(Path(directory).resolve())
        check_paper_numbers(Path(directory).resolve())
        box = Path(directory).resolve()
        for name in ('tools', 'config'):
            shutil.copytree(ROOT / name, box / name,
                            ignore=IGNORE_LOCAL)
        target, source, second = fixture(box)
        with closing(sqlite3.connect(source)) as db:
            db.execute('PRAGMA journal_mode=WAL')
        source_bytes = source.read_bytes(), second.read_bytes()

        def run(tool, *args):
            return subprocess.run([sys.executable, '-B', f'tools/{tool}.py', *map(str, args)],
                                  cwd=box, capture_output=True, text=True)

        def cli(*args):
            result = run('student_profile', *args, '--json')
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        def coverage(student=STUDENT):
            with sqlite3.connect(target.as_uri() + '?mode=ro', uri=True) as db:
                return history_coverage(db, student)

        def migrate(path, mode, batch, *args):
            return cli('migrate-history', '--source', path, mode, '--report',
                       f'shards/history_migration/{batch}', *args)

        def document(path):
            return json.loads((box / path).read_text(encoding='utf-8'))

        def history_rows():
            with sqlite3.connect(target) as db:
                return db.execute('SELECT * FROM student_history ORDER BY 1,3,2').fetchall()

        first_id = source.as_uri()
        assert cli('show', '--student', STUDENT)['history_coverage'] == coverage() == {
            'status': 'unknown', 'unresolved_count': 0, 'report': None, 'sources': {}}
        assert not (target.parent / 'history_backups').exists()
        cli('upsert', '--student', '虚构普通档', '--target', '80')
        backup, = (target.parent / 'history_backups').glob('*.sqlite3')
        stamp = backup.stat().st_mtime_ns
        cli('record', '--student', '虚构普通档', '--paper', '01', '--id', 'Q1', '--status', 'wrong')
        with closing(sqlite3.connect(target)) as db:
            db.execute('PRAGMA journal_mode=WAL')
        before = target.read_bytes()
        check_text_fallback(box, source, migrate)
        dry = migrate(source, '--dry-run', 'first')
        assert dry['sources'][first_id]['history_count'] == 100
        assert dry['sources'][first_id]['inserted'] == 98  # 97 history rows and one result
        assert dry['students'][STUDENT]['status'] == 'partial' and len(dry['unresolved']) == 3
        assert target.read_bytes() == before and not (box / 'shards').exists()
        assert backup.stat().st_mtime_ns == stamp
        for path in (source, target):
            assert not list(path.parent.glob(path.name + '-*'))

        first = migrate(source, '--apply', 'first')
        first_report = (box / first['report']).read_bytes()
        assert len(history_rows()) == 97 and all(row[2:] == (PACK, '旧主题', USED_AT) for row in history_rows())
        with sqlite3.connect(target) as db:
            assert db.execute('''SELECT student,paper_number,question_id,score,max_score,status,
                error_reason,reviewed,recorded_at,event_id,error_type,assistance
                FROM student_results WHERE student=?''', (STUDENT,)).fetchone() == (
                STUDENT, '0003', 'Q96', 1.5, 4, 'partial', '旧错因', 1, RECORDED_AT,
                None, None, None)
            assert db.execute('SELECT grade,notes,updated_at FROM students WHERE student=?', (
                STUDENT,)).fetchone() == ('高二', '原有档案', USED_AT)
            assert [row[1] for row in db.execute('PRAGMA table_info(students)') if row[5]] == ['student']
        assert [(item['row']['question_id'], item['row']['used_at']) for item in first['unresolved']] == [
            ('Q99', USED_AT), ('old-100', USED_AT), ('old-98', USED_AT)]
        assert '内容哈希冲突' in first['unresolved'][0]['reason']
        assert cli('show', '--student', STUDENT)['history_by_difficulty'] == {'未评级/缺画像': 97}
        partial = coverage()
        cli('upsert', '--student', STUDENT, '--no-legacy-history')
        assert coverage() == partial and partial['unresolved_count'] == 3
        cli('upsert', '--student', '虚构新生', '--no-legacy-history')
        assert coverage('虚构新生')['status'] == 'complete'
        assert coverage('虚构普通档')['status'] == 'unknown'

        (box / 'sources.json').write_text(json.dumps({first_id: source.name}), encoding='utf-8')
        (box / 'mapping.json').write_text(json.dumps({first_id: {'questions': {
            old: {'target': new, 'evidence': f'合成旧卷存根与正式卷逐题对应 {old}→{new}'}
            for old, new in [('old-98', 'Q98'), ('Q99', 'Q99'), ('old-100', 'Q100')]
        }}}), encoding='utf-8')
        (box / 'empty.json').write_text('{}', encoding='utf-8')
        still_partial = migrate('sources.json', '--dry-run', 'empty', '--mapping', 'empty.json')
        assert len(still_partial['unresolved']) == 3
        fixed = migrate('sources.json', '--apply', 'fixed', '--mapping', 'mapping.json')
        assert fixed['sources'][first_id]['inserted'] == 3 and fixed['sources'][first_id]['existing'] == 98
        assert len(history_rows()) == 100 and coverage()['status'] == 'complete'
        assert coverage()['unresolved_count'] == 0 and (box / first['report']).read_bytes() == first_report

        (box / 'extra.json').write_text(json.dumps({'second-source': second.name}), encoding='utf-8')
        (box / 'extra-mapping.json').write_text(json.dumps({'second-source': {'students': {
            '旧档别名': {'target': STUDENT, 'evidence': '合成旧档中的姓名更正记录'}
        }}}), encoding='utf-8')
        with sqlite3.connect(target) as db:
            db.execute("""CREATE TRIGGER test_import_failure BEFORE UPDATE OF history_status ON students
                          BEGIN SELECT RAISE(ABORT, 'synthetic coverage failure'); END""")
        failed = run('student_profile', 'migrate-history', '--source', 'extra.json', '--apply',
                     '--report', 'shards/history_migration/failed', '--mapping', 'extra-mapping.json')
        assert failed.returncode == 2 and 'synthetic coverage failure' in failed.stderr
        assert len(history_rows()) == 100 and coverage()['status'] == 'complete'
        assert (box / 'shards/history_migration/failed/report.json').is_file()
        with sqlite3.connect(target) as db:
            db.execute('DROP TRIGGER test_import_failure')
        extra = migrate('extra.json', '--apply', 'extra', '--mapping', 'extra-mapping.json')
        assert len(history_rows()) == 101 and (STUDENT, 'Q1', PACK, '旧主题', USED_AT) in history_rows()
        assert (STUDENT, 'Q2', '另一包', '另一来源', USED_AT) in history_rows()
        assert coverage('旧档别名')['status'] == 'unknown'
        conflict, = extra['unresolved']
        assert conflict['row']['theme'] == '另一来源的冲突主题' and conflict['existing']['theme'] == '旧主题'
        extra = coverage()
        assert extra['status'] == 'partial' and extra['unresolved_count'] == 1
        repeat = migrate('sources.json', '--apply', 'repeat', '--mapping', 'mapping.json')
        current = coverage()
        assert repeat['sources'][first_id]['existing'] == 101 and len(history_rows()) == 101
        assert current['sources']['second-source'] == extra['sources']['second-source']
        assert current['status'] == 'partial' and current['unresolved_count'] == 1
        assert document(current['report'])['unresolved'][0] == conflict
        assert coverage('虚构新生')['status'] == 'complete'

        before = target.read_bytes()
        duplicate = run('student_profile', 'migrate-history', '--source', 'extra.json', '--apply',
                        '--report', 'shards/history_migration/extra', '--mapping', 'extra-mapping.json')
        assert duplicate.returncode == 2 and target.read_bytes() == before
        assert document(current['report'])['unresolved'][0] == conflict
        for _ in range(2):
            upgrade = run('init_db', '--student-tables-only')
            assert upgrade.returncode == 0, upgrade.stderr
        assert target.read_bytes() == before

        backup, = (target.parent / 'history_backups').glob('*.sqlite3')
        assert backup.stat().st_mtime_ns == stamp
        with sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True) as db:
            assert history_coverage(db, STUDENT)['status'] == 'unknown'
            assert db.execute('SELECT count(*) FROM student_history').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM student_results').fetchone()[0] == 0
            assert not db.execute("SELECT 1 FROM students WHERE student='虚构普通档'").fetchone()
            assert 'history_status' not in {r[1] for r in db.execute('PRAGMA table_info(students)')}
        assert (source.read_bytes(), second.read_bytes()) == source_bytes
        print('97 history + 1 result, 3 unresolved → 100 complete; second-source conflict retained; '
              'old DDL/read/record/upsert, immutable reports and daily SQLite backup: OK')


if __name__ == '__main__':
    main()
