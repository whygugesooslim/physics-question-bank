"""Sync the controlled vocabulary and reconcile rule-based question links."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import unicodedata
from uuid import uuid4

from card_store import atomic_json
from profile_rules import get_active_rubric_version
from init_db import CONFIDENCE_RANK, DB, ROOT, config, connect, ensure_concept_tables, json_line

DIMENSIONS = ('concept', 'model', 'method')
VOCAB = ROOT / 'config/concepts.json'
NEGATION = re.compile(r'(?:非|不满足|不遵循|不适用|不符合)$')
TABLE_KEYS = {'question_concepts': ('question_id', 'concept_id'),
              'question_concept_scopes': ('question_id',)}
ROLE_RANK = {'prereq': 0, 'secondary': 1, 'primary': 2}


def normalize(value):
    return ''.join(unicodedata.normalize('NFKC', value).casefold().split())


def read_vocab(path=VOCAB):
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data.get('version'), str) or not data['version'].strip():
        raise ValueError('词表须有非空 version')
    items = data.get('items')
    if not isinstance(items, list):
        raise ValueError('词表 items 须为数组')
    topics = {topic['code'] for topic in config()['topics']}
    lookup = {}
    for item in items:
        ident, name, dimension = (item[key] for key in ('id', 'name', 'dimension'))
        topic, curriculum = item.get('topic_code'), item.get('curriculum_topic')
        if dimension not in DIMENSIONS or topic not in topics | {None}:
            raise ValueError(f'{ident} 的维度或板块无效')
        if dimension == 'concept' and topic is None:
            raise ValueError(f'{ident} 缺少考点板块')
        experiment = dimension == 'concept' and topic == 'P17'
        if (experiment and ('curriculum_topic' not in item or curriculum not in (topics - {'P17'}) | {None})
                or (not experiment and curriculum is not None)):
            raise ValueError(f'{ident} 的随章板块无效')
        if not isinstance(item.get('definition', ''), str) or not isinstance(item.get('aliases'), list):
            raise ValueError(f'{ident} 的定义或别名格式无效')
        for label in (ident, name, *item['aliases']):
            key = normalize(label) if isinstance(label, str) else ''
            if not key or key in lookup:
                previous = lookup[key]['id'] if key in lookup else '空值'
                raise ValueError(f'词表名称冲突 {label!r}（{previous}、{ident}）')
            lookup[key] = item
    replacements = data.get('replaced_by', {})
    ids = {item['id'] for item in items}
    if not isinstance(replacements, dict) or any(
        not old.strip() or old in ids or not isinstance(new, str) or new not in ids
        for old, new in replacements.items()
    ):
        raise ValueError('replaced_by 须将退役 ID 直接映射到现行 ID')
    return data, lookup


def vocab_rows(data):
    return [(item['id'], item['name'], item['dimension'], item.get('topic_code'),
             item.get('curriculum_topic'), json_line(item['aliases']), item.get('definition', ''))
            for item in data['items']]


def sync_vocab(db, data):
    rows = vocab_rows(data)
    names = {row[0]: row[1] for row in rows}
    current = dict(db.execute('SELECT id,name FROM concepts'))
    retired = current.keys() - names.keys()
    replacements = data.get('replaced_by', {})
    if retired - replacements.keys():
        raise ValueError(f'退役词缺少 replaced_by：{sorted(retired - replacements.keys())}')
    # Release names before inserting replacement IDs or swapping standard names.
    db.executemany('UPDATE concepts SET name=? WHERE id=?',
                   [(f'@retired-{uuid4().hex}', ident) for ident, name in current.items()
                    if name != names.get(ident)])
    db.executemany('''
        INSERT INTO concepts(id,name,dimension,topic_code,curriculum_topic,aliases_json,definition)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,
        dimension=excluded.dimension, topic_code=excluded.topic_code, curriculum_topic=excluded.curriculum_topic,
        aliases_json=excluded.aliases_json, definition=excluded.definition
        WHERE (name,dimension,topic_code,curriculum_topic,aliases_json,definition) IS NOT
              (excluded.name,excluded.dimension,excluded.topic_code,excluded.curriculum_topic,
               excluded.aliases_json,excluded.definition)
    ''', rows)
    for old in sorted(retired):
        new = replacements[old]
        migrate_links(db, old, new)
        db.execute('DELETE FROM concepts WHERE id=?', (old,))
    if retired and db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('词表迁移后外键校验失败')
    return len(retired)


def migrate_links(db, old, new):
    for row in list(db.execute('SELECT * FROM question_concepts WHERE concept_id=?', (old,))):
        moved = dict(row, concept_id=new)
        existing = db.execute('SELECT * FROM question_concepts WHERE question_id=? AND concept_id=?',
                              (row['question_id'], new)).fetchone()
        if existing is not None:
            contenders = (dict(existing), moved)
            winner = max(contenders, key=lambda x: (CONFIDENCE_RANK[x['confidence']], ROLE_RANK[x['role']]))
            moved = dict(winner, role=max((x['role'] for x in contenders), key=ROLE_RANK.__getitem__))
        write_change(db, 'question_concepts', None, moved)
    db.execute('DELETE FROM question_concepts WHERE concept_id=?', (old,))
    db.execute("""
        INSERT INTO question_concept_rejections(question_id,concept_id,reason,reviewed_at)
        SELECT question_id,?,reason,reviewed_at FROM question_concept_rejections WHERE concept_id=?
        ON CONFLICT(question_id,concept_id) DO UPDATE SET
            reason=CASE
                WHEN question_concept_rejections.reason='' THEN excluded.reason
                WHEN excluded.reason='' OR excluded.reason=question_concept_rejections.reason
                THEN question_concept_rejections.reason
                ELSE question_concept_rejections.reason || char(10) || excluded.reason
            END,
            reviewed_at=max(question_concept_rejections.reviewed_at,excluded.reviewed_at)
    """, (new, old))
    db.execute('DELETE FROM question_concept_rejections WHERE concept_id=?', (old,))


def rule_matcher(lookup):
    # Match whole tags first. In descriptive tags, recognize longest specific phrases,
    # preserving separate matches (e.g. 动能定理和机械能守恒). Ignore generic short words.
    identifiers = {normalize(item['id']) for item in lookup.values()}
    phrases = sorted((word for word in lookup if len(word) >= 4 and word not in identifiers),
                     key=lambda word: (-len(word), word))
    pattern = re.compile('|'.join(map(re.escape, phrases))) if phrases else None

    def match(raw):
        tag = normalize(raw)
        if tag in lookup:
            return [lookup[tag]]
        if not pattern:
            return []
        return [lookup[m[0]] for m in pattern.finditer(tag) if not NEGATION.search(tag[:m.start()])]

    return match


def inferred_scope(topic, items):
    topics = {item.get('curriculum_topic') or item['topic_code']
              for item in items if item['dimension'] == 'concept'}
    if topic != 'P17' or not any(item['dimension'] == 'concept' and item['topic_code'] == 'P17'
                                  for item in items):
        topics.add(topic)
    return sorted(topics, key=lambda code: int(code[1:]))


def plan(db, data, lookup):
    items = {item['id']: item for item in data['items']}
    match = rule_matcher(lookup)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    by_question = defaultdict(dict)
    scopes, rejects = {}, set()
    if 'question_concepts' in tables:
        for row in db.execute('SELECT * FROM question_concepts'):
            by_question[row['question_id']][row['concept_id']] = dict(row)
        scopes = {row['question_id']: dict(row) for row in db.execute('SELECT * FROM question_concept_scopes')}
        rejects = {tuple(row) for row in db.execute('SELECT question_id,concept_id FROM question_concept_rejections')}
    rows = db.execute("""
        SELECT q.id,q.topic_code,p.skill_tags_json FROM questions q LEFT JOIN question_profiles p
        ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=?
        WHERE q.status='ready' ORDER BY q.id
    """, (get_active_rubric_version(db),))
    frequencies, counts = Counter(), Counter(dict.fromkeys(DIMENSIONS, 0))
    total = covered = 0
    changes = defaultdict(list)
    timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    for ident, topic, raw in rows:
        total += 1
        tags = json.loads(raw or '[]')
        matches = defaultdict(list)
        current = by_question[ident]
        scope_before = scopes.get(ident)
        # A completed closed-book annotation retires the provisional rule evidence.
        complete = scope_before and scope_before['scope_status'] == 'complete' and scope_before['input_hash']
        final = current if complete else {key: edge for key, edge in current.items() if edge['confidence'] != 'rule'}
        for tag in () if complete else tags:
            hits = match(tag)
            if not hits:
                frequencies[tag] += 1
            for item in hits:
                if (ident, item['id']) not in rejects and item['id'] not in final:
                    matches[item['id']].append(tag)
        for key, evidence in matches.items():
            item = items[key]
            primary = topic in (item.get('topic_code'), item.get('curriculum_topic')) or item.get('topic_code') is None
            final[key] = dict(question_id=ident, concept_id=key, role='primary' if primary else 'secondary',
                              scope='whole', confidence='rule', evidence=json_line(list(dict.fromkeys(evidence))))
        for key in sorted(current.keys() | final.keys()):
            before, after = current.get(key), final.get(key)
            if before != after:
                changes['question_concepts'].append(dict(before=before, after=after))
        linked_items = [items[key] for key in final if key in items]
        covered += bool(linked_items)
        counts.update(item['dimension'] for item in linked_items)
        if scope_before is None or scope_before['scope_status'] == 'unverified':
            after = dict(question_id=ident, scope_status='unverified',
                         required_topics_json=json_line(inferred_scope(topic, linked_items)),
                         input_hash=hashlib.sha256(json_line([topic, tags]).encode()).hexdigest(),
                         vocab_version=data['version'], updated_at=timestamp)
            if scope_before is None or scope_before != dict(after, updated_at=scope_before['updated_at']):
                changes['question_concept_scopes'].append(dict(before=scope_before, after=after))
    report = dict(ready=total, covered=covered, coverage_pct=round(100 * covered / total, 2) if total else 0,
                  by_dimension=dict(counts),
                  unmatched_skill_tags=[dict(tag=tag, count=count) for tag, count in
                                        sorted(frequencies.items(), key=lambda item: (-item[1], item[0]))[:50]],
                  changes={table: len(changes[table]) for table in TABLE_KEYS})
    return changes, report


def write_change(db, table, before, after):
    keys = TABLE_KEYS[table]
    if after is None:
        db.execute(f'DELETE FROM {table} WHERE ' + ' AND '.join(f'{key}=?' for key in keys),
                   [before[key] for key in keys])
        return
    columns = list(after)
    updates = ','.join(f'{key}=excluded.{key}' for key in columns if key not in keys)
    db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
               f"ON CONFLICT ({','.join(keys)}) DO UPDATE SET {updates}", list(after.values()))


def apply(db, data, lookup):
    if {tuple(row) for row in db.execute('SELECT * FROM concepts')} != set(vocab_rows(data)):
        raise ValueError('数据库词表与配置不同，请先运行 --sync-vocab')
    changes, report = plan(db, data, lookup)
    snapshot = None
    if any(changes.values()):
        folder = ROOT / 'shards/_snapshots'
        folder.mkdir(parents=True, exist_ok=True)
        snapshot = folder / f'build_concepts-{uuid4().hex}.json'
        atomic_json(snapshot, dict(version=1, database=str(DB.resolve()), changes=changes))
        for table in TABLE_KEYS:
            for change in changes[table]:
                write_change(db, table, change['before'], change['after'])
    return dict(report, snapshot=str(snapshot) if snapshot else None)


def rollback(db, snapshot):
    payload = json.loads(snapshot.read_text(encoding='utf-8'))
    if payload.get('version') != 1 or payload.get('database') != str(DB.resolve()):
        raise ValueError('快照版本或目标数据库不匹配')
    restored = Counter(dict.fromkeys(TABLE_KEYS, 0))
    for table, keys in TABLE_KEYS.items():
        for change in payload['changes'][table]:
            before, after = change['before'], change['after']
            identity = tuple((before or after)[key] for key in keys)
            current = db.execute(f'SELECT * FROM {table} WHERE ' + ' AND '.join(f'{key}=?' for key in keys),
                                 identity).fetchone()
            current = dict(current) if current is not None else None
            if current == before:
                continue
            if current != after:
                raise ValueError(f'记录已被后续更新，整批回滚取消：{table} {identity}')
            if table == 'question_concepts' and before is not None and db.execute(
                'SELECT 1 FROM question_concept_rejections WHERE question_id=? AND concept_id=?', identity
            ).fetchone():
                raise ValueError(f'关联已被人工否决，整批回滚取消：{identity}')
            write_change(db, table, after, before)
            restored[table] += 1
    return dict(restored=dict(restored), snapshot=str(snapshot))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--sync-vocab', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--rollback', type=Path, metavar='SNAPSHOT')
    args = parser.parse_args()
    if not DB.is_file():
        parser.error(f'主库不存在：{DB}')
    try:
        with closing(connect(readonly=args.dry_run)) as db, db:
            db.execute('BEGIN' if args.dry_run else 'BEGIN IMMEDIATE')
            if args.rollback:
                report = rollback(db, args.rollback)
            else:
                data, lookup = read_vocab()
                if args.dry_run:
                    _, report = plan(db, data, lookup)
                else:
                    ensure_concept_tables(db)
                    if args.sync_vocab:
                        migrated = sync_vocab(db, data)
                        report = dict(version=data['version'], items=len(data['items']), migrated_ids=migrated)
                    else:
                        report = apply(db, data, lookup)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
