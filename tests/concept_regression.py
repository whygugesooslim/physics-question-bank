"""Verify controlled vocabulary, rule reconciliation and curriculum gates."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))

from build_concepts import read_vocab, sync_vocab
from init_db import BANK_META, CONCEPT_SCHEMA, SCHEMA, ensure_concept_tables


LORENTZ = 'P11.lorentz_force'
AMPERE = 'P11.ampere_force'
LENZ = 'P12.lenz_law'
SELECTOR = 'M.velocity_selector'
CYCLOTRON = 'M.cyclotron'
FORCE = 'T.force_diagram'
COMPONENTS = 'T.orthogonal_components'


def seed(path):
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA.removesuffix(CONCEPT_SCHEMA))
        db.execute(BANK_META)
        db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version','4d-v1')")
        topics = {'A':'P11', 'B':'P11', 'C':'P17', 'D':'P17', 'E':'P17', 'F':'P11',
                  'G':'P17', 'H':'P11', 'I':'P3', 'J':'P17', 'K':'P11', 'L':'P11'}
        db.executemany("""
            INSERT INTO questions(id,family_id,content_hash,topic_code,topic_name,question_type,
                                  stem_text,has_images,has_solution,card_relpath,status)
            VALUES (?,?,?,?,?,'单选','测验题干',0,0,'card.json','ready')
        """, [(ident, 'AB' if ident in 'AB' else ident, ident, code, code) for ident, code in topics.items()])
        db.executemany("INSERT INTO question_sources VALUES (?, '04', '广东试卷.docx','1',?,'广东',NULL,1)",
                       [('A', 2024), ('B', 2025)])
        tags = {
            'A': ['洛伦兹力判向', '安培力', '速度选择', '回旋加速', '受力图', '正交分解'],
            'B': ['洛伦兹力', '楞次定律', '速度选择器', '分轴列式'],
            'C': ['纸带测速', '逐差法'],
            'D': ['精密量具'],
            'E': ['纸带处理', '楞次定律'],
            'F': ['洛伦兹力方向'],
            'I': ['牛顿第二定律与静摩擦临界', '非弹性碰撞模型'],
            'K': ['安培力', '洛伦兹力不做功', '专用未归并词'],
        }
        db.executemany("""
            INSERT INTO question_profiles(question_id,rubric_version,info,insight,integration,
                reasoning_load,math_load,context_role,facts,key_move,after_hint,skill_tags_json,
                derived_tags_json,overall_level,review_status)
            VALUES (?,'4d-v1',1,2,1,1,1,'functional','','','',?,'["回归派生"]','L3','draft')
        """, [(ident, json.dumps(tags.get(ident, []), ensure_ascii=False)) for ident in topics])


def seed_review(path):
    with sqlite3.connect(path) as db:
        db.executemany("""
            INSERT INTO question_concepts(question_id,concept_id,role,confidence,evidence) VALUES (?,?,?,?,?)
        """, [
            ('A', LORENTZ, 'primary', 'reviewed', '人工核准'),
            ('A', SELECTOR, 'secondary', 'consensus', '保留共识结果'),
            ('F', LORENTZ, 'secondary', 'reviewed', '人工副考点'),
            ('H', LENZ, 'prereq', 'reviewed', ''),
            ('L', FORCE, 'prereq', 'reviewed', ''),
            ('I', CYCLOTRON, 'secondary', 'reviewed', '模型默认板块不决定进度'),
            ('K', AMPERE, 'primary', 'rule', '此前误归并'),
        ])
        db.execute('INSERT INTO question_concept_rejections(question_id,concept_id) VALUES (?,?)', ('K', AMPERE))
        db.executemany("""
            INSERT INTO question_concept_scopes(question_id,scope_status,required_topics_json) VALUES (?,?,?)
        """, [('A', 'complete', '["P11"]'), ('B', 'complete', '[]'), ('C', 'complete', '["P1"]'),
              ('D', 'complete', '[]'), ('E', 'complete', '["P1","P12"]'), ('F', 'partial', '[]'),
              ('I', 'complete', '[]'), ('J', 'complete', '["P4"]')])


def stored(path):
    with sqlite3.connect(path) as db:
        return [db.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall() for table, order in (
            ('question_concepts', 'question_id,concept_id'), ('question_concept_scopes', 'question_id'),
            ('question_concept_rejections', 'question_id,concept_id'))]


def test_queries(run, path):
    def query(*args):
        return json.loads(run('query_bank', *args, '--json'))

    def ids(*args):
        return {row['id'] for row in query(*args)}

    assert ids('--concept', '洛伦兹力方向') == {'A', 'B', 'K'}
    assert ids('--concept', LORENTZ, '--role', 'secondary') == {'F'}
    assert ids('--concept', LORENTZ, '--role', 'any') == {'A', 'B', 'F', 'K'}
    assert ids('--concept', LENZ, '--role', 'prereq') == {'H'}
    assert ids('--model', '速度选择') == {'B'}
    assert ids('--model', SELECTOR, '--role', 'primary') == {'B'}
    assert ids('--method', '受力图') == {'A'}
    assert ids('--method', FORCE, '--role', 'prereq') == {'L'}
    assert ids('--concept', LORENTZ, '--concept', AMPERE,
               '--model', SELECTOR, '--model', CYCLOTRON,
               '--method', FORCE, '--method', COMPONENTS) == {'A'}
    assert ids('--concept', ' Ｐ１１．ｌｏｒｅｎｔｚ＿ｆｏｒｃｅ ', '--model', SELECTOR) == {'A', 'B'}
    assert ids('--concept', LORENTZ, '--model', SELECTOR, '--role', 'primary') == {'B'}
    assert ids('--term', LORENTZ, '--term', LENZ) == {'B'}
    assert ids('--concept', LENZ, '--term', SELECTOR) == {'B'}
    assert ids('--term', LENZ, '--term', SELECTOR, '--role', 'primary') == set()
    assert ids('--term', LENZ, '--role', 'any') == {'B', 'E', 'H'}
    assert ids('--term', LENZ) == set()
    assert ids('--method', '洛伦兹力') == {'A', 'B', 'K'}
    captured = run('query_bank', '--concept', '速度选择器', '--json', capture=True)
    assert {row['id'] for row in json.loads(captured.stdout)} == {'B'}
    assert '--model 速度选择器' in captured.stderr and len(captured.stderr.splitlines()) == 1
    assert ids('--skill', '洛伦兹', '--tag', '回归派生') == {'A', 'B', 'F', 'K'}
    assert ids('--up-to', '磁场') == {'A', 'C', 'I', 'J'}
    assert ids('--up-to', 'P11', '--scope-mode', 'best-effort') == {'A', 'C', 'F', 'I', 'J', 'K', 'L'}
    assert ids('--up-to', 'P3') == {'C', 'I'}
    assert ids('--up-to', 'P3', '--term', CYCLOTRON, '--role', 'any') == {'I'}
    assert ids('--allowed-topic', 'P1') == {'C'}
    assert ids('--allowed-topic', 'P17') == {'D'}
    assert ids('--allowed-topic', 'P11', '--allowed-topic', '直线运动') == {'A', 'C'}
    assert ids('--up-to', 'P11', '--unique-family', '--sort', 'year_desc') == {'A', 'C', 'I', 'J'}
    assert query('--unique-family', '--sort', 'year_desc')[0]['id'] == 'B'
    strict = query('--up-to', 'P11', '--with-meta', '--offset', '99')
    assert strict['items'] == [] and strict['total'] == 4
    assert strict['scope_summary'] == dict(eligible=4, out_of_scope=5, unverified=3)
    relaxed = query('--up-to', 'P11', '--with-meta', '--scope-mode', 'best-effort')
    assert relaxed['scope_summary'] == dict(eligible=7, out_of_scope=5, unverified=3)
    assert query('--with-meta')['total'] == 12
    page = query('--id', 'A')
    assert isinstance(page, list) and page[0]['scope_status'] == 'complete'
    assert page[0]['sources']['latest_year'] == 2024
    assert {k for item in page[0]['concepts'] for k in item} == {'id', 'name', 'dimension', 'role', 'confidence'}
    assert '候选' in run('query_bank', '--concept', '洛伦磁力', code=2)
    for args in [('--role', 'primary'), ('--up-to', '未知'), ('--up-to', 'P1', '--allowed-topic', 'P1')]:
        run('query_bank', *args, code=2)

    with sqlite3.connect(path) as db:
        db.execute("UPDATE concepts SET aliases_json='[\"洛伦兹力\"]' WHERE id=?", (AMPERE,))
    assert '有歧义' in run('query_bank', '--concept', '洛伦兹力', code=2)
    run('build_concepts', '--sync-vocab')


def test_vocab_migration(path, vocab):
    old = 'T.work_energy'
    new = vocab['replaced_by'][old]
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(SCHEMA.replace("'rule','llm','consensus','reviewed'", "'rule','llm','reviewed'"))
        db.execute("INSERT INTO questions (id,family_id,content_hash,topic_code,topic_name,question_type,"
                   "stem_text,has_images,has_solution,card_relpath,solution_source,status,created_at) "
                   "VALUES ('Q','F','H','P6','功和能','单选','',0,0,'card.json',"
                   "'missing','ready',CURRENT_TIMESTAMP)")
        db.executemany('INSERT INTO concepts(id,name,dimension,aliases_json) VALUES (?,?,?,?)',
                       [(old, '动能定理法', 'method', '[]'), (new, '动能定理', 'concept', '[]')])
        db.executemany('INSERT INTO question_concepts VALUES (?,?,?,?,?,?)', [
            ('Q', old, 'primary', 'whole', 'rule', '规则证据'),
            ('Q', new, 'secondary', 'whole', 'reviewed', '人工证据'),
        ])
        db.executemany('INSERT INTO question_concept_rejections VALUES (?,?,?,?)', [
            ('Q', old, '旧词否决', '2025-01-01'), ('Q', new, '新词否决', '2025-01-02'),
        ])
        ensure_concept_tables(db)
        ensure_concept_tables(db)
        assert "'consensus'" in db.execute(
            "SELECT sql FROM sqlite_schema WHERE name='question_concepts'").fetchone()[0]
        assert len(list(db.execute('PRAGMA index_list(question_concepts)'))) == 3
        db.execute("UPDATE question_concepts SET confidence='consensus' WHERE concept_id=?", (old,))
        assert sync_vocab(db, vocab) == 1 and sync_vocab(db, vocab) == 0
        assert [tuple(row) for row in db.execute('SELECT * FROM question_concepts')] == [
            ('Q', new, 'primary', 'whole', 'reviewed', '人工证据')]
        assert [tuple(row) for row in db.execute('SELECT * FROM question_concept_rejections')] == [
            ('Q', new, '新词否决\n旧词否决', '2025-01-02')]
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def main():
    vocab, lookup = read_vocab()
    assert 200 <= len(vocab['items']) <= 250 and len(lookup) > len(vocab['items'])
    with TemporaryDirectory(prefix='physics-concepts-') as temp:
        root = Path(temp).resolve()
        for folder in ('tools', 'db', 'config'):
            (root/folder).mkdir()
        for tool in ('init_db', 'profile_rules', 'card_store', 'build_concepts', 'query_bank'):
            shutil.copyfile(ROOT/f'tools/{tool}.py', root/f'tools/{tool}.py')
        for name in ('taxonomy.json', 'concepts.json'):
            shutil.copyfile(ROOT/'config'/name, root/'config'/name)
        path = root/'db/physics_bank.sqlite3'
        test_vocab_migration(root/'db/legacy.sqlite3', vocab)
        seed(path)

        def execute(*args, code=0, capture=False):
            process = subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True)
            assert process.returncode == code, (args, process.stderr)
            if capture:
                return process
            return process.stdout if code == 0 else process.stderr

        def run(tool, *args, code=0, capture=False):
            return execute(f'tools/{tool}.py', *args, code=code, capture=capture)

        legacy = json.loads(run('query_bank', '--id', 'A', '--json'))
        assert legacy[0]['scope_status'] == 'unverified' and legacy[0]['concepts'] == []
        before = path.read_bytes()
        dry = json.loads(run('build_concepts', '--dry-run'))
        assert path.read_bytes() == before and dry['ready'] == 12 and dry['covered'] == 8
        execute('-c', """
import sys
sys.path.insert(0, 'tools')
from init_db import ensure_concept_tables, connect
with connect() as db:
    db.execute('BEGIN')
    ensure_concept_tables(db)
    ensure_concept_tables(db)
    assert len(list(db.execute('PRAGMA index_list(question_concepts)'))) == 3
    db.rollback()
    assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='concepts'").fetchone()
""")
        config_path = root/'config/concepts.json'
        original = config_path.read_text(encoding='utf-8')
        invalid = json.loads(original)
        next(x for x in invalid['items'] if x['id'] == SELECTOR)['aliases'].append('洛 伦兹力')
        config_path.write_text(json.dumps(invalid, ensure_ascii=False), encoding='utf-8')
        assert '名称冲突' in run('build_concepts', '--sync-vocab', code=1)
        config_path.write_text(original, encoding='utf-8')
        assert run('build_concepts', '--sync-vocab') == run('build_concepts', '--sync-vocab')
        seed_review(path)
        old = stored(path)
        dry = json.loads(run('build_concepts', '--dry-run'))
        assert stored(path) == old and dry['unmatched_skill_tags']
        applied = json.loads(run('build_concepts', '--apply'))
        snap = applied['snapshot']
        assert Path(snap).parent == root/'shards/_snapshots' and applied['changes'] == dry['changes']
        test_queries(run, path)
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT role,confidence,evidence FROM question_concepts WHERE question_id='A' AND concept_id=?",
                              (SELECTOR,)).fetchone() == ('secondary', 'consensus', '保留共识结果')
            assert not db.execute("SELECT 1 FROM question_concepts WHERE question_id='K' AND concept_id=?", (AMPERE,)).fetchone()
            assert not db.execute("SELECT 1 FROM question_concepts WHERE question_id='I' AND concept_id='P7.elastic_collision'").fetchone()
            assert db.execute("SELECT required_topics_json FROM question_concept_scopes WHERE question_id='K'").fetchone() == ('["P11"]',)
        after = stored(path)
        retry = json.loads(run('build_concepts', '--apply'))
        assert retry['snapshot'] is None and not any(retry['changes'].values()) and stored(path) == after
        # An operator's later decision prevents restoration of the formerly rejected edge.
        assert '人工否决' in run('build_concepts', '--rollback', snap, code=1)
        assert stored(path) == after
        with sqlite3.connect(path) as db:
            db.execute("DELETE FROM question_concept_rejections WHERE question_id='K' AND concept_id=?", (AMPERE,))
        restored = json.loads(run('build_concepts', '--rollback', snap))
        assert restored['restored'] == applied['changes']
        assert stored(path)[:2] == old[:2]
        assert not any(json.loads(run('build_concepts', '--rollback', snap))['restored'].values())
    print('controlled vocabulary, migration, reconciliation, rollback and scope gates passed')


if __name__ == '__main__':
    main()
