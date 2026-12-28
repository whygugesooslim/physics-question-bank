"""Export closed-book concept annotation tasks from active question cards."""
import argparse
import hashlib
import json
from collections import Counter
from contextlib import closing
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from build_concepts import read_vocab
from card_store import card_directory, read_card
from profile_rules import get_active_rubric_version
from init_db import ROOT, config, connect, json_line

CHALLENGES = ('Q4530beb432cf7856bc6cb850', 'Qf85619e1f590ef93e5e16da5', 'Q0d3bf5c3e7c351364da37431')
PILOT_MISSES = ('Q0252980fb2ed391175c8dab8', 'Q03f58081a4142a2f51c32a61', 'Q01286008649800728de71337',
                'Q005c6cbe7510d2fd8618e0cf', 'Q00053786b133a956d25a3417')
M = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'
CROSS_SIGNAL = re.compile(
    r'跨板块|复合场|交叉场|电磁耦合|磁场.{0,8}电场|电场.{0,8}磁场|'
    r'电场.{0,8}重力|感应.{0,8}(?:动量|碰撞)|光电.{0,8}磁偏转|热力学.{0,8}电路'
)
ATOM = re.compile(r'(?:\d+(?:\.\d+)?|[^\W\d_])\Z')


def grouped(value):
    return value if ATOM.fullmatch(value) else f'({value})'


def math_text(node):
    """Linearize OMML while retaining the boundaries of mathematical operands."""
    if node is None or not isinstance(node.tag, str):
        return ''
    kind = node.tag.rsplit('}', 1)[-1]

    def field(name):
        return math_text(node.find(M + name))

    def prop(name, default=''):
        child = node.find(f'{M}{kind}Pr/{M}{name}')
        return default if child is None else child.get(M + 'val', default)

    def elements():
        return [math_text(child) for child in node.findall(M + 'e')]

    def scripts(sub, sup):
        return (f'_{grouped(sub)}' if sub else '') + (f'^{grouped(sup)}' if sup else '')

    if kind == 't':
        return node.text or ''
    if kind.endswith('Pr'):
        return ''
    if kind == 'f':
        return f"{grouped(field('num'))}/{grouped(field('den'))}"
    if kind in ('sSup', 'sSub', 'sSubSup', 'sPre'):
        indices = scripts(field('sub'), field('sup'))
        base = field('e')
        if kind == 'sPre':
            return f'{indices}{grouped(base)}'
        return f'{grouped(base)}{indices}'
    if kind == 'rad':
        degree = field('deg') if prop('degHide', '0') not in ('1', 'on', 'true') else ''
        return f"{'root[' + degree + ']' if degree else 'sqrt'}({field('e')})"
    if kind == 'd':
        return prop('begChr', '(') + prop('sepChr', '|').join(elements()) + prop('endChr', ')')
    if kind == 'nary':
        sub = field('sub') if prop('subHide', '0') not in ('1', 'on', 'true') else ''
        sup = field('sup') if prop('supHide', '0') not in ('1', 'on', 'true') else ''
        return prop('chr', '∫') + scripts(sub, sup) + f"({field('e')})"
    if kind in ('limLow', 'limUpp'):
        limit = field('lim')
        return field('e') + scripts(limit, '') if kind == 'limLow' else field('e') + scripts('', limit)
    if kind == 'func':
        return f"{field('fName')}({field('e')})"
    if kind == 'acc':
        return field('e') + prop('chr', '\u0302')
    if kind == 'bar':
        return ('underline' if prop('pos') == 'bot' else 'overbar') + f"({field('e')})"
    if kind == 'groupChr':
        return f"{prop('chr', '⏟')}({field('e')})"
    if kind == 'm':
        return '[' + '; '.join(math_text(row) for row in node.findall(M + 'mr')) + ']'
    if kind == 'mr':
        return ', '.join(elements())
    if kind == 'eqArr':
        return '; '.join(elements())
    return ''.join(math_text(child) for child in node)


def linearize_omml(raw):
    return math_text(ElementTree.fromstring(raw))


def render_blocks(blocks, prefix, refs, folder, indexed=False):
    def render_run(run, location):
        kind = run['kind']
        if kind == 'text':
            return run['value']
        if kind == 'omml':
            return linearize_omml(run['xml'])
        if kind != 'image':
            raise ValueError(f'不支持的题卡内容类型：{kind}')
        asset = (folder / run['path']).resolve(strict=True)
        if not asset.is_file() or not asset.is_relative_to(folder/'assets'):
            raise ValueError(f'图片路径无效：{asset}')
        path = asset.relative_to(ROOT).as_posix()
        if path not in refs:
            refs[path] = dict(id=f'I{len(refs)}', path=path, sha256=run.get('sha256'), blocks=[])
        ref = refs[path]
        if location not in ref['blocks']:
            ref['blocks'].append(location)
        return '[' + ref['id'] + ']'

    def render_runs(runs, location):
        return ''.join(render_run(run, location) for run in runs)

    lines = []
    for index, block in enumerate(blocks):
        location = f'{prefix}{index}'
        if block['kind'] == 'paragraph':
            content = render_runs(block['runs'], location)
        else:
            content = '\n'.join(' | '.join(' '.join(render_runs(runs, location) for runs in cell)
                                           for cell in row) for row in block['rows'])
        lines.append(f'[{location}] {content}' if indexed else content)
    return '\n'.join(lines)


def task_input_hash(relpath, task):
    """Hash the task payload before adding its input_hash field."""
    return hashlib.sha256(json_line(['concept-task-v1', relpath, task]).encode()).hexdigest()


def task_for_question(row, version):
    ident, relpath = row['id'], row['card_relpath']
    card = read_card(ident, relpath)
    folder = ROOT / 'cards' / ident
    refs = {}

    def content(blocks, prefix, indexed=False):
        return render_blocks(blocks, prefix, refs, folder, indexed=indexed)

    def with_options(blocks, options, prefix):
        stem = content(blocks, prefix)
        pieces = [stem]
        for option in options:
            label = option['label']
            pieces.append(f"{label}. {content(option['blocks'], prefix + label + '-')}")
        return '\n'.join(pieces)

    stem = with_options(card['stem'], card['options'], 'Q')
    parts = [dict(part_id=part['part_id'], depends_on=part['depends_on'],
                  stem_text=with_options(part['blocks'], part['options'], f"P{part['part_id']}-"))
             for part in card['parts']]
    solution = content(card['solution'], 'S', indexed=True)
    # Whitelist task fields. Queue signals and existing annotation fields stay private.
    task = dict(question_id=ident, topic_code=row['topic_code'], question_type=row['question_type'],
                solution_source=row['solution_source'], vocab_version=version, stem_text=stem,
                parts=parts, solution_text=solution, image_refs=list(refs.values()))
    task['input_hash'] = task_input_hash(relpath, task)
    return task


def _attachment(root, ident, ref):
    """Read the bytes that a closed-book seat will actually receive."""
    from PIL import Image

    try:
        folder = card_directory(ident, root=root) / 'assets'
        relative = Path(ref['path'])
        path = (root / relative).resolve(strict=True)
        if (relative.is_absolute() or '..' in relative.parts or not path.is_relative_to(folder)
                or not path.is_file()):
            raise ValueError('题卡附件路径越界')
        raw = path.read_bytes()
        if ref.get('sha256') and hashlib.sha256(raw).hexdigest() != ref['sha256']:
            raise ValueError('冻结图片的内容已变更')
        with Image.open(BytesIO(raw)) as image:
            image.load()
            suffix = path.suffix.lower()
            if suffix not in ('.png', '.jpg', '.jpeg', '.webp'):
                with BytesIO() as png:
                    image.convert('RGBA').save(png, format='PNG')
                    suffix, raw = '.png', png.getvalue()
        return suffix, raw
    except (OSError, ValueError, TypeError, KeyError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{ident} 附件 {ref.get('id', '?')} 无法使用：{exc}") from exc


def attachable(batch, *, root=None, source_images=None):
    """Number images in this packet, reusing the original bytes for a jury subset."""
    tasks, images = [], []
    for task in batch:
        question = dict(task, image_refs=[])
        for ref in task['image_refs']:
            image = (_attachment(root or ROOT, task['question_id'], ref) if source_images is None
                     else source_images[ref['attachment_index'] - 1])
            images.append(image)
            question['image_refs'].append(dict(id=ref['id'], blocks=ref['blocks'], attachment_index=len(images)))
        tasks.append(question)
    return tasks, images


def queue_rows(db):
    return list(db.execute("""
        SELECT q.id,q.topic_code,q.question_type,q.card_relpath,q.solution_source,q.family_id,
               coalesce(p.skill_tags_json,'[]') AS tags, coalesce(p.integration,0) AS integration,
               coalesce(cs.scope_status,'unverified') AS scope_status,
               EXISTS (SELECT 1 FROM question_concepts qc JOIN concepts c ON c.id=qc.concept_id
                       WHERE qc.question_id=q.id AND qc.confidence='rule' AND c.dimension='concept'
                       AND coalesce(c.curriculum_topic,c.topic_code) <> q.topic_code) AS cross_rule
        FROM questions q LEFT JOIN question_profiles p
          ON p.question_id=q.id AND p.part_id='' AND p.rubric_version=?
        LEFT JOIN question_concept_scopes cs ON cs.question_id=q.id
        WHERE q.status='ready' ORDER BY q.id
    """, (get_active_rubric_version(db),)))


def priorities(rows):
    p1, p2 = [], []
    for row in rows:
        if row['scope_status'] == 'complete':
            continue
        tags = json.loads(row['tags'])
        if row['topic_code'] == 'P17' or row['question_type'] == '实验' or not tags:
            p1.append(row)
        elif row['cross_rule'] or row['integration'] >= 2 and any(CROSS_SIGNAL.search(tag) for tag in tags):
            p2.append(row)
    return p1, p2


def pilot_rows(rows):
    by_id = {row['id']: row for row in rows}
    if set(CHALLENGES) - by_id.keys():
        raise ValueError('主库缺少试点必选挑战题')
    selected = {ident: by_id[ident] for ident in CHALLENGES}
    for label, predicate in (
        ('修订卡', lambda row: '/revisions/' in row['card_relpath']),
        ('无自由标签', lambda row: not json.loads(row['tags'])),
        ('跨板块综合题', lambda row: row['cross_rule'] and row['integration'] >= 2),
    ):
        candidate = next((row for row in rows if predicate(row) and row['id'] not in selected), None)
        if candidate is None:
            raise ValueError(f'缺少试点样本：{label}')
        selected[candidate['id']] = candidate
    counts = Counter(row['topic_code'] for row in selected.values())
    codes = [topic['code'] for topic in config()['topics']]
    for code in codes:
        for row in rows:
            if counts[code] >= 10:
                break
            if row['topic_code'] == code and row['id'] not in selected:
                selected[row['id']] = row
                counts[code] += 1
        if counts[code] != 10:
            raise ValueError(f'{code} 的试点候选不足 10 题')
    return list(selected.values())


def gold_rows(rows):
    """Sample mandatory questions and all cross-topic families before stratifying."""
    by_id = {row['id']: row for row in rows}
    mandatory = (*CHALLENGES, *PILOT_MISSES)
    if set(mandatory) - by_id.keys():
        raise ValueError('主库缺少金标必选题')
    selected = {ident: by_id[ident] for ident in mandatory}
    families = {}
    for row in rows:
        families.setdefault(row['family_id'], []).append(row)
    cross = {family: variants for family, variants in families.items()
             if len({row['topic_code'] for row in variants}) > 1}
    used = {row['family_id'] for row in selected.values()}
    for family, variants in sorted(cross.items()):
        if family not in used:
            row = min(variants, key=lambda r: (-r['integration'], r['solution_source'] != 'official', r['id']))
            selected[row['id']] = row
            used.add(family)
    # Keep every chapter and question format visible in the sample.
    topics = Counter(row['topic_code'] for row in selected.values())
    types = Counter(row['question_type'] for row in selected.values())
    while len(selected) < 90:
        candidates = (row for row in rows if row['family_id'] not in used)
        row = min(candidates, key=lambda r: (topics[r['topic_code']], types[r['question_type']],
                                             r['integration'] < 2, r['id']), default=None)
        if row is None:
            raise ValueError('金标题族候选不足 90 道')
        selected[row['id']] = row
        used.add(row['family_id'])
        topics[row['topic_code']] += 1
        types[row['question_type']] += 1
    chosen = list(selected.values())
    integrated = sum(row['integration'] >= 2 for row in chosen)
    if not integrated or set(topics) != {topic['code'] for topic in config()['topics']} or len(types) != 5:
        raise ValueError('金标样本缺少指定的板块、题型或综合题')
    return chosen, dict(topics=topics, question_types=types, integration_ge_2=integrated,
                        cross_topic_families={family: [r['id'] for r in chosen if r['family_id'] == family]
                                              for family in sorted(cross)})


def export(output, rows, version, size, *, single=False):
    if output.exists():
        raise FileExistsError(f'输出目录已存在：{output}')
    output.parent.mkdir(parents=True, exist_ok=True)
    waves = {}
    with TemporaryDirectory(prefix='.concept-waves-', dir=output.parent) as work:
        pending = Path(work) / 'waves'
        pending.mkdir()
        batches = [('tasks.jsonl', rows)] if single else [
            (f'wave_{index:03d}/tasks.jsonl', rows[start:start+size])
            for index, start in enumerate(range(0, len(rows), size), 1)]
        for name, batch in batches:
            path = pending / name
            path.parent.mkdir(exist_ok=True)
            with path.open('w', encoding='utf-8', newline='\n') as stream:
                for row in batch:
                    stream.write(json_line(task_for_question(row, version)) + '\n')
            waves[name if single else path.parent.name] = len(batch)
        pending.rename(output)
    return waves


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tier', choices=('pilot', 'p1', 'p2', 'gold'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--chunk-size', type=int, default=44)
    args = parser.parse_args()
    output = (ROOT / args.output).resolve()
    shards = ROOT/'shards'
    if args.chunk_size < 1 or output == shards or not output.is_relative_to(shards):
        parser.error('chunk-size 须为正数，output 须为 shards 下的子目录')
    try:
        version = read_vocab()[0]['version']
        with closing(connect(readonly=True)) as db:
            rows = queue_rows(db)
        p1, p2 = priorities(rows)
        stats = {}
        if args.tier == 'gold':
            chosen, stats = gold_rows(rows)
        else:
            chosen = pilot_rows(rows) if args.tier == 'pilot' else (p1 if args.tier == 'p1' else p2)
        waves = export(output, chosen, version, args.chunk_size, single=args.tier == 'gold')
    except (OSError, ValueError, KeyError, ElementTree.ParseError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(dict(tier=args.tier, output=str(output), questions=len(chosen), waves=waves,
                          p1=len(p1), p2=len(p2), **stats), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
