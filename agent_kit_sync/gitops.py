"""Git commands with time limits and without prompts nobody could answer."""

from __future__ import annotations
from . import processes

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# A time limit only catches a command that has stalled. Each is far above what a busy computer needs.
NETWORK_TIMEOUT = 900
LOCAL_TIMEOUT = 600


class GitError(Exception):
    def __init__(self, args: Sequence[str], code: int, output: str):
        self.code = code
        self.output = output
        super().__init__(f"git {' '.join(args)} failed ({code}): {output.strip()[:500]}")


class GitReadError(GitError):
    """Git could not read from the repository, such as a commit's name, a file, or a folder listing: it
    could not start, stopped with an error, printed output that cannot be parsed, or the repository is
    damaged. Unlike a path or revision the repository lacks, this says nothing about whether it is there,
    so a caller must never treat it as missing or deleted."""


class GitUnanswered(GitError):
    """Git gave no answer, because it ran past its time limit or is not installed. The output is
    agent-kit-sync's own text, so it holds nothing Git or a repository printed."""


class GitReadUnanswered(GitReadError, GitUnanswered):
    """A read Git gave no answer to."""


def retry_note(error: Exception) -> str:
    """What an alert adds after `error`: a command that ran past its time limit needs no repair, only another try."""
    return ". The next sync tries again." if isinstance(error, GitError) and error.code == -1 else ""


_REPO_OVERRIDE_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_LITERAL_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_REDIRECT_STDOUT",
    "GIT_REDIRECT_STDERR",
    "GIT_REDIRECT_STDIN",
    "GIT_REFERENCE_BACKEND",
)


def _env_norm(name: str) -> str:
    return name.upper() if os.name == "nt" else name


def _strip_vars(env: Dict[str, str], names: Sequence[str], prefixes: Tuple[str, ...] = ()) -> None:
    """Remove matching environment variables, ignoring case on Windows."""
    targets = {_env_norm(name) for name in names}
    norm_prefixes = tuple(_env_norm(prefix) for prefix in prefixes)
    for key in list(env):
        candidate = _env_norm(key)
        if candidate in targets or (norm_prefixes and candidate.startswith(norm_prefixes)):
            del env[key]


def git_env(extra: Optional[Dict[str, str]] = None, *, strip_config: bool = False) -> Dict[str, str]:
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "LC_ALL": "C",
    })
    _strip_vars(env, _REPO_OVERRIDE_VARS)
    if strip_config:
        _strip_vars(env, ("GIT_CONFIG",), ("GIT_CONFIG_",))
    if extra:
        env.update(extra)
    return env


def messages(result: subprocess.CompletedProcess) -> str:
    """Everything a Git command printed, for an error message: its stderr, then its stdout."""
    return ((result.stderr or b"") + (result.stdout or b"")).decode("utf-8", "replace")


def _launch(repo: Optional[Path], args: Sequence[str], cmd: List[str], timeout: int, **options) -> subprocess.CompletedProcess:
    try:
        return processes.run(cmd, timeout=timeout, **options)
    except subprocess.TimeoutExpired:
        where = "" if repo is None else f" in {repo}"
        raise GitUnanswered(args, -1, f"timed out after {timeout} seconds{where}") from None
    except FileNotFoundError:
        raise GitUnanswered(args, -2, "git is not installed") from None


def run(repo: Optional[Path], *args: str, timeout: int = LOCAL_TIMEOUT, check: bool = True, input_bytes: Optional[bytes] = None, env: Optional[Dict[str, str]] = None, strip_config: bool = False, plain: bool = False, kill_tree: bool = False) -> subprocess.CompletedProcess:
    """Run Git. The result's stdout holds only Git's answer; warnings, progress, and trace lines go to
    its stderr, so they never become part of a name, a listing, or a file's contents."""
    cmd = ["git"]
    if repo is not None:
        cmd += ["-C", str(repo)]
    if not plain:   # `plain` leaves Git as configured, for a command whose hooks are the user's own.
        cmd += ["-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-c", "core.quotepath=false", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
    cmd += args
    run_env = git_env(env, strip_config=strip_config)
    command = next((arg for number, arg in enumerate(args) if arg != "-c" and (number == 0 or args[number - 1] != "-c")), "")
    network = command in ("fetch", "push", "clone", "ls-remote", "pull")
    if network and not any(_env_norm(key) == "GIT_SSH_COMMAND" for key in run_env):
        configured = None
        if repo is not None:
            lookup = ["config", "--get", "core.sshCommand"]
            found = _launch(repo, lookup, ["git", "-C", str(repo), *lookup], LOCAL_TIMEOUT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=run_env)
            configured = found.stdout.decode().strip() or None
        run_env["GIT_SSH_COMMAND"] = (configured or "ssh") + " -o BatchMode=yes"
    result = _launch(repo, args, cmd, timeout, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=run_env, stdin=None if input_bytes is not None else subprocess.DEVNULL,
                     **({"kill_tree": True} if network or plain or kill_tree else {}))
    if check and result.returncode != 0:
        raise GitError(args, result.returncode, messages(result))
    return result


def out(repo: Optional[Path], *args: str, timeout: int = LOCAL_TIMEOUT) -> str:
    return run(repo, *args, timeout=timeout).stdout.decode("utf-8", "replace").strip()


def _revision(repo: Path, name: str) -> Optional[str]:
    """The object `name` stands for, or None when Git says there is no such revision.

    `git rev-parse --verify -q` exits 1 for a name the repository lacks, including HEAD before the
    first commit, and 128 for a failure, such as a folder or a config file it cannot use. Raises
    GitReadError for every exit other than 0 and 1, and when Git does not run.
    """
    args = ["rev-parse", "--verify", "-q", name]
    result = _read(repo, *args)
    if result.returncode == 0:
        return result.stdout.decode().strip()
    if result.returncode == 1:
        return None
    raise GitReadError(args, result.returncode, messages(result))


def head(repo: Path) -> Optional[str]:
    """The checked-out commit; None before the first commit. Raises GitReadError when Git cannot say,
    including when HEAD names no commit although the repository has had one, as after a crash left
    the branch file empty."""
    found = _revision(repo, "HEAD")
    if found is None:
        damage = _lost_head(repo)
        if damage:
            raise GitReadError(["rev-parse", "--verify", "-q", "HEAD"], 1, damage)
    return found


def _lost_head(repo: Path) -> Optional[str]:
    """What shows that a HEAD Git reads as absent is damaged; None for a repository before its first commit.

    Git exits 1 without a message both before the first commit and for a branch file it cannot read as
    a commit. Before the first commit, the branch HEAD names has neither a file nor a log. The HEAD file
    is read directly, because `git symbolic-ref` fails on such a branch too.
    """
    folder = repo / ".git" if (repo / ".git").is_dir() else repo
    try:
        text = (folder / "HEAD").read_bytes().decode("utf-8", "replace").strip()
    except OSError as error:
        return f"HEAD names no commit, and {folder / 'HEAD'} cannot be read: {error}"
    if not text.startswith("ref: "):
        return f"HEAD names no commit, and {folder / 'HEAD'} names no branch"
    name = text[len("ref: "):].strip()
    for evidence in (folder / name, folder / "logs" / name):
        if os.path.lexists(evidence):
            return f"HEAD names no commit, although {evidence} exists, so the branch {name} is damaged"
    return None


def rev(repo: Path, ref: str) -> Optional[str]:
    """The commit `ref` names; None when the repository has no such commit. Raises GitReadError when
    Git cannot say."""
    return _revision(repo, ref + "^{commit}")


def _read(repo: Path, *args: str, input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess:
    """Run a Git command that reads from the repository, raising GitReadError when Git does not run."""
    try:
        return run(repo, *args, check=False, input_bytes=input_bytes)
    except GitUnanswered as error:  # It timed out, or Git is not installed.
        raise GitReadUnanswered(list(args), error.code, error.output) from None
    except OSError as error:  # Git could not start, for example when Windows cannot commit memory for it.
        raise GitReadError(list(args), -3, f"git could not start: {error}") from None


def _absent(repo: Path, commit: str, path: str) -> bool:
    """True when Git, exiting normally, says that `commit` has no `path`, or that the repository has no `commit`.

    `git show` exits 128 both for a path the commit lacks and for a failure, and only its message,
    which a locale or a Git version can change, tells them apart. `git ls-tree` with the exact path
    exits 0 and lists nothing for a path the commit lacks, and lists the path when it is there, even
    when its contents cannot be read. It exits nonzero for a commit the repository lacks as well as
    for a failure; cat-file's batch protocol, which is not translated, then prints "<commit> missing"
    only for the first.
    """
    path = path.rstrip("/")  # With a trailing slash, ls-tree lists a folder's entries instead of the folder.
    listed = _read(repo, "ls-tree", "-z", "--full-tree", commit, "--", path)
    if listed.returncode == 0:
        wanted = path.encode("utf-8")
        return not any(record.split(b"\t", 1)[-1] == wanted for record in (listed.stdout or b"").split(b"\0"))
    if "\n" in commit:
        return False  # The batch protocol reads one name per line, so it cannot ask about this one.
    found = _read(repo, "cat-file", "--batch-check=%(objectname)", input_bytes=(commit + "\n").encode("utf-8"))
    return found.returncode == 0 and found.stdout == (commit + " missing\n").encode("utf-8")


def show(repo: Path, commit: str, path: str) -> Optional[bytes]:
    """The bytes of `path` at `commit`; None when the commit has no such path, or the repository has
    no such commit. Raises GitReadError when Git cannot read it."""
    name = f"{commit}:{path}"
    result = _read(repo, "show", name)
    if result.returncode == 0:
        return result.stdout
    if _absent(repo, commit, path):
        return None
    raise GitReadError(["show", name], result.returncode, messages(result))


def conflict_side(repo: Path, stage: int, path: str) -> bytes:
    """One side of a conflicted file during a merge: stage 2 is this machine's, stage 3 the other's.
    Both exist when both sides hold the file, so any failure raises GitReadError."""
    name = f":{stage}:{path}"
    result = _read(repo, "show", name)
    if result.returncode != 0:
        raise GitReadError(["show", name], result.returncode, messages(result))
    return result.stdout


def ls_tree(repo: Path, commit: str, path: str) -> List[tuple]:
    """Return (mode, relative path) for every file under `path` at `commit`.

    An empty list when the commit has no such folder. Raises GitReadError when Git cannot list it,
    including for a commit the repository lacks, or prints a listing that cannot be parsed.
    """
    args = ["ls-tree", "-r", "-z", "--full-tree", commit, "--", path.rstrip("/") + "/"]
    result = _read(repo, *args)
    output = result.stdout or b""
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    entries = []
    prefix = path.rstrip("/") + "/"
    try:
        for record in output.split(b"\0"):
            if not record:
                continue
            meta, name = record.split(b"\t", 1)
            mode = meta.split(b" ")[0].decode("ascii")
            rel = name.decode("utf-8")
            if rel.startswith(prefix):
                entries.append((mode, rel[len(prefix):]))
    except ValueError as error:  # Also a UnicodeDecodeError.
        raise GitReadError(args, 0, f"unreadable listing ({error}): {output[:200].decode('utf-8', 'replace')}") from None
    return entries


def status_entries(repo: Path) -> List[Tuple[str, str, str]]:
    """(two-letter code, path, path it was renamed from or "") for each entry of `git status`.

    With -z, Git follows a renamed or copied path with a record that holds only the earlier path. A
    rename also yields an entry for that earlier path, coded as deleted on the side that shows the
    rename; a copy leaves the earlier file as it was. Raises GitReadError when Git cannot say.
    """
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    records = iter(record for record in result.stdout.decode("utf-8", "replace").split("\0") if record)
    entries = []
    for record in records:
        code, path, earlier = record[:2], record[3:], ""
        if "R" in code or "C" in code:
            earlier = next(records, "")
        if "R" not in code:
            entries.append((code, path, ""))
            continue
        entries.append((code, path, earlier))
        entries.append(("D " if code[0] == "R" else " D", earlier, ""))
    return entries


def commit_all(repo: Path, message: str, identity: Dict[str, str], paths: Optional[List[str]] = None,
               staged: bool = False) -> Optional[str]:
    """Stage `paths` (or everything) and commit. Returns the commit, or None when nothing changed.

    `staged` says the index already holds a change to commit, such as a `git rm` done by hand, whose
    path `git add` would not find; without it, no `paths` means nothing to commit.
    """
    if paths is None:
        run(repo, "add", "-A")
    elif paths:
        run(repo, "add", "-A", "--", *paths)
    elif not staged:
        return None
    staged = run(repo, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        return None
    name = identity.get("name") or "agent-kit-sync"
    email = identity.get("email") or "agent-kit-sync@localhost"
    env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    run(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message, env=env)
    return head(repo)


def identity_env(identity: Dict[str, str]) -> Dict[str, str]:
    name = identity.get("name") or "agent-kit-sync"
    email = identity.get("email") or "agent-kit-sync@localhost"
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def has_remote(repo: Path, name: str = "origin") -> bool:
    """Whether the checkout has the remote; False for a folder that is not a checkout. Raises
    GitReadError when Git cannot list the remotes."""
    if not (repo / ".git").exists():
        return False
    result = _read(repo, "remote")  # Exits 0 whether or not there is any remote.
    if result.returncode != 0:
        raise GitReadError(["remote"], result.returncode, messages(result))
    return name in result.stdout.decode("utf-8", "replace").splitlines()


def remote_url(repo: Path, name: str = "origin") -> str:
    """The URL of a remote the repository has. Raises GitReadError when Git cannot say."""
    args = ["remote", "get-url", name]
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    return result.stdout.decode("utf-8", "replace").strip()


def fetch(repo: Path, remote: str = "origin") -> None:
    run(repo, "fetch", "--quiet", "--prune", remote, timeout=NETWORK_TIMEOUT)


def branch(repo: Path) -> str:
    """The checkout's current branch, or main when HEAD is detached. Raises GitReadError when Git cannot say."""
    args = ["symbolic-ref", "--quiet", "--short", "HEAD"]
    result = _read(repo, *args)
    if result.returncode == 0:
        return result.stdout.decode("utf-8", "replace").strip()
    if result.returncode == 1:  # HEAD is not a symbolic ref.
        return "main"
    raise GitReadError(args, result.returncode, messages(result))


def upstream(repo: Path) -> str:
    """The remote-tracking ref for the current branch, such as origin/main. Raises GitReadError when Git cannot say."""
    name = branch(repo)
    # `git rev-parse @{upstream}` exits 128 both without an upstream and for a failure; for-each-ref exits 0
    # without one.
    args = ["for-each-ref", "--format=%(refname)%00%(upstream:short)", f"refs/heads/{name}"]
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        ref, _, found = line.partition("\0")
        if ref == f"refs/heads/{name}" and found and rev(repo, found) is not None:
            return found
    return f"origin/{name}"


def push(repo: Path, branch: str = "main", remote: str = "origin") -> bool:
    """Push the local branch to the remote's branch of the same name. HEAD is never pushed, so a HEAD
    that a rebase or checkout has moved since the caller looked cannot send a detached commit."""
    ref = f"refs/heads/{branch}"
    result = run(repo, "push", "--quiet", remote, f"{ref}:{ref}", timeout=NETWORK_TIMEOUT, check=False)
    if result.returncode == 0:
        return True
    text = messages(result)  # Git writes why it refused a push to stderr.
    if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
        return False
    raise GitError(["push"], result.returncode, text)


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    """Whether `older` is `newer` or one of its ancestors. Raises GitReadError when Git cannot say."""
    args = ["merge-base", "--is-ancestor", older, newer]
    result = _read(repo, *args)
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise GitReadError(args, result.returncode, messages(result))


def merge_base(repo: Path, first: str, second: str) -> Optional[str]:
    """A best common ancestor of two commits; None when they share none. Raises GitReadError when Git cannot say."""
    args = ["merge-base", first, second]
    result = _read(repo, *args)
    if result.returncode == 0:
        return result.stdout.decode().strip()
    if result.returncode == 1:
        return None
    raise GitReadError(args, result.returncode, messages(result))


def changes(repo: Path, old: str, new: str) -> Dict[str, str]:
    """Each path that differs between two commits, with Git's status letter; a rename is listed as a
    deletion and an addition. Raises GitReadError when Git cannot say."""
    args = ["diff", "--no-renames", "--name-status", "-z", old, new, "--"]
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    fields = result.stdout.decode("utf-8", "replace").split("\0")
    return {path: status for status, path in zip(fields[::2], fields[1::2])}


LOCAL_REFS = "refs/agent-kit-sync/own/"


def commit_with_files(repo: Path, base: str, files: Dict[str, Optional[tuple]], message: str, identity: Dict[str, str]) -> str:
    """A commit whose tree is `base`'s with `files` replaced, referenced under LOCAL_REFS.

    `files` maps a path in the repository to (bytes, mode), or to None to leave the file out. The
    commit's parent is `base`. It uses a separate index, so the checkout's branch, index, and working
    tree stay as they are, and it is never pushed: pushes send only the branch.
    """
    import tempfile
    with tempfile.TemporaryDirectory(prefix="aks-index-") as tmp:
        env = dict(identity_env(identity), GIT_INDEX_FILE=str(Path(tmp) / "index"))
        run(repo, "read-tree", base, env=env)
        for path, entry in sorted(files.items()):
            if entry is None:
                run(repo, "update-index", "--force-remove", "--", path, env=env)
                continue
            data, mode = entry
            blob = run(repo, "hash-object", "-w", "--stdin", "--path", path, input_bytes=data).stdout.decode().strip()
            run(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        tree = run(repo, "write-tree", env=env).stdout.decode().strip()
        commit = run(repo, "commit-tree", tree, "-p", base, "-m", message, env=env).stdout.decode().strip()
    run(repo, "update-ref", LOCAL_REFS + commit, commit)
    return commit


def prune_local_refs(repo: Path, keep) -> None:
    """Delete each ref under LOCAL_REFS whose commit is not in `keep`."""
    listed = run(repo, "for-each-ref", "--format=%(refname) %(objectname)", LOCAL_REFS, check=False)
    if listed.returncode != 0:
        return
    for line in listed.stdout.decode("utf-8", "replace").splitlines():
        name, _, commit = line.strip().partition(" ")
        if name and commit not in keep:
            run(repo, "update-ref", "-d", name, check=False)


def unfinished(repo: Path) -> Optional[str]:
    """What is unfinished in the checkout: "merge", "rebase", "am", "cherry-pick", or "revert" while that
    operation has been started and neither finished nor canceled, whether or not it stopped on a conflict;
    "conflicts" while a file is unmerged with no such operation in progress, as after a conflicted
    `git stash pop`; "detached" while no branch is checked out, as during `git bisect` or after a
    checkout of a commit; None otherwise, including for a folder that is not a checkout. Raises
    GitReadError when that cannot be read.
    """
    folder = _git_folder(repo)
    if folder is None:
        return None
    # Before MERGE_HEAD and CHERRY_PICK_HEAD, which a rebase stopped on a merge or on a commit left
    # empty has too, and only the rebase's own commands end the rebase.
    if _present(folder / "rebase-merge"):
        return "rebase"
    if _present(folder / "rebase-apply"):
        return "am" if _present(folder / "rebase-apply" / "applying") else "rebase"
    if _present(folder / "MERGE_HEAD"):
        return "merge"
    for name, kind in (("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")):
        # A repository that keeps its references in tables has no file for these.
        if _present(folder / name) or (_present(folder / "reftable") and _revision(repo, name) is not None):
            return kind
    # A series of picks or reverts whose stopped commit was committed by hand leaves only its list.
    todo = folder / "sequencer" / "todo"
    if _present(todo):
        try:
            words = todo.read_bytes().split(None, 1)
        except OSError as error:
            raise GitReadError(["status"], -3, f"{todo} cannot be read: {error}") from None
        return "revert" if words[:1] == [b"revert"] else "cherry-pick"
    args = ["ls-files", "--unmerged", "-z"]
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    if result.stdout:
        return "conflicts"
    # Asked of Git: in a repository that keeps its references in tables, the HEAD file does not say.
    args = ["symbolic-ref", "--quiet", "HEAD"]
    result = _read(repo, *args)
    if result.returncode in (0, 1):
        return "detached" if result.returncode == 1 else None
    raise GitReadError(args, result.returncode, messages(result))


def _detached_advice(repo: Path) -> str:
    """What a person is told about a detached HEAD, with commands that keep every commit made there.
    Raises GitReadError when Git cannot say which branches hold the commit checked out."""
    def lines(*args: str) -> List[str]:
        result = _read(repo, *args)
        if result.returncode != 0:
            raise GitReadError(list(args), result.returncode, messages(result))
        return result.stdout.decode("utf-8", "replace").splitlines()

    holding = lines("for-each-ref", "--contains", "HEAD", "--format=%(refname:short)", "refs/heads")
    synced = [name for name, _, upstream in (line.partition("\0") for line in lines("for-each-ref", "--format=%(refname:short)%00%(upstream:short)", "refs/heads")) if upstream]
    folder = _git_folder(repo)
    bisecting = folder is not None and _present(folder / "BISECT_LOG")
    if bisecting:
        leave, which = "git bisect reset", ", which returns to the branch the bisect started from"
    elif len(synced) == 1:
        leave, which = f"git checkout {synced[0]}", ""
    else:
        leave, which = "git checkout BRANCH", ", where BRANCH is the branch agent-kit-sync should sync (git branch lists them)"
    text = (f"The config repo checkout, {repo}, has a detached HEAD: no branch is checked out"
            + (", because a git bisect is in progress. " if bisecting else ", as after git checkout of a commit or tag, or git rebase --quit. "))
    if holding:
        text += (f"The commit checked out is on a branch ({', '.join(holding)}), so leaving it loses no commit. In that folder, run {leave}{which}. "
                 "If you commit there first, run git branch kept-commits before that and git merge kept-commits after it, or the commit is left on no branch.")
    else:
        text += (f"The commit checked out is on no branch, so keep it first. In that folder, run git branch kept-commits (with another name if that one is taken), "
                 f"then {leave}{which}, then git merge kept-commits to bring the commits onto that branch.")
    return (text + " Git refuses to leave over uncommitted changes it would overwrite; commit the ones to keep before the first command. "
            "If you did not leave the checkout this way, do this only if nobody is still working there.")


def _git_folder(repo: Path) -> Optional[Path]:
    """The checkout's Git folder; None when `repo` is not a checkout. Raises GitReadError."""
    marker = repo / ".git"
    if not _present(marker):
        return None
    if marker.is_dir():
        return marker
    args = ["rev-parse", "--absolute-git-dir"]  # A .git file points to the folder.
    result = _read(repo, *args)
    if result.returncode != 0:
        raise GitReadError(args, result.returncode, messages(result))
    return Path(result.stdout.decode("utf-8", "replace").strip())


def _present(path: Path) -> bool:
    """Whether anything is at `path`. Raises GitReadError when that cannot be told, where
    Path.exists may answer False."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        raise GitReadError(["status"], -3, f"{path} cannot be looked at: {error}") from None
    return True


# state: (what it is called, how to finish it, how to cancel it, what canceling does)
_OPERATIONS = {
    "merge": ("A merge", "git commit, once each conflicted file is resolved and staged with git add",
              "git merge --abort", "canceling discards the conflict resolutions made so far"),
    "cherry-pick": ("A cherry-pick", "git cherry-pick --continue, once each conflicted file is resolved and staged with git add, "
                    "or with git cherry-pick --skip to leave out the commit it stopped on, as when Git says nothing is left to commit",
                    "git cherry-pick --abort", "canceling discards conflict resolutions not yet committed and can remove commits it already made"),
    "revert": ("A revert", "git revert --continue, once each conflicted file is resolved and staged with git add, "
               "or with git revert --skip to leave out the commit it stopped on, as when Git says nothing is left to commit",
               "git revert --abort", "canceling discards conflict resolutions not yet committed and can remove commits it already made"),
    "rebase": ("A rebase", "git rebase --continue, once each conflicted file is resolved and staged with git add, "
               "or with git rebase --skip to leave out the commit it stopped on",
               "git rebase --abort", "canceling puts the branch back as it was before the rebase, without the resolutions and commits made during it"),
    "am": ("A git am run", "git am --continue, once the patch it stopped on is applied and its files are staged with git add, "
           "or with git am --skip to leave that patch out",
           "git am --abort", "canceling discards the work on that patch and can remove commits it already made"),
}


def unfinished_advice(repo: Path, state: str) -> str:
    """What a person is told while the config repo checkout is in a state `unfinished` names. Raises
    GitReadError when the advice depends on something Git cannot say."""
    if state == "detached":
        return _detached_advice(repo)
    if state == "conflicts":
        return (f"The config repo checkout, {repo}, has conflicted files, which git status lists as unmerged, with no merge, "
                "cherry-pick, revert, rebase, or am in progress, as git stash pop, git cherry-pick --no-commit, git merge --squash, "
                "or git rebase --quit can leave it. In that folder, resolve each one and stage it with git add or git rm. No Git "
                "command cancels this state. git reset --merge puts the conflicted files and every staged change back to the last "
                "commit. Run it only if nobody needs those changes or they are saved elsewhere, whether or not you made them; a "
                "conflicted git stash pop keeps its stash in git stash list.")
    name, finish, cancel, cost = _OPERATIONS[state]
    return (f"{name} in the config repo checkout, {repo}, is unfinished. In that folder, finish it with {finish}. Or cancel it "
            f"with {cancel}. If you did not start it, cancel it only if nobody needs the work done in it: {cost}.")


UNMERGED = ("UU", "AA", "DD", "AU", "UA", "DU", "UD")   # Git's two-letter status of a conflicted path


def unmerged(repo: Path) -> Dict[str, str]:
    """Paths left conflicted by a merge, with Git's two-letter status such as UU, AA, DU, or UD."""
    entries = {}
    for code, path, _earlier in status_entries(repo):
        if code in UNMERGED:
            entries[path] = code
    return entries


def merge_file(current: bytes, base: bytes, other: bytes) -> Optional[bytes]:
    """Three-way merge of one file's bytes. Returns None on conflict."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="aks-merge-") as tmp:
        paths = []
        for name, data in (("current", current), ("base", base), ("other", other)):
            path = Path(tmp) / name
            path.write_bytes(data)
            paths.append(str(path))
        result = run(None, "merge-file", "-p", "-q", *paths, check=False)
        if result.returncode != 0:
            return None
        return result.stdout
