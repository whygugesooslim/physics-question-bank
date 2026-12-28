"""Exercise the D4 transfer APIs with fictional, disposable SQLite files."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

import _test_setup  # Make sibling tools importable.

from history_migration import migrate_history
from init_db import BANK_META, SCHEMA, _BANK_SCHEMA, history_coverage
from student_identity import StudentError
from student_transfer import export_student, import_student

STUDENT = '虚构甲'
ALIAS = '旧档甲'
AT = '2026-01-02T03:04:05Z'


def bank(db, question=True):
    db.executescript(SCHEMA)
    db.execute(BANK_META)
    db.execute("INSERT OR IGNORE INTO bank_meta VALUES ('active_rubric_version','4d-v2')")
    if question:
        db.execute("""INSERT INTO questions
            (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
             has_images,has_solution,card_relpath,status)
            VALUES ('Q1','F1','hash-1','P1','运动','单选','合成题',0,0,'fixture','incomplete'),
                   ('Q2','F2','hash-2','P1','运动','单选','另一题',0,0,'fixture2','incomplete')""")
        db.execute("""INSERT INTO question_profiles
            (question_id,rubric_version,facts,key_move,after_hint,skill_tags_json,derived_tags_json,review_status)
            VALUES ('Q1','4d-v2','','','','[]','[]','draft')""")
    db.commit()
    db.execute('PRAGMA foreign_keys=ON')


def old_bank(path, history):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_BANK_SCHEMA)
        db.executemany("""INSERT INTO student_history
            (student,pack_number,question_id,theme,used_at) VALUES (?,?,?,?,?)""",
                       [(name, pack, question, theme, AT) for name, pack, question, theme in history])


def case(box):
    source_root, dest_root, missing_root = (box / name for name in ('old', 'new', 'missing-report'))
    for root in (source_root, dest_root, missing_root):
        root.mkdir()
    source, destination, missing_path = (root / 'bank.sqlite' for root in
                                         (source_root, dest_root, missing_root))
    first, second = box / 'one.sqlite', box / 'two.sqlite'
    old_bank(first, [(ALIAS, ' 0007 ', 'Q1', '原主题'), (ALIAS, ' 0007 ', '旧题号', '原文\n保留')])
    old_bank(second, [(STUDENT, ' 0007 ', 'Q1', '冲突主题'), (ALIAS, '0008', 'Q1', '明确映射')])
    manifest = box / 'manifest.json'
    mapping = box / 'mapping.json'
    mapping.write_text(json.dumps({'two': {'students': {ALIAS: {
        'target': '虚构乙', 'evidence': '合成旧来源身份表'}}}}), encoding='utf-8')

    with closing(sqlite3.connect(source)) as db:
        bank(db)
        with db:
            db.execute('INSERT INTO students (student,notes,updated_at) VALUES (?,?,?)',
                       (STUDENT, '手工学情原文', AT))
            db.execute('INSERT INTO student_aliases VALUES (?,?)', (ALIAS, STUDENT))
        reports = []
        for name, path, explicit in (('one', first, None), ('two', second, mapping)):
            manifest.write_text(json.dumps({name: str(path)}), encoding='utf-8')
            with db:
                result = migrate_history(db, database=source, root=source_root, source=manifest,
                                         mapping=explicit, report=source_root / 'shards' / name, apply=True)
            reports.append(source_root / result['report'])
        assert db.execute("SELECT student FROM student_history WHERE pack_number='0008'").fetchone() == ('虚构乙',)
        assert db.execute('SELECT 1 FROM students WHERE student=?', (ALIAS,)).fetchone() is None
        lock_fields = dict(pack_id='pack-1', student=STUDENT, pack_number='包01', theme='运动',
                           rubric_version='4d-v1', spec_hash='spec', lock_hash='lock')
        lock = json.dumps(dict(lock_fields, ordered_items=[{'position': 1, 'question_id': 'Q1', 'part_id': ''}]),
                          ensure_ascii=False, indent=2)
        with db:
            db.execute('INSERT INTO packs VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (*lock_fields.values(), lock, '{}', AT))
            db.execute('INSERT INTO student_history VALUES (?,?,?,?,?,?)',
                       (STUDENT, 'Q1', '包01', '运动', AT, 'pack-1'))
            db.executemany('INSERT INTO student_events VALUES (?,?,?,?,?,?,?,?,?,?)', [
                ('z-note', STUDENT, AT, 'note', 'teacher', '记录原话', '{}', AT, None, AT),
                ('a-fix', STUDENT, AT, 'correction', 'teacher', '更正原话',
                 '{"results":[{"question_id":"Q1"}]}', AT, 'z-note', AT),
                ('adopt:pack-1', STUDENT, AT, 'adopt', 'system', '',
                 json.dumps(dict(schema_version=1, student=STUDENT, pack_id='pack-1', pack_number='包01')),
                 AT, None, AT),
            ])
            db.execute('INSERT INTO student_progress VALUES (?,?,?,?,?)', (STUDENT, 'P5', 'taught', AT, 'z-note'))
            db.execute('''INSERT INTO student_results
                (student,paper_number,question_id,status,error_reason,reviewed,recorded_at,event_id,assistance)
                VALUES (?, '包01','Q1','partial','错因原话',1,?,'a-fix','unknown')''', (STUDENT, AT))
        payload = json.loads(json.dumps(export_student(db, ALIAS, root=source_root)))
        assert payload['counts'] == dict(students=1, student_aliases=1, packs=1, student_events=3,
                                         student_progress=1, student_history=2, student_results=1)
        old_issue, = payload['history_unresolved']['one']
        conflict, = payload['history_unresolved']['two']
        assert old_issue['row']['student'] == ALIAS and old_issue['row']['theme'] == '原文\n保留'
        assert conflict['existing']['theme'] == '原主题' and conflict['row']['theme'] == '冲突主题'
        assert all('report' not in item for item in payload['rows']['students'][0]['history_report']['sources'].values())
        reports[0].unlink()
        incomplete = export_student(db, STUDENT, root=source_root)
        assert incomplete['history_unresolved'] == {'one': None, 'two': [conflict]}

    def restore(db, path, data=payload):
        with db:
            db.execute('BEGIN IMMEDIATE')
            return import_student(db, data, database=path, root=path.parent)

    # A legacy fact reserves its exact student key even without a profile.
    for table in ('student_history', 'student_results'):
        reserved = box / f'legacy-name-{table}.sqlite'
        with closing(sqlite3.connect(reserved)) as db:
            bank(db)
            with db:
                if table == 'student_history':
                    db.execute("INSERT INTO student_history VALUES (?,'Q2','旧卷','旧题',?,NULL)", (ALIAS, AT))
                else:
                    db.execute("""INSERT INTO student_results(student,paper_number,question_id,status,recorded_at)
                                  VALUES (?,'旧卷','Q2','wrong',?)""", (ALIAS, AT))
            before = list(db.iterdump())
            rejected = restore(db, reserved)
            assert rejected['status'] == 'conflict' and rejected['conflicts'][0]['key'] == {'alias': ALIAS}
            assert not any(rejected['inserted'].values()) and list(db.iterdump()) == before
            with db:
                db.execute('INSERT INTO students(student,updated_at) VALUES (?,?)', (STUDENT, AT))
                db.execute('INSERT INTO student_aliases VALUES (?,?)', (ALIAS, STUDENT))
            with TestCase().assertRaises(StudentError) as caught:
                export_student(db, ALIAS, root=box)
            assert caught.exception.code == 'STUDENT_AMBIGUOUS'
            assert restore(db, reserved)['status'] == 'conflict'

    outside = deepcopy(payload)
    outside['rows']['student_results'][0]['question_id'] = 'Q2'
    outside['references']['question_ids'].append('Q2')
    external = deepcopy(outside)
    rows = external['rows']
    rows['packs'] = []
    rows['student_history'] = [r for r in rows['student_history'] if r['pack_id'] is None]
    rows['student_events'] = [r for r in rows['student_events'] if r['kind'] != 'adopt']
    external['counts'] = {key: len(items) for key, items in rows.items()}
    old_history = deepcopy(external)
    old_history['rows']['student_results'] = []
    old_history['rows']['student_history'].append(dict(
        student=STUDENT, question_id='Q2', pack_number='包01', theme='旧用题', used_at=AT, pack_id=None))
    old_history['counts'].update(student_results=0, student_history=2)

    # Either kind of independent fact reserves the number even if its question is different.
    for owner, original in (('student_results', external), ('student_history', old_history)):
        reserved = box / f'{owner}.sqlite'
        with closing(sqlite3.connect(reserved)) as db:
            bank(db)
            assert restore(db, reserved, original)['status'] == 'imported'
            rejected = restore(db, reserved)
            assert rejected['status'] == 'conflict' and rejected['conflicts'][0]['table'] == 'packs'
            assert export_student(db, STUDENT, root=box) == original

    with closing(sqlite3.connect(destination)) as db:
        bank(db, question=False)
        try:
            restore(db, destination)
        except ValueError as exc:
            assert 'Q1' in str(exc) and 'migrate-history' in str(exc)
        else:
            raise AssertionError('未知题 ID 被导入')
        assert not (dest_root / 'history_backups').exists()
        assert db.execute('SELECT count(*) FROM students').fetchone() == (0,)
        bank(db)
        with TestCase().assertRaisesRegex(ValueError, '不在已采用包'):
            restore(db, destination, outside)
        mixed = deepcopy(payload)
        mixed['rows']['student_history'].append(dict(old_history['rows']['student_history'][-1]))
        mixed['counts']['student_history'] += 1
        mixed['references']['question_ids'].append('Q2')
        with TestCase().assertRaisesRegex(ValueError, '旧用题历史与已采用包同号'):
            restore(db, destination, mixed)
        mixed['rows']['student_history'][-1]['pack_id'] = 'pack-1'
        with TestCase().assertRaisesRegex(ValueError, '用题历史与采用清单不符'):
            restore(db, destination, mixed)
        partial = deepcopy(payload)
        pack = partial['rows']['packs'][0]
        changed_lock = json.loads(pack['lock_json'])
        changed_lock['ordered_items'].append(dict(position=2, question_id='Q2', part_id=''))
        pack['lock_json'] = json.dumps(changed_lock)
        partial['references']['question_ids'].append('Q2')
        with TestCase().assertRaisesRegex(ValueError, '整题集合'):
            restore(db, destination, partial)
        linked = next(r for r in partial['rows']['student_history'] if r['pack_id'])
        partial['rows']['student_history'].append(dict(linked, question_id='Q2', pack_id=None))
        partial['counts']['student_history'] += 1
        with TestCase().assertRaisesRegex(ValueError, '整题集合'):
            restore(db, destination, partial)  # Unlinked history cannot supply a missing adopted item.
        assert not db.execute('SELECT 1 FROM students').fetchone()
        bad = deepcopy(payload)
        bad['counts']['student_history'] += 1
        try:
            restore(db, destination, bad)
        except ValueError as exc:
            assert 'student_history 计数不符' in str(exc)
        else:
            raise AssertionError('错误计数被接受')

        db.execute("""CREATE TRIGGER fail_progress BEFORE INSERT ON student_progress
                      BEGIN SELECT RAISE(ABORT, 'synthetic progress failure'); END""")
        with db:
            db.execute('BEGIN IMMEDIATE')
            try:
                import_student(db, payload, database=destination, root=dest_root)
            except sqlite3.IntegrityError as exc:
                assert 'synthetic progress failure' in str(exc)
            else:
                raise AssertionError('未触发合成写入失败')
        assert db.execute('SELECT count(*) FROM students').fetchone() == (0,)
        assert not (dest_root / 'shards').exists()
        db.execute('DROP TRIGGER fail_progress')

        assert restore(db, destination)['inserted'] == payload['counts']
        coverage = history_coverage(db, STUDENT)
        assert coverage['status'] == 'partial' and coverage['unresolved_count'] == 2
        local = dest_root / coverage['report']
        assert local.is_file() and coverage['report'] not in {p.relative_to(source_root).as_posix() for p in reports}
        report_bytes = local.read_bytes()
        assert json.loads(report_bytes)['unresolved'] == [old_issue, conflict]
        assert export_student(db, STUDENT, root=dest_root) == payload
        assert db.execute('SELECT lock_json FROM packs').fetchone() == (lock,)
        assert db.execute('''SELECT p.overall_level, r.status, r.reviewed FROM student_results r
            JOIN question_profiles p ON p.question_id=r.question_id
            JOIN bank_meta m ON m.key='active_rubric_version' AND p.rubric_version=m.value''').fetchone() == (
                None, 'partial', 1)
        repeated = restore(db, destination)
        assert repeated['status'] == 'unchanged' and not any(repeated['inserted'].values())
        for owner, original in (('student_results', external), ('student_history', old_history)):
            rejected = restore(db, destination, original)
            assert rejected['status'] == 'conflict' and rejected['conflicts'][0]['table'] == owner
            assert not any(rejected['inserted'].values()) and export_student(db, STUDENT, root=dest_root) == payload
        changed = deepcopy(payload)
        changed['rows']['students'][0]['notes'] = '另一版本'
        changed['rows']['student_results'][0]['error_reason'] = '另一个错因'
        rejected = restore(db, destination, changed)
        assert rejected['status'] == 'conflict' and not any(rejected['inserted'].values())
        assert [item['differences'] for item in rejected['conflicts']] == [
            {'notes': {'existing': '手工学情原文', 'incoming': '另一版本'}},
            {'error_reason': {'existing': '错因原话', 'incoming': '另一个错因'}},
        ]
        assert export_student(db, STUDENT, root=dest_root) == payload and local.read_bytes() == report_bytes
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        backup, = (dest_root / 'history_backups').glob('*.sqlite3')
        with closing(sqlite3.connect(backup)) as saved:
            assert saved.execute('SELECT count(*) FROM students').fetchone() == (0,)

        # Preserve pre-existing collisions when exporting, or when retrying the identical snapshot.
        with db:
            db.execute("INSERT INTO student_history VALUES (?,?,?,?,?,NULL)", (STUDENT, 'Q2', '包01', '旧用题', AT))
            db.execute("""INSERT INTO student_results(student,question_id,paper_number,status,recorded_at)
                       VALUES (?,'Q2','包01','wrong',?)""", (STUDENT, AT))
        legacy = export_student(db, STUDENT, root=dest_root)
        assert legacy['counts']['student_history'] == 3 and legacy['counts']['student_results'] == 2
        assert restore(db, destination, legacy)['status'] == 'unchanged'
        with db:
            db.execute("DELETE FROM student_history WHERE pack_id='pack-1'")
        legacy = export_student(db, STUDENT, root=dest_root)
        assert legacy['counts']['student_history'] == 2 and restore(db, destination, legacy)['status'] == 'unchanged'
        # An unrelated old gap must not prevent a new result for another paper.
        update = deepcopy(legacy)
        update['rows']['student_results'].append(dict(update['rows']['student_results'][0], paper_number='外卷09'))
        update['counts']['student_results'] += 1
        assert restore(db, destination, update)['inserted']['student_results'] == 1
        assert db.execute('SELECT count(*) FROM student_history WHERE pack_id IS NOT NULL').fetchone() == (0,)

    with closing(sqlite3.connect(missing_path)) as db:
        bank(db)
        assert restore(db, missing_path, incomplete)['missing_report_sources'] == ['one']
        assert history_coverage(db, STUDENT)['status'] == 'partial'
        assert export_student(db, STUDENT, root=missing_root) == incomplete


if __name__ == '__main__':
    with TemporaryDirectory(prefix='physics-student-transfer-') as directory:
        case(Path(directory).resolve())
    print('student transfer: aliases, two sources, exact unresolved rows, missing report, NULL rating, '
          'idempotence, conflicts, FK and daily backup OK')
