"""Discover eligible checkouts and protect project skill destinations."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from . import fsutil, gitops, project_scope

_ORIGIN = re.compile(r"^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$", re.IGNORECASE | re.ASCII)
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _git(root, *args):
    # Git configuration and common-directory environment overrides can redirect reads.
    for key in os.environ:
        if key in ("GIT_CONFIG", "GIT_COMMON_DIR") or key.startswith("GIT_CONFIG_"):
            raise gitops.GitReadError(args, -3, "Git environment override is set")
    result = gitops.run(root, *args, check=False)
    if result.returncode:
        raise gitops.GitReadError(args, result.returncode, gitops.messages(result))
    return result.stdout


def _inside(base, path):
    try:
        return os.path.commonpath((str(base), str(path))) == str(base)
    except (ValueError, OSError):
        return False


def _no_links(base, path, *, report_error=False):
    base, path = Path(os.path.abspath(base)), Path(os.path.abspath(path))
    if not _inside(base, path):
        return False
    current = base
    for part in (None,) + path.relative_to(base).parts:
        if part is not None:
            current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        except OSError:
            if report_error:
                raise ValueError("cannot inspect project checkout path") from None
            return False
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            return False
    return True


def _origin(root, allowed):
    try:
        urls = _git(root, "remote", "get-url", "--all", "origin").decode("utf-8").splitlines()
    except gitops.GitReadError as error:
        if error.code == 2:
            return False
        raise ValueError("cannot read project origin") from None
    except (gitops.GitError, UnicodeError, OSError):
        raise ValueError("cannot read project origin") from None
    if len(urls) != 1:
        return False
    match = _ORIGIN.fullmatch(urls[0])
    return bool(match and match.group(2).casefold() == root.name.casefold()
                and (match.group(1) + "/" + match.group(2)).casefold() in allowed)


def destinations(machine, apps, repositories, name):
    """Yield eligible (app, checkout root, skill directory) triples without writing."""
    if project_scope.check_project_name(name) or machine.projects is None:
        return
    allowed = {r.casefold() for r in repositories if isinstance(r, str) and _REPOSITORY.fullmatch(r)}
    basenames = {r.split("/", 1)[1] for r in allowed}
    try:
        entries = list(Path(machine.projects).iterdir())
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError("cannot list projects folder") from None
    seen = set()
    for entry in entries:
        if entry.name.casefold() not in basenames:
            continue
        if not _no_links(Path(entry.absolute().anchor), entry.absolute(), report_error=True):
            continue
        try:
            entry.stat()
        except OSError:
            raise ValueError("cannot inspect project checkout") from None
        lookup = project_scope.identify_at(entry)
        if lookup.state == project_scope.UNKNOWN:
            raise ValueError("cannot identify project checkout")
        if (lookup.state != project_scope.FOUND or lookup.checkout.linked
                or not _no_links(entry, entry / ".git", report_error=True)
                or not (entry / ".git").is_dir()
                or not project_scope.same_path(entry / ".git", lookup.checkout.common_dir)):
            continue
        main = lookup.checkout
        if not _inside(project_scope.resolved_path(machine.projects), main.root):
            continue
        if not _origin(main.root, allowed):
            continue
        for app in apps:
            folder = ".claude" if app == "claude" else ".agents" if app in ("codex", "cursor", "antigravity") else None
            if folder is None:
                continue
            dest = main.root / folder / "skills" / name
            key = project_scope.path_key(dest)
            if key not in seen:
                seen.add(key)
                yield app, main.root, dest


def safe_path(root: Path, path: Path) -> bool:
    """Whether a project skill path is inside a checkout and clear of links and tracked files."""
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    if (not root.is_dir() or not _no_links(Path(root.anchor), root)
            or not _no_links(root, path) or not _no_links(root, root / ".git")):
        return False
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    if len(parts) < 3 or parts[0] not in (".agents", ".claude") or parts[1] != "skills" or project_scope.check_project_name(parts[2]):
        return False
    checkout = project_scope.identify_at(root)
    if (checkout.state != project_scope.FOUND or checkout.checkout.linked
            or not (root / ".git").is_dir()
            or not project_scope.same_path(root / ".git", checkout.checkout.common_dir)
            or not project_scope.same_path(root, checkout.checkout.root)):
        return False
    skill = "/".join(parts[:3])
    try:
        paths = [":(literal)" + "/".join(parts[:n]) for n in (1, 2, 3)]
        tracked = (_git(root, "ls-files", "-z", "--", *paths) + _git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths)).split(b"\0")
        if os.name == "nt":
            skill = skill.casefold()
        for raw in tracked:
            if not raw:
                continue
            tracked_path = os.fsdecode(raw).replace("\\", "/")
            if os.name == "nt":
                tracked_path = tracked_path.casefold()
            if tracked_path == skill or tracked_path.startswith(skill + "/") or skill.startswith(tracked_path + "/"):
                return False
    except (gitops.GitError, OSError, UnicodeError):
        return False
    return True


def ensure_excluded(root: Path, skill_file: Path) -> bool:
    """Add one anchored local exclude rule, preserving existing bytes and shared worktrees."""
    root, skill_file = Path(os.path.abspath(root)), Path(os.path.abspath(skill_file))
    if not safe_path(root, skill_file):
        return False
    parts = skill_file.relative_to(root).parts
    if len(parts) < 4 or any("\n" in part or "\r" in part for part in parts):
        return False
    found = project_scope.identify_at(root)
    if found.state != project_scope.FOUND:
        return False
    common = found.checkout.common_dir
    exclude = common / "info" / "exclude"
    if not _no_links(common, exclude):
        return False
    # Escape ignore metacharacters, including backslash and trailing spaces.
    escaped = re.sub(r"([\\*?\[\]#! ])", r"\\\1", "/".join(parts))
    rule = ("/" + escaped).encode("utf-8")
    try:
        old = fsutil.read_or_none(exclude)
        if old is None or rule not in old.splitlines():
            content = old or b""
            if content and not content.endswith(b"\n"):
                content += b"\n"
            fsutil.atomic_write(exclude, content + rule + b"\n", expect=None if old is None else fsutil.sha256(old))
        probe = "/".join(parts)
        _git(root, "check-ignore", "--no-index", "-q", "--", probe)
        return True
    except (OSError, UnicodeError, fsutil.ChangedUnderneath, gitops.GitError):
        return False
