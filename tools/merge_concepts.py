"""Validate and merge closed-book concept annotations into the question bank."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from build_concepts import TABLE_KEYS, read_vocab, rollback, write_change
from init_db import CONFIDENCE_RANK, DB, ROOT, config, connect, json_line
from card_store import atomic_json
from prepare_concept_waves import task_for_question


class Rejected(ValueError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def read_results(paths):
    results, rejects = {}, []
    lines = duplicates = 0
    conflicted = set()
    for path in paths:
        with path.open(encoding='utf-8') as stream:
            for line_no, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                lines += 1
                location = f'{path}:{line_no}'
                try:
                    result = json.loads(line)
                except ValueError as exc:
                    rejects.append(dict(location=location, reason='invalid_json', detail=str(exc)))
                    continue
                ident = result.get('question_id') if isinstance(result, dict) else None
                if not isinstance(ident, str) or not ident:
                    rejects.append(dict(location=location, reason='invalid_result', detail='缺少有效 question_id'))
                    continue
                if ident in results:
                    original, first = results[ident]
                    if result == original:
                        duplicates += 1
                    else:
                        conflicted.add(ident)
                        rejects.append(dict(question_id=ident, location=location, reason='conflicting_results',
                                            detail=f'与 {first} 的同题结果冲突'))
                else:
                    results[ident] = (result, location)
    for ident in sorted(conflicted):
        _, location = results.pop(ident)
        rejects.append(dict(question_id=ident, location=location, reason='conflicting_results',
                            detail='同题结果冲突，整题跳过'))
    return lines, duplicates, results, rejects


def validate(result, vocabulary, topic_codes, version):
    if result.get('vocab_version') != version:
        raise Rejected('vocab_version_mismatch', f'当前词表版本为 {version}')
    if result.get('scope_status') not in ('complete', 'partial'):
        raise Rejected('invalid_scope_status', 'scope_status 须为 complete 或 partial')
    if result.get('confidence', 'llm') not in ('llm', 'consensus'):
        raise Rejected('invalid_confidence', 'confidence 须为 llm 或 consensus')
    gaps = result.get('vocab_gap', [])
    if not isinstance(gaps, list) or any(not isinstance(gap, str) or not gap.strip() for gap in gaps):
        raise Rejected('invalid_vocab_gap', 'vocab_gap 须为由非空字符串组成的数组')
    required = result.get('required_topics')
    if not isinstance(required, list) or any(not isinstance(code, str) or code not in topic_codes
                                             for code in required):
        raise Rejected('invalid_required_topics', 'required_topics 须为合法板块码数组')
    links = result.get('concepts')
    if not isinstance(links, list) or any(not isinstance(edge, dict) for edge in links):
        raise Rejected('invalid_result', 'concepts 须为对象数组')
    invalid = [edge.get('concept_id') for edge in links
               if not isinstance(edge.get('concept_id'), str) or edge['concept_id'] not in vocabulary]
    if invalid:
        raise Rejected('illegal_concept', f'非法 concept_id：{invalid!r}')
    concept_ids = set()
    for edge in links:
        ident = edge['concept_id']
        if ident in concept_ids:
            raise Rejected('duplicate_concept', f'同一题重复标注 {ident}')
        concept_ids.add(ident)
        if (edge.get('role') not in ('primary', 'secondary', 'prereq')
                or not isinstance(edge.get('scope'), str) or not edge['scope'].strip()
                or not isinstance(edge.get('evidence'), str)):
            raise Rejected('invalid_concept_link', f'{ident} 的 role、scope 或 evidence 格式无效')
    if links and not any(edge['role'] == 'primary' for edge in links):
        raise Rejected('missing_primary', 'concepts 非空时至少须有一条 role=primary 的关联')
    return sorted(set(required), key=topic_codes.index)


def effective_concept_topics(items):
    """Use the taught chapter for experiments, retaining P17 for standalone skills."""
    return {item['id']: dict(item).get('curriculum_topic') or item['topic_code']
            for item in items if item['dimension'] == 'concept'}


def normalize_required_topics(required, concept_ids, topic_by_id, topic_codes):
    topics = set(required)
    topics.update(topic_by_id.get(ident) for ident in concept_ids)
    return [code for code in topic_codes if code in topics]


def plan(db, paths):
    lines, duplicates, results, rejects = read_results(paths)
    changes, report = plan_results(db, results, rejects)
    return changes, dict(report, input_lines=lines, duplicate_lines=duplicates)


def plan_results(db, results, rejects):
    version = read_vocab()[0]['version']
    topic_codes = sorted((t['code'] for t in config()['topics']), key=lambda name: int(name[1:]))
    terms = list(db.execute('SELECT id,dimension,topic_code,curriculum_topic FROM concepts'))
    vocabulary = {row['id'] for row in terms}
    topic_by_id = effective_concept_topics(terms)
    changes = {table: [] for table in TABLE_KEYS}
    outcomes = Counter()
    protected = Counter(reviewed=0, rejected=0)
    timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    for ident, (result, location) in results.items():
        try:
            required = validate(result, vocabulary, topic_codes, version)
            task_row = db.execute("""
                SELECT id,topic_code,question_type,solution_source,card_relpath
                FROM questions WHERE id=? AND status='ready'
            """, (ident,)).fetchone()
            if task_row is None:
                raise Rejected('question_not_ready', '找不到 ready 题')
            try:
                actual_hash = task_for_question(task_row, version)['input_hash']
            except (OSError, ValueError, ParseError, KeyError) as exc:
                raise Rejected('invalid_card', str(exc)) from exc
            if result.get('input_hash') != actual_hash:
                raise Rejected('input_hash_mismatch', '结果与当前活跃题卡不一致')
            stored = db.execute('SELECT * FROM question_concept_scopes WHERE question_id=?', (ident,)).fetchone()
            scope_before = dict(stored) if stored is not None else None
            complete = result['scope_status'] == 'complete'
            if (not complete and scope_before and scope_before['scope_status'] == 'complete'
                    and scope_before['input_hash'] == actual_hash):
                raise Rejected('already_complete', '当前活跃版本已有 complete 结果')
        except Rejected as exc:
            rejects.append(dict(question_id=ident, location=location, reason=exc.reason, detail=str(exc)))
            continue

        current = {row['concept_id']: dict(row) for row in db.execute(
            'SELECT * FROM question_concepts WHERE question_id=?', (ident,))}
        denied = {row[0] for row in db.execute(
            'SELECT concept_id FROM question_concept_rejections WHERE question_id=?', (ident,))}
        updated = {key: edge for key, edge in current.items() if not complete or edge['confidence'] != 'rule'}
        confidence = result.get('confidence', 'llm')
        confirmed = []
        for edge in result['concepts']:
            key = edge['concept_id']
            previous = current[key]['confidence'] if key in current else 'rule'
            if key in denied:
                protected['rejected'] += 1
                continue
            # A higher-confidence edge can keep its role while this batch confirms its chapter.
            confirmed.append(key)
            if CONFIDENCE_RANK[previous] > CONFIDENCE_RANK[confidence]:
                protected[previous] += 1
            else:
                updated[key] = dict(question_id=ident, concept_id=key, role=edge['role'], scope=edge['scope'],
                                    confidence=confidence, evidence=edge['evidence'])
        edge_changes = [dict(before=current.get(key), after=updated.get(key))
                        for key in sorted(current.keys() | updated.keys())
                        if current.get(key) != updated.get(key)]
        changes['question_concepts'].extend(edge_changes)
        required = normalize_required_topics(required, confirmed, topic_by_id, topic_codes)
        scope_after = dict(question_id=ident, scope_status=result['scope_status'],
                           required_topics_json=json_line(required), input_hash=actual_hash,
                           vocab_version=version, updated_at=timestamp)
        scope_changed = not scope_before or scope_before != dict(scope_after, updated_at=scope_before['updated_at'])
        if scope_changed:
            changes['question_concept_scopes'].append(dict(before=scope_before, after=scope_after))
        outcomes['updated' if scope_changed or edge_changes else 'unchanged'] += 1
    report = dict(updated=outcomes['updated'],
                  unchanged=outcomes['unchanged'], rejected=len(rejects),
                  rejections_by_reason=dict(Counter(row['reason'] for row in rejects)),
                  rejected_results=rejects, protected=dict(protected),
                  changes={table: len(rows) for table, rows in changes.items()})
    return changes, report


def merge(db, paths, *, apply=False, snapshot_out=None):
    changes, report = plan(db, paths)
    snapshot = None
    if snapshot_out is not None:
        if report['rejected'] or report['duplicate_lines']:
            return dict(report, snapshot=None)
        fingerprints = [sha256(path.read_bytes()).hexdigest() for path in paths]
        if snapshot_out.exists():
            saved = json.loads(snapshot_out.read_bytes())
            if (saved.get('version') != 1 or saved.get('database') != str(DB.resolve())
                    or saved.get('input_sha256') != fingerprints):
                raise ValueError('已有快照与本次合库输入或主库状态不一致')
            # A crash before COMMIT leaves the original plan. Reuse its timestamp and snapshot.
            if any(changes.values()):
                previous = saved['changes']['question_concept_scopes']
                planned = changes['question_concept_scopes']
                for change, old in zip(planned, previous):
                    change['after']['updated_at'] = old['after']['updated_at']
                if changes != saved['changes']:
                    raise ValueError('已有快照与待写入记录冲突')
            report = saved['report']
            snapshot = snapshot_out
        elif any(changes.values()):
            snapshot = snapshot_out
            atomic_json(snapshot, dict(version=1, database=str(DB.resolve()), changes=changes,
                                       input_sha256=fingerprints, report=report))
    if apply and any(changes.values()):
        if snapshot is None:
            folder = ROOT/'shards/_snapshots'
            folder.mkdir(parents=True, exist_ok=True)
            snapshot = folder/f'merge_concepts-{uuid4().hex}.json'
            atomic_json(snapshot, dict(version=1, database=str(DB.resolve()), changes=changes))
        for table, rows in changes.items():
            for row in rows:
                write_change(db, table, row['before'], row['after'])
    return dict(report, snapshot=str(snapshot) if snapshot else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    modes.add_argument('--rollback', type=Path, metavar='SNAPSHOT')
    parser.add_argument('--snapshot-out', type=Path, help='为可续跑合库预留固定快照路径')
    parser.add_argument('results', type=Path, nargs='*', help='一份或多份闭卷精标结果 JSONL')
    args = parser.parse_args()
    if bool(args.results) == bool(args.rollback):
        parser.error('--dry-run/--apply 须提供结果文件，--rollback 仅接收快照')
    if args.snapshot_out and not args.apply:
        parser.error('--snapshot-out 须与 --apply 同用')
    if not DB.is_file():
        parser.error(f'主库不存在：{DB}')
    try:
        with closing(connect(readonly=args.dry_run)) as db, db:
            db.execute('BEGIN' if args.dry_run else 'BEGIN IMMEDIATE')
            report = (rollback(db, args.rollback) if args.rollback else
                      merge(db, args.results, apply=args.apply, snapshot_out=args.snapshot_out))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
