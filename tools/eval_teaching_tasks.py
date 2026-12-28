"""只读汇总匿名教学任务。评测不连接题库、不生成试卷，也不调用评审模型。"""
import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from html import escape
import json
import math
import os
from pathlib import Path
import re
from statistics import median


STREAMS = ('tasks', 'runs', 'checks', 'reviews')
SOURCES = {'quote': '原话可核', 'spec': '卷单可核', 'partial': '部分重建'}
OUTCOMES = {'A': 'A 可直接用', 'B': 'B 少量调整', 'C': 'C 大量重选重编',
            'D': 'D 未达目标或违反硬条件', 'insufficient': '证据不足',
            'shortfall': '合理缺额', 'failed': '运行失败', 'mixed': '交付结论不同'}
TYPES = {'teacher': '教师', 'codex': 'Codex'}
ACTIONS = {'keep': '保留', 'adjust': '调整', 'replace': '换题', 'unknown': '待核'}
GROUPS = ('硬条件', '运行失败', '教学评审', '合理缺额', '偏好与告警', '补证')
BIND = 'task_id run_id question_ids artifact_sha256'
EFFORT = dict(seconds='机器秒数', wall_seconds='经过秒数', queries='检索次数', inspected='查阅题数',
              attempts='出稿尝试次数', failed_calls='失败调用数')
BASES = dict(historical_length='原卷长度参照', request='要求题数', teacher='教师规定',
             teacher_preference='题量偏好', spec='可核卷单')
# 拦截常见误带内容。匿名化仍须在采集端完成。
PRIVATE = re.compile(r'(?i)(?:/Users/|/Volumes/|/home/|[a-z]:[\\/]|://|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d))')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def text(value):
    return isinstance(value, str) and value.strip().lower() not in ('', '?', '-', 'unknown', '未知', '待核', '未核')


def code(value, pattern=r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}'):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def codes(values, *, unique=True):
    return (isinstance(values, list) and all(code(s) for s in values)
            and (not unique or len(set(values)) == len(values)))


def fields(row, allowed, where):
    require(isinstance(row, dict) and set(row) <= set(allowed.split()), f'{where} 格式有误或含未声明字段')
    for key, value in row.items():
        if value is not None and key in ('goal', 'difficulty', 'complementarity', 'evidence', 'reason', 'shortage_evidence'):
            require(isinstance(value, str) and not PRIVATE.search(value), f'{where} 的 {key} 请用匿名短句或证据代号')


def unique(rows, field, where):
    index = {}
    require(isinstance(rows, list), f'{where} 应为数组')
    for row in rows:
        require(isinstance(row, dict) and code(row.get(field)), f'{where} 的 {field} 无效')
        require(row[field] not in index, f'{where} 的 {field} 重复')
        index[row[field]] = row
    return index


def validate_task(t, tid):
    fields(t, 'task_id request_id source split sample_id goal difficulty count count_basis hard preferences advisories family_policy evidence', tid)
    require(code(tid, r'[A-Z][0-9]{2,}') and code(t.get('request_id'), r'R[0-9]{2,}[A-Za-z]?'), '请使用匿名任务号和需求号')
    require(code(t.get('source')) and t['source'] in SOURCES and t.get('split') in ('dev', 'holdout'), f'{tid} 来源或分组有误')
    require(t.get('count') is None or type(t['count']) is int and t['count'] > 0, f'{tid} 题数应为正整数或 null')
    require(code(t.get('count_basis', 'request')) and t.get('count_basis', 'request') in BASES, f'{tid} 题数依据有误')
    require('sample_id' not in t or code(t['sample_id']), f'{tid} 题单组代号有误')
    require(t.get('family_policy', 'prefer_distinct') in ('prefer_distinct', 'strict'), f'{tid} 题族策略有误')
    hard, prefs = t.get('hard'), t.get('preferences', [])
    advice = t.get('advisories', [])
    require(codes(hard) and codes(prefs) and codes(advice) and
            len(set(hard + prefs + advice)) == len(hard + prefs + advice),
            f'{tid} 硬条件、偏好和单独提示须分列，不能重叠')


def validate_run(run, tid):
    fields(run, BIND + ' status family_ids reason reason_code evidence requested_count maximum_fill shortage_evidence task_sha256 ' + ' '.join(EFFORT), tid)
    for key in ('requested_count', 'maximum_fill', 'queries', 'inspected', 'attempts', 'failed_calls'):
        require(run.get(key) is None or type(run[key]) is int and run[key] >= 0, f'{tid} 题量有误')
    require(run.get('status') in ('ok', 'shortfall', 'failed'), f'{tid} 运行状态有误')
    require(code(run.get('run_id')) and codes(run.get('question_ids'), unique=False), f'{tid} 运行号或题序有误')
    if 'artifact_sha256' in run:
        require(code(run['artifact_sha256'], r'[a-f0-9]{64}'), f'{tid} 材料摘要有误')
    if 'family_ids' in run:
        require(codes(run['family_ids'], unique=False) and len(run['family_ids']) == len(run['question_ids']),
                f'{tid} 题族数与题数不符')
    require('reason_code' not in run or code(run['reason_code']), f'{tid} 原因代号有误')
    for key in ('seconds', 'wall_seconds'):
        n = run.get(key)
        require(n is None or type(n) in (int, float) and math.isfinite(n) and n >= 0, f'{tid} 耗时有误')


def constraints(task, run, row):
    tid, ids = task['task_id'], run['question_ids']
    advisory = {'layout', 'structure'}
    strict_family = task.get('family_policy') == 'strict'
    if not strict_family:
        advisory.add('family')
    basis = task.get('count_basis', 'request')
    hard = set(task['hard']) - advisory
    if basis in ('historical_length', 'teacher_preference'):
        hard.discard('count')
    elif task.get('count') is not None:
        hard.add('count')
    # 先确定强制规则，再分配提示。提示字段不能降低严格题族、明确题量或同 ID 避重的优先级。
    if strict_family:
        hard.add('family')
    duplicate = len(set(ids)) != len(ids)
    if duplicate:
        hard.add('duplicate_id')
    advisory = (advisory | set(task.get('advisories', []))) - hard
    prefs = set(task.get('preferences', [])) - hard
    if basis == 'teacher_preference':
        prefs.add('count')
    if basis == 'historical_length':
        prefs.discard('count')
    seen = {}
    for key, entry in unique(row.get('checks', []), 'key', tid).items():
        fields(entry, 'key status evidence question_ids reason origin coverage', tid)
        require(entry.get('origin', 'audit') in ('audit', 'review', 'manual'), f'{tid} 检查来源有误')
        require(key == 'count' or key in hard | prefs | advisory, f'{tid} 检查项未在任务中声明')
        state = entry.get('status')
        require(state in ('pass', 'fail', 'warn', 'unknown'), f'{tid} 检查状态有误')
        related = entry.get('question_ids', [])
        require(codes(related) and set(related) <= set(ids), f'{tid} 检查题号不属于本次交付')
        require(entry.get('coverage') in (None, 'whole', 'partial'), f'{tid} 检查覆盖标记有误')
        whole = entry.get('coverage') == 'whole'
        covered = set(related) == set(ids) if 'question_ids' in entry else whole
        if (not text(entry.get('evidence')) or state == 'pass' and (not covered or entry.get('coverage') == 'partial')
                or key in hard and state == 'fail' and not (whole or related)):
            state = 'unknown'
        if key != 'count':
            seen[key] = state
    if task.get('count') is not None and 'count' in hard | prefs:
        seen['count'] = 'pass' if len(ids) == task['count'] else 'fail'
    families = run.get('family_ids', [])
    if len(set(families)) != len(families):
        seen['family'] = 'fail'
    if duplicate:
        seen['duplicate_id'] = 'fail'
    failed = {k for k in hard if seen.get(k) == 'fail'}
    unknown = {k for k in hard if seen.get(k) not in ('pass', 'fail')}
    warnings = {k for k in prefs | advisory if seen.get(k) in ('fail', 'warn')}
    pending = {k for k in prefs | (advisory & seen.keys()) if seen.get(k, 'unknown') == 'unknown'}
    return dict(hard_failed=sorted(failed), hard_unknown=sorted(unknown),
                warnings=sorted(warnings), preference_unknown=sorted(pending))


def assess_review(row, tid, ids):
    fields(row, BIND + ' reviewer_id reviewer_type blind grade goal difficulty complementarity items issues flags evidence reason', tid)
    require(code(row.get('reviewer_id'), r'[A-Za-z]+[0-9]+') and code(row.get('reviewer_type')) and row['reviewer_type'] in TYPES and type(row.get('blind')) is bool, f'{tid} 评审身份或盲审标记有误')
    require(row.get('grade') in ('A', 'B', 'C', 'D', None) and codes(row.get('issues', [])) and codes(row.get('flags', [])), f'{tid} 评审等级或归因有误')
    items = unique(row.get('items', []), 'question_id', tid)
    require(items.keys() <= set(ids), f'{tid} 评审题号不属于本次交付')
    incomplete = set(ids) - items.keys()
    for qid, item in items.items():
        fields(item, 'question_id action evidence', tid)
        require(code(item.get('action')) and item['action'] in ACTIONS, f'{tid} 逐题结论有误')
        if not text(item.get('evidence')) or item['action'] == 'unknown':
            incomplete.add(qid)
    actions = Counter(item['action'] for item in items.values())
    gaps = [k for k in ('grade', 'goal', 'difficulty', 'complementarity', 'evidence') if not text(row.get(k))]
    if not ids or incomplete:
        gaps.append('items')
    if row.get('grade') == 'A' and (actions['adjust'] or actions['replace']):
        gaps.append('grade_action_conflict')
    if row['reviewer_type'] == 'codex' and not row['blind']:
        gaps.append('not_blind')
    return row | dict(actions=dict(actions), missing_ids=sorted(incomplete), gaps=gaps)


def gaps(requested, run, issued):
    # 卷面少选了几题，与供给上限能解释几题，分别记录。未出稿时没有实测卷面缺口。
    actual = len(run.get('question_ids', []))
    total = max(0, requested - actual) if requested and issued else None
    proven = 0
    cap = run.get('maximum_fill')
    if (run.get('status') == 'shortfall' and requested and text(run.get('evidence'))
            and text(run.get('reason')) and run.get('reason_code')):
        if cap is not None and actual <= cap < requested:
            proven = requested - cap
        elif cap is None and text(run.get('shortage_evidence')) and total:
            proven = total
    return dict(gap=total, proven_gap=proven, unexplained_gap=total-proven if total is not None else None)


def evaluate_one(task, run, checks, reviews):
    tid = task['task_id']
    ids = run.get('question_ids', [])
    requested = task.get('count')
    if run.get('task_sha256') is not None:
        require(run['task_sha256'] == digest(task), f'{tid} 任务与运行时冻结的条件不符')
    if run.get('requested_count') is not None and requested is not None:
        require(run['requested_count'] == requested, f'{tid} 运行目标题数与冻结任务不符')
    state = run.get('status')
    issued = state in ('ok', 'shortfall') and bool(ids) and text(run.get('evidence'))
    result = dict(task=task, run=run, checks=checks.get('checks', []), issued=issued, reviews=[],
                  **gaps(requested, run, issued),
                  hard_failed=[], hard_unknown=[], warnings=[], preference_unknown=[])
    if not run:
        return result | dict(outcome='insufficient', paper_grade=None, missing=['run'])
    audited = constraints(task, run, checks)
    if issued:
        result.update(audited)
    for review in unique(reviews, 'reviewer_id', tid).values():
        result['reviews'].append(assess_review(review, tid, ids))
    missing = []
    if not text(task.get('evidence')) or not text(task.get('goal')):
        missing.append('task_evidence')
    if task['source'] == 'partial':
        missing.append('partial_request')
    if not text(run.get('evidence')):
        missing.append('run_evidence')
    if not issued and state == 'ok':
        missing.append('no_draft')
    if result['hard_unknown']:
        missing.append('hard_unknown')
    complete = [r for r in result['reviews'] if not r['gaps']]
    grades = {r['grade'] for r in complete}
    if issued and not reviews:
        missing.append('review')
    if len(complete) < len(reviews):
        missing.append('review_evidence')
    if len(grades) > 1:
        missing.append('disagreement')
    paper = next(iter(grades)) if issued and state == 'ok' and len(grades) == 1 and len(complete) == len(reviews) else None
    outcome = 'insufficient'
    reason = text(run.get('reason')) and text(run.get('evidence'))
    if state == 'failed':
        if reason:
            outcome = 'failed'
        else:
            missing.append('failure_evidence')
    elif issued and set(result['hard_failed']) - ({'count'} if state == 'shortfall' and result['gap'] else set()):
        outcome = 'D'
    elif state == 'shortfall':
        if result['proven_gap'] and not result['unexplained_gap']:
            outcome = 'shortfall'
            result['hard_failed'] = [k for k in result['hard_failed'] if k != 'count']
        else:
            missing.append('unexplained_gap' if result['proven_gap'] else 'shortage_evidence')
    elif paper and not missing:
        outcome = paper
    return result | dict(outcome=outcome, paper_grade=paper, missing=missing)


def tally(rows):
    return dict(Counter(r['outcome'] for r in rows))


def by_unit(rows, field):
    groups = defaultdict(list)
    for r in rows:
        key = r['task'].get(field)
        if key is not None:
            groups[key].append(r)
    return {key: dict(tasks=[r['task']['task_id'] for r in members],
                      outcome=members[0]['outcome'] if len(tally(members)) == 1 else 'mixed')
            for key, members in sorted(groups.items())}


def priorities(rows):
    # 原因分栏，栏内按独立需求数、交付数排序。证据链沿任务号回到原检查及逐题判断。
    buckets = defaultdict(dict)
    for r in rows:
        t, run = r['task'], r['run']

        def add(group, key):
            buckets[group, key][t['task_id']] = t

        for key in r['hard_failed']:
            if key != 'count' or r['outcome'] == 'D':
                add('硬条件', key)
        if r['outcome'] in ('failed', 'shortfall'):
            add(OUTCOMES[r['outcome']], run.get('reason_code', 'other'))
        for key in r['warnings']:
            add('偏好与告警', key)
        for key in r['missing'] + r['hard_unknown']:
            add('补证', key)
        for review in r['reviews']:
            for key in review.get('flags', []):
                add('补证', key)
            if r['paper_grade'] and not review['gaps'] and review['grade'] != 'A':
                for key in review.get('issues') or [review['grade']]:
                    add('教学评审', review['reviewer_type'] + '.' + key)
    result = []
    for (group, key), tasks in buckets.items():
        requests = sorted({t['request_id'] for t in tasks.values()})
        samples = sorted({t['sample_id'] for t in tasks.values() if t.get('sample_id')})
        result.append(dict(group=group, key=key, requests=requests, tasks=sorted(tasks), samples=samples))
    return sorted(result, key=lambda x: (GROUPS.index(x['group']), -len(x['requests']), -len(x['tasks']), x['key']))


def summarize(rows):
    requests, samples = by_unit(rows, 'request_id'), by_unit(rows, 'sample_id')
    timing = {}
    for field in EFFORT:
        values = [r['run'][field] for r in rows if r['run'].get(field) is not None]
        timing[field] = dict(n=len(values), median=median(values) if values else None)
    panels = defaultdict(lambda: dict(tasks=0, complete=0, grades=Counter(), actions=Counter()))
    for row in rows:
        for review in row['reviews']:
            panel = panels[review['reviewer_type'] + '.' + review['reviewer_id']]
            panel['tasks'] += 1
            if row['issued'] and not review['gaps']:
                panel['complete'] += 1
                panel['grades'][review['grade']] += 1
                panel['actions'].update(review['actions'])
    sources = {}
    for source in SOURCES:
        subset = [r for r in rows if r['task']['source'] == source]
        if subset:
            sources[source] = dict(tasks=len(subset), issued=sum(r['issued'] for r in subset),
                                   outcomes=tally(subset), paper_grades=dict(Counter(
                                       r['paper_grade'] for r in subset if r['paper_grade'])))
    return dict(tasks=len(rows), requests=len(requests), samples=len(samples),
                sample_unknown=sum('sample_id' not in r['task'] for r in rows),
                issued=sum(r['issued'] for r in rows), outcomes=tally(rows),
                request_outcomes=tally(requests.values()), sample_outcomes=tally(samples.values()),
                grades=dict(Counter(r['outcome'] for r in rows if r['outcome'] in 'ABCD')),
                paper_grades=dict(Counter(r['paper_grade'] for r in rows if r['paper_grade'])),
                by_source=sources, timing=timing, reviewers=dict(panels))


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(',', ':')).encode()).hexdigest()


def evaluate(data, *, expected_count=None, run_id=None, include_holdout=False):
    require(isinstance(data, dict) and set(data) <= set(STREAMS), '输入只能包含 tasks、runs、checks、reviews')
    require(run_id is None or code(run_id), '批次号无效')
    tasks = unique(data.get('tasks'), 'task_id', '任务')
    require(tasks and (expected_count is None or len(tasks) == expected_count), '任务为空或数量与冻结清单不符')
    groups = {}
    for tid, task in tasks.items():
        validate_task(task, tid)
        for key in ('request_id', 'sample_id'):
            if task.get(key):
                split = groups.setdefault((key, task[key]), task['split'])
                require(split == task['split'], f'{tid} 与另一组共享 {key}，请先修正分组')
    runs = unique(data.get('runs', []), 'task_id', '运行')
    require(runs.keys() <= tasks.keys(), '运行记录不在任务清单')
    for tid, run in runs.items():
        validate_run(run, tid)
        run_id = run_id or run['run_id']
        require(run['run_id'] == run_id, f'{tid} 运行批次不同')
    checks = unique(data.get('checks', []), 'task_id', '检查')
    reviews = defaultdict(list)
    for row in checks.values():
        fields(row, BIND + ' checks', '检查')
    require(isinstance(data.get('reviews', []), list), '评审应为数组')
    for row in list(checks.values()) + data.get('reviews', []):
        require(isinstance(row, dict) and code(row.get('task_id')) and row['task_id'] in runs, '检查或评审缺对应运行')
        tid = row['task_id']
        require(all(row.get(k) == runs[tid].get(k) for k in BIND.split()), f'{tid} 批次、题序或材料摘要不一致')
    for row in data.get('reviews', []):
        reviews[row['task_id']].append(row)
    out = dict(schema_version=1, run_id=run_id, expected=len(tasks),
               input_sha256={k: digest(data.get(k, [])) for k in STREAMS})
    seen = defaultdict(set)
    for split in ('dev', 'holdout'):
        rows = [evaluate_one(tasks[k], runs.get(k, {}), checks.get(k, {}), reviews[k])
                for k in sorted(tasks) if tasks[k]['split'] == split]
        if split == 'holdout' and not include_holdout:
            out['withheld'] = len(rows)
            continue
        out[split] = section = dict(summary=summarize(rows), details=rows,
                                    requests=by_unit(rows, 'request_id'), samples=by_unit(rows, 'sample_id'))
        if split == 'dev':
            section['priorities'] = priorities(rows)
            for row in rows:
                for k in ('question_ids', 'family_ids'):
                    seen[k].update(row['run'].get(k, []))
        else:
            for row in rows:
                row['dev_overlap'] = {k: sorted(seen[k].intersection(row['run'].get(k, []))) for k in seen}
            clean = [r for r in rows if not any(r['dev_overlap'].values())]
            section['excluding_observed_overlap'] = summarize(clean)
    return out


LABELS = dict(run='未收到首稿记录', task_evidence='任务依据不足', partial_request='部分还原',
              run_evidence='运行依据不足', no_draft='无可核首稿', hard_unknown='硬条件未核全',
              review='缺独立评审', review_evidence='评审依据不全或矛盾', disagreement='评审分歧',
              failure_evidence='失败原因待核', shortage_evidence='缺额依据不足', unexplained_gap='题数缺口未说明',
              count='题数', history='历史避重', scope='已授范围', family='题族', structure='卷面结构',
              layout='版式告警', duplicate_id='卷内重复题号', solvability='可作答性',
              answer_correctness='答案正确性', answer_alignment='答案与题位对应', scope_adjudicated='已授范围复核',
              scope_review='教学范围盲审', scope_binding='范围绑定提示', identity='匿名档案绑定提示',
              history_known='已知历史避重', content_integrity='内容完整性', figure_numbering='图号提醒',
              review_preference='教学偏好盲审', explanation='解析说明', shared_paper='共用试卷')


def labels(keys):
    return '、'.join(LABELS.get(k, k) for k in keys) or '—'


def grade_counts(counts):
    return '，'.join(f'{OUTCOMES[k].split()[0]} {counts[k]}' for k in OUTCOMES if k in counts) or '暂无'


def table_row(row):
    t, run = row['task'], row['run']
    opinions = [f"{TYPES[r['reviewer_type']]}{r['reviewer_id']} {'盲评' if r['blind'] else '非盲评'} "
                f"{r.get('grade') or '待核'}，建议换 {r['actions'].get('replace', 0)}，调 {r['actions'].get('adjust', 0)}"
                + ('（待核）' if r['gaps'] else '') for r in row['reviews']]
    return [t['task_id'], t['request_id'], t.get('sample_id', '—'), SOURCES[t['source']],
            '是' if row['issued'] else '否', t.get('count'), t.get('count_basis', 'request'),
            len(run['question_ids']) if row['issued'] else None, row['gap'], row['proven_gap'], row['unexplained_gap'], run.get('maximum_fill'),
            row['paper_grade'] or '—', OUTCOMES[row['outcome']], labels(row['hard_failed']),
            labels(row['hard_unknown']), labels(row['warnings']), labels(row['preference_unknown']),
            labels(row['missing']), ' / '.join(opinions) or '—', *(run.get(k) for k in EFFORT)]


HEADER = '交付 需求 原题单 来源 已出稿 题数基准 基准依据 出稿题数 总缺口 有据缺额 未解释差额 最多可选 纸面等级 综合结论 硬条件未满足 硬条件未核 提示 偏好或告警未核 缺证据 独立意见'.split() + list(EFFORT.values())


def markdown(report):
    lines = ['# 教学任务评测', '',
             f"冻结清单共 {report['expected']} 项。未出稿、合理缺额和证据不足均保留在分母内。",
             '纸面等级只反映具备逐题依据的评审意见。综合结论还核对任务来源和硬条件。'
             '模型建议不代表教师决定，机器耗时和实际经过时间不能换算为教师节省的时间。', '']
    for split, title in [('dev', '开发集'), ('holdout', '留出集')]:
        if split not in report:
            if report['withheld']:
                lines.append(f"留出集 {report['withheld']} 项，本次未展开。")
            continue
        group = report[split]
        s = group['summary']
        lines += [f'## {title}', '',
                  f"出稿 {s['issued']}/{s['tasks']}。纸面可评 {sum(s['paper_grades'].values())} 份，{grade_counts(s['paper_grades'])}。",
                  f"综合可定级 {sum(s['grades'].values())} 份。按交付统计为 {grade_counts(s['outcomes'])}。",
                  f"独立需求 {s['requests']} 组，{grade_counts(s['request_outcomes'])}。"
                  f"已知原题单 {s['samples']} 组，{grade_counts(s['sample_outcomes'])}。原题单未知 {s['sample_unknown']} 份。",
                  '', '|依据|交付|出稿|纸面等级|综合结论|', '|---|---:|---:|---|---|']
        for src, sub in s['by_source'].items():
            lines.append(f"|{SOURCES[src]}|{sub['tasks']}|{sub['issued']}|{grade_counts(sub['paper_grades'])}|{grade_counts(sub['outcomes'])}|")
        timing = [f"{EFFORT[k]} {v['median']:g}（{v['n']} 份）" for k, v in s['timing'].items() if v['n']]
        if timing:
            lines += ['', '按有记录的交付分别计算中位数，' + '，'.join(timing) + '。']
        for seat, panel in s['reviewers'].items():
            typ, name = seat.split('.')
            counts = panel['actions']
            lines += ['', f"{TYPES[typ]} {name} 共评 {panel['tasks']} 份，其中 {panel['complete']} 份依据齐全。"
                      f"在这些评审中建议换题 {counts['replace']} 道，调整 {counts['adjust']} 道。"]
        if split == 'dev':
            lines += ['', '### 优先级依据', '',
                      '按问题类型分列，栏内先看独立需求数，再看交付数。一个需求可有多种问题，各行不能相加。',
                      '', '|类型|原因或意见|独立需求|原题单组|相关交付|', '|---|---|---:|---:|---|']
            for p in group['priorities']:
                lines.append(f"|{p['group']}|{labels([p['key']])}|{len(p['requests'])}|{len(p['samples'])}|{labels(p['tasks'])}|")
        else:
            clean = group['excluding_observed_overlap']
            lines += ['', f"另排除与开发集已知同题、同族的交付后，剩 {clean['tasks']} 份，{grade_counts(clean['outcomes'])}。"
                      '未提供题族时只能核对题号。留出结果不参与优先级统计。']
        lines += ['', '### 交付明细', '']
        for row in group['details']:
            t, run = row['task'], row['run']
            lines += [f"#### {t['task_id']} · {t['request_id']} · {OUTCOMES[row['outcome']]}", '',
                      f"{SOURCES[t['source']]}，{'已出稿' if row['issued'] else '未核实出稿'}。"
                      f"纸面等级 {row['paper_grade'] or '待核'}。题数基准 {t.get('count') or '未定'}"
                      f"（{BASES.get(t.get('count_basis', 'request'), t.get('count_basis'))}），实际出稿 {len(run.get('question_ids', [])) if row['issued'] else '—'}，"
                      f"总缺口 {row['gap'] if row['gap'] is not None else '—'}。"]
            if row['gap'] or row['proven_gap']:
                lines.append(f"- 供给上限可解释 {row['proven_gap']} 题，"
                             f"未解释差额 {row['unexplained_gap'] if row['unexplained_gap'] is not None else '—'}。")
            for k, label in [('hard_failed', '硬条件未满足'), ('hard_unknown', '硬条件未核'),
                             ('warnings', '提示'), ('preference_unknown', '偏好或告警未核'), ('missing', '需补证')]:
                if row[k]:
                    lines.append(f"- **{label}**　{labels(row[k])}")
            if run.get('reason_code'):
                lines.append(f"- 运行原因代号为 {run['reason_code']}，最多可选 {run.get('maximum_fill', '待核')}。")
            for r in row['reviews']:
                lines.append(f"- {TYPES[r['reviewer_type']]} {r['reviewer_id']} {'盲评' if r['blind'] else '非盲评'}"
                             f"给出 {r.get('grade') or '待核'}{'（依据待核）' if r['gaps'] else ''}，"
                             f"建议换 {r['actions'].get('replace', 0)} 题，调整 {r['actions'].get('adjust', 0)} 题。")
                for k, label in [('goal', '教学目标'), ('difficulty', '难度'), ('complementarity', '互补性'), ('reason', '评审理由')]:
                    if k == 'reason' and not r.get(k):
                        continue
                    lines.append(f"  - **{label}**　{escape(' '.join((r.get(k) or '待核').split()))}")
            lines.append('')
    return '\n'.join(lines) + '\n'


def load_json(path):
    def checked(pairs):
        obj = dict(pairs)
        require(len(pairs) == len(obj), '同一对象有重复字段')
        return obj

    raw = path.read_text(encoding='utf-8-sig')
    if path.suffix == '.jsonl':
        return [json.loads(line, object_pairs_hook=checked) for line in raw.splitlines() if line.strip()]
    return json.loads(raw, object_pairs_hook=checked)


def write_report(report, folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    (folder / 'summary.md').write_text(markdown(report), encoding='utf-8')
    with (folder / 'details.csv').open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(['分组'] + HEADER)
        for split, label in [('dev', '开发'), ('holdout', '留出')]:
            for r in report.get(split, {}).get('details', []):
                writer.writerow([label] + table_row(r))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--input', type=Path, help='含四个数组的 JSON')
    source.add_argument('--tasks', type=Path, help='匿名任务清单 JSONL 或 JSON 数组')
    for k in STREAMS[1:]:
        parser.add_argument('--' + k, type=Path, help='JSONL 或 JSON 数组')
    parser.add_argument('--run-id', help='限定重跑批次')
    parser.add_argument('--expected-count', type=int, help='核对冻结任务总数')
    parser.add_argument('--include-holdout', action='store_true', help='单列留出集，仅在方案冻结后使用')
    parser.add_argument('--out', required=True, type=Path, help='新的私有报告目录')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.input:
            require(not any(getattr(args, k) for k in STREAMS), '合并输入不能与分表混用')
            data = load_json(args.input)
        else:
            data = {k: load_json(getattr(args, k)) for k in STREAMS if getattr(args, k)}
        report = evaluate(data, expected_count=args.expected_count, run_id=args.run_id, include_holdout=args.include_holdout)
        write_report(report, args.out)
    except FileExistsError:
        parser.error('输出目录已存在，请另选新目录')
    except OSError:
        parser.error('输入或输出不可用，请核对路径与权限')
    except (ValueError, TypeError, OverflowError) as e:
        parser.error(str(e))
    print(f"任务 {report['expected']}，开发集出稿 {report['dev']['summary']['issued']}，已生成中文明细及汇总。")


if __name__ == '__main__':
    main()
