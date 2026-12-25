"""Exercise the history CLI against synthetic databases with the actual old DDL."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))

from history_migration import history_coverage
from init_db import BANK_META, _BANK_SCHEMA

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


def main():
    with TemporaryDirectory(prefix='physics-history-') as directory:
        box = Path(directory).resolve()
        for name in ('tools', 'config'):
            shutil.copytree(ROOT / name, box / name,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.DS_Store'))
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
        cli('upsert', '--student', '虚构普通档', '--target', '80')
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
        assert not (target.parent / 'history_backups').exists()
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
        with sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True) as db:
            assert history_coverage(db, STUDENT)['status'] == 'unknown'
            assert db.execute('SELECT count(*) FROM student_history').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM student_results').fetchone()[0] == 1
        assert (source.read_bytes(), second.read_bytes()) == source_bytes
        print('97 history + 1 result, 3 unresolved → 100 complete; second-source conflict retained; '
              'old DDL/read/record/upsert, immutable reports and daily SQLite backup: OK')


if __name__ == '__main__':
    main()
