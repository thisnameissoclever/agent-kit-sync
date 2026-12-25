"""Decide whether a hook from [[project_hooks]] runs for the folders a session opened.

A sync records, with each such hook, the main checkouts of the repositories it names on this machine. The dispatcher asks
`applicable` before it runs anything: a session folder, or any workspace folder, must share a Git folder with one of those
checkouts, which is the matching scoped instruction sections use (`project_scope.match_session`). The check reads Git's own
files only and starts no process.

A hook that cannot be shown to apply does not run. A folder that cannot be read is written to the log once.
"""

from __future__ import annotations

import os
import time
from typing import List

from . import project_scope
from .startup_sections import session_roots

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


def _runs_in(hook: dict, roots: List[str], layout_root) -> bool:
    projects = _projects(hook)
    if not projects:
        return False
    unknown = []
    for root in roots:
        for match in project_scope.match_session(root, projects):
            if match.state == project_scope.MATCH:
                return True
            if match.state == project_scope.UNKNOWN:
                unknown.append(f"{root}: {match.detail}")
    for reason in unknown:
        log_once(layout_root, f"project hooks did not run, because a folder could not be read: {reason}")
    return False


def applicable(hooks: List[dict], layout_root, calling: str, raw: dict, payload: dict) -> List[dict]:
    """`hooks` without the project hooks that do not apply to this session."""
    try:
        roots = session_roots(calling, raw, payload)
        if not roots:
            cwd = payload.get("cwd") if isinstance(payload, dict) else None
            log_once(layout_root, f"project hooks did not run, because the session's folder could not be read: {cwd or 'none was given'}")
        return [hook for hook in hooks if not hook.get("project") or (bool(roots) and _runs_in(hook, roots, layout_root))]
    except Exception as error:  # noqa: BLE001 -- a failed check must cost only the project hooks, never every hook.
        log_once(layout_root, f"project hooks did not run, because the check failed: {type(error).__name__}: {error}")
        return [hook for hook in hooks if not hook.get("project")]


def report(hooks: List[dict]) -> List[str]:
    """One line per project hook saying where it runs, for `status` and `doctor`."""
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
    return lines
