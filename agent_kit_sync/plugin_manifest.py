"""The manifest of a plugin folder agent-kit-sync writes, shared by the Antigravity and Cursor plugins.

A manifest is agent-kit-sync's when it names the plugin agent-kit-sync writes. Any other file at the
manifest's place is left alone, and the functions say why instead of raising.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Optional, Tuple

from .fsutil import ChangedUnderneath, atomic_write, read_or_none, remove_file, sha256


def read(manifest: Path, name: str) -> Tuple[Optional[bytes], Optional[str]]:
    """(the bytes of our manifest or None when there is none, why the file there is not ours)."""
    try:
        info = os.lstat(manifest)
    except FileNotFoundError:
        return None, None
    except OSError as error:
        return None, f"{manifest}: {error}"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{manifest} is not a regular file"
    try:
        raw = read_or_none(manifest)
    except OSError as error:
        return None, f"{manifest}: {error}"
    if raw is None:
        return None, f"{manifest} could not be read"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, f"{manifest} is not valid JSON"
    if not isinstance(parsed, dict) or parsed.get("name") != name:
        return None, f"{manifest} already exists for another plugin"
    return raw, None


def ensure(manifest: Path, desired: dict) -> Optional[str]:
    """Write or update the manifest when it is absent or ours. Returns an error message or None."""
    raw, error = read(manifest, desired["name"])
    if error:
        return error
    data = (json.dumps(desired, indent=2) + "\n").encode("utf-8")
    if raw == data:
        return None
    try:
        atomic_write(manifest, data, expect=None if raw is None else sha256(raw))
    except (ChangedUnderneath, OSError) as error:
        return f"{manifest}: {error}"
    return None


def remove(manifest: Path, name: str) -> Optional[str]:
    """Remove the manifest when it is ours. Returns an error message or None."""
    raw, error = read(manifest, name)
    if error or raw is None:
        return error
    try:
        remove_file(manifest, expect=sha256(raw))
    except (ChangedUnderneath, OSError) as error:
        return f"{manifest}: {error}"
    return None


def rmdir_if_empty(folder: Path) -> None:
    try:
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass
