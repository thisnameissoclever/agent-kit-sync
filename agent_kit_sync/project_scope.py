"""Identify which repository a folder belongs to by reading Git's own files.

Project-scoped instruction sections are meant to load only for sessions that run inside a configured repository or one of its worktrees. Two steps need that answer and must give the same one: recording each configured main checkout (`discover`, built on `identify_at`), and deciding whether the folder an agent opened belongs to a recorded checkout (`match_session`, built on `identify`, which applies the same function to each folder on its walk upward). Both read the same files and compare the same resolved paths.

This module launches no process and needs no Git version. It reads the files Git keeps: a `.git` folder, or a `.git` file (a gitfile) whose `gitdir:` line points at the real Git folder; the `commondir` file in a linked worktree's Git folder, which points at the Git folder the worktrees share; and `HEAD`, `objects`, and `refs`, which show that a folder is a repository. A submodule is its own repository: its nearest `.git` entry belongs to the submodule, so its identity differs from its parent's.

A result is one of three states. `FOUND` names the checkout. `NONE` means no `.git` entry was found where the lookup looked: from `identify`, in the start folder and every folder above it; from `identify_at`, in that one folder. `UNKNOWN` means Git's files could not be read or do not form a repository (a broken pointer after a move, an unavailable volume, a denied read), so the answer should not be used to deliver text, and a caller should keep what it last accepted.

Paths are compared by their resolved real path, because device and inode numbers can change across reboots and remounts. On macOS the comparison also ignores letter case and Unicode normalization differences, because the default volume ignores them; on a case-sensitive macOS volume, two folders whose names differ only by case would compare equal. Windows resolves the on-disk spelling itself, and its comparison ignores case. Other systems compare exactly, so a case-insensitive folder on one of them is not detected.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .model import WINDOWS_DEVICE_NAMES, folder_name

FOUND = "found"
NONE = "none"
UNKNOWN = "unknown"

# Discovery states for a configured project name.
PRESENT = "present"
ABSENT = "absent"
REJECTED = "rejected"

# Match states for a session folder against a recorded project.
MATCH = "match"
NO_MATCH = "no match"

# Git's own files are a few dozen bytes; a file past this size is treated as malformed.
_SMALL_FILE = 64 * 1024
_HEX_OBJECT_NAME = re.compile(rb"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_RESERVED_WINDOWS_NAMES = frozenset({name.upper() for name in WINDOWS_DEVICE_NAMES} | {"COM\u00b9", "COM\u00b2", "COM\u00b3", "LPT\u00b9", "LPT\u00b2", "LPT\u00b3"})


@dataclass(frozen=True)
class Checkout:
    """A repository folder: the working folder that holds the `.git` entry and where its Git data lives.

    All three paths are resolved real paths. A main checkout's Git folder is also the shared Git folder. A linked worktree's Git folder sits inside the shared one.
    """

    root: Path
    git_dir: Path
    common_dir: Path
    linked: bool


@dataclass(frozen=True)
class Lookup:
    """What a read of Git's files found: `FOUND` with a checkout, or `NONE` or `UNKNOWN` with the reason."""

    state: str
    checkout: Optional[Checkout] = None
    detail: str = ""


@dataclass(frozen=True)
class Project:
    """A configured main checkout as discovery recorded it. Both paths are resolved real paths."""

    name: str
    root: str
    common_dir: str


@dataclass(frozen=True)
class Candidate:
    """What discovery found for one configured project name, with the reason in plain words."""

    name: str
    state: str
    detail: str
    project: Optional[Project] = None


@dataclass(frozen=True)
class Discovery:
    """The result of discovery for a projects folder: one candidate per name, in the order given, plus aliases.

    `aliases` lists each group of names that resolve to one checkout.
    """

    folder: str
    candidates: Tuple[Candidate, ...]
    aliases: Tuple[Tuple[str, ...], ...] = ()

    def projects(self) -> List[Project]:
        return [c.project for c in self.candidates if c.state == PRESENT and c.project is not None]


@dataclass(frozen=True)
class Match:
    """Whether a session folder belongs to one recorded project."""

    name: str
    state: str
    detail: str = ""


class _Unreadable(Exception):
    """Git's files cannot be read or do not form a repository, so the answer is unknown."""


class _TooLarge(_Unreadable):
    """A file is larger than any Git file."""


# ---------------------------------------------------------------------------------- path comparison

def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).lower()


def _true_case(path: str, listdir: Callable[[str], List[str]] = os.listdir) -> str:
    """Spell each existing component of `path` as its folder lists it, for volumes that ignore case.

    A component that is listed exactly keeps its spelling. Otherwise a single listed name that matches ignoring case and Unicode normalization replaces it. A component that is missing, ambiguous, or in a folder that cannot be listed keeps the spelling it had.
    """
    drive, rest = os.path.splitdrive(path)
    current = drive + os.sep
    for part in [piece for piece in rest.split(os.sep) if piece]:
        actual = part
        try:
            names = set(listdir(current))
        except OSError:
            names = None
        if names is not None and part not in names:
            folded = _fold(part)
            hits = [name for name in names if _fold(name) == folded]
            if len(hits) == 1:
                actual = hits[0]
        current = os.path.join(current, actual)
    return current


def resolved_path(path) -> Path:
    """The resolved real path of `path`, spelled as it is on disk where the volume ignores case."""
    resolved = os.path.realpath(os.fspath(path))
    if sys.platform == "darwin":
        resolved = _true_case(resolved)
    return Path(resolved)


def path_key(path) -> str:
    """A string that is equal for two spellings of one real path under the native path rules."""
    return _key(resolved_path(path))


def _key(resolved) -> str:
    """The comparison string of a path that is already resolved, with no read of the filesystem."""
    text = os.path.normcase(str(resolved))
    return _fold(text) if sys.platform == "darwin" else text


def same_path(first, second) -> bool:
    return path_key(first) == path_key(second)


# ------------------------------------------------------------------------------------ reading files

def _read_small(path: Path, what: str) -> bytes:
    """The bytes of a small regular file. A named pipe or other special file is refused without waiting on it."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise _Unreadable(f"cannot read {what} at {path}: {error.strerror or error}") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise _Unreadable(f"{what} at {path} is not a regular file")
            data = handle.read(_SMALL_FILE + 1)
    except OSError as error:
        raise _Unreadable(f"cannot read {what} at {path}: {error.strerror or error}") from None
    if len(data) > _SMALL_FILE:
        raise _TooLarge(f"{what} at {path} is too large to be a Git file")
    return data


def _is_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except OSError:
        return False


def _check_git_dir(git_dir: Path, *, shared: bool) -> None:
    """Raise `_Unreadable` unless `git_dir` holds a valid `HEAD`, and, when `shared`, `objects` and `refs`."""
    head = _read_small(git_dir / "HEAD", "HEAD").strip()
    # Git accepts "ref:" followed by optional whitespace and a name under refs/, or a full object name.
    symbolic = head.startswith(b"ref:") and head[4:].lstrip(b" \t\r\n").startswith(b"refs/")
    if not symbolic and not _HEX_OBJECT_NAME.match(head):
        raise _Unreadable(f"HEAD at {git_dir / 'HEAD'} is neither a branch reference nor an object name")
    if shared:
        for child in ("objects", "refs"):
            if not _is_dir(git_dir / child):
                raise _Unreadable(f"the Git folder {git_dir} has no {child} folder")


def _line_value(data: bytes, what: str, path: Path) -> str:
    """The text of a one-line Git file, without its line ending. Git keeps spaces at the end of a path."""
    if b"\0" in data:
        raise _Unreadable(f"{what} at {path} contains a null byte")
    text = os.fsdecode(data).rstrip("\r\n")
    if not text:
        raise _Unreadable(f"{what} at {path} is empty")
    return text


def _resolve_from(base: Path, value: str) -> Path:
    return resolved_path(value if os.path.isabs(value) else os.path.join(base, value))


def _git_dir_of(entry: Path, root: Path) -> Path:
    """The Git folder a `.git` entry stands for: the folder itself, or where a gitfile points."""
    try:
        info = os.lstat(entry)
        if stat.S_ISLNK(info.st_mode):
            info = os.stat(entry)
    except OSError as error:
        raise _Unreadable(f"cannot inspect {entry}: {error.strerror or error}") from None
    if stat.S_ISDIR(info.st_mode):
        return resolved_path(entry)
    if not stat.S_ISREG(info.st_mode):
        raise _Unreadable(f"{entry} is neither a folder nor a file")
    data = _read_small(entry, "the gitfile")
    if not data.startswith(b"gitdir: "):
        raise _Unreadable(f"the gitfile {entry} does not start with 'gitdir: '")
    target = _resolve_from(root, _line_value(data[len(b"gitdir: "):], "the gitfile", entry))
    if not _is_dir(target):
        raise _Unreadable(f"the gitfile {entry} points to {target}, which is not a folder")
    return target


def _shared_dir_of(git_dir: Path) -> Path:
    """The Git folder shared by all worktrees of the repository: where `commondir` points, else `git_dir`."""
    pointer = git_dir / "commondir"
    try:
        os.lstat(pointer)
    except (FileNotFoundError, NotADirectoryError):
        return git_dir
    except OSError as error:
        raise _Unreadable(f"cannot inspect {pointer}: {error.strerror or error}") from None
    target = _resolve_from(git_dir, _line_value(_read_small(pointer, "commondir"), "commondir", pointer))
    if not _is_dir(target):
        raise _Unreadable(f"commondir at {pointer} points to {target}, which is not a folder")
    return target


def identify_at(directory) -> Lookup:
    """Identify the repository whose working folder is exactly `directory`, without looking upward.

    `NONE` means `directory` has no `.git` entry. It checks one configured name, so an ordinary subfolder of another repository stays an ordinary folder.
    """
    try:
        root = resolved_path(directory)
    except (OSError, ValueError) as error:
        return Lookup(UNKNOWN, None, f"cannot resolve {directory}: {error}")
    return _identify_resolved(root)


def _identify_resolved(root: Path) -> Lookup:
    """`identify_at` for a folder that is already a resolved real path."""
    try:
        return _read_checkout(root)
    except _Unreadable as problem:
        return Lookup(UNKNOWN, None, str(problem))
    except (OSError, ValueError) as error:
        # A decoding error (a UnicodeError is a ValueError) or a failure while resolving a path from Git's files.
        return Lookup(UNKNOWN, None, f"cannot read the Git files under {root}: {error}")


def _read_checkout(root: Path) -> Lookup:
    entry = root / ".git"
    try:
        os.lstat(entry)
    except (FileNotFoundError, NotADirectoryError):
        return Lookup(NONE, None, f"{root} has no .git entry")
    except OSError as error:
        raise _Unreadable(f"cannot inspect {entry}: {error.strerror or error}") from None
    git_dir = _git_dir_of(entry, root)
    _check_git_dir(git_dir, shared=False)
    common_dir = _shared_dir_of(git_dir)
    _check_git_dir(common_dir, shared=True)
    return Lookup(FOUND, Checkout(root, git_dir, common_dir, linked=_key(git_dir) != _key(common_dir)))


def identify(start) -> Lookup:
    """Identify the repository `start` belongs to: the one with the nearest `.git` entry at or above it.

    The walk stops at the nearest entry even when it is malformed or unreadable, so a broken submodule or worktree is judged on its own entry. A submodule has its own entry and therefore its own identity.
    """
    try:
        folder = resolved_path(start)
    except (OSError, ValueError) as error:
        return Lookup(UNKNOWN, None, f"cannot resolve {start}: {error}")
    try:
        mode = os.stat(folder).st_mode
    except (OSError, ValueError) as error:
        return Lookup(UNKNOWN, None, f"cannot inspect {folder}: {getattr(error, 'strerror', None) or error}")
    if not stat.S_ISDIR(mode):
        folder = folder.parent
    while True:
        found = _identify_resolved(folder)
        if found.state != NONE:
            return found
        if folder.parent == folder:
            return Lookup(NONE, None, f"no repository from {resolved_path(start)} up to the root of the filesystem")
        folder = folder.parent


# ----------------------------------------------------------------------------- configured project names

def check_project_name(name) -> Optional[str]:
    """Why `name` cannot be one literal child folder name on every supported system, or None if it can.

    The rules of `model.folder_name` apply first: no path separators, drive paths, dot components, control characters, `*?"<>|`, leading or trailing spaces, trailing dots, or Windows device names. A project name adds square brackets (wildcard syntax), the C1 control characters, device names that carry spaces or superscript digits, and `CONIN$` and `CONOUT$`. Names that are not valid Unicode text (lone surrogates), or that the filesystem encoding cannot store, are rejected. Spelling, case, inner spaces, and Unicode are kept as given.
    """
    if not isinstance(name, str) or not name:
        return "a project name must be a nonempty string"
    try:
        name.encode("utf-8")
        os.fsencode(name)
    except UnicodeError:
        return "a project name must be valid text the filesystem can store"
    if folder_name(name) is None:
        return "a project name must be one plain folder name: no path separators, drive paths, dot components, control characters, wildcard characters, Windows device names, or spaces and dots at its ends"
    if any(127 <= ord(char) <= 159 for char in name):
        return "a project name cannot contain control characters"
    if "[" in name or "]" in name:
        return "a project name cannot contain wildcard syntax"
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_WINDOWS_NAMES or name.upper() in ("CONIN$", "CONOUT$"):
        return "a project name cannot be a name Windows reserves"
    return None


# ------------------------------------------------------------------------------------ recording

def _is_bare(folder: Path) -> bool:
    """Whether `folder` is itself a Git folder, which makes it a bare repository. A `HEAD` that is a regular file but cannot be read raises `_Unreadable`."""
    head = folder / "HEAD"
    try:
        mode = os.stat(head).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        raise _Unreadable(f"cannot read HEAD at {head}: {error.strerror or error}") from None
    if not stat.S_ISREG(mode):
        return False
    try:
        _read_small(head, "HEAD")
    except _TooLarge:
        return False
    try:
        _check_git_dir(folder, shared=True)
    except _Unreadable:
        return False
    return True


def _candidate(folder: Path, name: str) -> Candidate:
    problem = check_project_name(name)
    if problem:
        return Candidate(name, REJECTED, problem)
    child = Path(os.path.join(folder, name))
    try:
        os.lstat(child)
    except (FileNotFoundError, NotADirectoryError):
        return Candidate(name, ABSENT, f"no folder named {name} in {folder}")
    except OSError as error:
        return Candidate(name, UNKNOWN, f"cannot inspect {child}: {error.strerror or error}")
    try:
        info = os.stat(child)
    except OSError as error:
        return Candidate(name, UNKNOWN, f"cannot inspect the target of {child}: {error.strerror or error}")
    if not stat.S_ISDIR(info.st_mode):
        return Candidate(name, REJECTED, f"{child} is not a folder")
    found = identify_at(child)
    if found.state == UNKNOWN:
        return Candidate(name, UNKNOWN, found.detail)
    if found.state == NONE:
        try:
            bare = _is_bare(resolved_path(child))
        except (_Unreadable, OSError, ValueError) as error:
            return Candidate(name, UNKNOWN, str(error))
        if bare:
            return Candidate(name, REJECTED, f"{child} is a bare repository, which has no working folder")
        return Candidate(name, REJECTED, f"{child} has no .git entry, so it is an ordinary folder or a subfolder of another repository")
    checkout = found.checkout
    if checkout.linked:
        return Candidate(name, REJECTED, f"{child} is a linked worktree; a project name must name the main checkout")
    return Candidate(name, PRESENT, f"main checkout at {checkout.root}", Project(name, str(checkout.root), str(checkout.common_dir)))


def _distinct(names: Iterable) -> list:
    """The names in order with repeats of a string dropped. Anything else is kept for `check_project_name` to reject."""
    kept, seen = [], set()
    for name in names:
        if isinstance(name, str):
            if name in seen:
                continue
            seen.add(name)
        kept.append(name)
    return kept


def discover(projects_folder, names: Iterable[str]) -> Discovery:
    """Check each configured name in the projects folder.

    A name is present only when its folder holds a `.git` entry of its own and that entry is a main checkout. A name with no folder is absent. A linked worktree, a bare repository, an ordinary folder, and a name that is not a safe folder name are rejected. When the projects folder or a folder inside it cannot be read, the name is unknown.
    """
    folder = Path(os.fspath(projects_folder))
    names = _distinct(names)
    try:
        if not stat.S_ISDIR(os.stat(folder).st_mode):
            raise NotADirectoryError(str(folder))
    except (OSError, ValueError) as error:
        reason = f"cannot read the projects folder {folder}: {getattr(error, 'strerror', None) or error}"
        return Discovery(str(folder), tuple(Candidate(name, UNKNOWN, reason) for name in names))
    candidates = tuple(_candidate(folder, name) for name in names)
    groups: Dict[Tuple[str, str], List[str]] = {}
    for candidate in candidates:
        if candidate.project is not None:
            key = (_key(candidate.project.root), _key(candidate.project.common_dir))
            groups.setdefault(key, []).append(candidate.name)
    aliases = tuple(tuple(sorted(group)) for group in groups.values() if len(group) > 1)
    return Discovery(str(folder), candidates, tuple(sorted(aliases)))


# -------------------------------------------------------------------------------------- the session

def match_session(session_dir, projects: Iterable[Project]) -> List[Match]:
    """For each recorded project, say whether the session folder belongs to it.

    The session folder matches when its nearest repository shares a Git folder with the recorded main checkout, and that checkout still sits at its recorded path as a main checkout. A separate clone elsewhere has a different Git folder, so it has its own identity even with the same remote. When the named main checkout is gone, a surviving linked worktree does not match. A session whose repository cannot be identified, or a recorded checkout that cannot be read, is `UNKNOWN`.
    """
    projects = list(projects)
    session = identify(session_dir)
    if session.state == NONE:
        return [Match(p.name, NO_MATCH, session.detail) for p in projects]
    if session.state == UNKNOWN:
        return [Match(p.name, UNKNOWN, session.detail) for p in projects]
    results = []
    for project in projects:
        current = identify_at(project.root)
        if current.state == UNKNOWN:
            results.append(Match(project.name, UNKNOWN, current.detail))
        elif current.state == NONE:
            results.append(Match(project.name, NO_MATCH, f"the main checkout {project.root} is absent"))
        elif current.checkout.linked:
            results.append(Match(project.name, NO_MATCH, f"{project.root} is now a linked worktree"))
        elif _key(current.checkout.root) != _key(project.root):
            results.append(Match(project.name, NO_MATCH, f"{project.root} now resolves to {current.checkout.root}"))
        elif _key(current.checkout.common_dir) != _key(project.common_dir):
            results.append(Match(project.name, NO_MATCH, f"{project.root} now has a different Git folder than the one recorded"))
        elif _key(session.checkout.common_dir) != _key(project.common_dir):
            results.append(Match(project.name, NO_MATCH, f"{session.checkout.root} belongs to a different repository"))
        else:
            results.append(Match(project.name, MATCH, f"{session.checkout.root} shares the Git folder {project.common_dir}"))
    return results
