"""Plan and recover offline family-v2 maintenance for the local bank."""
import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import card_store
import ingest_docx
import init_db
from init_db import json_line
from prepare_concept_waves import task_for_question, task_input_hash

FAMILY_FIELDS = ('family_id', 'family_algo_version')
OVERRIDE_FIELDS = ('question_id', 'family_id', 'reason', 'decided_by', 'decided_at', 'build_id')
LEGACY = 'legacy'
CARD_ERRORS = (ValueError, OSError, KeyError, TypeError, IndexError, SyntaxError, RuntimeError)


def digest(value):
    return sha256(json_line(value).encode()).hexdigest()


def table_exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()


def pixel_aliases(db):
    if not table_exists(db, 'family_pixel_aliases'):
        return {}
    return dict(db.execute('SELECT fingerprint, family_id FROM family_pixel_aliases'))


def indexed_cards(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    version = 'family_algo_version' if 'family_algo_version' in columns else "'legacy' AS family_algo_version"
    overrides = {}
    if table_exists(db, 'family_overrides'):
        overrides = {row['question_id']: dict(row)
                     for row in db.execute(f"SELECT {','.join(OVERRIDE_FIELDS)} FROM family_overrides")}
    return {row['id']: dict(row, override=overrides.get(row['id'])) for row in db.execute(f"""
        SELECT id, content_hash, card_relpath, topic_code, status, family_id, {version}
        FROM questions ORDER BY id
    """)}


def card_path(row):
    relpath = Path(row['card_relpath'])
    path = init_db.ROOT / relpath
    if relpath.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError(f"非法题卡路径 {relpath}")
    return path


def read_indexed_card(row):
    path = card_path(row)
    return path, card_store.read_card(row['id'], row['card_relpath'])


def card_family(card):
    return {key: card[key] for key in FAMILY_FIELDS if key in card}


def with_family(card, metadata):
    return {**{key: value for key, value in card.items() if key not in FAMILY_FIELDS}, **metadata}


def inspect_card(row):
    override = row['override']
    reviewed = bool(override and override['decided_by'] == 'reviewed')
    entry = {'old_db': row, 'issue': None, 'protection': 'reviewed' if reviewed else None}
    # Resolve the stored card, including revisions, while images live in the question directory.
    try:
        _, card = read_indexed_card(row)
        entry['old_card_sha256'] = digest(card)
        entry['old_card_family'] = card_family(card)
        if card.get('content_hash') != row['content_hash']:
            raise ValueError('数据库与题卡 content_hash 不一致')
        if (card.get('family_id') != row['family_id']
                or card.get('family_algo_version', LEGACY) != row['family_algo_version']):
            raise ValueError('数据库与题卡的旧题族元数据未同步')
    except CARD_ERRORS as exc:
        entry['issue'] = str(exc)
        return entry

    try:
        entry['fingerprint'] = ingest_docx.family_identity(
            card, asset_root=card_store.card_directory(row['id']))
        if not isinstance(entry['fingerprint'], str) or not entry['fingerprint']:
            raise ValueError('未得到有效题族指纹')
    except CARD_ERRORS as exc:
        entry['issue'] = str(exc)
    return entry


def protect_existing_groups(entries):
    # Older v2 groups can contain manually paired cards or later body revisions.
    # Keep those decisions intact and quarantine their fingerprints from new merges.
    grouped = defaultdict(lambda: defaultdict(list))
    for entry in entries:
        row = entry['old_db']
        if row['family_algo_version'] == ingest_docx.FAMILY_V2 and not row['override']:
            grouped[row['family_id']][entry.get('fingerprint', 'unavailable')].append(row['id'])
    conflicts = {family: dict(keys) for family, keys in grouped.items() if len(keys) > 1}
    reserved = {key for keys in conflicts.values() for key in keys}
    for entry in entries:
        if not entry['issue'] and not entry['protection'] and entry['fingerprint'] in reserved:
            entry['issue'] = '原有 v2 同族对应多个题面指纹，保留原分组待核'
    return conflicts


def assign_families(entries):
    # Reuse only an established v2 identity, never an arbitrary legacy or reviewed ID.
    candidates = defaultdict(Counter)
    for entry in entries:
        if entry['issue'] or entry['protection']:
            continue
        key, row = entry['fingerprint'], entry['old_db']
        family = row['family_id']
        if row['family_algo_version'] == ingest_docx.FAMILY_V2 and not row['override']:
            candidates[key][family] += 1
    # Keep the most members in place. Break ties by ID, independent of input order.
    preferred = {key: min(counts, key=lambda family: (-counts[family], family))
                 for key, counts in candidates.items()}
    for entry in entries:
        if entry['issue']:
            continue
        row, key = entry['old_db'], entry['fingerprint']
        family = row['override']['family_id'] if entry['protection'] else preferred.get(key, key)
        new_family = {'family_id': family, 'family_algo_version': ingest_docx.FAMILY_V2}
        entry['new_db'] = dict(row, **new_family)
        if not entry['protection']:
            entry['new_db']['override'] = None
        entry['new_card_family'] = new_family
        if new_family == entry['old_card_family']:
            entry['new_card_sha256'] = entry['old_card_sha256']
        else:
            _, card = checked_card(entry, 'old')
            entry['new_card_sha256'] = digest(with_family(card, new_family))


def mark_unresolved(entry, reason):
    entry['issue'] = reason
    for key in ('new_db', 'new_card_family', 'new_card_sha256', 'scope_hashes'):
        entry.pop(key, None)


def scope_hash(db, ident):
    if table_exists(db, 'question_concept_scopes'):
        row = db.execute('SELECT input_hash,vocab_version FROM question_concept_scopes WHERE question_id=?',
                         (ident,)).fetchone()
        if row:
            return dict(row)


def concept_task(db, ident, version):
    row = db.execute('SELECT id,topic_code,question_type,solution_source,card_relpath FROM questions WHERE id=?',
                     (ident,)).fetchone()
    return task_for_question(row, version)


def plan_revisions(db, entries):
    for entry in entries:
        old = entry['old_db']
        if ('new_db' not in entry or entry['old_card_sha256'] == entry['new_card_sha256']
                or '/revisions/' not in old['card_relpath']):
            continue
        ident = old['id']
        path = f"cards/{ident}/revisions/{entry['new_card_sha256']}/card.json"
        entry['new_db']['card_relpath'] = path
        scope = scope_hash(db, ident)
        entry['scope_hashes'] = {'old': scope, 'new': scope}
        if scope and scope['input_hash']:
            try:
                task = concept_task(db, ident, scope['vocab_version'])
                if task.pop('input_hash') != scope['input_hash']:
                    raise ValueError('当前范围标注与活跃题卡的输入摘要不一致')
                # Family fields are excluded from concept tasks. Only the active path changes.
                entry['scope_hashes']['new'] = dict(scope, input_hash=task_input_hash(path, task))
            except CARD_ERRORS as exc:
                mark_unresolved(entry, str(exc))


def protect_unresolved(entries):
    # An unreadable card can already occupy a v2 family. Avoid pulling new members into it.
    reserved = deque(entry['old_db']['family_id'] for entry in entries if entry['issue'])
    incoming = defaultdict(list)
    for entry in entries:
        if 'new_db' in entry and not entry['protection']:
            old, new = entry['old_db']['family_id'], entry['new_db']['family_id']
            if old != new:
                incoming[new].append(entry)
    while reserved:
        family = reserved.popleft()
        for entry in incoming.pop(family, ()):
            reserved.append(entry['old_db']['family_id'])
            mark_unresolved(entry, f'目标题族 {family} 含待核题')


def changes_in(plan):
    return [entry for entry in plan['entries'] if 'new_db' in entry and (
        entry['old_db'] != entry['new_db'] or entry['old_card_sha256'] != entry['new_card_sha256'])]


def grouping_report(entries):
    old_to_new, new_to_old = defaultdict(lambda: defaultdict(list)), defaultdict(lambda: defaultdict(list))
    topics = defaultdict(lambda: defaultdict(list))
    for entry in entries:
        old = entry['old_db']
        new = entry.get('new_db', old)
        old_to_new[old['family_id']][new['family_id']].append(old['id'])
        new_to_old[new['family_id']][old['family_id']].append(old['id'])
        topics[new['family_id']][old['topic_code']].append(old['id'])
    splits = {family: dict(groups) for family, groups in old_to_new.items() if len(groups) > 1}
    merges = {family: dict(groups) for family, groups in new_to_old.items() if len(groups) > 1}
    return {
        'old_families': len(old_to_new), 'new_families': len(new_to_old),
        'old_multi_member_families': sum(sum(map(len, groups.values())) > 1 for groups in old_to_new.values()),
        'new_multi_member_families': sum(sum(map(len, groups.values())) > 1 for groups in new_to_old.values()),
        'splits': splits, 'merges': merges,
        'split_released': sum(len(groups) - 1 for groups in splits.values()),
        'cross_topic': {family: dict(by_topic) for family, by_topic in topics.items() if len(by_topic) > 1},
        'unresolved': {e['old_db']['id']: e['issue'] for e in entries if e['issue']},
        'reviewed': {e['old_db']['id']: {
            'old_family': e['old_db']['family_id'],
            'override_family': e['old_db']['override']['family_id'],
            'in_split': e['old_db']['family_id'] in splits,
        } for e in entries if e['protection']},
    }


def make_plan(db, build_id):
    entries = [inspect_card(row) for row in indexed_cards(db).values()]
    before = pixel_aliases(db)
    conflicts = protect_existing_groups(entries)
    assign_families(entries)
    plan_revisions(db, entries)
    protect_unresolved(entries)
    # Index singletons as well, so a later re-encoding can join an unchanged old family.
    after = {e['fingerprint']: e['new_db']['family_id'] for e in entries
             if not e['issue'] and not e['protection'] and e['new_db']['family_id'] != e['fingerprint']}
    aliases = {key: dict(old=before.get(key), new=after.get(key))
               for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)}
    plan = {
        'format': 1, 'build_id': build_id, 'database': str(init_db.DB.resolve()),
        'algorithm': ingest_docx.FAMILY_V2, 'entries': entries, 'pixel_aliases': aliases,
    }
    changes = changes_in(plan)
    plan['report'] = dict(
        grouping_report(entries),
        retained_v2_conflicts=conflicts,
        new_revisions=sum('scope_hashes' in e for e in changes),
        pixel_alias_changes=len(aliases),
        indexed=len(entries), ready=sum(e['old_db']['status'] == 'ready' for e in entries),
        changes=len(changes),
        family_ids_changed=sum(e['old_db']['family_id'] != e['new_db']['family_id'] for e in changes),
        changed_old_families=len({e['old_db']['family_id'] for e in changes
                                  if e['old_db']['family_id'] != e['new_db']['family_id']}),
        expired_auto_overrides=[e['old_db']['id'] for e in changes
                                if e['old_db']['override'] and not e['new_db']['override']],
    )
    return plan


def run_path(path):
    path = path.resolve()
    if any(path.is_relative_to(protected.resolve()) for protected in
           (init_db.ROOT / 'cards', init_db.DB.parent)):
        raise ValueError(f'维护目录不能位于题卡或主库目录下 {path}')
    return path


def write_progress(run, plan_sha256, phase, total, synced=0):
    card_store.atomic_json(run / 'progress.json', dict(
        plan_sha256=plan_sha256, phase=phase, total=total, synced=synced))


def dry_run(out):
    out = run_path(out)
    with closing(init_db.connect(readonly=True)) as db:
        db.execute('BEGIN')
        plan = make_plan(db, uuid4().hex)
    out.mkdir(parents=True, exist_ok=False)
    card_store.atomic_json(out / 'plan.json', plan)
    write_progress(out, digest(plan), 'planned', plan['report']['changes'])
    return plan


def read_run_json(path):
    if path.is_symlink():
        raise ValueError(f'维护文件不能使用重定向 {path}')
    return json.loads(path.read_text(encoding='utf-8'))


def read_progress(run, plan_sha256):
    progress = read_run_json(run / 'progress.json')
    if progress['plan_sha256'] != plan_sha256:
        raise ValueError('plan.json 与运行清单的摘要不符')
    return progress['phase']


@contextmanager
def write_transaction():
    if not init_db.DB.is_file():
        raise ValueError(f'主库不存在 {init_db.DB}')
    with closing(init_db.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        yield db


def verify_foreign_keys(db):
    violations = [tuple(row) for row in db.execute('PRAGMA foreign_key_check')]
    if violations:
        raise ValueError(f'外键校验失败 {violations}')


def verify_plan(db, plan):
    current = make_plan(db, plan['build_id'])
    if current != plan:
        old, new = ({entry['old_db']['id']: entry for entry in p['entries']} for p in (plan, current))
        ids = [ident for ident in sorted(old.keys() | new.keys()) if old.get(ident) != new.get(ident)]
        raise ValueError(f'方案快照已变动，请重新干跑 {", ".join(ids)}')


def db_mapping(db, changes, aliases):
    rows = indexed_cards(db)
    old_only, new_only, conflicts = [], [], []
    for entry in changes:
        ident = entry['old_db']['id']
        old = rows.get(ident) == entry['old_db']
        new = rows.get(ident) == entry['new_db']
        if 'scope_hashes' in entry:
            scope = scope_hash(db, ident)
            old = old and scope == entry['scope_hashes']['old']
            new = new and scope == entry['scope_hashes']['new']
        if old and not new:
            old_only.append(ident)
        elif new and not old:
            new_only.append(ident)
        elif not (old or new):
            conflicts.append(ident)
    if aliases:
        current = pixel_aliases(db)
        for key, pair in aliases.items():
            if current.get(key) == pair['old']:
                old_only.append(key)
            elif current.get(key) == pair['new']:
                new_only.append(key)
            else:
                conflicts.append(key)
    if conflicts:
        raise ValueError(f'数据库已被另行修改 {", ".join(conflicts)}')
    if old_only and new_only:
        raise ValueError(f'数据库出现混合映射，旧态 {", ".join(old_only)}；新态 {", ".join(new_only)}')
    return 'old' if old_only else 'new' if new_only else 'both'


def require_mapping(mapping, target, changes):
    if mapping not in (target, 'both'):
        ids = ', '.join(e['old_db']['id'] for e in changes if e['old_db'] != e['new_db'])
        raise ValueError(f'数据库已处于 {mapping}，预期 {target} {ids}')


def switches_revision(entry):
    # Old plans used in-place replacement even for paths containing /revisions/.
    return entry['old_db']['card_relpath'] != entry['new_db']['card_relpath']


def checked_card(entry, *states):
    if len(states) == 2 and switches_revision(entry):
        checked_card(entry, 'old')
        return checked_card(entry, 'new')
    row = entry[f'{states[0]}_db']
    try:
        path, card = read_indexed_card(row)
        if digest(card) not in {entry[f'{state}_card_sha256'] for state in states}:
            raise ValueError('摘要不符')
    except CARD_ERRORS as exc:
        raise ValueError(f"{row['id']} 的活跃题卡已被另行修改：{exc}") from exc
    return path, card


def target_card(entry, card, target):
    replacement = with_family(card, entry[f'{target}_card_family'])
    if digest(replacement) != entry[f'{target}_card_sha256']:
        raise ValueError(f"{entry['old_db']['id']} 的目标题卡摘要不符")
    return replacement


def stage_cards(run, changes):
    staged = run / 'staged'
    if staged.is_symlink():
        raise ValueError(f'暂存目录不能使用重定向 {staged}')
    staged.mkdir(exist_ok=True)
    for entry in changes:
        if entry['old_card_sha256'] != entry['new_card_sha256']:
            _, card = checked_card(entry, 'old')
            replacement = target_card(entry, card, 'new')
            if switches_revision(entry):
                if card_store.install_revision(replacement) != entry['new_db']['card_relpath']:
                    raise ValueError(f"{entry['old_db']['id']} 的新修订路径与方案不符")
            else:
                card_store.atomic_json(staged / (entry['old_db']['id'] + '.json'), replacement)


def write_mapping(db, changes, target):
    for entry in changes:
        old, new = entry['old_db'], entry['new_db']
        row = entry[f'{target}_db']
        if any(old[key] != new[key] for key in (*FAMILY_FIELDS, 'card_relpath')):
            db.execute('UPDATE questions SET family_id=?, family_algo_version=?, card_relpath=? WHERE id=?',
                       (row['family_id'], row['family_algo_version'], row['card_relpath'], row['id']))
        if 'scope_hashes' in entry and entry['scope_hashes']['old'] != entry['scope_hashes']['new']:
            scope = entry['scope_hashes'][target]
            if concept_task(db, row['id'], scope['vocab_version'])['input_hash'] != scope['input_hash']:
                raise ValueError(f"{row['id']} 的修订与范围标注输入摘要不一致")
            db.execute('UPDATE question_concept_scopes SET input_hash=? WHERE question_id=?',
                       (scope['input_hash'], row['id']))
        if old['override'] != new['override']:
            if row['override'] is None:
                db.execute('DELETE FROM family_overrides WHERE question_id=?', (row['id'],))
            else:
                db.execute(f"INSERT INTO family_overrides ({','.join(OVERRIDE_FIELDS)}) VALUES (?,?,?,?,?,?)",
                           tuple(row['override'][key] for key in OVERRIDE_FIELDS))


def write_aliases(db, aliases, target):
    if not aliases:
        return
    db.execute('''CREATE TABLE IF NOT EXISTS family_pixel_aliases (
        fingerprint TEXT PRIMARY KEY, family_id TEXT NOT NULL) WITHOUT ROWID''')
    db.executemany('DELETE FROM family_pixel_aliases WHERE fingerprint=?', ((key,) for key in aliases))
    db.executemany('INSERT INTO family_pixel_aliases VALUES (?,?)',
                   ((key, pair[target]) for key, pair in aliases.items() if pair[target] is not None))


def prepare_mapping(run, plan, plan_sha256, action, changes):
    total = len(changes)
    aliases = plan.get('pixel_aliases', {})
    with write_transaction() as db:
        phase = read_progress(run, plan_sha256)
        mapping = db_mapping(db, changes, aliases)
        verify_foreign_keys(db)
        if action == 'rollback':
            if phase == 'rolled_back':
                require_mapping(mapping, 'old', changes)
                for entry in changes:
                    checked_card(entry, 'old')
                return False
            if phase not in ('applying', 'complete', 'rolling_back'):
                raise ValueError('本批尚未应用')
            if phase != 'rolling_back':
                require_mapping(mapping, 'new', changes)
            allowed = ('new',) if phase == 'complete' else ('old', 'new')
            for entry in changes:
                checked_card(entry, *allowed)
                if phase == 'complete' and switches_revision(entry):
                    checked_card(entry, 'old')
            write_progress(run, plan_sha256, 'rolling_back', total)
            if mapping == 'new':
                write_mapping(db, changes, 'old')
                write_aliases(db, aliases, 'old')
        elif action == 'resume' and phase == 'complete':
            require_mapping(mapping, 'new', changes)
            for entry in changes:
                checked_card(entry, 'new')
            return False
        else:
            allowed = ('planned',) if action == 'apply' else ('applying',)
            if phase not in allowed:
                raise ValueError(f'当前进度 {phase}，{action} 要求 {" 或 ".join(allowed)}')
            if phase == 'planned':
                require_mapping(mapping, 'old', changes)
            if mapping != 'new':
                verify_plan(db, plan)
                write_progress(run, plan_sha256, 'applying', total)
                stage_cards(run, changes)
                init_db.ensure_family_schema(db)
                write_mapping(db, changes, 'new')
                write_aliases(db, aliases, 'new')
            else:
                for entry in changes:
                    checked_card(entry, 'old', 'new')
        verify_foreign_keys(db)
        require_mapping(db_mapping(db, changes, aliases), 'old' if action == 'rollback' else 'new', changes)
    return True


def synchronize(run, plan_sha256, changes, aliases, target):
    phase, done = ('applying', 'complete') if target == 'new' else ('rolling_back', 'rolled_back')
    synced = 0
    with write_transaction() as db:
        # Hold the DB writer lock while files are checked and replaced. The DB mapping was committed first.
        current_phase = read_progress(run, plan_sha256)
        if current_phase not in (phase, done):
            raise ValueError(f'运行进度已变动 {current_phase}')
        require_mapping(db_mapping(db, changes, aliases), target, changes)
        if current_phase == done:
            for entry in changes:
                checked_card(entry, target)
            return
        try:
            for entry in changes:
                checked_card(entry, 'old', 'new')
            for entry in changes:
                if switches_revision(entry):
                    # Both content-addressed files are immutable. Only the DB pointer was changed.
                    checked_card(entry, target)
                    synced += 1
                    continue
                path, card = checked_card(entry, 'old', 'new')
                if digest(card) != entry[f'{target}_card_sha256']:
                    replacement = target_card(entry, card, target)
                    if target == 'new':
                        stage = run / 'staged'
                        if stage.is_symlink():
                            raise ValueError(f'暂存目录不能使用重定向 {stage}')
                        staged_path = stage / (entry['old_db']['id'] + '.json')
                        if staged_path.exists() or staged_path.is_symlink():
                            staged = read_run_json(staged_path)
                            if digest(staged) != entry['new_card_sha256']:
                                raise ValueError(f"{entry['old_db']['id']} 的暂存题卡摘要不符")
                            replacement = staged
                    card_store.atomic_json(path, replacement)
                synced += 1
                if synced % 128 == 0:
                    write_progress(run, plan_sha256, phase, len(changes), synced)
            for entry in changes:
                checked_card(entry, target)
        except BaseException:
            write_progress(run, plan_sha256, phase, len(changes), synced)
            raise
        write_progress(run, plan_sha256, done, len(changes), synced)


def maintain(run, action):
    run = run_path(run)
    plan = read_run_json(run / 'plan.json')
    if plan['format'] != 1 or plan['database'] != str(init_db.DB.resolve()):
        raise ValueError('维护方案格式或主库位置不匹配')
    plan_sha256 = digest(plan)
    changes = changes_in(plan)
    if prepare_mapping(run, plan, plan_sha256, action, changes):
        synchronize(run, plan_sha256, changes, plan.get('pixel_aliases', {}),
                    'old' if action == 'rollback' else 'new')
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--resume', type=Path, metavar='RUN')
    modes.add_argument('--rollback', type=Path, metavar='RUN')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--plan', type=Path)
    args = parser.parse_args(argv)
    if bool(args.out) != args.dry_run or bool(args.plan) != args.apply:
        parser.error('--dry-run 与 --out 配套，--apply 与 --plan 配套')
    if args.plan and args.plan.name != 'plan.json':
        parser.error('--plan 须指向运行目录内的 plan.json')
    try:
        if args.dry_run:
            run = args.out
            plan = dry_run(run)
        else:
            run = args.plan.parent if args.apply else args.resume or args.rollback
            action = 'apply' if args.apply else 'resume' if args.resume else 'rollback'
            plan = maintain(run, action)
    except (OSError, ValueError, sqlite3.Error, KeyError, RuntimeError) as exc:
        parser.exit(1, f'{exc}\n')
    summary = {key: len(value) if isinstance(value, (dict, list)) else value
               for key, value in plan['report'].items()}
    print(json_line(dict(build_id=plan['build_id'], run=str(run), **summary)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
