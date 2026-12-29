"""Review extraction shards and publish complete cards without revising live cards."""
from collections import Counter, defaultdict
from contextlib import suppress
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize

from card_content import asset_refs, has_content, has_prompt, missing_figure_reference
from card_store import corrected_identities, card_directory, read_card, reusable_card
from ingest_docx import (answer_fingerprint, card_identity, digest,
                         has_family_version, insert_card, load_staged, materialize_family,
                         embedded_choice, record_source, write_card)
from init_db import ROOT, config, connect
from merge_profiles import load_profiles
from profile_rules import (PROFILE_COLUMNS, ProfileError, get_active_rubric_version,
                           require_active_rubric_version, validate_whole_profile)
from merge_solutions import (ANSWER_WARNINGS, MISSING_ISSUES, compare_answer, formula_issue,
                             load_inputs, prepare_solution)

TOPIC_PENDING = '主板块待核'
ATTACHABLE_ISSUES = MISSING_ISSUES | {TOPIC_PENDING}


def source_key(source):
    path = normalize('NFC', source['source_file'].removeprefix('01_原始题源/'))
    return source['pool'], path, source['index_position']


def verified_assets(card, folder):
    assets = {}
    for ref in asset_refs(card):
        rel = Path(ref['path'])
        path = folder / rel
        if len(rel.parts) != 2 or rel.parts[0] != 'assets' or path.resolve(strict=True) != path:
            raise ValueError(f'附件路径无效：{path}')
        raw = path.read_bytes()
        if not raw or digest(raw) != ref['sha256']:
            raise ValueError(f'附件校验失败：{path}')
        assets[rel.name] = raw
    return assets


def compare_standard(reference, candidate):
    if reference['question_type'] != candidate['question_type']:
        return '同题题型不一致'
    match = compare_answer(reference, candidate['answer'])
    if match is True:
        return None
    return '同题标准答案冲突' if match is False else '同题标准答案一致性待核'


def report_row(shard, incoming, card):
    return dict(shard=shard.relative_to(ROOT).as_posix(),
                card_relpath=incoming.relative_to(shard).as_posix(),
                question_id=card['id'], source=card['source'])


def review_inputs(shards):
    grouped = defaultdict(list)
    for shard in shards:
        for line in (shard/'cards.jsonl').read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            incoming, card = load_staged(shard, record)
            identity = card_identity(card['stem'], card['parts'], card['options'], legacy_family=True)
            # Family is publication metadata. Both legacy and newer shards use the same question identity.
            if any(card[name] != identity[name] for name in ('id', 'content_hash')):
                raise ValueError(f'正文指纹与分片登记不一致：{incoming}')
            if record['source'] != card['source']:
                raise ValueError(f'题卡出处与分片登记不一致：{incoming}')
            grouped[card['id']].append((incoming, card, report_row(shard, incoming, card)))
    return grouped


def assess(card, topic, known_topics, submissions, profile, version):
    issues = set(card['issues'])
    if card['status'] not in ('ready', 'incomplete'):
        issues.add(f'题卡状态须复核：{card["status"]}')
    if topic:
        card.update(topic_code=topic['code'], topic_name=topic['name'])
        issues.discard(TOPIC_PENDING)
    if card['topic_code'] not in known_topics:
        issues.add(TOPIC_PENDING)
    else:
        card['topic_name'] = known_topics[card['topic_code']]
    if not has_prompt(card['stem'], card['parts'], card['options']):
        issues.add('题干、小问或选项为空或含占位内容')
    if missing_figure_reference(card):
        issues.add('题面引用插图但学生版无图，须核对题图归属或文字替代内容')
    if embedded_choice(card):
        issues.add('非选择题含选项标识及选择题答案，须核对题型与选项边界')
    if not answer_fingerprint(card) or not has_content(card['answer']):
        issues.add('标准答案缺失或无法校验')
    card['issues'] = sorted(issues)
    if not card['solution'] and submissions:
        outcome = prepare_solution(card, submissions)
        issues = set(card['issues'])
        if outcome == 'solution_conflict':
            issues.add('补写推演答案与标准答案冲突')
        elif outcome in ('no_verifiable_standard', 'not_verified'):
            issues.add('补写解析未通过答案一致性校验')
    if not has_content(card['solution']):
        issues.add('解析缺失' if not card['solution'] else '解析为占位内容')
    if issue := formula_issue(card):
        issues.add(issue)
    try:
        validate_whole_profile(dict(zip(PROFILE_COLUMNS, profile)) if profile else None,
                               expected_version=version)
    except ProfileError as exc:
        issues.add(str(exc))
    return issues


def review_batch(db, grouped, topics, known_topics, submissions, profiles, version):
    owners = defaultdict(set)
    for ident, pool, path, position in db.execute(
            'SELECT question_id,pool,source_file,source_position FROM question_sources'):
        key = source_key(dict(pool=pool, source_file=path, index_position=position))
        owners[key].add(ident)
    aliases = corrected_identities(db)
    claims = defaultdict(set)
    for ident, variants in grouped.items():
        for _, card, _ in variants:
            claims[source_key(card['source'])].add(aliases.get(card['content_hash'], (ident,))[0])

    results, publications, attachments = [], [], []
    for ident, variants in sorted(grouped.items()):
        profile = profiles.get(ident)
        key = variants[0][1]['content_hash']
        target, fingerprint = aliases.get(key, (ident, key))
        row = db.execute('SELECT id,card_relpath,status FROM questions WHERE content_hash=?',
                         (fingerprint,)).fetchone()
        live = None
        if row:
            if row['id'] != target:
                raise ValueError(f'主库正文指纹与题卡 ID 不一致：{ident}')
            live = read_card(target, row['card_relpath'])
        candidates = []
        for incoming, card, result in variants:
            issues = assess(card, topics.get(ident), known_topics, submissions.get(ident), profile, version)
            key = source_key(card['source'])
            source_blocked = bool((owners[key] | claims[key]) - {target})
            try:
                assets = verified_assets(card, incoming.parent)
            except (OSError, ValueError) as exc:
                issues.add(str(exc))
                assets = {}
            if source_blocked:
                issues.add('同一出处位置对应不同题卡')
            if row and (row['status'] != 'ready' or live['status'] != 'ready'):
                issues.add('现库同题状态待核')
            candidates.append((card, assets, result, issues))

        standards = [card for card, _, _, _ in candidates
                     if answer_fingerprint(card) and has_content(card['answer'])
                     and not set(card['issues']) & ANSWER_WARNINGS]
        if live:
            standards.insert(0, live)
        disagreement = next((reason for other in standards[1:]
                             if (reason := compare_standard(standards[0], other))), None)
        ready = [item for item in candidates if not item[3]]
        chosen = min(ready, key=lambda item: item[0]['solution_source'] != 'official') if ready else None
        if chosen and live is None and disagreement is None:
            card, assets, _, _ = chosen
            card.update(status='ready', issues=[])
            publications.append((card, assets, profile))
            candidates.sort(key=lambda item: item is not chosen)

        for item in candidates:
            card, _, result, issues = item
            optional = ATTACHABLE_ISSUES | {issue for issue in issues if issue.startswith('PROFILE_MISSING:')}
            if disagreement:
                result.update(outcome='answer_conflict' if disagreement.endswith('冲突') else 'needs_review',
                              issues=sorted(issues | {disagreement}))
            elif (live is None and chosen is None) or issues - optional:
                result.update(outcome='needs_review', issues=sorted(issues))
            else:
                key = source_key(card['source'])
                result['question_id'] = target
                if target in owners[key]:
                    result.update(outcome='already_attached', issues=[])
                else:
                    owners[key].add(target)
                    attachments.append(dict(id=target, source=card['source']))
                    result.update(outcome='new_ready' if item is chosen and live is None else 'attach_source',
                                  issues=[])
            results.append(result)
    return results, publications, attachments


def merge_ready(shards, topics, profile_paths, solution_paths, *, preview):
    settings = config()
    with connect(readonly=True) as source:
        version = get_active_rubric_version(source)
    profile_rows = load_profiles(profile_paths, expected_version=version,
                                 derived_rules=settings['rubric']['derived_rules'])
    if any(part for _, part, _ in profile_rows):
        raise ValueError('严格发布仅接收整题画像，小问画像可在发布后单独登记')
    profiles = {ident: value for (ident, _, _), value in profile_rows.items()}
    submissions = load_inputs(solution_paths)
    grouped = review_inputs(shards)
    for label, inputs in [('板块', topics), ('画像', profiles), ('补解析', submissions)]:
        unknown = inputs.keys() - grouped.keys()
        if unknown:
            raise ValueError(f'{label}输入包含分片之外的题卡：{", ".join(sorted(unknown))}')
    known_topics = {topic['code']:topic['name'] for topic in settings['topics']}
    with connect(readonly=preview) as db:
        db.execute('BEGIN' if preview else 'BEGIN IMMEDIATE')
        require_active_rubric_version(db, version)
        results, publications, attachments = review_batch(db, grouped, topics, known_topics, submissions, profiles, version)
        versioned = has_family_version(db)
        for card, assets, profile in publications:
            validate_whole_profile(dict(zip(PROFILE_COLUMNS, profile)), expected_version=version)
            materialize_family(card, versioned=versioned, assets=assets, db=db)
            if db.execute('SELECT 1 FROM questions WHERE id=?', (card['id'],)).fetchone():
                raise ValueError(f"待发布题卡 ID 已登记其他正文：{card['id']}")
            reusable_card(card_directory(card['id']), card, assets)
        if not preview:
            columns = ','.join(PROFILE_COLUMNS)
            marks = ','.join('?' for _ in PROFILE_COLUMNS)
            created = []
            try:
                for card, assets, profile in publications:
                    folder = card_directory(card['id'])
                    if write_card(card, assets, folder.parent):
                        created.append((folder, card, assets))
                    elif not reusable_card(folder, card, assets):
                        raise ValueError(f'待发布题卡目录已变动：{folder}')
                    insert_card(db, card, versioned=versioned)
                    db.execute(f'INSERT INTO question_profiles({columns}) VALUES ({marks})', profile)
                for attachment in attachments:
                    record_source(db, attachment)
                db.commit()
            except BaseException:
                # Once SQLite releases the writer lock another transaction may own these cards.
                if db.in_transaction:
                    for folder, card, assets in created:
                        with suppress(OSError, ValueError):
                            if reusable_card(folder, card, assets):
                                # A second interruption must not leave half a card at its public path.
                                with TemporaryDirectory(dir=folder.parent, prefix='.card-') as stage:
                                    folder.rename(Path(stage) / folder.name)
                raise
    return dict(preview=preview, new_cards=len(publications), sources_added=len(attachments),
                outcomes=dict(Counter(row['outcome'] for row in results)), items=results)
