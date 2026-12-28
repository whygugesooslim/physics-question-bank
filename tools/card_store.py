"""File revisions for the SQLite-indexed cards."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from init_db import ROOT, json_line

CARD_ID = re.compile(r'Q[0-9a-f]{24}')
SOLUTION_SOURCES = frozenset(('official', 'ai_verified', 'missing'))


def provenance(card):
    value = card.get('solution_source', 'official' if card.get('solution') else 'missing')
    if value not in SOLUTION_SOURCES or (value == 'missing') == bool(card.get('solution')):
        raise ValueError(f"{card['id']} 的解析出处与解析正文不一致")
    return value


def card_directory(ident, *, root=None):
    if not CARD_ID.fullmatch(ident):
        raise ValueError(f'无效题卡 ID：{ident}')
    directory = (root or ROOT) / 'cards' / ident
    if directory.resolve() != directory:
        raise ValueError(f'题卡目录不能使用重定向：{directory}')
    return directory


def reusable_card(folder, card, assets):
    """Recognize only a complete write_card installation left before SQL commit."""
    if not folder.exists() and not folder.is_symlink():
        return False
    expected = {'card.json', 'assets'} if assets else {'card.json'}
    if (folder.is_symlink() or not folder.is_dir() or folder.resolve() != folder
            or {path.name for path in folder.iterdir()} != expected):
        raise ValueError(f'待发布题卡目录缺少文件或含其他内容：{folder}')
    path = folder / 'card.json'
    data = json_line(card).encode('utf-8')
    if (path.is_symlink() or not path.is_file()
            or path.read_bytes() not in (data + b'\n', data + b'\r\n')):
        raise ValueError(f'待发布题卡内容不一致：{path}')
    if assets:
        directory = folder / 'assets'
        if (directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory
                or {path.name for path in directory.iterdir()} != assets.keys()):
            raise ValueError(f'待发布题卡的附件目录不一致：{directory}')
        for name, raw in assets.items():
            path = directory / name
            if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
                raise ValueError(f'待发布题卡的附件内容不一致：{path}')
    return True


def read_card(ident, relpath, *, root=None):
    folder = card_directory(ident, root=root)
    path = ((root or ROOT) / relpath).resolve(strict=True)
    if not path.is_relative_to(folder) or path.name != 'card.json':
        raise ValueError(f'题卡地址越界：{path}')
    card = json.loads(path.read_text(encoding='utf-8'))
    if card['id'] != ident:
        raise ValueError(f'题卡内容和索引 ID 不一致：{path}')
    return card


def atomic_json(path, card):
    raw = (json_line(card) + '\n').encode()
    descriptor, temp = tempfile.mkstemp(dir=path.parent, prefix='.card-', suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def install_revision(card):
    """Write immutable content before SQLite switches its active card pointer."""
    folder = card_directory(card['id'])
    key = hashlib.sha256(json_line(card).encode()).hexdigest()
    directory = folder / 'revisions' / key
    if not directory.resolve().is_relative_to(folder):
        raise ValueError(f'题卡修订目录越界：{directory}')
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / 'card.json'
    if target.exists():
        if json.loads(target.read_text(encoding='utf-8')) != card:
            raise ValueError(f'题卡修订内容不一致：{target}')
    else:
        atomic_json(target, card)
    return target.relative_to(ROOT).as_posix()


def corrected_identities(db):
    """Map revised content to its original immutable ID and intake hash."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='question_content_aliases'").fetchone():
        return {}
    return {key: (ident, original) for key, ident, original in db.execute("""
        SELECT a.content_hash,q.id,q.content_hash FROM question_content_aliases a
        JOIN questions q ON q.id=a.question_id WHERE q.status='ready'
    """)}
