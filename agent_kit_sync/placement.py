"""Put a repository's project skills and subagents into a new linked worktree when Git creates it.

Claude Code lists a project subagent only when its file exists before the app starts, so a sync that runs later is too
late for a new worktree. For each main checkout that has project items, a sync writes a `post-checkout` hook into that
repository's own Git configuration (Git 2.54 and later reads `hook.<name>.command`). The hook runs
`place-project-items`, which copies bytes a sync already installed for that repository. It renders nothing, contacts
nothing, leaves Git's index and the sync's index alone, never replaces a file, and always exits 0.

Each file the command creates is noted under `state/placed`, and the next sync takes the note into its index.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import threading
import time
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple

from . import gitops, project_scope, project_skills
from .fsutil import ChangedUnderneath, atomic_write, read_or_none, sha256
from .paths import Layout, os_name
from .state import Index, hook_work_blocked

COMMAND_NAME = "place-project-items"
COMMAND_KEY = "hook.agent-kit-sync.command"
EVENT_KEY = "hook.agent-kit-sync.event"
EVENT = "post-checkout"
FIRST_GIT = (2, 54)
TIME_LIMIT = 900   # Seconds before the command gives up, so a stalled run never holds `git worktree add` for good.


def hook_command(layout: Layout, python: Optional[str]) -> str:
    """The shell text Git runs, in the `sh` that comes with it. Git appends the hook's arguments.

    Only a new checkout, whose first argument is all zeros, starts Python. The function prints nothing and succeeds even
    when Python or the launcher is missing.
    """
    parts = [python or sys.executable, "-I", "-S", str(layout.launcher), COMMAND_NAME]
    if os_name() == "windows":
        parts = [part.replace("\\", "/") for part in parts]   # Git runs hooks in its own sh, where a backslash escapes.
    run = " ".join(shlex.quote(part) for part in parts) + ' "$@" >/dev/null 2>&1 || :'
    return 'f() { case "$1" in \'\'|*[!0]*) return 0;; esac; ' + run + "; }; f"


def git_places() -> Tuple[bool, str]:
    """Whether this machine's Git runs hooks defined in configuration, and a sentence that says so."""
    try:
        text = gitops.out(None, "--version")
    except gitops.GitError:
        text = ""
    found = re.search(r"(\d+)\.(\d+)", text)
    if found is None:
        return False, "agent-kit-sync could not read Git's version, so a new worktree may get its project items only at the next sync."
    version = "%s.%s" % found.groups()
    if (int(found.group(1)), int(found.group(2))) >= FIRST_GIT:
        return True, f"Git {version} places project items when a worktree is created."
    return False, f"Git {version} is older than 2.54 and ignores the checkout hook, so the next sync fills a new worktree."


# ------------------------------------------------------------------------------------ the hook settings

def _values(root: Path, key: str) -> List[str]:
    args = ("config", "--local", "--null", "--get-all", key)
    result = gitops.run(root, *args, check=False, strip_config=True)
    if result.returncode == 1:
        return []
    if result.returncode:
        raise gitops.GitError(args, result.returncode, gitops.messages(result))
    return result.stdout.decode("utf-8", "replace").split("\0")[:-1]


def _config(root: Path, *args: str) -> None:
    gitops.run(root, "config", "--local", *args, strip_config=True)


def _placeable(engine, wanted: set, failed: set) -> dict:
    """For each main checkout, the files a new worktree gets: what is installed for items this machine still has.

    The main checkout's own copy is used where there is one. A worktree's copy stands in when the main checkout's
    destination was refused, as when the main branch holds a file of its own there.
    """
    repositories: dict = {}
    entries = sorted(engine.index.copies.items(), key=lambda pair: pair[1].get("main_root", pair[1].get("project_root")) != pair[1].get("project_root"))
    for key, entry in entries:
        root = entry.get("project_root")
        if not root:
            continue
        if key not in wanted and entry["item_key"].split("/", 1)[0] not in failed and not engine.frozen(entry["item_key"]):
            continue
        rel = Path(entry["path"]).relative_to(root).as_posix()
        repositories.setdefault(entry.get("main_root", root), {}).setdefault(rel, {"key": key, "hash": entry["hash"], "executable": bool(entry.get("executable"))})
    return repositories


def _set_hook(engine, root: str, files: dict) -> None:
    command = hook_command(engine.layout, engine.machine.python)
    record = engine.index.project_hooks.get(root)
    folder = Path(root)
    commands, events = _values(folder, COMMAND_KEY), _values(folder, EVENT_KEY)
    ours = {command} | ({record["command"]} if record else set())
    if any(value not in ours for value in commands) or (events and (events != [EVENT] or not (commands or record))):
        engine.index.project_hooks.pop(root, None)
        engine.alerts.raise_(f"project-hook:{root}", f"agent-kit-sync did not set up the checkout hook in {root}, because its Git configuration already has a hook.agent-kit-sync value that agent-kit-sync did not write. A new worktree there gets its project items at the next sync. Remove that value to let agent-kit-sync write its own.", "agent-kit-sync status", root=str(root))
        return
    if commands != [command]:
        _config(folder, "--replace-all", COMMAND_KEY, command)
    if events != [EVENT]:
        _config(folder, "--replace-all", EVENT_KEY, EVENT)
    engine.index.project_hooks[root] = {"command": command, "files": files}
    engine.alerts.close(f"project-hook:{root}")


def _remove_hook(engine, root: str) -> None:
    record = engine.index.project_hooks[root]
    folder = Path(root)
    if not (folder / ".git").is_dir():
        record["files"] = {}   # The checkout is away. Keep the record, so the settings go when it is back.
        return
    commands, events = _values(folder, COMMAND_KEY), _values(folder, EVENT_KEY)
    if all(value == record["command"] for value in commands):
        if commands:
            _config(folder, "--unset-all", COMMAND_KEY)
        if events == [EVENT]:
            _config(folder, "--unset-all", EVENT_KEY)
    del engine.index.project_hooks[root]
    engine.alerts.close(f"project-hook:{root}")


def _each(engine, root: str, action, *args) -> None:
    try:
        action(engine, root, *args)
    except (gitops.GitError, OSError) as error:
        engine.alerts.raise_(f"project-hook:{root}", f"agent-kit-sync could not update the checkout hook in {root}: {error}{gitops.retry_note(error)}", "agent-kit-sync status", root=str(root))


def update_git_hooks(engine, wanted: set, failed: set) -> None:
    """Make each repository's hook settings match what this sync left installed. Asks Git about main checkouts only."""
    repositories = _placeable(engine, wanted, failed)
    before = json.dumps(engine.index.project_hooks, sort_keys=True)
    if engine.layout.launcher.is_file():   # The hook calls the launcher, so there is nothing to register without it.
        for root, files in repositories.items():
            _each(engine, root, _set_hook, files)
    for root in [root for root in engine.index.project_hooks if root not in repositories]:
        _each(engine, root, _remove_hook)
    for alert in engine.alerts.open():
        key = alert.get("key", "")
        root = key[len("project-hook:"):]
        if key.startswith("project-hook:") and root not in repositories and root not in engine.index.project_hooks:
            engine.alerts.close(key)   # The repository has no item left, so there is no hook to set up.
    if json.dumps(engine.index.project_hooks, sort_keys=True) != before:
        engine.index.save()


def remove_git_hooks(engine) -> None:
    """Remove every checkout hook this machine wrote, for uninstall."""
    for root in list(engine.index.project_hooks):
        _each(engine, root, _remove_hook)
    engine.index.save()


# ------------------------------------------------------------------------------------ notes of placed files

def _note_path(layout: Layout, path: Path) -> Path:
    return layout.state / "placed" / (sha256(os.fsencode(str(path))) + ".json")


def adopt_placed(engine) -> set:
    """Take the files the checkout hook created into the index, so this sync updates and removes them like its own.

    Returns the key of every copy such a note recorded.
    """
    folder = engine.layout.state / "placed"
    if not folder.is_dir():
        return set()
    adopted, recorded = [], set()
    for note in sorted(folder.glob("*.json")):
        try:
            data = json.loads(note.read_text(encoding="utf-8"))
            key, entry = data["key"], data["entry"]
            path, root = Path(entry["path"]), Path(entry["project_root"])
            current = read_or_none(path) if path.is_file() else None
            if current is not None and sha256(current) == entry["hash"]:
                known = engine.index.copies.get(key)
                if known is None or known["hash"] != entry["hash"]:
                    if project_skills.safe_path(root, path, engine._tracked):
                        engine.index.put_copy(key, entry, current)
                        adopted.append(key)
                        recorded.add(key)
                    elif engine._tracked.get(root) is None:
                        continue   # Git could not answer, so the note waits for the next sync.
                else:
                    recorded.add(key)
            elif not path.exists() and time.time() - note.stat().st_mtime < TIME_LIMIT:
                continue   # The command may still be writing the file.
        except (OSError, ValueError, KeyError, TypeError):
            pass
        note.unlink()
    if adopted:
        engine.index.save()
    return recorded


def left_behind(layout: Layout, index) -> List[str]:
    """The project files on record, or noted by the checkout hook, that are still in place or cannot be seen.

    Uninstall prints these after it has removed what it could. A file in a checkout that is away counts as in place.
    """
    entries = list(index.copies.values())
    for note in (layout.state / "placed").glob("*.json"):
        try:
            entries.append(json.loads(note.read_text(encoding="utf-8"))["entry"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return sorted({entry["path"] for entry in entries
                   if entry.get("project_root") and (os.path.lexists(entry["path"]) or not os.path.isdir(entry["project_root"]))})


# ------------------------------------------------------------------------------------ what status says

def report(index, modules) -> List[str]:
    """A line for each project item: the repositories it is installed for, and in how many linked worktrees."""
    installed: dict = {}
    for entry in index.copies.values():
        root = entry.get("project_root")
        if root:
            mains, trees = installed.setdefault(entry["item_key"], (set(), set()))
            main = entry.get("main_root", root)
            mains.add(main)
            if root != main:
                trees.add(root)
    named = {item.key: item for module in modules for item in module.items if item.project and item.kind in ("skill", "agent")}
    lines = []
    for key in sorted(set(named) | set(installed)):
        item = named.get(key)
        what = f"Project {'agent' if item.kind == 'agent' else 'skill'} {key}" if item else f"Project item {key}"
        if key not in installed:
            lines.append(f"{what}: not installed on this machine; it names {', '.join(item.data['repositories'])}")
            continue
        mains, trees = installed[key]
        lines.append(f"{what}: installed for {', '.join(sorted(mains))}; linked worktrees with a copy: {len(trees)}")
    if lines:
        lines.append(git_places()[1])
    return lines


# ------------------------------------------------------------------------------------ the command Git runs

def _log(layout: Layout, message: str) -> None:
    try:
        path = layout.logs / "place-project-items.log"
        old = (read_or_none(path) or b"")[-20000:]
        atomic_write(path, old + f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n".encode("utf-8", "backslashreplace"))
    except OSError:
        pass


def place(layout: Layout, args: List[str], folder: str) -> None:
    """Copy the installed project items of `folder`'s repository into it, when Git has just created it."""
    # Git passes the previous commit, which is all zeros for a new worktree or clone.
    if not args or not args[0] or args[0].strip("0") or hook_work_blocked(layout):
        return
    lookup = project_scope.identify(folder)
    if lookup.state != project_scope.FOUND or not lookup.checkout.linked:
        return
    checkout = lookup.checkout
    if checkout.root.name.startswith(project_skills.TEMPORARY_PREFIX):
        return
    index = Index(layout)
    main, record = None, None
    for root, found in index.project_hooks.items():
        candidate = project_scope.identify_at(root)
        if candidate.state == project_scope.FOUND and project_scope.same_path(candidate.checkout.common_dir, checkout.common_dir):
            main, record = root, found
            break
    if record is None:
        return
    tracked: dict = {}
    for rel, info in record["files"].items():
        dest = checkout.root / Path(*PurePosixPath(rel).parts)
        try:
            entry = index.copies.get(info["key"])
            data = index.rendered(info["key"])
            if os.path.lexists(dest):
                continue
            if entry is None or data is None or sha256(data) != info["hash"]:
                _log(layout, f"did not place {dest}: the installed bytes are not on record")
                continue
            if not project_skills.ensure_excluded(checkout.root, dest, tracked):
                reason = project_skills.failure(tracked, checkout.root, dest)
                why = f"Git could not check it: {reason}" if reason else "it is linked, tracked, or cannot be kept out of Git"
                _log(layout, f"did not place {dest}: {why}")
                continue
            prefix = f"project:{len(entry['project_root'])}:{entry['project_root']}|"
            if not info["key"].startswith(prefix):
                continue
            key = f"project:{len(str(checkout.root))}:{checkout.root}|" + info["key"][len(prefix):]
            note = {"key": key, "entry": dict(entry, path=str(dest), project_root=str(checkout.root), main_root=main, hash=info["hash"], sig=None)}
            atomic_write(_note_path(layout, dest), json.dumps(note).encode("utf-8"))
            atomic_write(dest, data, executable=info["executable"], expect=None)
        except (OSError, ValueError, KeyError, ChangedUnderneath, gitops.GitError) as error:
            _log(layout, f"could not place {dest}: {error}")


def run_hook(args: List[str], layout_from_env) -> int:
    """The entry point Git's hook calls. It returns 0 whatever happens, and stops itself after `TIME_LIMIT` seconds."""
    timer = threading.Timer(TIME_LIMIT, os._exit, (0,))
    timer.daemon = True
    timer.start()
    layout = None
    try:
        layout = layout_from_env()
        place(layout, args, os.getcwd())
    except BaseException as error:  # noqa: BLE001 -- a failure here must never fail the Git command that ran the hook.
        if layout is not None:
            _log(layout, f"stopped: {type(error).__name__}: {error}")
    finally:
        timer.cancel()
    return 0
