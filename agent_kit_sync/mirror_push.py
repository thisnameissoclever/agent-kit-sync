"""Where a mirror commit is pushed from.

A repository's pre-push hook may require that the pushed commit is what is checked out and that nothing is uncommitted,
and may run the repository's checks on those files. The person's own checkout cannot be used for that, and may sit on a
commit from before the hook existed, so every push comes from a temporary linked worktree at the new commit, under the
kit's state folder, and Git finds the hook there. Making it runs no checkout hook, and this tool places no project items
in it (`project_skills.TEMPORARY_PREFIX`).

A `core.hooksPath` inside the checkout means the same place inside the worktree, so the hook runs as the new commit has it.
A folder there that the commit holds no file of was generated in the checkout, as by Husky, and is copied over.

Only worktrees this tool made are ever removed: their folder is under the kit's folder and has the prefix. Removal deletes
a link a hook left there as a link, never what it points to, and runs no `git worktree prune`, which would also forget
other people's worktrees.

The caller holds the repository's mirror lock, so a worktree found here belongs to no running push.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

from . import gitops, project_scope
from .fsutil import sha256
from .paths import Layout
from .project_skills import TEMPORARY_PREFIX

CHECKOUT_TIMEOUT = 600   # Seconds to write a repository's files, filters included.
_REPARSE_POINT = 0x400
HOOKS_FILES = 200                    # The most a generated hooks folder may hold to be copied.
HOOKS_BYTES = 5 * 1024 * 1024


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


def _runnable(path: Path) -> bool:
    return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))


def _inside(root: Path, folder: str):
    """`folder` relative to the checkout `root` when it is in its working files, else None. A link that `folder` itself
    is does not count: what matters is where the configuration points."""
    folder = os.path.abspath(folder)
    target = os.path.join(os.path.realpath(os.path.dirname(folder)), os.path.basename(folder))
    try:
        found = os.path.relpath(os.path.normcase(target), os.path.normcase(os.path.realpath(root)))
    except ValueError:
        return None   # Another drive.
    parts = Path(found).parts
    if parts and parts[0] in ("..", ".git"):
        return None
    # Spelled as configured, since normcase lowers the case on Windows.
    return Path(*Path(target).parts[-len(parts):]).as_posix() if parts else "."


def map_hooks(layout: Layout, root: Path, where: Path):
    """Arrange for a push from the worktree `where` to run the pre-push hook as the new commit has it.

    Returns (Git options for the push, why the push must not happen or ""). The second is set only when a hook that is
    active in the checkout `root` would not run.
    """
    if _configured_hook(root) and not _configured_hook(where):
        return [], "its hook.<name> configuration applies only to the checkout"
    listed = gitops.run(root, "config", "--path", "--get", "core.hooksPath", check=False, strip_config=True)
    value = listed.stdout.decode("utf-8", "replace").rstrip("\r\n") if listed.returncode == 0 else ""
    if not value:
        return [], "" if not _hook_file(root) or _hook_file(where) else "it is not in the temporary worktree"
    configured = os.path.join(str(root), value)   # An absolute value stands as it is.
    rel = _inside(root, configured)
    if rel is None:
        if os.path.isabs(value):
            return [], ""
        # A relative path out of the checkout would lead elsewhere from the worktree, so say where the checkout means.
        return ["-c", f"core.hooksPath={Path(os.path.abspath(configured)).as_posix()}"], ""
    source, mapped = Path(configured), where / rel
    options = ["-c", f"core.hooksPath={mapped.as_posix()}"] if os.path.isabs(value) else []
    wanted = _runnable(source / "pre-push")
    if not _git(where, layout, "ls-files", "-z", "--", f":(literal){rel}").stdout and wanted:
        why = _copy_hooks(layout, source, where, rel)
        if why:
            return options, why
    if wanted and not _runnable(mapped / "pre-push"):
        return options, "its pre-push file is not committed, while other files in that folder are"
    return options, ""


def _copy_hooks(layout: Layout, source: Path, where: Path, rel: str) -> str:
    """Copy a generated hooks folder into the worktree. "" when it is there now, else why it was not copied."""
    step = where
    for part in Path(rel).parts:
        step = step / part
        if os.path.lexists(step) and _is_link(os.lstat(step)):
            return "the new commit has a link on the way to the hooks folder"
    if _is_link(os.lstat(source)):
        return "the hooks folder is a link"
    names = sorted(os.listdir(source))
    found = {name: os.lstat(source / name) for name in names}
    if any(_is_link(entry) or not stat.S_ISREG(entry.st_mode) for entry in found.values()):
        return "the hooks folder is not committed and holds a link or a subfolder"
    if len(names) > HOOKS_FILES:
        return f"the hooks folder is not committed and holds more than {HOOKS_FILES} files"
    if sum(entry.st_size for entry in found.values()) > HOOKS_BYTES:
        return f"the hooks folder is not committed and holds more than {HOOKS_BYTES // (1024 * 1024)} MB"

    def status() -> bytes:
        return _git(where, layout, "status", "--porcelain", "--untracked-files=all").stdout

    before, target = status(), where / rel
    target.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copyfile(source / name, target / name)
        os.chmod(target / name, stat.S_IMODE(found[name].st_mode))   # Keeps the executable bit.
    if status() != before:
        _remove_tree(str(target))
        return "the hooks folder is neither committed nor ignored by Git, so a copy would leave uncommitted files"
    return ""


@contextmanager
def pushing_from(layout: Layout, key: str, root: Path, commit: str):
    """A temporary worktree of `root` at `commit`, to push from."""
    where = _base(layout, key) / (TEMPORARY_PREFIX + secrets.token_hex(4))
    where.parent.mkdir(parents=True, exist_ok=True)
    try:
        _git(root, layout, "worktree", "add", "--quiet", "--detach", "--no-checkout", str(where), commit, timeout=CHECKOUT_TIMEOUT)
        _git(where, layout, "reset", "--quiet", "--hard", commit, timeout=CHECKOUT_TIMEOUT)
        yield where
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
