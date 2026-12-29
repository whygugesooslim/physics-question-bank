"""Portable input snapshots for locked packs and their renderers."""
from contextlib import suppress
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from card_store import CARD_ID, card_directory, provenance, read_card
from card_content import asset_refs
from init_db import ROOT, SAMPLE_ROOT
from layout import header_directory, layout, practice_number
from profile_rules import DIMENSIONS, PROFILE_COLUMNS, validate_whole_profile


class PackError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.details = dict(code=code, message=message, **details)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(canonical_json(value).encode('utf-8')).hexdigest()


def read_json(path):
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f'JSON 字段重复：{key}')
            fields[key] = value
        return fields

    return json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=unique_fields)


def lock_digest(lock):
    coverage = lock['history_coverage']
    sources = []
    for ident, source in coverage['sources'].items():
        summary = {key: source[key] for key in ('sha256', 'unresolved_count', 'history_count',
                                                'result_count') if key in source}
        if not (ident.startswith('file:') or PurePosixPath(ident).is_absolute()
                or PureWindowsPath(ident).is_absolute()):
            summary['id'] = ident
        sources.append(summary)
    core = {key: lock[key] for key in (
        'schema_version', 'pack_id', 'student', 'pack_number', 'theme', 'rubric_version',
        'resolved_spec', 'spec_hash', 'seed', 'applied_relaxations',
    )}
    core['ordered_items'] = [{key: item[key] for key in (
        'position', 'question_id', 'group', 'part_id', 'family_id', 'profile_snapshot', 'scope_snapshot',
        'card_relpath', 'card_render_digest', 'asset_digests',
    )} for item in lock['ordered_items']]
    # Optional on older locks. Per-question sources change on swap, unlike spec_hash.
    for item, frozen in zip(lock['ordered_items'], core['ordered_items']):
        if 'source_snapshot' in item:
            frozen['source_snapshot'] = item['source_snapshot']
    core['family_reuse'] = {key: lock['family_reuse'][key] for key in (
        'historical_families', 'historical_count', 'repeated_families', 'repeated_count',
    )}
    core['history_coverage'] = {key: coverage[key] for key in ('policy', 'status', 'unresolved_count')}
    core['history_coverage']['sources'] = sorted(sources, key=canonical_json)
    return digest(core)


def _path(root, relative):
    path = (root / relative).resolve(strict=True)
    if not path.is_file() or path != root / relative:
        raise ValueError(f'快照素材路径无效：{relative}')
    return path


def _card_material(card, folder, target=None):
    # The same card traversal used when publishing cards also finds retained OLE
    # inputs that the Word renderer may use in place of an image preview.
    render = {key: card[key] for key in ('question_type', 'stem', 'options', 'parts', 'answer', 'solution')}
    if card.get('adapted') is True:
        render['adapted'] = True
    assets = {}
    for ref in asset_refs(card):
        relative = ref['path']
        parts = relative.split('/')
        if (len(parts) != 2 or parts[0] != 'assets' or parts[1] in ('', '.', '..')
                or '\\' in relative or ':' in relative):
            raise ValueError(f'题卡素材必须位于 assets/ 下：{relative}')
        if relative not in assets:
            raw = _path(folder, relative).read_bytes()
            assets[relative] = sha256(raw).hexdigest()
            if target is not None:
                dest = target / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
        if assets[relative] != ref['sha256']:
            raise ValueError(f'素材 SHA-256 不一致：{relative}')
    return digest(render), assets


def _card_relpath(ident):
    if not isinstance(ident, str) or not CARD_ID.fullmatch(ident):
        raise ValueError(f'无效题卡 ID：{ident}')
    return f'cards/{ident}/card.json'


def delivery_root(bank):
    """A private deployment file binds this copy and user to one existing delivery link."""
    bank = bank.resolve()
    if not bank.is_dir():
        raise PackError('DELIVERY_PATH_INVALID', '找不到题库，请先挂载题库所在的磁盘')
    entry = bank / '交付'
    config = bank / 'config/delivery_local.json'
    if not config.exists() and not config.is_symlink():
        if entry.is_symlink() or (entry.exists() and not entry.is_dir()):
            raise PackError('DELIVERY_PATH_INVALID', '独立题库须使用自身的交付目录，外部链接需要本机交付配置')
        return entry
    try:
        if not config.is_file() or config.resolve() != config:
            raise ValueError('配置须为普通文件')
        settings = read_json(config)
        project, home, target = (Path(settings[key]) for key in ('project_root', 'user_home', 'delivery_root'))
        if project != bank or home != Path.home().resolve():
            raise ValueError('当前题库或用户目录与本机交付配置不符')
        if (target == home or not target.is_relative_to(home) or target.is_relative_to(bank)
                or target.resolve() != target or not target.is_dir()):
            raise ValueError('本机交付目标必须是当前用户目录下已存在的独立实体目录')
        if not entry.is_symlink() or entry.readlink() != target or entry.resolve() != target:
            raise ValueError(f'题库交付链接须以绝对路径直接指向 {target}')
        return target
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
        raise PackError('DELIVERY_PATH_INVALID', f'请检查 {config} 和交付链接，{exc}') from exc


def check_delivery_path(out, student, *, directory=None, spec=None, today=None):
    """Validate archive paths before writing. Explicit scratch exports remain independent."""
    delivery = delivery_root(ROOT)
    supplied = Path(out).absolute()
    output = supplied.resolve()
    if output.is_relative_to(SAMPLE_ROOT):
        raise PackError('DELIVERY_PATH_INVALID', '不能把试卷导出到只读示例库')
    for base in (ROOT / '交付', delivery):
        if supplied.is_relative_to(base) and output != delivery / supplied.relative_to(base):
            raise PackError('DELIVERY_PATH_INVALID', '学生和卷次目录不能重定向')
    if not output.is_relative_to(delivery):
        if delivery != ROOT / '交付' and output.is_relative_to(delivery.parent / ROOT.name):
            raise PackError('DELIVERY_PATH_INVALID', '不能在本机工作区另建题库，请使用配置的交付目录')
        return output
    parts = output.relative_to(delivery).parts
    owner = student or '通用'
    if (len(parts) != 2 or parts[0] == '_出卷工作稿'
            or student is not None and parts[0] != student):
        raise PackError('DELIVERY_PATH_INVALID',
                        f'请使用 {delivery}/{owner}/<卷种编号_专题_日期>/，或省略输出目录')
    if spec is not None:
        rendering = spec.get('rendering', {})
        template = rendering.get('template', 'practice')
        if template == 'practice':
            directory = header_directory(rendering.get('kind', '刷题包'),
                                         practice_number(spec['pack_number'], rendering.get('number')),
                                         spec['theme'], today=today)
        elif template == 'gd-mock':
            directory = header_directory(rendering.get('kind', '模拟卷'), rendering.get('number'),
                                         rendering['subtitle'], today=today)
        elif template == 'lesson':
            lesson = rendering['spec']
            directory = header_directory(lesson.get('kind', '教案'), lesson.get('number') or spec['pack_number'],
                                         lesson['title'], today=today)
    if directory is not None and output.name != directory:
        raise PackError('DELIVERY_PATH_INVALID', f'卷目录须与卷面一致，请使用 {output.parent / directory}')
    return output


def publish_directory(stage, out):
    from pack_publish import pack_guard

    with pack_guard(out):
        _publish_new(stage, out)


def _publish_new(stage, out):
    """Windows cannot rename a directory over an existing empty directory."""
    if out.exists():
        if not out.is_dir() or out.is_symlink() or any(out.iterdir()):
            raise PackError('OUTPUT_EXISTS', '输出目录已含文件，请为新锁指定独立目录')
        out.rmdir()  # also refuses a concurrent writer's new files
        try:
            stage.rename(out)
        except OSError:
            out.mkdir(exist_ok=True)
            raise
    else:
        stage.rename(out)


def publish_lock(out, spec, version, selected, coverage, family_reuse, *, db, root, today=None):
    """Publish a new directory; selected contains (group_id, query row, scope snapshot)."""
    from question_qa import freeze_review, review_context

    plans = {g['id']: g['filters'].get('teaching_plan') for g in spec['groups']}
    context = review_context(db, [row['id'] for _, row, _ in selected])
    if root is None:
        raise PackError('SNAPSHOT_INVALID', '无法从当前数据库确定题卡目录，不能冻结试卷')
    if root == SAMPLE_ROOT:
        spec = dict(spec, sample=True)
    out = check_delivery_path(out, spec['student'], spec=spec, today=today)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise PackError('OUTPUT_EXISTS', '输出目录已含文件，请为新锁指定独立目录')
    out.parent.mkdir(parents=True, exist_ok=True)
    lock = {key: spec[key] for key in ('student', 'pack_number', 'theme', 'seed')}
    lock.update(schema_version=1, pack_id=str(uuid4()), rubric_version=version,
                resolved_spec=spec, spec_hash=digest(spec), ordered_items=[],
                history_coverage=coverage, family_reuse=family_reuse, applied_relaxations=[])
    with TemporaryDirectory(dir=out.parent, prefix='.pack-') as temp:
        stage = Path(temp)
        for position, (group, row, scope) in enumerate(selected, 1):
            ident = row['id']
            try:
                profile = {key: row[key] for key in (*PROFILE_COLUMNS[1:], 'execution')}
                profile['question_id'] = ident
                validate_whole_profile(profile, expected_version=version)
                relpath = _card_relpath(ident)
                card = read_card(ident, row['card_relpath'], root=root)
                if (card['status'] != 'ready' or not card['answer'] or
                        card['question_type'] != row['question_type'] or
                        provenance(card) != row['solution_source']):
                    raise ValueError('题卡与发布索引不一致')
                destination = (stage / relpath).parent
                destination.mkdir(parents=True)
                render_digest, assets = _card_material(card, card_directory(ident, root=root), destination)
                (stage / relpath).write_text(canonical_json(card) + '\n', encoding='utf-8')
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise PackError('SNAPSHOT_INVALID', f'第 {position} 题 {ident}：{exc}',
                                position=position, question_id=ident) from exc
            item = dict(
                position=position, question_id=ident, group=group, part_id='', family_id=row['family_id'],
                profile_snapshot=profile, scope_snapshot=scope, card_relpath=relpath,
                card_render_digest=render_digest, asset_digests=assets,
            )
            if 'source_snapshot' in row:
                item['source_snapshot'] = row['source_snapshot'] or card.get('source') or {}
            freeze_review(db, item, card, plans[group], context)
            lock['ordered_items'].append(item)
        lock['lock_hash'] = lock_digest(lock)
        (stage / 'pack_lock.json').write_text(canonical_json(lock) + '\n', encoding='utf-8')
        publish_directory(stage, out)
    return lock


def read_lock(path):
    """Return the logical lock dict after verifying its version and digests. No database needed."""
    try:
        lock = read_json(path)
        if type(lock['schema_version']) is not int or lock['schema_version'] != 1:
            raise ValueError('锁清单版本须为 1')
        spec = lock['resolved_spec']
        if (digest(spec) != lock['spec_hash'] or lock_digest(lock) != lock['lock_hash'] or
                any(lock[key] != spec[key] for key in ('student', 'pack_number', 'theme', 'seed'))):
            raise ValueError('锁清单或需求摘要不一致')
        remaining = {group['id']: group['count'] for group in spec['groups']}
        ids = set()
        for position, item in enumerate(lock['ordered_items'], 1):
            ident = item['question_id']
            profile = item['profile_snapshot']
            if (item['position'] != position or item['part_id'] != '' or ident in ids or
                    item['card_relpath'] != _card_relpath(ident) or profile['question_id'] != ident):
                raise ValueError(f'第 {position} 题锁定身份无效：{ident}')
            validate_whole_profile(profile, expected_version=lock['rubric_version'])
            if profile['execution'] != max(profile['reasoning_load'], profile['math_load']):
                raise ValueError(f'第 {position} 题执行分量无效：{ident}')
            remaining[item['group']] -= 1
            ids.add(ident)
        if not ids or any(remaining.values()):
            raise ValueError('题序与联合组配额不一致')
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise PackError('LOCK_INVALID', str(exc)) from exc
    return lock


def validated_snapshot(path):
    """Return (lock, [(card_with_difficulty, absolute_card_folder), ...]) in locked order."""
    lock = read_lock(path)
    root = Path(path).resolve().parent
    items = []
    for item in lock['ordered_items']:
        ident, position = item['question_id'], item['position']
        try:
            card_file = _path(root, item['card_relpath'])
            card = read_json(card_file)
            if card['id'] != ident:
                raise ValueError('快照题卡 ID 与清单不同')
            if _card_material(card, card_file.parent) != (item['card_render_digest'], item['asset_digests']):
                raise ValueError('快照题卡或素材摘要不同')
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise PackError('SNAPSHOT_INVALID', f'第 {position} 题 {ident}：{exc}',
                            position=position, question_id=ident) from exc
        if 'source_snapshot' in item:
            card['source'] = item['source_snapshot']
        items.append((card | {'difficulty': item['profile_snapshot']}, card_file.parent))
    return lock, items


def _revision_pages(path, lock):
    """Page counts need audited artifacts. Missing or stale editions do not invalidate a lock."""
    try:
        from pack_audit import ROLES, verify_layout_audit

        audit = verify_layout_audit(Path(path).resolve().parent, lock)
        pages = {role: audit['checks'][role]['pdf']['pages'] for role in ROLES}
        if not all(type(count) is int and count > 0 for count in pages.values()):
            raise ValueError('版面审计缺少有效页数')
    except (ImportError, KeyError, OSError, TypeError, ValueError) as exc:
        return dict(status='unknown', reason=str(exc))
    return dict(status='verified', pages=pages)


def _revision_parameters(lock):
    """Project the template's printed header and answer spaces, excluding teaching notes."""
    config = lock['resolved_spec'].get('rendering') or {}
    template = config.get('template', 'practice' if config else None)
    number = lock.get('pack_number')
    if template == 'practice':
        number = practice_number(number, config.get('number'))
        params = dict(kind=config.get('kind', '刷题包'), theme=lock.get('theme'), spaces=config.get('spaces'))
    elif template == 'gd-mock':
        number = config.get('number', number)
        kind = '诊断卷' if (lock.get('theme') or '').endswith('诊断卷') else '模拟卷'
        params = dict(kind=config.get('kind', kind), subtitle=config.get('subtitle'), points=config.get('points'),
                      spaces=config.get('spaces'))
    elif template == 'lesson':
        spec = config.get('spec') or {}
        if spec.get('number') is not None:
            number = spec['number']
        try:
            items = [item for module in spec['modules'] for item in module['items']] + spec['homework']
            default = layout()['answer_space']['default_cm']
            spaces = [item.get('answer_space_cm', default) for item in items]
        except (AttributeError, KeyError, TypeError, ValueError):
            spaces = None
        params = dict(kind=spec.get('kind', '教案'), theme=spec.get('title'), spaces=spaces)
    else:
        return dict(template=None, kind=None, number=None, theme=None, spaces=None)
    params['show_source'] = bool(config.get('show_source'))
    # An omitted number prints no label. 05 and 5 print the same one.
    label = str(number).strip()
    return dict(template=template, number=int(label) if label.isdecimal() else '', **params)


def _revision_prompt(card):
    parts = [(part.get('part_id'), part.get('blocks'), part.get('options', [])) for part in card['parts']]
    return card['question_type'], card['stem'], card['options'], parts


def compare_packs(previous, current, reasons):
    """Compare two (path, lock, items) snapshots by ID, independently of position."""
    old_path, old_lock, old_items = previous
    path, lock, items = current
    old = {card['id']: (i, card) for i, (card, _) in enumerate(old_items, 1)}
    new = {card['id']: (i, card) for i, (card, _) in enumerate(items, 1)}

    def exclusive(source, other):
        return [dict(position=i, question_id=q) for q, (i, _) in source.items() if q not in other]

    unchanged, moves, changed = [], [], []
    for ident, (position, card) in new.items():
        if ident not in old:
            continue
        start, prior = old[ident]
        location = {'question_id': ident, 'from': start, 'to': position}
        if start == position:
            unchanged.append(position)
        else:
            moves.append(location)
        fields = []
        if _revision_prompt(prior) != _revision_prompt(card):
            fields.append('prompt')
        fields.extend(key for key in ('answer', 'solution') if prior[key] != card[key])
        if fields:
            changed.append(dict(location, fields=fields))

    before, after = _revision_parameters(old_lock), _revision_parameters(lock)
    params = ('template', 'kind', 'number', 'theme', 'subtitle', 'spaces', 'points', 'show_source')
    keys = [key for key in params if key in before or key in after]
    unknown = [key for key in keys if before.get(key) is None or after.get(key) is None]
    layout = dict(before=_revision_pages(old_path, old_lock), after=_revision_pages(path, lock),
                  changed_parameters=[key for key in keys if key not in unknown and before[key] != after[key]])
    if unknown:
        layout['unknown_parameters'] = unknown
    return dict(first_lock_hash=old_lock['lock_hash'], lock_hash=lock['lock_hash'],
                reused_count=len(unchanged) + len(moves), unchanged_positions=unchanged, moves=moves,
                removed=exclusive(old, new), added=exclusive(new, old), changed=changed, layout=layout,
                reasons=reasons or [dict(kind='未知')])
