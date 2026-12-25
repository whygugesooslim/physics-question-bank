"""Verify family-v2 fingerprints and offline maintenance on temporary local banks."""
from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image, PngImagePlugin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))

import card_store
import ingest_docx
import init_db
import prepare_concept_waves
import rebuild_families as rebuild
from profile_rules import PROFILE_COLUMNS, V1, V2


def p(*runs):
    return {'kind': 'paragraph', 'runs': [
        {'kind': 'text', 'value': run} if isinstance(run, str) else run for run in runs]}


def question(stem='下列说法正确的是', choices=('甲', '乙', '丙', '丁')):
    return dict(
        stem=[p(stem)], options=[dict(label=label, blocks=[p(value)])
                                 for label, value in zip('ABCD', choices, strict=True)],
        parts=[], answer=[p('A')], solution=[p('根据题设判断')], solution_source='official',
        question_type='单选', topic_code='P1', topic_name='运动的描述', status='ready', issues=[],
        source=dict(pool='05', source_file='原卷.docx', year=2025))


def image(folder, name, color, *, note='', size=(2, 2), mode='RGB'):
    raw = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    if note:
        metadata.add_text('Comment', note)
    Image.new(mode, size, color=color).save(raw, format='PNG', pnginfo=metadata)
    relative = f'assets/{name}.png'
    path = folder / relative
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(raw.getvalue())
    return dict(kind='image', path=relative, sha256=sha256(raw.getvalue()).hexdigest(),
                width_emu=9525, height_emu=9525)


def formula(structure):
    namespace = 'http://schemas.openxmlformats.org/officeDocument/2006/math'
    return dict(kind='omml', xml=f'<m:oMath xmlns:m="{namespace}">{structure}</m:oMath>')


def fingerprint_cases(folder):
    identity = ingest_docx.family_identity
    baseline = question()
    variants = [
        question(choices=('甲', '乙', '丙', '戊')),
        question(choices=('乙', '甲', '丙', '丁')),
        question('下列说法错误的是'),
        question('下列说法一定正确的是'),
    ]
    for variant in variants:
        assert identity(baseline) != identity(variant)

    for first, second in [('v=+1m/s', 'v=-1m/s'), ('s=1.0m', 's=10m'),
                          ('v=1m/s', 'v=1cm/s'), ('v>1m/s', 'v<1m/s'),
                          ('方向向左', '方向向右'), ('可能正确', '一定正确')]:
        assert identity(question(first)) != identity(question(second)), (first, second)

    formatted = question()
    formatted.update(stem=[p({'kind': 'text', 'value': ' 12． 下列 说法', 'style': {'bold': True}}),
                           p('正确的是')], source={'source_file': '另一卷.docx', 'year': 2026})
    assert identity(baseline) == identity(formatted)

    first = deepcopy(baseline)
    second = deepcopy(baseline)
    same = deepcopy(baseline)
    first['options'][0]['blocks'] = [p(image(folder, 'one', 'black'))]
    second['options'][0]['blocks'] = [p(image(folder, 'two', 'white'))]
    same['options'][0]['blocks'] = [p(image(folder, 'renamed', 'black'))]
    assert identity(first, asset_root=folder) == identity(same, asset_root=folder)
    assert identity(first, asset_root=folder) != identity(second, asset_root=folder)
    same['options'][0]['blocks'] = [p(image(folder, 'repacked', 'black', note='different encoding'))]
    assert identity(first) != identity(same)  # No raw assets: retain byte identity.
    raw = (folder / 'assets/repacked.png').read_bytes()
    assert identity(first, asset_root=folder) == identity(same, assets={'repacked.png': raw})
    expect_error(ValueError, '素材校验失败', lambda: identity(same, assets={'repacked.png': raw + b'!'}))
    same['options'][0]['blocks'] = [p(image(folder, 'narrow', 'black', size=(1, 4)))]
    assert identity(first, asset_root=folder) != identity(same, asset_root=folder)
    same['options'][0]['blocks'] = [p(image(folder, 'transparent', (0, 0, 0, 0), mode='RGBA'))]
    assert identity(first, asset_root=folder) != identity(same, asset_root=folder)
    # A matching preview must not erase different underlying vector sources.
    one = first['options'][0]['blocks'][0]['runs'][0]
    same = deepcopy(first)
    other = same['options'][0]['blocks'][0]['runs'][0]
    for run, data in ((one, b'vector 1'), (other, b'vector 2')):
        relpath = f'assets/{data[-1]}.wmf'
        (folder / relpath).write_bytes(data)
        run['original_assets'] = [dict(path=relpath, sha256=sha256(data).hexdigest())]
    assert identity(first, asset_root=folder) != identity(same, asset_root=folder)

    t = '<m:r><m:t>x</m:t></m:r>'
    n = '<m:r><m:t>2</m:t></m:r>'
    sub = formula(f'<m:sSub><m:e>{t}</m:e><m:sub>{n}</m:sub></m:sSub>')
    sup = formula(f'<m:sSup><m:e>{t}</m:e><m:sup>{n}</m:sup></m:sSup>')
    first['options'][0]['blocks'] = [p(sub)]
    second['options'][0]['blocks'] = [p(sup)]
    assert identity(first) != identity(second)
    assert identity(question('高度为h')) != identity(question('高度为ℎ'))


@contextmanager
def bank(folder, *, legacy=False):
    db_path = folder / 'db' / 'physics_bank.sqlite3'
    db_path.parent.mkdir(parents=True)
    with (patch.object(init_db, 'DB', db_path), patch.object(init_db, 'ROOT', folder),
          patch.object(card_store, 'ROOT', folder), patch.object(prepare_concept_waves, 'ROOT', folder)):
        with closing(init_db.connect()) as db, db:
            db.executescript(init_db.SCHEMA)
            if legacy:
                db.execute('DROP TABLE family_overrides')
                db.execute('ALTER TABLE questions DROP COLUMN family_algo_version')
            else:
                init_db.ensure_family_schema(db)
                init_db.ensure_family_schema(db)
            db.execute(init_db.BANK_META)
            db.execute("INSERT INTO bank_meta VALUES ('active_rubric_version',?)", (V2,))
        yield db_path


def add_card(db, number, family, card, *, revision=False, db_family=None):
    ident = f'Q{number:024x}'
    card = dict(card, id=ident, family_id=family, content_hash=f'{number:064x}')
    base = f'cards/{ident}'
    relpath = f'{base}/revisions/current/card.json' if revision else f'{base}/card.json'
    path = init_db.ROOT / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    card_store.atomic_json(path, card)
    db.execute("""INSERT INTO questions
        (id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,
         has_images,has_solution,card_relpath,solution_source,status)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ident, db_family or family, card['content_hash'], card['topic_code'], card['topic_name'], '单选',
         '题干', int(any(r['kind'] == 'image' for r in ingest_docx.all_runs(card['stem']))),
         1, relpath, 'official', 'ready'))
    return ident, path


def frozen(db):
    schema = {
        'questions': 'id,content_hash,card_relpath,topic_code,topic_name,status,question_type,stem_text,'
                     'has_images,has_solution,solution_source,created_at',
        **dict.fromkeys(('bank_meta', 'question_parts', 'question_profiles', 'question_sources',
                         'students', 'student_history', 'student_results'), '*'),
    }
    return {table: sorted(tuple(row) for row in db.execute(f'SELECT {columns} FROM {table}'))
            for table, columns in schema.items()}


def expect_error(kind, message, call):
    try:
        call()
    except kind as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f'Expected {kind.__name__}: {message}')


def cli(*args):
    with patch('sys.stdout', new_callable=StringIO):
        assert rebuild.main(list(map(str, args))) == 0


def legacy_recovery(folder):
    with bank(folder, legacy=True) as db_path:
        with closing(init_db.connect()) as db, db:
            ident, path = add_card(db, 1, 'legacy-family', question(), revision=True)
        original_db, original_card = db_path.read_bytes(), path.read_bytes()
        run = folder / 'run'
        cli('--dry-run', '--out', run)
        assert db_path.read_bytes() == original_db and path.read_bytes() == original_card
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            expect_error(SystemExit, '1', lambda: cli('--resume', run))
        assert '当前进度 planned，resume 要求 applying' in stderr.getvalue()
        assert db_path.read_bytes() == original_db and path.read_bytes() == original_card
        write_mapping = rebuild.write_mapping

        def fail_before_commit(db, changes, target):
            write_mapping(db, changes, target)
            raise RuntimeError('before commit')

        with patch.object(rebuild, 'write_mapping', fail_before_commit):
            expect_error(RuntimeError, 'before commit', lambda: rebuild.maintain(run, 'apply'))
        with closing(init_db.connect(readonly=True)) as db:
            assert 'family_algo_version' not in {r[1] for r in db.execute('PRAGMA table_info(questions)')}
            assert not rebuild.table_exists(db, 'family_overrides')
        assert path.read_bytes() == original_card
        cli('--resume', run)
        with closing(init_db.connect(readonly=True)) as db:
            current = rebuild.indexed_cards(db)[ident]
            assert current['family_algo_version'] == ingest_docx.FAMILY_V2
            assert current['family_id'] == card_store.read_card(ident, current['card_relpath'])['family_id']
            assert path.read_bytes() == original_card
        cli('--rollback', run)
        assert path.read_bytes() == original_card
        with closing(init_db.connect(readonly=True)) as db:
            assert rebuild.indexed_cards(db)[ident]['family_algo_version'] == 'legacy'


def pixel_maintenance_cases(folder):
    with bank(folder) as db_path:
        def variant(number, stem):
            card = question(stem)
            root = folder / f'cards/Q{number:024x}'
            card['stem'].append(p(image(root, 'figure', 'black', note=str(number))))
            card['family_algo_version'] = ingest_docx.FAMILY_V2
            return card, root

        paths, originals = [], {}
        with closing(init_db.connect()) as db, db:
            for number, stem in enumerate(('图中物体速度', '图中物体速度', '图中物体受力', '图中物体速度'), 1):
                card, root = variant(number, stem)
                old = ingest_docx.family_identity(card) if number != 4 else 'reviewed-family'
                ident, path = add_card(db, number, old, card)
                db.execute("UPDATE questions SET family_algo_version='family-v2' WHERE id=?", (ident,))
                paths.append(path)
                originals[ident] = old
                if number == 4:
                    db.execute("INSERT INTO family_overrides VALUES (?,?,?,?,?,?)",
                               (ident, old, '人工分族', 'reviewed', '2026-12-01', 'old'))
                if number == 1:
                    assert ingest_docx.family_identity(card, asset_root=root, db=db) == old
        first, second, single, reviewed = originals
        assert originals[first] != originals[second]
        contents = [path.read_bytes() for path in paths]
        before = db_path.read_bytes()
        run = folder / 'pixel-run'
        plan = rebuild.dry_run(run)
        assert plan['report']['family_ids_changed'] == 1 and len(plan['report']['merges']) == 1
        assert plan['report']['pixel_alias_changes'] == 2
        assert db_path.read_bytes() == before and contents == [path.read_bytes() for path in paths]
        cli('--apply', '--plan', run / 'plan.json')
        with closing(init_db.connect(readonly=True)) as db:
            rows = rebuild.indexed_cards(db)
            common = min(originals[first], originals[second])
            assert rows[first]['family_id'] == rows[second]['family_id'] == common
            assert rows[single]['family_id'] == originals[single]
            assert rows[reviewed]['family_id'] == originals[reviewed]
            assert rows[reviewed]['override']['decided_by'] == 'reviewed'
            assert contents[2:] == [path.read_bytes() for path in paths[2:]]
            again = rebuild.make_plan(db, 'same-inputs')
            assert not again['pixel_aliases'] and not rebuild.changes_in(again)
            for number, stem, expected in ((5, '图中物体速度', common), (6, '图中物体受力', originals[single])):
                new, root = variant(number, stem)
                assets = {'figure.png': (root / 'assets/figure.png').read_bytes()}
                ingest_docx.materialize_family(new, versioned=True, assets=assets, db=db)
                assert new['family_id'] == expected == ingest_docx.family_identity(new, asset_root=root, db=db)
            assert len(rebuild.pixel_aliases(db)) == 2
        key, mapping = next(iter(plan['pixel_aliases'].items()))
        with closing(init_db.connect()) as db, db:
            db.execute("UPDATE family_pixel_aliases SET family_id='other' WHERE fingerprint=?", (key,))
        expect_error(ValueError, key, lambda: rebuild.maintain(run, 'rollback'))
        with closing(init_db.connect()) as db, db:
            db.execute("UPDATE family_pixel_aliases SET family_id=? WHERE fingerprint=?", (mapping['new'], key))
        cli('--rollback', run)
        with closing(init_db.connect(readonly=True)) as db:
            assert not rebuild.pixel_aliases(db)
            assert {ident: row['family_id'] for ident, row in rebuild.indexed_cards(db).items()} == originals
            restored = json.loads(paths[0].read_bytes())
            assert ingest_docx.family_identity(restored, asset_root=paths[0].parent, db=db) == originals[first]
        assert contents == [path.read_bytes() for path in paths]


def immutable_revision_cases(folder):
    with bank(folder):
        with closing(init_db.connect()) as db, db:
            ident, path = add_card(db, 1, 'old', question())
            original = json.loads(path.read_bytes())
            pointer = card_store.install_revision(original)
            prior = (folder / pointer).read_bytes()
            db.execute('UPDATE questions SET card_relpath=? WHERE id=?', (pointer, ident))
            old_hash = rebuild.concept_task(db, ident, 'concepts-v2')['input_hash']
            db.execute("""INSERT INTO question_concept_scopes(question_id,scope_status,input_hash,vocab_version)
                          VALUES (?,'complete','stale','concepts-v2')""", (ident,))
            pending = rebuild.make_plan(db, 'stale')
            assert not rebuild.changes_in(pending) and ident in pending['report']['unresolved']
            db.execute('UPDATE question_concept_scopes SET input_hash=?', (old_hash,))
        run = folder / 'revision'
        plan = rebuild.dry_run(run)
        entry, = rebuild.changes_in(plan)
        target = folder / entry['new_db']['card_relpath']
        assert not target.exists() and target.parent.name == entry['new_card_sha256']
        assert entry['scope_hashes']['old']['input_hash'] == old_hash
        cli('--apply', '--plan', run / 'plan.json')
        installed = target.read_bytes()
        assert (folder / pointer).read_bytes() == prior
        assert rebuild.digest(json.loads(installed)) == target.parent.name
        with closing(init_db.connect()) as db, db:
            assert rebuild.indexed_cards(db)[ident]['card_relpath'] == entry['new_db']['card_relpath']
            latest = rebuild.concept_task(db, ident, 'concepts-v2')['input_hash']
            assert latest != old_hash and rebuild.scope_hash(db, ident)['input_hash'] == latest
            db.execute("UPDATE question_concept_scopes SET input_hash='external'")
        expect_error(ValueError, ident, lambda: rebuild.maintain(run, 'rollback'))
        with closing(init_db.connect()) as db, db:
            db.execute('UPDATE question_concept_scopes SET input_hash=?', (latest,))
        cli('--rollback', run)
        with closing(init_db.connect(readonly=True)) as db:
            assert rebuild.indexed_cards(db)[ident]['card_relpath'] == pointer
            assert rebuild.scope_hash(db, ident)['input_hash'] == old_hash
        assert (folder / pointer).read_bytes() == prior and target.read_bytes() == installed


def pre_pixel_snapshot_case(folder):
    # Reproduce an earlier run interrupted after the DB commit, before in-place replacement.
    with bank(folder):
        run = folder / 'old-run'
        run.mkdir()
        with closing(init_db.connect()) as db, db:
            ident, path = add_card(db, 1, 'old', question(), revision=True)
            original = path.read_bytes()
            plan = rebuild.make_plan(db, 'pre-pixel')
            plan.pop('pixel_aliases')
            entry, = rebuild.changes_in(plan)
            entry.pop('scope_hashes')
            entry['new_db']['card_relpath'] = entry['old_db']['card_relpath']
            rebuild.write_mapping(db, [entry], 'new')
        card_store.atomic_json(run / 'plan.json', plan)
        rebuild.write_progress(run, rebuild.digest(plan), 'applying', 1)
        cli('--resume', run)
        assert json.loads(path.read_bytes())['family_id'] == entry['new_db']['family_id']
        cli('--rollback', run)
        with closing(init_db.connect(readonly=True)) as db:
            assert rebuild.indexed_cards(db)[ident] == entry['old_db']
        assert path.read_bytes() == original


def retain_v2_cases(folder):
    with bank(folder), closing(init_db.connect()) as db, db:
        # An existing v2 pairing may be intentional even if the two active bodies diverged.
        original = question()
        reordered = question(choices=('乙', '甲', '丙', '丁'))
        kept = question('修订后题面')
        a, _ = add_card(db, 1, 'paired', original)
        b, _ = add_card(db, 2, 'paired', reordered)
        c, _ = add_card(db, 3, 'other', original)
        d, _ = add_card(db, 4, 'v2-before-revision', kept)
        for ident, row in rebuild.indexed_cards(db).items():
            path, card = rebuild.read_indexed_card(row)
            card_store.atomic_json(path, dict(card, family_algo_version=ingest_docx.FAMILY_V2))
        db.execute("UPDATE questions SET family_algo_version='family-v2'")
        plan = rebuild.make_plan(db, 'prior-groups')
        assert not rebuild.changes_in(plan)
        assert set(plan['report']['retained_v2_conflicts']) == {'paired'}
        assert set(plan['report']['unresolved']) == {a, b, c}
        assert plan['pixel_aliases'] == {
            ingest_docx.family_identity(kept): dict(old=None, new='v2-before-revision')}
        assert rebuild.indexed_cards(db)[d]['family_id'] == 'v2-before-revision'


def maintenance_cases(folder):
    with bank(folder) as db_path:
        with closing(init_db.connect()) as db, db:
            a, a_path = add_card(db, 1, 'legacy-shared', question())
            b, b_path = add_card(db, 2, 'legacy-shared',
                                 question(choices=('甲', '乙', '丙', '戊')))
            c, c_path = add_card(db, 3, 'legacy-other', question('下列 说法正确的是'))
            d, d_path = add_card(db, 4, 'legacy-shared', question(choices=('甲', '乙', '丙', '己')))
            bad, bad_path = add_card(db, 5, 'wrong-card-family', question(), db_family='db-family')
            visual = question('读图判断')
            visual['stem'].append(p(image(folder / f'cards/Q{6:024x}', 'key', 'black')))
            fig, fig_path = add_card(db, 6, 'legacy-image', visual)
            incomplete = deepcopy(visual)
            incomplete['stem'][1]['runs'][0]['path'] = 'assets/absent.png'
            missing, missing_path = add_card(db, 7, 'legacy-missing-image', incomplete)
            misplaced, misplaced_path = add_card(db, 8, 'legacy-path', question())
            revisions = misplaced_path.parent / 'revisions'
            revisions.mkdir()
            redirected = revisions / '..' / 'card.json'
            db.execute('UPDATE questions SET card_relpath=? WHERE id=?',
                       (redirected.relative_to(folder).as_posix(), misplaced))
            db.executemany('INSERT INTO family_overrides VALUES (?,?,?,?,?,?)', (
                (d, 'legacy-shared', '人工核定', 'reviewed', '2026-12-01', 'prior-reviewed'),
                (b, 'legacy-shared', '旧自动覆盖', 'llm', '2026-12-01', 'prior-auto'),
            ))
            # Populate both profile versions and student facts via their normal tables.
            for version, level in ((V1, 'L2'), (V2, 'L3')):
                db.execute(f"INSERT INTO question_profiles ({','.join(PROFILE_COLUMNS)}) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (a, '', version, 1, 1, 1, 2, 1, 'none', '条件', '破题', '追问',
                            '[]', '[]', level, 'reviewed'))
            db.execute("INSERT INTO students (student,updated_at) VALUES ('学生','2026-12-01')")
            db.execute("INSERT INTO student_history (student,question_id,pack_number,theme) "
                       "VALUES ('学生',?,'01','运动')", (a,))
            db.execute("INSERT INTO student_results (student,paper_number,question_id,score,max_score,status,recorded_at) "
                       "VALUES ('学生','01',?,2,5,'partial','2026-12-01')", (b,))
            old_rows, old_frozen = rebuild.indexed_cards(db), frozen(db)
        paths = (a_path, b_path, c_path, d_path, bad_path, fig_path, missing_path, misplaced_path)
        snapshots = {path: path.read_bytes() for path in paths}
        original_db = db_path.read_bytes()
        run = folder / 'run'
        expect_error(ValueError, '题卡或主库目录', lambda: rebuild.dry_run(folder / 'cards' / 'run'))
        cli('--dry-run', '--out', run)
        report = json.loads((run / 'plan.json').read_bytes())['report']
        assert set(report['splits']['legacy-shared']) == {
            ingest_docx.family_identity(question()),
            ingest_docx.family_identity(question(choices=('甲', '乙', '丙', '戊'))), 'legacy-shared'}
        assert report['split_released'] == 2 and len(report['merges']) == 1
        assert report['reviewed'][d]['in_split'] and report['expired_auto_overrides'] == [b]
        assert set(report['unresolved']) == {bad, missing, misplaced}
        assert db_path.read_bytes() == original_db
        assert all(path.read_bytes() == raw for path, raw in snapshots.items())

        with closing(init_db.connect()) as db, db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute("INSERT INTO student_history (student,question_id,pack_number,theme) "
                       "VALUES ('学生','absent','02','运动')")
        expect_error(ValueError, '外键校验失败', lambda: rebuild.maintain(run, 'apply'))
        with closing(init_db.connect()) as db, db:
            db.execute("DELETE FROM student_history WHERE question_id='absent'")

        with closing(init_db.connect()) as db, db:
            db.execute('UPDATE questions SET family_id=? WHERE id=?', ('third-party', a))
        expect_error(ValueError, a, lambda: rebuild.maintain(run, 'apply'))
        with closing(init_db.connect()) as db, db:
            db.execute('UPDATE questions SET family_id=? WHERE id=?', ('legacy-shared', a))
        key_path = folder / 'cards' / fig / 'assets/key.png'
        image_bytes = key_path.read_bytes()
        key_path.write_bytes(b'externally changed')
        expect_error(ValueError, fig, lambda: rebuild.maintain(run, 'apply'))
        assert all(path.read_bytes() == raw for path, raw in snapshots.items())
        key_path.write_bytes(image_bytes)

        atomic_json = card_store.atomic_json

        def interrupt(path, card):
            if path == b_path:
                raise OSError('interrupted during replacement')
            atomic_json(path, card)

        with patch.object(card_store, 'atomic_json', interrupt):
            expect_error(OSError, 'interrupted', lambda: rebuild.maintain(run, 'apply'))
        assert a_path.read_bytes() != snapshots[a_path] and b_path.read_bytes() == snapshots[b_path]
        assert json.loads((run / 'progress.json').read_bytes())['synced'] == 1
        with closing(init_db.connect(readonly=True)) as db:
            new_rows = rebuild.indexed_cards(db)
            assert new_rows[a]['family_id'] == new_rows[c]['family_id'] != new_rows[b]['family_id']
            assert new_rows[d]['override'] == old_rows[d]['override']
            assert new_rows[b]['override'] is None
            assert frozen(db) == old_frozen

        atomic_json(b_path, dict(json.loads(snapshots[b_path]), solution=[p('外部修改')]))
        expect_error(ValueError, b, lambda: rebuild.maintain(run, 'resume'))
        assert c_path.read_bytes() == snapshots[c_path]
        b_path.write_bytes(snapshots[b_path])
        (run / 'staged' / f'{b}.json').unlink()
        cli('--resume', run)
        cli('--resume', run)
        for ident, path in zip((a, b, c, d, bad, fig, missing, misplaced), paths, strict=True):
            card = json.loads(path.read_bytes())
            assert rebuild.with_family(card, {}) == rebuild.with_family(json.loads(snapshots[path]), {})
            if ident not in (bad, missing, misplaced):
                assert rebuild.card_family(card) == {key: new_rows[ident][key] for key in rebuild.FAMILY_FIELDS}

        with closing(init_db.connect()) as db, db:
            db.execute("UPDATE questions SET family_id='third-party' WHERE id=?", (a,))
            db.execute("UPDATE student_results SET score=4 WHERE question_id=?", (b,))
        expect_error(ValueError, a, lambda: rebuild.maintain(run, 'rollback'))
        with closing(init_db.connect()) as db, db:
            db.execute('UPDATE questions SET family_id=? WHERE id=?', (new_rows[a]['family_id'], a))
            later_frozen = frozen(db)
        with patch.object(card_store, 'atomic_json', interrupt):
            expect_error(OSError, 'interrupted', lambda: rebuild.maintain(run, 'rollback'))
        assert a_path.read_bytes() == snapshots[a_path] and b_path.read_bytes() != snapshots[b_path]
        cli('--rollback', run)
        cli('--rollback', run)
        assert all(path.read_bytes() == raw for path, raw in snapshots.items())
        assert key_path.read_bytes() == image_bytes
        with closing(init_db.connect(readonly=True)) as db:
            assert rebuild.indexed_cards(db) == old_rows and frozen(db) == later_frozen
        assert old_frozen['student_results'] != later_frozen['student_results']


if __name__ == '__main__':
    with TemporaryDirectory() as work:
        folder = Path(work).resolve()
        fingerprint_cases(folder / 'fingerprints')
        legacy_recovery(folder / 'legacy')
        pixel_maintenance_cases(folder / 'pixels')
        immutable_revision_cases(folder / 'revisions')
        pre_pixel_snapshot_case(folder / 'pre-pixel')
        retain_v2_cases(folder / 'retained')
        maintenance_cases(folder / 'maintenance')
    print('family_v2_regression passed')
