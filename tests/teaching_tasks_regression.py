"""匿名虚构任务。无需数据库、模型、交付目录或排版工具。"""
from copy import deepcopy
import csv
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import eval_teaching_tasks as et
from selection_review import selection_review


def example(n=1):
    tid = f'T{n:02}'
    ids = [f'Q{n}a', f'Q{n}b']
    bind = dict(task_id=tid, run_id='trial', question_ids=ids)
    task = dict(task_id=tid, request_id=f'R{n:02}', sample_id=f'S{n:02}', split='dev',
                goal='虚构训练', difficulty='适中', count=2, family_policy='prefer_distinct',
                source='quote', hard=['scope', 'history'], preferences=['light'], evidence='intent')
    run = dict(**bind, status='ok', requested_count=2, seconds=1.5, family_ids=['F' + s for s in ids], evidence='draft')
    checks = [dict(key=k, status='pass', coverage='whole', evidence=k + '_audit') for k in task['hard']]
    review = dict(**bind, reviewer_type='codex', reviewer_id='J01', blind=True, grade='A',
                  goal='两项训练均达到', difficulty='由浅至深', complementarity='后题换角度',
                  items=[dict(question_id=q, action='keep', evidence='判断有依据') for q in ids],
                  evidence='blind_1')
    return dict(tasks=[task], runs=[run], checks=[dict(**bind, checks=checks)], reviews=[review])


def combine(*bundles):
    return {k: [row for b in bundles for row in b[k]] for k in et.STREAMS}


class TeachingTasks(unittest.TestCase):
    def setUp(self):
        self.d = example()
        self.task, self.run, self.check, self.review = (self.d[k][0] for k in et.STREAMS)
        self.checks = self.check['checks']

    def row(self):
        return et.evaluate(self.d)['dev']['details'][0]

    def reject(self, data=None, **kw):
        with self.assertRaises(ValueError):
            et.evaluate(self.d if data is None else data, **kw)

    def test_all_grades_and_source(self):
        for grade in 'ABCD':
            self.review['grade'] = grade
            self.assertEqual(self.row()['outcome'], grade)
        self.review['grade'] = 'B'
        self.task.update(source='partial', count_basis='historical_length')
        self.assertEqual(self.row()['paper_grade'], 'B')
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.task['source'] = 'spec'
        self.assertEqual(self.row()['outcome'], 'B')

    def test_warning_policy(self):
        self.checks += [dict(key=k, status='fail', coverage='whole', evidence='notice') for k in ('layout','family','structure','light')]
        self.assertEqual(self.row()['warnings'], ['family', 'layout', 'light', 'structure'])
        self.assertEqual(self.row()['outcome'], 'A')
        self.task['family_policy'] = 'strict'
        self.assertEqual(self.row()['outcome'], 'D')
        self.checks[3]['status'] = 'pass'
        self.run['family_ids'] = ['F1', 'F1']
        self.assertEqual(self.row()['hard_failed'], ['family'])

    def test_unknown_and_confirmed_hard(self):
        self.checks[0].update(status='fail', evidence='')
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.checks[0].update(status='pass', evidence='audit', question_ids=['Q1a'])
        self.assertEqual(self.row()['hard_unknown'], ['scope'])
        self.checks[1]['status'] = 'fail'
        self.d['reviews'] = []
        self.assertEqual(self.row()['outcome'], 'D')
        self.assertIsNone(self.row()['paper_grade'])

    def test_distinguish_partial_evidence(self):
        self.d['checks'].clear()
        r = self.row()
        self.assertEqual(set(r['hard_unknown']), {'history', 'scope'})
        self.assertEqual(r['paper_grade'], 'A')
        self.assertEqual(r['outcome'], 'insufficient')
        self.d['runs'].clear()
        self.reject()
        self.d['reviews'].clear()
        self.assertEqual(self.row()['missing'], ['run'])

    def test_order_digest_and_attempt(self):
        for stream in ('checks', 'reviews'):
            for field, bad in [('run_id', 'later'), ('question_ids', ['Q1b', 'Q1a']), ('artifact_sha256','1'*64)]:
                d = deepcopy(self.d)
                d[stream][0][field] = bad
                self.reject(d)
        for row in (self.run, self.check, self.review):
            row['artifact_sha256'] = 'a'*64
        self.assertEqual(self.row()['outcome'], 'A')
        self.review['artifact_sha256'] = 'b'*64
        self.reject()

    def test_duplicate_and_foreign_records(self):
        for stream in et.STREAMS:
            d = deepcopy(self.d)
            d[stream] *= 2
            self.reject(d)
        self.reject(expected_count=2)
        self.reject(run_id='other')
        self.checks[0]['question_ids'] = ['Qunknown']
        self.reject()
        self.checks[0].pop('question_ids')
        self.checks.append(self.checks[0])
        self.reject()

    def test_item_proof(self):
        items = self.review['items']
        item = items.pop()
        self.assertEqual(self.row()['reviews'][0]['missing_ids'], ['Q1b'])
        self.assertEqual(self.row()['outcome'], 'insufficient')
        items.append(dict(item, evidence=''))
        self.assertIsNone(self.row()['paper_grade'])
        items[1] = dict(item, question_id='Qunknown')
        self.reject()
        items[1] = items[0]
        self.reject()
        items[1] = dict(item, action='replace')
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.review.update(grade='C')
        self.assertEqual(self.row()['reviews'][0]['actions']['replace'], 1)
        self.review.pop('difficulty')
        self.assertEqual(self.row()['outcome'], 'insufficient')

    def test_zero_output_and_failed_are_not_d(self):
        for row in (self.check, self.review, self.run):
            row['question_ids'] = []
        self.run.update(status='failed', family_ids=[], reason='无法生成', reason_code='engine')
        self.d['reviews'].clear()
        self.checks[0]['status'] = 'fail'
        self.assertEqual(self.row()['outcome'], 'failed')
        self.assertFalse(self.row()['issued'])
        self.run.update(reason='')
        self.assertEqual(self.row()['outcome'], 'insufficient')

    def test_reasonable_gap_needs_proof(self):
        self.task['count'] = 4
        self.task['hard'].append('count')
        self.reject()
        self.run.update(requested_count=4, status='shortfall', reason='符合全部条件者不足',
                        reason_code='PACK_SHORTAGE', maximum_fill=2)
        self.assertEqual((self.row()['outcome'], self.row()['gap']), ('shortfall', 2))
        self.run.update(maximum_fill=4)
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.run.update(maximum_fill=2)
        self.checks[1]['status'] = 'fail'
        self.assertEqual(self.row()['outcome'], 'D')
        self.checks[1]['status'] = 'pass'
        self.run['status'] = 'ok'
        self.assertEqual(self.row()['outcome'], 'D')

    def test_explicit_coverage_required(self):
        self.checks[0].pop('coverage')
        self.assertEqual(self.row()['hard_unknown'], ['scope'])
        self.checks[0].update(status='fail')
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.checks[0].update(question_ids=['Q1a'])
        self.assertEqual(self.row()['outcome'], 'D')
        self.checks[0]['status'] = 'pass'
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.checks[0]['question_ids'].append('Q1b')
        self.assertEqual(self.row()['outcome'], 'A')
        self.checks[1]['coverage'] = 'partial'
        self.assertEqual(self.row()['hard_unknown'], ['history'])

    def test_count_basis_takes_precedence(self):
        for n in (1, 3):
            self.task.update(count=n, count_basis='teacher')
            self.run['requested_count'] = n
            self.assertEqual(self.row()['outcome'], 'D')
            self.task['hard'].append('count')
            self.task['count_basis'] = 'historical_length'
            self.assertEqual(self.row()['outcome'], 'A')
            self.task['count_basis'] = 'teacher_preference'
            self.assertEqual(self.row()['outcome'], 'A')
            self.assertEqual(self.row()['warnings'], ['count'])
            self.task['hard'].remove('count')

    def test_partial_gap_vs_capacity(self):
        self.task.update(count=10, count_basis='teacher')
        self.run.update(requested_count=10, status='shortfall', reason='候选上限已核实',
                        reason_code='PACK_SHORTAGE', maximum_fill=8)
        for n in range(3, 6):
            q = f'Q{n}'
            self.run['question_ids'].append(q)
            self.run['family_ids'].append('F'+q)
            self.review['items'].append(dict(question_id=q, action='keep', evidence='可定位'))
        r = self.row()
        self.assertEqual((r['gap'],r['proven_gap'],r['unexplained_gap']), (5,2,3))
        self.assertEqual(r['outcome'], 'insufficient')
        self.d['reviews'].clear()
        self.run['question_ids'].clear()
        self.run['family_ids'].clear()
        r = self.row()
        self.assertEqual((r['gap'],r['proven_gap'],r['unexplained_gap']), (None,2,None))
        self.assertEqual(r['hard_failed'], [])
        self.assertEqual(r['outcome'], 'shortfall')
        self.run.pop('maximum_fill')
        self.assertEqual(self.row()['outcome'], 'insufficient')

    def test_no_majority_or_fictitious_teacher(self):
        self.review.update(blind=False)
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.review.update(blind=True)
        self.d['reviews'] += [dict(self.review, reviewer_id='J02'),
                              dict(self.review, reviewer_id='J03', reviewer_type='teacher', grade='B')]
        self.assertIn('disagreement', self.row()['missing'])
        self.assertEqual(self.row()['outcome'], 'insufficient')

    def test_independent_denominators(self):
        b, c = example(2), example(3)
        b['tasks'][0].update(request_id='R01', sample_id='S01')
        for bundle in (self.d,b):
            bundle['checks'][0]['checks'][0]['status'] = 'fail'
        c['runs'].clear()
        c['reviews'].clear()
        c['checks'].clear()
        result = et.evaluate(combine(self.d,b,c))['dev']
        s = result['summary']
        self.assertEqual((s['tasks'],s['requests'],s['samples'],s['issued']), (3,2,2,2))
        self.assertEqual(s['outcomes'], {'D':2,'insufficient':1})
        self.assertEqual(s['paper_grades'], {'A':2})
        self.assertEqual(s['request_outcomes'], {'D':1,'insufficient':1})
        self.assertEqual(result['priorities'][0]['requests'], ['R01'])
        self.assertEqual(result['priorities'][0]['tasks'], ['T01','T02'])

    def test_holdout(self):
        b = example(2)
        b['tasks'][0]['split'] = 'holdout'
        for key in ('request_id','sample_id'):
            d = deepcopy(b)
            d['tasks'][0][key] = self.task[key]
            self.reject(combine(self.d,d))
        b['runs'][0]['family_ids'][0] = self.run['family_ids'][0]
        b['checks'][0]['checks'][0]['status'] = 'fail'
        data = combine(self.d,b)
        self.assertNotIn('holdout', et.evaluate(data))
        report = et.evaluate(data, include_holdout=True)
        self.assertEqual(report['dev']['priorities'], [])
        self.assertNotIn('priorities', report['holdout'])
        self.assertEqual(report['holdout']['excluding_observed_overlap']['tasks'], 0)

    def test_reject_private_fields(self):
        self.task.update(student='S00')
        self.reject()
        self.task.pop('student')
        self.task.update(evidence='test@example.invalid')
        self.reject()
        self.task.update(evidence='safe')
        self.run['seconds'] = float('nan')
        self.reject()

    def test_advisory_cannot_silently_replace_a_gate(self):
        self.task['advisories'] = ['figure_numbering']
        self.checks.append(dict(key='figure_numbering', status='warn', evidence='usable'))
        self.assertIn('figure_numbering', self.row()['warnings'])
        self.assertEqual(self.row()['outcome'], 'A')
        self.task['advisories'].append('history')
        self.reject()

    def test_policy_before_advisory(self):
        self.run['family_ids'] = ['F01','F01']
        self.review['grade'] = 'B'
        for policy, expected in [('prefer_distinct','B'), ('strict','D')]:
            for listing in (None,'advisories','preferences'):
                with self.subTest(policy=policy, listing=listing):
                    self.task.update(family_policy=policy, preferences=[], advisories=[])
                    if listing:
                        self.task[listing] = ['family']
                    r = self.row()
                    self.assertEqual(r['outcome'], expected)
                    self.assertEqual(r['hard_failed'], ['family'] if policy=='strict' else [])
                    self.assertEqual(r['warnings'], ['family'] if policy!='strict' else [])
        self.run['family_ids'] = ['F01','F02']
        self.task.update(family_policy='strict', preferences=[], advisories=['family'])
        self.assertEqual(self.row()['hard_unknown'], ['family'])
        self.checks.append(dict(key='family', status='fail', evidence='prior', question_ids=['Q1b']))
        self.assertEqual(self.row()['outcome'], 'D')

    def test_automatic_gates_ignore_advisory(self):
        for listing in ('preferences', 'advisories'):
            d = example()
            d['tasks'][0].update(count=3, count_basis='teacher')
            d['tasks'][0][listing] = ['duplicate_id','count']
            d['runs'][0].update(requested_count=3)
            d['runs'][0]['question_ids'][1] = 'Q1a'
            d['reviews'].clear()
            r = et.evaluate(d)['dev']['details'][0]
            self.assertEqual(r['outcome'], 'D')
            self.assertEqual(r['hard_failed'], ['count','duplicate_id'])
            self.assertEqual(r['warnings'], [])

    def test_task_and_item_binding(self):
        self.run['task_sha256'] = et.digest(self.task)
        self.assertEqual(self.row()['outcome'], 'A')
        self.task['preferences'].append('new_goal')
        self.reject()
        self.task['preferences'].pop()
        self.d['reviews'].clear()
        self.run['question_ids'][1] = 'Q1a'
        self.assertEqual(self.row()['outcome'], 'D')
        self.assertIn('duplicate_id', self.row()['hard_failed'])

    def test_confirmed_hard_issue_overrides_opinion(self):
        self.task['hard'] += ['answer_correctness', 'solvability']
        self.task['preferences'].append('explanation')
        self.checks.extend([dict(key='solvability', status='pass', coverage='whole', evidence='usable'),
                            dict(key='explanation', status='warn', evidence='add_step'),
                            dict(key='answer_correctness', status='fail', origin='review',
                                 question_ids=['Q1b'], evidence='independent_verdict')])
        r = self.row()
        self.assertEqual((r['paper_grade'], r['outcome']), ('A', 'D'))
        self.checks[-1]['status'] = 'unknown'
        self.assertEqual(self.row()['outcome'], 'insufficient')
        self.checks[-1].update(status='pass',question_ids=['Q1a','Q1b'])
        self.assertEqual(self.row()['outcome'], 'A')
        self.assertIn('explanation', self.row()['warnings'])

    def test_generic_has_no_personal_history(self):
        self.task['hard'] = ['scope']
        self.checks.pop()
        self.assertEqual(self.row()['outcome'], 'A')
        self.checks[0]['status'] = 'fail'
        self.assertEqual(self.row()['outcome'], 'D')

    def test_sample_not_a_request(self):
        b = example(2)
        b['tasks'][0]['sample_id'] = 'S01'
        b['reviews'][0]['grade'] = 'C'
        report = et.evaluate(combine(self.d,b))
        summary = report['dev']['summary']
        self.assertEqual((summary['tasks'],summary['requests'],summary['samples']), (2,2,1))
        self.assertEqual(summary['sample_outcomes'], {'mixed':1})
        self.assertEqual(summary['reviewers']['codex.J01']['tasks'], 2)

    def test_cli(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            args = [sys.executable, et.__file__, '--out', str(folder/'report'), '--run-id', 'trial', '--expected-count', '1']
            for key, rows in self.d.items():
                fn = folder/(key + ('.json' if key == 'runs' else '.jsonl'))
                fn.write_text(json.dumps(rows if key == 'runs' else rows[0]), encoding='utf-8')
                args += ['--' + key, str(fn)]
            proc = subprocess.run(args, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotEqual(subprocess.run(args,capture_output=True).returncode, 0)
            with (folder/'report/details.csv').open(encoding='utf-8-sig') as f:
                header, row = csv.reader(f)
            self.assertEqual(len(header), len(row))
            self.assertIn('Codex', (folder/'report/summary.md').read_text(encoding='utf-8'))
            self.assertEqual(et.load_json(folder/'report/report.json')['dev']['summary']['grades'], {'A':1})
            bad = folder/'bad.json'
            bad.write_text('{"k":"safe","k":"other"}', encoding='utf-8')
            with self.assertRaises(ValueError):
                et.load_json(bad)


class SelectionReview(unittest.TestCase):
    @staticmethod
    def blocks(value):
        return [dict(kind='paragraph', runs=[dict(kind='text', value=value)])]

    def review(self, *examples):
        ordered, items = [], []
        for pos, ex in enumerate(examples, 1):
            profile = dict(key_move=ex.get('move', ''), facts=ex.get('facts', ''), after_hint=ex.get('after', ''),
                           math_load=ex.get('math', 0), skill_tags_json=json.dumps([ex.get('skill', '读图')]))
            ordered.append(dict(position=pos, profile_snapshot=profile, scope_snapshot=ex.get('scope')))
            parts = [dict(part_id='2', blocks=self.blocks(ex['part']))] if 'part' in ex else []
            card = dict(question_type=ex.get('kind', '计算'), stem=self.blocks(ex.get('stem', '据图判断')),
                        parts=parts, options=[dict(label='A', blocks=self.blocks('请用整体法分析'))],
                        solution=self.blocks(ex.get('solution', '采用隔离法求解')))
            items.append((card, None))
        lock = dict(ordered_items=ordered)
        original = deepcopy((lock, items))
        result = selection_review(lock, iter(items))
        self.assertEqual((lock, items), original)
        return result

    def test_overlap_needs_a_specific_move_and_keeps_extra_step_separate(self):
        first = dict(move='由图像斜率确定速度方向。', after='区分正负')
        other = dict(move='先画出两段切线', facts='图像斜率确定速度方向')
        last = dict(move='利用图像斜率确定速度方向，再找转折点。', after='比较两段')
        issue, = self.review(first, other, last)['hints']
        self.assertEqual((issue['kind'], issue['positions']), ('similar_moves', [1, 3]))
        self.assertEqual(issue['related'], [dict(position=2, key_move=other['move'])])
        self.assertEqual([r['after_hint'] for r in issue['follow_up']], ['区分正负', '比较两段'])
        self.assertFalse(self.review(first, other, dict(move='计算图像围成的面积'))['hints'])
        self.assertFalse(self.review(first, dict(last, skill='画图'))['hints'])
        self.assertFalse(self.review(*[dict(move='直接应用机械能守恒定律')] * 3)['hints'])

    def test_student_method_only_and_bounded_excerpts(self):
        self.assertFalse(self.review(dict(stem='下列说法正确的是'), dict(stem='禁止使用整体法。'))['hints'])
        rows = self.review(dict(stem='几何（相似三角形）法　观察图形。'), dict(part='请用正交分解法求大小。'),
                           dict(stem='试用动能定理求初速。'), dict(stem='整体法　某物体静止。'))
        self.assertEqual([(h['unit'], h['quote']) for h in rows['hints']],
                         [('题干', '几何（相似三角形）法'), ('第2问', '请用正交分解法')])
        self.assertIn('指定方法', rows['hints'][0]['check'])
        self.assertEqual(rows['omitted_positions'], {'method_given': [3, 4]})

    def test_repeated_substitution_is_advisory(self):
        worked = 'x=3×0.2=0.6，y=6÷3=2。'
        found = self.review(dict(solution=worked, scope={'concept_topics': None}),
                            dict(solution=worked, math=1), dict(solution=worked, kind='单选'),
                            dict(solution='x=6÷3=2，x=6÷3=2，q=5×10−6=0.000005'),
                            dict(stem=worked, scope={'concept_topics': [None, '旧板块']}))
        issue, = found['hints']
        self.assertEqual((issue['kind'], issue['positions'], issue['substitutions']), ('math_load', [1], 2))


if __name__ == '__main__':
    unittest.main()
