"""Where a mirror commit is pushed from.

A repository's pre-push hook may require that the pushed commit is what is checked out and that nothing is uncommitted,
and may run the repository's checks on those files. The person's own checkout cannot be used for that, so when a hook is
active the push comes from a temporary linked worktree at the new commit, under the kit's state folder. Making it runs no
checkout hook, and this tool places nothing in it (`project_skills.TEMPORARY_PREFIX`).

Only worktrees this tool made are ever removed: their folder is under the kit's folder and has the prefix. Removal deletes
a link a hook left there as a link, never what it points to, and runs no `git worktree prune`, which would also forget
other people's worktrees.

The caller holds the repository's mirror lock, so a worktree found here belongs to no running push.
"""

from __future__ import annotations

import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

from . import gitops, project_scope
from .fsutil import sha256
from .paths import Layout
from .project_skills import TEMPORARY_PREFIX

CHECKOUT_TIMEOUT = 600   # Seconds to write a repository's files, filters included.
_REPARSE_POINT = 0x400


def folder_of(key: str) -> str:
    """The short folder name for one repository's lock and temporary worktrees."""
    return sha256(key.casefold().encode("utf-8"))[:12]


def _base(layout: Layout, key: str) -> Path:
    return layout.state / "mirror-worktrees" / folder_of(key)


def _git(root: Path, layout: Layout, *args: str, check: bool = True, timeout: int = gitops.LOCAL_TIMEOUT):
    quiet = ("-c", f"core.hooksPath={layout.state / 'no-hooks'}", "-c", "core.fsmonitor=false")
    return gitops.run(root, *quiet, *args, check=check, timeout=timeout, strip_config=True)


def _hook_file(root: Path) -> bool:
    """Whether Git would find a pre-push hook file for a push from `root`."""
    found = gitops.run(root, "rev-parse", "--git-path", "hooks/pre-push", strip_config=True).stdout.decode("utf-8", "replace").strip()
    path = Path(found) if os.path.isabs(found) else Path(root) / found
    return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))


def _configured_hook(root: Path) -> bool:
    """Whether the repository's configuration names a pre-push hook (`hook.<name>.event`)."""
    listed = gitops.run(root, "config", "--get-regexp", r"^hook\..*\.event$", check=False, strip_config=True).stdout.decode("utf-8", "replace")
    for line in listed.splitlines():
        key, _, event = line.partition(" ")
        if event.strip() != "pre-push":
            continue
        enabled = gitops.run(root, "config", "--type=bool", "--get", key[:-len("event")] + "enabled", check=False, strip_config=True)
        if enabled.stdout.strip() != b"false":
            return True
    return False


def active_hook(root: Path) -> bool:
    return _hook_file(root) or _configured_hook(root)


@contextmanager
def pushing_from(layout: Layout, key: str, root: Path, commit: str, hooked: bool):
    """The folder to push `commit` from: `root` itself without a pre-push hook, else a temporary worktree at `commit`.

    A hook folder that is not committed (`core.hooksPath` naming an untracked folder) would be missing in the worktree,
    and the push would then run no hook at all. Such a repository is pushed from `root`, so its hook still runs.
    """
    if not hooked:
        yield root
        return
    where = _base(layout, key) / (TEMPORARY_PREFIX + secrets.token_hex(4))
    where.parent.mkdir(parents=True, exist_ok=True)
    try:
        _git(root, layout, "worktree", "add", "--quiet", "--detach", "--no-checkout", str(where), commit, timeout=CHECKOUT_TIMEOUT)
        _git(where, layout, "reset", "--quiet", "--hard", commit, timeout=CHECKOUT_TIMEOUT)
        yield root if _hook_file(root) and not _hook_file(where) else where
    finally:
        _remove(layout, root, where)


def remove_stale(layout: Layout, key: str, root: Path) -> None:
    """Remove the worktrees a push that never finished, as after a crash, left behind."""
    base = _base(layout, key)
    found = {path for path in base.glob(TEMPORARY_PREFIX + "*")} if base.is_dir() else set()
    records = Path(root) / ".git" / "worktrees"
    for record in records.glob(TEMPORARY_PREFIX + "*") if records.is_dir() else ():
        try:
            gitfile = Path((record / "gitdir").read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            continue
        folder = gitfile.parent
        if folder.name.startswith(TEMPORARY_PREFIX) and project_scope.same_path(folder.parent, base):
            found.add(folder)
    for where in sorted(found):
        _remove(layout, root, where)


def _remove(layout: Layout, root: Path, where: Path) -> None:
    """Delete one temporary worktree. What cannot be deleted now, such as an open file, is left for a later push."""
    try:
        if os.path.lexists(where):
            _remove_tree(str(where))
    except OSError:
        return
    try:
        _git(root, layout, "worktree", "remove", "--force", str(where), check=False)   # Its folder is gone: only its record goes.
    except gitops.GitError:
        pass


def _is_link(found) -> bool:
    """A symbolic link, or on Windows any reparse point, such as a junction."""
    return stat.S_ISLNK(found.st_mode) or bool(getattr(found, "st_file_attributes", 0) & _REPARSE_POINT)


def _remove_tree(path: str) -> None:
    """Delete `path` and everything in it, never following a link."""
    found = os.lstat(path)
    if _is_link(found):
        try:
            os.unlink(path)
        except OSError:
            os.rmdir(path)   # A junction, or a link to a folder, on Windows.
    elif stat.S_ISDIR(found.st_mode):
        for name in os.listdir(path):
            _remove_tree(os.path.join(path, name))
        os.rmdir(path)
    else:
        try:
            os.unlink(path)
        except PermissionError:
            os.chmod(path, stat.S_IWRITE)   # A read-only file, on Windows.
            os.unlink(path)
