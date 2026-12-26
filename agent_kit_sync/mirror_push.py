"""Where a mirror commit is pushed from.

A repository's pre-push hook may require that the pushed commit is what is checked out and that nothing is uncommitted,
and may run the repository's checks on those files. The person's own checkout cannot be used for that, and may sit on a
commit from before the hook existed, so every push comes from a temporary linked worktree at the new commit, under the
kit's state folder, and Git finds the hook there. Making it runs no checkout hook, and this tool places no project items
in it (`project_skills.TEMPORARY_PREFIX`).

A setting from an `includeIf` or from the checkout's own `config.worktree` may not reach the worktree, so when the
worktree's own Git would look elsewhere, the push is told the folder to use (`map_hooks`). A folder inside the checkout's files means the same place
inside the worktree, so the hook runs as the new commit has it. A folder there that the commit holds no file of was
generated in the checkout, as by Husky, and is copied over.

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

CHECKOUT_TIMEOUT = 1800  # Seconds to write a repository's files, filters included.
_REPARSE_POINT = 0x400
HOOKS_FILES = 200                    # The most a generated hooks folder may hold to be copied.
HOOKS_BYTES = 5 * 1024 * 1024


def folder_of(key: str) -> str:
    """The short folder name for one repository's lock and temporary worktrees."""
    return sha256(key.casefold().encode("utf-8"))[:12]


def _base(layout: Layout, key: str) -> Path:
    return layout.state / "mirror-worktrees" / folder_of(key)


def _git(root: Path, layout: Layout, *args: str, check: bool = True, timeout: int = gitops.LOCAL_TIMEOUT, kill_tree: bool = False):
    quiet = ("-c", f"core.hooksPath={layout.state / 'no-hooks'}", "-c", "core.fsmonitor=false")
    return gitops.run(root, *quiet, *args, check=check, timeout=timeout, strip_config=True, kill_tree=kill_tree)


def _windows() -> bool:
    return os.name == "nt"


def _hook_file(folder: Path) -> Path:
    """The pre-push hook in `folder` as Git picks it, or where it would be. On Windows Git also runs `pre-push.exe`."""
    names = ("pre-push", "pre-push.exe") if _windows() else ("pre-push",)
    return next((folder / name for name in names if (folder / name).is_file()), folder / names[0])


def _hook_path(root: Path, options=()) -> Path:
    """The pre-push file Git would run for a push from `root` with `options`, whether or not it exists. Git is run as
    the push runs it, and a Git that cannot answer raises, so nothing is pushed."""
    found = gitops.run(root, *options, "rev-parse", "--git-path", "hooks/pre-push", plain=True).stdout.decode("utf-8", "surrogateescape")
    found = found.rstrip("\r\n")
    return _hook_file((Path(found) if os.path.isabs(found) else Path(root) / found).parent)


def _config(root: Path, *args: str) -> str:
    """What `git config` answers, as a push from `root` would read it. "" when nothing is set; raises when Git cannot say."""
    done = gitops.run(root, "config", *args, check=False, plain=True)
    if done.returncode not in (0, 1):
        raise gitops.GitError(("config", *args), done.returncode, gitops.messages(done))
    return done.stdout.decode("utf-8", "surrogateescape")


def _configured_hooks(root: Path) -> set:
    """(name, command) of each enabled pre-push hook the configuration names (`hook.<name>.event`)."""
    found = set()
    for record in _config(root, "-z", "--get-regexp", r"^hook\..*\.event$").split("\0"):
        key, _, event = record.partition("\n")
        if event.strip() != "pre-push":
            continue
        name = key[:-len("event")]
        if _config(root, "--type=bool", "--get", name + "enabled").strip() != "false":
            found.add((name, _config(root, "--get", name + "command")))
    return found


def active_hook(root: Path, options=()) -> bool:
    return _runnable(_hook_path(root, options)) or bool(_configured_hooks(root))


def _runnable(path: Path) -> bool:
    return path.is_file() and (_windows() or os.access(path, os.X_OK))


def _same(one: Path, other: Path) -> bool:
    return os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))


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

    Returns (Git options for the push, why the push must not happen or ""). Git is asked which hook the checkout `root`
    runs and which one the worktree would run with those options, and the push must not happen when the checkout has a
    runnable one and the worktree would not run the one meant to take its place.
    """
    if not _configured_hooks(root) <= _configured_hooks(where):
        return [], "its hook.<name> configuration applies only to the checkout"
    here = _hook_path(root)
    wanted = _runnable(here)
    folder = Path(os.path.abspath(here.parent))
    configured = bool(_config(root, "--get", "core.hooksPath").strip())
    rel = _inside(root, str(folder)) if configured else None
    target = folder if rel is None else where / rel
    if rel is not None and wanted:
        if not _git(where, layout, "ls-files", "-z", "--", f":(literal){rel}").stdout:
            why = _copy_hooks(layout, folder, where, rel)
            if why:
                return [], why
        if not _runnable(_hook_file(target)):
            return [], "its pre-push file is not committed, while other files in that folder are"
    # The folder is given with `-c` only when the worktree's own Git would look elsewhere: Git commands that the hook runs
    # inherit it, in other repositories too.
    options = []
    if (configured or wanted) and not _same(_hook_path(where).parent, target):
        options = ["-c", f"core.hooksPath={target.as_posix()}"]
    if wanted:
        there = _hook_path(where, options)
        if not (_runnable(there) and _same(there, _hook_file(target))):
            return options, "Git in the temporary worktree would not find it"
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
    # A generated wrapper, such as Husky's, runs the script beside its folder and passes when there is none.
    if rel != "." and (source.parent / "pre-push").is_file() and not (where / rel).parent.joinpath("pre-push").is_file():
        return "the checkout has a pre-push script beside the generated hooks folder and the new commit has none"

    def status() -> bytes:
        return _git(where, layout, "status", "--porcelain", "--untracked-files=all", kill_tree=True).stdout   # May run filters.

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
        # A filter, such as Git LFS, may run here: the time limit ends it too, or its open pipes keep the sync waiting.
        _git(where, layout, "reset", "--quiet", "--hard", commit, timeout=CHECKOUT_TIMEOUT, kill_tree=True)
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
        # Its folder is gone: only its record goes. Twice, because a killed `worktree add` leaves it locked.
        _git(root, layout, "worktree", "remove", "--force", "--force", str(where), check=False)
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
