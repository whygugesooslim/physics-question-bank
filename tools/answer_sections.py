"""Read numbered answer keys, answer tables, and official scoring explanations."""
from collections import defaultdict
from itertools import pairwise
import re
from unicodedata import normalize

from ingest_docx import (
    ANSWER, ANSWER_HEADER, HEADER, NOISE, SECTION, SOLUTION, TOKEN, block_text,
    paragraph, rich_text, slice_runs, visible,
)

CHOOSE = re.compile(r'^\s*([A-Ea-e](?:[，,、;/；]\s*[A-Ea-e]|[A-Ea-e]){0,4})(?=$|\s|[，,。；;：:]|[\u4e00-\u9fff\ufffc])')
KEY_GROUP = re.compile(r'(?<!.\d)(\d{1,3})[.．、:：)]\s*([A-Ea-e]{1,5})(?=\s|$)')
ANSWER_NUMBER = re.compile(r'^\s*(\d{1,3})(?=\s*[（(]|[ \t]+[A-Ea-e])\s*')
SCORE = re.compile(r'^\s*[（(]\s*(?:共\s*)?\d+(?:\.\d+)?\s*分\s*[）)]\s*')
EXPLANATION_WORDS = re.compile(r'由|根据|假设|设|联立|解得|可得|整理得|代入|如图所示|牛顿|守恒|受力')


def clean_number(value):
    text = normalize('NFKC', str(value)).strip()
    return str(int(text)) if text.isdecimal() else text


def choice_key(value):
    text = normalize('NFKC', value).strip().upper()
    text = re.sub(r'^\(\d{1,2}\)\s*', '', text)
    text = re.sub(r'[\s,、，；;/]', '', text)
    if re.fullmatch(r'[A-E]{1,5}', text) and len(set(text)) == len(text):
        return ''.join(sorted(text))
    return None


def append_to(target, runs):
    if visible(runs):
        target.append(paragraph(runs))


def inline_markup(item, bucket, runs, *, allow_inline=False):
    """Split explicit answer markers and unmarked prose after a bounded option key."""
    text = rich_text(runs, projected=True)
    leading = re.match(r'^[\s\ufffc]*', text).end()
    probe = text[:leading].replace(TOKEN, ' ') + text[leading:]
    mark = ANSWER.match(probe)
    if mark is None and allow_inline and bucket=='question':
        mark=re.search(r'【(?:参考)?答案】|(?:参考)?答案(?:[：:]\s*|[ \t\u3000]+)(?=\S)',probe)
    if mark and mark.start():
        append_to(item[bucket],slice_runs(runs,0,mark.start()))
    elif mark and TOKEN in text[:mark.end()] and mark.end()>0:
        # The anchor can precede the printed answer label in the same paragraph.
        old=[r for r in slice_runs(runs,0,mark.end()) if r['kind']!='text']
        append_to(item[bucket],old)
    solution = SOLUTION.search(text, mark.end() if mark else 0)
    if mark and solution:
        append_to(item['answer'], slice_runs(runs, mark.end(), solution.start()))
    elif mark:
        start = mark.end()
        key = CHOOSE.match(text[start:])
        if key and text[start+key.end():].strip(' \t\n，,。；;：:'):
            append_to(item['answer'], slice_runs(runs, start+key.start(1), start+key.end(1)))
            append_to(item['solution'], slice_runs(runs, start+key.end()))
            return 'solution'
        append_to(item['answer'], slice_runs(runs, start))
        return 'answer'
    elif not solution:
        append_to(item[bucket], runs)
    elif bucket == 'answer' and solution.start():
        append_to(item['answer'], slice_runs(runs, 0, solution.start()))
    if solution:
        start = solution.end()
        while extra := SOLUTION.match(text, start):
            start = extra.end()
        append_to(item['solution'], slice_runs(runs, start))
        return 'solution'
    return bucket


def from_table(entry):
    rows = [[' '.join(rich_text(runs) for runs in cell).strip() for cell in row] for row in entry['rows']]
    yield from possible_keys(rows)
    if rows and len({len(row) for row in rows}) == 1:
        yield from possible_keys(list(map(list, zip(*rows))))


def possible_keys(rows):
    for numbers, answers in pairwise(rows):
        if not numbers or not answers or len(numbers) != len(answers):
            continue
        if not ('题号' in numbers[0] and ('答案' in answers[0] or '选项' in answers[0])):
            continue
        for number, answer in zip(numbers[1:], answers[1:]):
            key = choice_key(answer)
            if clean_number(number).isdecimal() and key:
                yield clean_number(number), key


def scoring_explanation(blocks):
    text = '\n'.join(map(block_text, blocks))
    return len(re.sub(r'\s', '', text)) >= 16 and len(EXPLANATION_WORDS.findall(text)) >= 2


def parse_appendix(entries, expected, *, reference):
    """Pair an answer sheet; some papers print all keys followed by solutions starting at 1 again."""
    for i, entry in enumerate(entries):
        if not re.fullmatch(r'【(?:解析|详解|解答)】|[参考]*解析',entry.get('plain','').strip()):
            continue
        earlier=sum(bool(re.match(r'^\s*\d{1,3}[.．、]',packet.get('plain',''))) for packet in entries[:i])
        following=next((packet['plain'] for packet in entries[i+1:] if packet.get('plain')), '')
        if earlier<3 or not re.match(r'^\s*1[.．、]',following):
            continue
        keys=parse_numbered(entries[:i],expected,reference=reference)
        explanations=parse_numbered(entries[i+1:],expected,reference=reference,initial='solution')
        for number, details in explanations.items():
            current=keys.setdefault(number,dict(answer=[],solution=[],issues=[],reference=reference,position=None))
            current['issues'].extend(details['issues'])
            if details['solution']:
                current['solution']=details['solution']
                current['position']=details['position']
        return keys
    return parse_numbered(entries,expected,reference=reference)


def parse_numbered(entries, expected, *, reference, initial="answer"):
    """Associate only unambiguous paper question numbers to original answer blocks."""
    grouped = {}
    conflicting = set()
    explicit_keys = defaultdict(set)
    current = None
    mode = 'answer'
    seen_number = 0
    for entry in entries:
        if entry['kind']=='table':
            keys = list(from_table(entry))
            if keys:
                for number, key in keys:
                    if number in expected:
                        explicit_keys[number].add(key)
                seen_number = max(seen_number, *(int(n) for n, _ in keys))
                current = None
            elif current:
                current[mode].append(entry)
                current['issues'].extend(entry.get('issues', []))
            continue
        runs = entry['runs']
        text = rich_text(runs, projected=True)
        plain = text.replace(TOKEN, '').strip()
        if ANSWER_HEADER.match(plain) or NOISE.match(plain) or SECTION.match(plain):
            continue
        spans = list(KEY_GROUP.finditer(text))
        remaining = KEY_GROUP.sub('', text).strip(' \t\n，,；;、。')
        if len(spans)>=2 and not remaining and all(clean_number(m[1]) in expected for m in spans):
            for m in spans:
                number = clean_number(m[1])
                explicit_keys[number].add(choice_key(m[2]))
            seen_number = max(seen_number, *(int(m[1]) for m in spans))
            current = None
            continue
        portal=text.replace(TOKEN,' ')
        match=HEADER.match(portal) or ANSWER_NUMBER.match(portal)
        if not match and initial=='answer':
            possible=re.match(r'^\s*(\d{1,3})[.．、]\s*',portal)
            if possible and int(possible[1])==seen_number+1:
                match=possible
        if match and (number := clean_number(match[1])) in expected and int(number) > seen_number:
            seen_number = int(number)
            if number in grouped:
                conflicting.add(number)
                current = None
                continue
            current = grouped[number] = dict(answer=[], solution=[], issues=[], reference=reference,
                                             position=entry['position'])
            mode = initial
            prefix = [run for run in slice_runs(runs, 0, match.end()) if run['kind']!='text']
            runs = prefix + slice_runs(runs, match.end())
            text = rich_text(runs, projected=True)
            if score := SCORE.match(text):
                runs = slice_runs(runs, score.end())
            if initial=='answer' and not ANSWER.match(rich_text(runs, projected=True)):
                key = CHOOSE.match(rich_text(runs, projected=True))
                if key and expected[number] == 'choice':
                    append_to(current['answer'], slice_runs(runs, key.start(1), key.end(1)))
                    runs = slice_runs(runs, key.end()).copy()
                    if visible(runs):
                        mode = 'solution'
        if current is None:
            continue
        current['issues'].extend(entry.get('issues', []))
        mode = inline_markup(current, mode, runs)
    for number, keys in explicit_keys.items():
        keys.discard(None)
        if len(keys)!=1:
            conflicting.add(number)
            continue
        entry = grouped.setdefault(number, dict(answer=[],solution=[],issues=[],reference=reference,position=None))
        key = next(iter(keys))
        if entry['answer'] and choice_key('\n'.join(map(block_text,entry['answer']))) != key:
            conflicting.add(number)
        elif not entry['answer']:
            entry['answer'] = [paragraph([dict(kind='text',value=key)])]
    for number, entry in grouped.items():
        if expected[number] != 'choice':
            if not entry['solution'] and scoring_explanation(entry['answer']):
                entry['solution'] = entry['answer']
                entry['answer'] = []
            if not entry['answer'] and entry['solution']:
                entry['answer'] = [paragraph([dict(kind='text',value='见原卷评分解答')])]
        if number in conflicting:
            entry['issues'].append('卷后答案存在不同版本，待核')
    return {k:v for k,v in grouped.items() if v['answer'] or v['solution']}


def pair_answers(items, entries, *, reference):
    """Preserve inline authority and copy a paired key and explanation only once."""
    counts = defaultdict(int)
    for item in items:
        counts[item['source_no']]+=1
    expected = {
        item['source_no']: ('choice' if '选择' in item['section'] and item['section']!='非选择题'
                            or any(re.match(r'\s*A[.．、]', block_text(b)) for b in item['question'])
                            else 'written')
        for item in items if counts[item['source_no']]==1 and item['source_no'].isdigit()
    }
    matched = parse_appendix(entries, expected, reference=reference)
    paired = 0
    for item in items:
        other = matched.get(item['source_no'])
        if other is None:
            continue
        internal = choice_key('\n'.join(map(block_text,item['answer'])))
        external = choice_key('\n'.join(map(block_text,other['answer'])))
        if internal and external and internal != external:
            item['issues'].append('原题内答案与配套答案冲突')
            continue
        if other['issues']:
            item['issues'].extend(other['issues'])
        if not item['answer'] or not item['solution']:
            for kind in ('answer','solution'):
                if not item[kind]:
                    item[kind] = other[kind]
            item['paired_source'] = dict(file=other['reference'], position=other['position'])
            paired+=1
    return paired
