"""Exercise selective physics reviews without consulting a deployed bank or delivery."""
from contextlib import closing, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import _test_setup
from build_concepts import read_vocab, sync_vocab
from check_pack import build_pack, freeze_manual
import init_db
from pack_adoption import adopt_pack
from pack_adoption_regression import reject
import pack_lock
from pack_selection_regression import STUDENT, cli, group, paragraph, question, spec
import query_bank
import question_qa as qa


class Reviews(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(init_db, 'DB', self.root/'db/physics_bank.sqlite3'))
        self.enterContext(patch.object(pack_lock, 'ROOT', self.root))
        init_db.initialize()
        self.db = self.enterContext(closing(init_db.connect()))
        with self.db:
            sync_vocab(self.db, read_vocab()[0])
            self.db.execute("INSERT INTO students(student,updated_at,history_status) VALUES (?,'fixture','complete')",
                            (STUDENT,))

    def add(self, number, *, primary='P1.acceleration', family=None, **kw):
        with self.db:
            q = question(self.db, self.root, number, family or f'f{number}', year=2000 + number, **kw)
            self.db.execute("""INSERT INTO question_concepts(question_id,concept_id,role,confidence)
                               VALUES (?,?,'primary','reviewed')""", (q, primary))
        return q

    def edit(self, q, **changes):
        path = self.root/'cards'/q/'card.json'
        card = json.loads(path.read_text()) | changes
        path.write_text(json.dumps(card))
        return card

    def review(self, q, unit='common', **criteria):
        row = qa.review_template(self.db, q)
        row['reviewer'] = '复核甲'
        for check in row['checks'].values():
            check.update(conditions='ok', answer='ok', solution='ok', evidence='由初态和加速度可唯一确定末速度')
        row['checks'][unit].update(criteria)
        return row

    def apply(self, *rows):
        with self.db:
            return qa.apply_reviews(self.db, rows)

    def search(self, *args):
        meta = {}
        _, rows, _ = query_bank.query(self.db, query_bank.parse_args([*args, '--json', '--with-meta']),
                                     semantic_meta=meta)
        return [r['id'] for r in rows], meta.get('question_qa', {}).get('examples', [])

    def test_workflow(self):
        q = self.add(1)
        path = self.root/'review.jsonl'

        def run(*args, status=0):
            stdout = StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(qa.main(list(map(str, args))), status, stdout.getvalue())
            return json.loads(stdout.getvalue())

        run('export', '--ids', q, '--out', path)
        row = self.review(q)
        self.assertEqual(json.loads(path.read_text())['material_hash'], row['material_hash'])
        args = ['check', '--file', path]
        run(*args, status=1)
        path.write_text('{"x":1,"x":2}')
        self.assertIn('重复', run(*args, status=1)['message'])
        path.write_text(json.dumps(row))
        self.assertEqual(run(*args)['changes'], 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_qa'").fetchone())
        self.assertEqual(run(*args, '--apply')['changes'], 1)
        self.assertEqual(run(*args, '--apply')['changes'], 0)
        row['checks']['common']['answer'] = 'wrong'
        with self.assertRaisesRegex(ValueError, '已更新'):
            self.apply(row)
        with self.assertRaisesRegex(ValueError, '重复'):
            self.apply(row, row)

    def test_question_and_embedded_units(self):
        q = self.add(1)
        options = [dict(label=letter, blocks=[paragraph('选择内容')]) for letter in 'AB']
        self.edit(q, parts=[dict(part_id='1', blocks=[paragraph('判断各项')], options=options),
                            dict(part_id='2', blocks=[paragraph('（1）求速度（2）求位移')])])
        row = self.review(q)
        self.assertEqual(set(row['checks']), {'common', '1', '1.A', '1.B', '2', '2.1', '2.2'})
        for unit in row['checks']:
            incomplete = deepcopy(row)
            del incomplete['checks'][unit]
            with self.assertRaisesRegex(ValueError, '漏核'):
                self.apply(incomplete)
        for changes in [dict(evidence=''), dict(answer=''), dict(required_topics=['P100']),
                        dict(required_terms=['T.invalid'])]:
            with self.assertRaises(ValueError):
                self.apply(self.review(q, **changes))
        row['checks']['2.3'] = row['checks']['2']
        self.apply(row)
        fresh = self.review(q)
        del fresh['checks']['2.3']
        with self.assertRaisesRegex(ValueError, '漏核'):
            self.apply(fresh)

    def test_material_batch_and_assets(self):
        q, r = self.add(1, image=True), self.add(2)
        row = self.review(r)
        self.edit(r, adapted=False)
        self.assertEqual(self.review(r)['material_hash'], row['material_hash'])
        self.edit(r, adapted=True)
        with self.assertRaisesRegex(ValueError, '材料已变'):
            self.apply(self.review(q), row)
        self.assertFalse(qa._stored(self.db, [q]))
        self.apply(self.review(q), self.review(r))
        self.edit(r, solution=[paragraph('改变了解析')])
        (self.root/'cards'/q/'assets/diagram.png').write_bytes(b'changed')
        ids, issues = self.search()
        self.assertFalse(ids)
        self.assertEqual([i['code'] for i in issues], ['QUESTION_QA_REQUIRED', 'QUESTION_MATERIAL_CHANGED'])

    def test_selection_swap_and_fallback(self):
        good, bad = self.add(1, family='same'), self.add(2, family='same')
        self.apply(self.review(bad, 'whole', answer='wrong'))
        ids, issues = self.search('--unique-family', '--sort', 'year_desc', '--limit', '1')
        self.assertEqual(ids, [good])
        self.assertEqual(issues[0]['unit'], 'whole')
        self.assertEqual(self.search('--id', bad)[0], [])
        self.assertEqual(self.search('--id', bad, '--all-status')[0], [bad])
        lock = build_pack(self.db, spec(group('g', 1), sort='year_desc'), self.root/'draft')
        self.assertEqual(lock['ordered_items'][0]['question_id'], good)
        result = cli('--lock', self.root/'draft/pack_lock.json', '--swap', '1='+bad,
                     '--out', self.root/'swap', code='SWAP_INVALID')
        self.assertEqual(result['invalid_positions'][0]['code'], 'QUESTION_QA_FAILED')
        self.apply(self.review(good, solution='disputed'))
        with self.assertRaises(pack_lock.PackError) as failed:
            build_pack(self.db, spec(group('g', 1), scope_mode='best-effort'), self.root/'empty')
        counts = failed.exception.details['candidate_counts']['g']
        self.assertEqual((counts['known_used'], counts['qa_excluded']), (0, 2))
        with self.assertRaises(pack_lock.PackError) as manual:
            freeze_manual(self.db, [good], self.root/'manual', theme='测试')
        self.assertEqual(manual.exception.details['invalid_positions'][0]['code'], 'QUESTION_QA_REQUIRED')
        self.assertFalse((self.root/'manual').exists())

    def test_additive_requirements(self):
        q = self.add(1)
        self.apply(self.review(q, required_terms=['M.horizontal_projectile']))
        self.assertEqual(self.search('--up-to', 'P3')[0], [])
        self.assertEqual(self.search('--up-to', 'P4')[0], [q])
        self.apply(self.review(q, required_terms=['M.inclined_plane', 'T.force_diagram', 'P17.ticker_tape']))
        self.assertEqual(self.search('--allowed-topic', 'P1')[0], [q])
        self.apply(self.review(q, required_topics=['P17']))
        self.assertEqual(self.search('--up-to', 'P16', '--scope-mode', 'best-effort')[0], [])
        lock = build_pack(self.db, spec(group('g', 1), allowed_topics=['P1', 'P17']), self.root/'draft')
        self.assertEqual(lock['ordered_items'][0]['scope_snapshot']['required_topics'], ['P1', 'P17'])
        self.assertEqual(qa.pack_summary(lock)['checked'], 1)
        self.apply(self.review(q, required_topics=[]))
        with self.db:
            self.db.execute("""UPDATE question_concept_scopes SET required_topics_json='["P1","P17"]'""")
        self.assertEqual(self.search('--up-to', 'P16')[0], [])

    def test_new_stage_and_independent_part(self):
        q = self.add(1, topic='P4', primary='P4.relative_velocity')
        self.edit(q, parts=[dict(part_id='1', blocks=[paragraph('求位移')]),
                            dict(part_id='2', blocks=[paragraph('求速度')])])
        args = ['--taught-through', '运动的合成与分解']
        self.assertEqual(self.search(*args)[0], [q])
        for criteria, code in [
                (dict(required_terms=['M.horizontal_projectile']), 'OUT_OF_SCOPE'),
                (dict(required_terms=['P4.projectile_range']), 'SCOPE_UNVERIFIED'),
                (dict(required_topics=['P4']), 'SCOPE_UNVERIFIED')]:
            self.apply(self.review(q, '2', **criteria))
            ids, reasons = self.search(*args)
            self.assertEqual(ids, [])
            self.assertEqual((reasons[0]['code'], reasons[0]['unit']), (code, '2'))
        self.apply(self.review(q, '2', required_terms=['P4.relative_velocity']))
        self.assertEqual(self.search(*args)[0], [q])

    def test_adoption_and_reprint(self):
        q = self.add(1)
        folder = self.root/'draft'
        build_pack(self.db, spec(group('g', 1)), folder)
        self.enterContext(patch('pack_audit.verify_layout_audit', return_value={'warnings': []}))
        self.apply(self.review(q, answer='disputed'))
        reject(self.db, folder, 'QUESTION_QA_REQUIRED')
        self.apply(self.review(q, answer='wrong'))
        reject(self.db, folder, 'QUESTION_QA_FAILED')
        self.edit(q, answer=[paragraph('修订答案')])
        self.apply(self.review(q))
        reject(self.db, folder, 'QUESTION_MATERIAL_CHANGED')
        pack_lock.validated_snapshot(folder/'pack_lock.json')
        fresh = self.root/'fresh'
        build_pack(self.db, spec(group('g', 1)), fresh)
        self.apply(self.review(q, required_topics=['P17']))
        reject(self.db, fresh, 'OUT_OF_SCOPE')
        self.apply(self.review(q, required_topics=[]))
        self.assertEqual(adopt_pack(fresh)['status'], 'adopted')
        self.apply(self.review(q, solution='wrong'))
        self.assertEqual(adopt_pack(fresh)['status'], 'already_adopted')
        self.assertEqual(self.db.execute('SELECT count(*) FROM student_history').fetchone()[0], 1)

    def test_hints_and_legacy(self):
        lock = {'ordered_items': [{}, {'scope_snapshot': None}, {'scope_snapshot': {'question_qa': None}}]}
        self.assertEqual(qa.pack_summary(lock)['unreviewed'], 3)
        q = self.add(1, kind='单选')
        card = self.edit(q, options=[dict(label=x, blocks=[paragraph('选项')]) for x in 'AB'],
                         answer=[paragraph('A')], solution=[paragraph('故选A')])
        self.assertFalse(qa._hints(self.db, card))
        card['solution'] = [paragraph('故选B')]
        hint = qa._hints(self.db, card)[0]
        self.assertEqual((hint['priority'], hint['units']), ('focus', ['A', 'B']))


if __name__ == '__main__':
    unittest.main()
