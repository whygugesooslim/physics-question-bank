"""Exercise teaching goals and progress through the CLI and pack locks in a disposable bank."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import _test_setup
from build_concepts import read_vocab, sync_vocab
from check_pack import build_pack
import init_db
from pack_adoption import adopt_pack
from pack_adoption_regression import artifact_fixture, reject
import pack_lock
from pack_selection_regression import STUDENT, cli, group, question, spec
from profile_rules import V2
import query_bank
from teaching_scope import explain_questions, resolve_teaching


N2 = 'P3.newtons_second_law'
N3 = 'P3.newtons_third_law'
WEIGHT = 'P3.apparent_weight'
ACC = 'P1.acceleration'
FRICTION = 'P2.kinetic_friction'
BALANCE = 'P2.concurrent_force_equilibrium'
DIAGRAM = 'T.force_diagram'
GOAL = '出点牛二的题'


class TeachingScope(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(init_db, 'DB', self.root / 'db/physics_bank.sqlite3'))
        self.enterContext(patch.object(pack_lock, 'ROOT', self.root))
        init_db.initialize()
        self.db = self.enterContext(closing(init_db.connect()))
        with self.db:
            sync_vocab(self.db, read_vocab()[0])
            self.db.execute("INSERT INTO students(student,updated_at,history_status) VALUES (?,'fixture','complete')",
                            (STUDENT,))
        self.number = 0

    def add(self, *primary, topic='P3', secondary=(), prereq=(), required=None,
            status='complete', family=None, skill=None):
        self.number += 1
        with self.db:
            ident = question(self.db, self.root, self.number, family or f'f{self.number}', topic=topic,
                             year=2000 + self.number, status=status, kind='实验' if topic == 'P17' else '计算')
            if required is not None:
                self.db.execute('UPDATE question_concept_scopes SET required_topics_json=? WHERE question_id=?',
                                (json.dumps(required), ident))
            if skill:
                self.db.execute('UPDATE question_profiles SET skill_tags_json=? WHERE question_id=?',
                                (json.dumps([skill], ensure_ascii=False), ident))
            for role, terms in [('primary', primary), ('secondary', secondary), ('prereq', prereq)]:
                self.db.executemany("""INSERT INTO question_concepts(question_id,concept_id,role,confidence)
                                    VALUES (?,?,?,'reviewed')""", [(ident, term, role) for term in terms])
        return ident

    def progress(self, taught, denied=()):
        with self.db:
            self.db.execute("""INSERT INTO student_events(event_id,student,occurred_at,kind,source,raw_text,created_at)
                            VALUES ('test',?,'2026-01-01','note','manual','虚构进度','2026-01-01')""", (STUDENT,))
            for status, topics in [('taught', taught), ('not_taught', denied)]:
                self.db.executemany("INSERT INTO student_progress(student,topic_code,status,event_id) VALUES (?,?,?,'test')",
                                    [(STUDENT, topic, status) for topic in topics])

    def query(self, *args):
        out = StringIO()
        with patch.object(sys, 'argv', ['query_bank.py', *args, '--json', '--with-meta']), redirect_stdout(out):
            query_bank.main()
        result = json.loads(out.getvalue())
        if '--teaching' in args or '--taught-through' in args:
            meta = result['teaching']
            self.assertTrue(meta['summary'])
            self.assertIsInstance(meta['inferred'], bool)
            self.assertIsInstance(meta['unresolved'], bool)
            if meta['unresolved']:
                self.assertEqual(result['total'], 0)
                self.assertTrue(meta['conflicts'])
            self.assertIsInstance(meta['conflicts'], list)
            self.assertEqual(meta['review_count'], result['scope_summary']['unverified'])
            self.assertEqual(len(meta['review_examples']), min(5, meta['review_count']))
        return result

    def matches(self, expected, *args):
        result = self.query(*args)
        self.assertEqual([row['id'] for row in result['items']], expected, args)
        return result

    def test_primary_goal_and_permitted_support(self):
        simple = self.add(N2)
        combined = self.add(N2, secondary=(N3, WEIGHT), prereq=(ACC, FRICTION), required=['P1', 'P2', 'P3'])
        self.add(WEIGHT, secondary=(N2,))
        self.add(N3, prereq=(N2,))
        self.add(N2, secondary=('M.block_on_board',))
        self.add(N2, prereq=('P6.work',))
        for goal in (GOAL, '牛顿第二定律', 'F=ma', '牛二定律', '牛顿第二运动定律'):
            with self.subTest(goal=goal):
                data = self.matches([combined, simple], '--teaching', goal, '--sort', 'year_desc')
                self.assertEqual(data['teaching']['allowed_topics'], ['P1', 'P2', 'P3'])
                self.assertEqual(data['teaching']['targets'], [N2])
                self.assertIn('牛顿第二定律', data['teaching']['summary'])
                self.assertTrue(data['teaching']['inferred'])
                self.assertIn('推断', data['teaching']['summary'])
        self.matches([combined], '--teaching', GOAL, '--term', N3, '--role', 'any')
        self.matches([simple], '--teaching', GOAL, '--taught-through', '刚学牛二')
        self.matches([simple], '--teaching', '出点牛二的题，不要牛三')

    def test_progress_without_target_and_all_roles(self):
        old = self.add(ACC, topic='P1')
        new = self.add(N2)
        self.add(N2, N3)
        self.add(N2, secondary=(N3,))
        self.add(N2, prereq=(N3,))
        self.add(N2, prereq=('M.conveyor_belt',))
        self.matches([new, old], '--taught-through', '刚学牛二', '--sort', 'year_desc')
        self.matches([new], '--teaching', '牛二，牛三还没学', '--sort', 'year_desc')
        self.matches([old], '--taught-through', '只复习到共点力平衡')

    def test_distinguish_targets_exclusions_and_optional_support(self):
        base = self.add(N2)
        third = self.add(N2, prereq=(N3,))
        apparent = self.add(N2, secondary=(WEIGHT,))
        self.add(N3)
        self.add(WEIGHT)
        self.add('M.horizontal_projectile', topic='P4')
        self.add('P4.circular_motion', topic='P4')
        self.add(N2, prereq=('M.horizontal_projectile',))
        work = self.add('P6.work', topic='P6')
        self.add('P6.work', topic='P6', prereq=('P4.circular_motion',), required=['P4', 'P6'])
        usual = [apparent, third, base]
        for text, expected in [
            ('出点牛二的题，不要平抛和圆周', usual),
            ('出点牛二的题，平抛和圆周都没学', usual),
            ('曲线运动跳过了，练练功和能', [work]),
            ('练牛二，别涉及牛三和超重失重', [base]),
            ('找点牛二的题，牛三也可以用', usual),
            ('出点牛二的题，允许用到牛三', usual),
            ('出点牛二的题，超重失重也可以带上', usual),
        ]:
            with self.subTest(text=text):
                data = self.matches(expected, '--teaching', text, '--sort', 'year_desc')['teaching']
                if text.startswith('曲线运动'):
                    self.assertNotIn('P4', data['allowed_topics'])
                else:
                    self.assertEqual(data['targets'], [N2])
        unclear = self.matches([], '--teaching', '出点上次那种题，允许用牛三')
        self.assertTrue(unclear['teaching']['unresolved'])

    def test_separate_targets_are_not_a_negation(self):
        ampere = self.add('P11.ampere_force', topic='P11')
        lorentz = self.add('P11.lorentz_force', topic='P11')
        self.add('P11.magnetic_field_superposition', topic='P11')
        self.matches([lorentz, ampere], '--teaching', '分别练安培力和洛伦兹力', '--sort', 'year_desc')

    def test_same_chapter_boundaries(self):
        for topic, through, first, later in [
            ('P4', '平抛', 'M.horizontal_projectile', 'P4.circular_motion'),
            ('P6', '动能定理', 'P6.kinetic_energy_theorem', 'P6.mechanical_energy_conservation'),
            ('P9', '电容器', 'P9.capacitance_definition', 'M.electric_projectile'),
            ('P11', '基础磁场', 'P11.lorentz_force', 'M.bounded_magnetic_orbit'),
        ]:
            with self.subTest(through=through):
                ok = self.add(first, topic=topic)
                self.add(first, topic=topic, secondary=(later,))
                self.add(later, topic=topic)
                self.matches([ok], '--topic', topic, '--taught-through', through)

    def test_method_and_explicit_stage_in_one_sentence(self):
        direct = self.add(DIAGRAM, topic='P2', secondary=(BALANCE,))
        support = self.add(BALANCE, topic='P2', prereq=(DIAGRAM,))
        self.add(DIAGRAM, topic='P2', secondary=(N2,))
        phrase = '受力分析学到动态平衡，还没学牛二'
        data = self.matches([support, direct], '--taught-through', phrase, '--sort', 'year_desc')
        self.assertEqual(data['teaching']['allowed_topics'], ['P1', 'P2'])
        self.assertFalse(data['teaching']['inferred'])
        self.matches([direct], '--teaching', phrase)
        self.matches([direct], '--teaching', '受力分析', '--taught-through', phrase)

    def test_narrow_alias_ranks_without_relaxing_or_narrowing_filters(self):
        specific = self.add(BALANCE, topic='P2', skill='三力平衡')
        broad = self.add(BALANCE, topic='P2')
        self.add(BALANCE, topic='P2', prereq=(N2,), skill='三力平衡')
        args = ('--teaching', '三力平衡')
        self.matches([specific, broad], *args)
        self.matches([broad, specific], *args, '--sort', 'year_desc')
        self.matches([broad], *args, '--keyword', '虚构练习 2')

    def test_experiments_follow_curriculum(self):
        tape = self.add('P17.ticker_tape', topic='P17', required=['P1'])
        self.add('P17.newton_second_law', topic='P17', required=['P3'])
        self.add('P17.precision_length_instruments', topic='P17', required=['P1'])
        self.matches([tape], '--taught-through', '匀变速直线运动')
        self.matches([tape], '--teaching', '纸带实验')

    def test_review_is_separate_even_in_best_effort(self):
        good = self.add(N2)
        missing = [self.add() for _ in range(6)]
        partial = self.add(N2, status='partial')
        self.add(N3)
        result = self.matches([good], '--taught-through', '刚学牛二', '--scope-mode', 'best-effort')
        self.assertEqual(result['scope_summary'], dict(eligible=1, out_of_scope=1, unverified=7))
        examples = result['teaching']['review_examples']
        self.assertEqual(len({row['id'] for row in examples}), 5)
        for row in examples:
            self.assertIn(row['id'], [*missing, partial])
            self.assertTrue(row['reason'].strip())
        self.matches([], '--id', missing[0], '--teaching', GOAL, '--scope-mode', 'best-effort')

    def test_plan_and_explanations_agree_with_query(self):
        good = self.add(N2)
        beyond = self.add(N2, prereq=(N3,))
        incomplete = self.add(ACC, topic='P1', required=['P1', 'P3'])
        weak = self.add(N2)
        with self.db:
            self.db.execute("UPDATE question_concepts SET confidence='rule' WHERE question_id=?", (weak,))
        self.assertIsNone(resolve_teaching(self.db))
        plan = resolve_teaching(self.db, taught_through='刚学牛二')
        expected = {good: 0, beyond: 1, incomplete: 2, weak: 2}
        reasons = explain_questions(self.db, json.loads(json.dumps(plan)), list(expected))
        self.assertEqual({q: v['bucket'] for q, v in reasons.items()}, expected)
        data = self.matches([good], '--taught-through', '刚学牛二')
        self.assertEqual({r['id']: r['reason'] for r in data['teaching']['review_examples']},
                         {q: reasons[q]['reason'] for q in (incomplete, weak)})

    def test_exact_skill_without_link_requires_review(self):
        ok = self.add(N2)
        missing = self.add(N2, skill='超重与失重')
        self.add(N2, secondary=(WEIGHT,), skill='超重与失重')
        data = self.matches([ok], '--teaching', GOAL, '--taught-through', '刚学牛二')
        self.assertEqual(data['scope_summary'], dict(eligible=1, out_of_scope=1, unverified=1))
        self.assertEqual(data['teaching']['review_examples'][0]['id'], missing)

    def test_weak_signals_are_not_definite_exclusions(self):
        force = self.add(N2, skill='力的分解')
        motion = self.add(N2, skill='运动分解')
        instant = self.add(N2, skill='瞬时受力')
        data = self.matches([force], '--teaching', GOAL, '--taught-through', '牛二')
        self.assertEqual(data['scope_summary'], dict(eligible=1, out_of_scope=0, unverified=2))
        self.assertEqual({row['id'] for row in data['teaching']['review_examples']}, {motion, instant})

    def test_explicit_progress_interval_and_skipped_chapter(self):
        motion = self.add(ACC, topic='P1')
        force = self.add(FRICTION, topic='P2')
        dynamics = self.add(N2)
        self.add('M.horizontal_projectile', topic='P4')
        for text, expected in [('P1-P3', [dynamics, force, motion]), ('已授P1和P3', [dynamics, motion])]:
            with self.subTest(text=text):
                data = self.matches(expected, '--taught-through', text, '--sort', 'year_desc')
                self.assertFalse(data['teaching']['conflicts'])

    def test_progress_gaps_and_explicit_topics(self):
        old = self.add(ACC, topic='P1')
        gap = self.add(FRICTION, topic='P2')
        new = self.add(N2)
        needs_gap = self.add(N2, prereq=(FRICTION,), required=['P2', 'P3'])
        self.add('M.horizontal_projectile', topic='P4')
        self.progress(['P1', 'P3'], denied=['P4'])
        args = ('--student', STUDENT, '--sort', 'year_desc')
        result = self.matches([new, old], *args, '--taught-through', '牛二')
        self.assertEqual(result['teaching']['allowed_topics'], ['P1', 'P3'])
        explicit = self.matches([gap], *args, '--teaching', '摩擦力', '--allowed-topic', 'P2', '--allowed-topic', 'P4')
        self.assertEqual(explicit['teaching']['allowed_topics'], ['P2'])
        self.matches([new], *args, '--teaching', GOAL)
        self.matches([needs_gap, new], *args, '--teaching', GOAL, '--up-to', 'P4')
        denied = self.matches([], *args, '--teaching', '平抛', '--up-to', 'P4')
        self.assertTrue(denied['teaching']['conflicts'])
        self.assertNotIn('teaching', self.matches([gap], *args, '--id', gap))

    def test_unknown_and_empty_requests(self):
        self.add(N2)
        for flag in ('--teaching', '--taught-through'):
            with self.subTest(flag=flag):
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                    self.query(flag, '  ')
                self.assertEqual(exc.exception.code, 2)
                result = self.matches([], flag, '不存在的物理专题')
                self.assertTrue(result['teaching']['conflicts'])
        self.assertFalse(self.matches([], '--teaching', '牛三')['teaching']['conflicts'])
        self.assertTrue(self.matches([], '--teaching', GOAL, '--student', STUDENT)['teaching']['conflicts'])

    def test_filter_precedes_pagination_family_and_id_checks(self):
        first = self.add(N2, family='pair')
        second = self.add(N2)
        invalid = self.add(N2, secondary=(N3,), family='pair')
        args = ('--teaching', GOAL, '--taught-through', '刚学牛二', '--unique-family', '--sort', 'year_desc')
        for offset, expected in enumerate(([second], [first], [])):
            page = self.matches(expected, *args, '--limit', '1', '--offset', str(offset))
            self.assertEqual(page['total'], 2)
        self.matches([], *args, '--id', invalid)
        filters = dict(teaching=GOAL, taught_through='刚学牛二', limit=1, offset=20, scope_mode='best-effort')
        resolved = query_bank.resolve_query_spec(filters, rubric_version=V2, conn=self.db)
        checked = query_bank.check_selected_questions(self.db, resolved, [first, invalid, second, first])
        self.assertEqual([row['id'] for row in checked['items']], [first, second])
        self.assertEqual(checked['missing'], [invalid])

    def test_history_excludes_used_attempted_and_their_families(self):
        self.progress(['P3'])
        used = self.add(N2, family='old')
        done = self.add(N2, family='done')
        self.add(N2, family='old')
        self.add(N2, family='done')
        fresh = self.add(N2)
        with self.db:
            self.db.execute("INSERT INTO student_history(student,question_id,pack_number,theme) VALUES (?,?,'01','测试')",
                            (STUDENT, used))
            self.db.execute("""INSERT INTO student_results(student,paper_number,question_id,score,max_score,
                            status,error_reason,reviewed,recorded_at) VALUES (?,'02',?,0,1,'wrong','',0,'fixture')""",
                            (STUDENT, done))
        self.matches([fresh], '--teaching', GOAL, '--student', STUDENT)

    def test_pack_groups_and_swap_keep_their_own_boundaries(self):
        off_target = self.add(ACC, topic='P1')
        old = self.add(ACC, topic='P1')
        replacement = self.add(N2)
        chosen = self.add(N2)
        later = self.add(N2, secondary=(N3,))
        partial = self.add(N2, status='partial')
        raw = spec(group('复习', 1, taught_through='共点力平衡'),
                   group('新课', 1, teaching=GOAL, taught_through='刚学牛二'),
                   allowed_topics=['P1', 'P2', 'P3'], sort='year_desc', scope_mode='best-effort')
        request = self.root / 'spec.json'
        request.write_text(json.dumps(raw), encoding='utf-8')
        path = Path(cli('--spec', request, '--out', self.root / 'draft')['lock'])
        original = path.read_bytes()
        lock = pack_lock.read_lock(path)
        self.assertEqual([row['question_id'] for row in lock['ordered_items']], [old, chosen])
        self.assertEqual(lock['ordered_items'][0]['scope_snapshot']['allowed_topics'], ['P1', 'P2'])
        for pos, ident in [(1, replacement), (2, later), (2, partial), (2, off_target)]:
            with self.subTest(pos=pos, ident=ident):
                out = self.root / 'failed'
                rejected = cli('--lock', path, '--swap', f'{pos}={ident}', '--out', out, code='SWAP_INVALID')
                issue = rejected['invalid_positions'][0]
                self.assertEqual(issue['position'], pos)
                self.assertEqual(issue['code'], 'SCOPE_UNVERIFIED' if ident == partial else 'OUT_OF_SCOPE')
                self.assertTrue(issue['reason'])
                self.assertFalse(out.exists())
        updated = cli('--lock', path, '--swap', f'2={replacement}', '--out', self.root / 'swap')
        updated_lock, _ = pack_lock.validated_snapshot(Path(updated['lock']))
        self.assertEqual([row['question_id'] for row in updated_lock['ordered_items']], [old, replacement])
        self.assertEqual(updated_lock['resolved_spec']['groups'], lock['resolved_spec']['groups'])
        self.assertEqual(path.read_bytes(), original)
        raw['groups'] = [group('新课', 1, [later, partial], teaching=GOAL, taught_through='刚学牛二')]
        request.write_text(json.dumps(raw), encoding='utf-8')
        shortage = cli('--spec', request, '--out', self.root / 'gap', code='PACK_SHORTAGE')
        self.assertEqual(shortage['maximum_fill'], 0)
        self.assertEqual(shortage['candidate_counts']['新课']['teaching']['review_count'], 1)
        self.assertFalse((self.root / 'gap').exists())

    def test_adoption_rechecks_only_teaching_groups_strictly(self):
        self.progress(['P1', 'P3'])
        old = self.add(ACC, topic='P1', status='partial')
        new = self.add(N2)
        raw = spec(group('普通', 1, [old]), group('入门', 1, [new], teaching=GOAL, taught_through='刚学牛二'),
                   scope_mode='best-effort')
        del raw['allowed_topics']  # Student progress supplies the chapter set, including P3.
        folder = self.root / 'draft'
        lock = build_pack(self.db, raw, folder)
        artifact_fixture(folder, lock)
        with self.db:
            self.db.execute("""INSERT INTO question_concepts(question_id,concept_id,role,confidence)
                            VALUES (?,?,'secondary','reviewed')""", (new, N3))
        with patch('history_migration.backup_database', side_effect=AssertionError('拒收前不应开始写入')):
            with self.subTest(change='新增牛三副项'):
                reject(self.db, folder, 'OUT_OF_SCOPE')
            with self.db:
                self.db.execute('DELETE FROM question_concepts WHERE question_id=? AND concept_id=?', (new, N3))
                self.db.execute("UPDATE question_concept_scopes SET scope_status='partial' WHERE question_id=?", (new,))
            with self.subTest(change='范围未核全'):
                reject(self.db, folder, 'SCOPE_UNVERIFIED')
        with self.db:
            self.db.execute("UPDATE question_concept_scopes SET scope_status='complete' WHERE question_id=?", (new,))
        self.assertEqual(adopt_pack(folder)['status'], 'adopted')
        self.assertEqual(adopt_pack(folder)['status'], 'already_adopted')


if __name__ == '__main__':
    unittest.main()
