"""Exercise annotation configuration and CLI responses without contacting a model."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from copy import deepcopy
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

import _test_setup  # Make sibling tools importable.
import annotation_cli as cli
import concept_jury
import run_concept_scan as scan
from concept_jury import BatchRunner, TASK_FIELDS, jury_batch, run_batch_jobs
from concept_checks import V7_PROMPT, V7_HASH, V6_HASH, PROTOCOL, CheckError, check_answer, prompt_bytes, unit_ids
from concept_review import GUARD
from build_concepts import read_vocab


class AnnotationTest(unittest.TestCase):
    def test_model_selection(self):
        with TemporaryDirectory() as work, patch.object(cli, 'LOCAL_DEFAULTS', Path(work)/'local.json'):
            with self.assertRaisesRegex(ValueError, '--model'):
                cli.scan_model(None)
            with self.assertRaisesRegex(ValueError, '--seat'):
                cli.jury_seats(None, None)
            labels = ['codex:a', 'agy:b', 'codebuddy:c']
            cli.LOCAL_DEFAULTS.write_text(json.dumps(dict(scan_model='old', seats=labels, judge='agy:d')))
            seats, judge = cli.jury_seats(None, None)
            self.assertEqual([s.label for s in seats], labels)
            self.assertEqual(judge.label, 'agy:d')
            self.assertEqual(cli.scan_model(None), 'old')
            self.assertEqual(cli.scan_model('new'), 'new')
            with self.assertRaisesRegex(ValueError, '--seat'):
                cli.jury_seats(seats[:2], judge)
            with self.assertRaises(argparse.ArgumentTypeError):
                cli.seat_arg('codex:  ')
            cli.LOCAL_DEFAULTS.write_text('invalid')
            self.assertEqual(cli.jury_seats(seats, judge), (seats, judge))
            self.assertEqual(cli.scan_model('explicit'), 'explicit')
        with patch.dict(os.environ, PHYSICS_CODEX_BIN=sys.executable):
            self.assertEqual(cli.executable('codex'), str(Path(sys.executable).resolve()))

    def test_retry_and_resume(self):
        def fail(*args):
            raise ValueError('offline fixture')

        seats = [cli.Seat(engine, 'test') for engine in cli.ENGINES]
        judge = cli.Seat('codex', 'judge')
        task = dict(dict.fromkeys(TASK_FIELDS, ''), question_id='q', parts=[], image_refs=[])
        runner = BatchRunner('test', dict(items=[], version='fixture'), [], 1, caller=fail)
        with ThreadPoolExecutor(3) as pool:
            answers, attempts, _ = jury_batch(pool, runner, [task], seats, judge)
        self.assertIsNone(answers)
        for i, seat in enumerate(seats, 1):
            used = [r['seat'] for r in attempts if r['slot'] == f'seat_{i}']
            self.assertEqual(used, [seat.label] * 3)
        with TemporaryDirectory() as work:
            root = Path(work)
            opts = argparse.Namespace(mode='annotate', workers=1, batch_size=1, output=root/'out.jsonl',
                                      report=root/'report.json', retry_out=root/'retry.jsonl')
            result = run_batch_jobs(opts, runner, {'q': task}, seats[:1], None)
            self.assertEqual(result['failed'], 1)
            with self.assertRaisesRegex(ValueError, '续跑'):
                run_batch_jobs(opts, runner, {'q': task}, seats[1:2], None)

    def test_codex_text_and_images(self):
        seat = cli.Seat('codex', 'test')
        text = '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n{"type":"turn.completed"}'

        def run(argv, data, timeout, work):
            self.assertEqual((data, timeout), ('问题', 5))
            self.assertEqual(argv[-2:], ['--', '-'])
            self.assertIn('web_search="disabled"', argv)
            if '--image' in argv:
                self.assertEqual(Path(argv[argv.index('--image')+1]).read_bytes(), b'fixture')
                self.assertEqual(json.loads(Path(argv[argv.index('--output-schema')+1]).read_bytes()), {})
            return CompletedProcess(argv, 0, text, '')

        with patch.object(cli, 'executable', return_value='stub'), patch.object(cli, '_run', side_effect=run):
            self.assertEqual(cli.invoke(seat, '问题', 5), 'ok')
            self.assertEqual(cli.invoke_closed_book(seat, '问题', 5, binary='stub',
                                                     images=[('.png', b'fixture')], output_schema={}), 'ok')
        bad = '{"type":"item.completed","item":{"type":"web_search"}}\n' + text
        with patch.object(cli, 'executable', return_value='stub'), patch.object(
                cli, '_run', return_value=CompletedProcess([], 0, bad, '')):
            with self.assertRaisesRegex(ValueError, '工具调用'):
                cli.invoke(seat, '问题', 5)

    def test_identical_attachments_and_judge_subset(self):
        topics = [dict(code='P1'), dict(code='P2')]
        vocab = dict(items=[dict(id=i, dimension='concept', topic_code='P2') for i in 'abc'], version='fixture')
        seats = [cli.Seat('codex', name) for name in 'abc']
        judge = cli.Seat('codex', 'judge')
        with TemporaryDirectory() as tmp:
            root, tasks, packets = Path(tmp).resolve(), [], {}
            for name, kind in [('a', 'png'), ('b', 'tiff')]:
                ident = 'Q' + name*24
                path = root/'cards'/ident/'assets'/f'figure.{kind}'
                path.parent.mkdir(parents=True)
                Image.new('RGB', (2, 3), 'red' if name == 'a' else 'blue').save(path)
                ref = dict(path=path.relative_to(root).as_posix(), sha256=sha256(path.read_bytes()).hexdigest(),
                           id='I0', blocks=['Q0'])
                tasks.append(dict(dict.fromkeys(TASK_FIELDS, ''), question_id=ident, input_hash=name,
                                  vocab_version='fixture', stem_text='[I0]', parts=[], image_refs=[ref],
                                  review_state_sha256='private_state', old_tags='private_tags'))

            def simulate(argv, prompt, timeout, work):
                model = argv[argv.index('-m')+1]
                request = json.loads(prompt.splitlines()[-1])
                received = [Path(argv[i+1]).read_bytes() for i, arg in enumerate(argv) if arg == '--image']
                self.assertNotIn('private_', prompt)
                for field in ('review_state_sha256', 'cards/', '"path"', '"sha256"'):
                    self.assertNotIn(field, prompt)
                self.assertEqual('independent_votes' in request, model == 'judge')
                rows = []
                for index, task in enumerate(request['tasks'], 1):
                    self.assertEqual(set(task), TASK_FIELDS)
                    self.assertEqual(task['image_refs'], [dict(id='I0', blocks=['Q0'], attachment_index=index)])
                    primary = model if task['input_hash'] == 'b' and model in 'abc' else 'a'
                    edge = dict(concept_id=primary, evidence='[I0]', scope='whole', role='primary')
                    rows.append(dict(question_id=task['question_id'], input_hash=task['input_hash'],
                                     vocab_version='fixture', required_topics=['P1'], scope_status='complete',
                                     concepts=[edge], vocab_gap=[]))
                packets[model] = (request['tasks'], received)
                text = json.dumps(dict(results=rows))
                reply = [dict(type='item.completed', item=dict(type='agent_message', text=text)),
                         dict(type='turn.completed')]
                return CompletedProcess(argv, 0, '\n'.join(map(json.dumps, reply)), '')

            runner = BatchRunner('prompt', vocab, topics, 1, root=root)
            with (patch.object(cli, '_run', side_effect=simulate),
                  patch.object(concept_jury, 'executable', return_value='stub'),
                  patch.object(scan, 'ROOT', root), ThreadPoolExecutor(3) as pool):
                production, _ = scan.annotate(tasks, 'prompt', vocab, topics, 1, 'stub', cli.Seat('codex', 'scan'))
                self.assertTrue(production)
                rows, log, stats = jury_batch(pool, runner, tasks, seats, judge)
                self.assertEqual(stats['adjudicated'], 1, log)
                for name in 'abc':
                    self.assertEqual(packets[name], packets['scan'])
                self.assertEqual(packets['judge'][1], packets['scan'][1][1:])
                self.assertEqual(packets['judge'][0][0]['question_id'], tasks[1]['question_id'])
                self.assertTrue(packets['judge'][1][0].startswith(b'\x89PNG'))
                self.assertTrue(all(row['required_topics'] == ['P1'] for row in rows.values()))

                with patch.object(cli, '_run', side_effect=AssertionError('不得发起模型请求')):
                    incomplete = [dict(tasks[0], image_refs=[])]
                    rows, log, _ = jury_batch(pool, runner, incomplete, seats, judge)
                    self.assertIsNone(rows)
                    self.assertIn('I0', log[0]['error'])
                    rows, log = scan.annotate(incomplete, 'prompt', vocab, topics, 1, 'stub', seats[0])
                    self.assertIsNone(rows)
                    self.assertIn('I0', log[0]['error'])
                    mixed = [*seats[:2], cli.Seat('agy', 'text-only')]
                    rows, log, _ = jury_batch(pool, runner, tasks, mixed, judge)
                    self.assertIsNone(rows)
                    self.assertIn('传图', log[0]['error'])
                    path.write_bytes(b'changed')
                    rows, log, _ = jury_batch(pool, runner, tasks, seats, judge)
                    self.assertIsNone(rows)
                    self.assertIn('内容已变更', log[0]['error'])
                    path.unlink()
                    rows, log = runner.attempts(tasks, [(seats[0], 0)], 'annotator')
                    self.assertIsNone(rows)
                    self.assertTrue(log[0]['attachment_error'])
                    self.assertIn(tasks[1]['question_id'], log[0]['error'])
                    tasks[1]['image_refs'][0] = tasks[0]['image_refs'][0]
                    rows, log = scan.annotate(tasks, 'prompt', vocab, topics, 1, 'stub', seats[0])
                    self.assertIsNone(rows)
                    self.assertIn('越界', log[0]['error'])

    def test_checked_seat(self):
        vocab, _ = read_vocab()
        term = next(t for t in vocab['items'] if t['dimension'] == 'method' and t['aliases'])
        code = term['id']
        task = dict(dict.fromkeys(TASK_FIELDS, ''), stem_text='判断\nA. 甲\nB. 乙', image_refs=[],
                    solution_text='[S0] 依据', vocab_version=vocab['version'], topic_code='P1',
                    parts=[dict(part_id='1', stem_text='甲', depends_on=[]),
                           dict(part_id='2', stem_text='乙\nA. 甲\nB. 乙', depends_on=['1'])])
        ids = [f'Q{n:024x}' for n in range(1, 11)]
        tasks = [dict(task, question_id=i, input_hash=sha256(i.encode()).hexdigest(),
                      **{GUARD: 'a'*64}, previous='private') for i in ids]
        units = ['A', 'B', '1', '2.A', '2.B']
        checks = {k: dict(target='独立读图', primary=[code], gaps={}) for k in units}
        edge = dict(concept_id=code, role='primary', scope='whole', evidence='[S0] 直接判别变化关系')
        answer = dict(vocab_version=vocab['version'], required_topics=['P1'], scope_status='complete',
                      concepts=[edge], checks=checks, vocab_gap=[])
        def gap(label):
            comparison = dict(near=code, reason='已有定义限于其他作用对象')
            return dict(answer, concepts=[], vocab_gap=[label],
                        checks={k: dict(target='核对目标', primary=[], gaps={label: comparison}) for k in units})

        rows = [deepcopy(answer) for _ in tasks]
        rows[1].update(concepts=[])
        del rows[2]['checks']['2.B']
        rows[3]['concepts'][0]['evidence'] = '[S42] 不存在'
        rows[4]['concepts'][0]['scope'] = '3'
        rows[5]['concepts'][0]['evidence'] = '[S0]'
        rows[6] = gap(' ' + term['aliases'][0] + ' ')
        rows[7] = gap('虚构新现象')
        rows[8]['concepts'][0].update(scope='2.B', evidence='[2.A] 指错位置')
        rows[9]['concepts'][0].update(scope='2.B', evidence='[2.B] 对应目标')
        by_id = dict(zip(ids, rows))
        def seat(seat, packet, timeout):
            self.assertNotIn('private', packet)
            self.assertNotIn(GUARD, packet)
            material = json.loads(packet.splitlines()[-1])['tasks']
            self.assertTrue(all(t['check_units'] == units for t in material))
            return json.dumps(dict(results=[dict(by_id[t['question_id']], question_id=t['question_id'],
                                                 input_hash=t['input_hash']) for t in material]))

        self.assertEqual(sha256(scan.frozen_prompt()).hexdigest(), V6_HASH)
        self.assertTrue(prompt_bytes(V7_PROMPT, V7_HASH))
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            src, out = folder/'tasks.jsonl', folder/'checked.jsonl'
            src.write_text(''.join(json.dumps(t)+'\n' for t in tasks))
            argv = ['jury', 'annotate', str(src), '--prompt', str(V7_PROMPT), '--engine', 'codex',
                    '--model', 'offline', '--output', str(out), '--batch-size', '10']
            with (patch.object(sys, 'argv', argv), patch.object(concept_jury, 'invoke', side_effect=seat) as mock,
                  redirect_stdout(StringIO())):
                self.assertEqual(concept_jury.main(), 1)
                saved = list(concept_jury.json_records(out))
                self.assertEqual([t['question_id'] for t in saved], [ids[0], ids[7]])
                self.assertTrue(all(t[GUARD] == 'a'*64 for t in saved))
                report = json.loads(out.with_suffix('.report.json').read_text())
                self.assertEqual(report['signature']['protocol'], PROTOCOL)
                issues = list(concept_jury.json_records(out.with_suffix('.review.jsonl')))
                self.assertEqual(sum(item['blocked'] for item in issues), 8)
                self.assertEqual({i['issues'][0]['reason'] for i in issues}, {
                    'empty_without_gap', 'unit_mismatch', 'invalid_evidence', 'scope_mismatch', 'known_term_gap',
                    'empty_with_gap', 'evidence_scope_mismatch', 'primary_scope_mismatch'})
                by_id.update({i: answer for i in ids if i not in (ids[0], ids[7])})
                self.assertEqual(concept_jury.main(), 0)
                self.assertEqual(concept_jury.main(), 0)
                self.assertEqual(mock.call_count, 2)
                self.assertEqual(len(list(concept_jury.json_records(out))), 10)
                self.assertEqual(len(list(concept_jury.json_records(out.with_suffix('.review.jsonl')))), 1)

    def test_v7_candidate_report_path(self):
        vocab, _ = read_vocab()
        term = vocab['items'][0]['id']
        task = dict(dict.fromkeys(TASK_FIELDS, ''), question_id='demo', input_hash='hash',
                    vocab_version=vocab['version'], stem_text='虚构题', parts=[], image_refs=[])
        answer = dict(question_id='demo', input_hash='hash', vocab_version=vocab['version'],
                      scope_status='complete', required_topics=['P1'], vocab_gap=[],
                      concepts=[dict(concept_id=term, role='primary', scope='whole', evidence='[Q] 直接考查')])
        checked = dict(answer, checks=dict(whole=dict(target='核对目标', primary=[term], gaps={})))
        with TemporaryDirectory() as temp, patch.object(concept_jury, 'invoke') as mock:
            root = Path(temp)
            tasks, out = root/'in.jsonl', root/'candidate.jsonl'
            default, custom = out.with_suffix('.report.json'), root/'other.json'
            tasks.write_text(json.dumps(task))
            argv = ['jury', 'annotate', str(tasks), '--engine', 'codex', '--model', 'stub', '--output', str(out)]
            def run(*options):
                with patch.object(sys, 'argv', argv + list(options)), redirect_stdout(StringIO()):
                    return concept_jury.main()
            def refused():
                errors = StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit):
                    run('--prompt', str(V7_PROMPT), '--report', str(custom))
                self.assertIn('candidate.report.json', errors.getvalue())
            mock.return_value = json.dumps(dict(results=[checked]))
            refused()
            mock.assert_not_called()
            self.assertFalse(out.exists() or custom.exists() or default.exists())
            def interrupt(*_):
                self.assertEqual(json.loads(default.read_bytes())['signature']['protocol'], PROTOCOL)
                raise RuntimeError('模拟标注中断')
            mock.side_effect = interrupt
            with self.assertRaisesRegex(RuntimeError, '模拟标注中断'):
                run('--prompt', str(V7_PROMPT))
            self.assertTrue(default.exists() and not out.exists())
            mock.side_effect = None
            self.assertEqual(run('--prompt', str(V7_PROMPT), '--report', str(default)), 0)
            custom.write_bytes(default.read_bytes())
            original = (out.read_bytes(), default.read_bytes())
            refused()
            self.assertEqual((out.read_bytes(), default.read_bytes()), original)
            self.assertEqual(mock.call_count, 2)
            argv[-1] = str(root/'legacy.jsonl')
            mock.return_value = json.dumps(dict(results=[answer]))
            self.assertEqual(run('--report', str(root/'explicit.json')), 0)
            self.assertTrue((root/'explicit.json').exists())

    def test_duplicate_unit_numbers(self):
        task = dict(stem_text='A. 一\nA. 二\nC. 三', solution_text='[S0] 原解', image_refs=[],
                    parts=[dict(part_id='1', stem_text='A. 甲\nB. 乙\nA. 丙')])
        original = deepcopy(task)
        units = unit_ids(task)
        self.assertEqual(units, ['A#1', 'A#2', 'C', '1.A#1', '1.B', '1.A#2'])
        self.assertEqual(original, task)
        row = dict(concepts=[dict(concept_id='x', role='primary', scope='whole', evidence='[1.A#2] 判别条件')],
                   scope_status='complete', required_topics=['P1'], vocab_gap=[],
                   checks={k: dict(target='独立判断', primary=['x'], gaps={}) for k in units})
        check_answer(row, task, {'x':'x'})
        row['concepts'][0]['evidence'] = '[1.A] 编号不唯一'
        with self.assertRaises(CheckError):
            check_answer(row, task, {'x':'x'})
        task.update(stem_text='A. 一\nB. 二', parts=[])
        self.assertEqual(unit_ids(task), ['A', 'B'])

    def test_jury_role_challenge(self):
        vocab = dict(version='v', items=[dict(id=k, name=k, dimension='model') for k in 'xy'])
        prompt = prompt_bytes(V7_PROMPT, V7_HASH).decode()
        tasks = {i:dict(dict.fromkeys(TASK_FIELDS, ''), question_id=i, input_hash=i, vocab_version='v',
                        stem_text='题干', parts=[], image_refs=[]) for i in ('same', 'split')}
        seats = [cli.Seat('codex', name) for name in 'abc']
        judge = cli.Seat('codex', 'judge')
        def vote(i, role):
            direct = ['x', 'y'] if role == 'primary' else ['x']
            return dict(question_id=i, input_hash=i, vocab_version='v', scope_status='complete',
                        required_topics=['P1'], vocab_gap=[],
                        concepts=[dict(concept_id=k, role='primary' if k in direct else 'secondary',
                                       scope='whole', evidence='[Q] 判别条件' if k in direct else '[Q] 只供中间计算')
                                  for k in 'xy'],
                        checks=dict(whole=dict(target='模型判别', primary=direct, gaps={})))
        votes = [vote('split', r) for r in ('secondary', 'secondary', 'primary')]
        self.assertFalse(concept_jury.needs_judge(votes, legacy=True))
        self.assertTrue(concept_jury.needs_judge(votes))
        def fixture(seat, text, timeout):
            payload = json.loads(text.splitlines()[-1])
            if seat == judge:
                self.assertEqual([r['question_id'] for r in payload['tasks']], ['split'])
                self.assertEqual(len(payload['independent_votes']['split']), 3)
                return json.dumps(dict(results=[vote('split', decision)]))
            return json.dumps(dict(results=[vote(t['question_id'],
                'primary' if seat.model == 'c' and t['question_id'] == 'split' else 'secondary')
                for t in payload['tasks']]))
        runner = BatchRunner(prompt, vocab, [dict(code='P1')], 1, fixture)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            opts = argparse.Namespace(mode='jury', workers=3, batch_size=2, output=root/'out.jsonl',
                                      report=root/'out.report.json', retry_out=root/'retry.jsonl')
            decision = 'primary'
            with patch.object(opts, 'report', root/'other.json'), self.assertRaisesRegex(ValueError, 'out.report.json'):
                run_batch_jobs(opts, runner, tasks, seats, judge)
            self.assertEqual(run_batch_jobs(opts, runner, tasks, seats, judge)['failed'], 1)
            self.assertEqual(json.loads(opts.output.read_bytes())['question_id'], 'same')
            queue = root/'out.review.jsonl'
            note = json.loads(queue.read_bytes())
            self.assertTrue(note['blocked'])
            self.assertEqual(note['issues'][0]['reason'], 'unresolved_jury')
            decision = 'secondary'
            self.assertEqual(run_batch_jobs(opts, runner, tasks, seats, judge)['completed'], 2)
            note = json.loads(queue.read_bytes())
            self.assertFalse(note['blocked'])
            self.assertEqual(note['issues'][0]['reason'], 'adjudicated')
            self.assertEqual(list(concept_jury.json_records(opts.output))[-1]['concepts'][1]['role'], 'secondary')

    def test_v6_ruling_and_separate_majorities(self):
        task = dict(dict.fromkeys(TASK_FIELDS, ''), question_id='q', input_hash='h', vocab_version='v',
                    stem_text='A. 甲\nB. 乙\nC. 丙', parts=[], image_refs=[])
        seats = [cli.Seat('codex', name) for name in 'abc']
        judge = cli.Seat('codex', 'judge')
        def ballot(role, scope='whole', label='票', topic='P1'):
            links = [dict(concept_id='x', role='primary', scope='whole', evidence='公认项')]
            if role:
                links.append(dict(concept_id='y', role=role, scope=scope, evidence=label))
            return dict(question_id='q', input_hash='h', vocab_version='v', scope_status='complete',
                        required_topics=[topic], concepts=links, vocab_gap=[])
        options = [ballot('primary', k, k, 'P'+str(i)) for i, k in enumerate('ABC', 1)]
        def fixture(seat, prompt, timeout):
            vote = ballot('primary', 'B', '裁决证据', 'P4') if seat == judge else options[seats.index(seat)]
            return json.dumps(dict(results=[vote]))
        runner = BatchRunner(scan.frozen_prompt().decode(),
                             dict(items=[dict(id=i, dimension='model') for i in 'xy']),
                             [dict(code=f'P{i}') for i in range(1,5)], 1, fixture)
        with ThreadPoolExecutor(3) as pool:
            rows, _, stats = jury_batch(pool, runner, [task], seats, judge)
            self.assertEqual(stats['adjudicated'], 1)
            self.assertEqual(rows['q']['required_topics'], ['P1','P2','P3','P4'])
            edge = rows['q']['concepts'][1]
            self.assertEqual((edge['scope'], edge['evidence']), ('B', '裁决证据'))
            old, _, old_stats = jury_batch(pool, runner, [task], seats, judge, legacy=True)
            self.assertEqual(old_stats['adjudicated'], 0)
            self.assertEqual(old['q']['concepts'][1]['scope'], 'A')

        minor = ballot('secondary')
        absent = ballot(None)
        conflict = concept_jury.disagreements([*options[:2], minor], minor)
        self.assertIn('role', conflict['y']['unresolved'])
        self.assertTrue(concept_jury.needs_judge([minor, minor, absent]))
        self.assertIn('present', concept_jury.disagreements([minor, minor, absent], absent)['y']['unresolved'])
        self.assertFalse(concept_jury.needs_judge([minor, absent, absent]))
        self.assertTrue(concept_jury.needs_judge([minor, ballot('prereq'), absent]))

    def test_missing_ruling_is_not_consensus(self):
        topics = [dict(code='P1')]
        vocab = dict(items=[dict(id=k, dimension='model') for k in 'xyz'], version='v')
        tasks = {i:dict(dict.fromkeys(TASK_FIELDS, ''), question_id=i, input_hash=i,
                        vocab_version='v', stem_text='虚构题', parts=[], image_refs=[]) for i in ('ok', 'retry')}
        seats = [cli.Seat('codex', k) for k in 'abc']
        judge = cli.Seat('codex', 'judge')
        for protocol in ('concept-topics-v2', 'concept-topics-v3', PROTOCOL):
            checked = protocol == PROTOCOL
            def fixture(seat, prompt, timeout):
                batch = json.loads(prompt.splitlines()[-1])['tasks']
                ids = {'a':'xy', 'b':'xz', 'c':'xyz', 'judge':'xyz'}[seat.model]
                rows = []
                for task in batch:
                    ident = task['question_id']
                    row = dict(question_id=ident, input_hash=ident, vocab_version='v', scope_status='complete',
                               required_topics=['P1'], vocab_gap=[],
                               concepts=[dict(concept_id=k, role='primary', scope='whole',
                                              evidence='[Q] 独立判断') for k in ids])
                    if checked:
                        row['checks'] = dict(whole=dict(target='独立判断', primary=list(ids), gaps={}))
                    if seat == judge and ident == 'retry' and reject:
                        row['input_hash'] = 'wrong'
                    rows.append(row)
                return json.dumps(dict(results=rows))

            prompt = prompt_bytes(V7_PROMPT, V7_HASH).decode() if checked else scan.frozen_prompt().decode()
            runner = BatchRunner(prompt, vocab, topics, 1, fixture)
            with self.subTest(protocol=protocol), TemporaryDirectory() as temp:
                root = Path(temp)
                opts = argparse.Namespace(mode='jury', workers=3, batch_size=2, output=root/'out.jsonl',
                                          report=root/'out.report.json', retry_out=root/'retry.jsonl')
                if protocol == 'concept-topics-v2':
                    digest = lambda x: sha256(concept_jury.json_line(x).encode()).hexdigest()
                    signature = dict(mode='jury', protocol=protocol, seats=[s.label for s in seats],
                                     judge=judge.label, prompt_sha256=V6_HASH, vocab_sha256=digest(vocab),
                                     vocab_version='v', task_sha256=digest(list(tasks.values())))
                    opts.report.write_text(json.dumps(dict(signature=signature, batches=[])))
                reject = True
                result = run_batch_jobs(opts, runner, tasks, seats, judge)
                self.assertEqual((result['completed'], result['failed'], result['adjudicated']), (1, 1, 1))
                self.assertEqual(json.loads(opts.output.read_bytes())['question_id'], 'ok')
                self.assertEqual(json.loads(opts.retry_out.read_bytes())['question_id'], 'retry')
                reject = False
                self.assertEqual(run_batch_jobs(opts, runner, tasks, seats, judge)['completed'], 2)
                self.assertEqual([r['question_id'] for r in concept_jury.json_records(opts.output)], list(tasks))

    def test_resume_signature_and_output(self):
        seat = cli.Seat('codex', 'stub')
        tasks = {i:dict(dict.fromkeys(TASK_FIELDS, ''), question_id=i, input_hash=i, vocab_version='v',
                        parts=[], image_refs=[]) for i in ('q1', 'q2')}
        calls = []
        def respond(seat, prompt, timeout):
            batch = json.loads(prompt.splitlines()[-1])['tasks']
            calls.append(len(batch))
            return json.dumps(dict(results=[dict(question_id=t['question_id'], input_hash=t['input_hash'],
                vocab_version='v', scope_status='complete', required_topics=['P1'], concepts=[],
                vocab_gap=['待核实的虚构词']) for t in batch]))
        runner = BatchRunner(scan.frozen_prompt().decode(), dict(version='v', items=[]),
                             [dict(code='P1')], 1, respond)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            opts = argparse.Namespace(mode='annotate', workers=1, batch_size=1, output=root/'out.jsonl',
                                      report=root/'out.report.json', retry_out=root/'retry.jsonl')
            def run():
                return run_batch_jobs(opts, runner, tasks, [seat], None)
            self.assertEqual(run()['completed'], 2)
            original = json.loads(opts.report.read_bytes())
            opts.report.unlink()
            with self.assertRaisesRegex(ValueError, '缺少原运行报告'):
                run()
            opts.report.write_text(json.dumps(original))
            opts.batch_size = 2
            with self.assertRaisesRegex(ValueError, '续跑'):
                run()
            old = deepcopy(original)
            for field in ('batch_size', 'topics_sha256', 'timeout', 'workers'):
                del old['signature'][field]
            for batch in old['batches']:
                del batch['accepted']
            del old['output_sha256']
            opts.report.write_text(json.dumps(old))
            with self.assertRaisesRegex(ValueError, '续跑'):
                run()
            opts.batch_size = 1
            self.assertEqual(run()['completed'], 2)
            upgraded = json.loads(opts.report.read_bytes())
            self.assertEqual(upgraded['signature']['batch_size'], 1)
            self.assertEqual(upgraded['output_sha256'], sha256(opts.output.read_bytes()).hexdigest())
            del upgraded['output_sha256']
            opts.report.write_text(json.dumps(upgraded))
            with self.assertRaisesRegex(ValueError, '摘要'):
                run()
            opts.report.write_text(json.dumps(original))
            changed = list(concept_jury.json_records(opts.output))
            changed[0]['vocab_gap'] = ['另一合法缺口']
            opts.output.write_text(''.join(json.dumps(r)+'\n' for r in changed))
            with self.assertRaisesRegex(ValueError, '摘要'):
                run()
            self.assertEqual(calls, [1, 1])

    def test_other_cli_responses(self):
        replies = {
            'agy': dict(event='result', result=dict(status='SUCCESS', structured_output=dict(answer='ok'))),
            'codebuddy': dict(subtype='success', result='ok'),
        }
        for engine, reply in replies.items():
            result = CompletedProcess([], 0, json.dumps(reply), '')
            with self.subTest(engine=engine), patch.object(cli, 'executable', return_value='stub'), patch.object(
                    cli, '_run', return_value=result):
                self.assertEqual(cli.invoke(cli.Seat(engine, 'test'), '题', 5), 'ok')


if __name__ == '__main__':
    unittest.main(verbosity=2)
