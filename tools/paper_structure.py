"""Guangdong mock paper structure: slot rules, task form and module balance.

Only ``--gd-mock`` consults this module.  Practice packs and lessons are free-form
and are never checked against these rules.  Every breach is reported as a warning
for ``layout_audit.json``; nothing here refuses to render a paper.
"""
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path


STRUCTURE_PATH = Path(__file__).resolve().parents[1] / 'config/paper_structure.json'


class StructureError(ValueError):
    """Raised when config/paper_structure.json is missing or malformed."""


@lru_cache(maxsize=1)
def _cached(path, stamp):
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise StructureError(f'无法读取 {path.name}：{exc}') from exc
    if not isinstance(raw, dict) or raw.get('version') != 1:
        raise StructureError('paper_structure.json 的 version 须为 1')
    if not isinstance(raw.get('sections'), list) or not raw['sections']:
        raise StructureError('paper_structure.json 的 sections 须为非空数组')
    for key in ('module_groups', 'balance', 'guardrails', 'task_form'):
        if not isinstance(raw.get(key), dict):
            raise StructureError(f'paper_structure.json 的 {key} 须为对象')
    for section in raw['sections']:
        if not isinstance(section, dict) or 'id' not in section:
            raise StructureError('sections 的每一项须为含 id 的对象')
    for name, group in raw['module_groups'].items():
        if not isinstance(group, list) or not group or not all(isinstance(t, str) for t in group):
            raise StructureError(f'module_groups.{name} 须为非空板块码数组')
    known = {topic for group in raw['module_groups'].values() for topic in group}
    for name, rule in raw['balance'].items():
        if not isinstance(rule, dict) or set(rule) != {'label', 'members', 'core', 'allowed'}:
            raise StructureError(f'balance.{name} 须包含 label、members、core、allowed')
        if (not isinstance(rule['members'], list) or not rule['members']
                or set(rule['members']) - set(raw['module_groups'])):
            raise StructureError(f'balance.{name}.members 须引用已登记的模块组')
        for bound in ('core', 'allowed'):
            pair = rule[bound]
            if (not isinstance(pair, list) or len(pair) != 2
                    or not all(type(v) is int for v in pair) or pair[0] > pair[1]):
                raise StructureError(f'balance.{name}.{bound} 须为递增的两个整数')
        if rule['allowed'][0] > rule['core'][0] or rule['allowed'][1] < rule['core'][1]:
            raise StructureError(f'balance.{name} 的 allowed 须包含 core')
    for name, pair in raw['guardrails'].items():
        if (name not in raw['module_groups'] or not isinstance(pair, list) or len(pair) != 2
                or not all(type(v) is int for v in pair) or pair[0] > pair[1]):
            raise StructureError(f'guardrails.{name} 须为已登记模块组的递增整数对')
    # A group with no guardrail is scored but not bounded; experiment questions are
    # counted under the subject they test rather than as a module of their own.
    unguarded = set(raw['module_groups']) - set(raw['guardrails'])
    if unguarded - set(raw.get('unbounded', ())):
        raise StructureError(f'guardrails 未覆盖 {sorted(unguarded)}；'
                             f'若确不设限，请列入 unbounded')
    aliases = raw.get('module_aliases')
    if not isinstance(aliases, dict):
        raise StructureError('paper_structure.json 的 module_aliases 须为对象')
    missing_aliases = set(raw['module_groups']) - set(aliases)
    if missing_aliases:
        raise StructureError(f'module_aliases 缺少 {sorted(missing_aliases)}')
    for name in raw['module_groups']:
        value = aliases.get(name)
        if not isinstance(value, str) or not value.strip():
            raise StructureError(f'module_aliases.{name} 须为非空字符串')
    types = raw['task_form'].get('experiment_question_types')
    if not isinstance(types, list) or any(t not in ('填空', '计算') for t in types):
        raise StructureError('task_form.experiment_question_types 仅支持填空、计算')
    words = raw['task_form'].get('experiment_keywords')
    if not isinstance(words, list) or not words or not all(isinstance(w, str) and w for w in words):
        raise StructureError('task_form.experiment_keywords 须为非空字符串数组')
    return raw


def structure():
    """Return the validated structure mapping, reloading when the file changes."""
    try:
        stamp = STRUCTURE_PATH.stat().st_mtime_ns, STRUCTURE_PATH.stat().st_size
    except OSError as exc:
        raise StructureError(f'缺少试卷结构配置 {STRUCTURE_PATH}') from exc
    return _cached(STRUCTURE_PATH, stamp)


def task_form(card):
    """Infer experiment tasks only for the types explicitly enabled by the configuration."""
    config = structure()['task_form']
    if card['question_type'] not in config['experiment_question_types']:
        return card['question_type']
    words = config['experiment_keywords']
    blocks = list(card['stem'])
    for part in card['parts']:
        blocks.extend(part['blocks'])
    for block in blocks:
        paragraphs = (runs for row in block['rows'] for cell in row for runs in cell) if (
            block.get('kind') == 'table') else (block.get('runs', ()),)
        for runs in paragraphs:
            text = ''.join(run.get('value', '') for run in runs if run['kind'] == 'text')
            if any(word in text for word in words):
                return '实验'
    return '计算'


def module_of(topic_code):
    """Return the module group name for a topic code, or None when ungrouped."""
    for name, topics in structure()['module_groups'].items():
        if topic_code in topics:
            return name
    return None


def _unique_top_module(candidates):
    """Return the strictly most frequent non-experiment module, or None on tie/empty."""
    counts = Counter(candidates)
    if not counts:
        return None
    top = counts.most_common(2)
    if len(top) == 1 or top[0][1] > top[1][1]:
        return top[0][0]
    return None


def resolve_module(card, scope=None):
    """Resolve a card's module group, attributing P17 experiments to their subject."""
    module = module_of(card.get('topic_code'))
    if module != 'experiment' or not isinstance(scope, dict):
        return module
    req_modules = [
        mod for mod in (module_of(topic) for topic in (scope.get('required_topics') or ()))
        if mod is not None and mod != 'experiment'
    ]
    if len(set(req_modules)) == 1:
        return req_modules[0]
    concept_modules = []
    for entry in (scope.get('concept_topics') or ()):
        if not isinstance(entry, dict):
            continue
        topic = entry.get('curriculum_topic') or entry.get('topic_code')
        mod = module_of(topic)
        if mod is not None and mod != 'experiment':
            concept_modules.append(mod)
    resolved = _unique_top_module(concept_modules)
    if resolved is not None:
        return resolved
    resolved = _unique_top_module(req_modules)
    if resolved is not None:
        return resolved
    return 'experiment'


def score_modules(items, points, scopes=None):
    """Return {module: points} for a locked paper in question order."""
    totals = {name: 0 for name in structure()['module_groups']}
    aligned_scopes = scopes if scopes is not None else [None] * len(items)
    for (card, _), score, scope in zip(items, points, aligned_scopes):
        name = resolve_module(card, scope)
        if name is not None:
            totals[name] += score
    return totals


def check_balance(items, points, scopes=None):
    """Compare a paper's module points against the configured bands.

    Returns (warnings, report).  Warnings name the rule, the measured value and
    whether it left the core band or the allowed band.
    """
    config = structure()
    totals = score_modules(items, points, scopes=scopes)
    warnings, report = [], {}
    for name, rule in config['balance'].items():
        value = sum(totals[member] for member in rule['members'])
        core, allowed = rule['core'], rule['allowed']
        report[name] = dict(label=rule['label'], points=value, core=core, allowed=allowed)
        if not allowed[0] <= value <= allowed[1]:
            warnings.append(f'{rule["label"]} {value} 分，超出允许区间 {allowed[0]}–{allowed[1]}')
        elif not core[0] <= value <= core[1]:
            warnings.append(f'{rule["label"]} {value} 分，出核心区间 {core[0]}–{core[1]}'
                            f'（允许 {allowed[0]}–{allowed[1]}）')
    covered = {
        rule['members'][0]
        for rule in config['balance'].values()
        if len(rule['members']) == 1 and rule['allowed'] == config['guardrails'].get(rule['members'][0])
    }
    for name, pair in config['guardrails'].items():
        if name in covered:
            continue
        value = totals[name]
        if not pair[0] <= value <= pair[1]:
            label = config['module_aliases'].get(name, name)
            warnings.append(f'{label} {value} 分，超出护栏 {pair[0]}–{pair[1]}')
    report['modules'] = totals
    report['total'] = sum(points)
    return warnings, report


def check_slots(items, points, scopes=None):
    """Check the non-choice slots against their declared task form and module pool."""
    config = structure()
    non_choice = next(section for section in config['sections'] if section['id'] == 'non_choice')
    aligned_scopes = scopes if scopes is not None else [None] * len(items)
    aliases = config['module_aliases']
    warnings = []
    for slot in non_choice['slots']:
        index = slot['position'] - 1
        if index >= len(items):
            warnings.append(f'第 {slot["position"]} 题缺失，无法核对题型')
            continue
        card = items[index][0]
        form = task_form(card)
        if form != slot['task_form']:
            warnings.append(f'第 {slot["position"]} 题应为{slot["task_form"]}题，'
                            f'实际为{form}题（{card["id"]}）')
        pool = slot.get('module_pool')
        if pool:
            mod = resolve_module(card, aligned_scopes[index])
            if mod not in pool:
                expected = '／'.join(aliases.get(m, m) for m in pool)
                actual = aliases.get(mod, mod) if mod is not None else (card.get('topic_code') or '未知')
                warnings.append(f'第 {slot["position"]} 题模块应为{expected}之一，'
                                f'实际为{actual}（{card["id"]}）')
    return warnings


def check_paper(items, points, scopes=None):
    """Run every structure check and return (warnings, report)."""
    slot_warnings = check_slots(items, points, scopes=scopes)
    balance_warnings, report = check_balance(items, points, scopes=scopes)
    report['task_forms'] = [task_form(card) if n > 10 else card['question_type']
                            for n, (card, _) in enumerate(items, 1)]
    return slot_warnings + balance_warnings, report
