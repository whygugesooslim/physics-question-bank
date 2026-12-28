"""Check explicit adoption using a disposable D2 bank and actual artifact audits."""
from contextlib import closing, redirect_stdout
from io import StringIO
from datetime import date
import json
import os
import shutil
import subprocess
from unittest import TestCase
from zipfile import ZipFile
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document

import _test_setup  # Make sibling tools importable.

import card_store
import check_pack
import pack_publish
from build_exam import export_pdfs, main as exam_main, render_exam_lock
from check_pack import build_pack
import init_db
from pack_adoption import adopt_pack
from pack_audit import AUDIT_NAME, verify_layout_audit, write_layout_audit
from pack_lock import PackError, canonical_json, digest, lock_digest, validated_snapshot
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
        for number in range(1, len(ids) + 1):
            heading = f'第{number}题 计算'
            word.add_heading(heading, level=2)
            word.add_paragraph('虚构题面')
        word.save(directory / f'{edition}.docx')
    export_pdfs(None, directory, directory, tuple(editions.values()))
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


def file_state(folder):
    return {str(f.relative_to(folder)): f.read_bytes() for f in folder.rglob('*')
            if not f.is_symlink() and f.is_file()}


def interrupt(out, after):
    """Exit the child inside the actual directory switch without running Python cleanup."""
    ready = out.parent / 'trial' / 'ready'
    ready.parent.mkdir(exist_ok=True)
    shutil.copytree(out, ready, symlinks=True)
    (ready / '切换探针').write_bytes(b'new')
    rename = Path.rename

    def stop(path, dest):
        if path.name == 'new' and dest == out:
            if after:
                rename(path, dest)
            os._exit(43)
        return rename(path, dest)

    with pack_publish.pack_guard(out), patch.object(Path, 'rename', stop):
        pack_publish._install(out, ready, pack_publish._revision(out))


def recoveries(root, source):
    """Exercise both crash boundaries and refuse to delete the only manually changed copy."""
    for case in ('before', 'after', 'foreign', 'modified', 'missing', 'edited-old'):
        out = root / case
        shutil.copytree(source, out, symlinks=True)
        pending = pack_publish._pending(out)
        after = case not in ('before', 'foreign')
        cmd = ('from pack_adoption_regression import Path, interrupt; '
               f'interrupt(Path({str(out)!r}), {after})')
        proc = subprocess.run([sys.executable, '-B', '-c', cmd], cwd=Path(__file__).parent, timeout=30)
        assert proc.returncode == 43 and pending.is_dir() and out.exists() == after
        old = pending / 'old'
        if case == 'foreign':
            out.mkdir()
            (out / 'pack_lock.json').write_bytes(b'other lock')
        if case in ('modified', 'missing'):
            pdf = next(out.glob('*.pdf'))
            pdf.write_bytes(b'edited') if case == 'modified' else pdf.unlink()
        if case == 'edited-old':
            (old / '批注').write_bytes(b'unique')
        if case in ('foreign', 'modified', 'missing'):
            before = file_state(out), file_state(pending)
            with TestCase().assertRaises(PackError) as caught:
                with pack_publish.pack_guard(out):
                    raise AssertionError('不得接管已变化的卷目录')
            assert caught.exception.details['code'] == 'PACK_RECOVERY_REQUIRED'
            assert before == (file_state(out), file_state(pending))
            continue
        output = StringIO()
        with redirect_stdout(output), patch('sqlite3.connect', side_effect=AssertionError('锁包恢复须离线')):
            status = check_pack.main(['--lock', str(out / 'pack_lock.json')])
        if case == 'edited-old':
            assert status == 1 and json.loads(output.getvalue())['code'] == 'PACK_CHANGED'
            assert (out / '批注').read_bytes() == b'unique'
        else:
            assert status == 0, output.getvalue()
            assert (out / '切换探针').exists() == after
        assert not pending.exists()
    print('PASS process exit before/after publish, offline recovery, unrelated lock, edits and missing file')


def publishing(root, source, lock):
    check = TestCase()
    out = root / 'reprint'
    path = out / 'pack_lock.json'
    shutil.copytree(source, out)
    extras = {'pack_spec.json': b'{}', '采用时原件/封存.pdf': b'original', '讲评/补充材料': b'notes'}
    for name, raw in extras.items():
        (out / name).parent.mkdir(exist_ok=True)
        (out / name).write_bytes(raw)
    if os.name != 'nt':
        (out / '链接').symlink_to(root, target_is_directory=True)
    audit = json.loads((out / AUDIT_NAME).read_text(encoding='utf-8'))
    audit['layout_sha256'] = 'prior-layout'
    (out / AUDIT_NAME).write_text(canonical_json(audit), encoding='utf-8')
    # A renamed paper still has its original audit, whose filenames now intentionally differ.
    for role, label in (('student', '学生版'), ('teacher', '答案版')):
        for ext in ('pdf', 'docx'):
            (out / f'{role}.{ext}').rename(out / f'刷题包05_虚构专题_20261220_{label}.{ext}')

    def render(target=out):
        return render_exam_lock(path, target, None, today=date(2026, 12, 20))

    def fail(code, target=out):
        with check.assertRaises(PackError) as exc:
            render(target)
        assert exc.exception.details['code'] == code, exc.exception.details
        return exc.exception.details

    def convert(office, stage, work, editions, *, audit):
        for name in editions:
            # Test publishing retries with the existing two-question fixture, without launching Office again.
            shutil.copyfile(source / 'student.pdf', work / (name + '.pdf'))
        return {}

    original = file_state(out)
    retry = root / 'retry'
    with patch('build_exam.export_pdfs', return_value={}):
        assert fail('LAYOUT_AUDIT_FAILED')['hard_failures'] and file_state(out) == original
        fail('LAYOUT_AUDIT_FAILED', retry)
        assert json.loads((retry / AUDIT_NAME).read_bytes())['hard_failures']
        assert not list(retry.glob('*.docx')) and not list(retry.glob('*.pdf'))
    invalid = root / 'mixed'
    invalid.mkdir()
    (invalid / '教师的其他文件').write_bytes(b'keep')
    fail('OUTPUT_EXISTS', invalid)
    assert file_state(invalid) == {'教师的其他文件': b'keep'}
    with patch('build_exam.export_pdfs', side_effect=OSError('conversion stopped')):
        first = root / 'first-failed'
        assert 'conversion stopped' in fail('RENDER_FAILED', first)['message']
        assert validated_snapshot(first / 'pack_lock.json')[0] == lock
    with patch('build_exam.export_pdfs', side_effect=convert), \
            patch('sqlite3.connect', side_effect=AssertionError('重印访问主库')):
        render_exam_lock(retry / 'pack_lock.json', None, None)
        verify_layout_audit(retry, lock)
        assert not list(retry.glob('*.zip'))
        replace, rename = Path.replace, Path.rename

        def partial(file, dest):
            if file.suffix == '.pdf' and dest.parent.name == 'ready':
                raise OSError('one PDF failed')
            return replace(file, dest)

        def no_switch(file, dest):
            if file.name == 'new' and dest == out:
                raise OSError('second rename failed')
            return rename(file, dest)

        with patch.object(Path, 'replace', partial):
            fail('RENDER_FAILED')
        assert file_state(out) == original
        with patch.object(Path, 'rename', no_switch):
            fail('RENDER_FAILED')
        assert file_state(out) == original and not pack_publish._pending(out).exists()
        copytree = shutil.copytree

        def teacher_edit(src, dst, *args, **kwargs):
            result = copytree(src, dst, *args, **kwargs)
            if src == out:
                (out / '讲评/补充材料').write_bytes(b'changed')
                (out / '新增批注').write_bytes(b'new')
                next(out.glob('*.docx')).write_bytes(b'manual edit')
            return result

        with patch.object(shutil, 'copytree', teacher_edit):
            fail('PACK_CHANGED')
        saved = file_state(out)
        assert saved['讲评/补充材料'] == b'changed' and saved['新增批注'] == b'new'
        assert b'manual edit' in saved.values() and saved[AUDIT_NAME] == original[AUDIT_NAME]
        result = render()
        assert not result['recorded'] and not (retry / '采用时原件').exists()
        verify_layout_audit(out, lock)
        with ZipFile(result['previous']) as previous:
            assert len(previous.namelist()) == 5
            for name in previous.namelist():
                assert previous.read(name) == saved[name]
        assert (out / '讲评/补充材料').read_bytes() == b'changed'
        assert (out / '采用时原件/封存.pdf').read_bytes() == b'original'
        assert (out / 'pack_spec.json').read_bytes() == b'{}'
        if os.name != 'nt':
            assert (out / '链接').readlink() == root
        render()
        assert len(list(out.glob('*.zip'))) == 1
        with pack_publish.pack_guard(out):
            fail('PACK_BUSY')
            with check.assertRaises(PackError) as error:
                adopt_pack(path)
            assert error.exception.details['code'] == 'PACK_BUSY'
    print('PASS stale/renamed audit, failed conversion, retry, partial write, rollback, manual edits, '
          'supplements, one previous edition, exclusion of concurrent render and adoption')
    recoveries(root, out)


def run(root):
    init_db.DB = root / 'bank.sqlite3'
    card_store.ROOT = root
    with closing(init_db.connect(create=True)) as db:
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
        with db:
            db.execute('''INSERT INTO student_results(student,paper_number,question_id,status,recorded_at)
                       VALUES (?,?,?,'wrong','fixture')''', (STUDENT, lock['pack_number'], old))
        reject(db, directory, 'PACK_NUMBER_CONFLICT')  # Unrelated external question, same paper key.
        with db:
            db.execute('DELETE FROM student_results')
        conflict = other | {'pack_id': lock['pack_id']}
        conflict['lock_hash'] = lock_digest(conflict)
        conflict_path = save_lock(root / 'id-conflict', conflict)

        audit = artifact_fixture(directory, lock)
        publishing(root, directory, lock)
        legacy_spec = lock['resolved_spec'] | {'legacy_provenance': {'version_source': '存档'}}
        legacy = lock | {'resolved_spec': legacy_spec, 'spec_hash': digest(legacy_spec)}
        legacy['lock_hash'] = lock_digest(legacy)
        imported = save_lock(root / 'imported', legacy)
        with patch('history_migration.backup_database', side_effect=AssertionError('拒绝采用不可创建备份')):
            reject(db, imported, 'LEGACY_LOCK_READ_ONLY')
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
        with patch('history_migration.backup_database', side_effect=AssertionError('资格未通过不备份')):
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
        with patch('history_migration.backup_database', side_effect=OSError('backup failed')) as backup:
            with TestCase().assertRaisesRegex(OSError, 'backup failed'):
                adopt_pack(directory)
            backup.assert_called_once_with(root / 'bank.sqlite3')
        assert state(db) == before
        try:
            adopt_pack(directory)
        except sqlite3.IntegrityError as exc:
            assert str(exc) == 'fixture second history insert', exc
        else:
            raise AssertionError('第二条历史写入应触发 SQLite 故障')
        assert state(db) == before  # Also checks that transactional DDL was rolled back.
        saved_db, = (root / 'history_backups').glob('bank.sqlite3.*.sqlite3')
        with closing(sqlite3.connect(saved_db.as_uri() + '?mode=ro', uri=True)) as copy:
            assert state(copy) == before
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
        with db:
            db.execute('''INSERT INTO student_results(student,paper_number,question_id,status,recorded_at)
                       VALUES (?,?,?,'wrong','fixture')''', (STUDENT, lock['pack_number'], first))
        before = state(db)
        with db:
            init_db.ensure_pack_schema(db)
        for filename in (AUDIT_NAME, 'student.pdf', 'teacher.docx', lock['ordered_items'][0]['card_relpath']):
            (directory / filename).unlink()
        with patch('history_migration.backup_database', side_effect=AssertionError('已采用重试不可备份')):
            assert adopt_pack(directory) == result | {'status': 'already_adopted'}
        assert state(db) == before
        reject(db, conflict_path, 'PACK_ID_CONFLICT')
        reject(db, root / 'other', 'PACK_NUMBER_CONFLICT')
        with db:
            db.execute('UPDATE packs SET lock_hash=?,lock_json=? WHERE pack_id=?',
                       (legacy['lock_hash'], canonical_json(legacy), legacy['pack_id']))
        with patch('history_migration.backup_database', side_effect=AssertionError('旧锁幂等查询不可备份')):
            assert adopt_pack(imported)['status'] == 'already_adopted'
        print('PASS read-only legacy lock, idempotent lookup, pre-DDL backup and backup failure rollback')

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
