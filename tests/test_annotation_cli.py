"""Exercise annotation configuration and CLI responses without contacting a model."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import _test_setup  # Make sibling tools importable.
import annotation_cli as cli
from concept_jury import BatchRunner, TASK_FIELDS, jury_batch, run_batch_jobs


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
