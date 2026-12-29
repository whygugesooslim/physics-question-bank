"""Short, advisory teaching checks using only a validated draft's frozen material."""
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations
import json
import re

from card_content import block_text


# Look for a method heading or a direction to use a method. An option or a
# worked solution can legitimately name it without giving the student the move.
_METHOD = r'\w{1,10}(?:[（(]\w{1,10}[）)])?(?<![说做想看办用写方])法'
_CUE = re.compile(
    rf'^\s*[【\[（(]?(?!不|禁|勿|请勿|避免|无需){_METHOD}(?=[\s】\]）)：:，。]|$)|'
    rf'(?:^|[（(，。、；：:\s])(?:请|试|可|必须|要求)?(?:使用|利用|采用|运用|借助|用)'
    rf'(?:{_METHOD}|\w{{2,9}}(?:定理|定律|分解|作图))(?=求|解|计|分析|判断|证明|验证|处理|[，。；\s]|$)')


def _given_method(card):
    sections = [('题干', card['stem'])]
    sections.extend((f"第{part.get('part_id', n)}问", part['blocks'])
                    for n, part in enumerate(card['parts'], 1))
    for unit, blocks in sections:
        for block in blocks:
            match = _CUE.search(block_text(block))
            if match:
                return dict(unit=unit, quote=match[0].strip(' \t\n（(，。、；：:【['))


def _substitutions(card):
    """Count distinct numeric expressions in worked equalities, not constants in the prompt."""
    steps = set()
    for block in card['solution']:
        text = re.sub(r'\s+', '', block_text(block))
        for expr in re.findall(r'=([^=，。；,]{1,60})(?==[+−-]?\d)', text):
            # A single number in scientific notation is not a calculation.
            stripped = re.sub(r'×10(?:[−+-]|\^[−+-]?)\d+', '', expr)
            if re.search(r'\d[×÷*/+−·⋅-][−+(（-]?\d', stripped):
                steps.add(expr)
    return len(steps)


def _overlaps(rows):
    """Require both a shared concept/skill and specific wording of the key step."""
    matches = defaultdict(set)
    for (i, a), (j, b) in combinations(rows.items(), 2):
        if a['tags'].isdisjoint(b['tags']):
            continue
        x, _, size = SequenceMatcher(None, a['move'], b['move']).find_longest_match()
        phrase = a['move'][x:x+size].strip(' ，。；、：')
        phrase = re.sub(r'^(?:直接|根据|利用|应用|使用|用|由|按)+', '', phrase)
        if (len(re.findall(r'[\u4e00-\u9fff]', phrase)) >= 6
                and phrase not in a['tags'] | b['tags'] and not phrase.endswith(('定律', '定理', '公式'))):
            matches[phrase].update((i, j))

    shown = set()
    for phrase, positions in sorted(matches.items(), key=lambda pair: -len(pair[1])):
        if positions <= shown:
            continue
        shown.update(positions)
        shared = set.intersection(*(rows[i]['tags'] for i in positions))
        # A related fact can be given in another question, with a different move
        # still required. Keep it separate from the directly matching positions.
        related = []
        for i, row in rows.items():
            if i in positions or shared.isdisjoint(row['tags']):
                continue
            blocks = SequenceMatcher(None, phrase, row['facts']).get_matching_blocks()
            if sum(block.size for block in blocks if block.size >= 3) >= .75 * len(phrase):
                related.append(dict(position=i, key_move=row['move'][:36]))
        differences = [dict(position=i, after_hint=rows[i]['after'][:36]) for i in sorted(positions)[:3]]
        yield dict(kind='similar_moves', positions=sorted(positions), shared_move=phrase[:48],
                   follow_up=differences, related=related[:2],
                   check='核对学生还需独立完成哪一步。换对象、读图或反向推理可作对照和铺垫。')


def selection_review(lock, items):
    """Use (card, folder) pairs in lock order. Never query the bank, score or replace a question."""
    moves, given, loads = {}, [], []
    for item, (card, _) in zip(lock['ordered_items'], items, strict=True):
        pos, profile = item['position'], item['profile_snapshot']
        scope = item.get('scope_snapshot') or {}
        concepts = scope.get('concept_topics') if isinstance(scope, dict) else None
        tags = set(json.loads(profile['skill_tags_json']))
        if isinstance(concepts, list):
            tags.update(c['concept_id'] for c in concepts if isinstance(c, dict) and isinstance(c.get('concept_id'), str))
        moves[pos] = dict(tags=tags, move=profile['key_move'], facts=profile['facts'], after=profile['after_hint'])
        cue = _given_method(card)
        if cue:
            given.append(dict(kind='method_given', positions=[pos], **cue,
                              check='指定方法训练或示范可保留。若要求独立选法，核对题面是否提前提示。'))
        if profile['math_load'] == 0 and card['question_type'] not in ('单选', '多选'):
            count = _substitutions(card)
            if count >= 2:
                loads.append(dict(kind='math_load', positions=[pos], math_load=0, substitutions=count,
                                  check='画像为最低运算负荷，原解有多处数值运算。核对实际步骤和练习目标。'))
    # Limit excerpts per category, retaining every other affected position for review.
    hints, more = [], {}
    for group in (given, loads, list(_overlaps(moves))):
        hints.extend(group[:2])
        if len(group) > 2:
            more[group[0]['kind']] = sorted({i for hint in group[2:] for i in hint['positions']})
    return dict(hints=hints, omitted_positions=more)
