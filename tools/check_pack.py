"""Allocate, check, and replace questions in a portable pack lock."""
import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from card_store import CARD_ID
from gd_mock import check_slot as check_gd_slot
import history_migration
from init_db import connect, used_questions
from layout import LayoutError, practice_number, resolve_spaces
from pack_lock import (PackError, canonical_json, check_delivery_path, compare_packs, digest, lock_digest,
                       publish_directory, publish_lock, read_json, validated_snapshot)
from pack_publish import pack_guard
from profile_rules import VERSIONS, ProfileError, get_active_rubric_version, get_whole_profiles, validate_whole_profile
import query_bank
from question_qa import pack_summary
from student_events import StudentError
from student_performance import progress_scope, resolve_existing_student


EXCLUSIONS = {'exclude_topic', 'exclude_source', 'exclude_keyword'}
SPEC_KEYS = {'schema_version', 'student', 'pack_number', 'theme', 'allowed_topics', 'up_to', 'teaching_scope',
             'scope_mode', 'history_policy', 'family_policy', 'seed', 'sort', 'exclude', 'groups',
             'answer_space_cm', 'kind', 'number', 'show_source'}
MARGINALS = {'question_types', 'levels', 'question_type_counts', 'level_counts', 'type_counts',
             'type_quotas', 'level_quotas', 'question_type_quotas', 'marginals', 'quotas'}
RESERVED_QUERY = {'allowed_topics', 'allowed_topic', 'up_to', 'scope_mode', 'rubric_version',
                  'seed', 'student', 'part', 'part_id', 'all_status', 'unique_family', 'limit', 'offset',
                  'paginate', 'choose_family_representative', 'json', 'with_meta'}


def _fail_spec(message):
    raise PackError('SPEC_INVALID', message)


def _object(value, label, allowed=None):
    if not isinstance(value, dict):
        _fail_spec(f'{label} 须为 JSON 对象')
    if allowed is not None and value.keys() - allowed:
        _fail_spec(f'{label} 含未知字段：{", ".join(sorted(value.keys() - allowed))}')


def _text(value, label):
    if not isinstance(value, str) or not value or not value.strip() or value != value.strip():
        _fail_spec(f'{label} 须为无首尾空白的非空字符串')
    return value


def current_pack_topics(conn, spec):
    """Recheck swaps and adoption against current progress, bounded by the original lock."""
    allowed = spec.get('allowed_topics')
    if spec['student'] is None:
        return allowed
    progress = progress_scope(conn, spec['student'])
    if allowed is None:
        return progress['allowed_topics']
    if spec.get('scope_basis', {}).get('source') == 'student_progress':
        return [topic for topic in allowed if topic in progress['allowed_topics']]
    return query_bank.explicit_topics(progress, allowed)


def current_teaching_plan(group, allowed):
    """Keep the group's frozen stage, bounded by the current pack scope."""
    plan = group.get('filters', {}).get('teaching_plan')
    if plan is None:
        return None
    return dict(plan, allowed_topics=[code for code in plan['allowed_topics'] if code in allowed])


def resolve_pack_scope(conn, student, raw, *, rubric_version):
    keys = [key for key in ('allowed_topics', 'up_to') if key in raw]
    if keys and raw.get('allowed_topics') in (None, []) and raw.get('up_to') in (None, ''):
        raise PackError('SCOPE_REQUIRED', '请提供非空已授板块', student=student)
    supplied = [query_bank.resolve_query_spec({key: raw[key]}, rubric_version=rubric_version,
                                              conn=conn)['allowed_topics']
                for key in keys]
    if len(supplied) == 2 and supplied[0] != supplied[1]:
        _fail_spec('up_to 与 allowed_topics 的已授板块冲突')
    scope = progress_scope(conn, student)
    if supplied:
        allowed, basis = query_bank.explicit_topics(scope, supplied[0]), {'source': 'explicit'}
        if len(allowed) != len(supplied[0]):
            basis['not_taught'] = [topic for topic in supplied[0] if topic not in allowed]
            if not allowed:
                raise PackError('OUT_OF_SCOPE', '卷单指定的板块均已登记为未授',
                                student=student, not_taught=basis['not_taught'], allowed_topics=[])
    else:
        allowed = scope['allowed_topics']
        basis = dict(source='student_progress', events=scope['events'])
    if not allowed:
        raise PackError('SCOPE_REQUIRED', '请提供非空已授板块，或录入明确的已授进度', student=student)
    return allowed, basis


def resolve_pack_spec(conn, raw, *, rubric_version):
    _object(raw, 'pack_spec', SPEC_KEYS | MARGINALS)
    if raw.keys() & MARGINALS or 'groups' not in raw:
        raise PackError('SPEC_REQUIRES_JOINT_GROUPS', '请给出题型、等级等条件的联合组及各组题数',
                        example={'groups': [{'id': 'choice', 'count': 2,
                                             'filters': {'question_types': ['单选'], 'levels': ['L2']}}]})
    if type(raw.get('schema_version', 1)) is not int or raw.get('schema_version', 1) != 1:
        _fail_spec('pack_spec.schema_version 须为 1')
    groups = raw['groups']
    if not isinstance(groups, list) or not groups:
        _fail_spec('groups 须为非空数组')
    spec = {key: _text(raw.get(key), key) for key in ('student', 'pack_number', 'theme')}
    spec['student'] = resolve_existing_student(conn, spec['student'])
    spec.update(schema_version=1, scope_mode=raw.get('scope_mode', 'strict'),
                history_policy=raw.get('history_policy', 'strict'),
                family_policy=raw.get('family_policy', 'prefer_distinct'), seed=raw.get('seed', 0),
                groups=[])
    if spec['history_policy'] not in ('strict', 'known-only'):
        _fail_spec('history_policy 须为 strict 或 known-only')
    if spec['family_policy'] not in ('strict', 'prefer_distinct'):
        _fail_spec('family_policy 须为 strict 或 prefer_distinct')
    if type(spec['seed']) is not int:
        _fail_spec('seed 须为整数')

    def resolve(filters):
        return query_bank.resolve_query_spec(filters, rubric_version=rubric_version, conn=conn)

    common = {key: spec[key] for key in ('scope_mode', 'seed')}
    if 'sort' in raw:
        common['sort'] = raw['sort']
    allowed, spec['scope_basis'] = resolve_pack_scope(conn, spec['student'], raw, rubric_version=rubric_version)
    spec['allowed_topics'] = common['allowed_topics'] = allowed
    exclude = raw.get('exclude', {})
    _object(exclude, 'exclude', EXCLUSIONS)
    normalized = resolve(common | exclude)
    spec['exclude'] = {key: normalized[key] for key in sorted(exclude) if normalized.get(key)}
    spec['sort'] = normalized.get('sort', 'relevance')
    if 'teaching_scope' in raw:
        spec['teaching_scope'] = common['teaching_scope'] = raw['teaching_scope']
        spec['scope_mode'] = common['scope_mode'] = 'strict'
    seen = set()
    for group in groups:
        _object(group, 'group', {'id', 'count', 'filters'})
        ident = _text(group.get('id'), 'group.id')
        count, filters = group.get('count'), group.get('filters', {})
        if ident in seen or type(count) is not int or count < 1:
            _fail_spec(f'组 {ident} 重复或 count 不是正整数')
        seen.add(ident)
        _object(filters, f'组 {ident} 的 filters')
        if filters.keys() & RESERVED_QUERY:
            _fail_spec(f'组 {ident} 含只适用于整包或普通查题的字段：{sorted(filters.keys() & RESERVED_QUERY)}')
        query = common | exclude | filters
        if 'teaching_scope' in common and 'teaching_scope' in filters:
            from teaching_scope import Curriculum

            caps, blocked = Curriculum(conn).constraints(common['teaching_scope'], filters['teaching_scope'])
            query['teaching_scope'] = dict(stage_limits=caps, exclude_terms=sorted(blocked))
        for key in EXCLUSIONS & exclude.keys() & filters.keys():
            entries = (exclude[key], filters[key])
            query[key] = [item for entry in entries for item in (entry if isinstance(entry, list) else [entry])]
        query = resolve(query)
        for key in ('rubric_version', 'limit', 'offset'):
            query.pop(key, None)
        spec['groups'].append(dict(id=ident, count=count, filters=query))
    try:
        # Recorded in the lock so every later re-render reproduces the same gaps and header.
        kind = raw.get('kind', '刷题包')
        if not isinstance(kind, str) or not kind.strip():
            _fail_spec('kind 须为非空字符串')
        show_source = raw.get('show_source', True)
        if type(show_source) is not bool:
            _fail_spec('show_source 须为布尔值')
        spec['rendering'] = dict(template='practice', kind=kind.strip(), show_source=show_source,
                                 number=practice_number(spec['pack_number'], raw.get('number')),
                                 spaces=resolve_spaces(raw.get('answer_space_cm'), sum(g['count'] for g in groups)))
    except LayoutError as exc:
        _fail_spec(str(exc))
    return spec


def _query(group, version):
    return group['filters'] | {'rubric_version': version}


def _history(conn, spec):
    student, policy = spec['student'], spec['history_policy']
    coverage = history_migration.history_coverage(conn, student) | {'policy': policy}
    used, families = used_questions(conn, student)
    return coverage, used, families


def allocate(groups, candidates, historical_families, *, family_policy):
    """Return group-to-ID assignments and whether distinct-first had to open capacity."""
    source, sink = ('source',), ('sink',)
    residual = defaultdict(dict)

    def edge(a, b, capacity):
        residual[a][b] = capacity
        residual[b][a] = 0

    def augment():
        parents = {source: None}
        queue = deque([source])
        while queue and sink not in parents:
            node = queue.popleft()
            for neighbor, capacity in residual[node].items():
                if capacity and neighbor not in parents:
                    parents[neighbor] = node
                    queue.append(neighbor)
        if sink not in parents:
            return False
        node = sink
        while node != source:
            previous = parents[node]
            residual[previous][node] -= 1
            residual[node][previous] += 1
            node = previous
        return True

    required = sum(group['count'] for group in groups)
    families = set()
    full = 0
    for group in groups:
        name = group['id']
        g = ('group', name)
        edge(source, g, group['count'])
        for row in candidates[name]:
            ident, family = row['id'], row['family_id']
            q, f = ('question', ident), ('family', family)
            edge(g, q, 1)
            if f not in residual[q]:
                edge(q, f, 1)
            if family not in families:
                families.add(family)
                edge(f, sink, int(family not in historical_families))
    while full < required and augment():
        full += 1
    opened = family_policy == 'prefer_distinct' and full < required
    if opened:
        for f, flow in residual[sink].items():
            residual[f][sink] = required - flow
        while full < required and augment():
            full += 1
    return {group['id']: [row['id'] for row in candidates[group['id']]
                          if residual[('question', row['id'])].get(('group', group['id']))]
            for group in groups}, opened


def family_reuse(items, historical_families, opened):
    counts = Counter(row['family_id'] for row in items)
    historical = {family: count for family, count in sorted(counts.items()) if family in historical_families}
    within = {family: count - 1 for family, count in sorted(counts.items()) if count > 1}
    return dict(second_pass=opened, historical_families=historical, historical_count=sum(historical.values()),
                repeated_families=within, repeated_count=sum(within.values()))


def _candidates(conn, groups, version, used):
    candidates, reports = {}, {}
    for group in groups:
        name = group['id']
        # Keep every eligible edge for joint allocation. Only the winners need full rows.
        result = query_bank.select_candidates(conn, _query(group, version), paginate=False,
                                              choose_family_representative=False, identities_only=True)
        candidates[name] = [row for row in result['items'] if row['id'] not in used]
        eligible = len(result['items'])
        reports[name] = dict(eligible=eligible, known_used=eligible - len(candidates[name]),
                             scope_summary=result.get('scope_summary') or {})
        if qa := result.get('question_qa'):
            reports[name].update(qa_excluded=qa['excluded'], qa_examples=qa['examples'])
        if 'teaching' in result:
            # These counts precede history and family allocation. Don't suggest unfiltered IDs.
            reports[name]['teaching'] = {k: v for k, v in result['teaching'].items() if k != 'review_examples'}
    return candidates, reports


def _shortage(spec, coverage, history_families, assigned, candidates, reports):
    groups, policy = spec['groups'], spec['family_policy']
    required = sum(g['count'] for g in groups)
    maximum = sum(map(len, assigned.values()))
    bindings, trials = [], []
    unfilled, individual_fill = [], 0
    for group in groups:
        name, count = group['id'], group['count']
        rows = candidates[name]
        available = [row for row in rows if policy != 'strict' or row['family_id'] not in history_families]
        capacity = len({row['family_id'] for row in available}) if policy == 'strict' else len(available)
        reports[name].update(after_known_ids=len(rows), policy_candidates=len(available), individual_capacity=capacity)
        individual_fill += min(capacity, count)
        if len(available) < count:
            bindings.append(dict(code='GROUP_CANDIDATES_SHORT', group=name, available=len(available)))
        if len(assigned[name]) < count:
            unfilled.append(dict(group=name, missing=count - len(assigned[name])))
        for code, key, summary in (
            ('KNOWN_USED_ID', 'known_used', reports[name]),
            ('QUESTION_QA', 'qa_excluded', reports[name]),
            ('OUT_OF_SCOPE', 'out_of_scope', reports[name]['scope_summary']),
            ('SCOPE_UNVERIFIED', 'unverified', reports[name]['scope_summary']),
        ):
            if summary.get(key):
                bindings.append(dict(code=code, group=name, count=summary[key]))
    if individual_fill > maximum:
        bindings.append(dict(code='SHARED_CAPACITY', maximum_by_group=individual_fill))

    if policy == 'strict':
        alternative_assignment, _ = allocate(groups, candidates, history_families,
                                             family_policy='prefer_distinct')
        gain = sum(map(len, alternative_assignment.values())) - maximum
        if gain:
            counts = {name: len(rows) - reports[name]['policy_candidates'] for name, rows in candidates.items()}
            trials.append(dict(change={'family_policy': 'prefer_distinct'}, candidate_increase=counts,
                               maximum_fill=maximum + gain,
                               maximum_fill_increase=gain))
            bindings.append(dict(code='STRICT_FAMILY_CAPACITY'))
    return PackError('PACK_SHORTAGE', '现有约束下联合配额有缺额', required_count=required,
                     maximum_fill=maximum, unfilled_groups=unfilled, candidate_counts=reports,
                     binding_constraints=bindings, relaxation_trials=trials, applied_relaxations=[],
                     history_coverage=coverage)


def _publish(conn, out, spec, version, selected, coverage, history_families, opened=False, *, today=None):
    rendering = spec.get('rendering', {})
    sources = {}
    if rendering.get('show_source'):
        # Freeze each question's attribution, not a filename supplied by the caller.
        # A swap from an older GD lock must not reuse the previous question's source.
        if 'source_snapshot' in rendering:
            rendering = dict(rendering)
            rendering.pop('source_snapshot')
            spec = dict(spec, rendering=rendering)
        ids = [row['id'] for _, row in selected]
        for ident, pool, path, number, year, region in conn.execute("""
                SELECT question_id, pool, source_file, source_question_no, year, region
                FROM question_sources WHERE question_id IN (SELECT value FROM json_each(?))
                ORDER BY question_id, year IS NULL, region IS NULL, source_file IS NULL,
                         year DESC, source_file, source_position, pool
                """, (canonical_json(ids),)):
            sources.setdefault(ident, dict(pool=pool, source_file=path, source_question_no=number,
                                           year=year, region=region))
    concept_ids = sorted({item['id'] for _, row in selected for item in row['concepts']
                          if item['dimension'] == 'concept'})
    topics = {}
    if concept_ids:
        topics = {row[0]: (row[1], row[2]) for row in conn.execute('''
            SELECT id,topic_code,curriculum_topic FROM concepts WHERE id IN (SELECT value FROM json_each(?))
        ''', (canonical_json(concept_ids),))}
    snapshots = []
    teaching_groups = {g['id']: g['filters'] for g in spec['groups'] if 'teaching_plan' in g['filters']}
    for group, row in selected:
        basis = []
        for item in row['concepts']:
            if item['dimension'] == 'concept':
                topic, curriculum = topics[item['id']]
                basis.append(dict(concept_id=item['id'], topic_code=topic, curriculum_topic=curriculum))
        limits = teaching_groups.get(group, spec)
        scope = dict(topic_code=row['topic_code'], scope_status=row['scope_status'],
                     required_topics=sorted(set(row['required_topics'])), concept_topics=basis,
                     allowed_topics=limits['allowed_topics'], scope_mode=limits['scope_mode'])
        if rendering.get('show_source'):
            matched = row.get('matched_sources')
            row = dict(row, source_snapshot=matched[0] if matched else sources.get(row['id']))
        snapshots.append((group, row, scope))
    from card_store import ROOT as card_root
    from init_db import bank_root
    return publish_lock(out, spec, version, snapshots, coverage,
                        family_reuse((row for _, row in selected), history_families, opened),
                        db=conn, root=bank_root(conn, flat_root=card_root), today=today)


def build_pack(conn, raw_spec, out, *, today=None):
    """Allocate a new lock under the active version in the caller's read transaction."""
    version = get_active_rubric_version(conn)
    spec = resolve_pack_spec(conn, raw_spec, rubric_version=version)
    coverage, used, family_history = _history(conn, spec)
    groups = spec['groups']
    candidates, reports = _candidates(conn, groups, version, used)
    assigned, opened = allocate(groups, candidates, family_history, family_policy=spec['family_policy'])
    if any(len(assigned[group['id']]) != group['count'] for group in groups):
        raise _shortage(spec, coverage, family_history, assigned, candidates, reports)
    positions = [(name, ident) for name, ids in assigned.items() for ident in ids]
    selected = _check_positions(conn, spec, version, positions, used, family_history,
                                error_code='PACK_SELECTION_INVALID')
    return _publish(conn, out, spec, version, selected, coverage, family_history, opened, today=today)


def _check_positions(conn, spec, version, positions, used, historical_families, *, error_code='SWAP_INVALID'):
    allowed = current_pack_topics(conn, spec)
    by_group = defaultdict(list)
    for position, (group, ident) in enumerate(positions, 1):
        by_group[group].append((position, ident))
    rows, rejected = {}, {}
    for group in spec['groups']:
        name = group['id']
        query = _query(group, version) | {'allowed_topics': allowed}
        plan = current_teaching_plan(group, allowed)
        if plan is not None:
            query.update(teaching_plan=plan, allowed_topics=plan['allowed_topics'])
        ids = [ident for _, ident in by_group[name]]
        checked = query_bank.check_selected_questions(conn, query, ids)
        rows.update(((name, row['id']), row) for row in checked['items'])
        issues = {v['question_id']: v for v in checked.get('question_qa', {}).get('examples', ())}
        if not checked['missing']:
            continue
        profiles = get_whole_profiles(conn, checked['missing'], rubric_version=version, include_unrated=True)
        scope_query = dict(rubric_version=version, allowed_topics=allowed, scope_mode=spec['scope_mode'],
                           seed=spec['seed'], sort='relevance', controlled_term_ids=[])
        if plan is not None:
            from teaching_scope import explain_questions

            details = explain_questions(conn, plan, checked['missing'])
        for ident in checked['missing']:
            if ident in issues:
                rejected[name, ident] = issues[ident]
                continue
            status = conn.execute('SELECT status FROM questions WHERE id=?', (ident,)).fetchone()
            if status is None or status[0] != 'ready':
                rejected[name, ident] = dict(code='QUESTION_NOT_READY')
                continue
            try:
                validate_whole_profile(profiles[ident], expected_version=version)
            except ProfileError as exc:
                rejected[name, ident] = dict(code=exc.code, message=str(exc))
                continue
            if plan is not None:
                detail = details[ident]
                reason = dict(out_of_scope=detail['bucket'] == 1, unverified=detail['bucket'] == 2)
            else:
                scope = query_bank.select_candidates(conn, scope_query | {'id': [ident]}, paginate=False,
                                                     choose_family_representative=False)
                reason = scope['scope_summary'] or {}
            if reason.get('out_of_scope'):
                rejected[name, ident] = dict(code='OUT_OF_SCOPE', allowed_topics=query['allowed_topics'])
            elif reason.get('unverified'):
                rejected[name, ident] = dict(code='SCOPE_UNVERIFIED')
            else:
                filters = {key: value for key, value in group['filters'].items()
                           if key not in ('allowed_topics', 'scope_mode', 'sort', 'seed', 'teaching_plan')
                           and (key != 'controlled_term_ids' or value)}
                rejected[name, ident] = dict(code='GROUP_FILTER_MISMATCH', filters=filters)
            if plan is not None and detail['bucket']:
                rejected[name, ident]['reason'] = detail['reason']
    found_ids, found_families, errors = {}, {}, []
    for position, (name, ident) in enumerate(positions, 1):
        row = rows.get((name, ident))
        here = dict(position=position, group=name, question_id=ident)
        if ident in found_ids:
            errors.append(here | dict(code='DUPLICATE_QUESTION', other_position=found_ids[ident]))
        if ident in used:
            errors.append(here | dict(code='HISTORY_QUESTION_REUSED'))
        if row is None:
            errors.append(here | rejected[name, ident])
        elif spec['family_policy'] == 'strict':
            family = row['family_id']
            if family in historical_families:
                errors.append(here | dict(code='HISTORY_FAMILY_REUSED', family_id=family))
            if family in found_families:
                errors.append(here | dict(code='DUPLICATE_FAMILY', other_position=found_families[family],
                                          family_id=family))
            found_families.setdefault(family, position)
        found_ids.setdefault(ident, position)
    if errors:
        raise PackError(error_code, '当前量规和整包约束下存在无效题位', rubric_version=version,
                        invalid_positions=errors)
    return [(name, rows[name, ident]) for name, ident in positions]


def freeze_manual(conn, ids, out, *, theme, student=None, pack_number='', scope=None, rendering=None,
                  family_policy='prefer_distinct', spaces=None, kind='刷题包', show_source=True):
    """Freeze explicit IDs in order, inside the caller's read transaction."""
    if not ids:
        _fail_spec('手选题单须至少有一题')
    for position, ident in enumerate(ids, 1):
        if not isinstance(ident, str) or not CARD_ID.fullmatch(ident):
            raise PackError('QUESTION_ID_INVALID', f'第 {position} 题的题卡 ID 格式无效：{ident}')
    version = get_active_rubric_version(conn)
    scope = dict(scope or {})
    group = dict(id='manual', count=len(ids), filters={})
    if student is None:
        scope.pop('history_policy', None)
        query = query_bank.resolve_query_spec(scope | {'seed': 0}, rubric_version=version, conn=conn)
        for key in ('rubric_version', 'limit', 'offset'):
            query.pop(key, None)
        spec = dict(schema_version=1, student=None, pack_number=pack_number, theme=theme,
                    allowed_topics=query['allowed_topics'], scope_mode=query['scope_mode'],
                    history_policy='strict', family_policy=family_policy, seed=0, sort='relevance', exclude={},
                    groups=[group | {'filters': query}])
        coverage = dict(policy='strict', status='unknown', unresolved_count=0, sources={})
        used, history_families = set(), set()
    else:
        raw = scope | dict(student=student, pack_number=pack_number, theme=theme,
                           family_policy=family_policy, groups=[group])
        spec = resolve_pack_spec(conn, raw, rubric_version=version)
        coverage, used, history_families = _history(conn, spec)
    if rendering is None:
        if not isinstance(kind, str) or not kind.strip():
            _fail_spec('kind 须为非空字符串')
        try:
            rendering = dict(template='practice', kind=kind.strip(), show_source=show_source,
                             spaces=resolve_spaces(spaces, len(ids)))
        except LayoutError as exc:
            _fail_spec(str(exc))
    spec['rendering'] = rendering
    positions = [('manual', ident) for ident in ids]
    selected = _check_positions(conn, spec, version, positions, used, history_families,
                                error_code='MANUAL_SELECTION_INVALID')
    for position, (_, row) in enumerate(selected, 1):
        if row['solution_source'] == 'missing':
            raise PackError('SNAPSHOT_INVALID', f'第 {position} 题缺少解析：{row["id"]}')
    return _publish(conn, out, spec, version, selected, coverage, history_families)


def import_legacy(path, version, out):
    """Convert an old ordered exam manifest with independently archived evidence."""
    try:
        old = read_json(path)
        if version not in VERSIONS or old['rubric_version'] != version:
            raise ValueError('旧清单登记的量规版本须与 --rubric-version 一致')
        student, number, theme, source = (_text(old[key], key) for key in
                                          ('student', 'number', 'theme', 'version_source'))
        ids, evidence = old['ids'], old['ordered_items']
        if not isinstance(ids, list) or not ids or not isinstance(evidence, list) or len(evidence) != len(ids):
            raise ValueError('缺少完整的原题序与逐题存档证据')
        coverage = dict(policy='strict', status='unknown', unresolved_count=0, sources={})
        spec = dict(schema_version=1, student=student, pack_number=number, theme=theme, seed=0,
                    allowed_topics=None, scope_mode='strict', history_policy='strict', family_policy='strict',
                    sort='relevance', exclude={}, groups=[dict(id='legacy', count=len(ids), filters={})],
                    legacy_provenance=dict(manifest_sha256=sha256(path.read_bytes()).hexdigest(),
                                           version_source=source))
        lock = {key: spec[key] for key in ('student', 'pack_number', 'theme', 'seed')}
        lock.update(schema_version=1, pack_id=str(uuid4()), rubric_version=version, resolved_spec=spec,
                    spec_hash=digest(spec), ordered_items=[], history_coverage=coverage,
                    applied_relaxations=[])
        out = check_delivery_path(out, student, spec=spec)
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise PackError('OUTPUT_EXISTS', '旧锁转换须指定独立输出目录')
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=out.parent, prefix='.legacy-lock-') as temp:
            stage = Path(temp)
            root = path.resolve().parent
            for position, (ident, item) in enumerate(zip(ids, evidence), 1):
                if (not isinstance(ident, str) or not CARD_ID.fullmatch(ident) or item['question_id'] != ident
                        or item.get('position', position) != position):
                    raise ValueError(f'第 {position} 题的存档身份与原题序不一致')
                folder = Path('cards') / ident
                card_path = folder / 'card.json'
                required = ('family_id', 'profile_snapshot', 'card_render_digest', 'asset_digests')
                entry = {key: item[key] for key in required}
                _text(entry['family_id'], 'family_id')
                entry.update(position=position, question_id=ident, group='legacy', part_id='',
                             card_relpath=card_path.as_posix(), scope_snapshot=item.get('scope_snapshot', {}))
                lock['ordered_items'].append(entry)
                if (root / card_path).resolve(strict=True) != root / card_path:
                    raise ValueError(f'第 {position} 题的存档题卡路径无效')
                (stage / folder).mkdir(parents=True)
                shutil.copyfile(root / card_path, stage / card_path)
                for ref in entry['asset_digests']:
                    asset = folder / ref
                    if (len(Path(ref).parts) != 2 or Path(ref).parts[0] != 'assets' or
                            (root / asset).resolve(strict=True) != root / asset):
                        raise ValueError(f'第 {position} 题的存档素材路径无效：{ref}')
                    (stage / asset).parent.mkdir(exist_ok=True)
                    shutil.copyfile(root / asset, stage / asset)
            lock['family_reuse'] = family_reuse(lock['ordered_items'], set(), False)
            lock['lock_hash'] = lock_digest(lock)
            (stage / 'pack_lock.json').write_text(canonical_json(lock) + '\n', encoding='utf-8')
            _, items = validated_snapshot(stage / 'pack_lock.json')
            for (card, _), entry in zip(items, lock['ordered_items']):
                if (card['family_id'] != entry['family_id'] or not card['answer'] or not card['solution']):
                    raise ValueError(f'存档题卡身份、答案或解析不完整：{card["id"]}')
            publish_directory(stage, out)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        if isinstance(exc, PackError) and exc.details['code'] in ('OUTPUT_EXISTS', 'DELIVERY_PATH_INVALID'):
            raise
        raise PackError('LEGACY_LOCK_INCOMPLETE', f'旧清单缺少可验证的原版证据：{exc}') from exc
    return lock


def _swap_template(lock):
    spec = lock['resolved_spec']
    if spec.get('sample'):
        raise PackError('SAMPLE_READ_ONLY', '示例卷换题请用 build_exam.py --sample --ids 重新选题')
    if 'legacy_provenance' in spec:
        raise PackError('LEGACY_LOCK_READ_ONLY', '旧档导入锁仅可重印。请用 build_exam.py --lock 重印，换题请另建卷单。')
    template = spec.get('rendering', {}).get('template')
    if template == 'lesson':
        raise PackError('LESSON_SPEC_REQUIRED', '教案换题须同步修订卷单中的题目 ID 和对应教学提示，'
                        '再用 build_lesson.py --spec <修订卷单> --output-dir <新目录> 重新生成。')
    return template


def swap_pack(conn, lock, swaps, out):
    """Recheck every position at the active version, then publish a new lock."""
    template = _swap_template(lock)
    student = resolve_existing_student(conn, lock['student']) if lock['student'] is not None else None
    spec = lock['resolved_spec'] | {'student': student}
    has_packs = conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='packs'").fetchone()
    number = lock['pack_number']
    for name in dict.fromkeys((student, lock['student'])):
        identity = (name, number)
        if ((has_packs and conn.execute('SELECT 1 FROM packs WHERE student=? AND pack_number=?', identity).fetchone())
                or conn.execute('SELECT 1 FROM student_history WHERE student=? AND pack_number=?', identity).fetchone()):
            raise PackError('PACK_ALREADY_ADOPTED', '该学生包号已有采用记录，修订须使用新包号',
                            student=student, pack_number=number)
    positions = [(item['group'], item['question_id']) for item in lock['ordered_items']]
    for position, ident in swaps.items():
        if not 1 <= position <= len(positions):
            raise PackError('SWAP_POSITION_INVALID', '换题位置超出题序', position=position,
                            question_id=ident, question_count=len(positions))
        name, previous = positions[position - 1]
        if ident == previous:
            raise PackError('SWAP_POSITION_INVALID', '换入题 ID 与该题位原题相同', position=position,
                            question_id=ident)
        positions[position - 1] = (name, ident)
    version = get_active_rubric_version(conn)
    coverage, used, family_history = _history(conn, spec)
    selected = _check_positions(conn, spec, version, positions, used, family_history)
    if template == 'gd-mock':
        errors = []
        for position, (group, row) in enumerate(selected, 1):
            try:
                check_gd_slot(position, row['id'], row['question_type'], has_solution=row['solution_source'] != 'missing')
            except ValueError as exc:
                errors.append(dict(position=position, group=group, question_id=row['id'],
                                   code='GD_MOCK_SLOT_INVALID', message=str(exc)))
        if errors:
            raise PackError('SWAP_INVALID', errors[0]['message'], rubric_version=version, invalid_positions=errors)
    return _publish(conn, out, spec, version, selected, coverage, family_history)


def _read_swaps(values):
    swaps = {}
    for value in values:
        position, sep, ident = value.partition('=')
        if not sep or not position.isascii() or not position.isdecimal() or not ident or ident != ident.strip():
            raise PackError('SWAP_POSITION_INVALID', '换题须使用位置=题目ID', swap=value)
        index = int(position)
        if index in swaps:
            raise PackError('SWAP_POSITION_INVALID', '同一题位重复指定换题', position=index)
        swaps[index] = ident
    return swaps


def _revision_reason(value):
    kind, _, evidence = value.partition('=')
    if kind not in ('新增要求', '原稿缺陷') or not evidence.strip():
        raise argparse.ArgumentTypeError('请用 新增要求=依据 或 原稿缺陷=依据，原因不明时省略')
    return dict(kind=kind, evidence=evidence.strip())


def _published_items(out, lock):
    # Only for this call's new output. publish_lock just checked and copied all assets.
    items = []
    for item in lock['ordered_items']:
        path = out / item['card_relpath']
        card = read_json(path) | {'difficulty': item['profile_snapshot']}
        items.append((card, path.parent))
    return items


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--spec', type=Path)
    source.add_argument('--lock', type=Path)
    source.add_argument('--import-legacy', type=Path, metavar='MANIFEST')
    parser.add_argument('--rubric-version', help='旧清单有证据的量规版本')
    parser.add_argument('--history-policy', choices=('strict', 'known-only'),
                        help='与 --spec 同用，覆盖规格中的历史策略')
    parser.add_argument('--swap', action='append', default=[], metavar='位置=题目ID')
    parser.add_argument('--compare', type=Path, metavar='前稿锁', help='与 --lock 指定的新稿只读对照')
    parser.add_argument('--revision-reason', action='append', type=_revision_reason, metavar='类别=依据',
                        help='整轮改稿原因，可重复给出 新增要求=依据 或 原稿缺陷=依据；未提供则未知')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args(argv)
    if args.swap and not args.lock:
        parser.error('--swap 须与 --lock 同用')
    if args.compare and (not args.lock or args.swap):
        parser.error('--compare 只与 --lock 新稿同用，--swap 自动对照换题前后')
    if args.revision_reason and not (args.compare or args.swap):
        parser.error('--revision-reason 须与 --compare 或 --swap 同用')
    if args.history_policy is not None and not args.spec:
        parser.error('--history-policy 须与 --spec 同用')
    if args.rubric_version and not args.import_legacy:
        parser.error('--rubric-version 须与 --import-legacy 同用')
    if bool(args.spec or args.swap or args.import_legacy) != bool(args.out):
        parser.error('选题、换题或转换须指定 --out，检查既有锁只需 --lock')
    try:
        previous = None
        if args.compare:
            previous = (args.compare, *validated_snapshot(args.compare))
            lock, items = validated_snapshot(args.lock)
        elif args.lock:
            with pack_guard(args.lock.resolve().parent):
                lock, items = validated_snapshot(args.lock)
            if args.swap:
                _swap_template(lock)  # Give offline archives the same guidance before opening a bank.
                previous = (args.lock, lock, items)
        if args.import_legacy:
            lock = import_legacy(args.import_legacy, args.rubric_version, args.out)
        if args.spec or args.swap:
            with closing(connect(readonly=True)) as conn:
                conn.execute('BEGIN')
                if args.spec:
                    raw = read_json(args.spec)
                    if args.history_policy is not None:
                        _object(raw, 'pack_spec')
                        raw['history_policy'] = args.history_policy
                    lock = build_pack(conn, raw, args.out)
                else:
                    lock = swap_pack(conn, lock, _read_swaps(args.swap), args.out)
            items = _published_items(args.out.resolve(), lock)
        result = {key: lock[key] for key in ('pack_id', 'lock_hash', 'rubric_version', 'family_reuse',
                                             'history_coverage', 'applied_relaxations')}
        result.update(code='OK', lock=str((args.out / 'pack_lock.json' if args.out else args.lock).resolve()),
                      question_count=len(lock['ordered_items']), question_qa=pack_summary(lock))
        if previous:
            result['revision'] = compare_packs(previous, (result['lock'], lock, items), args.revision_reason)
        if not args.import_legacy:
            try:
                from selection_review import selection_review

                result['selection_review'] = selection_review(lock, items)
            except (ImportError, OSError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
                result['selection_review'] = dict(status='unknown', reason=str(exc))
        if lock['student'] is not None and (lock['history_coverage']['status'] != 'complete'
                                            or lock['history_coverage']['policy'] == 'known-only'):
            result['history_note'] = '仅排除已知历史'
        print(canonical_json(result))
    except PackError as exc:
        print(canonical_json(exc.details))
        return 1
    except StudentError as exc:
        print(canonical_json(dict(exc.details) | dict(code=exc.code, message=str(exc))))
        return 1
    except ProfileError as exc:
        print(canonical_json(dict(code=exc.code, message=str(exc))))
        return 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(canonical_json(dict(code='SPEC_INVALID' if isinstance(exc, ValueError) else 'PACK_ERROR',
                                  message=str(exc))))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
