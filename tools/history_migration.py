"""Import old history and results from read-only SQLite snapshots."""
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from card_content import UNVERIFIED_BODY, all_runs, block_text, missing_figure_reference, prompt_blocks
from card_store import read_card
from init_db import bank_root, ensure_student_history_schema, history_coverage, json_line, require_bank
from paper_identity import adopted_questions, question_position
from student_identity import StudentError, known_student

FACTS = {
    'student_history': ('student', 'pack_number', 'question_id', 'theme', 'used_at'),
    'student_results': ('student', 'paper_number', 'question_id', 'score', 'max_score',
                        'status', 'error_reason', 'reviewed', 'recorded_at'),
}
SQLITE_HEADER = b'SQLite format 3\0'


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


@contextmanager
def read_only(path):
    """Read a SQLite snapshot without creating WAL sidecars for a quiet bank."""
    wal, shm = (path.with_name(path.name + suffix) for suffix in ('-wal', '-shm'))

    def stamp(file):
        try:
            stat = file.stat()
            return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        except FileNotFoundError:
            return None

    immutable = False
    if not (wal.exists() and shm.exists()):
        before = tuple(map(stamp, (path, wal, shm)))
        with path.open('rb') as handle:
            header = handle.read(20)
        if header[18:20] == b'\x02\x02':
            if before[1] and before[1][1]:
                raise ValueError(f'{path} 有待读取的 WAL 但缺少 -shm；需要同批侧文件或 SQLite 备份快照')
            immutable = True
    uri = path.as_uri() + '?mode=ro' + ('&immutable=1' if immutable else '')
    with closing(sqlite3.connect(uri, uri=True)) as db:
        yield db
    if immutable and before != tuple(map(stamp, (path, wal, shm))):
        raise ValueError(f'{path} 在只读检查期间发生变化，请重试')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def source_paths(path):
    path = path.resolve()
    with path.open('rb') as handle:
        if handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER:
            return {path.as_uri(): path}
    manifest = read_json(path)
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError('来源清单须为非空的 {来源 ID: SQLite 路径}')
    if any(not nonblank(ident) or not nonblank(value) for ident, value in manifest.items()):
        raise ValueError('来源 ID 与 SQLite 路径须为非空文本')
    return {ident: (path.parent / value).resolve() for ident, value in manifest.items()}


def read_mapping(path, sources):
    mapping = read_json(path) if path else {}
    if not isinstance(mapping, dict) or mapping.keys() - sources.keys():
        raise ValueError('映射须使用本批来源 ID 作为键')
    for entry in mapping.values():
        if not isinstance(entry, dict) or entry.keys() - {'students', 'questions'}:
            raise ValueError('各来源映射只接受 students 和 questions')
        for entries in entry.values():
            if not isinstance(entries, dict) or any(
                not nonblank(old) or not isinstance(item, dict) or item.keys() != {'target', 'evidence'}
                or not nonblank(item['target']) or not nonblank(item['evidence'])
                for old, item in entries.items()
            ):
                raise ValueError('每条明确映射须提供非空 target 和 evidence')
    return mapping


def json_safe(row):
    # Preserve atypical SQLite values as well as the ordinary legacy columns.
    return {
        key: {'sqlite_blob_hex': value.hex()} if isinstance(value, bytes)
        else {'sqlite_real': str(value)} if isinstance(value, float) and not isfinite(value)
        else value
        for key, value in row.items()
    }


def snapshot(path):
    with read_only(path) as old:
        old.row_factory = sqlite3.Row
        old.execute('BEGIN')
        tables = {row[0] for row in old.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not tables.intersection(FACTS):
            raise ValueError(f'{path} 缺少 student_history 和 student_results')
        facts = {table: sorted((dict(row) for row in old.execute(f'SELECT * FROM {table}')),
                               key=lambda row: json_line(json_safe(row))) if table in tables else []
                 for table in FACTS}
        # Validate source IDs before mapping. Keep the original evidence and snapshot hash intact.
        invalid_facts = {}
        if 'packs' in tables:
            for table, rows in facts.items():
                for index, row in enumerate(rows):
                    number = row.get(FACTS[table][1])
                    try:
                        paper = adopted_questions(old, row.get('student'), number)
                        question_position(paper, number, row.get('question_id'))
                    except ValueError as exc:
                        invalid_facts[table, index] = str(exc)
        students = sorted((json_safe(dict(row)) for row in old.execute('SELECT student FROM students')),
                          key=json_line) if 'students' in tables else []
        identities = {row.get('question_id') for rows in facts.values() for row in rows
                      if nonblank(row.get('question_id'))}
        questions, locators = {}, {}
        for ident in sorted(identities):
            if 'questions' in tables:
                row = old.execute('SELECT * FROM questions WHERE id=?', (ident,)).fetchone()
                if row:
                    questions[ident] = dict(row)
            if 'question_sources' in tables:
                locators[ident] = [dict(row) for row in old.execute(
                    'SELECT * FROM question_sources WHERE question_id=? '
                    'ORDER BY pool,source_file,source_position', (ident,))]
    payload = dict(students=students, facts={table: [json_safe(row) for row in rows]
                                           for table, rows in facts.items()},
                   questions={key: json_safe(row) for key, row in questions.items()},
                   locators={key: [json_safe(row) for row in rows] for key, rows in locators.items()})
    digest = hashlib.sha256(json_line(payload).encode()).hexdigest()
    return students, facts, questions, locators, digest, invalid_facts


def _complete_text_stem(db, ident, relpath, stem):
    """The figure flag used for search cannot establish a lossless text-only prompt."""
    root = bank_root(db)
    if root is None:
        return False
    try:
        card = read_card(ident, relpath, root=root)
        if (card['question_type'] != '计算' or card['options'] or any(p.get('options') for p in card['parts'])
                or card.get('source_visual') or UNVERIFIED_BODY.intersection(card.get('issues', ()))
                or missing_figure_reference(card)):
            return False
        blocks = list(prompt_blocks(card))
        if any(block['kind'] != 'paragraph' for block in blocks):
            return False
        # Indexed text drops OLE previews, formula structure and super/subscript alignment.
        if any(run['kind'] != 'text' or run.get('semantic_key')
               or run.get('style', {}).get('align', 'text') != 'text' for run in all_runs(blocks)):
            return False
        return '\n'.join(map(block_text, blocks)) == stem
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A missing or unreadable revision still permits an explicit evidence-backed mapping.
        return False


def match_question(db, ident, old, locators, mapping):
    if not nonblank(ident):
        raise ValueError('旧题号缺失')
    old_hash = old.get('content_hash')
    exact = db.execute('SELECT content_hash FROM questions WHERE id=?', (ident,)).fetchone()
    if exact and (not old_hash or exact[0] == old_hash):
        return ident
    if nonblank(old_hash):
        row = db.execute('SELECT id FROM questions WHERE content_hash=?', (old_hash,)).fetchone()
        if row:
            return row[0]

    # The SQLite index can corroborate text-only calculations. It lacks full
    # choices and image content, so those require a hash or explicit evidence.
    matches = {}
    stem = old.get('stem_text')
    if old.get('question_type') == '计算' and old.get('has_images') == 0 and nonblank(stem):
        for source in locators:
            pool, path = source.get('pool'), source.get('source_file')
            number, position = source.get('source_question_no'), source.get('source_position')
            if not (nonblank(pool) and nonblank(path) and
                    (nonblank(number) or isinstance(position, int))):
                continue
            matches.update(db.execute('''
                SELECT q.id, q.card_relpath FROM question_sources s JOIN questions q ON q.id=s.question_id
                WHERE s.pool=? AND s.source_file=?
                  AND (s.source_question_no=? OR s.source_position=?)
                  AND (? IS NULL OR s.year IS NULL OR s.year=?)
                  AND (? IS NULL OR s.region IS NULL OR s.region=?)
                  AND q.question_type='计算' AND q.has_images=0 AND q.stem_text=?
            ''', (pool, path, number if nonblank(number) else None, position,
                  source.get('year'), source.get('year'), source.get('region'), source.get('region'), stem)))
        if len(matches) == 1:
            candidate, relpath = next(iter(matches.items()))
            if _complete_text_stem(db, candidate, relpath, stem):
                return candidate
    if ident in mapping:
        target = mapping[ident]['target']
        if not db.execute('SELECT 1 FROM questions WHERE id=?', (target,)).fetchone():
            raise ValueError(f'明确映射的目标题不存在 {target}')
        return target
    if len(matches) > 1:
        raise ValueError(f'原卷与题干匹配多个目标题 {sorted(matches)}')
    if exact:
        raise ValueError('同 ID 的内容哈希冲突')
    if matches:
        raise ValueError(f'索引题干不足以核实完整题面，请提供明确映射 {next(iter(matches))}')
    raise ValueError('缺少可核实的题目对应')


def fact_values(table, raw, student, ident):
    columns = FACTS[table]
    if not set(columns) <= raw.keys() or not nonblank(raw[columns[1]]):
        raise ValueError('旧事实缺列或包号/卷号缺失')
    values = (student, raw[columns[1]], ident, *(raw[key] for key in columns[3:]))
    if table == 'student_history':
        valid = all(isinstance(value, str) for value in values[3:])
    else:
        score, maximum, status, reason, reviewed, at = values[3:]
        valid = (all(value is None or isinstance(value, (int, float)) and isfinite(value)
                     for value in (score, maximum))
                 and status in ('correct', 'partial', 'wrong', 'ungraded')
                 and isinstance(reason, str) and reviewed in (0, 1) and isinstance(at, str))
    if not valid:
        raise ValueError('旧事实字段与学情表类型或约束不符')
    return values


def plan_import(db, sources, mappings, report_path, now):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not {'questions', 'student_history'} <= tables:
        raise ValueError('目标库缺少 questions 或 student_history')

    def existing_student(name):
        return 'students' in tables and db.execute('SELECT 1 FROM students WHERE student=?', (name,)).fetchone()

    pending, summaries, unresolved, coverages = {}, {}, [], {}
    for source_id, path in sources.items():
        try:
            names, facts, questions, locators, digest, invalid_facts = snapshot(path)
        except sqlite3.Error as exc:
            raise ValueError(f'无法读取来源 {source_id}（{path}）：{exc}') from exc
        mapping = mappings.get(source_id, {})
        student_map = mapping.get('students', {})
        question_map = mapping.get('questions', {})
        keys = {row.get('student') for rows in (names, *facts.values()) for row in rows
                if nonblank(row.get('student'))}
        per_student = Counter()
        outcomes = dict(inserted=0, existing=0, unresolved=0)

        def student_name(raw):
            if nonblank(raw) and raw in student_map:
                target = student_map[raw]['target']
                if raw != target and existing_student(raw):
                    raise ValueError('姓名映射与已有规范学生键冲突')
                target = known_student(db, target, tables) or target
                if target == target.strip() or existing_student(target):
                    earlier = candidate(raw)
                    if earlier and earlier != target and source_id in history_coverage(db, earlier)['sources']:
                        per_student[earlier] += 0
                    return target
                raise ValueError('映射的规范姓名含首尾空白')
            if nonblank(raw):
                resolved = known_student(db, raw, tables)
                if resolved or raw == raw.strip():
                    return resolved or raw
            raise ValueError('缺少规范学生姓名或明确映射')

        def candidate(raw):
            if nonblank(raw):
                name = raw.strip()
                try:
                    resolved = known_student(db, raw, tables)
                except StudentError:
                    return None  # Preserve an ambiguous row without assigning it to either student.
                if resolved:
                    return resolved
                if name in keys or existing_student(name):
                    return name
            return None

        def note_unresolved(table, raw, student, reason, current=None):
            item = dict(source_id=source_id, table=table, student=student,
                        row=json_safe(raw), reason=str(reason))
            if current is not None:
                item['existing'] = json_safe(dict(zip(FACTS[table], current)))
            unresolved.append(item)
            outcomes['unresolved'] += 1
            if student is not None:
                per_student[student] += 1

        for row in names:
            try:
                per_student[student_name(row.get('student'))] += 0
            except ValueError as exc:
                note_unresolved('students', row, candidate(row.get('student')), exc)

        for table, rows in facts.items():
            columns = FACTS[table]
            where = ' AND '.join(f'{name}=?' for name in columns[:3])
            select = f'SELECT {",".join(columns)} FROM {table} WHERE {where}'
            for index, raw in enumerate(rows):
                student, current = None, None
                legacy_name = raw.get('student')
                try:
                    student = student_name(legacy_name)
                    per_student[student] += 0
                    if (table, index) in invalid_facts:
                        raise ValueError(invalid_facts[table, index])
                    ident = raw.get('question_id')
                    target = match_question(db, ident, questions.get(ident, {}), locators.get(ident, []),
                                            question_map)
                    values = fact_values(table, raw, student, target)
                    key = (table, values[:3])
                    current = pending.get(key)
                    if current is None and table in tables:
                        row = db.execute(select, values[:3]).fetchone()
                        current = tuple(row) if row is not None else None
                    if current is None:
                        if 'packs' in tables:
                            paper = adopted_questions(db, student, values[1])
                            if table == 'student_history' and paper is not None:
                                raise ValueError(f'旧用题历史与已采用包同号：{values[1]}')
                            question_position(paper, values[1], target)
                        pending[key] = values
                        outcomes['inserted'] += 1
                    elif current == values:
                        outcomes['existing'] += 1
                    else:
                        raise ValueError('同主键的旧事实与目标记录冲突')
                except ValueError as exc:
                    note_unresolved(table, raw, student or candidate(legacy_name), exc, current)

        summary = dict(path=str(path), sha256=digest, history_count=len(facts['student_history']),
                       result_count=len(facts['student_results']), **outcomes)
        summaries[source_id] = dict(summary, students=dict(per_student), mapping=mapping)
        for student, count in per_student.items():
            coverage = coverages.setdefault(student, history_coverage(db, student)['sources'])
            previous = coverage.get(source_id)
            if previous and previous['sha256'] != digest:
                raise ValueError(f'{student} 的来源 {source_id} 内容已变化；原快照保留，请为不同快照使用新来源 ID')
            coverage[source_id] = dict(summary, unresolved_count=count, report=report_path, at=now)
    students = {}
    for student, coverage in coverages.items():
        outstanding = [item for item in coverage.values() if item['unresolved_count']]
        latest = max(outstanding, key=lambda item: item['at'])['report'] if outstanding else report_path
        students[student] = dict(status='partial' if outstanding else 'complete', sources=coverage,
                                 unresolved_count=sum(item['unresolved_count'] for item in outstanding),
                                 report=latest)
    return pending, dict(sources=summaries, students=students, unresolved=unresolved)


@contextmanager
def _backup_lock(path):
    """Keep one small verification stamp under a process lock released on close."""
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError('恢复点锁须为独立的普通文件')
    with path.open('a+b') as handle:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield handle


def _backup_stamp(path):
    if path.is_symlink():
        raise ValueError('恢复点不能是符号链接')
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return json_line([path.name, info.st_dev, info.st_ino, info.st_size,
                      info.st_mtime_ns, info.st_ctime_ns]).encode()


def _valid_backup(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            require_bank(db)
            return db.execute('PRAGMA integrity_check(1)').fetchone() == ('ok',)
    except ValueError:
        return False
    except sqlite3.DatabaseError as exc:
        # Permission and I/O errors do not establish corruption.
        if (getattr(exc, 'sqlite_errorcode', 0) & 255) not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
            raise
        return False


def _install_backup(source, target):
    def check_lock(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError('备份时数据库被锁定，请结束其他写入后重试')

    with NamedTemporaryFile(dir=target.parent, suffix='.tmp', delete=False) as handle:
        temp = Path(handle.name)
    try:
        with closing(sqlite3.connect(temp)) as copy:
            source.backup(copy, progress=check_lock)
        if not _valid_backup(temp):
            raise ValueError('新恢复点未通过完整性检查，已中止写入')
        if target.exists():
            target.rename(target.with_name(f'{target.name}.damaged-{temp.stem}'))
        temp.rename(target)
    finally:
        temp.unlink(missing_ok=True)


def _prune_backups(folder, database, target):
    older = []
    for path in folder.iterdir():
        if path == target or not path.name.startswith(database.name + '.') or path.is_symlink():
            continue
        try:
            day = date.fromisoformat(path.name[len(database.name) + 1:-8])
        except ValueError:
            continue
        if path.name == f'{database.name}.{day.isoformat()}.sqlite3' and path.is_file():
            older.append(path)
    for path in sorted(older)[:-29]:
        path.unlink()


def backup_database(database):
    """Save the first committed state of the day, before the caller writes or runs DDL."""
    database = Path(database).resolve(strict=True)
    folder = database.parent / 'history_backups'
    if folder.is_symlink():
        raise ValueError('恢复点须在当前主库目录内')
    target = folder / f'{database.name}.{date.today().isoformat()}.sqlite3'
    # Closing a plain file handle can release this process's SQLite locks on POSIX.
    # Let SQLite manage all handles on the active database, including WAL readers.
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
        require_bank(source)
        folder.mkdir(mode=0o700, exist_ok=True)
        with _backup_lock(folder / f'.{database.name}.lock') as state:
            stamp = _backup_stamp(target)
            if stamp and (not target.is_file() or target.samefile(database)):
                raise ValueError('恢复点须为与主库分离的普通文件')
            if stamp and stamp == state.read(1024):
                return target
            if not stamp or not _valid_backup(target):
                _install_backup(source, target)
                stamp = _backup_stamp(target)
            _prune_backups(folder, database, target)
            state.seek(0)
            state.truncate()
            state.write(stamp)
    return target


def migrate_history(db, *, database, root, source, mapping, report, apply):
    """Plan on one SQLite snapshot and apply without replacing any existing fact."""
    sources = source_paths(source)
    if any(path.samefile(database) for path in sources.values()):
        raise ValueError('来源库与目标库须为不同文件')
    mappings = read_mapping(mapping, sources)
    folder = report.resolve()
    report_path = os.path.relpath(folder / 'report.json', root).replace(os.sep, '/')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
    pending, result = plan_import(db, sources, mappings, report_path, now)
    result.update(version=1, mode='apply' if apply else 'dry-run', report=report_path, at=now)
    if not apply:
        return result

    if result['students']:
        backup_database(database)
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / 'report.json').open('x', encoding='utf-8') as handle:
        handle.write(json_line(result) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    if not result['students']:
        return result
    ensure_student_history_schema(db)
    for table in FACTS:
        columns = FACTS[table]
        marks = ','.join('?' for _ in columns)
        db.executemany(f'INSERT INTO {table} ({",".join(columns)}) VALUES ({marks})',
                       (values for (name, _), values in pending.items() if name == table))
    for student, coverage in result['students'].items():
        stored = dict(report=coverage['report'], at=now, sources=coverage['sources'])
        db.execute('''INSERT INTO students (student,updated_at,history_status,history_report)
                      VALUES (?,?,?,?) ON CONFLICT(student) DO UPDATE SET
                      history_status=excluded.history_status, history_report=excluded.history_report''',
                   (student, now, coverage['status'], json_line(stored)))
    return result
