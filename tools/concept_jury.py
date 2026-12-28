"""Run closed-book annotation batches or independent three-seat concept juries."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from annotation_cli import ENGINES, Seat, executable, invoke, invoke_closed_book, jury_seats, model_name, seat_arg
from build_concepts import read_vocab
from card_store import atomic_json
from init_db import ROOT, config, json_line
from concept_checks import (PROMPT, PROTOCOL, V6_HASH, V7_PROMPT, V7_HASH, check_answer,
                            known_terms, prompt_bytes, review_issues, unit_ids)
from concept_review import GUARD, review_bindings
from merge_concepts import effective_concept_topics, validate
from prepare_concept_waves import attachable

FIELDS = {'question_id', 'input_hash', 'vocab_version', 'scope_status', 'required_topics', 'concepts', 'vocab_gap'}
EDGE_FIELDS = {'concept_id', 'role', 'scope', 'evidence'}
TASK_FIELDS = {'question_id', 'input_hash', 'vocab_version', 'topic_code', 'question_type',
               'solution_source', 'parts', 'stem_text', 'solution_text', 'image_refs'}
ROLE_ORDER = ('primary', 'secondary', 'prereq')
SCOPE = re.compile(r'whole|[A-Z](?:,[A-Z])*|[1-9]\d*(?:,[1-9]\d*)*')
OPTION = re.compile(r'(?m)^[A-E]\. ')
FRAMES = ('逐项列出独立考查点，再核对原解和必需章节。',
          '先按原解重建各问的关键物理关系，再独立核查每个选项或小问是否遗漏。',
          '从课程范围反查必需章节，再逐个判定核心考点和借用工具。')


def json_records(path):
    with path.open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError as exc:
                    raise ValueError(f'{path}:{number} JSON 格式无效') from exc


def validate_answer(answer, task, ids, topic_codes, *, output=False, names=None):
    keys = FIELDS | ({'confidence'} if output else set())
    if names is not None:
        keys.add('checks')
    if not isinstance(answer, dict) or set(answer) != keys:
        raise ValueError('结果字段与标注格式不一致')
    for key in ('question_id', 'input_hash', 'vocab_version'):
        if answer[key] != task[key]:
            raise ValueError(f'{key} 与任务不一致')
    required = validate(answer, ids, topic_codes, task['vocab_version'])
    for edge in answer['concepts']:
        if set(edge) != EDGE_FIELDS or (names is None and (
                not SCOPE.fullmatch(edge['scope']) or not edge['evidence'].strip())):
            raise ValueError('关联字段、scope 或 evidence 格式无效')
    if names is not None:
        check_answer(answer, task, names)
    # Only explicit chapters participate in the vote. The transactional merge
    # derives chapters from surviving, non-vetoed concept links.
    return dict(answer, required_topics=required)


def parse_batch(text, tasks, ids, topic_codes, *, names=None, rejects=None):
    text = text.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S)
    payload = json.loads(fenced[1] if fenced else text)
    if not isinstance(payload, dict) or set(payload) != {'results'} or not isinstance(payload['results'], list):
        raise ValueError('批次输出必须为含 results 数组的对象')
    expected = {task['question_id']: task for task in tasks}
    output, seen = {}, set()
    for row in payload['results']:
        ident = row.get('question_id') if isinstance(row, dict) else None
        if not isinstance(ident, str) or ident not in expected or ident in seen:
            raise ValueError('批次含额外、重复或无效题目 ID')
        seen.add(ident)
        try:
            output[ident] = validate_answer(row, expected[ident], ids, topic_codes, names=names)
        except ValueError as exc:
            if rejects is None:
                raise
            rejects.append(dict(question_id=ident, reason=getattr(exc, 'reason', 'invalid_result'),
                                detail=str(exc)[:320]))
    if seen != expected.keys():
        raise ValueError('批次遗漏题目')
    return output


def reorder_options(text, rng):
    starts = list(OPTION.finditer(text))
    if len(starts) < 2 or len({match[0][0] for match in starts}) != len(starts):
        return text
    bounds = [match.start() for match in starts] + [len(text)]
    original = [text[a:b].rstrip('\n') for a, b in zip(bounds, bounds[1:])]
    options = original.copy()
    rng.shuffle(options)
    if options == original:
        options = options[1:] + options[:1]
    return text[:bounds[0]] + '\n'.join(options)


def invoke_packet(seat, prompt, timeout, *, images=()):
    if images:
        return invoke_closed_book(seat, prompt, timeout, binary=executable(seat.engine), images=images)
    return invoke(seat, prompt, timeout)


def attachment_error(exc):
    return [dict(error=str(exc), seconds=0, attachment_error=True)]


class BatchRunner:
    def __init__(self, prompt, vocab, topics, timeout, caller=invoke_packet, *, root=None):
        self.prompt = prompt
        self.vocab = vocab
        self.topics = topics
        self.timeout = timeout
        self.caller = caller
        self.root = root or ROOT
        self.ids = {row['id'] for row in vocab['items']}
        self.topic_codes = [row['code'] for row in topics]
        self.topic_by_id = effective_concept_topics(vocab['items'])
        self.labels = known_terms(vocab)
        self.names = self.labels if prompt.startswith('闭卷物理考点标注 v7\n') else None

    def materials(self, tasks, seats):
        for task in tasks:
            ident, refs = task['question_id'], task['image_refs']
            if not isinstance(refs, list) or any(not isinstance(ref, dict) or
                    not isinstance(ref.get('id'), str) or not isinstance(ref.get('blocks'), list) for ref in refs):
                raise ValueError(f'{ident} 题图附件清单无效')
            ids = {ref['id'] for ref in refs}
            texts = [task['stem_text'], task['solution_text'], *(part['stem_text'] for part in task['parts'])]
            missing = set(re.findall(r'\[(I\d+)\]', '\n'.join(texts))) - ids
            if missing or len(ids) != len(refs):
                raise ValueError(f'{ident} 题图附件编号缺失或重复，缺失项 {sorted(missing)}')
        projected, images = attachable(tasks, root=self.root)
        if images:
            unsupported = sorted({seat.engine for seat in seats if seat.engine != 'codex'})
            if unsupported:
                raise ValueError(f"当前闭卷接口无法向 {', '.join(unsupported)} 传图，请为带图批次选择 codex 席位")
        return projected, images

    def packet(self, tasks, variant, prior=None):
        glossary = list(self.vocab['items'])
        projected = [{key: task[key] for key in TASK_FIELDS} for task in tasks]
        if self.names is not None:
            for item in projected:
                item['parts'] = [{k: part[k] for k in ('part_id', 'stem_text', 'depends_on')}
                                 for part in item['parts']]
                item['check_units'] = unit_ids(item)
        if any(set(ref) != {'id', 'blocks', 'attachment_index'} for t in projected for ref in t['image_refs']):
            raise ValueError('须在组装模型输入前绑定题图附件')
        if variant:
            rng = random.Random(f"{variant}:{tasks[0]['input_hash']}")
            rng.shuffle(glossary)
            for task in projected:
                task['stem_text'] = reorder_options(task['stem_text'], rng)
                task['parts'] = [dict(part, stem_text=reorder_options(part['stem_text'], rng))
                                 for part in task['parts']]
        request = {'topics': self.topics, 'vocabulary': glossary, 'tasks': projected}
        frame = FRAMES[1+(variant-1) % (len(FRAMES)-1)] if variant else FRAMES[0]
        if prior is not None:
            frame += '\n你是裁决席。比较以下三份独立结果的 evidence 与题目原解，再对分歧题完整重标。'
            request['independent_votes'] = prior
        return self.prompt + '\n' + frame + '\n' + json_line(request)

    def attempts(self, tasks, seats, name, prior=None, *, images=None):
        if images is None:
            try:
                tasks, images = self.materials(tasks, [seat for seat, _ in seats])
            except (OSError, ValueError, TypeError, KeyError) as exc:
                return None, attachment_error(exc)
        log = []
        for trial, (seat, variant) in enumerate(seats, 1):
            started = perf_counter()
            entry = dict(slot=name, seat=seat.label, trial=trial)
            try:
                text = self.caller(seat, self.packet(tasks, variant, prior), self.timeout,
                                   **({'images': images} if images else {}))
                rejects = []
                answers = parse_batch(text, tasks, self.ids, self.topic_codes, names=self.names, rejects=rejects)
                if rejects:
                    entry['rejected'] = rejects
            except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
                entry['error'] = (f'CLI 超时（{self.timeout:g} 秒）' if isinstance(exc, subprocess.TimeoutExpired)
                                  else str(exc)[:320])
                entry['seconds'] = round(perf_counter()-started, 3)
                log.append(entry)
            else:
                entry['seconds'] = round(perf_counter()-started, 3)
                return answers, [*log, entry]
        return None, log


def primary(row):
    return frozenset(edge['concept_id'] for edge in row['concepts'] if edge['role'] == 'primary')


def ballot(row):
    """Compare role and original units, never wording or the order of labels."""
    values = {edge['concept_id']: (edge['role'], tuple(sorted(edge['scope'].split(','))))
              for edge in row['concepts']}
    values.update(scope_status=row['scope_status'], required_topics=tuple(sorted(row['required_topics'])),
                  vocab_gap=tuple(sorted(row['vocab_gap'])))
    return values


def disagreements(votes, judge=None):
    """Keep minority candidates visible. A 2:2 split or a novel primary cannot pass silently."""
    ballots = [ballot(row) for row in votes]
    final = ballot(judge) if judge is not None else {}
    conflicts = {}
    for key in sorted(set(final).union(*ballots)):
        choices = [row.get(key) for row in ballots]
        decision = final.get(key)
        if len(set(choices)) == 1 and (judge is None or decision == choices[0]):
            continue
        link = key not in ('required_topics', 'scope_status', 'vocab_gap')
        if link:
            present = [v for v in [*choices, decision] if v]
            if len(present) == 1 and present[0][0] != 'primary':
                continue
        contested = dict(votes=choices)
        if judge is not None:
            contested['judge'] = decision
            if link:
                # Two votes for primary with different scopes still agree on role.
                axes = {'present': bool, 'role': lambda v: v[0] if v else None,
                        'scope': lambda v: v[1] if v else None}
                split = [name for name, project in axes.items()
                         if any(n >= 2 and value != project(decision)
                                for value, n in Counter(map(project, choices)).items())]
                if decision not in choices:
                    split.append('unsupported_pair')
                contested['unresolved'] = split
            elif key == 'scope_status':
                contested['unresolved'] = choices.count(decision) < 2
        conflicts[key] = contested
    return conflicts


def needs_judge(votes, *, legacy=False):
    if legacy:
        return len({(primary(row), row['scope_status']) for row in votes}) == 3
    return bool(disagreements(votes))


def consensus(votes, topics, judge=None):
    edges = {}
    for row in votes:
        for edge in row['concepts']:
            edges.setdefault(edge['concept_id'], []).append(edge)
    arbitrated = {edge['concept_id']: edge for edge in judge['concepts']} if judge else {}
    merged = []
    for ident in sorted(edges.keys() | arbitrated.keys()):
        choices = edges.get(ident, [])
        counts = Counter(edge['role'] for edge in choices)
        agreed = next((role for role in ROLE_ORDER if counts[role] >= 2), None)
        if agreed != 'primary' and ident in arbitrated:
            merged.append(arbitrated[ident])
        elif agreed is not None:
            matches = [edge for edge in choices if edge['role'] == agreed]
            scopes = Counter(edge['scope'] for edge in matches)
            merged.append(max(matches, key=lambda edge: scopes[edge['scope']]))
        elif len(choices) >= 2:
            # A split role cannot manufacture a primary vote.
            merged.append(max(choices, key=lambda edge: ROLE_ORDER.index(edge['role'])))
    voters = [*votes, judge] if judge else votes
    required = {topic for row in voters for topic in row['required_topics']}
    gaps = list(dict.fromkeys(gap for row in voters for gap in row['vocab_gap']))
    status = Counter(row['scope_status'] for row in votes).most_common(1)[0][0]
    if merged and not any(edge['role'] == 'primary' for edge in merged):
        # Keep the curricular union when an unresolved link cannot pass the merge gate.
        merged = []
    return dict(votes[0], concepts=merged, required_topics=[code for code in topics if code in required],
                vocab_gap=gaps, scope_status=status, confidence='consensus')


def jury_batch(pool, runner, batch, seats, judge, *, legacy=False):
    try:
        batch, images = runner.materials(batch, [*seats, judge])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return None, attachment_error(exc), {}
    futures = [pool.submit(runner.attempts, batch, [(seat, k) for k in (0, index, index+3)],
                           f'seat_{index}', images=images)
               for index, seat in enumerate(seats, 1)]
    runs = [future.result() for future in futures]
    log = [entry for _, entries in runs for entry in entries]
    if any(rows is None for rows, _ in runs):
        return None, log, {}
    votes = {task['question_id']: [rows[task['question_id']] for rows, _ in runs] for task in batch
             if all(task['question_id'] in rows for rows, _ in runs)}
    disputed = [task for task in batch if task['question_id'] in votes
                and needs_judge(votes[task['question_id']], legacy=legacy)]
    needed = {task['question_id'] for task in disputed}
    decided = {}
    if disputed:
        prior = {task['question_id']: votes[task['question_id']] for task in disputed}
        subset, attachments = attachable(disputed, source_images=images)
        decided, judge_log = runner.attempts(subset, [(judge, variant) for variant in (0, 4, 7)], 'judge', prior,
                                             images=attachments)
        log.extend(judge_log)
        decided = decided or {}
    output, statistics = {}, Counter(adjudicated=len(decided))
    for task in batch:
        ident = task['question_id']
        if ident not in votes:
            continue
        ruling = decided.get(ident)
        if ident in needed and ruling is None:
            # A valid response for other IDs does not settle this question.
            log.append(dict(rejected=[dict(question_id=ident, reason='missing_ruling',
                                           detail='该题需裁决，但没有通过校验的裁决结果')]))
            continue
        if not legacy and ident in needed:
            conflicts = disagreements(votes[ident], ruling)
            blocked = any(c.get('unresolved') for c in conflicts.values())
            log.append(dict(disputes=[dict(question_id=ident, conflicts=conflicts,
                                           reason='unresolved_jury' if blocked else 'adjudicated')]))
            if blocked:
                continue
        row = consensus(votes[ident], runner.topic_codes, ruling)
        if not legacy and ruling is not None:
            # The role, scope and evidence must come from the same ruling. A
            # judge-only non-primary link has no supporting ballot.
            supported = {e['concept_id'] for v in votes[ident] for e in v['concepts']}
            row['concepts'] = [e for e in ruling['concepts'] if e['concept_id'] in supported]
            if runner.names is not None:
                row.update(checks=ruling['checks'], vocab_gap=ruling['vocab_gap'])
        try:
            row = validate_answer(row, task, runner.ids, runner.topic_codes, output=True, names=runner.names)
        except ValueError as exc:
            log.append(dict(rejected=[dict(question_id=ident, reason=getattr(exc, 'reason', 'invalid_consensus'),
                                           detail=str(exc)[:320])]))
            continue
        output[ident] = row
        for index, vote in enumerate(votes[ident], 1):
            statistics[f'seat_{index}_primary'] += primary(vote) == primary(row)
            statistics[f'seat_{index}_scope'] += vote['scope_status'] == row['scope_status']
            statistics[f'seat_{index}_topics'] += set(vote['required_topics']) == set(row['required_topics'])
    return output, log, dict(statistics)


def append_rows(path, rows):
    with path.open('a', encoding='utf-8', newline='\n') as stream:
        for row in rows:
            stream.write(json_line(row)+'\n')
        stream.flush()
        os.fsync(stream.fileno())


def verify_signature(report, signature, tasks):
    old = report['signature']
    if old == signature:
        return
    # Pre-v7 reports did not record batch size. Only continue if every
    # observed original batch is a valid partition under the requested size.
    if 'batch_size' not in old and old.get('protocol') == 'concept-topics-v2':
        names = list(tasks)
        size = signature['batch_size']
        groups = {tuple(names[i:i+size]) for i in range(0, len(names), size)}
        if (all(tuple(b['ids']) in groups for b in report['batches']) and
                old == {key: value for key, value in signature.items()
                        if key not in ('batch_size', 'topics_sha256', 'workers', 'timeout')}):
            report['signature'] = signature
            return
    raise ValueError('续跑的任务、提示词、词表、席位或批次参数与原运行不一致')


def review_records(tasks, results, batches, names):
    """Rebuild the current review queue by ID. Retries supersede earlier failures."""
    issues = {}
    for batch in batches:
        for ident in batch['ids']:
            issues[ident] = []
        for attempt in batch['attempts']:
            for row in attempt.get('rejected', ()):
                issues[row['question_id']].append(row)
            for row in attempt.get('disputes', ()):
                issues[row['question_id']].append(row)
    for ident, task in tasks.items():
        row = results.get(ident)
        if row is not None:
            notes = [*issues.get(ident, ()), *review_issues(row, task, names)]
        else:
            notes = issues.get(ident) or [dict(reason='incomplete_batch')]
        if notes:
            yield dict(question_id=ident, input_hash=task['input_hash'],
                       blocked=row is None or any(n.get('block') for n in notes), issues=notes)


def run_batch_jobs(args, runner, tasks, seats, judge):
    output, report_path, retry = args.output, args.report, args.retry_out
    # The merge gate locates the candidate marker by the result basename.
    # Check before touching files, including when resuming an interrupted run.
    expected_report = output.resolve().with_suffix('.report.json')
    if runner.names is not None and report_path.resolve() != expected_report:
        raise ValueError(f'v7 候选须保留同名报告，请省略 --report 或指定 {expected_report}')
    queue = output.with_suffix('.review.jsonl')
    if not report_path.exists() and output.exists() and output.stat().st_size:
        raise ValueError('已有标注结果缺少原运行报告，无法安全续跑')
    for path in (output, report_path, retry):
        path.parent.mkdir(parents=True, exist_ok=True)
    prior = json.loads(report_path.read_text(encoding='utf-8')) if report_path.exists() else None
    legacy = (args.mode == 'jury' and prior is not None
              and prior['signature'].get('protocol') == 'concept-topics-v2')
    protocol = PROTOCOL if runner.names is not None else 'concept-topics-v2'
    if args.mode == 'jury' and not legacy and runner.names is None:
        protocol = 'concept-topics-v3'
    signature = dict(mode=args.mode, protocol=protocol,
                     seats=[seat.label for seat in seats], batch_size=args.batch_size, workers=args.workers,
                     timeout=runner.timeout, topics_sha256=hashlib.sha256(json_line(runner.topics).encode()).hexdigest(),
                     judge=judge.label if judge else None,
                     prompt_sha256=hashlib.sha256(runner.prompt.encode()).hexdigest(),
                     vocab_sha256=hashlib.sha256(json_line(runner.vocab).encode()).hexdigest(),
                     vocab_version=runner.vocab['version'],
                     task_sha256=hashlib.sha256(json_line(list(tasks.values())).encode()).hexdigest())
    report = dict(signature=signature, batches=[])
    upgrading = prior is not None and 'batch_size' not in prior['signature']
    if prior is not None:
        report = prior
        verify_signature(report, signature, tasks)
    complete = {}
    if output.exists():
        for row in json_records(output):
            ident = row['question_id']
            if ident not in tasks or ident in complete:
                raise ValueError('现有输出包含未知或重复题目')
            if row.pop(GUARD, None) != tasks[ident].get(GUARD):
                raise ValueError('现有输出与复核批次的状态摘要不符')
            validate_answer(row, tasks[ident], runner.ids, runner.topic_codes, output=True, names=runner.names)
            if row['confidence'] != ('llm' if args.mode == 'annotate' else 'consensus'):
                raise ValueError('现有输出与运行模式不一致')
            complete[ident] = row
    recorded = {ident for batch in report['batches'] if batch['ok']
                for ident in batch.get('accepted', batch['ids'])}
    if recorded != complete.keys():
        raise ValueError('原报告与结果中的已完成题号不一致，拒绝续跑')
    if complete or report.get('output_sha256'):
        actual = hashlib.sha256(output.read_bytes()).hexdigest() if output.is_file() else None
        if upgrading and 'output_sha256' not in report:
            report['output_sha256'] = actual
        if not actual or report.get('output_sha256') != actual:
            raise ValueError('原报告缺失结果摘要或标注结果已改变，拒绝续跑')
    pending = [task for ident, task in tasks.items() if ident not in complete]
    batches = [pending[i:i+args.batch_size] for i in range(0, len(pending), args.batch_size)]
    atomic_json(report_path, report)
    failed = []

    def finish(batch, outcome):
        rows, attempts, stats = outcome
        if rows and runner.names is None and not legacy:
            for ident, row in list(rows.items()):
                blockers = [dict(note, question_id=ident) for note in review_issues(row, tasks[ident], runner.labels)
                            if note.get('block')]
                if blockers:
                    attempts.append(dict(rejected=blockers))
                    del rows[ident]
        accepted = rows or {}
        failed.extend(task for task in batch if task['question_id'] not in accepted)
        if not rows:
            for entry in attempts:
                if entry.get('attachment_error'):
                    print(entry['error'], file=sys.stderr)
        else:
            # Only the local result, never a vote or the judge's packet, carries the guard.
            for task in batch:
                if GUARD in task and task['question_id'] in rows:
                    rows[task['question_id']][GUARD] = task[GUARD]
            append_rows(output, [rows[t['question_id']] for t in batch if t['question_id'] in rows])
            complete.update(rows)
            report['output_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
        report['batches'].append(dict(ids=[task['question_id'] for task in batch], attempts=attempts,
                                      ok=bool(accepted), accepted=list(accepted), statistics=stats))
        atomic_json(report_path, report)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        if args.mode == 'annotate':
            jobs = {pool.submit(runner.attempts, batch, [(seats[0], 0)]*3, 'annotator'): batch
                    for batch in batches}
            for future in as_completed(jobs):
                rows, log = future.result()
                if rows:
                    rows = {ident: dict(row, confidence='llm') for ident, row in rows.items()}
                finish(jobs[future], (rows, log, {}))
        else:
            # Coordinate adjacent batches separately. Every ballot and decision still
            # runs in the shared worker pool, so a slow seat cannot leave it idle.
            with ThreadPoolExecutor(max_workers=2) as coordinators:
                jobs = {coordinators.submit(jury_batch, pool, runner, batch, seats, judge, legacy=legacy): batch
                        for batch in batches}
                for future in as_completed(jobs):
                    finish(jobs[future], future.result())
    combined = Counter()
    successful = 0
    for batch in report['batches']:
        if batch['ok']:
            successful += len(batch.get('accepted', batch['ids']))
            combined.update(batch['statistics'])
    rates = ({f'seat_{i}': {key: round(combined[f'seat_{i}_{key}']/successful, 4)
                            for key in ('primary', 'scope', 'topics')} for i in range(1, 4)}
             if args.mode == 'jury' and successful else {})
    with TemporaryDirectory(prefix='.concept-retry-', dir=retry.parent) as work:
        pending = Path(work)/'retry.jsonl'
        append_rows(pending, failed)
        pending.replace(retry)
    report.update(completed=len(complete), failed=len(failed), agreement=rates,
                  adjudicated=combined['adjudicated'])
    if not legacy:
        notes = list(review_records(tasks, complete, report['batches'], runner.labels))
        with TemporaryDirectory(prefix='.review-', dir=queue.parent) as work:
            scratch = Path(work)/'review.jsonl'
            append_rows(scratch, notes)
            scratch.replace(queue)
        report.update(review_count=len(notes), review_queue=str(queue))
    atomic_json(report_path, report)
    return dict(completed=len(complete), failed=len(failed), adjudicated=report['adjudicated'],
                agreement=rates, output=str(output), report=str(report_path), retry_out=str(retry))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    for name in ('annotate', 'jury'):
        mode = modes.add_parser(name)
        mode.add_argument('tasks', type=Path, nargs='+')
        mode.add_argument('--output', type=Path, required=True)
        mode.add_argument('--retry-out', type=Path)
        mode.add_argument('--report', type=Path, help='v7 仅允许使用结果旁的同名 .report.json，v6 可自定义')
        mode.add_argument('--prompt', type=Path, default=PROMPT)
        mode.add_argument('--batch-size', type=int, default=12)
        mode.add_argument('--workers', type=int, default=4)
        mode.add_argument('--timeout', type=float, default=90)
        if name == 'annotate':
            mode.add_argument('--engine', choices=ENGINES, required=True)
            mode.add_argument('--model', type=model_name, required=True)
        else:
            mode.add_argument('--seat', type=seat_arg, action='append', help='评审席，共三席，可在本机配置默认值')
            mode.add_argument('--judge', type=seat_arg, help='裁决席，可在本机配置默认值')
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.retry_out = (args.retry_out or args.output.with_suffix('.retry.jsonl')).resolve()
    args.report = (args.report or args.output.with_suffix('.report.json')).resolve()
    outputs = {args.output, args.retry_out, args.report}
    outputs.add(args.output.with_suffix('.review.jsonl'))
    if len(outputs) != 4 or outputs & {path.resolve() for path in [*args.tasks, args.prompt]}:
        parser.error('输出、报告、重试文件和输入路径须分别指定')
    if min(args.batch_size, args.workers, args.timeout) <= 0:
        parser.error('批量大小、并发数和超时须为正数')
    try:
        if args.mode == 'annotate':
            seats, judge = [Seat(args.engine, args.model)], None
        else:
            seats, judge = jury_seats(args.seat, args.judge)
    except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))
    try:
        vocab, _ = read_vocab()
        tasks = {}
        for path in args.tasks:
            bindings = review_bindings(path)
            for row in json_records(path):
                if (not isinstance(row, dict) or not TASK_FIELDS <= row.keys()
                        or row['vocab_version'] != vocab['version']
                        or not isinstance(row['question_id'], str) or not isinstance(row['input_hash'], str)):
                    raise ValueError(f'{path} 的任务字段或词表版本无效')
                ident = row['question_id']
                if bindings:
                    if ident not in bindings or bindings[ident][0] != row['input_hash']:
                        raise ValueError(f'{path} 的复核任务与冻结时的输入不符')
                    row[GUARD] = bindings[ident][1]
                if ident in tasks and tasks[ident] != row:
                    raise ValueError(f'输入包含冲突任务：{ident}')
                tasks[ident] = row
        expected = {PROMPT: V6_HASH, V7_PROMPT: V7_HASH}.get(args.prompt.resolve())
        prompt = (prompt_bytes(args.prompt, expected).decode('utf-8') if expected else
                  args.prompt.read_text(encoding='utf-8'))
        runner = BatchRunner(prompt, vocab, config()['topics'], args.timeout)
        result = run_batch_jobs(args, runner, tasks, seats, judge)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result['failed'] > 0)


if __name__ == '__main__':
    raise SystemExit(main())
