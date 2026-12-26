"""Decide whether a hook from [[project_hooks]] runs for the folders a session opened.

A sync records, with each such hook, the main checkouts of the repositories it names on this machine. The dispatcher asks
`applicable` before it runs anything: a session folder, or any workspace folder, must share a Git folder with one of those
checkouts, which is the matching scoped instruction sections use (`project_scope.match_session`). The check reads Git's own
files only and starts no process.

A folder that is missing, cannot be read, or was not given leaves the answer unknown. A hook with `on_failure = "closed"`
runs then, because it guards something; any other hook does not run, and the log says so once.
"""

from __future__ import annotations

import os
import time
from typing import List, Tuple

from . import project_scope

LOG_NAME = "project-hooks.log"
LOG_LIMIT = 64 * 1024


def log_once(layout_root, message: str) -> None:
    """Add `message` to the log unless it already holds it. A failure to write is ignored."""
    folder = os.path.join(str(layout_root), "logs")
    path = os.path.join(folder, LOG_NAME)
    message = message.replace("\r", " ").replace("\n", " ")
    try:
        os.makedirs(folder, exist_ok=True)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except FileNotFoundError:
            text = ""
        if "\t" + message + "\n" in text:
            return
        mode = "w" if len(text) > LOG_LIMIT else "a"
        with open(path, mode, encoding="utf-8", errors="replace") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%S") + "\t" + message + "\n")
    except OSError:
        pass


def _projects(hook: dict) -> List[project_scope.Project]:
    found = hook.get("checkouts")
    return [project_scope.Project(str(entry.get("name")), entry["root"], entry["common_dir"]) for entry in (found if isinstance(found, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("root"), str) and isinstance(entry.get("common_dir"), str)]


def _folders(calling: str, raw: dict, payload: dict) -> List[str]:
    """Every folder the session is said to work in, whether or not it exists: the working folder, Cursor's and
    Antigravity's workspace folders, and Claude Code's project folder."""
    from .cursor import native_root
    found = [payload.get("cwd") if isinstance(payload, dict) else None]
    key = {"cursor": "workspace_roots", "antigravity": "workspacePaths"}.get(calling)
    roots = raw.get(key) if key and isinstance(raw, dict) else None
    found += [native_root(root) for root in (roots if isinstance(roots, list) else []) if isinstance(root, str)]
    if calling == "claude":
        found.append(os.environ.get("CLAUDE_PROJECT_DIR"))
    return list(dict.fromkeys(folder for folder in found if isinstance(folder, str) and folder))


def _match(projects: List[project_scope.Project], folders: List[str]) -> Tuple[bool, str]:
    """(whether a folder belongs to one of `projects`, why that cannot be told when it does not)."""
    unknown = "" if folders else "the session's folder was not given"
    for folder in folders:
        if not os.path.isdir(folder):
            unknown = f"{folder} is missing or cannot be read"
            continue
        lookup = project_scope.identify(folder)
        if lookup.state == project_scope.UNKNOWN:
            unknown = f"{folder}: {lookup.detail}"
            continue
        for match in project_scope.match_session(folder, projects):
            if match.state == project_scope.MATCH:
                return True, ""
            if match.state == project_scope.UNKNOWN:
                unknown = f"{folder}: {match.detail}"
    return False, unknown


def applicable(hooks: List[dict], layout_root, calling: str, raw: dict, payload: dict) -> List[dict]:
    """`hooks` without the project hooks that do not apply to this session."""
    kept, skipped = [], {}
    try:
        folders = _folders(calling, raw, payload)
        for hook in hooks:
            if not hook.get("project"):
                kept.append(hook)
                continue
            projects = _projects(hook)
            if not projects:
                continue   # No checkout on this machine to guard.
            matched, unknown = _match(projects, folders)
            if matched or (unknown and hook.get("on_failure") == "closed"):
                kept.append(hook)
            elif unknown:
                skipped.setdefault(unknown, []).append(f"{hook.get('module')}/{hook.get('name')}")
    except Exception as error:  # noqa: BLE001 -- a failed check must cost only the open project hooks, never every hook.
        log_once(layout_root, f"the project hook check failed, so only hooks that fail closed ran: {type(error).__name__}: {error}")
        return [hook for hook in hooks if not hook.get("project") or hook.get("on_failure") == "closed"]
    for reason, names in skipped.items():
        log_once(layout_root, f"skipped {', '.join(names)}, because the session's folder is unknown: {reason}")
    return kept


def _recent(layout_root, count: int = 5) -> List[str]:
    try:
        with open(os.path.join(str(layout_root), "logs", LOG_NAME), encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    shown = [f"Project hooks, {line.replace(chr(9), ': ')}" for line in lines[-count:]]
    if len(lines) > count:
        shown.append(f"{len(lines) - count} earlier project hook message(s) are in logs/{LOG_NAME}.")
    return shown


def report(hooks: List[dict], layout_root=None, modules=(), overrides=None) -> List[str]:
    """What `status` and `doctor` say about project hooks: where each runs, which a pin leaves unregistered, and the
    last times one was skipped because a session's folder was unknown."""
    lines = []
    for hook in hooks:
        if not hook.get("project"):
            continue
        name = f"{hook.get('module')}/{hook.get('name')}"
        places = [f"{project.name} ({project.root} and its linked worktrees)" for project in _projects(hook)]
        if places:
            lines.append(f"Project hook {name} runs only for sessions in: {'; '.join(places)}")
        else:
            lines.append(f"Project hook {name} runs nowhere on this machine, because no main checkout of {', '.join(hook.get('repositories') or [])} is in the projects folder.")
    registered = {f"{hook.get('module')}/{hook.get('name')}" for hook in hooks}
    for module in modules:
        for item in module.items:
            if item.kind == "hook" and item.project and item.key not in registered and (overrides or {}).get(item.key, {}).get("kind") == "pin":
                lines.append(f"Project hook {item.key} is not registered on this machine, because it is pinned to a version that does not run it for these repositories.")
    if layout_root is not None and any(hook.get("project") for hook in hooks):
        lines += _recent(layout_root)
    return lines
