"""File operations that never leave a half-written file and keep permissions."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import Optional

ANY = object()
WINDOWS = sys.platform.startswith("win")


class ChangedUnderneath(Exception):
    """The file changed between reading it and replacing it, or another process holds it open."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_or_none(path) -> Optional[bytes]:
    try:
        return Path(path).read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except PermissionError:
        if Path(path).is_dir():
            return None
        raise


def real(path) -> Path:
    """Resolve symbolic links, including links in parent folders, without requiring the file to exist."""
    return Path(os.path.realpath(path))


def inside_without_links(base, path) -> bool:
    """Whether `path` is inside `base` and no part of it, from `base` down, is a link.

    Links above `base` may exist, as a dotfile manager makes them, so only `base` and what lies below it count.
    """
    base = Path(os.path.abspath(base))
    try:
        parts = Path(os.path.abspath(path)).relative_to(base).parts
    except ValueError:
        return False
    current = base
    for part in ("",) + parts:
        current = current / part if part else current
        try:
            info = current.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
    return True


def is_executable(path) -> bool:
    if WINDOWS:
        return False
    try:
        return bool(os.stat(path).st_mode & stat.S_IXUSR)
    except OSError:
        return False


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def _mode_for(existing: Optional[int], executable: Optional[bool]) -> Optional[int]:
    if WINDOWS:
        return None
    mode = existing if existing is not None else (0o666 & ~_umask())
    if executable is True:
        mode |= (mode & 0o444) >> 2
    elif executable is False:
        mode &= ~0o111
    return mode


def replace_with_retry(src: Path, dst: Path, seconds: float = 2.0) -> None:
    """Rename over a file, retrying while Windows reports it open in another process."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


def private_dir(path) -> None:
    """Make a folder readable only by its owner, where the system supports it."""
    if WINDOWS:
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def atomic_write(path, data: bytes, *, executable: Optional[bool] = None, expect=ANY, mode: Optional[int] = None) -> Path:
    """Write through any symbolic link to its target, by temporary file and rename.

    `expect` is the SHA-256 the file must still have just before the rename, or None
    when it must not exist; the write raises ChangedUnderneath otherwise.
    When `mode` is given on POSIX, the temp file is created with that mode so secrets
    never sit readable on disk before the rename.
    """
    target = real(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        existing = None
    tmp = target.with_name("." + target.name + ".aks-" + secrets.token_hex(4) + ".tmp")
    try:
        if mode is not None and not WINDOWS:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, mode)
        else:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            chosen_mode = _mode_for(existing, executable)
            if chosen_mode is not None:
                os.chmod(tmp, chosen_mode)
        if expect is not ANY:
            current = read_or_none(target)
            current_hash = None if current is None else sha256(current)
            if current_hash != expect:
                raise ChangedUnderneath(str(target))
        try:
            replace_with_retry(tmp, target)
        except PermissionError as error:
            raise ChangedUnderneath(f"{target} is open in another program: {error}") from None
    finally:
        if tmp.exists():
            tmp.unlink()
    return target


def remove_file(path, *, expect=ANY, seconds: float = 2.0) -> bool:
    """Delete a file through any symbolic link to its target.

    `expect` is the SHA-256 the file must have; the removal raises ChangedUnderneath otherwise. A
    file another program holds open on Windows is retried for `seconds`, then raises
    ChangedUnderneath, so the caller leaves it for the next run instead of stopping this one.
    """
    target = real(path)
    current = read_or_none(target)
    if current is None:
        return False
    if expect is not ANY and sha256(current) != expect:
        raise ChangedUnderneath(str(target))
    deadline = time.monotonic() + seconds
    while True:
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False
        except PermissionError as error:
            if time.monotonic() > deadline:
                raise ChangedUnderneath(f"{target} is open in another program: {error}") from None
            time.sleep(0.1)


def prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove empty folders from `start` up to, but not including, `stop`."""
    start, stop = Path(start), Path(stop)
    current = start
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def stat_signature(path) -> Optional[list]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]
