"""Recoverable atomic file edits for a configured music library."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

_UNSUPPORTED_LOCK = {errno.EISDIR, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}


@contextmanager
def directory_lock(fd: int, directory: Path):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_LOCK:
            raise
        base = Path(tempfile.gettempdir()) / f"roon-companion-locks-{os.getuid()}"
        base.mkdir(mode=0o700, exist_ok=True)
        base_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(base_fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError("Unsafe local lock directory")
            name = hashlib.sha256(os.fsencode(directory)).hexdigest() + ".lock"
            lock_fd = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=base_fd)
            try:
                if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                    raise PermissionError("Invalid local lock file")
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(lock_fd)
        finally:
            os.close(base_fd)
    else:
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def library_directory(root: Path, directory: Path):
    parts = directory.relative_to(root).parts
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def atomic_json(path: Path, data) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".journal-", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _digest(stream) -> str:
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync_directory(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_LOCK:
            raise


def edit_library_file(root, state_dir, target, transform, *, expected=None):
    """Back up the old bytes and journal the edit before replacing or removing the file.

    transform receives a writable copy, or is None for deletion. On SMB the
    fallback lock coordinates processes on this host.
    """
    root = Path(root).resolve(strict=True)
    target = Path(target)
    if not target.is_absolute():
        target = root / target
    relative = target.relative_to(root)
    if not relative.parts or ".." in relative.parts or target.resolve() != target:
        raise ValueError("File must be inside the music library without symbolic links")
    parent, name = target.parent, target.name
    with library_directory(root, parent) as fd, directory_lock(fd, parent):
        try:
            source_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            if transform is None or expected:
                raise
            source_fd = None
        source = os.fdopen(source_fd, "rb") if source_fd is not None else None
        temp = ".roon-edit-" + secrets.token_hex(16)
        temp_exists = False
        try:
            previous = os.fstat(source.fileno()) if source else None
            if previous and not stat.S_ISREG(previous.st_mode):
                raise ValueError("The target must be a regular file")
            backup_root = Path(state_dir) / "file_transactions"
            backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if backup_root.is_symlink():
                raise ValueError("Invalid rollback directory")
            job = Path(tempfile.mkdtemp(dir=backup_root))
            old_hash = None
            if source:
                old_hash = _digest(source)
                if expected is not None and old_hash != expected:
                    raise ValueError("The file has changed since the previous edit")
                source.seek(0)
                with (job / "original").open("xb") as backup:
                    shutil.copyfileobj(source, backup)
                    backup.flush()
                    os.fsync(backup.fileno())

            new_hash = None
            if transform is not None:
                mode = stat.S_IMODE(previous.st_mode) if previous else 0o644
                temp_fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, mode, dir_fd=fd)
                temp_exists = True
                with os.fdopen(temp_fd, "w+b") as stage:
                    if source:
                        source.seek(0)
                        shutil.copyfileobj(source, stage)
                        os.fchmod(stage.fileno(), mode)
                    stage.seek(0)
                    transform(stage)
                    stage.flush()
                    os.fsync(stage.fileno())
                    new_hash = _digest(stage)

            record = {"root": str(root), "target": str(relative), "before": old_hash, "after": new_hash}
            atomic_json(job / "transaction.json", record)
            for directory in (job, backup_root):
                check_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    _sync_directory(check_fd)
                finally:
                    os.close(check_fd)

            with library_directory(root, parent) as check_fd:
                if not os.path.samestat(os.fstat(fd), os.fstat(check_fd)):
                    raise ValueError("The library directory has changed")
                try:
                    current = os.stat(name, dir_fd=check_fd, follow_symlinks=False)
                except FileNotFoundError:
                    current = None
                if (previous is None) != (current is None) or (
                    previous and (not os.path.samestat(previous, current)
                                  or previous.st_mtime_ns != current.st_mtime_ns
                                  or previous.st_size != current.st_size)
                ):
                    raise ValueError("The file has changed during the edit")
                if transform is None:
                    os.unlink(name, dir_fd=check_fd)
                else:
                    os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=check_fd)
                    temp_exists = False
                _sync_directory(check_fd)
            return job.name
        finally:
            if source:
                source.close()
            if temp_exists:
                os.unlink(temp, dir_fd=fd)


def restore_library_file(root, state_dir, target, operation: str):
    root = Path(root).resolve(strict=True)
    job_dir = Path(state_dir) / "file_transactions"
    if not operation.startswith("tmp") or Path(operation).name != operation:
        raise ValueError("Invalid rollback selection")
    job = job_dir / operation
    if job.resolve().parent != job_dir.resolve() or job.is_symlink():
        raise ValueError("Invalid rollback selection")
    record = json.loads((job / "transaction.json").read_text(encoding="utf-8"))
    if record["root"] != str(root) or (root / record["target"]) != Path(target) or not record["after"]:
        raise ValueError("Rollback does not match this file")

    def restore(stage):
        with (job / "original").open("rb") as original:
            if _digest(original) != record["before"]:
                raise ValueError("Rollback backup could not be verified")
            original.seek(0)
            stage.seek(0)
            stage.truncate()
            shutil.copyfileobj(original, stage)

    return edit_library_file(root, state_dir, target, restore, expected=record["after"])
