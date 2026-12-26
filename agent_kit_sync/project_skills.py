"""Discover eligible checkouts and protect the destinations of project skills and subagents.

A checkout here is the main checkout of a named repository or one of its linked worktrees. Everything but the question
of which paths Git tracks is answered by reading files, so a repository with many worktrees costs no process for a
checkout where nothing is written or removed.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from . import fsutil, gitops, project_scope

_ORIGIN = re.compile(r"^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$", re.IGNORECASE | re.ASCII)
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# The project folder each app reads subagents from, and the file type it loads there.
AGENT_FOLDERS = {"claude": (".claude", ".md"), "codex": (".codex", ".toml"), "antigravity": (".agents", ".md"), "cursor": (".cursor", ".md"),
                 "kiro": (".kiro", ".json")}
_SKILL_FOLDERS = {"claude": ".claude", "codex": ".agents", "cursor": ".agents", "antigravity": ".agents", "kiro": ".agents"}
# Every top folder a destination can lie in; one question to Git about these answers for all of a checkout's copies.
_APP_FOLDERS = (".agents", ".claude", ".codex", ".cursor", ".kiro")


def _git(root, *args):
    # Strip Git configuration and repository environment overrides so ambient caller settings
    # neither redirect reads nor break checkout verification.
    result = gitops.run(root, *args, check=False, strip_config=True)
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


def _origin(root):
    """The `owner/repository` of the one GitHub URL origin names, or None."""
    try:
        urls = _git(root, "remote", "get-url", "--all", "origin").decode("utf-8").splitlines()
    except (gitops.GitError, UnicodeError, OSError) as error:
        if isinstance(error, gitops.GitReadError) and error.code == 2:
            return None
        reason = str(error)
        if isinstance(error, gitops.GitError) and not isinstance(error, gitops.GitUnanswered):
            reason = f"git remote get-url failed with exit code {error.code}"   # Git's own output can quote the remote's address.
        raise ValueError(f"cannot read project origin of {root}. {reason}. The next sync tries again.") from None
    if len(urls) != 1:
        return None
    match = _ORIGIN.fullmatch(urls[0])
    return match.group(1) + "/" + match.group(2) if match else None


def main_checkouts(machine, repositories, origins=None):
    """Yield the eligible main checkouts of the named repositories, as `project_scope.Checkout`s, without writing.

    `origins` caches what each checkout's origin names, so planning many items asks Git once for each.
    """
    if machine.projects is None:
        return
    origins = {} if origins is None else origins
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
        key = project_scope.path_key(main.root)
        if key in seen:
            continue
        if key not in origins:
            origins[key] = _origin(main.root)
        origin = origins[key]
        if (origin is None or origin.casefold() not in allowed
                or origin.split("/", 1)[1].casefold() != main.root.name.casefold()):
            continue
        seen.add(key)
        yield main


# The folder name of a worktree agent-kit-sync makes for one push of generated copies. Such a worktree receives nothing.
TEMPORARY_PREFIX = "agent-kit-sync-push-"


def linked_worktrees(main):
    """The working folders of the main checkout's linked worktrees, read from Git's files.

    A worktree counts when its folder exists and its `.git` file and the repository's record of it point at each other.
    A link or junction on the way to it is followed: its real folder is what is returned, and nothing below that folder
    may be a link.
    """
    records = main.common_dir / "worktrees"
    try:
        names = sorted(os.listdir(records))
    except OSError:
        return []
    found, seen = [], {project_scope.path_key(main.root)}
    for name in names:
        record = records / name
        try:
            value = project_scope._line_value(project_scope._read_small(record / "gitdir", "gitdir"), "gitdir", record / "gitdir")
        except project_scope._Unreadable:
            continue
        gitfile = Path(os.path.abspath(value if os.path.isabs(value) else os.path.join(record, value)))
        if gitfile.name != ".git" or gitfile.parent.name.startswith(TEMPORARY_PREFIX):
            continue
        try:
            folder = project_scope.resolved_path(gitfile.parent)
        except (OSError, ValueError):
            continue
        if not _no_links(folder, folder / ".git") or not (folder / ".git").is_file():
            continue
        checkout = _checkout(folder)
        if checkout is None or not checkout.linked or not project_scope.same_path(checkout.git_dir, record):
            continue
        key = project_scope.path_key(checkout.root)
        if key not in seen:
            seen.add(key)
            found.append(checkout.root)
    return found


def listed_worktrees(main):
    """A comparison key for each folder the repository lists as a linked worktree, present or not.

    None when the list cannot be read, which says nothing about whether a worktree is gone.
    """
    git_dir = Path(main) / ".git"
    records = git_dir / "worktrees"
    try:
        names = os.listdir(records)
    except FileNotFoundError:
        return set() if gone(records) and git_dir.is_dir() else None
    except OSError:
        return None
    listed = set()
    for name in names:
        try:
            value = (records / name / "gitdir").read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
        gitfile = os.fsdecode(value).rstrip("\r\n")
        if gitfile:
            listed.add(project_scope.path_key(Path(os.path.abspath(os.path.join(records / name, gitfile))).parent))
    return listed


def gone(path):
    """True when nothing is at `path`, False when something is, and None when that cannot be told."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return None
    return False


def belongs(root, main) -> bool:
    """Whether `root` is still a checkout of the repository whose main checkout is `main`."""
    checkout = _checkout(root)
    return checkout is not None and project_scope.same_path(checkout.common_dir, Path(main) / ".git")


def _checkout(root):
    """The checkout whose working folder is exactly `root`, when Git's files tie it to its repository; else None."""
    lookup = project_scope.identify_at(root)
    if lookup.state != project_scope.FOUND or not project_scope.same_path(root, lookup.checkout.root):
        return None
    checkout = lookup.checkout
    if not checkout.linked:
        entry = Path(root) / ".git"
        return checkout if entry.is_dir() and project_scope.same_path(entry, checkout.common_dir) else None
    # A linked worktree: its Git folder is one of the shared folder's records, and that record names this folder back.
    record = checkout.git_dir
    if not (Path(root) / ".git").is_file() or not project_scope.same_path(record.parent, checkout.common_dir / "worktrees"):
        return None
    try:
        value = project_scope._line_value(project_scope._read_small(record / "gitdir", "gitdir"), "gitdir", record / "gitdir")
    except project_scope._Unreadable:
        return None
    gitfile = value if os.path.isabs(value) else os.path.join(record, value)
    return checkout if project_scope.same_path(gitfile, Path(root) / ".git") else None


def main_root(root):
    """The main checkout of the repository a checkout belongs to; `root` itself when it is one, or when it cannot tell."""
    checkout = _checkout(root)
    return checkout.common_dir.parent if checkout is not None and checkout.linked else root


def destinations(machine, apps, repositories, name, origins=None):
    """Yield eligible (app, checkout root, skill directory) triples without writing."""
    if project_scope.check_project_name(name):
        return
    seen = set()
    for main in main_checkouts(machine, repositories, origins):
        for root in [main.root] + linked_worktrees(main):
            for app in apps:
                folder = _SKILL_FOLDERS.get(app)
                if folder is None:
                    continue
                dest = root / folder / "skills" / name
                key = project_scope.path_key(dest)
                if key not in seen:
                    seen.add(key)
                    yield app, root, dest


def agent_destinations(machine, apps, repositories, name, origins=None):
    """Yield eligible (app, checkout root, subagent file) triples without writing.

    Cursor reads Claude Code's and Codex's project folders, so it gets a file of its own only when neither does.
    """
    if project_scope.check_project_name(name):
        return
    if "claude" in apps or "codex" in apps:
        apps = [app for app in apps if app != "cursor"]
    for main in main_checkouts(machine, repositories, origins):
        for root in [main.root] + linked_worktrees(main):
            for app in apps:
                if app in AGENT_FOLDERS:
                    folder, suffix = AGENT_FOLDERS[app]
                    yield app, root, root / folder / "agents" / (name + suffix)


def _unit(parts):
    """The part of a destination the tool owns as a whole: a skill's folder, or a subagent's file."""
    if len(parts) >= 3 and parts[0] in (".agents", ".claude") and parts[1] == "skills" and not project_scope.check_project_name(parts[2]):
        return parts[:3]
    if len(parts) == 3 and parts[1] == "agents":
        stem, suffix = os.path.splitext(parts[2])
        if (parts[0], suffix) in AGENT_FOLDERS.values() and not project_scope.check_project_name(stem):
            return parts
    return None


def contained(root: Path, path: Path) -> bool:
    """Whether `path` is a project destination inside a checkout, with no link on the way. Starts no process.

    A main checkout must be reached without a link from the top of the filesystem. A linked worktree may be reached
    through one, so only what lies at and below its folder is checked.
    """
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    if not root.is_dir() or not _no_links(root, path) or not _no_links(root, root / ".git"):
        return False
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    if _unit(parts) is None:
        return False
    checkout = _checkout(root)
    return checkout is not None and (checkout.linked or _no_links(Path(root.anchor), root))


def tracked_paths(root: Path) -> set:
    """Every path under the app folders that the index or HEAD of a checkout holds. Raises when Git cannot say."""
    paths = [":(literal)" + folder for folder in _APP_FOLDERS]
    listed = (_git(root, "ls-files", "-z", "--", *paths) + _git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths)).split(b"\0")
    found = set()
    for raw in listed:
        if raw:
            tracked = os.fsdecode(raw).replace("\\", "/")
            found.add(tracked.casefold() if os.name == "nt" else tracked)
    return found


def tracked(root: Path, path: Path, cache: dict):
    """Whether Git tracks a destination that `contained` accepts. None when Git cannot say.

    `cache` holds each checkout's tracked paths, so Git is asked about a checkout once per cache. It also
    holds why Git could not answer; see `failure`.
    """
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    if root not in cache:
        try:
            cache[root] = tracked_paths(root)
            cache.pop(("failure", root), None)
        except (gitops.GitError, OSError, UnicodeError) as error:
            cache[root] = None
            cache[("failure", root)] = str(error)
    if cache[root] is None:
        return None
    unit = "/".join(_unit(path.relative_to(root).parts))
    if os.name == "nt":
        unit = unit.casefold()
    return any(held == unit or held.startswith(unit + "/") or unit.startswith(held + "/") for held in cache[root])


def failure(cache: dict, root: Path, path: Path):
    """Why Git could not answer about `path` in the checkout at `root`, or None when it did not fail."""
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    listing = cache.get(("failure", root)) if root in cache and cache[root] is None else None
    return cache.get(("failure", path)) or listing


def safe_path(root: Path, path: Path, cache=None) -> bool:
    """Whether a project destination is inside a checkout and clear of links and tracked files.

    `cache` is a dictionary of tracked paths to reuse; see `tracked`.
    """
    return contained(root, path) and tracked(root, path, {} if cache is None else cache) is False


def refusal_signature(root: Path, path: Path, cause: str) -> str:
    """What a destination looked like when Git gave a definite answer against it, so it is not asked again until that changes.

    `cause` is "tracked" or "unignored". The first depends on the checkout's Git index, and the second on the files that
    decide what Git ignores: the repository's `info/exclude` and each `.gitignore` from the checkout down to the file.
    """
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    lookup = project_scope.identify_at(root)
    decides = []
    if lookup.state == project_scope.FOUND:
        if cause == "tracked":
            decides = [lookup.checkout.git_dir / "index"]
        else:
            parts = path.relative_to(root).parts
            decides = [lookup.checkout.common_dir / "info" / "exclude"] + [root.joinpath(*parts[:depth], ".gitignore") for depth in range(len(parts))]
    return json.dumps([cause] + [fsutil.stat_signature(item) for item in [path] + decides])


def behind_link(folder) -> bool:
    """Whether `folder` exists and is reached through a link or junction."""
    folder = Path(os.path.abspath(folder))
    return folder.is_dir() and not _no_links(Path(folder.anchor), folder)


def add_exclude_rule(root: Path, path: Path) -> bool:
    """Add one anchored local exclude rule for `path`, preserving existing bytes. Starts no process."""
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    parts = path.relative_to(root).parts
    if len(parts) < 3 or any("\n" in part or "\r" in part for part in parts):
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
        return True
    except (OSError, fsutil.ChangedUnderneath):
        return False


def ensure_excluded(root: Path, path: Path, cache=None):
    """Protect a safe destination from Git with an exclude rule, and confirm that Git ignores it.

    True when Git ignores it, False when Git says it does not, as when a `.gitignore` of the repository negates the
    rule, and None when the destination is unsafe or something failed.
    """
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    cache = {} if cache is None else cache
    cache.pop(("failure", path), None)
    if not safe_path(root, path, cache) or not add_exclude_rule(root, path):
        return None
    return ignored(root, path, cache)


def ignored(root: Path, path: Path, cache=None):
    """Whether Git ignores a destination: True, False when Git says it does not, and None when Git cannot say.

    `cache`, when given, holds why Git could not say; see `failure`.
    """
    root, path = Path(os.path.abspath(root)), Path(os.path.abspath(path))
    cache = {} if cache is None else cache
    cache.pop(("failure", path), None)
    try:
        _git(root, "check-ignore", "--no-index", "-q", "--", "/".join(path.relative_to(root).parts))
        return True
    except (OSError, UnicodeError, gitops.GitError) as error:
        if isinstance(error, gitops.GitReadError) and error.code == 1:
            return False
        cache[("failure", path)] = str(error)
        return None
