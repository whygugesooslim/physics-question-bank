"""Exercise same-body scan submissions using an in-memory bank and private cards."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

from _test_setup import ROOT
import card_store
import init_db
import merge_vision_cards as vision
from ready_word import BROKEN_ROOT

FIXTURE = ROOT/'tests/fixtures/vision'
TEMPLATE = json.loads((FIXTURE/'mock_profiles_and_transcripts.jsonl').read_text(encoding='utf-8').splitlines()[0])
PROFILE = dict(TEMPLATE['profile'], rubric_version='4d-v2', overall_level='L2')


def submission(source, answer='B', *, profile=PROFILE, **kwargs):
    return dict(TEMPLATE, source_asset_id=source, answer_paragraphs=[answer], profile=profile, **kwargs)


def record(source):
    return dict(id=source, pool='03', number=1, question_images=[{'path':'question.png'}],
                solution_images=[{'path':'solution.png'}])


def run(db, *rows, repair=False):
    groups = {row['source_asset_id']: [row] for row in rows}
    records = {source: record(source) for source in groups}
    with db:
        result = vision.merge(db, groups, records, set(records), FIXTURE/'scans',
                              expected_version='4d-v2', repair_formulas=repair)
    assert [r['source_asset_id'] for r in result] == list(groups)
    return result


def exercise(db, root):
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(init_db.SCHEMA)
    db.execute(init_db.BANK_META)
    db.execute("INSERT INTO bank_meta VALUES('active_rubric_version','4d-v2')")
    db.commit()

    def snapshot():
        return [tuple(map(tuple, db.execute(f'SELECT * FROM {table} ORDER BY 1,2,3')))
                for table in ('questions', 'question_profiles', 'question_sources')]

    initial = snapshot()
    # Replay the former converter's actual error, independent of the current parser.
    candidate = submission('root', solution_paragraphs=[r'由 $\sqrt[3]{m}$ 得出。'])
    original = vision.omml
    with patch.object(vision, 'omml', side_effect=lambda raw, **kw:
                      BROKEN_ROOT if raw == r'\sqrt[3]{m}' else original(raw, **kw)):
        result, = run(db, candidate)
    assert result['outcome'] == 'needs_review' and any('解析公式待核：根号' in issue for issue in result['issues'])
    assert snapshot() == initial and not list((root/'cards').iterdir())
    for lost in ('m', r'\sqrt{m}'):
        with patch.object(vision, 'omml', side_effect=lambda raw, **kw:
                          original(lost if raw == r'\sqrt[3]{m}' else raw, **kw)):
            bad, = run(db, candidate)
        assert bad['outcome'] == 'needs_review' and snapshot() == initial
    card, *_ = vision.build_card(record('root'), [candidate], init_db.config(), FIXTURE/'scans', '4d-v2')
    assert card['status'] == 'ready' and '<m:deg>' in card['solution'][0]['runs'][1]['xml']

    for row in (submission('pending', stem_paragraphs=['待补']),
                submission('pending', stem_paragraphs=[], figure_crops=[]),
                submission('pending', options=[dict(label='A', paragraphs=['待核']), *TEMPLATE['options'][1:]]),
                submission('pending', parts=[dict(paragraphs=['求加速度。'],
                                                  options=[dict(label='A', paragraphs=['待补'])])]),
                submission('pending', answer='待核'),
                submission('pending', solution_paragraphs=['见原卷评分解答。'])):
        result, = run(db, row)
        assert result['outcome'] == 'needs_review' and any('占位' in issue for issue in result['issues'])
        assert snapshot() == initial and not list((root/'cards').iterdir())
    for row in (submission('part', stem_paragraphs=[], figure_crops=[], parts=[dict(paragraphs=['求 $a$。'])]),
                submission('part', stem_paragraphs=[])):
        card, *_ = vision.build_card(record('part'), [row], init_db.config(), FIXTURE/'scans', '4d-v2')
        assert card['status'] == 'ready', card['issues']
    for first, second in [('B', 'A'), ('A', 'B')]:
        results = run(db, submission('a', first), submission('b', second))
        assert all(r['outcome'] == 'needs_review' and '同题标准答案冲突' in r['issues'] for r in results)
        assert snapshot() == initial and not list((root/'cards').iterdir())
    results = run(db, submission('a', 'A', profile=None), submission('b'))
    assert all(r['outcome'] == 'needs_review' for r in results) and snapshot() == initial
    results = run(db, submission('a', profile=None), submission('b', profile=TEMPLATE['profile']))
    assert all(r['outcome'] == 'needs_review' and 'PROFILE_' in r['issues'][0] for r in results)
    assert snapshot() == initial

    results = run(db, submission('a', profile=None), submission('b'), submission('c'))
    assert [r['outcome'] for r in results] == ['deduplicated', 'ready', 'deduplicated']
    ident, = {r['question_id'] for r in results}
    path = root/'cards'/ident/'card.json'
    before = path.read_bytes()
    issued = snapshot()
    assert list(map(len, issued)) == [1, 1, 3]
    assert run(db, submission('b', profile=None))[0]['outcome'] == 'already_attached'
    assert run(db, submission('pending', profile=None, solution_paragraphs=['待补']))[0]['outcome'] == 'needs_review'
    assert run(db, submission('d', 'A'))[0]['outcome'] == 'needs_review'
    results = run(db, submission('d'), submission('e', 'A'))
    assert all(r['outcome'] == 'needs_review' for r in results)
    assert snapshot() == issued and path.read_bytes() == before

    # A corrected source must not move until its entire new group agrees.
    source = 'legacy'
    broken = submission(source, stem_paragraphs=['旧题公式 $x'])
    old, assets, _, _ = vision.build_card(record(source), [broken], init_db.config(), FIXTURE/'scans', '4d-v2')
    assert old['status'] == 'incomplete' and any('公式待核' in issue for issue in old['issues'])
    with db:
        vision.materialize_family(old, versioned=True, assets=assets, db=db)
        vision.publish(old, assets)
        vision.insert_card(db, old)
        vision.record_source(db, old)
    pending = snapshot()
    assert run(db, submission(source, profile=None), repair=True)[0]['outcome'] == 'needs_review'
    results = run(db, submission(source), submission('conflict', 'A'), repair=True)
    assert all(r['outcome'] == 'needs_review' for r in results) and snapshot() == pending
    assert run(db, submission(source), repair=True)[0]['outcome'] == 'deduplicated'
    assert db.execute('SELECT question_id FROM question_sources WHERE source_file=?',
                      (old['source']['source_file'],)).fetchone()[0] == ident
    assert path.read_bytes() == before and not db.execute('PRAGMA foreign_key_check').fetchall()

    # A punctuation repair must keep the old ID and still check the answer.
    corrected = submission('revised', stem_paragraphs=['坐标为 $P(x,y)$'])
    revised, *_ = vision.build_card(record('revised'), [corrected], init_db.config(), FIXTURE/'scans', '4d-v2')
    with db:
        db.execute("INSERT INTO question_content_aliases VALUES(?,?)", (revised['content_hash'], ident))
    result, = run(db, dict(corrected, profile=None))
    assert result['outcome'] == 'deduplicated' and result['question_id'] == ident
    assert run(db, dict(corrected, answer_paragraphs=['A']))[0]['outcome'] == 'needs_review'
    assert not db.execute("SELECT 1 FROM questions WHERE id=?", (revised['id'],)).fetchone()


if __name__ == '__main__':
    with TemporaryDirectory() as folder, closing(sqlite3.connect(':memory:')) as connection:
        root = Path(folder).resolve()
        (root/'cards').mkdir()
        with patch.object(card_store, 'ROOT', root), patch.object(vision, 'ROOT', root):
            exercise(connection, root)
    print('视觉合并通过同题冲突、出处复用、画像门禁和公式修复检查')
