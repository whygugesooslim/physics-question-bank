"""Portable D4 student data. Callers own schema setup and transaction commit.

Export takes a read snapshot (or uses the caller's existing snapshot).
Import requires an initialized D4 schema, foreign_keys=ON and a caller-owned
BEGIN IMMEDIATE on the file identified by database. It never commits.

Version 1 contains student, per-table counts, references.question_ids, and rows
keyed by SQL table name. Rows use D4 column names; JSON text columns stay text
except students.history_report, whose object omits local report pointers.
history_unresolved maps each outstanding source ID to its exact D2 report rows,
or null when the report is missing. Unresolved old IDs are evidence, outside
the set of live question references.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from history_migration import backup_database, nonblank
from paper_identity import adopted_questions, question_position, reserved_number, whole_questions
from student_identity import StudentError, known_student

VERSION = 1
KEYS = {
    'students': ('student',),
    'student_aliases': ('alias',),
    'packs': ('pack_id',),
    'student_events': ('event_id',),
    'student_progress': ('student', 'topic_code'),
    'student_history': ('student', 'pack_number', 'question_id'),
    'student_results': ('student', 'paper_number', 'question_id'),
}
D4_COLUMNS = {
    'students': {'history_status', 'history_report'},
    'student_history': {'pack_id'},
    'student_results': {'event_id', 'error_type', 'assistance'},
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _schema(db):
    schema = {table: list(db.execute(f'PRAGMA table_info({table})')) for table in KEYS}
    if any(not columns or not D4_COLUMNS.get(table, set()).issubset(c[1] for c in columns)
           for table, columns in schema.items()):
        raise ValueError('学生数据转移需要调用方先初始化 D4 学情与采用清单结构')
    return schema


def _row_dicts(db, sql, parameters):
    with closing(db.execute(sql, parameters)) as cursor:
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor]


def _portable_report(root, student, report):
    """Convert D2's report references into a path-free summary and source evidence."""
    outstanding, summaries = {}, {}
    documents = {}
    for source, item in report.get('sources', {}).items():
        summaries[source] = {key: value for key, value in item.items() if key != 'report'}
        if not item['unresolved_count']:
            continue
        path = item.get('report')
        if path not in documents:
            try:
                documents[path] = json.loads((root / path).read_text(encoding='utf-8')) if path else None
            except FileNotFoundError:
                documents[path] = None
        document = documents[path]
        if document is None or source in document.get('missing_sources', ()):
            outstanding[source] = None
        else:
            outstanding[source] = [row for row in document['unresolved']
                                   if row['source_id'] == source and row['student'] == student]
    summary = {key: value for key, value in report.items() if key not in ('report', 'sources')}
    if 'sources' in report:
        summary['sources'] = summaries
    return summary, outstanding


def _json_object(value):
    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError('JSON 字段须为对象')
    return data


def _references(rows, *, importing=None):
    """Always preserve legacy evidence. Enforce paper ownership for newly imported facts."""
    questions = {row['question_id'] for table in ('student_history', 'student_results') for row in rows[table]}
    packs, papers, linked = {}, {}, {}
    for row in rows['packs']:
        lock = _json_object(row['lock_json'])
        if any(lock.get(key) != row[key] for key in
               ('pack_id', 'student', 'pack_number', 'theme', 'rubric_version', 'spec_hash', 'lock_hash')):
            raise ValueError(f"采用清单与 lock_json 不一致：{row['pack_id']}")
        number, pack = row['pack_number'], row['pack_id']
        if not nonblank(number) or number in papers:
            raise ValueError(f'采用清单包号无效或重复：{number}')
        ids = whole_questions(lock)
        packs[pack] = number
        papers[number] = ids
        linked[pack] = set()
        questions.update(ids)
    for row in rows['student_history']:
        pack = row['pack_id']
        if pack is None:
            continue
        if (pack not in packs or row['pack_number'] != packs[pack]
                or row['question_id'] not in papers[packs[pack]]):
            raise ValueError(f'用题历史与采用清单不符：{pack}')
        linked[pack].add(row['question_id'])
    if importing is not None:
        touched = {row['pack_id'] for row in importing['packs']}
        touched.update(row['pack_id'] for row in importing['student_history'] if row['pack_id'] is not None)
        for pack in touched:
            number = packs[pack]
            expected = set(papers[number])
            if linked[pack] != expected:
                raise ValueError(f'用题历史与采用清单整题集合不符，包 {number} 缺少 {sorted(expected - linked[pack])}')
        for row in importing['student_history']:
            if row['pack_id'] is None and row['pack_number'] in papers:
                raise ValueError(f"旧用题历史与已采用包同号：{row['pack_number']}")
        for row in importing['student_results']:
            number = row['paper_number']
            question_position(papers.get(number), number, row['question_id'])
    for row in rows['student_events']:
        if row['structured_json'] is None:
            continue
        data = _json_object(row['structured_json'])
        if row['kind'] == 'adopt':
            number = packs.get(data.get('pack_id'))
            if (number is None or data.get('pack_number', number) != number
                    or data.get('student', row['student']) != row['student']):
                raise ValueError(f"采用事件与对应清单不符：{row['event_id']}")

        questions.update(_event_questions(data))
    if not all(nonblank(ident) for ident in questions):
        raise ValueError('题目引用须为非空题 ID')
    return {'question_ids': sorted(questions)}


def _event_questions(value):
    # A correction target or past observation may outlive the current result.
    if isinstance(value, dict):
        if 'question_id' in value:
            if not nonblank(value['question_id']):
                raise ValueError('事件题目引用须为非空题 ID')
            yield value['question_id']
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            yield from _event_questions(child)


def _event_order(rows):
    ordered, done = [], set()
    pending = {row['event_id']: row for row in rows['student_events']}
    while pending:
        ready = [key for key, row in pending.items()
                 if row['corrects_event_id'] is None or row['corrects_event_id'] in done]
        if not ready:
            raise ValueError(f'更正事件引用缺失或成环：{sorted(pending)}')
        ordered.extend(pending.pop(key) for key in ready)
        done.update(ready)
    for table in ('student_progress', 'student_results'):
        for row in rows[table]:
            event = row['event_id']
            if event not in done and (event is not None or table == 'student_progress'):
                raise ValueError(f'{table} 引用的事件不在导出学生档案内：{event}')
    return ordered


def _validate(db, payload, schema):
    fields = {'schema_version', 'student', 'counts', 'references', 'rows', 'history_unresolved'}
    if (not isinstance(payload, dict) or payload.keys() != fields
            or type(payload['schema_version']) is not int or payload['schema_version'] != VERSION):
        raise ValueError('学生转移格式字段或版本无效')
    student, rows, counts = (payload[key] for key in ('student', 'rows', 'counts'))
    if not nonblank(student) or student != student.strip():
        raise ValueError('学生键须为规范姓名')
    if not isinstance(rows, dict) or rows.keys() != KEYS.keys():
        raise ValueError('学生转移数据表不齐')
    if not isinstance(counts, dict) or counts.keys() != KEYS.keys():
        raise ValueError('学生转移计数不齐')
    for table, columns in schema.items():
        items = rows[table]
        if not isinstance(items, list) or type(counts[table]) is not int or counts[table] != len(items):
            raise ValueError(f'{table} 计数不符')
        seen = set()
        for row in items:
            if not isinstance(row, dict) or row.keys() != {column[1] for column in columns}:
                raise ValueError(f'{table} 字段与 D4 结构不符')
            if row['student'] != student:
                raise ValueError(f'{table} 含其他学生数据')
            for _, field, affinity, required, _, primary in columns:
                value = row[field]
                valid = (isinstance(value, dict) if field == 'history_report'
                         else isinstance(value, str) if affinity == 'TEXT'
                         else type(value) is int if affinity == 'INTEGER'
                         else type(value) in (int, float))
                if not (valid or (value is None and not (required or primary))):
                    raise ValueError(f'{table}.{field} 数据类型无效')
            key = tuple(row[field] for field in KEYS[table])
            if key in seen:
                raise ValueError(f'{table} 主键重复：{key}')
            seen.add(key)
    if len(rows['students']) != 1:
        raise ValueError('转移包须有且仅有一条规范学生档案')
    profile, = rows['students']
    sources = profile['history_report'].get('sources', {})
    unresolved = payload['history_unresolved']
    if (not isinstance(sources, dict) or not isinstance(unresolved, dict)
            or 'report' in profile['history_report']):
        raise ValueError('历史报告摘要无效')
    expected = set()
    for source, item in sources.items():
        if (not nonblank(source) or not isinstance(item, dict) or 'report' in item
                or type(item.get('unresolved_count')) is not int or item['unresolved_count'] < 0):
            raise ValueError(f'历史来源计数或摘要无效：{source}')
        if item['unresolved_count']:
            expected.add(source)
            evidence = unresolved.get(source)
            if evidence is not None and (
                    not isinstance(evidence, list) or len(evidence) != item['unresolved_count']
                    or any(not isinstance(row, dict) or row.get('source_id') != source
                           or row.get('student') != student or not isinstance(row.get('row'), dict)
                           or not nonblank(row.get('reason')) for row in evidence)):
                raise ValueError(f'历史未决原文与来源摘要不符：{source}')
    if (unresolved.keys() != expected or profile['history_status'] not in ('unknown', 'partial', 'complete')
            or profile['history_status'] == 'complete' and expected):
        raise ValueError('历史覆盖状态与未决来源不一致')
    references = _references(rows)
    if payload['references'] != references:
        raise ValueError('题目引用清单与数据不符')
    missing = [ident for ident in references['question_ids']
               if not db.execute('SELECT 1 FROM questions WHERE id=?', (ident,)).fetchone()]
    if missing:
        raise ValueError(f'未知题 ID，请先使用既有 migrate-history 历史映射核实题目：{missing}')
    return _event_order(rows)


def export_student(db, student, *, root):
    """Export a canonical student (or its registered alias) as JSON-ready data."""
    root = Path(root).resolve()
    db.execute('SAVEPOINT export_student')
    try:
        schema = _schema(db)
        canonical = known_student(db, student, schema, include_history=False)
        if canonical is None:
            raise ValueError(f'找不到规范学生或已登记别名：{student}')
        rows = {table: _row_dicts(db, f'SELECT * FROM {table} WHERE student=? ORDER BY {",".join(keys)}',
                                  (canonical,))
                for table, keys in KEYS.items()}
        profile, = rows['students']
        profile['history_report'], unresolved = _portable_report(
            root, canonical, _json_object(profile['history_report']))
        payload = dict(schema_version=VERSION, student=canonical,
                       counts={table: len(items) for table, items in rows.items()},
                       references=_references(rows), rows=rows, history_unresolved=unresolved)
        _validate(db, payload, schema)
        _json(payload)
        return payload
    finally:
        db.execute('RELEASE export_student')


def _report(root, student, profile, unresolved):
    summary = profile['history_report']
    if not summary:
        return summary, None
    document = dict(version=1, mode='student-import', student=student, sources=summary.get('sources', {}),
                    unresolved=[row for evidence in unresolved.values() if evidence for row in evidence],
                    missing_sources=sorted(source for source, evidence in unresolved.items() if evidence is None))
    content = (_json(document) + '\n').encode('utf-8')
    digest = sha256(content).hexdigest()
    location = f'shards/history_migration/student_import_{digest}/report.json'
    if not (root / location).resolve().is_relative_to(root):
        raise ValueError('本机迁移报告目录须位于指定根目录内')
    stored = dict(summary, report=location)
    if 'sources' in summary:
        stored['sources'] = {source: dict(item, report=location) for source, item in summary['sources'].items()}
    return stored, (root / location, content)


def _publish_report(temp, path, content):
    try:
        os.link(temp, path)
        return
    except FileExistsError:
        raise
    except OSError:
        # exFAT and some network drives lack hard links. Refuse to replace existing evidence.
        destination = path.open('xb')
    try:
        with destination:
            destination.write(content)
            destination.flush()
            os.fsync(destination.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _write_report(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            _publish_report(temp, path, content)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError(f'本机已有不同内容的历史报告：{path}')
    finally:
        temp.unlink(missing_ok=True)


def import_student(db, payload, *, database, root, backup_created=False):
    """Import all rows or return readable conflicts without writing any rows."""
    root, database = Path(root).resolve(), Path(database).resolve()
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise ValueError('导入须由调用方启用 foreign_keys=ON 并执行 BEGIN IMMEDIATE')
    main = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    if not main or not database.is_file() or not database.samefile(main):
        raise ValueError('database 须指向传入连接打开的目标 SQLite 文件')
    schema = _schema(db)
    try:
        events = _validate(db, payload, schema)
        _json(payload)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f'学生转移数据结构无效：{exc}') from exc
    student, rows = payload['student'], payload['rows']
    unresolved = payload['history_unresolved']
    missing = sorted(source for source, evidence in unresolved.items() if evidence is None)
    inserted = dict.fromkeys(KEYS, 0)
    result = dict(student=student, inserted=inserted, conflicts=[], missing_report_sources=missing)
    pending = {}

    def conflict(table, key, differences):
        result['conflicts'].append(dict(table=table, key=key, differences=differences))

    # Both directions matter: a canonical key and an alias share one namespace.
    names = [student, *(row['alias'] for row in rows['student_aliases'])]
    for name in names:
        if not nonblank(name) or name != name.strip():
            raise ValueError(f'学生别名须为非空规范文本：{name!r}')
        try:
            owner = known_student(db, name, schema)
        except StudentError as exc:
            conflict('student_aliases', {'alias': name}, {'student': dict(existing=str(exc), incoming=student)})
            continue
        if owner is not None and owner != student:
            conflict('student_aliases', {'alias': name}, {'student': dict(existing=owner, incoming=student)})

    for table, keys in KEYS.items():
        pending[table] = []
        for row in events if table == 'student_events' else rows[table]:
            key = {field: row[field] for field in keys}
            where = ' AND '.join(f'{field}=?' for field in key)
            current = _row_dicts(db, f'SELECT * FROM {table} WHERE {where}', tuple(key.values()))
            if table == 'packs' and not current:
                current = _row_dicts(db, 'SELECT * FROM packs WHERE student=? AND pack_number=?',
                                     (student, row['pack_number']))
                if current:
                    key = {field: row[field] for field in ('student', 'pack_number')}
            if not current:
                pending[table].append(row)
                continue
            existing, = current
            if table == 'students':
                existing['history_report'], old_evidence = _portable_report(
                    root, student, _json_object(existing['history_report']))
                if old_evidence != unresolved:
                    conflict(table, key, {'history_unresolved': dict(existing=old_evidence, incoming=unresolved)})
            differences = {field: dict(existing=existing[field], incoming=value)
                           for field, value in row.items() if existing[field] != value}
            if differences:
                conflict(table, key, differences)

    # Check new facts in the source and across snapshots. Do not reclassify old target facts.
    if pending['packs'] or pending['student_history'] or pending['student_results']:
        _references(rows, importing=pending)
    for row in pending['packs']:
        number = row['pack_number']
        owner = reserved_number(db, student, number)
        if owner:
            conflict('packs', dict(student=student, pack_number=number),
                     {'pack_number': dict(existing=owner, incoming=number)})
    for row in pending['student_history']:
        if row['pack_id'] is None and adopted_questions(db, student, row['pack_number']) is not None:
            conflict('student_history', {k: row[k] for k in KEYS['student_history']},
                     {'pack_number': dict(existing='已采用包', incoming=row['pack_number'])})
    for row in pending['student_results']:
        number = row['paper_number']
        try:
            question_position(adopted_questions(db, student, number), number, row['question_id'])
        except ValueError as exc:
            conflict('student_results', {k: row[k] for k in KEYS['student_results']},
                     {'question_id': dict(existing=str(exc), incoming=row['question_id'])})
    if result['conflicts']:
        return dict(result, status='conflict')
    if not any(pending.values()):
        return dict(result, status='unchanged')

    report = None
    if pending['students']:
        profile, = pending['students']
        stored, report = _report(root, student, profile, unresolved)
        pending['students'] = [dict(profile, history_report=_json(stored))]
    if not backup_created:
        backup_database(database)
    db.execute('SAVEPOINT import_student')
    try:
        for table, items in pending.items():
            if items:
                fields = tuple(items[0])
                marks = ','.join('?' for _ in fields)
                db.executemany(f'INSERT INTO {table} ({",".join(fields)}) VALUES ({marks})',
                               (tuple(row[field] for field in fields) for row in items))
                inserted[table] = len(items)
        if report:
            _write_report(*report)
    except BaseException:
        db.execute('ROLLBACK TO import_student')
        raise
    finally:
        db.execute('RELEASE import_student')
    return dict(result, status='imported')
