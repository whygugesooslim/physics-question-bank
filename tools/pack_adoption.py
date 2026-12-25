"""Record an explicitly adopted pack and its question history together."""
from contextlib import closing
import json
from pathlib import Path

from check_pack import _history, current_pack_topics
from init_db import connect, ensure_pack_schema
from pack_lock import PackError, canonical_json, read_lock, validated_snapshot
from query_bank import current_question_scopes
from student_events import StudentError, record_adopt_event


def _result(lock, status, adopted_at, audit):
    result = dict(code='OK', status=status, pack_id=lock['pack_id'], lock_hash=lock['lock_hash'],
                  student=lock['student'], pack_number=lock['pack_number'], adopted_at=adopted_at,
                  question_count=len(lock['ordered_items']), warnings=audit['warnings'])
    if 'history_coverage' in audit:
        result['history_coverage'] = audit['history_coverage']
        if audit['history_coverage']['policy'] == 'known-only':
            result['history_note'] = '仅排除已知历史'
    return result


def _existing_adoption(db, lock):
    pack_id = lock['pack_id']
    identity = (lock['student'], lock['pack_number'])
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='packs'").fetchone():
        existing = db.execute('SELECT lock_hash, adopted_at, audit_json FROM packs WHERE pack_id=?',
                              (pack_id,)).fetchone()
        if existing is not None:
            old_hash, adopted_at, audit_json = existing
            if old_hash == lock['lock_hash']:
                return _result(lock, 'already_adopted', adopted_at, json.loads(audit_json))
            raise PackError('PACK_ID_CONFLICT', '该包 ID 已用于另一份锁清单', pack_id=pack_id)

        existing = db.execute('SELECT pack_id FROM packs WHERE student=? AND pack_number=?',
                              identity).fetchone()
        if existing is not None:
            raise PackError('PACK_NUMBER_CONFLICT', '该学生包号已采用另一份锁清单',
                            student=identity[0], pack_number=identity[1], existing_pack_id=existing[0])

    if db.execute('SELECT 1 FROM student_history WHERE student=? AND pack_number=? LIMIT 1',
                  identity).fetchone():
        raise PackError('LEGACY_PACK_CONFLICT', '该包号已被旧历史占用，请核实迁移依据或使用新包号',
                        student=identity[0], pack_number=identity[1])
    return None


def _check_current_eligibility(db, lock, question_ids, history_policy):
    student = lock['student']
    if not db.execute('SELECT 1 FROM students WHERE student=?', (student,)).fetchone():
        raise PackError('STUDENT_NOT_FOUND', '采用须使用学生表中登记的规范学生姓名', student=student)

    spec = lock['resolved_spec']
    family_policy = spec.get('family_policy')
    if (spec.get('history_policy') not in ('strict', 'known-only')
            or family_policy not in ('strict', 'prefer_distinct')):
        raise PackError('LOCK_INVALID', '锁清单的历史或题族策略无效')
    coverage, used, historical_families = _history(db, spec | {
        'history_policy': history_policy or spec['history_policy']})
    if coverage['policy'] == 'strict' and coverage['status'] != 'complete':
        raise PackError('HISTORY_UNRESOLVED', '旧历史覆盖未完成', student=student,
                        history_status=coverage['status'], unresolved_count=coverage['unresolved_count'],
                        report=coverage['report'])

    allowed = current_pack_topics(db, spec)
    if not allowed and not spec.get('allowed_topics'):
        raise PackError('SCOPE_REQUIRED', '首次采用须有明确的已授进度', student=student)

    current = current_question_scopes(db, question_ids, allowed)
    seen = {}
    for position, ident in enumerate(question_ids, 1):
        here = dict(position=position, question_id=ident)
        if ident in used:
            raise PackError('HISTORY_QUESTION_REUSED', '该题已出现在学生用题或作答历史中', **here)
        if ident not in current:
            raise PackError('QUESTION_MISSING', '锁定题目已从主库移除', **here)
        status, family, scope = current[ident]
        if status != 'ready':
            raise PackError('QUESTION_NOT_READY', '锁定题目当前不可出卷', question_status=status, **here)
        if scope == 1:
            raise PackError('OUT_OF_SCOPE', '锁定题目超出当前有效的已授范围', allowed_topics=allowed, **here)
        if scope == 2 and spec.get('scope_mode') != 'best-effort':
            raise PackError('SCOPE_UNVERIFIED', '锁定题目的教学范围尚未核全', **here)
        if family_policy == 'strict':
            if family in historical_families:
                raise PackError('HISTORY_FAMILY_REUSED', '该题当前题族已出现在学生历史中', family_id=family, **here)
            if family in seen:
                raise PackError('DUPLICATE_FAMILY', '锁内两题当前属于同一题族',
                                family_id=family, other_position=seen[family], **here)
            seen[family] = position
    return coverage


def adopt_pack(path, *, history_policy=None):
    """Adopt an audited work directory or lock file; repeat calls require only the lock."""
    if history_policy not in (None, 'strict', 'known-only'):
        raise ValueError('history_policy 须为 strict 或 known-only')
    path = Path(path).expanduser().resolve()
    lock_path = path / 'pack_lock.json' if path.is_dir() else path
    lock = read_lock(lock_path)
    with closing(connect(readonly=True)) as db:
        db.execute('BEGIN')
        existing = _existing_adoption(db, lock)
    if existing is not None:
        return existing

    verified_lock, _ = validated_snapshot(lock_path)
    if verified_lock['lock_hash'] != lock['lock_hash']:
        raise PackError('LOCK_INVALID', '锁清单在核验期间变动，请重新采用')
    lock = verified_lock
    from pack_audit import verify_layout_audit

    try:
        audit = verify_layout_audit(lock_path.parent, lock)
    except PackError:
        raise
    except ValueError as exc:
        raise PackError('LAYOUT_AUDIT_INVALID', str(exc)) from exc

    question_ids = [item['question_id'] for item in lock['ordered_items']]
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        existing = _existing_adoption(db, lock)
        if existing is not None:
            return existing
        coverage = _check_current_eligibility(db, lock, question_ids, history_policy)
        audit = audit | {'history_coverage': coverage}
        ensure_pack_schema(db)
        adopted_at = db.execute('SELECT CURRENT_TIMESTAMP').fetchone()[0]
        fields = ('pack_id', 'student', 'pack_number', 'theme', 'rubric_version', 'spec_hash', 'lock_hash')
        db.execute('''INSERT INTO packs (pack_id,student,pack_number,theme,rubric_version,spec_hash,
                   lock_hash,lock_json,audit_json,adopted_at) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                   (*(lock[key] for key in fields), canonical_json(lock), canonical_json(audit), adopted_at))
        db.executemany('''INSERT INTO student_history (student,question_id,pack_number,theme,used_at,pack_id)
                       VALUES (?,?,?,?,?,?)''',
                       [(lock['student'], ident, lock['pack_number'], lock['theme'], adopted_at, lock['pack_id'])
                        for ident in question_ids])
        try:
            record_adopt_event(db, lock, adopted_at)
        except StudentError as exc:
            details = {key: value for key, value in exc.details.items() if key not in ('code', 'message')}
            raise PackError(exc.code, str(exc), **details) from exc
        return _result(lock, 'adopted', adopted_at, audit)
