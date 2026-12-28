"""Offline review of active concept inputs and per-question merge preconditions."""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from build_concepts import read_vocab
from init_db import connect, json_line
from prepare_concept_waves import attachable, task_for_question

GUARD = 'review_state_sha256'
CARD_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, ParseError)


def annotation_state(db, ident):
    """Read all fields, including human edits to evidence, rejection reasons and dates."""
    scope = db.execute('SELECT * FROM question_concept_scopes WHERE question_id=?', (ident,)).fetchone()

    def links(table):
        return {row['concept_id']: dict(row) for row in db.execute(
            f'SELECT * FROM {table} WHERE question_id=?', (ident,))}

    return (dict(scope) if scope else None, links('question_concepts'), links('question_concept_rejections'))


def state_hash(ident, input_hash, state):
    return sha256(json_line(['concept-review-v1', ident, input_hash, state]).encode()).hexdigest()


def inspect(db, version, prepare, mode):
    rows = db.execute("""
        WITH candidates AS (
            SELECT q.id,q.topic_code,q.question_type,q.solution_source,q.card_relpath,
                   s.scope_status,s.input_hash,s.vocab_version,
                   s.scope_status='complete' AND NOT EXISTS (
                       SELECT 1 FROM question_concepts WHERE question_id=q.id) AS untagged
            FROM questions q JOIN question_concept_scopes s ON s.question_id=q.id
            WHERE q.status='ready' AND s.scope_status IN ('complete','partial')
        )
        SELECT * FROM candidates WHERE ?='stale' OR untagged ORDER BY id
    """, (mode,))
    checked, reasons = Counter(), Counter()
    stale, untagged, pending = [], [], []
    for row in rows:
        ident = row['id']
        checked[row['scope_status']] += 1
        finding = dict(question_id=ident, scope_status=row['scope_status'], card_relpath=row['card_relpath'],
                       stored_hash=row['input_hash'], stored_version=row['vocab_version'])
        reason = None
        try:
            task = task_for_question(row, version)
            # The legacy hash covers declared digests, not the bytes on disk.
            if task['image_refs']:
                attachable([task])
        except CARD_ERRORS as exc:
            reason = 'invalid_card'
            finding.update(detail=str(exc)[:320])
        else:
            if not (row['input_hash'] or '').strip():
                reason = 'missing_input_hash'
            elif row['vocab_version'] != version:
                reason = 'vocab_version_mismatch'
            elif row['input_hash'] != task['input_hash']:
                reason = 'input_hash_mismatch'
            finding.update(active_hash=task['input_hash'])
            # A changed card takes precedence. Its new scope and links are reviewed together.
            if prepare and ((mode == 'stale' and reason) or (mode == 'untagged' and not reason)):
                pending.append((task, state_hash(ident, task['input_hash'], annotation_state(db, ident))))
        if reason:
            stale.append(dict(finding, reason=reason))
            reasons[reason] += 1
        if row['untagged']:
            untagged.append(dict(question_id=ident, topic_code=row['topic_code'], stale_reason=reason))
    overlap = sum(bool(item['stale_reason']) for item in untagged)
    summary = dict(mode=mode, vocab_version=version, checked=sum(checked.values()), by_status=dict(checked),
                   untagged=len(untagged), untagged_also_stale=overlap, prepared=len(pending))
    lists = {'untagged': untagged}
    if mode == 'stale':
        summary.update(current=summary['checked']-len(stale), flagged=len(stale), reasons=dict(reasons),
                       reviewable=len(stale)-reasons['invalid_card'])
        lists['stale'] = stale
    else:
        summary.update(reviewable=len(untagged)-overlap)
    return summary, lists, pending


def offline_review(mode, directory, prepare, wave_size):
    if directory is not None and directory.exists():
        raise ValueError(f'复核目录已存在，请指定新目录：{directory}')
    with closing(connect(readonly=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        summary, lists, pending = inspect(db, read_vocab()[0]['version'], prepare, mode)
    if directory is None:
        return dict(summary, findings=lists[mode])
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.review-', dir=directory.parent) as tmp:
        stage = Path(tmp) / 'scan'
        stage.mkdir()
        waves = {}
        for name, findings in lists.items():
            with (stage / f'{name}.jsonl').open('w', encoding='utf-8', newline='\n') as stream:
                for row in findings:
                    stream.write(json_line(row) + '\n')
        for start in range(0, len(pending), wave_size):
            batch = pending[start:start+wave_size]
            folder = stage / f'wave_{len(waves)+1:03d}'
            folder.mkdir()
            tasks = ''.join(json_line(task)+'\n' for task, _ in batch).encode()
            states = {t['question_id']: token for t, token in batch}
            (folder/'tasks.jsonl').write_bytes(tasks)
            private = json_line(states).encode()
            (folder/'review.json').write_bytes(private)
            waves[folder.name] = dict(total=len(batch), sha256=sha256(tasks).hexdigest(),
                                      review_sha256=sha256(private).hexdigest())
        (stage/'meta.json').write_bytes(json_line(dict(summary, waves=waves)).encode())
        stage.rename(directory)
    return dict(summary, directory=str(directory), wave_count=len(waves))


def review_bindings(path, *, required=False):
    """Keep the on-disk closed-book task schema unchanged. Only the local runner sees the guard."""
    path = path.resolve()
    folder = path.parent
    private = folder/'review.json'
    metadata = folder.parent/'meta.json'
    if path.name == 'tasks.jsonl' and (private.is_file() or metadata.is_file()):
        meta = json.loads(metadata.read_bytes())
        if meta.get('mode') in ('stale', 'untagged'):
            record = meta['waves'][folder.name]
            raw, guards = path.read_bytes(), private.read_bytes()
            if (sha256(raw).hexdigest() != record['sha256']
                    or sha256(guards).hexdigest() != record['review_sha256']):
                raise ValueError(f'{folder} 的复核任务或状态摘要已改变')
            states = json.loads(guards)
            inputs = {r['question_id']: r['input_hash'] for r in map(json.loads, raw.splitlines())}
            if states.keys() != inputs.keys() or len(inputs) != record['total']:
                raise ValueError(f'{folder} 的复核任务与状态摘要题号不符')
            return {ident: (inputs[ident], token) for ident, token in states.items()}
    if required or (path.name == 'tasks.jsonl' and private.exists()):
        raise ValueError(f'缺少对应复核批次：{path}')
    return {}
