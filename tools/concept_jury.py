"""Run closed-book annotation batches or independent three-seat concept juries."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from build_concepts import read_vocab
from card_store import atomic_json
from init_db import ROOT, config, json_line
from merge_concepts import effective_concept_topics, normalize_required_topics, validate

PROMPT = ROOT/'config/concept_annotation_prompt.txt'
FIELDS = {'question_id', 'input_hash', 'vocab_version', 'scope_status', 'required_topics', 'concepts', 'vocab_gap'}
EDGE_FIELDS = {'concept_id', 'role', 'scope', 'evidence'}
TASK_FIELDS = {'question_id', 'input_hash', 'vocab_version', 'topic_code', 'question_type',
               'solution_source', 'parts', 'stem_text', 'solution_text', 'image_refs'}
ROLE_ORDER = ('primary', 'secondary', 'prereq')
SCOPE = re.compile(r'whole|[A-Z](?:,[A-Z])*|[1-9]\d*(?:,[1-9]\d*)*')
OPTION = re.compile(r'(?m)^[A-E]\. ')
ANSWER_SCHEMA = json.dumps({'type': 'object', 'properties': {'answer': {'type': 'string'}},
                            'required': ['answer'], 'additionalProperties': False})
FRAMES = ('逐项列出独立考查点，再核对原解和必需章节。',
          '先按原解重建各问的关键物理关系，再独立核查每个选项或小问是否遗漏。',
          '从课程范围反查必需章节，再逐个判定核心考点和借用工具。')


@dataclass(frozen=True)
class Seat:
    engine: str
    model: str

    @property
    def label(self):
        return f'{self.engine}:{self.model}'


DEFAULT_SEATS = (Seat('codex', 'gpt-6.2-sol'), Seat('agy', 'gemini-4-hydrogen-high'),
                 Seat('codex', 'gpt-6.1-terra'))
DEFAULT_JUDGE = Seat('codex', 'gpt-6.2-astra')
ALTERNATES = (Seat('codebuddy', 'deepseek-v4.1-flash'), Seat('codebuddy', 'glm-5.3-flash'),
              Seat('codebuddy', 'kimi-k3.1-pro'), Seat('codebuddy', 'hy4std'),
              Seat('agy', 'gemini-4-neon-high'), Seat('agy', 'gemini-4-carbon-high'))


def executable(engine):
    locations = {
        'codebuddy': [Path.home()/'.local/share/tencent-codebuddy-cli/node_modules/.bin/codebuddy'],
        'agy': [Path.home()/'.local/bin/agy'],
        'codex': [Path('/Applications/Codex.app/Contents/MacOS/codex'),
                  Path('/Applications/Codex.app/Contents/Resources/codex'),
                  Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex')],
    }
    for path in [*locations[engine], shutil.which(engine)]:
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return str(path)
    if engine == 'codex':
        for path in Path('/Applications/Codex.app/Contents').rglob('codex'):
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    raise FileNotFoundError(f'找不到 {engine} CLI')


def invoke(seat, prompt, timeout):
    binary = executable(seat.engine)
    env = dict(os.environ)
    if seat.engine == 'codebuddy':
        env['CODEBUDDY_INTERNET_ENVIRONMENT'] = 'internal'
        argv = [binary, '-p', '--model', seat.model, '--output-format', 'json', '--no-session-persistence',
                '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}']
        data = prompt + '\n'
    elif seat.engine == 'agy':
        argv = [binary, '--model', seat.model, '--sandbox', '--disable-slash-commands', '--input-format',
                'stream-json', '--output-format', 'stream-json', '--print-timeout', '0s', '--json-schema',
                ANSWER_SCHEMA, '--settings', '{"permissions":{"deny":["*"]}}']
        data = json_line({'event': 'user', 'message': {'content': prompt}}) + '\n'
    else:
        argv = [binary, 'exec', '--ephemeral', '--skip-git-repo-check', '--ignore-user-config', '--sandbox',
                'read-only', '--json', '-m', seat.model, '-c', 'model_reasoning_effort="low"', '-']
        data = prompt
    with TemporaryDirectory(prefix='concept-cli-') as folder, subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        cwd=folder, env=env, start_new_session=os.name == 'posix',
    ) as process:
        try:
            stdout, stderr = process.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == 'posix':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.communicate()
            raise
    if process.returncode or not stdout.strip():
        if '401' in stderr or 'Authentication required' in stderr:
            raise ValueError('401 认证失败')
        raise ValueError(f'CLI 退出码 {process.returncode}，{stderr.strip()[-220:] or "无正文"}')
    if seat.engine == 'codebuddy':
        event = json.loads(stdout)
        if event.get('is_error') or event.get('subtype') != 'success':
            raise ValueError(f'CodeBuddy 无成功终态：{event.get("subtype")}')
        return event['result']
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if seat.engine == 'agy':
        final = next((event['result'] for event in reversed(events) if event.get('event') == 'result'), {})
        if final.get('status') != 'SUCCESS':
            raise ValueError(f'Antigravity 无成功终态：{final.get("status")}')
        return final['structured_output']['answer']
    if not any(event.get('type') == 'turn.completed' for event in events):
        raise ValueError('Codex 无成功终态')
    return next((event['item']['text'] for event in reversed(events) if event.get('type') == 'item.completed'
                 and event['item'].get('type') == 'agent_message'), '')


def json_records(path):
    with path.open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError as exc:
                    raise ValueError(f'{path}:{number} JSON 格式无效') from exc


def validate_answer(answer, task, ids, topic_codes, *, output=False, topic_by_id=None):
    keys = FIELDS | ({'confidence'} if output else set())
    if not isinstance(answer, dict) or set(answer) != keys:
        raise ValueError('结果字段与标注格式不一致')
    for key in ('question_id', 'input_hash', 'vocab_version'):
        if answer[key] != task[key]:
            raise ValueError(f'{key} 与任务不一致')
    required = validate(answer, ids, topic_codes, task['vocab_version'])
    for edge in answer['concepts']:
        if set(edge) != EDGE_FIELDS or not SCOPE.fullmatch(edge['scope']) or not edge['evidence'].strip():
            raise ValueError('关联字段、scope 或 evidence 格式无效')
    if topic_by_id is not None:
        required = normalize_required_topics(required, (e['concept_id'] for e in answer['concepts']),
                                             topic_by_id, topic_codes)
    return dict(answer, required_topics=required)


def parse_batch(text, tasks, ids, topic_codes, topic_by_id=None):
    text = text.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S)
    payload = json.loads(fenced[1] if fenced else text)
    if not isinstance(payload, dict) or set(payload) != {'results'} or not isinstance(payload['results'], list):
        raise ValueError('批次输出必须为含 results 数组的对象')
    expected = {task['question_id']: task for task in tasks}
    output = {}
    for row in payload['results']:
        ident = row.get('question_id') if isinstance(row, dict) else None
        if not isinstance(ident, str) or ident not in expected or ident in output:
            raise ValueError('批次含额外、重复或无效题目 ID')
        output[ident] = validate_answer(row, expected[ident], ids, topic_codes, topic_by_id=topic_by_id)
    if output.keys() != expected.keys():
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


class BatchRunner:
    def __init__(self, prompt, vocab, topics, timeout, caller=invoke):
        self.prompt = prompt
        self.vocab = vocab
        self.topics = topics
        self.timeout = timeout
        self.caller = caller
        self.ids = {row['id'] for row in vocab['items']}
        self.topic_codes = [row['code'] for row in topics]
        self.topic_by_id = effective_concept_topics(vocab['items'])

    def packet(self, tasks, variant, prior=None):
        glossary = list(self.vocab['items'])
        projected = [{key: task[key] for key in TASK_FIELDS} for task in tasks]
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

    def attempts(self, tasks, seats, name, prior=None):
        log = []
        for trial, (seat, variant) in enumerate(seats, 1):
            started = perf_counter()
            entry = dict(slot=name, seat=seat.label, trial=trial)
            try:
                text = self.caller(seat, self.packet(tasks, variant, prior), self.timeout)
                answers = parse_batch(text, tasks, self.ids, self.topic_codes, self.topic_by_id)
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


def needs_judge(votes):
    signatures = [(primary(row), row['scope_status']) for row in votes]
    return len(set(signatures)) == 3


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


def ballot_attempts(seat, peers, slot):
    # The first three calls use the frozen packet. Diversify retries when an endpoint is unavailable.
    alternatives = [candidate for candidate in (*DEFAULT_SEATS, DEFAULT_JUDGE)
                    if candidate not in peers and candidate != seat]
    if not alternatives:
        alternatives = [candidate for candidate in ALTERNATES if candidate not in peers and candidate != seat]
    alternatives.sort(key=lambda candidate: candidate.engine == seat.engine)
    if alternatives:
        fallback = alternatives[(slot-1) % len(alternatives)]
        second = alternatives[slot % len(alternatives)]
        return [(seat, 0), (fallback, slot), (second, slot+3)]
    return [(seat, 0), (seat, slot), (seat, slot+3)]


def jury_batch(pool, runner, batch, seats, judge):
    futures = [pool.submit(runner.attempts, batch, ballot_attempts(seat, seats, index), f'seat_{index}')
               for index, seat in enumerate(seats, 1)]
    runs = [future.result() for future in futures]
    log = [entry for _, entries in runs for entry in entries]
    if any(rows is None for rows, _ in runs):
        return None, log, {}
    votes = {task['question_id']: [rows[task['question_id']] for rows, _ in runs] for task in batch}
    disputed = [task for task in batch if needs_judge(votes[task['question_id']])]
    decided = {}
    if disputed:
        prior = {task['question_id']: votes[task['question_id']] for task in disputed}
        decided, judge_log = runner.attempts(disputed, [(judge, variant) for variant in (0, 4, 7)], 'judge', prior)
        log.extend(judge_log)
        if decided is None:
            return None, log, {}
    output, statistics = {}, Counter(adjudicated=len(disputed))
    for task in batch:
        ident = task['question_id']
        row = consensus(votes[ident], runner.topic_codes, decided.get(ident))
        row = validate_answer(row, task, runner.ids, runner.topic_codes, output=True, topic_by_id=runner.topic_by_id)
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


def run_batch_jobs(args, runner, tasks, seats, judge):
    output, report_path, retry = args.output, args.report, args.retry_out
    for path in (output, report_path, retry):
        path.parent.mkdir(parents=True, exist_ok=True)
    signature = dict(mode=args.mode, protocol='concept-topics-v1', seats=[seat.label for seat in seats],
                     judge=judge.label if judge else None,
                     prompt_sha256=hashlib.sha256(runner.prompt.encode()).hexdigest(),
                     vocab_sha256=hashlib.sha256(json_line(runner.vocab).encode()).hexdigest(),
                     vocab_version=runner.vocab['version'],
                     task_sha256=hashlib.sha256(json_line(list(tasks.values())).encode()).hexdigest())
    report = dict(signature=signature, batches=[])
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding='utf-8'))
        if report['signature'] != signature:
            raise ValueError('续跑的任务、提示词、词表或席位与原运行不一致')
    complete = set()
    if output.exists():
        for row in json_records(output):
            ident = row['question_id']
            if ident not in tasks or ident in complete:
                raise ValueError('现有输出包含未知或重复题目')
            validate_answer(row, tasks[ident], runner.ids, runner.topic_codes, output=True)
            if row['confidence'] != ('llm' if args.mode == 'annotate' else 'consensus'):
                raise ValueError('现有输出与运行模式不一致')
            complete.add(ident)
    pending = [task for ident, task in tasks.items() if ident not in complete]
    batches = [pending[i:i+args.batch_size] for i in range(0, len(pending), args.batch_size)]
    atomic_json(report_path, report)
    failed = []

    def finish(batch, outcome):
        rows, attempts, stats = outcome
        if rows is None:
            failed.extend(batch)
        else:
            append_rows(output, [rows[task['question_id']] for task in batch])
            complete.update(rows)
        report['batches'].append(dict(ids=[task['question_id'] for task in batch], attempts=attempts,
                                      ok=rows is not None, statistics=stats))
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
                jobs = {coordinators.submit(jury_batch, pool, runner, batch, seats, judge): batch
                        for batch in batches}
                for future in as_completed(jobs):
                    finish(jobs[future], future.result())
    combined = Counter()
    successful = 0
    for batch in report['batches']:
        if batch['ok']:
            successful += len(batch['ids'])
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
    atomic_json(report_path, report)
    return dict(completed=len(complete), failed=len(failed), adjudicated=report['adjudicated'],
                agreement=rates, output=str(output), report=str(report_path), retry_out=str(retry))


def seat_arg(text):
    engine, _, model = text.partition(':')
    if engine not in ('codebuddy', 'agy', 'codex') or not model:
        raise argparse.ArgumentTypeError('席位格式为 codebuddy:模型、agy:模型或 codex:模型')
    return Seat(engine, model)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    for name in ('annotate', 'jury'):
        mode = modes.add_parser(name)
        mode.add_argument('tasks', type=Path, nargs='+')
        mode.add_argument('--output', type=Path, required=True)
        mode.add_argument('--retry-out', type=Path)
        mode.add_argument('--report', type=Path)
        mode.add_argument('--prompt', type=Path, default=PROMPT)
        mode.add_argument('--batch-size', type=int, default=12)
        mode.add_argument('--workers', type=int, default=4)
        mode.add_argument('--timeout', type=float, default=90)
        if name == 'annotate':
            mode.add_argument('--engine', choices=('codebuddy', 'agy', 'codex'), required=True)
            mode.add_argument('--model', required=True)
        else:
            mode.add_argument('--seat', type=seat_arg, action='append')
            mode.add_argument('--judge', type=seat_arg, default=DEFAULT_JUDGE)
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.retry_out = (args.retry_out or args.output.with_suffix('.retry.jsonl')).resolve()
    args.report = (args.report or args.output.with_suffix('.report.json')).resolve()
    outputs = {args.output, args.retry_out, args.report}
    if len(outputs) != 3 or outputs & {path.resolve() for path in [*args.tasks, args.prompt]}:
        parser.error('输出、报告、重试文件和输入路径须分别指定')
    if min(args.batch_size, args.workers, args.timeout) <= 0:
        parser.error('批量大小、并发数和超时须为正数')
    seats = (Seat(args.engine, args.model),) if args.mode == 'annotate' else (args.seat or DEFAULT_SEATS)
    if args.mode == 'jury' and len(seats) != 3:
        parser.error('jury 需指定恰好三个 --seat')
    try:
        vocab, _ = read_vocab()
        tasks = {}
        for path in args.tasks:
            for row in json_records(path):
                if (not isinstance(row, dict) or not TASK_FIELDS <= row.keys()
                        or row['vocab_version'] != vocab['version']
                        or not isinstance(row['question_id'], str) or not isinstance(row['input_hash'], str)):
                    raise ValueError(f'{path} 的任务字段或词表版本无效')
                ident = row['question_id']
                if ident in tasks and tasks[ident] != row:
                    raise ValueError(f'输入包含冲突任务：{ident}')
                tasks[ident] = row
        runner = BatchRunner(args.prompt.read_text(encoding='utf-8'), vocab, config()['topics'], args.timeout)
        result = run_batch_jobs(args, runner, tasks, seats, getattr(args, 'judge', None))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result['failed'] > 0)


if __name__ == '__main__':
    raise SystemExit(main())
