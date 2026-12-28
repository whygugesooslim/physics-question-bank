"""Freeze and resume single-seat concept annotations, with optional per-wave publication."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import random
import re
from shutil import copyfile
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from annotation_cli import Seat, executable, invoke_closed_book, scan_model
from build_concepts import VOCAB, read_vocab
from card_store import atomic_json
from concept_jury import BatchRunner, TASK_FIELDS, json_records, validate_answer
from concept_checks import V6_HASH, prompt_bytes, review_issues
from concept_review import offline_review
from profile_rules import get_active_rubric_version
from init_db import ROOT, config, connect, json_line
from prepare_concept_waves import attachable, task_for_question

PROMPT = ROOT / 'config/concept_annotation_prompt.txt'
PROMPT_SHA256 = V6_HASH
GOLD = ROOT / 'tests/fixtures/concept_gold.jsonl'
SHARDS = ROOT / 'shards'
MODES = dict(batch500='concept_batch500', full='concept_full', stale='concept_stale', untagged='concept_untagged')
GROUPS = ('random_val100', 'random_other', 'focus')
# Use only specific signals in the active original solution. Queue entries require human review.
SIGNALS = {
    'P2.concurrent_force_equilibrium': r'二力平衡|两力平衡|共点力平衡|受力平衡|(?:电场力.{0,20}洛伦兹力|洛伦兹力.{0,20}电场力).{0,12}平衡',
    'P2.hookes_law': r'胡克定律',
    'P3.newtons_first_law': r'牛顿第一定律|(?:无场区|无场区域).{0,40}匀速直线',
    'P3.newtons_second_law': r'牛顿第二定律',
    'P3.newtons_third_law': r'牛顿第三定律',
    'P5.universal_gravitation': r'万有引力定律',
    'P6.kinetic_energy_theorem': r'动能定理',
    'P6.mechanical_energy_conservation': r'(?:根据|由|应用|利用)机械能守恒',
    'P7.impulse_momentum_theorem': r'动量定理',
    'P7.momentum_conservation': r'动量守恒定律|(?:根据|由|应用|利用)动量守恒',
    'P9.coulomb_law': r'库仑定律',
    'P10.closed_circuit_ohm_law': r'闭合电路欧姆定律',
    'P10.joule_law': r'焦耳定律',
    'P12.faraday_law': r'法拉第(?:电磁感应)?定律',
    'P12.lenz_law': r'楞次定律',
    'P14.refraction_law': r'折射定律|斯涅尔定律',
    'P15.ideal_gas_law': r'理想气体状态方程',
    'P16.photoelectric_equation': r'爱因斯坦光电效应方程|爱因斯坦光电方程',
}
UNUSED_BEFORE = re.compile(r'(?:不能|不可|无需|不必|也可|还可)(?:直接)?(?:用|使用|应用|利用|根据)?\s*$')
UNUSED_AFTER = re.compile(r'^\s*(?:不适用|不成立|不可用|不能使用)')
MULTIMETER = re.compile(r'多用(?:电)?表|万用表|欧[姆母][表挡档]|电阻[挡档]|欧姆调零')
MULTIMETER_OPERATION = re.compile(
    r'调零|零点调节|调节.{0,16}零(?:点|刻度)|归零|短接.{0,18}表笔|表笔.{0,18}短接'
    r'|(?:表盘|刻度|指针|表针|示数).{0,18}(?:读数|读得|倍率|阻值)|(?:读数|读得).{0,18}(?:刻度|电阻|Ω)'
    r'|(?:更[换改]|换[用到]|选[择用]|旋至|拨至|辨[别认]?).{0,18}(?:[挡档]|倍率)'
    r'|[换辨][挡档]|(?:电阻|欧姆)[挡档].{0,28}(?:读数|示数|倍率)|倍率'
    r'|[×xX]\s*\d+\s*(?:[kKΩ]\s*)?[挡档]|选择开关.{0,20}(?:相连|连[接1-9]|拨|旋|接通)'
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def jsonl(path, rows):
    with TemporaryDirectory(prefix='.scan-', dir=path.parent) as work:
        temporary = Path(work) / 'records'
        with temporary.open('w', encoding='utf-8', newline='\n') as stream:
            stream.writelines(json_line(row) + '\n' for row in rows)
        temporary.replace(path)


def gold_exclusions(db):
    ids = {row['question_id'] for row in json_records(GOLD)}
    if len(ids) != 90:
        raise ValueError('封存开发集必须含 90 个独立题号')
    families = dict(db.execute("""
        SELECT id,family_id FROM questions WHERE id IN (SELECT value FROM json_each(?))
    """, (json_line(sorted(ids)),)))
    if families.keys() != ids:
        raise ValueError('主库缺少封存开发集题号，无法确认其题族排除')
    return ids, set(families.values())


def ready_rows(db, *, full):
    return list(db.execute("""
        SELECT q.id,q.family_id,q.topic_code,q.question_type,q.card_relpath,q.solution_source,
               coalesce(p.integration,0) AS integration,
               q.has_images AND instr(q.stem_text,'图')>0 AS figure,
               (SELECT count(*) FROM question_parts p WHERE p.question_id=q.id)>=2 AS multipart,
               (coalesce(p.integration,0)>=2 OR EXISTS (
                   SELECT 1 FROM question_concepts qc JOIN concepts c ON c.id=qc.concept_id
                   WHERE qc.question_id=q.id AND c.dimension='concept'
                     AND coalesce(c.curriculum_topic,c.topic_code)<>q.topic_code)) AS cross_topic
        FROM questions q LEFT JOIN question_profiles p
          ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=?
        LEFT JOIN question_concept_scopes s ON s.question_id=q.id
        WHERE q.status='ready' AND (NOT ? OR coalesce(s.scope_status,'unverified') NOT IN ('complete','partial'))
        ORDER BY q.id
    """, (get_active_rubric_version(db), full)))


def full_priority(row):
    if row['topic_code'] in ('P3', 'P4', 'P5', 'P6'):
        return 0
    if row['topic_code'] in ('P9', 'P10', 'P11'):
        return 1
    return 2 if row['integration'] >= 1 or row['cross_topic'] else 3


def sample(db, seed):
    excluded_ids, excluded_families = gold_exclusions(db)
    families = defaultdict(list)
    for row in ready_rows(db, full=False):
        if row['id'] not in excluded_ids and row['family_id'] not in excluded_families:
            families[row['family_id']].append(row)
    rng = random.Random(seed)
    if len(families) < 500:
        raise ValueError('排除开发集后不足 500 个 ready 题族')
    random_families = rng.sample(sorted(families), 300)
    validation = set(rng.sample(random_families, 100))
    selected = [(rng.choice(families.pop(family)),
                 'random_val100' if family in validation else 'random_other', None) for family in random_families]
    for label, matches in (
        ('multipart', lambda row: row['multipart']),
        ('experiment', lambda row: row['question_type'] == '实验' or row['topic_code'] == 'P17'),
        ('figure', lambda row: row['figure']),
        ('cross_topic', lambda row: row['cross_topic']),
    ):
        candidates = {family: [row for row in variants if matches(row)] for family, variants in families.items()}
        available = sorted(family for family, variants in candidates.items() if variants)
        if len(available) < 50:
            raise ValueError(f'重点题类别 {label} 不足 50 个可用题族')
        for family in rng.sample(available, 50):
            selected.append((rng.choice(candidates[family]), 'focus', label))
            del families[family]
    rng.shuffle(selected)
    assignments = {row['id']: dict(family_id=row['family_id'], group=group, focus=focus)
                   for row, group, focus in selected}
    return [row for row, _, _ in selected], assignments, excluded_families


def freeze(directory, args, signature, vocabulary):
    if directory.exists():
        meta = json.loads((directory / 'meta.json').read_bytes())
        if meta['signature'] != signature:
            raise ValueError('现有试扫的模式、提示词、词表、抽样或批次配置与冻结记录不一致')
        return meta
    with TemporaryDirectory(prefix='.concept-freeze-', dir=directory.parent) as work:
        stage = Path(work) / 'scan'
        stage.mkdir()
        meta = dict(signature=signature, waves={})
        with closing(connect(readonly=True)) as db:
            db.execute('BEGIN')
            if args.mode == 'batch500':
                rows, assignments, excluded = sample(db, args.seed)
                meta.update(assignments=assignments, excluded_development_families=len(excluded),
                            group_counts=dict(Counter(item['group'] for item in assignments.values())))
                val = stage / 'val100_ids.json'
                atomic_json(val, sorted(ident for ident, item in assignments.items()
                                        if item['group'] == 'random_val100'))
                meta['val100_sha256'] = digest(val)
                waves = {'.': rows}
            else:
                rows = sorted(ready_rows(db, full=True), key=full_priority)
                meta['priority_counts'] = dict(Counter(str(full_priority(row)) for row in rows))
                waves = {f'wave_{i//args.wave_size+1:03d}': rows[i:i+args.wave_size]
                         for i in range(0, len(rows), args.wave_size)}
            for name, batch in waves.items():
                path = stage / name / 'tasks.jsonl'
                path.parent.mkdir(exist_ok=True)
                jsonl(path, (task_for_question(row, vocabulary['version']) for row in batch))
                meta['waves'][name] = dict(total=len(batch), sha256=digest(path))
        atomic_json(stage / 'meta.json', meta)
        stage.rename(directory)
    return meta


def reuse_batch(directory, source, signature):
    with TemporaryDirectory(prefix='.concept-reuse-', dir=directory.parent) as work:
        stage = Path(work) / 'scan'
        if not directory.exists():
            stage.mkdir()
            for name in ('tasks.jsonl', 'meta.json', 'val100_ids.json'):
                copyfile(source / name, stage / name)
            atomic_json(stage / 'scan_signature.json', signature)
            stage.rename(directory)
    for name in ('tasks.jsonl', 'meta.json', 'val100_ids.json'):
        if digest(directory / name) != digest(source / name):
            raise ValueError(f'复用的原批次文件与冻结副本不符：{name}')
    if json.loads((directory / 'scan_signature.json').read_bytes()) != signature:
        raise ValueError('本轮扫描配置与冻结记录不一致')
    meta = json.loads((directory / 'meta.json').read_bytes())
    for key in ('mode', 'taxonomy_sha256', 'vocabulary_sha256'):
        if meta['signature'][key] != signature[key]:
            raise ValueError(f'复用的原批次配置不匹配：{key}')
    return meta


def load_tasks(path, record, version):
    if digest(path) != record['sha256']:
        raise ValueError(f'冻结任务文件已改变：{path}')
    tasks = list(json_records(path))
    if (len(tasks) != record['total'] or len({task['question_id'] for task in tasks}) != len(tasks)
            or any(task.keys() != TASK_FIELDS or task['vocab_version'] != version for task in tasks)):
        raise ValueError(f'任务数、字段或词表版本不符：{path}')
    return tasks


def audit_sample(directory, meta, tasks):
    val_path = directory / 'val100_ids.json'
    val = json.loads(val_path.read_bytes())
    assignments = meta['assignments']
    ids = {task['question_id'] for task in tasks}
    if (len(ids) != 500 or set(assignments) != ids or digest(val_path) != meta['val100_sha256']
            or Counter(item['group'] for item in assignments.values()) != dict(zip(GROUPS, (100, 200, 200)))
            or set(val) != {ident for ident, item in assignments.items() if item['group'] == GROUPS[0]}
            or len(val) != 100):
        raise ValueError('500 题分组或封存验收集校验失败')
    with closing(connect(readonly=True)) as db:
        db.execute('BEGIN')
        excluded_ids, excluded_families = gold_exclusions(db)
        current = dict(db.execute("""
            SELECT id,family_id FROM questions WHERE status='ready' AND id IN (SELECT value FROM json_each(?))
        """, (json_line(sorted(ids)),)))
    if (current != {ident: item['family_id'] for ident, item in assignments.items()}
            or len(set(current.values())) != 500 or ids & excluded_ids
            or set(current.values()) & excluded_families):
        raise ValueError('抽样题状态或题族有变化，开发集隔离检查失败')


def annotate(batch, prompt, vocabulary, topics, timeout, binary, seat, max_attempts=3):
    caller = partial(invoke_closed_book, binary=binary)
    runner = BatchRunner(prompt, vocabulary, topics, timeout, caller=caller, root=ROOT)
    answers, attempts = runner.attempts(batch, [(seat, 0)] * max_attempts, 'annotator')
    if answers is not None:
        answers = {ident: dict(row, confidence='llm') for ident, row in answers.items()}
    return answers, attempts


def multimeter_signals(task, gaps):
    sections = [('stem_text', task['stem_text'])]
    sections.extend((f"part_{part['part_id']}", part['stem_text']) for part in task['parts'])
    sections.append(('solution_text', task['solution_text']))
    sections.extend(('vocab_gap', gap) for gap in gaps)
    if not any(MULTIMETER.search(text) for _, text in sections):
        return []
    hits = []
    for source, text in sections:
        # An instrument in the stem can supply context for an operation in a separate subquestion.
        lines = text.splitlines()
        operation = next(((line, match) for line in lines
                          if (match := MULTIMETER_OPERATION.search(line))), None)
        if operation:
            line, match = operation
            hits.append(dict(source=source, signal=match[0],
                             evidence=line[max(0, match.start()-45):match.end()+65]))
    return hits


def signal_review(task, row, vocabulary):
    marked = {edge['concept_id'] for edge in row['concepts']}
    required = set(row['required_topics'])
    hits = []
    if 'P17' not in required:
        hits.extend(dict(hit, topic_code='P17', missing=['topic'])
                    for hit in multimeter_signals(task, row.get('vocab_gap', ())))
    for concept, expression in SIGNALS.items():
        topic = vocabulary[concept]
        missing = (['concept'] if concept not in marked else []) + (['topic'] if topic not in required else [])
        if not missing:
            continue
        for line in task['solution_text'].splitlines():
            match = re.search(expression, line)
            if (match and not UNUSED_BEFORE.search(line[:match.start()])
                    and not UNUSED_AFTER.match(line[match.end():])):
                hits.append(dict(concept_id=concept, topic_code=topic, signal=match[0], missing=missing,
                                 evidence=line[max(0, match.start()-45):match.end()+65]))
                break
    return hits


def publish_logs(directory, mode, source, runner, *, queue=None):
    vocabulary = runner.topic_by_id
    gap_counts, status = Counter(), Counter()
    gap_questions = 0
    reviewed = []
    for task, row in source:
        status[row['scope_status']] += 1
        gaps = {' '.join(gap.split()) for gap in row.get('vocab_gap', ())}
        gap_questions += bool(gaps)
        gap_counts.update(gaps)
        hits = signal_review(task, row, vocabulary)
        hits.extend(review_issues(row, task, runner.labels))
        if hits:
            reviewed.append(dict(mode=mode, question_id=row['question_id'], input_hash=row['input_hash'],
                                 scope_status=row['scope_status'], signals=hits))
    progress = directory/'progress.json'
    blocked = json.loads(progress.read_bytes()).get('blocked', {}) if progress.is_file() else {}
    for ident, item in blocked.items():
        reviewed.append(dict(mode=mode, question_id=ident, input_hash=item['input_hash'],
                             blocked=True, signals=item['signals']))
    keep_previous = queue is not None
    if queue is None:
        queue = (SHARDS if directory == SHARDS / MODES[mode] else directory) / 'concept_review_queue.jsonl'
    scanned = {row['question_id'] for _, row in source} | blocked.keys()
    other = [row for row in json_records(queue)
             if row.get('mode') != mode or (keep_previous and row['question_id'] not in scanned)
             ] if queue.exists() else []
    jsonl(queue, [*other, *reviewed])
    atomic_json(directory / 'vocab_gap.json', dict(questions=gap_questions, distinct=len(gap_counts),
                                                occurrences=sum(gap_counts.values()), counts=dict(gap_counts)))
    return dict(scope_status_counts=dict(complete=status['complete'], partial=status['partial']),
                signal_review_questions=len(reviewed),
                signal_review_items=sum(len(row['signals']) for row in reviewed),
                vocab_gap_questions=gap_questions, vocab_gap_distinct=len(gap_counts),
                vocab_gap_occurrences=sum(gap_counts.values()))


def scan_wave(folder, tasks, runner, worker, args, *, settle_failures=False):
    output, retry, log_path = (folder / name for name in ('results.jsonl', 'retry.jsonl', 'progress.json'))
    by_id = {task['question_id']: task for task in tasks}
    log = json.loads(log_path.read_bytes()) if log_path.exists() else dict(batches=[], seconds=0)
    blocked = log.setdefault('blocked', {})
    done, seen = {}, set()

    def receive(ident, row):
        task = by_id[ident]
        if (row.get('input_hash') != task['input_hash'] or row.get('vocab_version') != task['vocab_version']
                or row.get('confidence') != 'llm'):
            raise ValueError('结果与单席冻结任务不一致')
        # Do not wait for post-merge logging. Preserve the rejected answer
        # locally, and never present it to the automatic merge command.
        if 'checks' in row:
            notes = [dict(reason='candidate_only', block=True)]
        else:
            try:
                validate_answer(row, task, runner.ids, runner.topic_codes, output=True)
                notes = review_issues(row, task, runner.labels)
            except ValueError as exc:
                notes = [dict(reason=getattr(exc, 'reason', 'invalid_result'), detail=str(exc)[:320], block=True)]
        if any(note.get('block') for note in notes):
            blocked[ident] = dict(input_hash=task['input_hash'], signals=notes, result=row)
            return
        done[ident] = row
        blocked.pop(ident, None)

    if output.exists():
        for row in json_records(output):
            ident = row['question_id']
            if ident not in by_id or ident in seen or row.get('confidence') != 'llm':
                raise ValueError('断点文件含未知题号、重复题号或非单席标注')
            seen.add(ident)
            receive(ident, row)
        if seen - done.keys():
            atomic_json(log_path, log)
            jsonl(output, done.values())
    failed = {ident: by_id[ident] for batch in log['batches'] if not batch['ok']
              for ident in batch['ids'] if ident not in done} if settle_failures else {}
    if settle_failures:
        failed.update((ident, by_id[ident]) for ident in blocked)
    pending = [task for ident, task in by_id.items() if ident not in done and ident not in failed]
    if not pending:
        jsonl(retry, failed.values())
        if not log_path.exists():
            atomic_json(log_path, log)
        return done, log['seconds']
    if not output.exists():
        jsonl(output, ())
    started = perf_counter()
    prior_seconds = log['seconds']
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        batches = [pending[i:i+args.batch_size] for i in range(0, len(pending), args.batch_size)]
        jobs = {pool.submit(worker, batch): batch for batch in batches}
        for job in as_completed(jobs):
            batch = jobs[job]
            ids = [task['question_id'] for task in batch]
            answers, attempts = job.result()
            for attempt in attempts:
                for issue in attempt.get('rejected', []):
                    ident = issue['question_id']
                    blocked[ident] = dict(input_hash=by_id[ident]['input_hash'], signals=[issue])
            for ident, row in (answers or {}).items():
                receive(ident, row)
            missed = [ident for ident in ids if ident not in done]
            failed.update((ident, by_id[ident]) for ident in missed)
            log['batches'].append(dict(ids=ids, attempts=attempts, ok=not missed))
            log.update(completed=len(done), failed=len(failed), seconds=round(prior_seconds+perf_counter()-started, 3))
            atomic_json(log_path, log)
            if answers:
                jsonl(output, (done[ident] for ident in by_id if ident in done))
            if missed:
                jsonl(retry, failed.values())
    jsonl(retry, failed.values())
    return done, log['seconds']


def apply_wave(folder, completed):
    if not completed:
        return None
    command = [sys.executable, str(ROOT / 'tools/merge_concepts.py'), '--apply',
               str(folder / 'results.jsonl'), '--snapshot-out', str(folder / 'merge_snapshot.json')]
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f'{folder.name} 合库失败：{result.stderr.strip()}')
    report = json.loads(result.stdout)
    atomic_json(folder / 'merge_apply.json', report)
    if (report['input_lines'] != completed or report['rejected'] or report['duplicate_lines']
            or report['updated'] + report['unchanged'] != completed):
        raise ValueError(f'{folder.name} 合库预检未通过，详见 {folder / "merge_apply.json"}')
    return report


def finish_wave(folder, tasks, runner, worker, args):
    checkpoint = folder / 'wave_summary.json'
    if checkpoint.exists():
        return json.loads(checkpoint.read_bytes())
    done, scan_seconds = scan_wave(folder, tasks, runner, worker, args, settle_failures=True)
    finishing = perf_counter()
    merge = apply_wave(folder, len(done)) if args.auto_merge else None
    source = [(task, done[task['question_id']]) for task in tasks if task['question_id'] in done]
    stats = publish_logs(folder, 'full', source, runner, queue=SHARDS / 'concept_review_queue.jsonl')
    progress = json.loads((folder / 'progress.json').read_bytes())
    model_calls = sum(not attempt.get('attachment_error', False)
                      for batch in progress['batches'] for attempt in batch['attempts'])
    report = dict(total=len(tasks), completed=len(done), failed=len(tasks)-len(done),
                  scan_seconds=scan_seconds, wall_seconds=round(scan_seconds+perf_counter()-finishing, 3),
                  model_calls=model_calls, merge=merge, **stats)
    atomic_json(checkpoint, report)
    return report


def save_full_progress(directory, meta, reports, retry_tasks, *, final=False):
    status, gaps = Counter(), Counter()
    for wave, report in reports.items():
        status.update(report['scope_status_counts'])
        gaps.update(json.loads((directory / wave / 'vocab_gap.json').read_bytes())['counts'])
    total = sum(record['total'] for record in meta['waves'].values())
    completed = sum(row['completed'] for row in reports.values())
    report = dict(signature=meta['signature'], total=total, completed=completed,
                  merged=sum(row['completed'] for row in reports.values() if row['merge'] is not None),
                  retry_remaining=len(retry_tasks), waves_total=len(meta['waves']),
                  waves_finished=sum(name in reports for name in meta['waves']),
                  wall_seconds=round(sum(row['wall_seconds'] for row in reports.values()), 3),
                  scope_status_counts=dict(complete=status['complete'], partial=status['partial']),
                  vocab_gap=dict(questions=sum(row['vocab_gap_questions'] for row in reports.values()),
                                 distinct=len(gaps), occurrences=sum(gaps.values()), counts=dict(gaps)),
                  waves=reports)
    jsonl(directory / 'retry_queue.jsonl', retry_tasks)
    atomic_json(directory / 'progress_summary.json', report)
    if final:
        atomic_json(directory / 'final_scan_summary.json', report)
    return report


def remaining_tasks(folder, tasks, report, runner, completed):
    """The frozen inputs and validated results are authoritative. Retry files are derived."""
    expected = {task['question_id']: task for task in tasks}
    path = folder/'results.jsonl'
    done = set()
    if path.is_file():
        for row in json_records(path):
            ident = row['question_id']
            if ident not in expected or ident in done or ident in completed or row.get('confidence') != 'llm':
                raise ValueError(f'{folder.name} 已完成结果重复、越界或不是单席结果')
            validate_answer(row, expected[ident], runner.ids, runner.topic_codes, output=True)
            done.add(ident)
    pending = [task for task in tasks if task['question_id'] not in done]
    if (len(tasks) != len(expected) or report['total'] != len(tasks) or
            report['completed'] != len(done) or report['failed'] != len(pending)):
        raise ValueError(f'{folder.name} 冻结任务、实际结果与波次统计不一致')
    completed.update(done)
    retry = folder/'retry.jsonl'
    if not retry.is_file() or retry.read_bytes() != ''.join(json_line(t)+'\n' for t in pending).encode():
        jsonl(retry, pending)
    return pending


def run_full(directory, meta, runner, worker, args):
    reports = {}
    retry_tasks = []
    frozen, completed = set(), set()
    for name, record in meta['waves'].items():
        folder = directory / name
        tasks = load_tasks(folder / 'tasks.jsonl', record, runner.vocab['version'])
        ids = {task['question_id'] for task in tasks}
        if frozen & ids:
            raise ValueError(f'{name} 有跨波次重复题号')
        frozen.update(ids)
        cached = (folder/'wave_summary.json').is_file()
        if not cached and worker is None:
            raise ValueError(f'已有全扫报告但缺少 {name} 的完成记录')
        report = finish_wave(folder, tasks, runner, worker, args)
        reports[name] = report
        retry_tasks.extend(remaining_tasks(folder, tasks, report, runner, completed))
        if cached:
            continue
        save_full_progress(directory, meta, reports, retry_tasks)
        print(json_line(dict(wave=name, completed=report['completed'], failed=report['failed'],
                             wall_seconds=report['wall_seconds'])), flush=True)
    folder = directory / 'retry_wave'
    if retry_tasks and (worker is not None or (folder/'wave_summary.json').is_file()):
        folder.mkdir(exist_ok=True)
        retry_worker = partial(worker, max_attempts=1) if worker is not None else None
        reports[folder.name] = finish_wave(folder, retry_tasks, runner, retry_worker, args)
        retry_tasks = remaining_tasks(folder, retry_tasks, reports[folder.name], runner, completed)
    pending = {task['question_id'] for task in retry_tasks}
    if len(pending) != len(retry_tasks) or completed & pending or completed | pending != frozen:
        raise ValueError('全扫完成题与待重试题存在交集、漏题或重号')
    report = save_full_progress(directory, meta, reports, retry_tasks, final=True)
    print(json_line({key: report[key] for key in ('total', 'completed', 'merged', 'retry_remaining',
                                                 'waves_finished', 'wall_seconds')}), flush=True)
    return int(bool(retry_tasks))


def frozen_prompt():
    return prompt_bytes(PROMPT, PROMPT_SHA256)


def locked_scan(args):
    seat = Seat('codex', args.model)
    prompt = frozen_prompt()
    vocabulary, _ = read_vocab()
    topics = config()['topics']
    signature = dict(mode=args.mode, seed=args.seed if args.mode == 'batch500' else None, seat=seat.label,
                     prompt_sha256=PROMPT_SHA256, vocabulary_sha256=digest(VOCAB),
                     taxonomy_sha256=digest(ROOT / 'config/taxonomy.json'), batch_size=args.batch_size)
    if args.mode == 'full':
        signature.update(wave_size=args.wave_size, workers=args.workers, auto_merge=args.auto_merge)
    directory = args.out_dir.resolve() if args.out_dir else SHARDS / MODES[args.mode]
    directory.parent.mkdir(parents=True, exist_ok=True)
    if args.reuse_batch:
        meta = reuse_batch(directory, args.reuse_batch.resolve(), signature)
    else:
        meta = freeze(directory, args, signature, vocabulary)
    if args.mode == 'batch500':
        tasks = load_tasks(directory / 'tasks.jsonl', meta['waves']['.'], vocabulary['version'])
        audit_sample(directory, meta, tasks)
    total = sum(wave['total'] for wave in meta['waves'].values())
    if args.prepare_only:
        print(json_line(dict(directory=str(directory), total=total, signature=signature,
                             wave_count=len(meta['waves']), priority_counts=meta.get('priority_counts'),
                             group_counts=meta.get('group_counts'))), flush=True)
        return 0
    text = prompt.decode('utf-8')
    runner = BatchRunner(text, vocabulary, topics, args.timeout)
    if args.mode == 'full' and (directory / 'final_scan_summary.json').exists():
        return run_full(directory, meta, runner, None, args)
    binary = executable(seat.engine)
    worker = partial(annotate, seat=seat, prompt=text, vocabulary=vocabulary, topics=topics,
                     timeout=args.timeout, binary=binary)
    if args.mode == 'full':
        return run_full(directory, meta, runner, worker, args)
    source = []
    seconds = 0
    calls = retry_count = 0
    for name, record in meta['waves'].items():
        folder = directory / name
        tasks = load_tasks(folder / 'tasks.jsonl', record, vocabulary['version'])
        done, duration = scan_wave(folder, tasks, runner, worker, args)
        seconds += duration
        source.extend((task, done[task['question_id']]) for task in tasks if task['question_id'] in done)
        progress = json.loads((folder / 'progress.json').read_bytes())
        batches = progress['batches']
        wave_calls = sum(len(batch['attempts']) for batch in batches)
        calls += wave_calls
        retry_count += wave_calls - len({tuple(batch['ids']) for batch in batches if batch['attempts']})
    report = dict(signature=signature, workers=args.workers, total=total, completed=len(source),
                  failed=total-len(source), model_calls=calls, retries=retry_count,
                  wall_seconds=round(seconds, 3), seconds_per_completed=round(seconds/len(source), 3) if source else None,
                  questions_per_second=round(len(source)/seconds, 4) if seconds else None,
                  **publish_logs(directory, args.mode, source, runner))
    atomic_json(directory / 'scan_report.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report['failed'] > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', required=True, choices=MODES,
                        help='stale 离线核对题卡变化，untagged 核对无关联题。配合 --prepare-only 在本机备批')
    parser.add_argument('--model', help='本机 Codex CLI 可用的模型名，续跑须与冻结记录一致')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--batch-size', type=int, default=15, choices=(15, 20))
    parser.add_argument('--wave-size', type=int, default=500)
    parser.add_argument('--auto-merge', action='store_true', help='每波完成后合库并生成快照')
    parser.add_argument('--timeout', type=float, default=420)
    parser.add_argument('--seed', type=int, default=20261203)
    parser.add_argument('--out-dir', type=Path)
    parser.add_argument('--reuse-batch', type=Path, help='复用已冻结的 batch500 任务与原始抽样记录')
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    if args.workers < 1 or args.timeout <= 0 or args.wave_size < 1:
        parser.error('并发数、波次大小与超时须为正数')
    if args.auto_merge and args.mode != 'full':
        parser.error('--auto-merge 仅支持 full')
    if args.reuse_batch and (args.mode != 'batch500' or not args.out_dir
                             or args.reuse_batch.resolve() == args.out_dir.resolve()):
        parser.error('--reuse-batch 仅支持 batch500，须指定不同的 --out-dir')
    if args.mode in ('stale', 'untagged'):
        if args.model:
            parser.error(f'{args.mode} 仅本机核对和备批，无需指定模型')
        directory = args.out_dir.resolve() if args.out_dir else None
        if args.prepare_only and directory is None:
            directory = SHARDS / MODES[args.mode]
        try:
            report = offline_review(args.mode, directory, args.prepare_only, args.wave_size)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            parser.exit(1, f'本机复核失败：{exc}\n')
        print(json_line(report))
        return 0
    try:
        args.model = scan_model(args.model)
    except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))
    SHARDS.mkdir(exist_ok=True)
    # A local SQLite lock is released even when the scanning process is interrupted.
    try:
        with closing(sqlite3.connect(SHARDS / '.concept_scan_lock.sqlite3', timeout=0)) as lock:
            lock.execute('BEGIN EXCLUSIVE')
            return locked_scan(args)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'生产试扫失败：{exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
