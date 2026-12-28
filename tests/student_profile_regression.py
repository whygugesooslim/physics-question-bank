"""D4 CLI, performance, and next-pack checks against a synthetic bank."""

from contextlib import closing
import csv
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from _test_setup import ROOT

import init_db
from student_events import RESULT_SNAPSHOT


STUDENT = '回归甲'
ALIAS = '回归别名'
TAG = '回归技能'
IDS = {name: f'Q{number:024x}' for number, name in enumerate((
    'history', 'history-alt', 'wrong', 'wrong-alt', 'partial', 'correct', 'ungraded',
    'next-a', 'next-b', 'skill', 'topic', 'incomplete', 'untaught', 'unrated',
), 1)}


def dump(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def question(db, root, name, family, topic, tags, *, status='ready', rated=True):
    ident = IDS[name]
    path = Path('cards') / ident / 'card.json'
    digest = sha256(ident.encode()).hexdigest()
    db.execute('''INSERT INTO questions
        (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
         has_images,has_solution,card_relpath,solution_source,status)
        VALUES (?,?,?,?,?,'单选',?,0,1,?,'official',?)''',
               (ident, family, digest, topic, topic, ident, str(path), status))
    db.execute("INSERT INTO question_concept_scopes(question_id,scope_status,required_topics_json)"
               " VALUES (?,'complete',?)", (ident, json.dumps([topic])))
    if rated:
        db.execute('''INSERT INTO question_profiles
            (question_id,part_id,rubric_version,info,insight,integration,reasoning_load,math_load,
             context_role,facts,key_move,after_hint,skill_tags_json,derived_tags_json,overall_level,review_status)
            VALUES (?,'','4d-v1',1,2,1,0,1,'none','facts','move','hint',?,'[]','L3','reviewed')''',
                   (ident, json.dumps(tags)))
    else:
        db.execute("""INSERT INTO question_profiles(question_id,rubric_version,facts,key_move,after_hint,
                      skill_tags_json,derived_tags_json,review_status)
                      VALUES (?,'4d-v1','unresolved:input_missing; run_id=fixture','','','[]','[]','draft')""",
                   (ident,))
    (root / path).parent.mkdir(parents=True)
    line = [dict(kind='paragraph', runs=[dict(kind='text', value='虚构回归题')])]
    dump(root / path, dict(id=ident, family_id=family, content_hash=digest, status=status,
                           question_type='单选', topic_code=topic, stem=line, options=[], parts=[], sources=[],
                           answer=line, solution=line, solution_source='official'))


def seed(db, root):
    db.executescript(init_db._BANK_SCHEMA + init_db.CONCEPT_SCHEMA + init_db.BANK_META + ';')
    db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v1')")
    for name, family in (('history', 'reg-h'), ('history-alt', 'reg-h'), ('wrong', 'reg-w'),
                         ('wrong-alt', 'reg-w'), ('partial', 'reg-p'), ('next-a', 'reg-next'),
                         ('next-b', 'reg-next')):
        question(db, root, name, family, 'P1', [TAG])
    question(db, root, 'correct', 'reg-c', 'P2', [])
    question(db, root, 'ungraded', 'reg-u', 'P2', [])
    question(db, root, 'skill', 'reg-skill', 'P5', [TAG])
    question(db, root, 'topic', 'reg-topic', 'P1', [])
    question(db, root, 'incomplete', 'reg-bad', 'P1', [TAG], status='incomplete')
    question(db, root, 'untaught', 'reg-untaught', 'P3', [TAG])
    question(db, root, 'unrated', 'reg-unrated', 'P1', [TAG], rated=False)
    db.executemany("INSERT INTO student_history(student,question_id,pack_number,theme) VALUES "
                   "(?,?, 'old','回归')", [(STUDENT, IDS['history']), ('仅历史', IDS['history']),
                                           ('仅历史', IDS['unrated'])])
    db.execute("""INSERT INTO student_results(student,paper_number,question_id,status,recorded_at)
                  VALUES ('仅成绩旧档','01',?,'wrong','2000-01-01')""", (IDS['unrated'],))


ENTRY = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv.pop(1))
import init_db
init_db.DB = Path.cwd() / 'db' / 'physics_bank.sqlite3'
import card_store
card_store.ROOT = Path.cwd()
if sys.argv.pop(1) == 'profile':
    import student_profile
    student_profile.ROOT = Path.cwd()
    raise SystemExit(student_profile.main())
import check_pack
raise SystemExit(check_pack.main())
"""


def main():
    with TemporaryDirectory(prefix='physics-student-') as directory:
        box = Path(directory)
        (box / 'db').mkdir()
        path = box / 'db/physics_bank.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            seed(db, box)

        def run(tool, *args):
            return subprocess.run([sys.executable, '-B', '-c', ENTRY, str(ROOT / 'tools'), tool, *args],
                                  cwd=box, capture_output=True, text=True)

        def cli(*args, code=None):
            result = run('profile', *args, '--json')
            assert result.returncode == (2 if code else 0), result.stderr or result.stdout
            payload = json.loads(result.stdout)
            if code:
                assert payload['code'] == code, payload
            return payload

        def pack(*args, code='OK'):
            result = run('pack', *args)
            assert result.returncode == (0 if code == 'OK' else 1), result.stderr or result.stdout
            payload = json.loads(result.stdout)
            assert payload['code'] == code, payload
            return payload

        def ingest(event, *, student=ALIAS, code=None, **facts):
            dump(box / 'parsed.json', dict(schema_version=1, student=student, **facts))
            return cli('ingest', '--event', event, '--file', 'parsed.json', code=code)

        def note(event, text, *options, student=ALIAS):
            return cli('note', '--student', student, '--event-id', event, '--text', text, *options)

        def record(name, status, *options, paper='01'):
            return ('record', '--student', ALIAS, '--paper', paper, '--id', IDS[name], '--status', status, *options)

        def state(db):
            return tuple(db.execute(sql).fetchall() for sql in (
                "SELECT name,sql FROM sqlite_schema ORDER BY name",
                "SELECT * FROM students ORDER BY student",
                "SELECT * FROM student_history ORDER BY student,question_id",
                "SELECT * FROM student_results ORDER BY student,question_id",
            ))

        # Ordinary commands cannot create a bank, or mistake an unrelated file for one.
        diary = path.parent / 'history_backups'
        original = path.with_suffix('.saved')
        path.rename(original)
        for mode in ('absent', 'empty', 'other'):
            if mode == 'empty':
                path.touch()
            elif mode == 'other':
                with closing(sqlite3.connect(path)) as wrong:
                    wrong.execute('CREATE TABLE unrelated(value)')
            prior = path.read_bytes() if path.exists() else None
            assert run('profile', 'upsert', '--student', STUDENT).returncode == 2
            assert (path.read_bytes() if path.exists() else None) == prior and not diary.exists()
        path.unlink()
        original.rename(path)
        # A failed recovery point must prevent even the legacy schema migration.
        diary.write_bytes(b'blocked')
        prior = path.read_bytes()
        assert run('profile', 'upsert', '--student', STUDENT).returncode == 2
        assert path.read_bytes() == prior
        diary.unlink()

        with closing(sqlite3.connect(path)) as db, db:
            before = state(db)
            assert cli('show', '--student', '仅历史')['history_by_difficulty'] == {'L3': 1, '未评级/缺画像': 1}
            legacy = cli('show', '--student', '仅成绩旧档')
            assert legacy['profile'] is None and legacy['results_by_difficulty']['未评级/缺画像']['wrong'] == 1
            assert legacy['mastery']['groups']['unknown']['scored_questions'] == 1
            assert cli('weakness', '--student', '仅成绩旧档')['topics']['P1']['wrong'] == 1
            assert state(db) == before
            for _ in range(2):
                init_db.ensure_student_schema(db)
            assert not db.execute('SELECT * FROM students').fetchall()
            assert state(db)[2] == before[2]
            upgraded = state(db)[3]
            assert [row[:-3] for row in upgraded] == before[3] and upgraded[0][-3:] == (None, None, None)

        cli('note', '--student', '仅历史', '--text', '尚未建档', code='STUDENT_UNRESOLVED')
        assert cli('show', '--student', '仅历史')['profile'] is None
        assert not diary.exists()

        def before_first_write(sql, expected):
            snapshot, = diary.glob('*.sqlite3')
            with closing(sqlite3.connect(snapshot.as_uri()+'?mode=ro', uri=True)) as prior:
                assert prior.execute(sql).fetchone() == (expected,)
            snapshot.unlink()  # Simulate the next day's first write, including a stale verification stamp.

        cli('upsert', '--student', STUDENT, '--grade', '高二', '--level', '中等', '--progress', 'P11',
            '--no-legacy-history')
        before_first_write('SELECT COUNT(*) FROM students', 0)
        cli('alias', '--student', STUDENT, '--alias', ALIAS)
        before_first_write('SELECT COUNT(*) FROM student_aliases', 0)
        assert cli('alias', '--student', STUDENT, '--alias', ALIAS)['status'] == 'already_set'
        assert not list(diary.glob('*.sqlite3'))
        cli('alias', '--student', ALIAS, '--alias', '仅历史', code='ALIAS_CONFLICT')
        cli('alias', '--student', ALIAS, '--alias', '仅成绩旧档', code='ALIAS_CONFLICT')
        profile = cli('upsert', '--student', ALIAS, '--target', '80', '--notes', '课后巩固')
        assert (profile['student'], profile['grade'], profile['level'], profile['progress'], profile['target']) == (
            STUDENT, '高二', '中等', 'P11', '80')
        before_first_write('SELECT target FROM students', '')
        assert cli('upsert', '--student', ALIAS, '--target', '80') == profile
        assert cli('show', '--student', ALIAS)['progress']['allowed_topics'] == []
        spec = dict(student=ALIAS, pack_number='下一包', theme='虚构训练',
                    groups=[dict(id='group', count=1, filters={'id': [IDS['next-a']]})])
        dump(box / 'spec.json', spec)
        pack('--spec', 'spec.json', '--out', 'missing-scope', code='SCOPE_REQUIRED')
        assert not list(diary.glob('*.sqlite3'))
        note('taught', 'P1、P2、P5 均已授完。', '--occurred-at', '2025-01-02')
        before_first_write('SELECT COUNT(*) FROM student_events', 0)
        assert note('taught', 'P1、P2、P5 均已授完。')['status'] == 'already_recorded'
        assert not list(diary.glob('*.sqlite3'))
        facts = [dict(topic=topic, status='taught', evidence='P1、P2、P5 均已授完。') for topic in ('P1', 'P2', 'P5')]
        assert ingest('taught', progress=facts)['progress'] == 3
        before_first_write('SELECT COUNT(*) FROM student_progress', 0)
        assert ingest('taught', student=STUDENT, progress=facts)['status'] == 'already_applied'
        assert not list(diary.glob('*.sqlite3'))
        assert 'external_questions' not in cli('show', '--student', ALIAS)['recent_events'][0]['payload']
        assert ingest('taught', progress=facts, external_questions=[])['status'] == 'already_applied'
        ingest('taught', progress=[], code='EVENT_ALREADY_APPLIED')
        note('late', '当时 P5 尚未授完。', '--occurred-at', '2025-01-01')
        assert ingest('late', progress=[dict(topic='P5', status='not_taught', evidence='P5 尚未授完。')])['progress'] == 0
        show = cli('show', '--student', ALIAS)
        assert show['progress']['allowed_topics'] == ['P1', 'P2', 'P5'] and show['progress']['up_to'] is None
        assert 'P3' in show['progress']['unknown_topics'] and show['aliases'] == [ALIAS]

        rows = [dict(student=ALIAS, paper_number='01', question_id=IDS['wrong'], status='wrong',
                     assistance='independent'),
                dict(student=ALIAS, paper_number='01', question_id=IDS['ungraded'], status='ungraded')]
        dump(box / 'results.json', rows)
        before_first_write('SELECT COUNT(*) FROM student_results', 1)
        assert cli('record', '--file', 'results.json')['records'] == 2
        before_first_write('SELECT COUNT(*) FROM student_results', 1)
        assert cli('record', '--file', 'results.json')['inserted'] == 0
        assert not list(diary.glob('*.sqlite3'))
        (box / 'results.jsonl').write_text(json.dumps(dict(rows[0], student='仅成绩')) + '\n', encoding='utf-8')
        assert cli('record', '--file', 'results.jsonl', code='STUDENT_UNRESOLVED')['row'] == 1
        cli('upsert', '--student', '仅成绩', '--no-legacy-history')
        cli('record', '--file', 'results.jsonl')
        with (box / 'results.csv').open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['student', 'paper_number', 'question_id', 'status', 'score', 'max_score'])
            writer.writerow([STUDENT, '01', IDS['partial'], 'partial', 2, 4])
            writer.writerow([STUDENT, '01', IDS['correct'], 'correct', 6, 6])
        cli('record', '--csv', 'results.csv')
        change = record('wrong', 'wrong', '--score', '0', '--max-score', '2', '--reason', '模型判断')
        conflict = cli(*change, code='RESULT_CONFLICT')
        expected = conflict['current']
        event = expected['event_id']
        assert set(expected) == set(RESULT_SNAPSHOT)
        correction = ('--kind', 'correction', '--corrects-event', event)
        note('correct-record', '错题得分 0/2，错因是模型判断。', *correction)
        updated = dict(paper_number='01', question_id=IDS['wrong'], status='wrong', score=0,
                       max_score=2, error_reason='模型判断', expected=expected, evidence='错因是模型判断。')
        assert ingest('correct-record', results=[updated])['results'] == 1
        note('stale-correction', '模型判断错。', *correction)
        ingest('stale-correction', results=[updated | dict(evidence='模型判断错。')], code='CORRECTION_CONFLICT')
        dump(box / 'bad.json', [dict(rows[0], student='仅成绩', paper_number='02'),
                               dict(rows[0], question_id='unknown')])
        assert cli('record', '--file', 'bad.json', code='INVALID_PAYLOAD')['row'] == 2
        assert cli('show', '--student', '仅成绩')['result_count'] == 1
        show = cli('show', '--student', ALIAS)
        assert (show['history_count'], show['result_count'], show['graded']) == (1, 4, 3)
        assert show['accuracy'] == 1/3 and show['score_rate'] == 8/12
        assert {STUDENT, '仅历史', '仅成绩', '仅成绩旧档'} <= {row['student'] for row in cli('show')}

        from student_performance import query_conditions, summarize
        def sample(count, score, assistance):
            rows = [dict(question_id=str(i), assistance=assistance, status='partial',
                         score=score, max_score=100) for i in range(count)]
            return dict(groups=summarize(rows), sample_insufficient=count < 3)
        concepts = {'strong': sample(3, 99, 'independent'), 'weak': sample(2, 0, 'independent'),
                    'unknown': sample(4, 0, 'unknown')}
        gap = dict(question_id='g', status='wrong', assistance='unknown', topic_code='P3', skill_tags=['a'])
        conditions = query_conditions([gap], concepts, {'g'})
        assert [x['filters']['concept'][0] for x in conditions] == ['weak', 'strong']
        assert conditions[0]['sample_insufficient']
        weak = cli('weakness', '--student', ALIAS, '--recommend', '--limit', '3')
        assert all(x['assistance'] == ['independent'] for x in weak['query_conditions'])
        assert weak['topics']['P1']['wrong'] == weak['skills'][TAG]['partial'] == 1
        assert weak['skills'][TAG]['mean_score_rate'] == .25
        assert weak['dimensions']['insight']['2']['samples'] == 4
        assert {r['question_id'] for r in weak['unreviewed']} == {IDS['wrong'], IDS['partial']}
        assert [r['id'] for r in weak['recommendations']] == [IDS['next-a'], IDS['skill'], IDS['topic']]
        expanded = cli('weakness', '--student', ALIAS, '--recommend', '--limit', '10')
        assert [r['id'] for r in expanded['recommendations']] == [
            IDS[name] for name in ('history-alt', 'wrong-alt', 'next-a', 'next-b', 'skill', 'topic')]
        reuse = expanded['recommendation_context']['family_reuse']
        assert reuse['second_pass'] and reuse['historical_count'] == 2 and reuse['repeated_count'] == 1

        with closing(sqlite3.connect(path)) as db, db:
            db.row_factory = sqlite3.Row
            current = dict(db.execute(f"SELECT {','.join(RESULT_SNAPSHOT)} FROM student_results "
                                      "WHERE student=? AND question_id=?", (STUDENT, IDS['wrong'])).fetchone())
        edit = record('wrong', 'wrong', '--score', '0', '--max-score', '2', '--reason', '模型判断', '--reviewed')
        cli(*edit, code='RESULT_CONFLICT')
        note('reviewed', '已核对错题。', '--kind', 'correction', '--corrects-event', 'correct-record')
        ingest('reviewed', results=[updated | dict(reviewed=1, expected=current, evidence='已核对错题。')])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE student_results SET recorded_at='2000-01-01' WHERE student=? AND question_id=?",
                       (STUDENT, IDS['wrong']))
            saved = db.execute("SELECT * FROM student_results WHERE student=? AND question_id=?",
                               (STUDENT, IDS['wrong'])).fetchone()
        assert cli(*edit)['inserted'] == 0
        assert cli(*change)['inserted'] == 0
        cli(*change, '--reviewed', '0', code='RESULT_CONFLICT')
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT * FROM student_results WHERE student=? AND question_id=?",
                              (STUDENT, IDS['wrong'])).fetchone() == saved
        assert [r['question_id'] for r in cli('weakness', '--student', ALIAS)['unreviewed']] == [IDS['partial']]

        verify_packs_and_mastery(box, path, cli, pack, ingest, note, record, spec)
        print('D4: 幂等 DDL、旧档只读、单题与 JSON/JSONL/CSV、冲突与更正、表现分组、范围锁及下一包通过')
        verify_photo_notes(box, path, run, cli, pack, ingest)
        print('D4 照片：混合批次、旧载荷重试、无题号定位、待核展示与范围内避重推荐通过')


def verify_packs_and_mastery(box, path, cli, pack, ingest, note, record, spec):
    candidates = [IDS[name] for name in ('next-a', 'next-b', 'skill', 'untaught')]
    spec['groups'][0]['filters']['id'] = candidates
    dump(box / 'spec.json', spec)
    pack('--spec', 'spec.json', '--out', 'auto')
    lock = json.loads((box / 'auto/pack_lock.json').read_text())
    saved = lock['resolved_spec']
    assert lock['student'] == STUDENT and saved['allowed_topics'] == ['P1', 'P2', 'P5']
    assert saved['scope_basis'] == dict(source='student_progress', events=['taught'])
    assert lock['ordered_items'][0]['question_id'] != IDS['untaught']

    explicit = spec | dict(allowed_topics=['P3'], pack_number='临时范围')
    dump(box / 'explicit.json', explicit)
    pack('--spec', 'explicit.json', '--out', 'explicit')
    locked_explicit = json.loads((box / 'explicit/pack_lock.json').read_text())
    assert locked_explicit['ordered_items'][0]['question_id'] == IDS['untaught']
    assert locked_explicit['resolved_spec']['scope_basis'] == {'source': 'explicit'}
    assert cli('show', '--student', ALIAS)['progress']['allowed_topics'] == ['P1', 'P2', 'P5']

    dump(box / 'legacy.json', spec | dict(student='仅历史', allowed_topics=['P1']))
    legacy_draft = pack('--spec', 'legacy.json', '--out', 'legacy-draft')
    assert legacy_draft['history_coverage']['policy'] == 'strict'
    assert legacy_draft['history_note'] == '仅排除已知历史'
    legacy = pack('--spec', 'legacy.json', '--history-policy', 'known-only', '--out', 'known-legacy')
    assert legacy['history_coverage']['status'] == 'unknown' and legacy['history_note'] == '仅排除已知历史'
    note('prefix', 'P5 尚未授完，已完成 P1 和 P2。', '--occurred-at', '2025-01-03')
    ingest('prefix', progress=[dict(topic='P5', status='not_taught', evidence='P5 尚未授完')])
    progress = cli('show', '--student', ALIAS)['progress']
    assert progress['up_to'] == 'P2' and progress['not_taught'] == ['P5']
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE bank_meta SET value='4d-v2' WHERE key='active_rubric_version'")
        db.execute("""INSERT INTO question_profiles(question_id,rubric_version,facts,key_move,after_hint,
                      skill_tags_json,derived_tags_json,review_status)
                      VALUES (?,'4d-v2','unresolved:input_missing; run_id=fixture','','','[]','[]','draft')""",
                   (IDS['unrated'],))
        db.executemany('''INSERT INTO question_profiles(question_id,rubric_version,info,insight,integration,
                       reasoning_load,math_load,context_role,facts,key_move,after_hint,skill_tags_json,
                       derived_tags_json,overall_level,review_status)
                       VALUES (?,'4d-v2',0,0,0,0,0,'none','facts','move','hint',?,'[]','L1','reviewed')''',
                       [(ident, json.dumps([TAG])) for ident in candidates])
    legacy = cli('show', '--student', '仅成绩旧档')
    assert legacy['rubric_version'] == '4d-v2'
    assert legacy['results_by_difficulty']['未评级/缺画像']['wrong'] == 1
    assert pack('--lock', 'auto/pack_lock.json')['rubric_version'] == '4d-v1'
    issue = pack('--lock', 'auto/pack_lock.json', '--swap', '1=' + IDS['untaught'],
                 '--out', 'out-of-scope', code='SWAP_INVALID')
    assert issue['invalid_positions'][0]['code'] == 'OUT_OF_SCOPE'
    previous = lock['ordered_items'][0]['question_id']
    if previous != IDS['skill']:
        # P5 was taught when the pack was locked, but has since been corrected.
        issue = pack('--lock', 'auto/pack_lock.json', '--swap', '1=' + IDS['skill'],
                     '--out', 'withdrawn-topic', code='SWAP_INVALID')
        assert issue['invalid_positions'][0]['code'] == 'OUT_OF_SCOPE'
        assert issue['invalid_positions'][0]['allowed_topics'] == ['P1', 'P2']
    next_id = IDS['next-a'] if previous != IDS['next-a'] else IDS['next-b']
    pack('--lock', 'auto/pack_lock.json', '--swap', '1=' + next_id, '--out', 'swapped')
    swapped = json.loads((box / 'swapped/pack_lock.json').read_text())
    assert swapped['rubric_version'] == '4d-v2' and swapped['pack_id'] != lock['pack_id']
    assert swapped['resolved_spec']['allowed_topics'] == saved['allowed_topics']
    assert swapped['resolved_spec']['scope_basis'] == saved['scope_basis']
    assert json.loads((box / 'auto/pack_lock.json').read_text()) == lock

    # Seed a previously adopted snapshot. D3's adoption transaction is tested separately.
    with closing(sqlite3.connect(path)) as db, db:
        init_db.ensure_pack_schema(db)
        db.execute("INSERT INTO packs VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (swapped['pack_id'], STUDENT, swapped['pack_number'], swapped['theme'], swapped['rubric_version'],
                    swapped['spec_hash'], swapped['lock_hash'], json.dumps(swapped), '{}', '2025-01-04'))
        db.execute("""INSERT INTO student_history(student,question_id,pack_number,theme,pack_id)
                      VALUES (?,?,?,?,?)""", (STUDENT, next_id, swapped['pack_number'], swapped['theme'],
                                              swapped['pack_id']))
        db.executemany("INSERT INTO concepts(id,name,dimension,topic_code,aliases_json) VALUES (?,?,'concept','P1','[]')",
                       [('fixture-main', '虚构主考点'), ('fixture-shared', '虚构共用考点'),
                        ('fixture-rule', '规则线索')])
        db.executemany("INSERT INTO question_concepts(question_id,concept_id,role,confidence) VALUES (?,?,'primary',?)",
                       [(IDS[name], 'fixture-main', 'reviewed') for name in ('wrong', 'correct', 'ungraded')] +
                       [(next_id, 'fixture-main', 'llm'), (IDS['wrong'], 'fixture-shared', 'consensus'),
                        (IDS['partial'], 'fixture-rule', 'rule')])
    number = swapped['pack_number']
    cli(*record('correct', 'wrong', paper=number), code='INVALID_ORDINAL')
    first = dict(student=ALIAS, paper_number=number, question_id=next_id, status='wrong')
    batch = [first, dict(first, question_id=IDS['correct'])]
    dump(box / 'outside.json', batch)
    with (box / 'outside.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(first))
        writer.writeheader()
        writer.writerows(batch)
    for flag, name in (('--file', 'outside.json'), ('--csv', 'outside.csv')):
        assert cli('record', flag, name, code='INVALID_ORDINAL')['row'] == 2
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute('SELECT 1 FROM student_results WHERE paper_number=?', (number,)).fetchone()
    note('pack-result', '下一包第 1 题独立作答错误。')
    item = dict(pack_number=swapped['pack_number'], ordinal=1, status='wrong', assistance='independent',
                evidence='第 1 题独立作答错误。')
    ingest('pack-result', results=[item | dict(ordinal=2)], code='INVALID_ORDINAL')
    assert cli('show', '--student', ALIAS)['recent_events'][0]['payload'] is None
    assert ingest('pack-result', results=[item])['results'] == 1
    assert cli('record', '--student', ALIAS, '--paper', number, '--id', next_id,
               '--status', 'wrong')['inserted'] == 0
    note('observation', '下一包第 1 题提示后答对。')
    obs = item | dict(status='correct', assistance='assisted', evidence='第 1 题提示后答对。')
    assert ingest('observation', observations=[obs])['observations'] == 1
    assert cli('mastery', '--student', ALIAS)['sample_insufficient']
    first = cli(*record('correct', 'correct', '--assistance', 'independent', paper='独立前测'))
    cli(*record('correct', 'correct', '--assistance', 'assisted', paper='提示后'))
    cli(*record('correct', 'ungraded', '--assistance', 'independent', paper='待阅卷'))
    cli(*record('correct', 'partial', '--assistance', 'independent', paper='无分值部分完成'))
    cli(*record('correct', 'wrong', '--assistance', 'independent', paper='独立后测'))
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        expected = dict(db.execute(f"SELECT {','.join(RESULT_SNAPSHOT)} FROM student_results "
                                   "WHERE student=? AND paper_number='独立前测'", (STUDENT,)).fetchone())
    note('earlier-correction', '独立前测的备注补正。', '--kind', 'correction', '--corrects-event', first['event_ids'][0])
    ingest('earlier-correction', results=[dict(paper_number='独立前测', question_id=IDS['correct'],
                                               error_reason='备注补正', expected=expected, evidence='备注补正')])
    mastery = cli('mastery', '--student', ALIAS)
    indep = mastery['groups']['independent']
    assert (indep['earned'], indep['possible'], indep['scored_questions'], indep['repeat_count']) == (0, 4, 3, 3)
    assert indep['partial_without_score'] == 1 and mastery['groups']['assisted']['scored_questions'] == 1
    assert next(row for row in indep['evidence'] if row['question_id'] == IDS['correct'])['paper_number'] == '独立后测'
    unknown = mastery['groups']['unknown']
    assert (unknown['scored_questions'], unknown['earned'], unknown['possible'], unknown['score_rate']) == (2, 8, 10, .75)
    assert [r['question_id'] for r in indep['evidence'] if r['shared_evidence']] == [IDS['wrong']]
    assert mastery['ranked_concepts'] == ['fixture-main']
    assert mastery['concepts']['fixture-shared']['sample_insufficient']
    assert {r['question_id']: r['reason'] for r in mastery['coverage_gaps']}[IDS['partial']] == 'rule_only'
    show = cli('show', '--student', ALIAS)
    assert show['results_by_difficulty']['未评级/缺画像']['wrong'] >= 1 and len(show['recent_events']) == 5

    denied = spec | dict(pack_number='又一包', allowed_topics=['P1', 'P2', 'P5'],
                         groups=[dict(id='used', count=1, filters={'id': [next_id]})])
    dump(box / 'denied.json', denied)
    shortage = pack('--spec', 'denied.json', '--out', 'used-again', code='PACK_SHORTAGE')
    assert {'code': 'KNOWN_USED_ID', 'group': 'used', 'count': 1} in shortage['binding_constraints']
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE students SET history_status='unknown' WHERE student=?", (STUDENT,))
    draft = cli('weakness', '--student', ALIAS, '--recommend')
    assert draft['recommendation_context']['history_note'] == '仅排除已知历史'
    weak = cli('weakness', '--student', ALIAS, '--recommend', '--history-policy', 'known-only')
    assert weak['recommendation_context']['history_note'] == '仅排除已知历史'
    assert next_id not in {row['id'] for row in weak['recommendations']}

    exported = cli('export', '--student', ALIAS, '--out', 'student.json')
    assert exported['student'] == STUDENT and exported['counts']['packs'] == 1
    diary = path.parent / 'history_backups'
    diary.rename(path.parent / 'previous-day')
    assert cli('import', '--file', 'student.json')['status'] == 'unchanged'
    assert not diary.exists()

    # Older versions could attach a legacy name to another profile. Never guess the owner.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO student_aliases VALUES ('仅历史',?)", (STUDENT,))
    for command, options in (
        ('show', ()), ('upsert', ('--grade', '高三')), ('weakness', ()),
        ('note', ('--text', '有歧义')), ('export', ('--out', 'ambiguous.json')),
        ('record', ('--paper', '歧义卷', '--id', IDS['history'], '--status', 'wrong')),
    ):
        cli(command, '--student', '仅历史', *options, code='STUDENT_AMBIGUOUS')
    pack('--spec', 'legacy.json', '--out', 'ambiguous', code='STUDENT_AMBIGUOUS')
    assert not (box / 'ambiguous').exists() and not (box / 'ambiguous.json').exists()
    assert not diary.exists() and cli('show', '--student', ALIAS)['student'] == STUDENT
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM student_aliases WHERE alias='仅历史'")


def verify_photo_notes(box, path, run, cli, pack, ingest):
    student = '回归照片'
    cli('upsert', '--student', student, '--no-legacy-history')
    cli('note', '--student', student, '--event-id', 'photo-scope', '--text', 'P1、P2 已授完。')
    ingest('photo-scope', student=student, progress=[dict(topic=topic, status='taught', evidence='P1、P2 已授完。')
                                                     for topic in ('P1', 'P2')])
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany('''INSERT INTO question_profiles(question_id,rubric_version,info,insight,integration,
                       reasoning_load,math_load,context_role,facts,key_move,after_hint,skill_tags_json,
                       derived_tags_json,overall_level,review_status)
                       VALUES (?,'4d-v2',0,0,0,0,0,'none','facts','move','hint','[]','[]','L1','reviewed')''',
                       [(IDS[name],) for name in ('history', 'topic', 'ungraded', 'wrong-alt')])
        db.executemany('INSERT INTO concepts(id,name,dimension,topic_code,aliases_json) VALUES (?,?,?,?,\'[]\')',
                       [('fixture-photo', '照片主考点', 'concept', 'P1'),
                        ('fixture-photo-score', '照片已核实成绩考点', 'concept', 'P1'),
                        ('fixture-photo-secondary', '照片辅项', 'concept', 'P1'),
                        ('fixture-photo-model', '照片模型', 'model', 'P1')])
        db.executemany("INSERT INTO question_concepts(question_id,concept_id,role,confidence) VALUES (?,?,'primary','reviewed')",
                       [(IDS[name], 'fixture-photo') for name in ('history', 'ungraded', 'topic', 'untaught')] +
                       [(IDS[name], 'fixture-photo-score') for name in ('wrong-alt', 'next-b')])
        db.execute("INSERT INTO student_history(student,question_id,pack_number,theme) VALUES (?,?,'old','回归')",
                   (student, IDS['history']))
    cli('record', '--student', student, '--paper', '前测', '--id', IDS['ungraded'], '--status', 'correct',
        '--assistance', 'independent')

    known = '图1第3题独立作答错误，得分0/2。'
    unknown = '图1第4题把合力当成单个力。'
    pending = '图2右上（原题号不清）仅见斜面左端。'
    no_concept = '图2第8题未命中，关键图模糊。'
    followup = '图1第3题听提示后答对。'
    raw = f'【教师原话】前两道已经批改。\n【AI 照片摘录】{known}{unknown}{pending}{no_concept}{followup}'
    note_args = ('note', '--student', student, '--event-id', 'photo-batch', '--text', raw, '--source', 'photo')
    assert cli(*note_args)['status'] == 'recorded' and cli(*note_args)['status'] == 'already_recorded'
    result = dict(paper_number='照片批次01', question_id=IDS['wrong-alt'], status='wrong', score=0, max_score=2,
                  assistance='independent', error_type='unknown', evidence=known)
    observation = dict(paper_number='照片批次01', question_id=IDS['wrong-alt'], status='correct',
                       assistance='assisted', evidence=followup)
    outside = dict(locator='图1第4题', match_status='unmatched', stem_summary='判断物体所受合力', question_type='单选',
                   concepts=[dict(concept_id='fixture-photo', role='primary'),
                             dict(concept_id='fixture-photo-secondary', role='secondary')],
                   error_type='concept', error_reason='把合力当成单个力', evidence=unknown,
                   difficulty_estimate=dict(rubric_version='4d-v2', info=1, insight=2, integration=0,
                                            reasoning_load=1, math_load=0))
    uncertain = dict(locator='图2右上（原题号不清）', match_status='uncertain', stem_summary='斜面图被截断',
                     question_type=None,
                     concepts=[dict(concept_id='fixture-rule', role='primary')],
                     error_type='unknown', error_reason='作答步骤缺失', evidence=pending)
    unmatched = uncertain | dict(locator='图2第8题', match_status='unmatched', stem_summary='关键图模糊',
                                 concepts=[], evidence=no_concept)
    for invalid in (dict(locator=''), dict(concepts=[dict(concept_id='未登记', role='primary')]),
                    dict(concepts=[dict(concept_id='fixture-photo-model', role='primary')]),
                    dict(concepts=[dict(concept_id='fixture-rule', role='prereq')]),
                    dict(question_id=IDS['topic']), dict(reviewed=1), dict(score=1),
                    dict(evidence='这段没有出现在摘录中')):
        ingest('photo-batch', student=student, results=[result], external_questions=[outside, uncertain | invalid],
               code='INVALID_PAYLOAD')
    ingest('photo-batch', student=student, results=[result],
           external_questions=[outside, outside | dict(locator='图1第4题（第2问）')], code='INVALID_PAYLOAD')
    ingest('photo-batch', student=student, results=[result],
           external_questions=[uncertain, uncertain], code='INVALID_PAYLOAD')
    ingest('photo-batch', student=student, results=[result], external_questions=[outside | dict(
        difficulty_estimate=outside['difficulty_estimate'] | dict(info=True))], code='INVALID_PAYLOAD')
    cli('note', '--student', student, '--event-id', 'photo-correction', '--source', 'photo',
        '--kind', 'correction', '--text', pending)
    ingest('photo-correction', student=student, external_questions=[uncertain], code='INVALID_PAYLOAD')
    assert cli('show', '--student', student)['result_count'] == 1
    assert cli('weakness', '--student', student)['photo_clues']['total'] == 0

    payload = dict(results=[result], observations=[observation], external_questions=[outside, uncertain, unmatched])
    applied = ingest('photo-batch', student=student, **payload)
    assert (applied['results'], applied['observations'], applied['external_questions']) == (1, 1, 3)
    retry = ingest('photo-batch', student=student, **(payload | dict(external_questions=[unmatched, uncertain, outside])))
    assert (retry['status'], retry['results'], retry['external_questions']) == ('already_applied', 0, 0)
    show = cli('show', '--student', student)
    assert show['result_count'] == show['mastery']['groups']['independent']['scored_questions'] == 2
    assert show['mastery']['ranked_concepts'] == [] and 'fixture-rule' not in show['mastery']['concepts']
    assert show['progress']['allowed_topics'] == ['P1', 'P2']
    event = next(event for event in show['recent_events'] if event['event_id'] == 'photo-batch')
    assert event['source'] == 'photo' and event['raw_text'] == raw
    assert event['payload']['external_questions'][0]['difficulty_estimate']['overall_level'] == 'L4'
    summary = show['photo_clues']
    assert summary['total'] == 3
    main = summary['primary']['fixture-photo']
    assert main['count'] == summary['secondary']['fixture-photo-secondary']['count'] == 1
    assert (main['latest']['event_id'], main['latest']['locator'], main['latest']['evidence']) == (
        'photo-batch', outside['locator'], unknown)
    assert [(item['locator'], item['match_status'], item['evidence']) for item in summary['uncertain']] == [
        (unmatched['locator'], 'unmatched', no_concept), (uncertain['locator'], 'uncertain', pending)]
    report = run('profile', 'show', '--student', student)
    assert report.returncode == 0, report.stderr
    clues = report.stdout.split('## 照片错题线索', 1)[1].split('## 最近事件', 1)[0]
    assert '- 待核 2 题' in clues and all(f"  - {item['locator']} ·" in clues for item in (unmatched, uncertain))
    weak = cli('weakness', '--student', student, '--recommend')
    assert weak['photo_clues'] == summary
    assert [condition['filters']['concept'] for condition in weak['query_conditions']] == [
        ['fixture-photo-score'], ['fixture-photo']]
    assert weak['query_conditions'][-1]['source'] == 'photo'
    selected = [row['id'] for row in weak['recommendations']]
    assert selected == [IDS['next-b'], IDS['topic']]
    assert weak['recommendations'][0]['matched_concepts'] == ['fixture-photo-score']
    assert weak['recommendations'][1]['matched_photo_concepts'] == ['fixture-photo']
    dump(box / 'photo-pack.json', dict(student=student, pack_number='照片强化', theme='合力',
                                      groups=[dict(id='practice', count=2, filters={'id': selected})]))
    pack('--spec', 'photo-pack.json', '--out', 'photo-pack')


if __name__ == '__main__':
    main()
