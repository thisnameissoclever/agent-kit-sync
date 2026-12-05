"""Git commands with time limits and without prompts nobody could answer."""

from __future__ import annotations
from . import processes

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence

NETWORK_TIMEOUT = 60
LOCAL_TIMEOUT = 30


class GitError(Exception):
    def __init__(self, args: Sequence[str], code: int, output: str):
        self.code = code
        self.output = output
        super().__init__(f"git {' '.join(args)} failed ({code}): {output.strip()[:500]}")


class GitReadError(GitError):
    """Git could not read a commit's name, a file, or a folder listing: it could not start, stopped with
    an error, or printed output that cannot be parsed. Unlike a path or revision the repository lacks,
    this says nothing about whether it is there, so a caller must never treat it as missing or deleted."""


def git_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "LC_ALL": "C",
    })
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    env.pop("GIT_INDEX_FILE", None)
    if extra:
        env.update(extra)
    return env


def run(repo: Optional[Path], *args: str, timeout: int = LOCAL_TIMEOUT, check: bool = True, input_bytes: Optional[bytes] = None, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    cmd = ["git"]
    if repo is not None:
        cmd += ["-C", str(repo)]
    cmd += ["-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-c", "core.quotepath=false", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args]
    if args and args[0] in ("fetch", "push", "clone", "ls-remote", "pull") and "GIT_SSH_COMMAND" not in os.environ and "GIT_SSH_COMMAND" not in (env or {}):
        configured = None
        if repo is not None:
            found = processes.run(["git", "-C", str(repo), "config", "--get", "core.sshCommand"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=LOCAL_TIMEOUT)
            configured = found.stdout.decode().strip() or None
        env = dict(env or {})
        env["GIT_SSH_COMMAND"] = (configured or "ssh") + " -o BatchMode=yes"
    try:
        result = processes.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if input_bytes is None else subprocess.PIPE, timeout=timeout, env=git_env(env), stdin=None if input_bytes is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise GitError(args, -1, f"timed out after {timeout} seconds") from None
    except FileNotFoundError:
        raise GitError(args, -2, "git is not installed") from None
    if check and result.returncode != 0:
        raise GitError(args, result.returncode, (result.stdout or b"").decode("utf-8", "replace") + (result.stderr or b"").decode("utf-8", "replace"))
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
    raise GitReadError(args, result.returncode, (result.stdout or b"").decode("utf-8", "replace"))


def head(repo: Path) -> Optional[str]:
    """The checked-out commit; None before the first commit. Raises GitReadError when Git cannot say."""
    return _revision(repo, "HEAD")


def rev(repo: Path, ref: str) -> Optional[str]:
    """The commit `ref` names; None when the repository has no such commit. Raises GitReadError when
    Git cannot say."""
    return _revision(repo, ref + "^{commit}")


def _read(repo: Path, *args: str, input_bytes: Optional[bytes] = None) -> subprocess.CompletedProcess:
    """Run a Git command that reads from the repository, raising GitReadError when Git does not run."""
    try:
        return run(repo, *args, check=False, input_bytes=input_bytes)
    except GitError as error:  # It timed out, or Git is not installed.
        raise GitReadError(list(args), error.code, error.output) from None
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
    raise GitReadError(["show", name], result.returncode, (result.stdout or b"").decode("utf-8", "replace"))


def conflict_side(repo: Path, stage: int, path: str) -> bytes:
    """One side of a conflicted file during a merge: stage 2 is this machine's, stage 3 the other's.
    Both exist when both sides hold the file, so any failure raises GitReadError."""
    name = f":{stage}:{path}"
    result = _read(repo, "show", name)
    if result.returncode != 0:
        raise GitReadError(["show", name], result.returncode, (result.stdout or b"").decode("utf-8", "replace"))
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
        raise GitReadError(args, result.returncode, output.decode("utf-8", "replace"))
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


def status_porcelain(repo: Path) -> List[str]:
    text = run(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.decode("utf-8", "replace")
    return [entry for entry in text.split("\0") if entry]


def commit_all(repo: Path, message: str, identity: Dict[str, str], paths: Optional[List[str]] = None) -> Optional[str]:
    """Stage `paths` (or everything) and commit. Returns the commit, or None when nothing changed."""
    if paths is None:
        run(repo, "add", "-A")
    else:
        if not paths:
            return None
        run(repo, "add", "-A", "--", *paths)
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
    return run(repo, "remote", "get-url", name, check=False).returncode == 0


def fetch(repo: Path, remote: str = "origin") -> None:
    run(repo, "fetch", "--quiet", "--prune", remote, timeout=NETWORK_TIMEOUT)


def branch(repo: Path) -> str:
    """The checkout's current branch, or main when it has none yet."""
    result = run(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    name = result.stdout.decode().strip()
    return name or "main"


def upstream(repo: Path) -> str:
    """The remote-tracking ref for the current branch, such as origin/main."""
    name = branch(repo)
    result = run(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", check=False)
    found = result.stdout.decode().strip()
    return found if result.returncode == 0 and found else f"origin/{name}"


def push(repo: Path, branch: str = "main", remote: str = "origin") -> bool:
    result = run(repo, "push", "--quiet", remote, f"HEAD:refs/heads/{branch}", timeout=NETWORK_TIMEOUT, check=False)
    if result.returncode == 0:
        return True
    text = (result.stdout or b"").decode("utf-8", "replace")
    if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
        return False
    raise GitError(["push"], result.returncode, text)


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return run(repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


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


def merge_unfinished(repo: Path) -> bool:
    """True while a merge in the checkout has been started and neither committed nor aborted."""
    return (repo / ".git" / "MERGE_HEAD").exists()


UNMERGED = ("UU", "AA", "DD", "AU", "UA", "DU", "UD")   # Git's two-letter status of a conflicted path


def unmerged(repo: Path) -> Dict[str, str]:
    """Paths left conflicted by a merge, with Git's two-letter status such as UU, AA, DU, or UD."""
    entries = {}
    for entry in status_porcelain(repo):
        code, path = entry[:2], entry[3:]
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
