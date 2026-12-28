"""Maintain student profiles, record per-question results, and find practice candidates."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timezone
from functools import cache
import json
from pathlib import Path
import sqlite3

from check_pack import PackError, _history, allocate, family_reuse, resolve_pack_scope
from init_db import (DB, ROOT, config, connect, ensure_pack_schema, ensure_student_schema,
                     history_coverage, main_db_path, student_upgrade_needed)
from pack_lock import read_json
from query_bank import check_selected_questions, resolve_query_spec
from student_events import StudentError, add_note, apply_event, record_rows, set_alias
from student_performance import TITLE, mastery, photo_clues, primary_concept, progress_scope, resolve_existing_student
from profile_rules import RATED_SQL, get_active_rubric_version

PROFILE_FIELDS = ('grade', 'level', 'progress', 'target', 'notes')
STATUSES = ('correct', 'partial', 'wrong', 'ungraded')
DIMENSIONS = dict(info='提取', insight='破题', integration='整合', execution='执行')


def required_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('学生、卷号和题号须为非空文本')
    return value.strip()


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def upsert(db, args, *, before_write=None):
    no_legacy = getattr(args, 'no_legacy_history', False)
    try:
        args.student = resolve_existing_student(db, args.student)
    except StudentError as exc:
        if exc.code != 'STUDENT_UNRESOLVED':
            raise
    fields = {key: getattr(args, key) for key in PROFILE_FIELDS if getattr(args, key) is not None}
    if no_legacy:
        coverage = history_coverage(db, args.student)
        if coverage['status'] == 'unknown' and not coverage['sources']:
            fields['history_status'] = 'complete'
    existing = db.execute('SELECT * FROM students WHERE student=?', (args.student,)).fetchone()
    if existing and all(existing[key] == value for key, value in fields.items()):
        return dict(existing)
    if before_write:
        before_write()
    fields['updated_at'] = timestamp()
    columns = ','.join(fields)
    setters = ','.join(f'{key}=excluded.{key}' for key in fields)
    marks = ','.join('?' for _ in fields)
    db.execute(f'INSERT INTO students(student,{columns}) VALUES (?,{marks}) '
               f'ON CONFLICT(student) DO UPDATE SET {setters}', (args.student, *fields.values()))
    return dict(db.execute('SELECT * FROM students WHERE student=?', (args.student,)).fetchone())


def read_results(args):
    if args.csv:
        with args.csv.open(encoding='utf-8-sig', newline='') as handle:
            return list(csv.DictReader(handle))
    if args.file:
        text = args.file.read_text(encoding='utf-8-sig')
        if args.file.suffix.lower() == '.jsonl':
            return [json.loads(line) for line in text.splitlines() if line.strip()]
        if args.file.suffix.lower() != '.json':
            raise ValueError('--file 须为 .json 或 .jsonl')
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    row = dict(student=args.student, paper_number=args.paper, question_id=args.id, score=args.score,
               max_score=args.max_score, status=args.status, error_reason=args.reason)
    for key in ('reviewed', 'error_type', 'assistance'):
        if getattr(args, key) is not None:
            row[key] = getattr(args, key)
    return [row]


def stats(rows):
    counts = Counter(row['status'] for row in rows)
    graded = len(rows) - counts['ungraded']
    scored = [r for r in rows if r['status'] != 'ungraded' and r['score'] is not None and r['max_score']]
    return dict(samples=len(rows), graded=graded, scored=len(scored), correct=counts['correct'],
                partial=counts['partial'], wrong=counts['wrong'], ungraded=counts['ungraded'],
                accuracy=counts['correct']/graded if graded else None,
                mean_score_rate=sum(r['score']/r['max_score'] for r in scored)/len(scored) if scored else None,
                score_rate=sum(r['score'] for r in scored)/sum(r['max_score'] for r in scored) if scored else None)


PROFILE_JOIN = """LEFT JOIN question_profiles p
    ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=?"""
DIFFICULTY = f"CASE WHEN q.status='ready' AND {RATED_SQL} THEN p.overall_level ELSE '未评级/缺画像' END"


def recent_events(db, student):
    if db.execute('PRAGMA table_info(student_events)').fetchone() is None:
        return []
    events = []
    for row in db.execute("""
        SELECT * FROM student_events WHERE student=?
        ORDER BY julianday(occurred_at) DESC, occurred_at DESC, julianday(created_at) DESC,
                 created_at DESC,event_id DESC LIMIT 5
    """, (student,)):
        event = dict(row)
        payload = event.pop('structured_json')
        events.append(event | dict(payload=json.loads(payload) if payload is not None else None))
    return events


def show(db, student):
    version = get_active_rubric_version(db)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    name_queries = [f'SELECT student FROM {table}' for table in ('students', 'student_history', 'student_results')
                    if table in tables]
    names = [resolve_existing_student(db, student)] if student else (
        [row[0] for row in db.execute(' UNION '.join(name_queries) + ' ORDER BY student')] if name_queries else [])
    topics = [topic['code'] for topic in config()['topics']]
    output = []
    for name in names:
        profile = (db.execute('SELECT * FROM students WHERE student=?', (name,)).fetchone()
                   if 'students' in tables else None)
        aliases = [row[0] for row in db.execute('SELECT alias FROM student_aliases WHERE student=? ORDER BY alias',
                                               (name,))] if 'student_aliases' in tables else []
        history = dict(db.execute(f"""
            SELECT {DIFFICULTY},count(*) FROM student_history h
            JOIN questions q ON q.id=h.question_id {PROFILE_JOIN}
            WHERE h.student=? GROUP BY 1 ORDER BY 1
        """, (version, name))) if 'student_history' in tables else {}
        rows = db.execute(f"""
            SELECT r.status,r.score,r.max_score,{DIFFICULTY} AS difficulty FROM student_results r
            JOIN questions q ON q.id=r.question_id {PROFILE_JOIN} WHERE r.student=?
        """, (version, name)).fetchall() if 'student_results' in tables else []
        groups = defaultdict(list)
        for row in rows:
            groups[row['difficulty']].append(row)
        progress = progress_scope(db, name)
        known = {r[0]: r[1] for r in db.execute('SELECT topic_code,status FROM student_progress WHERE student=?',
                                               (name,))} if 'student_progress' in tables else {}
        progress['not_taught'] = [topic for topic in topics if known.get(topic) == 'not_taught']
        progress['unknown_topics'] = [topic for topic in topics if topic not in known]
        performance = mastery(db, name, version)
        output.append(dict(student=name, profile=dict(profile) if profile else None, aliases=aliases,
                           progress=progress, mastery=performance, recent_events=recent_events(db, name),
                           photo_clues=photo_clues(db, name),
                           query_conditions=performance['query_conditions'], history_coverage=history_coverage(db, name),
                           history_count=sum(history.values()), history_by_difficulty=history,
                           result_count=len(rows), rubric_version=version,
                           results_by_difficulty={key: stats(groups[key]) for key in sorted(groups)}, **stats(rows)))
    return output[0] if student else output


def recommendations(db, student, conditions, limit, version, history_policy):
    allowed, basis = resolve_pack_scope(db, student, {}, rubric_version=version)
    coverage, used, families = _history(db, dict(student=student, history_policy=history_policy))
    scope = dict(allowed_topics=allowed, scope_mode='strict')
    context = dict(**scope, scope_basis=basis, history_coverage=coverage,
                   history_note='仅排除已知历史'
                   if coverage['status'] != 'complete' or history_policy == 'known-only' else None)
    if not conditions:
        return [], context

    concepts = [condition['filters']['concept'][0] for condition in conditions
                if condition.get('source') != 'photo' and 'concept' in condition['filters']]
    photo_concepts = [condition['filters']['concept'][0] for condition in conditions
                      if condition.get('source') == 'photo']
    topics = {condition['filters']['topic'][0] for condition in conditions if 'topic' in condition['filters']}
    skills = {condition['filters']['skill'] for condition in conditions if 'skill' in condition['filters']}
    concept_order = {ident: index for index, ident in enumerate(concepts)}
    photo_order = {ident: index for index, ident in enumerate(photo_concepts)}
    query = resolve_query_spec(scope, rubric_version=version, conn=db)
    # Only load details for possible matches. The shared query still checks eligibility,
    # and primary_concept below decides which links count as evidence.
    possible = set()
    if (concepts or photo_concepts) and db.execute('PRAGMA table_info(question_concepts)').fetchone():
        possible.update(row[0] for row in db.execute("""
            SELECT question_id FROM question_concepts
            WHERE role='primary' AND concept_id IN (SELECT value FROM json_each(?))
        """, (json.dumps(concepts + photo_concepts),)))
    if topics:
        possible.update(row[0] for row in db.execute("""
            SELECT id FROM questions WHERE topic_code IN (SELECT value FROM json_each(?))
        """, (json.dumps(sorted(topics)),)))
    if skills:
        possible.update(row[0] for row in db.execute("""
            SELECT question_id FROM question_profiles WHERE part_id='' AND rubric_version=?
            AND EXISTS (SELECT 1 FROM json_each(skill_tags_json) WHERE value IN (SELECT value FROM json_each(?)))
        """, (version, json.dumps(sorted(skills)))))
    available = check_selected_questions(db, query, sorted(possible - used))['items']
    ranked = []
    for row in available:
        tags = json.loads(row['skill_tags_json'] or '[]')
        links = {link['id'] for link in row['concepts'] if primary_concept(link)}
        matched_concepts = sorted(links & concept_order.keys(), key=concept_order.get)
        matched_photo = sorted(links & photo_order.keys(), key=photo_order.get)
        matched_topic = row['topic_code'] if row['topic_code'] in topics else None
        matched_skills = sorted(set(tags) & skills)
        match_count = len(matched_concepts) + len(matched_skills) + bool(matched_topic)
        if not match_count and not matched_photo:
            continue
        if match_count:
            index = concept_order[matched_concepts[0]] if matched_concepts else len(concepts)
            rank = (0, index, -match_count, row['id'])
        else:
            rank = (1, photo_order[matched_photo[0]], -len(matched_photo), row['id'])
        item = {key: row[key] for key in ('id', 'family_id', 'topic_code', 'topic_name',
                                         'question_type', 'rubric_version')}
        item.update(skill_tags=tags, matched_topic=matched_topic, matched_skills=matched_skills,
                    matched_concepts=matched_concepts)
        if matched_photo:
            item['matched_photo_concepts'] = matched_photo
        ranked.append((rank, item))
    candidates = {item['id']: item for _, item in sorted(ranked)}
    selected, opened = allocate([dict(id='practice', count=limit)], {'practice': list(candidates.values())},
                                families, family_policy='prefer_distinct')
    items = [candidates[ident] for ident in selected['practice']]
    context['family_reuse'] = family_reuse(items, families, opened)
    return items, context


def weakness(db, args):
    version = get_active_rubric_version(db)
    topics, skills = defaultdict(list), defaultdict(list)
    difficulty = defaultdict(list)
    dimensions = {key: defaultdict(list) for key in DIMENSIONS}
    errors = []
    has_results = db.execute('PRAGMA table_info(student_results)').fetchone() is not None
    rows = db.execute(f'''
        SELECT r.*,q.topic_code,p.skill_tags_json,p.info,p.insight,p.integration,p.execution,
               {DIFFICULTY} AS difficulty
        FROM student_results r JOIN questions q ON q.id=r.question_id {PROFILE_JOIN}
        WHERE r.student=? ORDER BY r.paper_number,r.question_id
    ''', (version, args.student)) if has_results else ()
    for row in rows:
        topics[row['topic_code']].append(row)
        difficulty[row['difficulty']].append(row)
        for tag in set(json.loads(row['skill_tags_json'] or '[]')):
            skills[tag].append(row)
        for key in DIMENSIONS:
            if row[key] is not None:
                dimensions[key][row[key]].append(row)
        if row['status'] in ('wrong', 'partial') and not row['reviewed']:
            errors.append({key: row[key] for key in ('paper_number', 'question_id', 'status', 'error_reason')})
    def summarize(groups):
        return {key: stats(groups[key]) for key in sorted(groups)}
    result = dict(student=args.student, rubric_version=version, topics=summarize(topics), skills=summarize(skills),
                  results_by_difficulty=summarize(difficulty),
                  dimensions={key: summarize(buckets) for key, buckets in dimensions.items()},
                  unreviewed=errors, photo_clues=photo_clues(db, args.student))
    if args.recommend:
        evidence = mastery(db, args.student, version)
        photo = result['photo_clues']
        conditions = evidence['query_conditions'] + [
            dict(filters={'concept': [ident], 'role': 'primary'}, source='photo',
                 count=photo['primary'][ident]['count'], evidence=photo['primary'][ident]['latest'])
            for ident in sorted(photo['primary'], key=lambda ident: (-photo['primary'][ident]['count'], ident))
        ]
        result['query_conditions'] = conditions
        result['recommendations'], result['recommendation_context'] = recommendations(
            db, args.student, conditions, args.limit, version, args.history_policy)
        if photo['total']:
            result['recommendation_context']['photo_dedup_note'] = '库外照片题的精确避重未核实'
    return result


def rate(value):
    return '—' if value is None else f'{value:.1%}'


def print_mastery(result):
    def summary(row):
        return (f"按题平均得分率 {rate(row['score_rate'])}，"
                f"计分合计 {row['earned']:g}/{row['possible']:g}，"
                f"{row['scored_questions']}/{row['distinct_questions']} 道可评分，"
                f"重复 {row['repeat_count']}，无分值部分完成 {row['partial_without_score']}")

    print(f"\n## {TITLE}\n")
    if result['sample_insufficient']:
        print('独立可评分题少于 3 道，主统计样本不足。')
    labels = dict(independent='独立作答', assisted='辅助后作答', unknown='辅助情况未知')
    for kind, item in result['groups'].items():
        print(f"- {labels[kind]} · {summary(item)}")
    for ident, item in result['concepts'].items():
        line = '；'.join(f'{labels[kind]} {summary(group)}' for kind, group in item['groups'].items()
                        if group['records'])
        sample = ' · 独立主统计样本不足' if item['sample_insufficient'] else ''
        shared = ' · 含共享证据' if any(row['shared_evidence'] for group in item['groups'].values()
                                      for row in group['evidence']) else ''
        print(f"- {item['name']}（{ident}）· {line}{sample}{shared}")
    if result['ranked_concepts']:
        names = [result['concepts'][ident]['name'] for ident in result['ranked_concepts']]
        print('独立作答按题平均得分率由低到高 · ' + '、'.join(names))
    if result['coverage_gaps']:
        print('可信主考点覆盖缺口 · ' + '、'.join(row['question_id'] for row in result['coverage_gaps']))
    if result['recent_results']:
        print('\n### 最近作答\n')
        for row in result['recent_results']:
            score = f" · {row['score']:g}/{row['max_score']:g}" if None not in (row['score'], row['max_score']) else ''
            print(f"- {row['paper_number']} · {row['question_id']} · {labels[row['assistance']]} · {row['status']}{score}")


def print_photo_clues(summary):
    if not summary['total']:
        return
    print(f"\n## 照片错题线索 · {summary['total']} 题\n")
    for role, label in (('primary', '主考点'), ('secondary', '辅项')):
        entries = sorted(summary[role].items(), key=lambda pair: (-pair[1]['count'], pair[0]))
        print(f"- {label} {len(entries)} 项")
        for ident, entry in entries[:3]:
            latest = entry['latest']
            reason = latest['error_reason'] or latest['error_type']
            print(f"  - {entry.get('name', ident)} · {entry['count']} 次 · {latest['locator']} · {reason} · "
                  f"{latest['evidence']}（{latest['event_id']}）")
    uncertain = summary['uncertain']
    print(f"- 待核 {len(uncertain)} 题")
    for item in uncertain[:3]:
        print(f"  - {item['locator']} · {item['stem_summary']} · {item['error_reason'] or item['error_type']} · "
              f"{item['evidence']}（{item['event_id']}）")


def print_text(command, result):
    if command == 'upsert':
        print(f"已保存 {result['student']} 的档案")
    elif command == 'record':
        print(f"已处理 {result['records']} 条逐题成绩")
    elif command == 'mastery':
        print(f"# {result['student']}\n")
        print_mastery(result)
    elif command == 'migrate-history':
        print(f"{result['mode']} · {result['report']}")
        for source, counts in result['sources'].items():
            print(f"  {source} · 用题 {counts['history_count']} · 成绩 {counts['result_count']} · "
                  f"新增 {counts['inserted']} · 已有 {counts['existing']} · 未决 {counts['unresolved']}")
        for student, coverage in result['students'].items():
            print(f"  {student} · {coverage['status']}")
    elif command == 'show':
        for row in result if isinstance(result, list) else [result]:
            print(f"# {row['student']}\n")
            profile = row['profile']
            details = ' · '.join(profile[key] for key in PROFILE_FIELDS if profile[key]) if profile else '未建档'
            if details:
                print(details)
            if row['aliases']:
                print('别名 · ' + '、'.join(row['aliases']))
            progress = row['progress']
            for label, key in (('明确已授', 'allowed_topics'), ('明确未授', 'not_taught'), ('未知', 'unknown_topics')):
                print(f"{label} · {'、'.join(progress[key]) or '无'}")
            if progress['up_to']:
                print(f"连续已授至 {progress['up_to']}")
            print(f"历史用题 {row['history_count']} · 成绩 {row['result_count']} · 难度解释 {row['rubric_version']}")
            print(f"原成绩摘要 · 正确率 {rate(row['accuracy'])} · 得分率 {rate(row['score_rate'])}")
            coverage = row['history_coverage']
            print(f"旧档覆盖 {coverage['status']} · 未决 {coverage['unresolved_count']}")
            for key, count in row['history_by_difficulty'].items():
                print(f"- {key} · 历史用题 {count}")
            print_mastery(row['mastery'])
            print_photo_clues(row['photo_clues'])
            print('\n## 最近事件\n')
            for event in row['recent_events']:
                print(f"- {event['occurred_at']} · {event['kind']} · {event['source']} · {event['event_id']}"
                      + (f" · {event['raw_text']}" if event['raw_text'] else ''))
                payload = event['payload'] or {}
                for item in payload.get('observations', []):
                    print(f"  - 观察 · {item.get('question_id', '')} · {item['status']} · {item['assistance']} · "
                          f"{item.get('evidence', '')}")
            if not row['recent_events']:
                print('无')
            if row['query_conditions']:
                print('\n## 查询条件\n')
                for condition in row['query_conditions']:
                    print('- ' + json.dumps(condition['filters'], ensure_ascii=False))
    elif command != 'weakness':
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        def groups(title, rows):
            for key, row in rows.items():
                print(f"{title} {key}  样本 {row['samples']} · 错 {row['wrong']} · 半对 {row['partial']} · "
                      f"平均得分率 {rate(row['mean_score_rate'])}")
        print('难度解释', result['rubric_version'])
        groups('难度', result['results_by_difficulty'])
        groups('板块', result['topics'])
        groups('技能', result['skills'])
        for key, label in DIMENSIONS.items():
            groups(label, result['dimensions'][key])
        print('未订正题', '、'.join(sorted({r['question_id'] for r in result['unreviewed']})) or '无')
        print_photo_clues(result['photo_clues'])
        if 'recommendations' in result:
            context = result['recommendation_context']
            print(' · '.join(filter(None, ('推荐题', context['history_note'], context.get('photo_dedup_note')))))
            reuse = context.get('family_reuse')
            if reuse and (reuse['historical_count'] or reuse['repeated_count']):
                print(f"同族复用 · 历史 {reuse['historical_count']} 题 · 本次 {reuse['repeated_count']} 题")
            for row in result['recommendations']:
                print(f"  {row['id']}  {row['topic_code']} {row['topic_name']} · {row['question_type']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name, help_text in (('upsert', '建档或更新'), ('show', '查看档案、进度和事件'),
                            ('record', '记录逐题成绩'), ('weakness', '查看薄弱项'),
                            ('alias', '登记学生别名'), ('note', '保存原话'),
                            ('ingest', '校验并入账结构化事实'), ('mastery', TITLE),
                            ('export', '导出学生数据'), ('import', '导入学生数据')):
        command = commands.add_parser(name, help=help_text)
        command.add_argument('--json', action='store_true')
        if name not in ('ingest', 'import'):
            command.add_argument('--student', required=name not in ('show', 'record'))
        if name == 'upsert':
            command.add_argument('--no-legacy-history', action='store_true', help='明确该生没有待迁旧来源')
            for key in PROFILE_FIELDS:
                command.add_argument('--'+key)
        elif name == 'record':
            files = command.add_mutually_exclusive_group()
            files.add_argument('--file', type=Path)
            files.add_argument('--csv', type=Path)
            for key in ('paper', 'id', 'score', 'max-score', 'reason', 'error-type'):
                command.add_argument('--'+key)
            command.add_argument('--status', choices=STATUSES)
            command.add_argument('--reviewed', nargs='?', const='1', choices=('0', '1'))
            command.add_argument('--assistance', choices=('independent', 'assisted', 'unknown'))
        elif name == 'weakness':
            command.add_argument('--recommend', action='store_true')
            command.add_argument('--limit', type=int, default=10)
            command.add_argument('--history-policy', choices=('strict', 'known-only'), default='strict')
        elif name == 'alias':
            command.add_argument('--alias', required=True)
        elif name == 'note':
            command.add_argument('--text', required=True)
            command.add_argument('--source', choices=('teacher', 'photo'), default='teacher')
            command.add_argument('--event-id')
            command.add_argument('--occurred-at')
            command.add_argument('--kind', choices=('note', 'correction'), default='note')
            command.add_argument('--corrects-event')
        elif name in ('ingest', 'import'):
            command.add_argument('--file', type=Path, required=True)
            if name == 'ingest':
                command.add_argument('--event', required=True)
        elif name == 'export':
            command.add_argument('--out', type=Path)
    migration = commands.add_parser('migrate-history', help='预演或导入旧用题历史和成绩')
    migration.add_argument('--source', type=Path, required=True)
    migration.add_argument('--report', type=Path, required=True)
    migration.add_argument('--mapping', type=Path)
    migration.add_argument('--json', action='store_true')
    mode = migration.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'migrate-history':
            from history_migration import migrate_history, read_only

            if not DB.is_file():
                raise ValueError(f'目标库不存在 {DB}')
            context = closing(connect()) if args.apply else read_only(DB)
            with context as db, db:
                result = migrate_history(db, database=DB, root=ROOT, source=args.source,
                                         mapping=args.mapping, report=args.report, apply=args.apply)
        else:
            result = run_profile_command(args)
        if args.command == 'export' and args.out:
            with args.out.open('x', encoding='utf-8') as handle:
                json.dump(result, handle, ensure_ascii=False, indent=2)
                handle.write('\n')
            result = dict(student=result['student'], counts=result['counts'], file=str(args.out))
    except (StudentError, PackError) as exc:
        details = dict(exc.details) | {'message': str(exc)}
        if isinstance(exc, StudentError):
            details['code'] = exc.code
        if args.json:
            print(json.dumps(details, ensure_ascii=False, indent=2))
            return 2
        parser.error(f"{details['code']} · {details['message']}")
    except (ValueError, OSError, csv.Error, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.json or (args.command == 'migrate-history' and args.dry_run):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_text(args.command, result)
    return 2 if args.command == 'import' and result['status'] == 'conflict' else 0


def run_profile_command(args):
    if getattr(args, 'student', None) is not None:
        args.student = required_text(args.student)
    if args.command == 'record':
        single = [args.student, args.paper, args.id, args.status, args.score,
                  args.max_score, args.reason, args.reviewed, args.error_type, args.assistance]
        if args.file or args.csv:
            if any(v is not None for v in single):
                raise ValueError('文件导入不可同时传入单题参数')
        else:
            if any(v is None for v in single[:4]):
                raise ValueError('单题须提供 --student、--paper、--id 和 --status')
            args.reason = args.reason or ''
    command = args.command
    readonly = command in ('show', 'weakness', 'mastery', 'export')
    if command == 'weakness' and args.limit < 1:
        raise ValueError('--limit 须为正整数')
    if command == 'import':
        payload = read_json(args.file)
    with closing(connect(readonly=readonly)) as db, db:
        db.execute('BEGIN' if readonly else 'BEGIN IMMEDIATE')
        if not readonly:
            from history_migration import backup_database
            database = main_db_path(db)

            @cache
            def before_write():
                backup_database(database)

            # Reserve the writer first. A schema migration may acquire an exclusive lock.
            upgrade = student_upgrade_needed(db, packs=command == 'import')
            if upgrade:
                before_write()
                ensure_student_schema(db)
                if command == 'import':
                    ensure_pack_schema(db)
        if command == 'show':
            return show(db, args.student)
        if command == 'weakness':
            args.student = resolve_existing_student(db, args.student)
            return weakness(db, args)
        if command == 'mastery':
            return mastery(db, resolve_existing_student(db, args.student), get_active_rubric_version(db))
        if command == 'upsert':
            return upsert(db, args, before_write=before_write)
        if command == 'record':
            return record_rows(db, read_results(args), before_write=before_write)
        if command == 'alias':
            return set_alias(db, student=args.student, alias=args.alias, before_write=before_write)
        if command == 'note':
            return add_note(db, student=args.student, text=args.text, event_id=args.event_id,
                            occurred_at=args.occurred_at, kind=args.kind, corrects_event_id=args.corrects_event,
                            source=args.source, before_write=before_write)
        if command == 'ingest':
            return apply_event(db, args.event, read_json(args.file), before_write=before_write)
        if command == 'export':
            from student_transfer import export_student

            return export_student(db, resolve_existing_student(db, args.student), root=ROOT)
        from student_transfer import import_student

        result = import_student(db, payload, database=database, root=ROOT, backup_created=upgrade)
        if result['status'] == 'conflict':
            db.rollback()
        return result


if __name__ == '__main__':
    raise SystemExit(main())
