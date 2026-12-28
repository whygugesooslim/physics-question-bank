"""Exercise query CLI and source backfill against a self-contained sample bank."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from _test_setup import ROOT

from backfill_sources import extract_metadata
from init_db import BANK_META, SCHEMA
from profile_rules import V2
from query_bank import check_selected_questions, resolve_query_spec, select_candidates


def seed_bank(path):
    questions = [
        ('A', 'f1', 'P11', '磁场', '磁场中小球', 1, 'ready'),
        ('B', 'f1', 'P11', '磁场', '另一道变式', 0, 'ready'),
        ('C', 'f2', 'P12', '电磁感应', '感应线圈', 0, 'ready'),
        ('D', 'f3', 'P11', '磁场', '带电粒子', 1, 'ready'),
        ('E', 'f4', 'P11', '磁场', '无出处的题', 0, 'ready'),
        ('F', 'f5', 'P11', '磁场', '第二道磁场题', 0, 'ready'),
        ('G', 'f6', 'P11', '磁场', '未审定磁场题', 0, 'incomplete'),
    ]
    profiles = [
        ('A', '', 'L2', 'reviewed', '', '', '["洛伦兹力"]'),
        ('B', '', 'L4', 'draft', '', '', '["磁场判据"]'),
        ('C', '', 'L3', 'reviewed', '磁场变化', '', '[]'),
        ('D', '', 'L1', 'draft', '', '磁场方向', '[]'),
        ('E', '', 'L5', 'draft', '', '', '[]'),
        ('F', '', 'L5', 'reviewed', '', '', '[]'),
        ('A', 'a', 'L5', 'draft', '磁场子问题', '', '[]'),
    ]
    sources = [
        ('A', '04', '2024年广东学校月考.docx', 2024, '广东', 1),
        ('A', '05', '2025年安徽真题.docx', 2025, '安徽', 1),
        ('A', '05', '2022年广东真题.docx', 2022, '广东', 1),
        ('B', '04', '2025年广东合格考.docx', 2025, '广东', 1),
        ('B', '05', '2026年广东真题.docx', 2026, '广东', 1),
        ('C', '04', '2025年江苏期末.docx', 2025, '江苏', 1),
        ('D', '04', '2023年广东合格考.docx', 2023, '广东', 1),
        ('D', '04', '2024年广东合格考试卷.docx', 2024, '广东', 1),
        ('F', '03', 'manifest.json#F', None, None, 1),
    ]
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute(BANK_META)
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v1')")
        db.executemany('''
            INSERT INTO questions(id, family_id, content_hash, topic_code, topic_name, question_type,
                stem_text, has_images, has_solution, card_relpath, status)
            VALUES (?, ?, ?, ?, ?, '单选', ?, ?, 0, 'card.json', ?)
        ''', [(ident, family, ident, code, topic, stem, image, status)
              for ident, family, code, topic, stem, image, status in questions])
        db.execute("INSERT INTO question_parts(question_id,part_id,stem_text) VALUES ('A','a','小问')")
        db.executemany('''
            INSERT INTO question_profiles(question_id, part_id, overall_level, review_status, facts, key_move,
                skill_tags_json, rubric_version, info, insight, integration, reasoning_load,
                math_load, context_role, after_hint, derived_tags_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, '4d-v1', 1, 2, 0, 2, 1, 'functional', '', '["派生"]')
        ''', profiles)
        db.executemany("INSERT INTO question_sources VALUES (?, ?, ?, '1', ?, ?, NULL, ?)", sources)
        db.execute("INSERT INTO student_history(student,question_id,pack_number,theme) VALUES ('学生','A','1','测试')")
        db.execute("INSERT INTO students(student,updated_at) VALUES ('学生乙','测试')")
        db.execute("INSERT INTO student_aliases VALUES ('乙同学','学生乙')")
        db.execute("""INSERT INTO student_results (student,paper_number,question_id,status,recorded_at)
                      VALUES ('学生乙','批改卷','A','wrong','测试')""")


def check_query(run):
    def query(*args):
        return json.loads(run('query_bank', *args, '--json'))

    def ids(*args):
        return [row['id'] for row in query(*args)]

    full = query()
    assert isinstance(full, list) and len(full) == 6
    assert [row['sources'] for row in full if row['id'] == 'A'] == [
        dict(pools=['04', '05'], latest_year=2025, regions=['安徽', '广东'], sample_source='2024年广东学校月考.docx')
    ]
    assert next(row['sources'] for row in full if row['id'] == 'E') == dict(
        pools=[], regions=[], latest_year=None, sample_source='')
    assert set(ids('--level', 'L2')) == {'A'}
    assert set(ids('--level', 'L2', '--level', 'L3-L4')) == {'A', 'B', 'C'}
    assert set(ids('--review-status', 'draft')) == {'B', 'D', 'E'}
    assert set(ids('--review-status', 'reviewed')) == {'A', 'C', 'F'}
    assert set(ids('--pool', '03', '--pool', '05')) == {'A', 'B', 'F'}
    assert set(ids('--year', '2022', '--year', '2023')) == {'A', 'D'}
    assert set(ids('--year-min', '2023', '--year-max', '2024')) == {'A', 'D'}
    assert set(ids('--region', '广', '--region', '江苏')) == {'A', 'B', 'C', 'D'}
    assert set(ids('--source-kw', '真题', '--source-kw', '期末')) == {'A', 'B', 'C'}
    assert set(ids('--exclude-source', '合格考')) == {'A', 'B', 'C', 'E', 'F'}
    assert set(ids('--exclude-source', '合格考', '--exclude-source', '真题')) == {'A', 'C', 'E', 'F'}
    assert ids('--pool', '04', '--source-kw', '合格考', '--exclude-source', '合格考') == ['B']
    assert ids('--pool', '05', '--year', '2025', '--region', '广东') == []
    result, = query('--pool', '05', '--year', '2022', '--region', '广东', '--source-kw', '真题')
    assert result['sources']['latest_year'] == 2025
    assert result['matched_sources'] == [dict(pool='05', year=2022, region='广东',
                                             source_file='2022年广东真题.docx', source_question_no='1')]
    assert all('matched_sources' not in row for row in full)
    assert ids('--topic', '磁场') == ids('--topic', 'P11')
    assert ids('--topic', '不存在') == []
    assert set(ids('--exclude-topic', '电磁感应')) == {'A', 'B', 'D', 'E', 'F'}
    assert ids('--exclude-topic', 'P11', '--exclude-topic', '电磁感应') == []
    assert ids('--exkw', '磁场', '--exclude-keyword', '无出处') == []
    assert set(ids('--exclude-keyword', '磁场')) == {'E'}
    for flag, expected in [('true', {'A', 'D'}), ('yes', {'A', 'D'}),
                           ('false', {'B', 'C', 'E', 'F'}), ('no', {'B', 'C', 'E', 'F'})]:
        assert set(ids('--has-images', flag)) == expected
    assert set(ids('--kw', '磁')) == {'A', 'C', 'D', 'F'}
    assert ids('--keyword', '磁场', '--skill', '磁场') == ['B', 'D', 'C', 'A', 'F']
    assert ids('--part', 'a', '--level', 'L5', '--tag', '派生') == ['A']
    assert 'G' in ids('--all-status')
    assert 'G' in ids('--all-status', '--exkw', '线圈')
    assert ids('--pool', '04', '--pool', '05', '--year-min', '2022', '--year-max', '2025',
               '--year', '2024', '--year', '2025', '--region', '广东', '--level', 'L2-L4',
               '--exclude-keyword', '线圈', '--exclude-source', '合格考',
               '--sort', 'level_asc', '--unique-family') == ['A']
    assert ids('--sort', 'year_desc')[0] == 'B'
    assert [r['sources']['latest_year'] for r in query('--sort', 'year_desc')][:4] == [2026, 2025, 2025, 2024]
    assert ids('--sort', 'level_asc') == ['D', 'A', 'C', 'B', 'E', 'F']
    assert ids('--sort', 'level_desc') == ['E', 'F', 'B', 'C', 'A', 'D']
    assert ids('--sort', 'random', '--seed', '42') == ids('--sort', 'random', '--seed', '42')
    assert ids('--sort', 'random', '--seed', '42') != ids('--sort', 'random', '--seed', '43')
    for sort in ('relevance', 'year_desc', 'level_asc', 'level_desc', 'random'):
        opts = ('--sort', sort, '--seed', '42')
        ordered = query(*opts)
        families = {}
        for row in ordered:
            families.setdefault(row['family_id'], row)
        assert query(*opts, '--unique-family') == list(families.values())
        page = query(*opts, '--unique-family', '--offset', '1', '-n', '2', '--with-meta')
        assert page == dict(total=5, offset=1, limit=2, items=list(families.values())[1:3])
    assert query('--offset', '2', '--limit', '2') == full[2:4]
    assert query('--offset', '999', '--with-meta') == dict(total=6, offset=999, limit=20, items=[])
    assert query('--student', '学生', '--unique-family', '--with-meta', '--offset', '1', '-n', '2') == dict(
        total=4, offset=1, limit=2, items=[row for row in full if row['family_id'] != 'f1'][1:3])
    assert set(ids('--student', '学生乙')) == set(ids('--student', '乙同学')) == {'C', 'D', 'E', 'F'}
    assert '共命中 5 题，当前返回 2 题（offset=1）' in run(
        'query_bank', '--unique-family', '--offset', '1', '-n', '2')
    for opts in [('--offset', '-1'), ('--level', 'L4-L2'), ('--level', 'L6'),
                 ('--with-meta',), ('--year-min', '2026', '--year-max', '2025')]:
        run('query_bank', *opts, exit_code=2)


def check_backfill(run, path):
    examples = [
        ('上海市2023年批次/2025年深圳市物理试题.docx', (2025, '广东')),
        (r'2029年江苏省批次\２０２４－２０２５学年佛山市第一学期１月期末.docx', (2025, '广东')),
        ('2024-2025学年佛山市上学期11月物理期中.docx', (2024, '广东')),
        ('2024—2025学年佛山市上学期12月物理期中.docx', (2024, '广东')),
        ('2024-2025学年佛山市第二学期物理期末.docx', (2025, '广东')),
        ('2024-2025学年广州市高二(下)物理期末.docx', (2025, '广东')),
        ('25-26高二下学期惠州市物理考试.docx', (2026, '广东')),
        ('25-26学年上学期东莞市物理考试.docx', (2025, '广东')),
        ('2025-2027学年第一学期物理考试.docx', (None, None)),
        ('25-26惠州市物理考试.docx', (None, '广东')),
        ('2025届广州市高三下学期物理试卷.docx', (None, '广东')),
        ('2024-2025学年广州市高二期末.docx', (None, '广东')),
        ('2025年全国甲卷物理考试.docx', (2025, '全国甲')),
        ('2025年全国乙卷物理考试.docx', (2025, '全国乙')),
        ('2025年物理试题（课标Ⅱ）.docx', (2025, '课标Ⅱ')),
        ('2025年物理试题（新课标I）.docx', (2025, '课标Ⅰ')),
        ('2025年全国卷物理试题.docx', (2025, None)),
        ('2025年多省联考广东省物理试题.docx', (2025, None)),
        ('2025年高考真题和模拟题物理分类汇编.docx', (None, None)),
        ('2026年广东省/manifest.json#2024年广东省', (None, None)),
        ('2026年广东省.zip ! 2023年安徽省物理试卷.docx', (2023, '安徽')),
    ]
    for source, expected in examples:
        assert extract_metadata(source) == expected, source

    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO question_sources VALUES ('E', ?, ?, '1', ?, ?, NULL, ?)", [
            ('04', source, None, None, position) for position, (source, _) in enumerate(examples, 1)
        ] + [
            ('04', '2025年广东试题.docx', 2001, None, 40),
            ('04', '2025年广东试题.docx', None, '原考区', 40 + 1),
            ('08', '2025年广东试题.docx', None, None, 40),
        ])

    def sources():
        with sqlite3.connect(path) as db:
            return db.execute('SELECT * FROM question_sources ORDER BY question_id,pool,source_file,source_position').fetchall()

    before = sources()
    dry = json.loads(run('backfill_sources', '--dry-run'))
    assert dry['samples'] and sources() == before
    counts = dry['pools']['04']
    assert counts == dict(eligible=len(examples)+2, updated=sum(y is not None or r is not None for _, (y, r) in examples)+2,
                          year=sum(y is not None for _, (y, _) in examples)+1,
                          region=sum(r is not None for _, (_, r) in examples)+1)
    assert dry['pools']['08']['updated'] == 0
    applied = json.loads(run('backfill_sources', '--apply'))
    snapshot = applied['snapshot']
    assert applied['pools'] == dry['pools'] and Path(snapshot).is_file()
    after = sources()
    by_pos = {row[-1]: row[4:6] for row in after if row[:2] == ('E', '04')}
    assert by_pos == dict(enumerate([expected for _, expected in examples], 1)) | {40: (2001, '广东'), 41: (2025, '原考区')}
    retry = json.loads(run('backfill_sources', '--apply'))
    assert retry['pools']['04']['updated'] == 0 and retry['snapshot'] is None and sources() == after

    with sqlite3.connect(path) as db:
        db.execute("UPDATE question_sources SET year=2000 WHERE question_id='E' AND pool='04' AND source_position=41")
    conflicted = sources()
    run('backfill_sources', '--rollback', snapshot, exit_code=1)
    assert sources() == conflicted
    with sqlite3.connect(path) as db:
        db.execute("UPDATE question_sources SET year=2025 WHERE question_id='E' AND pool='04' AND source_position=41")
    restored = json.loads(run('backfill_sources', '--rollback', snapshot))
    assert restored['restored'] == counts['updated'] and sources() == before
    assert json.loads(run('backfill_sources', '--rollback', snapshot))['restored'] == 0


def check_shared_query(run, path):
    with sqlite3.connect(path) as db:
        db.execute("UPDATE bank_meta SET value=? WHERE key='active_rubric_version'", (V2,))
        db.execute("UPDATE questions SET question_type='计算' WHERE id='B'")
        db.executemany('''
            INSERT INTO questions(id,family_id,content_hash,topic_code,topic_name,question_type,
                                  stem_text,has_images,has_solution,card_relpath,status)
            SELECT ?, family_id, ?, topic_code, topic_name, question_type,
                      stem_text,has_images,has_solution,card_relpath,status
            FROM questions WHERE id='B'
        ''', [(ident, ident) for ident in 'HIJK'])
        db.execute("INSERT INTO question_parts(question_id,part_id,stem_text) VALUES ('H','a','仅有小问画像')")
        db.executemany('''
            INSERT INTO question_profiles(question_id,part_id,rubric_version,overall_level,review_status,
                facts,key_move,after_hint,skill_tags_json,derived_tags_json,info,insight,integration,
                reasoning_load,math_load,context_role)
            VALUES (?,?,?,?,'draft','条件',?,'检查','[]','[]',1,2,0,2,1,'functional')
        ''', [(ident, '', V2, 'L4', '列式') for ident in 'ABCDEG'] +
             [('H', 'a', V2, 'L4', '列式'), ('I', '', V2, None, '列式'),
              ('J', '', V2, 'L3', '列式'), ('K', '', V2, 'L4', '')])
        db.executemany('''
            INSERT INTO question_concept_scopes(question_id,scope_status,required_topics_json) VALUES (?,?,?)
        ''', [(ident, 'complete', '["P11"]') for ident in 'ABFGHIJK'] +
             [('C', 'complete', '["P12"]'), ('D', 'complete', '["P11","P12"]'),
              ('E', 'partial', '["P11"]')])
        db.execute('''
            INSERT INTO concepts(id,name,dimension,topic_code,aliases_json)
            VALUES ('P11.lorentz_force','洛伦兹力','concept','P11','["洛伦兹力方向"]')
        ''')
        db.executemany('''
            INSERT INTO question_concepts(question_id,concept_id,role,confidence)
            VALUES (?,'P11.lorentz_force','primary','reviewed')
        ''', [('A',), ('B',)])
        # The semantic fallback also checks card paths, which require normal bank IDs.
        fixture_ids = {ident: f'Q{index:024x}' for index, ident in enumerate('ABCDEFGHIJK', 1)}
        labels = {ident: label for label, ident in fixture_ids.items()}
        for table in (
            'questions', 'question_parts', 'question_profiles', 'question_sources', 'student_history',
            'question_concepts', 'question_concept_scopes',
        ):
            field = 'id' if table == 'questions' else 'question_id'
            db.executemany(f'UPDATE {table} SET {field}=? WHERE {field}=?', labels.items())
        db.commit()

        def resolve(**filters):
            return resolve_query_spec(filters, rubric_version=V2, conn=db)

        def select(filters, **options):
            return select_candidates(db, resolve(**filters), **options)

        def ids(result):
            return [labels[row['id']] for row in result['items']]

        def check(spec, *requested):
            return check_selected_questions(db, spec, [fixture_ids.get(label, label) for label in requested])

        raw = dict(allowed_topics=['磁场'], scope_mode='strict', question_types=['计算', '单选'],
                   levels=['L3-L4', 'L4'], term='洛伦兹力方向', role='primary',
                   semantic='磁场中小球', sort='year_desc', limit=1, offset=1)
        spec = json.loads(json.dumps(resolve(**raw)))
        assert spec['levels'] == ['L3', 'L4'] and spec['allowed_topics'] == ['P11']
        assert spec['controlled_term_ids'] == ['P11.lorentz_force'] and spec['scope_mode'] == 'strict'
        page = select_candidates(db, spec, choose_family_representative=False)
        assert ids(page) == ['B'] and page['total'] == 2
        assert select_candidates(db, spec)['items'] == []
        assert ids(select_candidates(db, spec, paginate=False)) == ['A']
        full = select_candidates(db, spec, paginate=False, choose_family_representative=False)
        assert ids(full) == ['A', 'B'] and full['total'] == 2
        cli = json.loads(run('query_bank', '--allowed-topic', '磁场', '--level', 'L3-L4',
                             '--term', '洛伦兹力方向', '--role', 'primary', '--semantic', '磁场中小球',
                             '--sort', 'year_desc', '--json', '--with-meta'))
        assert full['items'] == [dict(row, required_topics=['P11']) for row in cli['items']]
        assert full['scope_summary'] == cli['scope_summary'] and full['semantic_matches'] == cli['semantic_matches']
        assert ids(select(dict(question_types=['计算'], allowed_topics=['P11']))) == ['B']
        assert ids(select(dict(pool='05', year=[2025], region='广东'))) == []
        assert ids(select(dict(pool=['04'], source_kw='合格考', exclude_source=['合格考']))) == ['B']

        strict = resolve(allowed_topics=['P11'], semantic='磁场中小球', limit=1, offset=20)
        summary = select_candidates(db, strict, paginate=False, choose_family_representative=False)
        assert summary['scope_summary'] == dict(eligible=2, out_of_scope=2, unverified=1)
        assert ids(select(dict(allowed_topics=['P11'], scope_mode='best-effort'),
                          paginate=False, choose_family_representative=False)) == ['B', 'A', 'E']
        assert select(dict(allowed_topics=[]))['total'] == 0
        checked = check(strict, 'B', 'A', 'D', 'C', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'missing', 'B')
        assert ids(checked) == ['B', 'A']
        assert [labels.get(ident, ident) for ident in checked['missing']] == [
            'D', 'C', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'missing']
        assert checked['items'][0]['part_id'] == '' and checked['items'][0]['rubric_version'] == V2
        assert checked['items'][0]['scope_status'] == 'complete' and checked['items'][0]['required_topics'] == ['P11']
        assert check(resolve(math_max=0), 'A') == dict(items=[], missing=[fixture_ids['A']])
        assert check(resolve(id=fixture_ids['B']), 'A', 'B')['missing'] == [fixture_ids['A']]
        assert db.execute("SELECT question_id FROM student_history WHERE student='学生'").fetchall() == [
            (fixture_ids['A'],)]
        assert resolve(up_to='相互作用', allowed_topics=['p2', '直线运动'])['allowed_topics'] == ['P1', 'P2']

        for bad, field in [
            ([], 'JSON 对象'), ({'bogus': 1}, 'bogus'), ({'student': '学生'}, 'student'),
            ({'allowed_topics': 'P11'}, 'allowed_topics'), ({'allowed_topics': ['P18']}, 'P18'),
            ({'up_to': 'P2', 'allowed_topics': ['P2']}, '冲突'), ({'scope_mode': None}, 'scope_mode'),
            ({'question_types': [None]}, 'question_types'), ({'question_types': ['判断']}, 'question_types'),
            ({'levels': ['L4-L2']}, 'levels'), ({'type': '单选', 'question_types': ['计算']}, '重复'),
            ({'math_max': True}, 'math_max'), ({'seed': '17'}, 'seed'), ({'limit': 0}, 'limit'),
            ({'year': ['2025']}, 'year'), ({'year_min': 2025, 'year_max': 2024}, 'year-min'),
            ({'sort': 'newest'}, 'sort'), ({'role': 'primary'}, '--role'),
            ({'term': '错误考点'}, '候选'),
        ]:
            try:
                resolve_query_spec(bad, rubric_version=V2, conn=db)
            except ValueError as exc:
                assert field in str(exc), (bad, exc)
            else:
                raise AssertionError(f'accepted invalid spec: {bad!r}')


def check_reviewed_paging(box):
    """Exercise the current card and image checks on compact pages, including the skipped prefix."""
    from contextlib import closing
    from unittest.mock import patch
    from pack_selection_regression import question
    import query_bank
    import question_qa as qa

    with closing(sqlite3.connect(box/'db/compact.sqlite3')) as db:
        db.executescript(SCHEMA)
        db.execute(BANK_META)
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version',?)", (V2,))
        ids = [question(db, box, i, 'same' if i >= 33 else str(i), image=i == 34, year=2000+i)
               for i in range(1, 35)]
        rows = [qa.review_template(db, ident) for ident in ids]
        for row in rows:
            row['reviewer'] = '回归测试'
            for check in row['checks'].values():
                check.update(conditions='ok', answer='ok', solution='ok', evidence='虚构题的条件和答案一致')
        rows[-3]['checks']['common']['answer'] = 'wrong'
        qa.apply_reviews(db, rows)

        def page(*args):
            opts = query_bank.parse_args(['--json', '--unique-family', '--sort', 'year_desc', *args])
            return query_bank.query(db, opts)

        with patch.object(qa, '_material', wraps=qa._material) as read:
            assert page('-n', '1')[1][0]['id'] == ids[-1]
            assert read.call_count == 1
        asset = box/'cards'/ids[-1]/'assets/diagram.png'
        asset.write_bytes(bytes(len(asset.read_bytes())))
        total, full, _ = page('--with-meta', '-n', '40')
        assert total == 32 and [r['id'] for r in full[:2]] == [ids[-2], ids[-4]]
        assert page('-n', '1')[1] == full[:1]
        assert page('-n', '3', '--offset', '1')[1] == full[1:4]
        assert not page('--offset', '32')[1]
        # With only 32 positive scores the two failures force a return to the lower-scored tail.
        scores = {ident: float(i) for i, ident in enumerate(ids, 1) if i > 2}
        with patch('build_semantic_index.semantic_scores', return_value=scores):
            assert page('--semantic', '合力', '--offset', '29', '-n', '3')[1] == full[29:]


def main():
    with TemporaryDirectory(prefix='physics-query-') as temporary:
        box = Path(temporary)
        for folder in ('tools', 'db', 'config'):
            (box/folder).mkdir()
        for tool in ('query_bank', 'backfill_sources', 'init_db', 'profile_rules', 'card_store',
                     'build_concepts', 'build_semantic_index', 'student_identity'):
            shutil.copyfile(ROOT/f'tools/{tool}.py', box/f'tools/{tool}.py')
        for name in ('taxonomy.json', 'concepts.json'):
            shutil.copyfile(ROOT/'config'/name, box/'config'/name)
        path = box/'db/physics_bank.sqlite3'
        seed_bank(path)

        def run(tool, *args, exit_code=0):
            process = subprocess.run([sys.executable, '-B', f'tools/{tool}.py', *args], cwd=box,
                                     capture_output=True, text=True)
            assert process.returncode == exit_code, (args, process.stderr)
            return process.stdout

        check_query(run)
        check_backfill(run, path)
        check_shared_query(run, path)
        check_reviewed_paging(box)
        for invalid in ('', '  ', '不存在的学生'):
            assert not run('query_bank', '--student', invalid, '--json', exit_code=2)
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO student_aliases VALUES ('学生','学生乙')")
        db.close()
        assert not run('query_bank', '--student', '学生', '--json', exit_code=2)
        assert run('query_bank', '--student', '乙同学', '--json')
    print('query CLI, shared pack filters, ordering, paging, JSON and source backfill passed')


if __name__ == '__main__':
    main()
