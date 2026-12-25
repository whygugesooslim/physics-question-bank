"""Validate and apply student facts in the caller's transaction."""
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import get_close_matches
import json
from math import isfinite
import re
from uuid import uuid4

from init_db import ROOT, config, ensure_student_schema, json_line
from profile_rules import DIMENSIONS, V2, level_v2
from query_bank import QUESTION_TYPES


RESULT_FIELDS = ('student', 'paper_number', 'question_id', 'score', 'max_score',
                 'status', 'error_reason', 'reviewed')
RESULT_VALUES = ('score', 'max_score', 'status', 'error_reason', 'reviewed', 'error_type', 'assistance')
RESULT_SNAPSHOT = RESULT_VALUES + ('recorded_at', 'event_id')
PROGRESS_SNAPSHOT = ('status', 'since', 'event_id')
EVENT_FIELDS = ('event_id', 'student', 'occurred_at', 'kind', 'source', 'raw_text',
                'structured_json', 'applied_at', 'corrects_event_id', 'created_at')
STATUSES = ('correct', 'partial', 'wrong', 'ungraded')
ASSISTANCE = ('independent', 'assisted', 'unknown')
ERROR_TYPES = json.loads((ROOT / 'config/error_types.json').read_text(encoding='utf-8'))
TOPICS = {item['code']: item['name'] for item in config()['topics']}
TOPIC_CODES = {name: code for code, name in TOPICS.items()}
PHOTO_LOCATOR = re.compile(r'图\s*([0-9]+)(?![0-9])[^0-9\n]*?([0-9]+|[一二三四五六七八九十百零〇两]+)\s*题')


class StudentError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = dict(code=code, message=message, **details)


def _text(value, field, *, preserve=False):
    if not isinstance(value, str) or not value.strip():
        raise StudentError('INVALID_PAYLOAD', f'{field} 须为非空文本', field=field)
    return value if preserve else value.strip()


def _object(value, fields):
    if not isinstance(value, dict) or value.keys() - set(fields):
        raise StudentError('INVALID_PAYLOAD', '须提供 JSON 对象，且只使用约定字段')
    return value


def _utc(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _now():
    return _utc(datetime.now(timezone.utc))


def _time(value, field):
    try:
        dt = datetime.fromisoformat(_text(value, field))
        return _utc(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
    except (ValueError, OverflowError) as exc:
        raise StudentError('INVALID_PAYLOAD', f'{field} 须为 ISO 日期或日期时间', field=field) from exc


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def _write(db):
    # Acquire the write lock before reading facts. Keep commit ownership with the caller.
    opened = not db.in_transaction
    if opened:
        db.execute('BEGIN IMMEDIATE')
    db.execute('SAVEPOINT student_write')
    try:
        ensure_student_schema(db)
        yield
    except BaseException:
        db.execute('ROLLBACK TO student_write')
        db.execute('RELEASE student_write')
        if opened:
            db.rollback()
        raise
    else:
        db.execute('RELEASE student_write')


def resolve_student(db, student):
    """Resolve only an exact canonical name or a registered alias, without writes."""
    if not isinstance(student, str) or not student.strip():
        raise StudentError('STUDENT_UNRESOLVED', '须提供规范姓名或登记别名', candidates=[])
    student = student.strip()
    has_students = _has_table(db, 'students')
    has_aliases = _has_table(db, 'student_aliases')
    if has_students:
        if db.execute('SELECT 1 FROM students WHERE student=?', (student,)).fetchone():
            return student
    if has_aliases:
        alias = db.execute('SELECT student FROM student_aliases WHERE alias=?', (student,)).fetchone()
        if alias:
            return alias[0]
    names = set()
    if has_students:
        names.update(row[0] for row in db.execute('SELECT student FROM students'))
    if has_aliases:
        names.update(row[0] for row in db.execute('SELECT alias FROM student_aliases'))
    candidates = get_close_matches(student, sorted(names), n=5)
    raise StudentError('STUDENT_UNRESOLVED', '未找到规范姓名或登记别名',
                       student=student, candidates=candidates)


def set_alias(db, *, student, alias):
    with _write(db):
        student = resolve_student(db, student)
        alias = _text(alias, 'alias')
        canonical = db.execute('SELECT student FROM students WHERE student=?', (alias,)).fetchone()
        existing = db.execute('SELECT student FROM student_aliases WHERE alias=?', (alias,)).fetchone()
        for row in (canonical, existing):
            if row and row[0] != student:
                raise StudentError('ALIAS_CONFLICT', '别名已由另一学生使用', alias=alias, student=row[0])
        if canonical or existing:
            return dict(status='already_set', student=student, alias=alias)
        db.execute('INSERT INTO student_aliases(alias,student) VALUES (?,?)', (alias, student))
    return dict(status='created', student=student, alias=alias)


def taught_scope(db, student):
    student = resolve_student(db, student)
    rows = {}
    if _has_table(db, 'student_progress'):
        rows = {row[0]: dict(zip(PROGRESS_SNAPSHOT, tuple(row)[1:])) for row in db.execute(
            'SELECT topic_code,status,since,event_id FROM student_progress WHERE student=?', (student,))}
    progress = [dict(topic_code=topic, **rows[topic]) for topic in TOPICS if topic in rows]
    taught = [row['topic_code'] for row in progress if row['status'] == 'taught']
    return dict(allowed_topics=taught,
                up_to=taught[-1] if taught and taught == list(TOPICS)[:len(taught)] else None,
                events=list(dict.fromkeys(row['event_id'] for row in progress if row['status'] == 'taught')),
                progress=progress, unknown_topics=[topic for topic in TOPICS if topic not in rows])


def _event(db, event_id):
    row = db.execute(f"SELECT {','.join(EVENT_FIELDS)} FROM student_events WHERE event_id=?",
                     (event_id,)).fetchone()
    return dict(zip(EVENT_FIELDS, row)) if row else None


def _insert_event(db, *, event_id, student, occurred_at, kind, source, raw_text, created_at,
                  corrects_event_id=None, structured=None):
    db.execute('''INSERT INTO student_events(event_id,student,occurred_at,kind,source,raw_text,created_at,
                                             corrects_event_id,structured_json,applied_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?)''',
               (event_id, student, occurred_at, kind, source, raw_text, created_at, corrects_event_id,
                json_line(structured) if structured is not None else None,
                created_at if structured is not None else None))


def add_note(db, *, student, text, event_id=None, occurred_at=None, kind='note',
             corrects_event_id=None, source='teacher'):
    text = _text(text, 'text', preserve=True)
    source = _text(source, 'source')
    event_id = uuid4().hex if event_id is None else _text(event_id, 'event_id')
    occurred_at = None if occurred_at is None else _time(occurred_at, 'occurred_at')
    if event_id.startswith('adopt:') or source in ('system', 'cli_record'):
        raise StudentError('INVALID_PAYLOAD', '事件 ID 前缀或来源为系统保留值', event_id=event_id)
    if kind not in ('note', 'correction') or (kind == 'note' and corrects_event_id is not None):
        raise StudentError('INVALID_PAYLOAD', 'kind 须为 note 或 correction，只有 correction 可指定被更正事件')
    with _write(db):
        student = resolve_student(db, student)
        if corrects_event_id is not None:
            corrects_event_id = _text(corrects_event_id, 'corrects_event_id')
        fields = dict(student=student, kind=kind, source=source, raw_text=text,
                      corrects_event_id=corrects_event_id)
        old = _event(db, event_id)
        if old:
            if any(old[key] != value for key, value in fields.items()) or (
                    occurred_at is not None and _time(old['occurred_at'], 'occurred_at') != occurred_at):
                raise StudentError('EVENT_ID_CONFLICT', '事件 ID 已用于另一条记录', event_id=event_id)
            return dict(status='already_recorded', event_id=event_id, student=student)
        if corrects_event_id:
            target = _event(db, corrects_event_id)
            if not target or target['student'] != student or target['applied_at'] is None:
                raise StudentError('CORRECTION_CONFLICT', '被更正事件须已入账且属于同一学生',
                                   event_id=corrects_event_id)
        now = _now()
        _insert_event(db, event_id=event_id, occurred_at=occurred_at or now, created_at=now, **fields)
    return dict(status='recorded', event_id=event_id, student=student)


def _number(value, field):
    if value is None or value == '':
        return None
    try:
        if isinstance(value, bool) or not isinstance(value, (float, int, str)):
            raise ValueError
        value = float(value)
        if not isfinite(value) or value < 0 or (field == 'max_score' and value == 0):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise StudentError('INVALID_PAYLOAD', f'{field} 须为合法有限分数', field=field) from exc
    return value or 0.0


def _result_values(row, *, correction=False):
    values = {key: row[key] for key in RESULT_VALUES if key in row}
    if not correction or 'status' in values:
        if values.get('status') not in STATUSES:
            raise StudentError('INVALID_PAYLOAD', '无效作答状态', status=values.get('status'))
    for field in ('score', 'max_score'):
        if field in values or not correction:
            values[field] = _number(values.get(field), field)
    if 'reviewed' in values:
        value = values['reviewed']
        if value not in (0, 1, '0', '1', ''):
            raise StudentError('INVALID_PAYLOAD', 'reviewed 须为 0 或 1')
        values['reviewed'] = int(value or 0)
    if 'error_reason' in values and not isinstance(values['error_reason'], str):
        raise StudentError('INVALID_PAYLOAD', 'error_reason 须为文本')
    for field, choices in (('error_type', tuple(ERROR_TYPES)), ('assistance', ASSISTANCE)):
        if field in values:
            value = values[field]
            if value not in (None, '', *choices):
                raise StudentError('INVALID_PAYLOAD', f'无效 {field}', field=field)
            values[field] = value or None
    return values


def _check_score(values):
    score, maximum, status = (values[key] for key in ('score', 'max_score', 'status'))
    if score is None:
        return
    if maximum is not None and score > maximum:
        raise StudentError('INVALID_PAYLOAD', '得分超过满分')
    if (status == 'ungraded' or (status == 'wrong' and score != 0)
            or (score == 0 and status in ('correct', 'partial'))
            or (maximum is not None and status == 'correct' and score != maximum)
            or (maximum is not None and status == 'partial' and score == maximum)):
        raise StudentError('INVALID_PAYLOAD', '分数与作答状态冲突', status=status, score=score, max_score=maximum)


def _topic(value):
    topic = _text(value, 'topic')
    code = TOPIC_CODES.get(topic, topic.upper())
    if code not in TOPICS:
        raise StudentError('INVALID_PAYLOAD', '未知板块', topic=topic)
    return code


def _adopted_pack(db, student, number):
    if _has_table(db, 'packs'):
        return db.execute('SELECT lock_json FROM packs WHERE student=? AND pack_number=?',
                          (student, number)).fetchone()
    return None


def _result_key(db, student, row, *, require_pack_ordinal=False):
    location = {}
    if 'pack_number' in row or 'ordinal' in row:
        number = _text(row.get('pack_number'), 'pack_number')
        ordinal = row.get('ordinal')
        if type(ordinal) is not int or ordinal < 1:
            raise StudentError('INVALID_ORDINAL', '题序须为正整数', ordinal=ordinal)
        pack = _adopted_pack(db, student, number)
        if pack is None:
            raise StudentError('PACK_NOT_ADOPTED', '该学生未采用此包号', student=student, pack_number=number)
        lock = json.loads(pack[0])
        matches = [item for item in lock['ordered_items'] if item['position'] == ordinal and item['part_id'] == '']
        if len(matches) != 1:
            raise StudentError('INVALID_ORDINAL', '已采用包无此整题题序', pack_number=number, ordinal=ordinal)
        question = matches[0]['question_id']
        for key, expected in (('paper_number', number), ('question_id', question)):
            if key in row and row[key] != expected:
                raise StudentError('INVALID_PAYLOAD', f'{key} 与已采用包题位冲突', field=key)
        location = dict(pack_number=number, ordinal=ordinal)
    else:
        number = _text(row.get('paper_number'), 'paper_number')
        question = _text(row.get('question_id'), 'question_id')
        if require_pack_ordinal and _adopted_pack(db, student, number):
            raise StudentError('INVALID_ORDINAL', '已采用包须提供 pack_number 与 ordinal', pack_number=number)
    if not db.execute('SELECT 1 FROM questions WHERE id=?', (question,)).fetchone():
        raise StudentError('INVALID_PAYLOAD', '未知题目 ID', question_id=question)
    return dict(paper_number=number, question_id=question, **location)


def _evidence(row, event):
    evidence = _text(row.get('evidence'), 'evidence', preserve=True)
    if evidence not in event['raw_text']:
        raise StudentError('INVALID_PAYLOAD', 'evidence 须为该事件原话中的连续片段', event_id=event['event_id'])
    return evidence


def _expected(row, fields):
    value = _object(row.get('expected'), fields)
    if value.keys() != set(fields) or any(
            isinstance(item, (list, dict, bool)) or isinstance(item, float) and not isfinite(item)
            for item in value.values()):
        raise StudentError('INVALID_PAYLOAD', 'expected 须完整列出目标旧值字段', fields=list(fields))
    return value


def _normalize_result(db, row, event, *, correction):
    extra = ('paper_number', 'question_id', 'pack_number', 'ordinal', 'evidence', 'topic', 'concept_id')
    row = _object(row, RESULT_VALUES + extra + (('expected',) if correction else ()))
    expected = _expected(row, RESULT_SNAPSHOT) if correction else None
    legacy_correction = correction and expected['event_id'] is None
    fact = _result_key(db, event['student'], row,
                       require_pack_ordinal=not legacy_correction and event['applied_at'] is None)
    fact.update(_result_values(row, correction=correction), evidence=_evidence(row, event))
    if 'topic' in row:
        fact['topic'] = _topic(row['topic'])
    if 'concept_id' in row:
        concept = _text(row['concept_id'], 'concept_id')
        if not _has_table(db, 'concepts') or not db.execute('SELECT 1 FROM concepts WHERE id=?', (concept,)).fetchone():
            raise StudentError('INVALID_PAYLOAD', '未知考点 ID', concept_id=concept)
        fact['concept_id'] = concept
    if correction:
        if not any(key in fact for key in RESULT_VALUES):
            raise StudentError('INVALID_PAYLOAD', '须提供成绩更正值')
        fact['expected'] = expected
    else:
        _check_score(fact)
    return fact


def _normalize_progress(row, event, *, correction):
    row = _object(row, ('topic', 'status', 'since', 'evidence') + (('expected',) if correction else ()))
    status = row.get('status')
    if status not in ('taught', 'not_taught'):
        raise StudentError('INVALID_PAYLOAD', '进度须为明确的 taught 或 not_taught')
    fact = dict(topic=_topic(row.get('topic')), status=status, evidence=_evidence(row, event))
    if correction:
        fact['expected'] = _expected(row, PROGRESS_SNAPSHOT)
    if 'since' in row or not correction:
        since = _time(row.get('since', event['occurred_at']), 'since')
        if since > _time(event['occurred_at'], 'occurred_at') or since > _now():
            raise StudentError('INVALID_PAYLOAD', '进度生效时间晚于事实发生时间或当前时间', since=since)
        fact['since'] = since
    return fact


def _arrays(payload, key):
    rows = payload.get(key, [])
    if not isinstance(rows, list):
        raise StudentError('INVALID_PAYLOAD', f'{key} 须为数组')
    return rows


def _unique_facts(facts, fields):
    by_key = {}
    for fact in facts:
        key = tuple(fact[field] for field in fields)
        if key in by_key:
            raise StudentError('INVALID_PAYLOAD', '同一事件重复指定事实目标', target=list(key))
        by_key[key] = fact
    return [by_key[key] for key in sorted(by_key)]


def _photo_difficulty(value):
    estimate = _object(value, ('rubric_version', *DIMENSIONS, 'overall_level'))
    if estimate.get('rubric_version') != V2:
        raise StudentError('INVALID_PAYLOAD', '照片题难度预估须使用 4d-v2')
    scores = {key: estimate.get(key) for key in DIMENSIONS}
    try:
        level = level_v2(**scores)
    except ValueError as exc:
        raise StudentError('INVALID_PAYLOAD', '照片题难度的五项分量须为 0–3 的整数') from exc
    if estimate.get('overall_level', level) != level:
        raise StudentError('INVALID_PAYLOAD', '照片题难度等级与五项分量不符')
    return dict(rubric_version=V2, **scores, overall_level=level)


def _normalize_external_question(db, row, event):
    row = _object(row, ('locator', 'match_status', 'stem_summary', 'question_type', 'concepts',
                        'error_type', 'error_reason', 'evidence', 'difficulty_estimate'))
    locator = _text(row.get('locator'), 'locator')
    match = PHOTO_LOCATOR.search(locator)
    match_status = row.get('match_status')
    if match_status not in ('unmatched', 'uncertain'):
        raise StudentError('INVALID_PAYLOAD', '照片题 match_status 须为 unmatched 或 uncertain')
    question_type = row.get('question_type')
    if question_type not in (None, *QUESTION_TYPES):
        raise StudentError('INVALID_PAYLOAD', '无效照片题 question_type')
    error_type = row.get('error_type')
    if not isinstance(error_type, str) or error_type not in ERROR_TYPES:
        raise StudentError('INVALID_PAYLOAD', '无效照片题 error_type')
    if not isinstance(row.get('error_reason'), str):
        raise StudentError('INVALID_PAYLOAD', '照片题 error_reason 须为文本')
    concepts = []
    for link in _arrays(row, 'concepts'):
        link = _object(link, ('concept_id', 'role'))
        ident = _text(link.get('concept_id'), 'concept_id')
        if (not _has_table(db, 'concepts') or not db.execute(
                "SELECT 1 FROM concepts WHERE id=? AND dimension='concept'", (ident,)).fetchone()):
            raise StudentError('INVALID_PAYLOAD', '须使用已登记的 concept 维度 ID', concept_id=ident)
        if link.get('role') not in ('primary', 'secondary'):
            raise StudentError('INVALID_PAYLOAD', '照片题考点 role 须为 primary 或 secondary', concept_id=ident)
        concepts.append(dict(concept_id=ident, role=link['role']))
    fact = dict(locator=locator, match_status=match_status,
                stem_summary=_text(row.get('stem_summary'), 'stem_summary'), question_type=question_type,
                concepts=_unique_facts(concepts, ('concept_id',)), error_type=error_type,
                error_reason=row['error_reason'], evidence=_evidence(row, event))
    if 'difficulty_estimate' in row:
        fact['difficulty_estimate'] = _photo_difficulty(row['difficulty_estimate'])
    whole_question = (match[1].lstrip('0'), match[2].lstrip('0')) if match else (locator,)
    return whole_question, fact


def _normalize(db, event, payload):
    payload = _object(payload, ('schema_version', 'student', 'results', 'progress', 'observations',
                                'external_questions'))
    version = payload.get('schema_version')
    if type(version) is not int or version != 1:
        raise StudentError('INVALID_PAYLOAD', 'schema_version 须为 1')
    student = resolve_student(db, payload.get('student'))
    if student != event['student']:
        raise StudentError('INVALID_PAYLOAD', 'payload 与原事件学生不一致', student=student)
    correction = event['kind'] == 'correction'
    external_rows = _arrays(payload, 'external_questions')
    if external_rows and (event['source'] != 'photo' or event['kind'] != 'note'):
        raise StudentError('INVALID_PAYLOAD', 'external_questions 仅用于普通照片 note')
    results = _unique_facts((_normalize_result(db, row, event, correction=correction)
                             for row in _arrays(payload, 'results')), ('paper_number', 'question_id'))
    progress = _unique_facts((_normalize_progress(row, event, correction=correction)
                              for row in _arrays(payload, 'progress')), ('topic',))
    observations = [_normalize_result(db, row, event, correction=False) for row in _arrays(payload, 'observations')]
    if correction and (observations or not (results or progress)):
        raise StudentError('INVALID_PAYLOAD', 'correction 须指定成绩或进度目标，观察用普通 note')
    normalized = dict(schema_version=1, student=student, results=results, progress=progress,
                      observations=observations)
    if external_rows:
        external = {}
        for row in external_rows:
            key, fact = _normalize_external_question(db, row, event)
            if key in external:
                raise StudentError('INVALID_PAYLOAD', '同一图的同一整题须合并为一条照片线索',
                                   locator=fact['locator'])
            external[key] = fact
        normalized['external_questions'] = [external[key] for key in sorted(external)]
    return normalized


def _current(db, table, fields, where, key):
    row = db.execute(f"SELECT {','.join(fields)} FROM {table} WHERE {where}", key).fetchone()
    return dict(zip(fields, row)) if row else None


def _check_correction(db, event, fact, old, key):
    target_event = event['corrects_event_id']
    if old is None or old != fact['expected'] or old['event_id'] != target_event:
        raise StudentError('CORRECTION_CONFLICT', '目标已变化或被更正事件与当前记录不符', target=list(key))
    original = _event(db, old['event_id']) if old['event_id'] else None
    times = [old.get('since')]
    if original:
        times.append(original['occurred_at'])
    elif 'recorded_at' in old:
        times.append(old['recorded_at'])
    for value in times:
        if value is None:
            continue
        try:
            previous = _time(value, 'occurred_at')
        except StudentError:
            # Some legacy rows have no parseable timestamp. Their exact snapshot still protects the target.
            continue
        if _time(event['occurred_at'], 'occurred_at') < previous:
            raise StudentError('CORRECTION_CONFLICT', '更正发生时间早于当前事实', target=list(key))


def _result_changes(db, key, fact, event):
    old = _current(db, 'student_results', RESULT_SNAPSHOT, 'student=? AND paper_number=? AND question_id=?', key)
    values = {field: fact[field] for field in RESULT_VALUES if field in fact}
    if event['kind'] == 'correction':
        _check_correction(db, event, fact, old, key)
        values = {field: values.get(field, old[field]) for field in RESULT_VALUES}
        _check_score(values)
    elif old is not None:
        if any(old[field] != value for field, value in values.items()):
            raise StudentError('RESULT_CONFLICT', '已有作答记录有不同值，请使用明确更正',
                               student=key[0], paper_number=key[1], question_id=key[2], current=old)
        return None
    return values


def _write_result(db, key, values, event, applied_at):
    if event['kind'] == 'correction':
        db.execute('''UPDATE student_results SET score=?,max_score=?,status=?,error_reason=?,reviewed=?,
                                                 error_type=?,assistance=?,recorded_at=?,event_id=?
                      WHERE student=? AND paper_number=? AND question_id=?''',
                   (*(values[field] for field in RESULT_VALUES), applied_at, event['event_id'], *key))
    else:
        defaults = dict(error_reason='', reviewed=0, error_type=None, assistance=None)
        values = defaults | values
        db.execute('''INSERT INTO student_results(student,paper_number,question_id,score,max_score,status,
                                                 error_reason,reviewed,error_type,assistance,recorded_at,event_id)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (*key, *(values[field] for field in RESULT_VALUES), applied_at, event['event_id']))


def _result_key_tuple(student, fact):
    return student, fact['paper_number'], fact['question_id']


def _write_progress(db, student, fact, event):
    key = (student, fact['topic'])
    old = _current(db, 'student_progress', PROGRESS_SNAPSHOT, 'student=? AND topic_code=?', key)
    since, status = fact.get('since'), fact['status']
    if event['kind'] == 'correction':
        _check_correction(db, event, fact, old, key)
        since = old['since'] if since is None else since
        if since is not None and old['since'] is not None and since < _time(old['since'], 'since'):
            raise StudentError('CORRECTION_CONFLICT', '更正后的进度时间早于当前事实', target=list(key))
    elif old and old['since'] is not None:
        previous = _time(old['since'], 'since')
        if since < previous:
            return False
        if since == previous:
            if status != old['status']:
                raise StudentError('PROGRESS_CONFLICT', '同一生效时点的进度相互冲突', topic=key[1], current=old)
            return False
    db.execute('''INSERT INTO student_progress(student,topic_code,status,since,event_id) VALUES (?,?,?,?,?)
                  ON CONFLICT(student,topic_code) DO UPDATE SET status=excluded.status,since=excluded.since,
                                                               event_id=excluded.event_id''',
               (student, key[1], status, since, event['event_id']))
    return True


def apply_event(db, event_id, payload):
    event_id = _text(event_id, 'event_id')
    with _write(db):
        event = _event(db, event_id)
        if not event:
            raise StudentError('EVENT_NOT_FOUND', '未找到原事件', event_id=event_id)
        if event['kind'] == 'adopt' or event['source'] == 'cli_record' and event['applied_at'] is not None:
            raise StudentError('EVENT_ALREADY_APPLIED', '系统事件已入账', event_id=event_id)
        try:
            normalized = _normalize(db, event, payload)
        except StudentError as exc:
            if event['applied_at'] is not None:
                raise StudentError('EVENT_ALREADY_APPLIED', '该事件已入账，改动须另建更正事件',
                                   event_id=event_id) from exc
            raise
        encoded = json_line(normalized)
        if event['applied_at'] is not None:
            if json.loads(event['structured_json']) == normalized:
                response = dict(status='already_applied', event_id=event_id, student=event['student'])
                if event['source'] == 'photo':
                    response.update(results=0, external_questions=0)
                return response
            raise StudentError('EVENT_ALREADY_APPLIED', '该事件已入账，改动须另建更正事件', event_id=event_id)
        now = _now()
        student = event['student']
        results = 0
        for fact in normalized['results']:
            key = _result_key_tuple(student, fact)
            changes = _result_changes(db, key, fact, event)
            if changes is not None:
                _write_result(db, key, changes, event, now)
                results += 1
        progress = sum(_write_progress(db, student, fact, event) for fact in normalized['progress'])
        db.execute('UPDATE student_events SET structured_json=?,applied_at=? WHERE event_id=?',
                   (encoded, now, event_id))
    response = dict(status='applied', event_id=event_id, student=student, results=results,
                    progress=progress, observations=len(normalized['observations']))
    if event['source'] == 'photo':
        response['external_questions'] = len(normalized.get('external_questions', []))
    return response


def record_rows(db, rows):
    if not rows:
        raise StudentError('INVALID_PAYLOAD', '没有待记录的成绩')
    with _write(db):
        by_student = {}
        for index, row in enumerate(rows, 1):
            try:
                row = _object(row, RESULT_FIELDS + ('assistance', 'error_type'))
                student = resolve_student(db, row.get('student'))
                fact = _result_key(db, student, row) | _result_values(row)
                _check_score(fact)
                key = _result_key_tuple(student, fact)
                seen = by_student.setdefault(student, {})
                if key in seen and seen[key] != fact:
                    raise StudentError('RESULT_CONFLICT', '同批次对同一题位提交了不同作答记录', target=list(key))
                seen[key] = fact
            except StudentError as exc:
                details = {key: value for key, value in exc.details.items() if key not in ('code', 'message')}
                raise StudentError(exc.code, f'第 {index} 条成绩：{exc}', row=index, **details) from exc
        now = _now()
        events, inserted = [], 0
        for student, facts in by_student.items():
            event = dict(event_id=uuid4().hex, student=student, occurred_at=now, kind='note',
                         source='cli_record', raw_text='', created_at=now)
            changes = {key: values for key, fact in facts.items()
                       if (values := _result_changes(db, key, fact, event)) is not None}
            if not changes:
                continue
            structured = dict(schema_version=1, student=student, results=[facts[key] for key in changes],
                              progress=[], observations=[])
            _insert_event(db, structured=structured, **event)
            for key, values in changes.items():
                _write_result(db, key, values, event, now)
            events.append(event['event_id'])
            inserted += len(changes)
    return dict(records=sum(map(len, by_student.values())), inserted=inserted, event_ids=events)


def record_adopt_event(db, lock, adopted_at):
    event_id = 'adopt:' + lock['pack_id']
    when = _time(adopted_at, 'adopted_at')
    structured = dict(schema_version=1, student=lock['student'], pack_id=lock['pack_id'],
                      pack_number=lock['pack_number'])
    with _write(db):
        old = _event(db, event_id)
        if old:
            if (old['kind'], old['source'], _time(old['occurred_at'], 'occurred_at'), old['structured_json']) != (
                    'adopt', 'system', when, json_line(structured)):
                raise StudentError('EVENT_ID_CONFLICT', '采用事件 ID 已用于另一条记录', event_id=event_id)
            return dict(status='already_recorded', event_id=event_id)
        _insert_event(db, event_id=event_id, student=lock['student'], occurred_at=when, kind='adopt',
                      source='system', raw_text='', created_at=when, structured=structured)
    return dict(status='recorded', event_id=event_id)
