"""Validate vision JSONL and merge scan-backed editable cards into the bank."""
import argparse
from collections import defaultdict
from io import BytesIO
import json
import math
from pathlib import Path
import re
from tempfile import SpooledTemporaryFile, TemporaryDirectory

from lxml import etree
from PIL import Image, ImageOps

from answer_sections import choice_key
from card_content import (UNIT_MARKUP, block_text, check_formula, has_content, has_figures, has_prompt,
                          missing_figure_reference)
from card_store import corrected_identities, card_directory, install_revision, read_card
from ingest_docx import (answer_fingerprint, card_identity, copy_assets, digest, embedded_choice,
                         family_identity, has_family_version, insert_card, materialize_family,
                         paragraph, record_source, write_card, xml)
from init_db import ROOT, config, connect, json_line
from merge_profiles import validated
from profile_rules import (PROFILE_COLUMNS, ProfileError, get_active_rubric_version,
                           require_active_rubric_version, validate_whole_profile)
from omml import omml
from prepare_vision_waves import catalog, image_paths, scan_arguments, source_record
from ready_merge import compare_standard

TYPES = ('单选', '多选', '实验', '计算', '填空')
TRANSCRIPTION_FIELDS = ('topic_code', 'question_type', 'stem_paragraphs', 'options', 'parts',
                        'answer_paragraphs', 'solution_paragraphs', 'figure_crops')


def load_submissions(paths):
    grouped = defaultdict(dict)
    for path in sorted(paths):
        with path.open(encoding='utf-8') as stream:
            for n, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                    ident = value['source_asset_id']
                    if not isinstance(ident, str) or not ident:
                        raise ValueError('source_asset_id 必须是非空字符串')
                    grouped[ident][json_line(value)] = value
                except (TypeError, KeyError, ValueError) as exc:
                    raise ValueError(f'{path}:{n}: {exc}') from exc
    return {ident: [rows[key] for key in sorted(rows)] for ident, rows in sorted(grouped.items())}


def paragraph_runs(text):
    pieces = text.split('$')
    if len(pieces) % 2 == 0:
        raise ValueError('公式的美元符号未成对')
    runs = []
    for i, piece in enumerate(pieces):
        if i % 2:
            if not piece.strip() or len(piece) > 2000:
                raise ValueError('内联公式为空或过长')
            raw = omml(piece.strip(), size=11.5, strict=True)
            node = xml(raw.encode())
            check_formula(node, piece)
            rendered = ''.join(node.xpath('.//*[local-name()="t"]/text()'))
            if not rendered.strip():
                raise ValueError('OMML 公式无可见内容')
            for arg in node.xpath('.//*[local-name()="num" or local-name()="den" or local-name()="e" or local-name()="sub" or local-name()="sup"]'):
                if etree.QName(arg.getparent()).localname == 'sPre' and etree.QName(arg).localname in ('sub','sup') and len(arg)==0:
                    continue
                if not ''.join(arg.xpath('.//*[local-name()="t"]/text()')).strip():
                    raise ValueError('OMML 公式参数无可见内容')
            runs.append(dict(kind='omml', xml=raw, text=rendered))
        elif piece:
            if re.search(r'\\[A-Za-z]+|\\[\[(]', piece) or UNIT_MARKUP.search(piece):
                raise ValueError('发现未置于美元符号内的公式命令')
            runs.append(dict(kind='text', value=piece))
    return runs


def text_blocks(values, field, issues):
    if not isinstance(values, list) or any(not isinstance(t, str) for t in values):
        issues.append(f'{field}必须是字符串数组')
        return []
    blocks = []
    for text in values:
        if not text.strip():
            continue
        try:
            blocks.append(paragraph(paragraph_runs(text.strip())))
        except (ValueError, AssertionError, etree.XMLSyntaxError, RecursionError) as exc:
            issues.append(f'{field}公式待核：{exc or "公式参数无效"}')
            blocks.append(paragraph([dict(kind='text', value=text.strip())]))
    return blocks


def option_blocks(values, field, issues):
    if not isinstance(values, list):
        issues.append(f'{field}必须是数组')
        return []
    options = {}
    for value in values:
        label = value.get('label') if isinstance(value, dict) else None
        if not isinstance(label, str) or not re.fullmatch('[A-H]', label) or label in options:
            issues.append(f'{field}含无效或重复的选项标签')
            continue
        options[label] = text_blocks(value.get('paragraphs'), f'{field}{label}', issues)
    return [dict(label=label, blocks=options[label]) for label in sorted(options)]


def part_blocks(values, issues):
    if not isinstance(values, list):
        issues.append('parts 必须是数组')
        return []
    parts = []
    for n, value in enumerate(values, 1):
        if not isinstance(value, dict):
            issues.append(f'第 {n} 小问格式无效')
            continue
        part_id = str(value.get('part_id', n))
        if not re.fullmatch('[1-9][0-9]*', part_id) or any(p['part_id'] == part_id for p in parts):
            issues.append(f'第 {n} 小问编号无效或重复')
            continue
        blocks = text_blocks(value.get('paragraphs'), f'小问 {part_id}', issues)
        options = option_blocks(value.get('options', []), f'小问 {part_id} 的选项', issues)
        if not blocks or any(not o['blocks'] for o in options):
            issues.append(f'小问 {part_id} 的题干或选项缺失')
        parts.append(dict(part_id=part_id, blocks=blocks, options=options, depends_on=[], max_points=None))
    return parts


def png_bytes(image):
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


def image_run(assets, name, raw, size, category, *, dpi=144):
    assets[name] = raw
    return paragraph([dict(kind='image', path=f'assets/{name}', sha256=digest(raw),
                           width_emu=round(size[0]*914400/dpi), height_emu=round(size[1]*914400/dpi),
                           category=category)])


def archives(record, base, assets, issues):
    scans, visuals = {}, {}
    for side, letter in (('question', 'q'), ('solution', 's')):
        scans[side], visuals[side] = [], []
        try:
            paths = image_paths(record, side, base)
        except (ValueError, OSError, KeyError) as exc:
            issues.append(f'{side} 原扫描无法读取：{exc}')
            continue
        for i, path in enumerate(paths):
            try:
                raw = Path(path).read_bytes()
                with Image.open(BytesIO(raw)) as original:
                    original.load()
                    image = ImageOps.exif_transpose(original).convert('RGBA')
                    canvas = Image.new('RGBA', image.size, 'white')
                    canvas.alpha_composite(image)
                    image = canvas.convert('RGB')
                    if original.format != 'PNG' or image.size != original.size:
                        raw = png_bytes(image)
                scans[side].append(image)
                name = f'orig_scan_{letter}{i+1:02d}_{digest(raw)[:16]}.png'
                visuals[side].append(image_run(assets, name, raw, image.size, f'vision_original_{side}'))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                scans[side].append(None)
                issues.append(f'{side} 原扫描图 {i} 无法解码：{exc}')
    return scans, visuals


def crop_image(crop, scans, targets, assets):
    if not isinstance(crop, dict):
        raise ValueError('裁剪项必须是对象')
    side, target, index, coords = (crop.get(k) for k in ('source', 'target', 'image_index', 'bbox'))
    if not isinstance(side, str) or not isinstance(target, str) or side not in scans or target not in targets:
        raise ValueError('裁剪图源或插入位置无效')
    if (side == 'solution') != (target == 'solution'):
        raise ValueError('题面与解析的插图来源不能互换')
    if type(index) is not int or not 0 <= index < len(scans[side]) or scans[side][index] is None:
        raise ValueError('裁剪图索引无效')
    if not isinstance(coords, list) or len(coords) != 4 or any(type(n) is not int or not 0 <= n <= 1000 for n in coords):
        raise ValueError('bbox 必须是四个 0–1000 整数')
    x0, y0, x1, y1 = coords
    if x0 >= x1 or y0 >= y1:
        raise ValueError('裁剪范围为空或反向')
    image = scans[side][index]
    w, h = image.size
    figure = image.crop((x0*w//1000, y0*h//1000, math.ceil(x1*w/1000), math.ceil(y1*h/1000)))
    hist = figure.convert('L').histogram()
    pixels = figure.width * figure.height
    if min(figure.size) < 8 or sum(hist[:225]) < max(8,pixels//1000) or sum(hist[225:]) < 8:
        raise ValueError('裁剪区域为空白、纯底色或过小')
    raw = png_bytes(figure)
    name = f'fig_{digest(raw)}.png'
    targets[target].append(image_run(assets, name, raw, figure.size, 'vision_figure'))


def build_card(record, submissions, settings, base, version):
    raw = submissions[0]
    issues, assets = [], {}
    for row in submissions:
        if row.get('confidence') != 'high':
            issues.append('视觉转录置信度未达 high')
        if row.get('answer_verified') is not True:
            issues.append('答案未核对')
        reason = row.get('needs_review_reason')
        if reason != '':
            issues.append(reason.strip() if isinstance(reason, str) and reason.strip() else '待核说明字段无效')
    for field in TRANSCRIPTION_FIELDS:
        if len({json_line(row.get(field)) for row in submissions}) > 1:
            issues.append(f'多路提交的 {field} 不一致')
    topics = {t['code']: t['name'] for t in settings['topics']}
    topic = raw.get('topic_code')
    if not isinstance(topic, str) or topic not in topics:
        raise ValueError('板块码无效，无法写入现行主库')
    kind = raw.get('question_type')
    if kind not in TYPES:
        raise ValueError('题型无效，无法写入现行主库')

    before_body = len(issues)
    stem = text_blocks(raw.get('stem_paragraphs'), '题干', issues)
    options = option_blocks(raw.get('options'), '选项', issues)
    parts = part_blocks(raw.get('parts'), issues)
    valid_body = len(issues) == before_body
    answer = text_blocks(raw.get('answer_paragraphs'), '答案', issues)
    solution = text_blocks(raw.get('solution_paragraphs'), '解析', issues)

    scans, visuals = archives(record, base, assets, issues)
    targets = {'stem': stem, 'solution': solution}
    targets.update({f"option_{o['label']}": o['blocks'] for o in options})
    crops = raw.get('figure_crops')
    if not isinstance(crops, list):
        issues.append('figure_crops 必须是数组')
        crops = []
        valid_body = False
    seen = set()
    for crop in crops:
        key = json_line(crop)
        try:
            if key in seen:
                raise ValueError('裁剪项重复')
            crop_image(crop, scans, targets, assets)
            seen.add(key)
        except (ValueError, OSError) as exc:
            issues.append(f'插图裁剪待核：{exc}')
            valid_body = False

    prompt = dict(stem=stem, options=options, parts=parts, question_type=kind, answer=answer)
    if not has_prompt(stem, parts, options):
        issues.append('题干、小问或选项为空或含占位内容')
        valid_body = False
    if not has_content(answer):
        issues.append('答案为空或含占位内容')
    if not has_content(solution):
        issues.append('解析为空或含占位内容')
    if missing_figure_reference(prompt):
        issues.append('题面引用插图但未提供有效题面裁剪')
        valid_body = False
    if embedded_choice(prompt):
        issues.append('非选择题疑似含选择题选项，须核对题型与选项边界')
        valid_body = False

    labels = [o['label'] for o in options]
    if kind in ('单选','多选'):
        if labels != list('ABCD') or any(not o['blocks'] for o in options):
            issues.append('选择题 A–D 选项不全')
            valid_body = False
        key = choice_key('\n'.join(map(block_text, answer)))
        if not key or not set(key) <= set(labels) or (len(key) == 1) != (kind == '单选'):
            issues.append('选择题答案键与题型或选项不符')
    if any(not o['blocks'] for o in options):
        issues.append('存在空选项')
        valid_body = False

    identity = card_identity(stem, parts, options, legacy_family=True)
    if not valid_body:
        # A structurally incomplete transcription has no reliable identity for cross-source merging.
        marker = paragraph([dict(kind='text', value=record['id'])])
        identity = card_identity([*stem, marker], parts, options, legacy_family=True)

    profiles = []
    profile_issues = []
    for row in submissions:
        if row.get('profile') is None:
            continue
        try:
            profile = dict(row['profile'])
            if profile.get('part_id', '') != '':
                raise ProfileError('PROFILE_INVALID', '视觉转卡仅接受整题画像')
            profiles.append(validated(dict(profile, question_id=identity['id']), expected_version=version,
                                      derived_rules=settings['rubric']['derived_rules']))
        except ProfileError as exc:
            profile_issues.append(str(exc))
        except (ValueError, TypeError, KeyError) as exc:
            profile_issues.append(f'PROFILE_INVALID: {exc}')
    if len(set(profiles)) > 1:
        profile_issues.append('PROFILE_INVALID: 多路提交的画像不一致')
    ready = not issues
    card = dict(**identity, **prompt, topic_code=topic, topic_name=topics[topic], solution=solution if ready else [],
                solution_source='official' if ready else 'missing', status='ready' if ready else 'incomplete',
                issues=sorted(set(issues)) if ready else ['needs_review', *sorted(set(issues))],
                source=source_record(record), source_visual=visuals['question'], solution_visual=visuals['solution'],
                vision_review=dict(state='verified' if ready else 'needs_review', source_asset_id=record['id'],
                                   submission_variants=len(submissions)))
    if not ready:
        card['pending_solution'] = solution
    return card, assets, profiles[0] if ready and profiles and not profile_issues else None, profile_issues


def publish(card, assets):
    folder = card_directory(card['id'])
    if not folder.exists():
        write_card(card, assets, folder.parent)
        return (folder/'card.json').relative_to(ROOT).as_posix()
    # Recover files published before a rolled-back transaction, or add an immutable revision.
    with TemporaryDirectory(dir=folder.parent, prefix='.vision-') as staged:
        write_card(card, assets, Path(staged))
        copy_assets(card, Path(staged)/card['id'], folder)
    return install_revision(card)


def store_profile(db, row):
    if row:
        cols = ','.join(PROFILE_COLUMNS)
        marks = ','.join('?' for _ in PROFILE_COLUMNS)
        updates = ','.join(f'{key}=excluded.{key}' for key in PROFILE_COLUMNS[3:])
        db.execute(f'INSERT INTO question_profiles({cols}) VALUES ({marks}) '
                   f'ON CONFLICT(question_id,part_id,rubric_version) DO UPDATE SET {updates}', row)


def attach_or_store(db, card, assets, profile):
    ident = card['id']
    source = card['source']
    prior = {r[0] for r in db.execute(
        'SELECT question_id FROM question_sources WHERE pool=? AND source_file=? AND source_position=?',
        (source['pool'],source['source_file'],source['index_position']))}
    if prior and prior != {ident}:
        return 'needs_review', ['该素材已挂接不同题卡，需核对正文变更']
    existing = db.execute('SELECT * FROM questions WHERE content_hash=?', (card['content_hash'],)).fetchone()
    versioned = has_family_version(db)
    if existing:
        active = read_card(ident, existing['card_relpath'])
        if card['status'] != 'ready':
            return 'needs_review', card['issues']
        if existing['status'] == 'ready' and active['status'] == 'ready':
            if reason := compare_standard(active, card):
                return 'needs_review', [reason]
            record_source(db, card)
            return 'already_attached' if prior else 'deduplicated', []
        if (existing['status'] == active['status'] == 'incomplete'
                and active.get('vision_review', {}).get('state') == 'needs_review' and active['source'] == source):
            if answer_fingerprint(active) and (reason := compare_standard(active, card)):
                return 'needs_review', [reason]
            if profile is None:
                return 'needs_review', ['PROFILE_MISSING: 修订后发布须提供活动版本整题画像']
            if any(active[k] != card[k] for k in ('topic_code','question_type')):
                return 'needs_review', ['复核后的题型或板块与原题卡不同']
            materialize_family(card, versioned=versioned, existing=existing)
            pointer = publish(card, assets)
            db.execute("UPDATE questions SET card_relpath=?, has_images=?, status='ready', has_solution=1, solution_source='official' WHERE id=?",
                       (pointer, has_figures(card), ident))
            store_profile(db, profile)
            return 'ready', []
        return 'needs_review', ['现库同题状态待核']
    materialize_family(card, versioned=versioned, legacy_family=card['family_id'], assets=assets, db=db)
    pointer = publish(card, assets)
    insert_card(db, card, versioned=versioned)
    db.execute('UPDATE questions SET card_relpath=?, has_images=? WHERE id=?', (pointer, has_figures(card), ident))
    record_source(db, card)
    store_profile(db, profile)
    return 'ready', []


def formula_repair(db, card, assets, profile):
    source = card['source']
    ident = card['id']
    if card['status'] != 'ready' or profile is None:
        return 'needs_review', card['issues'] or ['缺少合法整题画像']
    previous = db.execute(
        """SELECT q.* FROM question_sources s JOIN questions q ON q.id=s.question_id
           WHERE s.pool=? AND s.source_file=? AND s.source_position=?""",
        (source['pool'], source['source_file'], source['index_position'])).fetchall()
    if not previous or all(row['id']==ident for row in previous):
        return attach_or_store(db, card, assets, profile)
    if len(previous)!=1 or previous[0]['status']!='incomplete':
        return 'needs_review', ['无法安全替换当前出处关联']
    old = previous[0]
    original = read_card(old['id'],old['card_relpath'])
    if (original.get('vision_review',{}).get('source_asset_id') != card['vision_review']['source_asset_id']
            or not any('公式待核：' in issue for issue in original['issues'])
            or any(issue != 'needs_review' and '公式待核：' not in issue for issue in original['issues'])
            or any(old[k]!=card[k] for k in ('topic_code','question_type'))):
        return 'needs_review', ['原题卡存在非公式待核项或元数据变化']
    if (db.execute('SELECT count(*) FROM question_sources WHERE question_id=?',(old['id'],)).fetchone()[0]!=1
            or db.execute('SELECT 1 FROM student_history WHERE question_id=?',(old['id'],)).fetchone()):
        return 'needs_review', ['原题卡有其他出处或用题历史']
    db.execute('SAVEPOINT formula_source')
    db.execute('DELETE FROM question_sources WHERE question_id=?',(old['id'],))
    outcome, issues = attach_or_store(db, card, assets, profile)
    target = db.execute("SELECT 1 FROM questions WHERE id=? AND status='ready'",(ident,)).fetchone()
    if outcome not in ('ready','deduplicated') or not target:
        db.execute('ROLLBACK TO formula_source')
        outcome, issues = 'needs_review', issues or ['复核后的同题仍不可出卷']
    db.execute('RELEASE formula_source')
    return outcome, issues


def prepare_groups(submissions, records, pending, base, expected_version, spool, results):
    """Group by final body identity, retaining the exact scans without keeping a whole wave in RAM."""
    settings = config()
    grouped = defaultdict(list)
    for source_id, rows in submissions.items():
        if source_id not in pending:
            raise ValueError(f'{source_id} 不在待视觉转录清单')
        result = dict(source_asset_id=source_id, outcome='needs_review')
        results.append(result)
        try:
            card, assets, profile, profile_issues = build_card(records[source_id], rows, settings,
                                                              base, expected_version)
        except ValueError as exc:
            result['issues'] = [str(exc)]
            continue
        offsets = {name: (spool.tell(), spool.write(raw)) for name, raw in assets.items()}
        grouped[card['content_hash']].append((card, offsets, profile, profile_issues, result))
    return grouped


def merge_group(db, variants, spool, expected_version, repair_formulas, versioned):
    first = variants[0][0]
    parent = db.execute('SELECT id,family_id,status,card_relpath FROM questions WHERE content_hash=?',
                        (first['content_hash'],)).fetchone()
    parent_ready = parent and parent['status'] == 'ready'
    # An independently verified answer counts even when its profile is missing.
    standards = [card for card, *_ in variants if card['status'] == 'ready']
    if parent_ready:
        standards.insert(0, read_card(parent['id'], parent['card_relpath']))
    disagreement = next((reason for other in standards[1:]
                         if (reason := compare_standard(standards[0], other))), None)

    # A valid publisher must precede source-only copies, regardless of manifest order.
    variants.sort(key=lambda v: (v[2] is None, v[4]['source_asset_id']))
    for card, offsets, profile, profile_issues, result in variants:
        assets = {}
        for name, (offset, size) in offsets.items():
            spool.seek(offset)
            assets[name] = spool.read(size)
        family = parent['family_id'] if parent else card['family_id']
        if not parent and versioned:
            family = family_identity(card, assets=assets, db=db)
        result['family_variants'] = [r[0] for r in db.execute(
            'SELECT id FROM questions WHERE family_id=? AND id<>? ORDER BY id', (family, card['id']))]
        result['question_id'] = card['id'] if parent or parent_ready else None
        if card['status'] != 'ready' or disagreement:
            result['issues'] = card['issues'] or [disagreement]
            continue
        if not parent_ready or repair_formulas:
            try:
                validate_whole_profile(dict(zip(PROFILE_COLUMNS, profile)) if profile else None,
                                       expected_version=expected_version)
            except ProfileError as exc:
                result['issues'] = profile_issues or [str(exc)]
                continue
        store = formula_repair if repair_formulas else attach_or_store
        outcome, issues = store(db, card, assets, profile)
        if outcome == 'ready':
            parent_ready = True
            result['question_id'] = card['id']
        result.update(outcome=outcome, issues=issues)


def merge(db, submissions, records, pending, base, *, expected_version, repair_formulas=False):
    results = []
    with SpooledTemporaryFile(max_size=16 * 1024 * 1024) as spool:
        grouped = prepare_groups(submissions, records, pending, base, expected_version, spool, results)
        db.execute('BEGIN IMMEDIATE')
        require_active_rubric_version(db, expected_version)
        versioned = has_family_version(db)
        # Compare all standards under the established ID, including older transcriptions.
        aliases = corrected_identities(db)
        for key in aliases.keys() & grouped.keys():
            ident, original = aliases[key]
            variants = grouped.pop(key)
            for card, *_ in variants:
                card.update(id=ident, content_hash=original)
            grouped[original].extend(variants)
        for variants in grouped.values():
            merge_group(db, variants, spool, expected_version, repair_formulas, versioned)
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    scan_arguments(ap)
    ap.add_argument('jsonl', nargs='+', type=Path)
    ap.add_argument('--repair-formulas', action='store_true', help='重试纯公式语法拦截项，允许安全迁移原待核卡的出处')
    ap.add_argument('--ready-only', action='store_true', help=argparse.SUPPRESS)
    args = ap.parse_args()
    try:
        with connect(readonly=True) as source:
            version = get_active_rubric_version(source)
        records, audit = catalog(args.manifest, args.audit)
        pending = {row['id'] for row in audit if not row['match']}
        inputs = load_submissions(args.jsonl)
        if not inputs:
            raise ValueError('没有可合并的提交')
        with connect() as db:
            results = merge(db, inputs, records, pending, args.image_root or args.manifest.resolve().parent,
                            expected_version=version,
                            repair_formulas=args.repair_formulas)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        ap.exit(1, f'{exc}\n')
    print(json_line(results))


if __name__ == '__main__':
    main()
