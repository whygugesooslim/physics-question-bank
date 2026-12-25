"""Check explicit adoption using a disposable D2 bank and actual artifact audits."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

import card_store
from build_exam import main as exam_main
from check_pack import build_pack
import init_db
from pack_adoption import adopt_pack
from pack_audit import AUDIT_NAME, write_layout_audit
from pack_lock import PackError, canonical_json, lock_digest
from pack_selection_regression import STUDENT, group, profile, question, spec
from profile_rules import V1, V2


def save_lock(directory, lock):
    directory.mkdir(exist_ok=True)
    path = directory / 'pack_lock.json'
    path.write_text(canonical_json(lock), encoding='utf-8')
    return path


def artifact_fixture(directory, lock):
    editions = {'student': 'student', 'teacher': 'teacher'}
    ids = [item['question_id'] for item in lock['ordered_items']]
    for edition in editions.values():
        word = Document()
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for number in range(1, len(ids) + 1):
                heading = f'第{number}题 计算'
                word.add_heading(heading, level=2)
                word.add_paragraph('虚构题面')
                page.insert_text((60, 60 * number), heading, fontname='china-s')
                page.insert_text((60, 60 * number + 20), '虚构题面', fontname='china-s')
            pdf.save(directory / f'{edition}.pdf')
        word.save(directory / f'{edition}.docx')
    audit = write_layout_audit(directory, lock, editions, {edition: ids for edition in editions})
    assert not audit['hard_failures'] and audit['warnings'], audit
    return audit


def rows(db, query):
    return [tuple(row) for row in db.execute(query)]


def state(db):
    return tuple(rows(db, query) for query in (
        "SELECT name,sql FROM sqlite_schema WHERE tbl_name IN ('packs','student_history') ORDER BY name",
        'SELECT * FROM student_history ORDER BY student, pack_number, question_id',
        'SELECT * FROM student_results ORDER BY student, paper_number, question_id',
    )) + (rows(db, 'SELECT * FROM packs ORDER BY pack_id')
           if db.execute("SELECT 1 FROM sqlite_schema WHERE name='packs'").fetchone() else [],)


def reject(db, path, code):
    before = state(db)
    try:
        adopt_pack(path)
    except PackError as exc:
        assert exc.details['code'] == code, exc.details
    else:
        raise AssertionError(f'应拒绝采用：{code}')
    assert state(db) == before


def run(root):
    init_db.DB = root / 'bank.sqlite3'
    card_store.ROOT = root
    with closing(init_db.connect()) as db:
        with db:
            db.executescript(init_db._BANK_SCHEMA + init_db.CONCEPT_SCHEMA)
            db.execute(init_db.BANK_META)
            db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version',?)", (V1,))
            db.execute("INSERT INTO students(student,updated_at,history_status) VALUES (?,'fixture','complete')",
                       (STUDENT,))
            a, b, c = [question(db, root, n, f'family-{n}', rating=V1) for n in range(1, 4)]
            old = question(db, root, 4, 'old-family', rating='unrated')
            legacy_row = (STUDENT, old, '旧包', '旧主题', '2001-01-02 03:04:05')
            db.execute('INSERT INTO student_history VALUES (?,?,?,?,?)', legacy_row)

        request = spec(group('first', 1, [b, c]), group('second', 1, [a]))
        directory = root / 'first'
        lock = build_pack(db, request, directory)
        first, last = [item['question_id'] for item in lock['ordered_items']]
        assert last == a and lock['rubric_version'] == V1
        with db:
            db.execute("UPDATE questions SET status='incomplete' WHERE id=?", (first,))
        other = build_pack(db, request, root / 'other')
        assert lock['spec_hash'] == other['spec_hash'] and lock['lock_hash'] != other['lock_hash']
        assert other['ordered_items'][0]['question_id'] != first
        with db:
            db.execute("UPDATE questions SET status='ready' WHERE id=?", (first,))
        build_pack(db, request | {'pack_number': '旧包'}, root / 'legacy')
        reject(db, root / 'legacy', 'LEGACY_PACK_CONFLICT')
        conflict = other | {'pack_id': lock['pack_id']}
        conflict['lock_hash'] = lock_digest(conflict)
        conflict_path = save_lock(root / 'id-conflict', conflict)

        audit = artifact_fixture(directory, lock)
        audit_path = directory / AUDIT_NAME
        original_audit = audit_path.read_bytes()
        audit_path.write_text(canonical_json(audit | {'lock_hash': other['lock_hash']}), encoding='utf-8')
        reject(db, directory, 'LAYOUT_AUDIT_INVALID')
        audit_path.write_bytes(original_audit)
        pdf = directory / 'student.pdf'
        original_pdf = pdf.read_bytes()
        pdf.write_bytes(original_pdf + b'\n% changed after audit\n')
        reject(db, directory, 'LAYOUT_AUDIT_INVALID')
        pdf.write_bytes(original_pdf)

        with db:
            db.execute("UPDATE questions SET status='solution_conflict' WHERE id=?", (first,))
        reject(db, directory, 'QUESTION_NOT_READY')
        with db:
            db.execute("UPDATE questions SET status='ready' WHERE id=?", (first,))
            db.execute("""UPDATE question_concept_scopes SET required_topics_json='["P1","P2"]'
                          WHERE question_id=?""", (first,))
        reject(db, directory, 'OUT_OF_SCOPE')
        with db:
            db.execute("""UPDATE question_concept_scopes SET required_topics_json='["P1"]'
                          WHERE question_id=?""", (first,))
            init_db.ensure_student_schema(db)
            db.execute("""INSERT INTO student_events
                          (event_id,student,occurred_at,kind,source,raw_text,created_at)
                          VALUES ('fixture-progress',?,'2025-01-01','note','manual','回归','2025-01-01')""",
                       (STUDENT,))
            db.executemany("""INSERT INTO student_progress (student,topic_code,status,event_id)
                              VALUES (?,?,'taught','fixture-progress')""",
                           [(STUDENT, topic) for topic in ('P1', 'P2')])
        progress_request = request | {'pack_number': '档案进度'}
        del progress_request['allowed_topics']
        progress_dir = root / 'progress'
        progress_lock = build_pack(db, progress_request, progress_dir)
        assert progress_lock['resolved_spec']['scope_basis']['source'] == 'student_progress'
        artifact_fixture(progress_dir, progress_lock)
        # Newly taught chapters do not expand a frozen pack's scope.
        with db:
            db.execute("""INSERT INTO student_progress (student,topic_code,status,event_id)
                          VALUES (?,'P3','taught','fixture-progress')""", (STUDENT,))
            db.execute("""UPDATE question_concept_scopes SET required_topics_json='["P1","P3"]'
                          WHERE question_id=?""", (first,))
        reject(db, progress_dir, 'OUT_OF_SCOPE')
        with db:
            db.execute("""UPDATE question_concept_scopes SET required_topics_json='["P1"]'
                          WHERE question_id=?""", (first,))
            db.execute("UPDATE student_progress SET status='not_taught' WHERE topic_code='P1'")
        reject(db, progress_dir, 'OUT_OF_SCOPE')
        reject(db, directory, 'OUT_OF_SCOPE')  # Explicit P1 was valid when the lock was frozen.
        with db:
            db.execute('DELETE FROM student_progress')
            db.execute('DELETE FROM student_events')

        with db:
            db.execute("UPDATE bank_meta SET value=? WHERE key='active_rubric_version'", (V2,))
            profile(db, first, unrated=True)
            db.execute('DELETE FROM students WHERE student=?', (STUDENT,))
        reject(db, directory, 'STUDENT_NOT_FOUND')
        with db:
            db.execute("INSERT INTO students(student,updated_at,history_status) VALUES (?,'fixture','partial')",
                       (STUDENT,))
        reject(db, directory, 'HISTORY_UNRESOLVED')
        with db:
            db.execute("UPDATE students SET history_status='complete' WHERE student=?", (STUDENT,))
            db.execute('''INSERT INTO student_results (student,paper_number,question_id,status,recorded_at)
                       VALUES (?,'新出现的作答',?,'ungraded','fixture')''', (STUDENT, first))
        reject(db, directory, 'HISTORY_QUESTION_REUSED')
        with db:
            db.execute('DELETE FROM student_results')
            db.execute("UPDATE questions SET family_id='old-family' WHERE id=?", (first,))
        reject(db, directory, 'HISTORY_FAMILY_REUSED')
        with db:
            db.execute('UPDATE questions SET family_id=(SELECT family_id FROM questions WHERE id=?) WHERE id=?',
                       (last, first))
        reject(db, directory, 'DUPLICATE_FAMILY')
        with db:
            db.execute('UPDATE questions SET family_id=? WHERE id=?', (lock['ordered_items'][0]['family_id'], first))
            db.execute(f'''CREATE TRIGGER fixture_fail_second BEFORE INSERT ON student_history
                WHEN NEW.question_id='{last}' AND EXISTS (
                    SELECT 1 FROM student_history WHERE student=NEW.student AND pack_number=NEW.pack_number
                    AND question_id='{first}')
                BEGIN SELECT RAISE(FAIL, 'fixture second history insert'); END''')

        before = state(db)
        try:
            adopt_pack(directory)
        except sqlite3.IntegrityError as exc:
            assert str(exc) == 'fixture second history insert', exc
        else:
            raise AssertionError('第二条历史写入应触发 SQLite 故障')
        assert state(db) == before  # Also checks that transactional DDL was rolled back.
        with db:
            db.execute('DROP TRIGGER fixture_fail_second')
            db.execute("UPDATE students SET history_status='partial' WHERE student=?", (STUDENT,))

        reject(db, directory, 'HISTORY_UNRESOLVED')
        output = StringIO()
        with patch.object(sys, 'argv', ['build_exam.py', '--adopt', str(directory / 'pack_lock.json'),
                                        '--history-policy', 'known-only']), redirect_stdout(output):
            exam_main()
        result = json.loads(output.getvalue())
        assert result['status'] == 'adopted' and result['question_count'] == 2, result
        assert result['warnings'] == audit['warnings']
        assert result['history_coverage']['policy'] == 'known-only'
        assert result['history_coverage']['status'] == 'partial'
        assert result['history_note'] == '仅排除已知历史'
        canonical_json(result)
        saved = db.execute('SELECT * FROM packs').fetchone()
        assert saved['rubric_version'] == V1 and json.loads(saved['lock_json']) == lock
        assert json.loads(saved['audit_json']) == audit | {'history_coverage': result['history_coverage']}
        assert saved['adopted_at'] == result['adopted_at']
        columns = rows(db, 'PRAGMA table_info(student_history)')
        assert sorted((row[5], row[1]) for row in columns if row[5]) == [
            (1, 'student'), (2, 'pack_number'), (3, 'question_id')]
        assert rows(db, 'PRAGMA foreign_key_check') == []
        assert rows(db, "SELECT * FROM student_history WHERE pack_number='旧包'") == [legacy_row + (None,)]
        assert set(rows(db, 'SELECT question_id,used_at,pack_id FROM student_history WHERE pack_id IS NOT NULL')) == {
            (ident, result['adopted_at'], lock['pack_id']) for ident in (first, last)}
        assert not rows(db, 'SELECT * FROM student_results')
        before = state(db)
        with db:
            init_db.ensure_pack_schema(db)
        for filename in (AUDIT_NAME, 'student.pdf', 'teacher.docx', lock['ordered_items'][0]['card_relpath']):
            (directory / filename).unlink()
        assert adopt_pack(directory) == result | {'status': 'already_adopted'}
        assert state(db) == before
        reject(db, conflict_path, 'PACK_ID_CONFLICT')
        reject(db, root / 'other', 'PACK_NUMBER_CONFLICT')

    init_db.DB = root / 'new.sqlite3'
    init_db.initialize()
    with closing(init_db.connect(readonly=True)) as fresh:
        assert rows(fresh, 'SELECT * FROM packs') == []
        assert any(row[2:5] == ('packs', 'pack_id', 'pack_id')
                   for row in rows(fresh, 'PRAGMA foreign_key_list(student_history)'))


if __name__ == '__main__':
    with TemporaryDirectory(prefix='physics-pack-adoption-') as path:
        run(Path(path).resolve())
    print('pack_adoption_regression: OK')
