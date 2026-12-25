"""Evaluate concept predictions against reviewed gold labels and enforce release gates."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from build_concepts import read_vocab, write_change
from card_store import atomic_json
from concept_jury import json_records, primary
from init_db import SCHEMA, config, connect
from merge_concepts import Rejected, plan_results, validate
from query_bank import allowed_topics, scope_bucket


def gold_rows(path, ids, topics, version):
    rows = {}
    for row in json_records(path):
        ident = row['question_id']
        if not isinstance(ident, str) or not ident or ident in rows or not isinstance(row['input_hash'], str):
            raise ValueError(f'金标题目 ID 或 input_hash 无效：{ident!r}')
        validate(row, ids, topics, version)
        allowed = row.get('challenge_allowed_topics')
        if allowed is not None and (not isinstance(allowed, list) or any(code not in topics for code in allowed)):
            raise ValueError(f'挑战允许板块无效：{ident}')
        rows[ident] = row
    if not rows:
        raise ValueError('金标文件为空')
    return rows


def predictions(path, gold, ids, topics, version):
    accepted, rejected = {}, []
    illegal = 0
    seen = set()
    with path.open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            ident = None
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise Rejected('invalid_result', '预测须为 JSON 对象')
                links = row.get('concepts')
                if isinstance(links, list):
                    illegal += sum(isinstance(edge, dict) and
                                   (not isinstance(edge.get('concept_id'), str) or edge['concept_id'] not in ids)
                                   for edge in links)
                ident = row.get('question_id')
                if not isinstance(ident, str) or ident not in gold:
                    raise Rejected('unknown_question', '预测题目不在金标中')
                if ident in seen:
                    accepted.pop(ident, None)
                    raise Rejected('duplicate_question', '同题预测重复')
                seen.add(ident)
                validate(row, ids, topics, version)
                if row.get('input_hash') != gold[ident]['input_hash']:
                    raise Rejected('input_hash_mismatch', '预测与金标的题卡版本不同')
                accepted[ident] = row
            except (Rejected, json.JSONDecodeError) as exc:
                rejected.append(dict(line=number, question_id=ident,
                                     reason=getattr(exc, 'reason', 'invalid_json'), detail=str(exc)))
    for ident in sorted(gold.keys() - seen):
        rejected.append(dict(question_id=ident, reason='missing_prediction'))
    return accepted, rejected, illegal


def ratio(numerator, denominator):
    return numerator/denominator if denominator else 1.0


def replay_database(source, target, gold):
    """Copy reference cards and vocabulary into a bank with no prior annotations."""
    target.row_factory = sqlite3.Row
    target.executescript(SCHEMA)
    ids = json.dumps(list(gold))
    with target:
        for table, id_column in (('questions', 'id'), ('concepts', None)):
            rows = source.execute(f'SELECT * FROM {table}' + (
                f' WHERE {id_column} IN (SELECT value FROM json_each(?))' if id_column else ''),
                (ids,) if id_column else ())
            columns = ','.join(column[0] for column in rows.description)
            placeholders = ','.join('?' for _ in rows.description)
            target.executemany(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})', rows)


def replay_scenarios(gold, taxonomy):
    codes = [topic['code'] for topic in taxonomy['topics']]
    for name, up_to, selected in (
        ('up_to_P6', 'P6', []),
        ('up_to_P11', 'P11', []),
        ('without_independent_experiments', None, [code for code in codes if code != 'P17']),
        ('skip_P3', None, [code for code in codes if code != 'P3']),
    ):
        args = SimpleNamespace(up_to=up_to, allowed_topic=selected)
        yield name, allowed_topics(args, taxonomy), gold
    for ident, row in gold.items():
        if 'challenge_allowed_topics' in row:
            args = SimpleNamespace(up_to=None, allowed_topic=row['challenge_allowed_topics'])
            yield f'challenge_{ident}', allowed_topics(args, taxonomy) or [], {ident: row}


def scope_replay(source, gold, predicted, taxonomy):
    with closing(sqlite3.connect(':memory:')) as db:
        replay_database(source, db, gold)
        rejects = []
        changes, _ = plan_results(db, {ident: (row, f'prediction:{ident}') for ident, row in predicted.items()},
                                  rejects)
        processed = predicted.keys() - {row['question_id'] for row in rejects}
        with db:
            for table, rows in changes.items():
                for row in rows:
                    write_change(db, table, row['before'], row['after'])
        scenarios = {}
        for name, allowed, reference in replay_scenarios(gold, taxonomy):
            params = []
            bucket_sql = scope_bucket(params, allowed, True)
            buckets = {ident: bucket for ident, bucket in db.execute(f"""
                SELECT q.id, {bucket_sql}
                FROM questions q LEFT JOIN question_concept_scopes cs ON cs.question_id=q.id
            """, params) if ident in reference and ident in processed}
            released = {ident for ident, bucket in buckets.items() if bucket == 0}
            outside = {ident for ident, row in reference.items() if set(row['required_topics']) - set(allowed)}
            verified = {ident for ident, row in reference.items()
                        if row['scope_status'] == 'complete' and ident not in outside}
            false_releases = sorted(released & outside)
            blocked = sorted(verified - released)
            scenarios[name] = dict(
                allowed_topics=allowed, actual_false_releases=len(false_releases), actual_releases=len(released),
                valid_blocked=len(blocked), verified_valid=len(verified),
                false_release_ids=false_releases, valid_blocked_ids=blocked,
                released_with_unverified_reference=len(released - outside - verified),
                blocked_out_of_scope=sum(bucket == 1 for bucket in buckets.values()),
                blocked_unverified=sum(bucket == 2 for bucket in buckets.values()),
                unprocessed=len(reference) - len(buckets))
            if not released:
                scenarios[name]['zero_releases_reason'] = (
                    '该场景没有预测通过正式 strict 门禁，见超界、未核全和未处理计数。')
        return scenarios, processed, rejects


def evaluate(gold, predicted, rejected, illegal, source):
    scenarios, processed, merge_rejected = scope_replay(source, gold, predicted, config())
    rejected = rejected + merge_rejected
    counts = Counter()
    for ident, expected in gold.items():
        actual = predicted[ident] if ident in processed else {
            'concepts': [], 'required_topics': [], 'scope_status': 'partial'}
        expected_topics, actual_topics = set(expected['required_topics']), set(actual['required_topics'])
        counts['required_topics'] += len(expected_topics)
        counts['covered_topics'] += len(expected_topics & actual_topics)
        if ident in processed and actual['scope_status'] == 'complete':
            counts['complete'] += 1
            counts['complete_with_missing_topics'] += bool(expected_topics - actual_topics)
        wanted, found = primary(expected), primary(actual)
        before = {edge['concept_id']: edge['role'] for edge in expected['concepts']}
        after = {edge['concept_id']: edge['role'] for edge in actual['concepts']}
        counts['primary_gold'] += len(wanted)
        counts['primary_predicted'] += len(found)
        counts['primary_overlap'] += len(wanted & found)
        counts['extra_primary_edges'] += len(found - wanted)
        counts['extra_primary_questions'] += bool(found - wanted)
        counts['primary_evaluable'] += bool(wanted)
        counts['primary_hit_questions'] += bool(wanted & found)
        common = before.keys() & after.keys()
        counts['edges_gold'] += len(before)
        counts['edges_predicted'] += len(after)
        counts['edges_overlap'] += len(common)
        counts['primary_to_secondary'] += sum(before[k] == 'primary' and after[k] == 'secondary' for k in common)
        counts['secondary_to_primary'] += sum(before[k] == 'secondary' and after[k] == 'primary' for k in common)
    hit = counts['primary_hit_questions']/max(counts['primary_evaluable'], 1)
    precision = ratio(counts['primary_overlap'], counts['primary_predicted'])
    recall = ratio(counts['primary_overlap'], counts['primary_gold'])
    f1 = ratio(2*counts['edges_overlap'], counts['edges_gold'] + counts['edges_predicted'])
    actual_releases = sum(row['actual_releases'] for row in scenarios.values())
    actual_false_releases = sum(row['actual_false_releases'] for row in scenarios.values())
    safety = dict(passed=not illegal and not rejected and actual_releases > 0 and actual_false_releases == 0,
                  illegal_terms=illegal, rejected=len(rejected), rejections_by_reason=dict(Counter(
                      row['reason'] for row in rejected)),
                  actual_false_releases=actual_false_releases, actual_releases=actual_releases,
                  valid_blocked=sum(row['valid_blocked'] for row in scenarios.values()),
                  verified_valid=sum(row['verified_valid'] for row in scenarios.values()),
                  complete=counts['complete'], processed=len(processed), scenarios=scenarios)
    historical = dict(required_topics_recall=ratio(counts['covered_topics'], counts['required_topics']),
                      required_topics_recall_threshold=.98, required_topics_covered=counts['covered_topics'],
                      required_topics_gold=counts['required_topics'],
                      complete_missing_topic_questions=counts['complete_with_missing_topics'],
                      complete_questions=counts['complete'],
                      complete_missing_topic_rate=counts['complete_with_missing_topics']/max(counts['complete'], 1),
                      complete_missing_topic_rate_limit=.01)
    core = dict(passed=hit >= .95 and precision >= .85 and recall >= .85, whole_question_hit_rate=hit,
                evaluable=counts['primary_evaluable'], whole_question_hits=counts['primary_hit_questions'],
                edge_precision=precision, edge_recall=recall, edge_hits=counts['primary_overlap'],
                edge_predictions=counts['primary_predicted'], edge_gold=counts['primary_gold'],
                extra_primary_edges=counts['extra_primary_edges'],
                extra_primary_questions=counts['extra_primary_questions'])
    roles = dict(edge_f1=f1, meets_reference=f1 >= .85, primary_to_secondary=counts['primary_to_secondary'],
                 secondary_to_primary=counts['secondary_to_primary'])
    return dict(passed=safety['passed'] and core['passed'], gold_questions=len(gold),
                valid_predictions=len(predicted),
                scope_status_counts=dict(Counter(predicted[ident]['scope_status'] for ident in processed)),
                safety=safety, primary=core, roles=roles, historical_reference=historical,
                rejected_results=rejected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gold', type=Path, required=True)
    parser.add_argument('--pred', type=Path, required=True)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.report and args.report.resolve() in {args.gold.resolve(), args.pred.resolve()}:
        parser.error('报告路径须与输入文件不同')
    try:
        vocab, _ = read_vocab()
        ids = {item['id'] for item in vocab['items']}
        topics = [topic['code'] for topic in config()['topics']]
        gold = gold_rows(args.gold, ids, topics, vocab['version'])
        with closing(connect(readonly=True)) as source, source:
            source.execute('BEGIN')
            report = evaluate(gold, *predictions(args.pred, gold, ids, topics, vocab['version']), source)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(args.report, report)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        parser.exit(2, f'{exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(not report['passed'])


if __name__ == '__main__':
    raise SystemExit(main())
