"""Portable input snapshots for locked packs and their renderers."""
from contextlib import suppress
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from card_store import CARD_ID, card_directory, provenance, read_card
from ingest_docx import asset_refs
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


def card_material(card, folder, target=None):
    # The same card traversal used when publishing cards also finds retained OLE
    # inputs that the Word renderer may use in place of an image preview.
    render = {key: card[key] for key in ('question_type', 'stem', 'options', 'parts', 'answer', 'solution')}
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


def publish_directory(stage, out):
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


def publish_lock(out, spec, version, selected, coverage, family_reuse, *, root=None):
    """Publish a new directory; selected contains (group_id, query row, scope snapshot)."""
    out = Path(out).resolve()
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
                render_digest, assets = card_material(card, card_directory(ident, root=root), destination)
                (stage / relpath).write_text(canonical_json(card) + '\n', encoding='utf-8')
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise PackError('SNAPSHOT_INVALID', f'第 {position} 题 {ident}：{exc}',
                                position=position, question_id=ident) from exc
            lock['ordered_items'].append(dict(
                position=position, question_id=ident, group=group, part_id='', family_id=row['family_id'],
                profile_snapshot=profile, scope_snapshot=scope, card_relpath=relpath,
                card_render_digest=render_digest, asset_digests=assets,
            ))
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
            if card_material(card, card_file.parent) != (item['card_render_digest'], item['asset_digests']):
                raise ValueError('快照题卡或素材摘要不同')
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise PackError('SNAPSHOT_INVALID', f'第 {position} 题 {ident}：{exc}',
                            position=position, question_id=ident) from exc
        items.append((card | {'difficulty': item['profile_snapshot']}, card_file.parent))
    return lock, items
