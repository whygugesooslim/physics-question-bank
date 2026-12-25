"""Summarize per-question evidence without mixing assistance groups."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from math import isfinite

from student_events import StudentError, resolve_student, taught_scope

ASSISTANCE = ('independent', 'assisted', 'unknown')
TITLE = '主考点作答表现与薄弱线索'


def resolve_existing_student(db, student):
    """Recognize older canonical keys that predate the students profile row."""
    try:
        name = resolve_student(db, student)
    except StudentError as exc:
        if exc.code != 'STUDENT_UNRESOLVED':
            raise
        name, error = None, exc
    if name == student:
        return name
    for table in ('student_history', 'student_results'):
        if (db.execute(f'PRAGMA table_info({table})').fetchone() is not None
                and db.execute(f'SELECT 1 FROM {table} WHERE student=? LIMIT 1', (student,)).fetchone()):
            return student
    if name is None:
        raise error
    return name


def progress_scope(db, student):
    try:
        return taught_scope(db, student)
    except StudentError as exc:
        if exc.code != 'STUDENT_UNRESOLVED':
            raise
        resolve_existing_student(db, student)
        return dict(allowed_topics=[], up_to=None, events=[])


def primary_concept(link):
    return (link['dimension'] == 'concept' and link['role'] == 'primary'
            and link['confidence'] in ('llm', 'consensus', 'reviewed'))


def score_pair(row):
    if row['status'] == 'ungraded':
        return None
    score, maximum = row['score'], row['max_score']
    if (isinstance(score, (int, float)) and isinstance(maximum, (int, float))
            and isfinite(maximum) and 0 <= score <= maximum and maximum > 0):
        return score, maximum
    if row['status'] in ('correct', 'wrong'):
        return int(row['status'] == 'correct'), 1
    return None


def group_evidence(rows):
    latest_scored = {}
    for row in rows:  # newest first
        pair = score_pair(row)
        if pair is not None:
            latest_scored.setdefault(row['question_id'], row | dict(earned=pair[0], possible=pair[1]))
    evidence = list(latest_scored.values())
    unique = len({row['question_id'] for row in rows})
    earned = sum(row['earned'] for row in evidence)
    possible = sum(row['possible'] for row in evidence)
    score_rate = sum(row['earned'] / row['possible'] for row in evidence) / len(evidence) if evidence else None
    return dict(records=len(rows), distinct_questions=unique, repeat_count=len(rows) - unique,
                scored_questions=len(evidence), earned=earned, possible=possible,
                score_rate=score_rate,
                partial_without_score=sum(row['status'] == 'partial' and score_pair(row) is None for row in rows),
                evidence=evidence)


def summarize(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['assistance']].append(row)
    return {kind: group_evidence(grouped[kind]) for kind in ASSISTANCE}


def result_time(row, events):
    # A correction changes the original result without creating a later attempt.
    event = events.get(row['event_id'])
    seen = set()
    while event and event['kind'] == 'correction':
        target = event['corrects_event_id']
        if target is None:
            payload = json.loads(event['structured_json'])
            for fact in payload['results']:
                if (fact['paper_number'], fact['question_id']) == (row['paper_number'], row['question_id']):
                    return fact['expected']['recorded_at']
            break
        if target in seen:
            break
        seen.add(target)
        event = events.get(target)
    return event['occurred_at'] if event else row['recorded_at']


def time_order(value):
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_results(db, student, version):
    columns = {row[1] for row in db.execute('PRAGMA table_info(student_results)')}
    if not columns:
        return []
    optional = ','.join(f'r.{column}' if column in columns else f'NULL AS {column}'
                        for column in ('assistance', 'event_id', 'error_type'))
    events = {}
    if 'event_id' in columns and db.execute("PRAGMA table_info(student_events)").fetchone() is not None:
        events = {row['event_id']: row for row in db.execute('''
            SELECT event_id,kind,occurred_at,corrects_event_id,
                   CASE WHEN kind='correction' THEN structured_json END AS structured_json
            FROM student_events WHERE student=?
        ''', (student,))}
    rows = [dict(row) | {'assistance': row['assistance'] or 'unknown'} for row in db.execute(f'''
        SELECT r.student,r.paper_number,r.question_id,r.status,r.score,r.max_score,r.error_reason,
               r.reviewed,r.recorded_at,{optional},q.topic_code,p.skill_tags_json
        FROM student_results r LEFT JOIN questions q ON q.id=r.question_id
        LEFT JOIN question_profiles p ON p.question_id=r.question_id AND p.part_id='' AND p.rubric_version=?
        WHERE r.student=?
    ''', (version, student))]
    for row in rows:
        row['occurred_at'] = result_time(row, events)
    rows.sort(key=lambda row: (time_order(row['occurred_at']), row['paper_number'], row['question_id']),
              reverse=True)
    return rows


def mastery(db, student, version):
    rows = read_results(db, student, version)
    links = defaultdict(list)
    if rows and all(db.execute(f'PRAGMA table_info({table})').fetchone() is not None
                    for table in ('concepts', 'question_concepts')):
        ids = json.dumps(sorted({row['question_id'] for row in rows}))
        for row in db.execute('''
            SELECT qc.question_id,c.id,c.name,c.dimension,qc.role,qc.confidence
            FROM question_concepts qc JOIN concepts c ON c.id=qc.concept_id
            WHERE qc.question_id IN (SELECT value FROM json_each(?))
            ORDER BY c.id
        ''', (ids,)):
            item = dict(row)
            links[item.pop('question_id')].append(item)
    by_concept, names, gaps = defaultdict(list), {}, {}
    for row in rows:
        ident = row['question_id']
        primary = [link for link in links[ident] if primary_concept(link)]
        row['skill_tags'] = json.loads(row.pop('skill_tags_json') or '[]')
        row['shared_evidence'] = len(primary) > 1
        row['primary_concepts'] = [link['id'] for link in primary]
        for link in primary:
            names[link['id']] = link['name']
            by_concept[link['id']].append(row)
        if not primary:
            gaps.setdefault(ident, dict(question_id=ident, topic_code=row['topic_code'],
                                        reason='rule_only' if any(link['role'] == 'primary' and
                                            link['dimension'] == 'concept' for link in links[ident])
                                        else 'no_primary', associations=links[ident]))
    groups = summarize(rows)
    concepts = {}
    for ident, samples in sorted(by_concept.items()):
        split = summarize(samples)
        concepts[ident] = dict(name=names[ident], groups=split,
                               sample_insufficient=split['independent']['scored_questions'] < 3)
    ranked = sorted((ident for ident, item in concepts.items() if not item['sample_insufficient']),
                    key=lambda ident: (concepts[ident]['groups']['independent']['score_rate'], ident))
    conditions = query_conditions(rows, concepts, gaps)
    return dict(student=student, title=TITLE, rubric_version=version, groups=groups, concepts=concepts,
                sample_insufficient=groups['independent']['scored_questions'] < 3, ranked_concepts=ranked,
                coverage_gaps=list(gaps.values()), query_conditions=conditions, recent_results=rows[:5])


def photo_clues(db, student):
    summary = dict(total=0, primary={}, secondary={}, uncertain=[])
    if db.execute('PRAGMA table_info(student_events)').fetchone() is None:
        return summary
    events = db.execute('''
        SELECT event_id,occurred_at,structured_json FROM student_events
        WHERE student=? AND source='photo' AND kind='note' AND applied_at IS NOT NULL
        ORDER BY julianday(occurred_at) DESC, occurred_at DESC, julianday(created_at) DESC,
                 created_at DESC,event_id DESC
    ''', (student,))
    for event in events:
        for item in json.loads(event['structured_json']).get('external_questions', []):
            summary['total'] += 1
            origin = dict(source='photo', event_id=event['event_id'], occurred_at=event['occurred_at'],
                          **{key: item[key] for key in ('locator', 'error_type', 'error_reason', 'evidence')})
            if item['match_status'] == 'uncertain' or not item['concepts']:
                summary['uncertain'].append(item | origin)
                continue
            for link in item['concepts']:
                ident = link['concept_id']
                entry = summary[link['role']].setdefault(ident, dict(count=0, latest=origin))
                entry['count'] += 1
    if (summary['primary'] or summary['secondary']) and db.execute('PRAGMA table_info(concepts)').fetchone():
        names = dict(db.execute("SELECT id,name FROM concepts WHERE dimension='concept'"))
        for role in ('primary', 'secondary'):
            for ident, entry in summary[role].items():
                entry['name'] = names.get(ident, ident)
    return summary


def has_difficulty(group):
    return group['earned'] < group['possible'] or group['partial_without_score'] > 0


def query_conditions(rows, concepts, gaps):
    conditions = []
    # Keep the three-question threshold for the formal ranking. Practice can
    # address a recent difficulty even with few samples, labelled as such.
    def priority(ident):
        group = concepts[ident]['groups']['independent']
        rate = group['score_rate']
        return (rate is None, rate, -group['scored_questions'], ident)

    for ident in sorted(concepts, key=priority):
        if has_difficulty(concepts[ident]['groups']['independent']):
            conditions.append(dict(filters={'concept': [ident], 'role': 'primary'}, assistance=['independent'],
                                   sample_insufficient=concepts[ident]['sample_insufficient']))
    gap_rows = [row for row in rows if row['question_id'] in gaps and row['assistance'] == 'independent']
    clues = defaultdict(set)
    evidence = [row for row in group_evidence(gap_rows)['evidence']
                if row['earned'] < row['possible']]
    evidence.extend(row for row in gap_rows if row['status'] == 'partial' and score_pair(row) is None)
    for row in evidence:
        if row['topic_code']:
            clues['topic', row['topic_code']].add(row['assistance'])
        for skill in row['skill_tags']:
            clues['skill', skill].add(row['assistance'])
    for (key, value), assistance in sorted(clues.items()):
        conditions.append(dict(filters={key: value if key == 'skill' else [value]},
                               assistance=sorted(assistance), coverage_gap=True))
    return conditions
