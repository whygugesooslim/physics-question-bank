"""Back up bank-wide reviews separately from student records. The caller owns the transaction."""
import os
import re

import question_qa as qa
from card_store import CARD_ID
from history_migration import SQLITE_HEADER, read_only
from init_db import config, main_db_path, require_bank
from pack_lock import canonical_json, digest, read_json


FORMAT = 'question-qa-v1'


def _snapshot(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='question_qa'").fetchone():
        raise ValueError('此库没有审题表，无法作为审题恢复点')
    rows = db.execute('SELECT question_id,review_hash,review_json FROM question_qa ORDER BY question_id')
    reviews = [dict(review_hash=key, review=qa._unpack(ident, (key, raw))) for ident, key, raw in rows]
    return dict(format=FORMAT, reviews=reviews, sha256=digest(reviews))


def _inspect(payload):
    if (not isinstance(payload, dict) or payload.keys() != {'format', 'reviews', 'sha256'}
            or payload['format'] != FORMAT or not isinstance(payload['reviews'], list)
            or digest(payload['reviews']) != payload['sha256']):
        raise ValueError('审题备份格式或整批摘要不符')
    records = {}
    units = 0
    verdicts = dict(ok=0, wrong=0, disputed=0)
    for item in payload['reviews']:
        if (not isinstance(item, dict) or item.keys() != {'review_hash', 'review'}
                or not isinstance(item['review'], dict) or item['review'].keys() != qa.FIELDS
                or digest(item['review']) != item['review_hash']):
            raise ValueError('审题记录格式或单题摘要不符')
        record = item['review']
        ident, checks = record['question_id'], record['checks']
        if not isinstance(ident, str) or not CARD_ID.fullmatch(ident) or ident in records:
            raise ValueError(f'无效或重复的审题题号：{ident}')
        if (not isinstance(record['material_hash'], str) or not re.fullmatch('[0-9a-f]{64}', record['material_hash'])
                or not isinstance(checks, dict) or not checks or
                any(not isinstance(c, dict) or any(c.get(k) not in qa.VERDICTS for k in qa.ASPECTS)
                    for c in checks.values())):
            raise ValueError(f'{ident} 的核查项或结论不完整')
        values = {c[k] for c in checks.values() for k in qa.ASPECTS}
        verdicts['wrong' if 'wrong' in values else 'disputed' if 'disputed' in values else 'ok'] += 1
        units += len(checks)
        records[ident] = record
    return records, dict(count=len(records), units=units, verdicts=verdicts, sha256=payload['sha256'])


def backup_reviews(db, path):
    """Keep original digests, including records whose live materials have since changed."""
    payload = _snapshot(db)
    _, result = _inspect(payload)
    raw = (canonical_json(payload) + '\n').encode('utf-8')
    # Exclusive creation also refuses an existing symlink or a previous backup.
    stream = open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600))
    try:
        with stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return dict(result, out=str(path))


def _read(db, path):
    path = path.resolve(strict=True)
    if path.samefile(main_db_path(db)):
        raise ValueError('恢复来源不能是当前主库')
    with path.open('rb') as handle:
        sqlite = handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    if not sqlite:
        return read_json(path)
    with read_only(path) as source:
        source.execute('BEGIN')
        require_bank(source)
        if source.execute('PRAGMA integrity_check(1)').fetchone() != ('ok',):
            raise ValueError('SQLite 恢复点完整性检查失败')
        return _snapshot(source)


def restore_reviews(db, path, *, apply=False):
    """Add missing reviews only. Reject the whole transfer if any row cannot be reconciled."""
    records, result = _inspect(_read(db, path))
    existing = qa._stored(db, records)
    present = {r[0] for r in db.execute('SELECT id FROM questions WHERE id IN (SELECT value FROM json_each(?))',
                                       (canonical_json(list(records)),))}
    topics = {t['code'] for t in config()['topics']}
    terms = qa._vocab(db)
    pending, conflicts, stale, unreadable = [], [], [], []
    for ident, record in records.items():
        if ident not in present:
            conflicts.append(dict(question_id=ident, code='MISSING_QUESTION', message='目标库缺题'))
            continue
        if ident in existing and qa._unpack(ident, existing[ident]) != record:
            conflicts.append(dict(question_id=ident, code='REVIEW_CONFLICT', message='目标库已有不同审定'))
            continue
        try:
            card, key = qa._material(db, ident)
        except (KeyError, OSError, TypeError, ValueError):
            unreadable.append(ident)
            key = None
        if key != record['material_hash']:
            # Never bind old checks to new material. The normal QA gate rejects this mismatch.
            stale.append(ident)
            card = None
        try:
            qa._validate(record, card, topics, terms)
        except (TypeError, ValueError) as exc:
            conflicts.append(dict(question_id=ident, code='INVALID_REVIEW', message=str(exc)))
            continue
        if ident not in existing:
            pending.append((ident, digest(record), canonical_json(record)))
    result.update(unchanged=len(records)-len(conflicts)-len(pending), changes=0, applied=False, conflicts=conflicts,
                  stale=len(stale), stale_ids=stale, unreadable_ids=unreadable)
    if stale:
        result['message'] = '材料变化或无法核实的题目保留原审定摘要，须重新核查后才能使用'
    if conflicts:
        return dict(result, status='conflict', message='整批未写入，请解决冲突后再换库')
    if apply and pending:
        qa._write_reviews(db, pending, insert_only=True)
        written = qa._stored(db, records)
        if any(ident not in written or qa._unpack(ident, written[ident]) != rec for ident, rec in records.items()):
            raise ValueError('审题恢复结果与备份不符，已中止')
        if stale and any(not item['bucket'] for item in qa.check_questions(db, stale).values()):
            raise ValueError('材料已变，未能确认拦截状态，已中止')
        result['applied'] = True
    status = 'unchanged' if not pending else 'restored' if apply else 'checked'
    return dict(result, changes=len(pending), status=status)
