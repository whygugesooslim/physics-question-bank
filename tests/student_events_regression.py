"""Exercise D4 student facts and the adoption transaction with disposable SQLite databases."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

import _test_setup  # Make sibling tools importable.

import init_db
import pack_adoption
from student_events import (PROGRESS_SNAPSHOT, RESULT_SNAPSHOT, StudentError, add_note,
                            apply_event, record_adopt_event, record_rows, resolve_student,
                            set_alias, taught_scope)


LIN, QIAO, ALIAS = '虚构_小林', '虚构_小乔', '林同学'
QUESTION = 'fixture-q1'


def snapshot(db, sql, params=()):
    return [tuple(row) for row in db.execute(sql, params)]


@contextmanager
def rejects(code):
    try:
        yield
    except StudentError as exc:
        assert exc.code == code == exc.details['code'], exc.details
    else:
        raise AssertionError(f'应拒绝：{code}')


def note(db, event_id, text, occurred_at=None, *, student=ALIAS, **options):
    with db:
        return add_note(db, student=student, text=text, event_id=event_id, occurred_at=occurred_at, **options)


def ingest(db, event_id, **facts):
    with db:
        return apply_event(db, event_id, dict(schema_version=1, student=ALIAS, **facts))


def state(db):
    return tuple(snapshot(db, f'SELECT * FROM {table} ORDER BY 1,2') for table in
                 ('student_results', 'student_events', 'student_progress'))


def legacy_fixture(db):
    db.executescript(init_db._BANK_SCHEMA)
    with db:
        db.executemany("INSERT INTO students(student,progress,updated_at,history_status,history_report) "
                       "VALUES (?,'自由文本 P1–P11','fixture','complete',?)",
                       ((LIN, '{"sources":{"fixture":{"unresolved_count":0}}}'), (QIAO, '{}')))
        for ident in (QUESTION, 'fixture-q2', 'fixture-q3'):
            db.execute('''INSERT INTO questions
                        (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
                         has_images,has_solution,card_relpath,status)
                        VALUES (?,?,?,'P1','直线运动','单选','虚构题面',0,0,'fixture','incomplete')''',
                       (ident, ident, ident))
        db.execute("INSERT INTO student_history VALUES (?,?,?,'虚构主题','2001-01-01')", (LIN, QUESTION, '旧包'))
        db.execute("INSERT INTO student_results VALUES (?,?,?,NULL,NULL,'partial','老师原话',1,'2001-01-01')",
                   (LIN, '外卷01', QUESTION))


def schema_and_identity(db, root):
    existing = tuple(snapshot(db, f'SELECT * FROM {table}') for table in
                     ('students', 'student_history', 'student_results'))
    assert taught_scope(db, LIN)['allowed_topics'] == []
    with rejects('STUDENT_UNRESOLVED'):
        resolve_student(db, ALIAS)
    assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='student_events'").fetchone()

    for _ in range(2):
        with db:
            db.execute('BEGIN IMMEDIATE')
            init_db.ensure_student_schema(db)
        assert snapshot(db, 'SELECT * FROM students') == existing[0]
        assert snapshot(db, 'SELECT * FROM student_history') == existing[1]
        assert snapshot(db, 'SELECT * FROM student_results') == [existing[2][0] + (None, None, None)]
        assert not any(state(db)[1:])

    with closing(sqlite3.connect(root / 'fresh.sqlite3')) as fresh:
        fresh.executescript(init_db.SCHEMA)
        for table in ('students', 'student_aliases', 'student_events', 'student_progress', 'student_results'):
            assert snapshot(fresh, f'PRAGMA table_info({table})') == snapshot(db, f'PRAGMA table_info({table})')
            assert snapshot(fresh, f'SELECT * FROM {table}') == []
    for table, key in (('student_history', ['student', 'pack_number', 'question_id']),
                       ('student_results', ['student', 'paper_number', 'question_id'])):
        assert [name for _, name in sorted((r[5], r[1]) for r in snapshot(db, f'PRAGMA table_info({table})')
                                           if r[5])] == key

    with db:
        assert set_alias(db, student=LIN, alias=ALIAS)['status'] == 'created'
        assert set_alias(db, student=ALIAS, alias=ALIAS)['status'] == 'already_set'
        for student, alias in ((LIN, QIAO), (QIAO, ALIAS)):
            with rejects('ALIAS_CONFLICT'):
                set_alias(db, student=student, alias=alias)
    assert resolve_student(db, ALIAS) == LIN
    with rejects('STUDENT_UNRESOLVED'):
        note(db, 'unresolved', '内容', student='陌生人')
    assert snapshot(db, 'SELECT alias,student FROM student_aliases') == [(ALIAS, LIN)]
    with db:
        db.execute("INSERT INTO student_history(student,question_id,pack_number,theme) VALUES ('旧名',?,'01','旧卷')",
                   (QUESTION,))
        with rejects('ALIAS_CONFLICT'):
            set_alias(db, student=QIAO, alias='旧名')
        assert init_db.used_questions(db, '旧名')[0] == {QUESTION}
        db.execute("INSERT INTO student_aliases VALUES ('旧名',?)", (QIAO,))
        for lookup in (taught_scope, init_db.used_questions):
            with rejects('STUDENT_AMBIGUOUS'):
                lookup(db, '旧名')
        assert init_db.used_questions(db, QIAO) == (set(), set())
        db.rollback()


def event_progress(db):
    raw = '  P1、P2 和 P5 已授完，P3 正在学。\n'
    assert note(db, 'initial', raw, '2025-01-10T08:00:00+08:00')['status'] == 'recorded'
    assert note(db, 'initial', raw, '2025-01-10T00:00:00Z')['status'] == 'already_recorded'
    assert note(db, 'initial', raw)['status'] == 'already_recorded'
    for change in (raw.strip(), 'P1 学完'):
        with rejects('EVENT_ID_CONFLICT'):
            note(db, 'initial', change)
    with db:
        assert add_note(db, student=LIN, text=raw)['event_id'] != add_note(db, student=LIN, text=raw)['event_id']
    proof = 'P1、P2 和 P5 已授完'
    progress = [dict(topic=code, status='taught', evidence=proof) for code in ('P1', 'P2', 'P5')]
    good_result = dict(paper_number='虚构卷', question_id=QUESTION, status='partial', evidence=proof)
    before = state(db)
    for bad in (dict(progress=[progress[0] | {'evidence': '原话没有这句'}]),
                dict(progress=[progress[0] | {'topic': 'P99'}]),
                dict(progress=[dict(topic='P3', status='learning', evidence='P3 正在学')]),
                dict(progress=[progress[0] | {'since': '2025-01-11'}]),
                dict(results=[good_result | {'score': 2, 'max_score': 2}]),
                dict(results=[good_result | {'assistance': 'guessed'}]),
                dict(results=[good_result | {'error_type': 'guessed'}]),
                dict(results=[good_result | {'concept_id': 'guessed'}])):
        with rejects('INVALID_PAYLOAD'):
            ingest(db, 'initial', **bad)
        assert state(db) == before
    assert snapshot(db, "SELECT raw_text,structured_json,applied_at FROM student_events WHERE event_id='initial'") == [
        (raw, None, None)]
    # Imported legacy notes may have second-resolution UTC timestamps.
    with db:
        db.execute("UPDATE student_events SET occurred_at=replace(occurred_at,'.000000+','+') "
                   "WHERE event_id='initial'")
    assert ingest(db, 'initial', progress=progress)['progress'] == 3
    with db:
        writes = db.total_changes
        assert apply_event(db, 'initial', dict(schema_version=1, student=LIN,
                           progress=list(reversed(progress)),
                           results=[], observations=[]))['status'] == 'already_applied'
        assert db.total_changes == writes
    with rejects('EVENT_ALREADY_APPLIED'):
        ingest(db, 'initial', progress=progress[:1])
    scope = taught_scope(db, ALIAS)
    assert scope['allowed_topics'] == ['P1', 'P2', 'P5'] and scope['up_to'] is None
    assert 'P3' in scope['unknown_topics'] and scope['events'] == ['initial']

    note(db, 'older', '那时 P5 未学', '2025-01-12')
    row = dict(topic='P5', status='not_taught', evidence='P5 未学', since='2025-01-02')
    assert ingest(db, 'older', progress=[row])['progress'] == 0
    note(db, 'same-time', 'P5 未学', '2025-01-10')
    before = state(db)
    with db:
        db.execute('BEGIN')
        with rejects('PROGRESS_CONFLICT'):
            apply_event(db, 'same-time', dict(schema_version=1, student=LIN,
                        results=[good_result | {'evidence': 'P5 未学'}],
                        progress=[row | {'since': '2025-01-10'}]))
        assert state(db) == before

    older = dict(status='taught', since=scope['progress'][2]['since'], event_id='initial')
    note(db, 'fix-p5', 'P5 当时没讲完', '2025-01-15', kind='correction', corrects_event_id='initial')
    fixed = dict(topic='P5', status='not_taught', expected=older, evidence='P5 当时没讲完')
    assert ingest(db, 'fix-p5', progress=[fixed])['progress'] == 1
    assert taught_scope(db, LIN)['up_to'] == 'P2'
    note(db, 'stale-p5', '再次更正同一旧值', '2025-01-16', kind='correction', corrects_event_id='initial')
    with rejects('CORRECTION_CONFLICT'):
        ingest(db, 'stale-p5', progress=[fixed | {'evidence': '再次更正同一旧值'}])


def adoption(db, root):
    lock = dict(pack_id='fixture-pack', student=LIN, pack_number='练习05', theme='虚构主题',
                rubric_version='4d-v1', spec_hash='fixture-spec', lock_hash='fixture-lock',
                resolved_spec=dict(student=LIN, history_policy='strict', family_policy='strict',
                                   groups=[dict(id='events', count=2, filters={})]),
                ordered_items=[dict(position=n, question_id=f'fixture-q{ident}', part_id='', group='events')
                               for n, ident in enumerate((3, 2), 1)])
    audit = dict(warnings=[])
    # This event transaction fixture has no card files. Exercise both QA calls before writing.
    decisions = {item['question_id']: dict(bucket=0) for item in lock['ordered_items']}
    with patch.object(pack_adoption, 'read_lock', return_value=lock), \
            patch.object(pack_adoption, 'validated_snapshot', return_value=(lock, [])) as validated, \
            patch.object(pack_adoption, 'check_questions', return_value=decisions) as checked, \
            patch('pack_audit.verify_layout_audit', return_value=audit):
        with db:
            init_db.ensure_concept_tables(db)
            for ident in ('fixture-q2', 'fixture-q3'):
                db.execute("""UPDATE questions SET status='ready', has_solution=1, solution_source='official'
                              WHERE id=?""", (ident,))
                db.execute("""INSERT INTO question_concept_scopes
                              (question_id,scope_status,required_topics_json) VALUES (?,'complete','["P1"]')""",
                           (ident,))
            db.execute('''CREATE TRIGGER fail_adopt_event BEFORE INSERT ON student_events WHEN NEW.kind='adopt'
                         BEGIN SELECT RAISE(ABORT,'fixture adopt event failure'); END''')
        before = state(db), snapshot(db, 'SELECT * FROM student_history')
        try:
            pack_adoption.adopt_pack(root)
        except sqlite3.IntegrityError as exc:
            assert str(exc) == 'fixture adopt event failure', exc
        else:
            raise AssertionError('采用事件失败时正式采用应回滚')
        assert before == (state(db), snapshot(db, 'SELECT * FROM student_history'))
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='packs'").fetchone()
        assert 'pack_id' not in [row[1] for row in snapshot(db, 'PRAGMA table_info(student_history)')]
        with db:
            db.execute('DROP TRIGGER fail_adopt_event')
        result = pack_adoption.adopt_pack(root)
        assert result['status'] == 'adopted'
        before = state(db), snapshot(db, 'SELECT * FROM student_history')
        assert pack_adoption.adopt_pack(root) == result | {'status': 'already_adopted'}
        with db:
            assert record_adopt_event(db, lock, result['adopted_at'])['status'] == 'already_recorded'
        assert before == (state(db), snapshot(db, 'SELECT * FROM student_history'))
        assert validated.call_count == checked.call_count == 2
        assert all(call.args[1] == lock['ordered_items'] and call.kwargs['teaching_plan'] is None
                   for call in checked.call_args_list)
    events = snapshot(db, "SELECT event_id,source,raw_text,structured_json FROM student_events WHERE kind='adopt'")
    assert len(events) == 1 and events[0][:3] == ('adopt:fixture-pack', 'system', '')
    assert json.loads(events[0][3])['pack_id'] == 'fixture-pack'
    assert set(snapshot(db, "SELECT question_id,pack_id FROM student_history WHERE pack_number='练习05'")) == {
        ('fixture-q2', 'fixture-pack'), ('fixture-q3', 'fixture-pack')}


def event_results(db):
    note(db, 'mark', '练习05第二题答错了', '2025-02-01')
    row = dict(pack_number='练习05', ordinal=2, status='wrong', assistance='independent', reviewed=1,
               error_type='unknown', error_reason='批改原话', evidence='第二题答错了')
    by_id = dict(paper_number='练习05', question_id='fixture-q2', status='wrong', evidence=row['evidence'])
    for bad, code in ((by_id, 'INVALID_ORDINAL'), (row | {'ordinal': 3}, 'INVALID_ORDINAL'),
                      (row | {'ordinal': True}, 'INVALID_ORDINAL'),
                      (row | {'question_id': 'fixture-q3'}, 'INVALID_PAYLOAD'),
                      (row | {'pack_number': '旧包'}, 'PACK_NOT_ADOPTED'),
                      (dict(paper_number='外卷', status='wrong', evidence=row['evidence']), 'INVALID_PAYLOAD')):
        with rejects(code):
            ingest(db, 'mark', results=[bad])
    assert ingest(db, 'mark', results=[row])['results'] == 1
    assert snapshot(db, "SELECT question_id FROM student_results WHERE paper_number='练习05'") == [('fixture-q2',)]

    note(db, 'hint', '第二题经提示后答对', '2025-02-02')
    observation = dict(pack_number='练习05', ordinal=2, status='correct', assistance='assisted',
                       evidence='经提示后答对')
    original = snapshot(db, 'SELECT * FROM student_results')
    with rejects('RESULT_CONFLICT'):
        ingest(db, 'hint', results=[observation])
    assert ingest(db, 'hint', observations=[observation])['observations'] == 1
    assert snapshot(db, 'SELECT * FROM student_results') == original
    stored = json.loads(db.execute("SELECT structured_json FROM student_events WHERE event_id='hint'").fetchone()[0])
    assert stored['observations'][0]['question_id'] == 'fixture-q2'

    def old_result(paper):
        return dict(db.execute(f"SELECT {','.join(RESULT_SNAPSHOT)} FROM student_results WHERE paper_number=?",
                               (paper,)).fetchone())

    legacy = old_result('外卷01')
    assert legacy['status'] == 'partial' and all(legacy[x] is None for x in ('score', 'max_score', 'event_id'))
    with db, rejects('CORRECTION_CONFLICT'):
        add_note(db, student=QIAO, text='另一学生', kind='correction', corrects_event_id='mark')
    note(db, 'fix-legacy', '旧成绩改为错', '2025-02-03', kind='correction')
    target = dict(paper_number='外卷01', question_id=QUESTION, status='wrong',
                  expected=legacy, evidence='旧成绩改为错')
    assert ingest(db, 'fix-legacy', results=[target])['results'] == 1
    assert old_result('外卷01') == legacy | {'status': 'wrong', 'event_id': 'fix-legacy',
                                           'recorded_at': old_result('外卷01')['recorded_at']}

    mark = old_result('练习05')
    correction = dict(pack_number='练习05', ordinal=2, status='partial', expected=mark, evidence='更正原批改')
    for ident, when in (('late-fix', '2025-01-31'), ('fix-mark', '2025-02-10'), ('stale-mark', '2025-02-11')):
        note(db, ident, '更正原批改', when, kind='correction', corrects_event_id='mark')
    with rejects('CORRECTION_CONFLICT'):
        ingest(db, 'late-fix', results=[correction])
    assert ingest(db, 'fix-mark', results=[correction])['results'] == 1
    assert ingest(db, 'fix-mark', results=[correction])['status'] == 'already_applied'
    with rejects('CORRECTION_CONFLICT'):
        ingest(db, 'stale-mark', results=[correction])
    updated = old_result('练习05')
    assert (updated['status'], updated['score'], updated['reviewed'], updated['assistance']) == (
        'partial', None, 1, 'independent')
    evidence = json.loads(db.execute("SELECT structured_json FROM student_events WHERE event_id='fix-mark'").fetchone()[0])
    assert evidence['results'][0]['expected'] == mark
    saved_mark = json.loads(db.execute("SELECT structured_json FROM student_events WHERE event_id='mark'").fetchone()[0])
    assert saved_mark['results'][0]['status'] == 'wrong'


def cli_records(db):
    outside = dict(student=ALIAS, paper_number='练习05', question_id=QUESTION, status='wrong')
    inside = dict(outside, question_id='fixture-q3')
    before = state(db)
    with db, rejects('INVALID_ORDINAL'):
        record_rows(db, [inside, outside])
    assert state(db) == before
    with db:
        batch = [inside, dict(outside, student=QIAO)]
        saved = record_rows(db, batch)
        assert saved['inserted'] == 2 and record_rows(db, batch)['inserted'] == 0
        contents = [json.loads(r[0])['results'][0] for r in db.execute(
            'SELECT structured_json FROM student_events WHERE event_id IN (?,?) ORDER BY student',
            saved['event_ids'])]
        assert [r.get('ordinal') for r in contents if r['question_id'] == 'fixture-q3'] == [1]
        assert 'ordinal' not in next(r for r in contents if r['question_id'] == QUESTION)
    row = dict(student=ALIAS, paper_number='外卷12', question_id=QUESTION, status='partial', max_score='4',
               assistance='unknown', error_type='omission', reviewed='1')
    before = state(db)
    with db:
        db.execute('BEGIN')
        with rejects('STUDENT_UNRESOLVED'):
            record_rows(db, [row, row | {'student': '未登记'}])
        assert state(db) == before
    with db:
        result = record_rows(db, [row, row | {'student': LIN, 'max_score': 4}])
        assert result['records'] == result['inserted'] == len(result['event_ids']) == 1
        writes = db.total_changes
        assert record_rows(db, [row])['inserted'] == 0
        assert db.total_changes == writes
        before = state(db)
        with rejects('RESULT_CONFLICT'):
            record_rows(db, [row | {'student': QIAO}, row | {'status': 'correct'}])
        assert state(db) == before
    assert snapshot(db, "SELECT source,raw_text FROM student_events WHERE event_id=?", result['event_ids']) == [
        ('cli_record', '')]
    assert snapshot(db, "SELECT score,max_score,status,assistance FROM student_results WHERE paper_number='外卷12'") == [
        (None, 4.0, 'partial', 'unknown')]


def main():
    with TemporaryDirectory(prefix='physics-student-events-') as directory:
        root = Path(directory).resolve()
        with patch.object(init_db, 'DB', root / 'bank.sqlite3'), closing(init_db.connect(create=True)) as db:
            legacy_fixture(db)
            schema_and_identity(db, root)
            event_progress(db)
            adoption(db, root)
            event_results(db)
            cli_records(db)
            assert snapshot(db, 'PRAGMA foreign_key_check') == []
    print('student_events_regression: DDL x2, identity, progress, events, results, adoption rollback/retry OK')


if __name__ == '__main__':
    main()
