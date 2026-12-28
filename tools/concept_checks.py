"""Closed-book v7 coverage, role and vocabulary checks. No card or database reads."""
from collections import Counter
from hashlib import sha256
import re

from build_concepts import normalize
from init_db import ROOT

PROMPT = ROOT/'config/concept_annotation_prompt.txt'
V7_PROMPT = ROOT/'config/concept_annotation_prompt_v7.txt'
V6_HASH = '47b5f414ca8bb7bcbc05225d78ac1a6807ffea314dd4e88755d8d9d119efa3a0'
V7_HASH = '15238ac0d1000ffc888462172fa580b8d00482dbc868e76aa57f0142115d336c'
PROTOCOL = 'concept-checks-v7'
OPTION = re.compile(r'(?m)^([A-Z])\. ')
ANCHOR = re.compile(r'\[(Q|[A-Z]|[SI]\d+|[1-9]\d*(?:\.[A-Z])?|whole)\]')


class CheckError(ValueError):
    def __init__(self, reason, detail):
        super().__init__(detail)
        self.reason = reason


def prompt_bytes(path, expected):
    data = path.read_bytes().replace(b'\r\n', b'\n')
    if sha256(data).hexdigest() != expected:
        raise ValueError('生产提示词与冻结 SHA256 不符')
    return data


def unit_ids(task):
    """Use the original labels in the existing rendered task, without changing its digest."""
    units = OPTION.findall(task['stem_text'])
    for part in task['parts']:
        name = str(part['part_id'])
        labels = OPTION.findall(part['stem_text'])
        units.extend([f'{name}.{label}' for label in labels] or [name])
    if len(units) != len(set(units)):
        # Repeated printed labels can refer to different choices. Number every
        # occurrence in source order, without dropping or rewriting any text.
        totals, seen = Counter(units), Counter()
        for index, label in enumerate(units):
            if totals[label] > 1:
                seen[label] += 1
                units[index] = f'{label}#{seen[label]}'
    return units or ['whole']


def known_terms(vocab):
    names = {normalize(name): item['id'] for item in vocab['items']
             for name in (item['id'], item.get('name', item['id']), *item.get('aliases', []))}
    names.update({normalize(old): new for old, new in vocab.get('replaced_by', {}).items()})
    return names


def substantive(value):
    return (isinstance(value, str) and bool(re.search(r'\w', value)) and
            normalize(value) not in ('无', '未知', '缺词', '暂无', '无缺口', '不适用', '不确定', '无证据', '待定', 'none', 'null', 'na'))


def check_answer(row, task, names):
    """Check the assignment, never infer a role from a word or silently add a link."""
    units = set(unit_ids(task))
    checks = row.get('checks')
    if not row['concepts'] and not row['vocab_gap']:
        raise CheckError('empty_without_gap', '没有任何关联，也未说明词表缺口')
    if row['scope_status'] == 'complete' and not row['required_topics']:
        raise CheckError('empty_topics', '核全题未提供任何必需板块')
    if not isinstance(checks, dict) or checks.keys() != units:
        got = checks.keys() if isinstance(checks, dict) else set()
        raise CheckError('unit_mismatch', f'选项或小问核对项不符 {sorted(units ^ got)}')
    direct, gaps = {}, set()
    for unit, item in checks.items():
        if not isinstance(item, dict):
            raise CheckError('invalid_target', f'{unit} 缺少考查目标')
        if set(item) == {'context'} and unit != 'whole' and substantive(item['context']):
            continue
        if set(item) != {'target', 'primary', 'gaps'} or not substantive(item['target']):
            raise CheckError('invalid_target', f'{unit} 缺少考查目标或背景说明')
        ids, missing = item['primary'], item['gaps']
        if (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                or len(ids) != len(set(ids)) or not isinstance(missing, dict) or not (ids or missing)):
            raise CheckError('unaccounted_target', f'{unit} 须逐项说明主项或缺口')
        for ident in ids:
            direct.setdefault(ident, set()).add(unit)
        for label, comparison in missing.items():
            if not substantive(label):
                raise CheckError('empty_gap', f'{unit} 缺词须为具体名称')
            match = names.get(normalize(label))
            if match:
                raise CheckError('known_term_gap', f'{unit} 缺词与词表已有 ID、名称或别名匹配 {match}')
            if (not isinstance(comparison, dict) or set(comparison) != {'near', 'reason'}
                    or not substantive(comparison['reason'])
                    or (comparison['near'] is not None and comparison['near'] not in names.values())):
                raise CheckError('unverified_gap', f'{unit} 缺少相近 ID 或定义差异')
            gaps.add(label)
    if gaps != set(row['vocab_gap']) or len(gaps) != len(row['vocab_gap']):
        raise CheckError('gap_mismatch', 'vocab_gap 必须逐项对应核对单元中的缺口')
    allowed = units | {'Q', 'whole'} | {ref['id'] for ref in task['image_refs']}
    allowed.update(re.findall(r'(?m)^\[(S\d+)\] ', task['solution_text']))
    anchor = ANCHOR
    if any('#' in label for label in units):
        anchor = re.compile(r'\[(Q|[SI]\d+|whole|(?:[A-Z]|[1-9]\d*(?:\.[A-Z])?)(?:#[1-9]\d*)?)\]')
    primary = {}
    for link in row['concepts']:
        ident, scope, evidence = link['concept_id'], link['scope'], link['evidence']
        pieces = scope.split(',')
        covered = units if scope == 'whole' else set(pieces)
        if not covered <= units or len(pieces) != len(set(pieces)):
            raise CheckError('scope_mismatch', f'{ident} 范围与原选项或小问不符 {scope}')
        refs = set(anchor.findall(evidence))
        if not refs or refs - allowed or not substantive(anchor.sub('', evidence)):
            raise CheckError('invalid_evidence', f'{ident} 须引用实际位置并说明角色依据')
        if (refs & units) - covered:
            raise CheckError('evidence_scope_mismatch', f'{ident} 引用的选项或小问与标注范围不符')
        if link['role'] == 'primary':
            primary[ident] = covered
    if primary != direct:
        raise CheckError('primary_scope_mismatch', '核对单元的主项及范围与最终关联不一致')


def gap_issues(row):
    if 'checks' not in row:
        return [dict(reason='empty_with_gap' if not row['concepts'] else 'vocab_gap', gap=gap)
                for gap in row.get('vocab_gap', [])]
    return [dict(reason='empty_with_gap' if not row['concepts'] else 'vocab_gap',
                 unit=unit, gap=name, near=value['near'], detail=value['reason'])
            for unit, item in row.get('checks', {}).items() for name, value in item.get('gaps', {}).items()]


def review_issues(row, task, names):
    """Audit earlier formats without inventing unit decisions for an old prediction."""
    notes = gap_issues(row)
    if 'checks' in row:
        return notes
    units = set(unit_ids(task))
    # v6 allowed the number of a subquestion with its own choices.
    units.update(str(part['part_id']) for part in task['parts'])
    if not row['concepts'] and not row.get('vocab_gap'):
        notes.append(dict(reason='empty_without_gap', block=True))
    if row['scope_status'] == 'complete' and not row.get('required_topics'):
        notes.append(dict(reason='empty_topics', block=True))
    for note in notes:
        if 'gap' in note:
            match = names.get(normalize(note['gap']))
            if match or not substantive(note['gap']):
                note.update(reason='known_term_gap' if match else 'empty_gap', match=match, block=True)
    for edge in row['concepts']:
        pieces = edge['scope'].split(',')
        if edge['scope'] != 'whole' and (not set(pieces) <= units or len(pieces) != len(set(pieces))):
            notes.append(dict(reason='scope_mismatch', concept_id=edge['concept_id'], block=True))
        if not substantive(edge['evidence']):
            notes.append(dict(reason='invalid_evidence', concept_id=edge['concept_id'], block=True))
    return notes
