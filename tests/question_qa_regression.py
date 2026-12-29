"""Exercise selective physics reviews without consulting a deployed bank or delivery."""
from contextlib import closing, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
from io import StringIO
import json
from pathlib import Path
import sqlite3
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

    def qa_cli(self, *args, status=0):
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(qa.main(list(map(str, args))), status, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_before_write_backup_and_daily_restore(self):
        q = self.add(1)
        row = self.review(q, answer='wrong')
        with patch('history_migration.backup_database', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.apply(row)
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_qa'").fetchone())
        folder = init_db.DB.parent/'history_backups'
        with patch.object(init_db, 'DB', self.root/'not-the-database.sqlite3'):
            self.apply(row)
        first, = folder.glob('*.sqlite3')
        with closing(sqlite3.connect(first)) as prior:
            self.assertFalse(prior.execute("SELECT 1 FROM sqlite_schema WHERE name='question_qa'").fetchone())
        with patch('history_migration.backup_database', side_effect=AssertionError('不应备份')):
            self.assertEqual(self.apply(row), 0)
            with self.assertRaises(ValueError):
                self.apply(self.review(q, answer='invalid'))

        class Tomorrow(date):
            @classmethod
            def today(cls):
                return date.today() + timedelta(days=1)

        with patch('history_migration.date', Tomorrow):
            self.apply(self.review(q))
        second, = set(folder.glob('*.sqlite3')) - {first}
        with self.db:
            self.db.execute('DROP TABLE question_qa')
            self.db.execute("UPDATE students SET notes='保留现状'")
        args = ('restore', '--file', second)
        self.assertEqual(self.qa_cli(*args)['verdicts']['wrong'], 1)
        self.assertFalse(qa._stored(self.db, [q]))
        self.assertEqual(self.qa_cli(*args, '--apply')['changes'], 1)
        self.assertEqual(self.search()[0], [])
        self.assertEqual(self.db.execute('SELECT notes FROM students').fetchone()[0], '保留现状')
        self.qa_cli('restore', '--file', first, '--apply', status=1)
        self.qa_cli('restore', '--file', init_db.DB, '--apply', status=1)

    def test_portable_reviews_and_stale_material(self):
        q, r = self.add(1), self.add(2, image=True)
        a, b, c = self.add(3), self.add(4), self.add(5, image=True)
        ids = [q, r, a, b, c]
        self.apply(self.review(q), self.review(r), self.review(a, answer='wrong'),
                   self.review(b, solution='disputed'), self.review(c))
        original = qa._stored(self.db, ids)
        path = self.root/'reviews.json'
        result = self.qa_cli('backup', '--out', path)
        self.assertEqual(result['verdicts'], dict(ok=3, wrong=1, disputed=1))
        self.assertEqual(result['units'], 10)
        self.assertNotIn(STUDENT, path.read_text(encoding='utf-8'))
        self.qa_cli('backup', '--out', path, status=1)
        with self.db:
            self.db.execute('DROP TABLE question_qa')
        self.edit(q, parts=[dict(part_id='1', blocks=[paragraph('改写小问')])])
        (self.root/'cards'/r/'assets/diagram.png').write_bytes(b'broken')
        args = ('restore', '--file', path)
        with patch('history_migration.backup_database', side_effect=AssertionError('预检不得备份')):
            plan = self.qa_cli(*args)
        self.assertFalse(plan['applied'])
        self.assertEqual((plan['changes'], plan['stale'], plan['stale_ids']), (5, 2, [q, r]))
        self.assertEqual(plan['unreadable_ids'], [r])
        self.assertFalse(qa._stored(self.db, ids))
        with patch('history_migration.backup_database', side_effect=OSError('disk full')):
            self.qa_cli(*args, '--apply', status=1)
        self.assertFalse(qa._stored(self.db, ids))
        self.assertTrue(self.qa_cli(*args, '--apply')['applied'])
        self.assertEqual(qa._stored(self.db, ids), original)
        self.assertEqual(self.search()[0], [c])
        with patch('history_migration.backup_database', side_effect=AssertionError('重复恢复不得备份')):
            repeat = self.qa_cli(*args, '--apply')
        self.assertEqual((repeat['changes'], repeat['unchanged'], repeat['stale']), (0, 5, 2))
        self.assertEqual(qa.check_questions(self.db, [q])[q]['code'], 'QUESTION_MATERIAL_CHANGED')
        (self.root/'cards'/c/'assets/diagram.png').unlink()
        self.assertFalse(self.search()[0])
        self.apply(self.review(q))
        self.assertEqual(self.search()[0], [q])
        self.edit(q, answer=[paragraph('后续改动')])
        self.assertFalse(self.search()[0])

    def test_restore_conflicts_and_atomicity(self):
        q, r = self.add(1), self.add(2)
        self.apply(self.review(q), self.review(r, answer='disputed'))
        path = self.root/'backup.json'
        self.qa_cli('backup', '--out', path)
        raw = path.read_bytes()
        args = ('restore', '--file', path, '--apply')
        self.apply(self.review(r, answer='wrong'))
        with self.db:
            self.db.execute('DELETE FROM question_qa WHERE question_id=?', (q,))
        before = qa._stored(self.db, [q, r])
        with patch('history_migration.backup_database', side_effect=AssertionError('冲突不得写入')):
            result = self.qa_cli(*args, status=2)
            self.assertEqual(result['conflicts'][0]['code'], 'REVIEW_CONFLICT')
            self.assertEqual(qa._stored(self.db, [q, r]), before)
            missing = json.loads(raw)
            item = missing['reviews'][1]
            item['review']['question_id'] = 'Q' + 'a'*24
            item['review_hash'] = pack_lock.digest(item['review'])
            missing['sha256'] = pack_lock.digest(missing['reviews'])
            path.write_text(json.dumps(missing))
            self.assertEqual(self.qa_cli(*args, status=2)['conflicts'][0]['code'], 'MISSING_QUESTION')
            corrupt = json.loads(raw)
            corrupt['reviews'][0]['review']['reviewer'] = 'changed'
            path.write_text(json.dumps(corrupt))
            self.qa_cli(*args, status=1)
            corrupt['sha256'] = pack_lock.digest(corrupt['reviews'])
            path.write_text(json.dumps(corrupt))
            self.qa_cli(*args, status=1)
            duplicate = json.loads(raw)
            duplicate['reviews'].append(duplicate['reviews'][0])
            duplicate['sha256'] = pack_lock.digest(duplicate['reviews'])
            path.write_text(json.dumps(duplicate))
            self.qa_cli(*args, status=1)
            self.assertEqual(qa._stored(self.db, [q, r]), before)
        path.write_bytes(raw)
        with self.db:
            self.db.execute('DELETE FROM question_qa')
            self.db.execute(f"""CREATE TRIGGER fault BEFORE INSERT ON question_qa
                                WHEN NEW.question_id='{r}' BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.qa_cli(*args, status=1)
        self.assertFalse(qa._stored(self.db, [q, r]))

    def test_workflow(self):
        q = self.add(1)
        path = self.root/'review.jsonl'

        run = self.qa_cli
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

    def test_native_equation_hints_are_advisory(self):
        from omml import omml

        q = self.add(1)
        parts = [dict(part_id=str(i), blocks=[paragraph('求对应的物理量')]) for i in (1, 2)]
        for formula, text, expected in [
            (r'\Delta U=U_{2}-V_{1}', 'ΔU=U2-V1', '量符'),
            (r'F-m_{1}g=m_{2}\frac{v^{2}}{r}', 'F-m1g=m2v2r', '质量'),
            (r'\Delta U=U_{2}-U_{1}', 'ΔU=U2-U1', None),
            (r'F-m_{1}g=m_{1}\frac{v^{2}}{r}', 'F-m1g=m1v2r', None),
            (r'\Delta U=U^{2}-V^{1}', 'ΔU=U2-V1', None),
            (r'\Delta U=U_{2}-U_{1}', 'ΔU=U2-V1', None),
        ]:
            with self.subTest(formula=formula, text=text):
                run = dict(kind='omml', xml=omml(formula, strict=True), text=text)
                card = self.edit(q, parts=parts, solution=[paragraph('（2）由题意得'),
                                                          dict(kind='paragraph', runs=[run])])
                focus = [h for h in qa._hints(self.db, card) if h['priority'] == 'focus']
                if expected:
                    self.assertEqual([h['units'] for h in focus], [['2']])
                    self.assertIn(expected, focus[0]['reason'])
                else:
                    self.assertFalse(focus)
        self.edit(q, parts=[], solution=[paragraph('略去过程')], answer=[dict(kind='paragraph', runs=[
            dict(kind='omml', xml=omml(r'\Delta x=x_{2}-y_{1}'), text='Δx=x2-y1')])])
        draft = freeze_manual(self.db, [q], self.root/'draft', theme='测试')
        self.assertIn('答案', qa.pack_summary(draft)['hints'][0]['reason'])
        self.apply(self.review(q))
        fresh = freeze_manual(self.db, [q], self.root/'fresh', theme='测试')
        self.assertEqual(qa.pack_summary(fresh), dict(checked=1, unreviewed=0, hints=[]))

    def test_compare_figures_and_starting_states(self):
        q = self.add(1, image=True)
        card = self.edit(q)
        card['stem'][0]['runs'][0]['value'] = '粒子垂直进入匀强磁场。'
        chart = deepcopy(card['stem'][0]['runs'][-1])
        card['solution'] = [paragraph('根据左手定则确定轨迹圆心。'), dict(kind='paragraph', runs=[chart])]
        self.assertIn('偏转侧', qa._hints(self.db, card)[0]['reason'])
        chart['conversion'] = 'ole_preview'
        self.assertFalse(qa._hints(self.db, card))
        card['solution'] = [paragraph('根据气体状态方程计算。')]
        for first, second, expected in [
            ('将气体加热，求末温。', '若保持等温压缩，求压力。', True),
            ('将气体加热，求末温。', '若恢复初态后等温压缩，求压力。', False),
            ('若将气体加热，求末温。', '若保持等温压缩，求压力。', False),
            ('气体温度保持不变。', '若保持等温压缩，求压力。', False),
        ]:
            card['parts'] = [dict(part_id=str(i), blocks=[paragraph(t)]) for i, t in enumerate((first, second), 1)]
            self.assertEqual([h['units'] for h in qa._hints(self.db, card) if '等温' in h['reason']],
                             [['1', '2']] if expected else [])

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
