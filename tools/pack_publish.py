"""Serialize pack readers and publishers. All directory switches stay on the output volume."""
from contextlib import contextmanager, nullcontext
from functools import wraps
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unicodedata import normalize

from pack_lock import PackError, read_json, validated_snapshot


@contextmanager
def _exclusive(parent):
    # The parent survives directory replacement. Kernel locks disappear on process exit.
    if os.name == 'nt':
        import msvcrt
        guard = parent / '.pack-publish.lock'
        if guard.is_symlink():
            raise PackError('OUTPUT_EXISTS', f'锁文件不能是链接：{guard}')
        fd = os.open(guard, os.O_RDWR | os.O_CREAT, 0o600)
    else:
        import fcntl
        fd = os.open(parent, os.O_RDONLY)
    try:
        try:
            if os.name == 'nt':
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise PackError('PACK_BUSY', f'{parent} 正在出卷或采用，请稍后重试') from exc
        yield
    finally:
        os.close(fd)


def _pending(out):
    key = normalize('NFC', out.name).casefold().encode()
    return out.with_name('.pack-switch-' + sha256(key).hexdigest()[:20])


def _revision(folder):
    """Snapshot file identities and metadata without following supplemental links."""
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f'卷目录无效：{folder}')
    info = folder.stat()
    lock = folder / 'pack_lock.json'
    if lock.is_symlink():
        raise ValueError(f'锁不能是链接：{lock}')
    fingerprint = sha256()

    # os.walk does not descend into symlinks. Report unreadable entries rather than skipping them.
    def fail(exc):
        raise exc

    for base, dirs, files in os.walk(folder, onerror=fail):
        dirs.sort()
        for name in sorted(dirs + files):
            path = Path(base) / name
            s = path.lstat()
            entry = (str(path.relative_to(folder)), s.st_dev, s.st_ino, s.st_mode,
                     s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            fingerprint.update(repr(entry).encode())
    return [info.st_dev, info.st_ino, sha256(lock.read_bytes()).hexdigest() if lock.exists() else None,
            fingerprint.hexdigest()]


def _recover(out, *, rollback=False):
    """Resume a two-rename switch, preserving both trees if a user has edited either one."""
    pending = _pending(out)
    if not os.path.lexists(pending):
        return
    old, new = pending / 'old', pending / 'new'
    try:
        record = pending / 'state.json'
        if pending.is_symlink() or record.is_symlink() or not pending.is_dir():
            raise ValueError('恢复目录或标记无效')
        state = read_json(record)
        if state['output'] != out.name or {p.name for p in pending.iterdir()} - {'old', 'new', record.name}:
            raise ValueError('恢复目录与卷名不符或含额外文件')
        prior = old if os.path.lexists(old) else out
        current = new if os.path.lexists(new) else out
        if (prior == current or (prior == old and current == new and os.path.lexists(out))
                or _revision(current) != state['new']):
            raise ValueError('新稿已变动，或原路径已被其他文件占用')
        before = _revision(prior)
        # A changed original may be restored, never discarded. Lock and directory must still match.
        if before[:3] != state['old'][:3] or (before[2] and before[2] != state['new'][2]):
            raise ValueError('原目录或原锁不符')
        if current == out and (rollback or before != state['old']):
            out.rename(new)
            current = new
        if prior == old and current == new:
            old.rename(out)
        # Detach first so a second interruption during cleanup cannot invalidate the record.
        with TemporaryDirectory(dir=out.parent, prefix='.render-', ignore_cleanup_errors=True) as temp:
            pending.rename(Path(temp) / 'finished')
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise PackError('PACK_RECOVERY_REQUIRED', f'请保留现场并核对 {pending} 与 {out}：{exc}') from exc
    if before != state['old']:
        raise PackError('PACK_CHANGED', f'出卷期间文件发生变化，已保留原目录及手动修改：{out}')


@contextmanager
def pack_guard(out, *, held_parent=None):
    out = out.resolve()
    with nullcontext() if out.parent == held_parent else _exclusive(out.parent):
        _recover(out)
        yield


def locked_source(function):
    """Hold the source steady from the first snapshot read until the render is published."""
    @wraps(function)
    def guarded(path, *args, **kwargs):
        path = Path(path).resolve()
        with pack_guard(path.parent):
            return function(path, *args, **kwargs)
    return guarded


def _install(out, ready, before):
    """Move completed directories only. Leave recovery data outside automatic temp cleanup."""
    if before is None:
        if os.path.lexists(out):
            raise PackError('OUTPUT_EXISTS', f'输出目录在出卷期间出现：{out}')
        ready.rename(out)
        return
    pending = _pending(out)
    bundle = ready.parent / 'switch'
    bundle.mkdir()
    state = dict(output=out.name, old=before, new=_revision(ready))
    (bundle / 'state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    ready.rename(bundle / 'new')
    if os.path.lexists(pending):
        raise PackError('PACK_RECOVERY_REQUIRED', f'存在待核对的恢复目录：{pending}')
    bundle.rename(pending)
    try:
        out.rename(pending / 'old')
        if _revision(pending / 'old') != before or os.path.lexists(out):
            raise PackError('PACK_CHANGED', f'出卷期间卷目录发生变化：{out}')
        (pending / 'new').rename(out)
    except BaseException:
        _recover(out, rollback=True)
        raise
    _recover(out)


def _snapshot(path, snapshot, out, names, input_spec):
    """Persist temporary input locks before running Word/PDF conversion, even across volumes."""
    lock, items = snapshot
    target = out / 'pack_lock.json'
    if target == path:
        return
    if target.is_symlink():
        raise PackError('OUTPUT_EXISTS', f'锁文件不能是链接：{target}')
    if target.exists():
        if validated_snapshot(target)[0]['lock_hash'] != lock['lock_hash']:
            raise PackError('OUTPUT_EXISTS', f'输出目录已有另一份锁：{target}')
        return
    if path.parent != out and path.is_relative_to(out):
        raise PackError('OUTPUT_EXISTS', f'不能将源锁的上级目录作为新卷目录：{out}')
    with TemporaryDirectory(dir=out.parent, prefix='.freeze-', ignore_cleanup_errors=True) as temp:
        ready = Path(temp) / 'ready'
        before = _revision(out) if out.exists() else None
        if path.parent == out:  # Alternate lock filename in an existing verified pack.
            shutil.copytree(out, ready, symlinks=True)
        else:
            ready.mkdir()
            if before:
                # Never recursively copy an unowned working directory, even if it contains the spec.
                allowed = Path(input_spec).resolve() if input_spec else None
                for f in out.iterdir():
                    if (f.is_symlink() or not f.is_file() or f not in (allowed, out / '.DS_Store')
                            or f.name in (*names, 'cards', 'layout_audit.json')):
                        raise PackError('OUTPUT_EXISTS', f'请指定独立空目录或原卷的锁，已有文件：{out}')
                    shutil.copy2(f, ready / f.name, follow_symlinks=False)
            for item, (_, folder) in zip(lock['ordered_items'], items):
                dest = (ready / item['card_relpath']).parent
                dest.mkdir(parents=True)
                for ref in ('card.json', *item['asset_digests']):
                    (dest / ref).parent.mkdir(exist_ok=True)
                    shutil.copyfile(folder / ref, dest / ref)
        with path.open('rb') as original, (ready / target.name).open('xb') as copy:
            shutil.copyfileobj(original, copy)
        if validated_snapshot(ready / target.name)[0]['lock_hash'] != lock['lock_hash']:
            raise PackError('LOCK_INVALID', '复制快照时锁发生变化')
        _install(out, ready, before)


@contextmanager
def render_workspace(path, snapshot, out, names, input_spec):
    out.parent.mkdir(parents=True, exist_ok=True)
    with pack_guard(out, held_parent=path.parent.parent):
        _snapshot(path, snapshot, out, names, input_spec)
        with TemporaryDirectory(dir=out.parent, prefix='.render-', ignore_cleanup_errors=True) as temp:
            try:
                yield Path(temp)
            except PackError as exc:
                exc.details.setdefault('lock', str(out / 'pack_lock.json'))
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise PackError('RENDER_FAILED', f'{exc}，请用 --lock 重试', lock=str(out / 'pack_lock.json')) from exc


def publish_render(stage, out, lock, names, audit):
    """Only a verified batch can replace an existing edition, regardless of its audit version."""
    from pack_audit import AUDIT_NAME, archive_previous, verify_layout_audit

    work = stage / 'work'
    if audit['hard_failures']:
        if not any(os.path.lexists(out / name) for name in (*names, AUDIT_NAME)):
            # Never overwrite an audit that appeared while the converter was running.
            try:
                os.link(work / AUDIT_NAME, out / AUDIT_NAME)
            except OSError:
                pass  # The error below still carries the full diagnosis on volumes without hard links.
        raise PackError('LAYOUT_AUDIT_FAILED', '版面检查硬失败，请核对诊断后使用原锁重试',
                        lock=str(out / 'pack_lock.json'), hard_failures=audit['hard_failures'],
                        warnings=audit['warnings'])
    ready = stage / 'ready'
    before = _revision(out)
    shutil.copytree(out, ready, symlinks=True)
    previous = archive_previous(ready, out.name, names, lock, work)
    for name in (*names, AUDIT_NAME):
        (work / name).replace(ready / name)
    if validated_snapshot(ready / 'pack_lock.json')[0]['lock_hash'] != lock['lock_hash']:
        raise PackError('LOCK_INVALID', '重印期间锁发生变化')
    verify_layout_audit(ready, lock)
    _install(out, ready, before)
    return out / previous if previous else None
