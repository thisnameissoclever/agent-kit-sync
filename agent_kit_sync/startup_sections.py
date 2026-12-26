"""Deliver the installed copies of scoped sections when a session or a child agent starts.

A sync writes the copies (see `plan.Planner._scoped_section`) and records each one in the index, with the repositories its section names and the hash of its text. At startup the dispatcher calls `selection_for` and then `render`, which answer one question: which copies apply to the folders this session opened? A copy applies when the session's nearest repository shares a Git folder with a main checkout the last sync accepted for one of the names the copy's section lists (`project_scope.match_session`). A workspace with several roots loads the union, each copy once.

The check reads files only: the index, Git's own files, and the copies. Nothing here starts a process or reads the network, because the dispatcher must start fast.

A copy is read only when it passes three checks, so stale or tampered text is never delivered:
- it sits under the profile of the app settings that registered the hook, and under the rendering app of the caller, inside the folder of installed copies;
- no part of its path below that folder is a link (`fsutil.inside_without_links`);
- its text hashes to the value the sync recorded, so an edit waits for the sync that rebuilds the copy.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from . import project_scope
from .fsutil import inside_without_links, sha256

# The events that deliver scoped text: a session starting, and a child agent starting.
EVENTS = ("session_start", "subagent_start")
# Added context longer than this is replaced by a list of the copies to read. Cursor's measured limit, in UTF-16 code
# units, is 10,000, and Claude Code also cuts hook output near 10,000 characters; Codex's own budget is not verified, so
# the same bound applies to every app.
INLINE_LIMIT = 10000
# Room kept for text the dispatcher adds around the context, such as an alert line or Cursor's note about its rule files.
MARGIN = 1000
FAILURE_FILE = "startup-error.txt"
HEADER = "Instructions agent-kit-sync installed for this project ({key}):"
POINTER = "agent-kit-sync has project instructions in these files. Read each in full before you act and follow it:"


@dataclass(frozen=True)
class Section:
    key: str        # module/section
    path: str       # the installed copy
    text: str       # the copy's text with the support files it imports expanded
    opaque: bool    # it imports a file the startup cannot expand, so the agent must read the copy


@dataclass
class Selection:
    sections: List[Section] = field(default_factory=list)


def profile_of(app: str) -> str:
    """The profile name for the app settings this process runs under, computed as sync computes it."""
    from .paths import default_app_home
    return project_scope.profile_id(app, default_app_home(app))


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _is_dir(path: str) -> bool:
    return os.path.isdir(path)


def session_roots(calling: str, raw: dict, payload: dict) -> List[str]:
    """The folders the session opened: its working folder and, for Cursor and Antigravity, every workspace root.

    `raw` is the app's own input and `payload` the input in Claude Code's format, whose `cwd` the translation already chose.
    """
    from .cursor import native_root
    found: List[str] = []
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    if isinstance(cwd, str) and cwd:
        found.append(cwd)
    key = {"cursor": "workspace_roots", "antigravity": "workspacePaths"}.get(calling)
    roots = raw.get(key) if key and isinstance(raw, dict) else None
    for root in roots if isinstance(roots, list) else []:
        if isinstance(root, str) and root:
            found.append(native_root(root))
    unique: List[str] = []
    for root in found:
        if root not in unique and _is_dir(root):
            unique.append(root)
    return unique


def _matched(index: dict, roots: Iterable[str]) -> set:
    """The names of the accepted repositories that at least one root belongs to."""
    recorded = (index.get("scope") or {}).get("projects")
    if not isinstance(recorded, dict):
        return set()
    projects = [project_scope.Project(name, entry["root"], entry["common_dir"]) for name, entry in recorded.items()
                if isinstance(entry, dict) and isinstance(entry.get("root"), str) and isinstance(entry.get("common_dir"), str)]
    matched = set()
    for root in roots:
        for match in project_scope.match_session(root, projects):
            if match.state == project_scope.MATCH:
                matched.add(match.name)
    return matched


def _read_copy(base: Path, entry: dict, profile: str, calling: str) -> Optional[bytes]:
    """The copy's bytes when it is where the sync put it for this profile and caller and its text is unchanged, else None."""
    try:
        parts = Path(os.path.abspath(entry["path"])).relative_to(Path(os.path.abspath(base))).parts
    except (KeyError, TypeError, ValueError):
        return None
    if len(parts) < 4 or parts[0] != profile or parts[1] != calling or not inside_without_links(base, entry["path"]):
        return None
    return _read_regular(entry["path"], entry.get("hash"))


def _read_regular(path: str, expected_hash: str) -> Optional[bytes]:
    """Read a regular file only, checking the opened descriptor before reading."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read()
    except OSError:
        return None
    return data if sha256(data) == expected_hash else None


def _support(index: dict) -> Dict[str, dict]:
    """The installed support files a section can import, by path."""
    return {entry["path"]: entry for entry in index.get("copies", {}).values()
            if isinstance(entry, dict) and entry.get("app") == "kit" and entry.get("kind") == "file" and isinstance(entry.get("path"), str)}


def _expand(text: str, index: dict) -> tuple:
    """(text with each import of an installed support file replaced by that file's text, whether an import stayed as written)."""
    from .cursor_rules import _same, expand_imports, normalized
    support = _support(index)
    text = normalized(text)
    _, imports, _ = expand_imports(text, {})
    requested = {_same(path) for path in imports}
    files: Dict[str, bytes] = {}
    for path, entry in support.items():
        if _same(path) in requested:
            data = _read_regular(path, entry.get("hash"))
            if data is not None:
                files[path] = data
    expanded, unmatched, unreadable = expand_imports(text, files)
    # An imported file's own imports are not followed, so one standing outside a code fence in a file used here is read by the agent.
    nested = any(expand_imports(data.decode("utf-8", "replace"), {})[1] for data in files.values())
    return expanded, bool(unmatched or unreadable or nested)


def select(layout_root, index: dict, app: str, calling: str, roots: Iterable[str]) -> Selection:
    """The copies that apply to `roots` for the caller `calling`, registered through `app`, in a fixed order."""
    selection = Selection()
    entries = [(key, entry) for key, entry in index.get("copies", {}).items() if isinstance(entry, dict) and entry.get("scoped") and entry.get("app") == calling]
    if not entries:
        return selection
    matched = _matched(index, roots)
    if not matched:
        return selection
    base = Path(layout_root) / "installed-project-sections"
    profile = profile_of(app)
    for _key, entry in sorted(entries, key=lambda pair: (str(pair[1].get("item_key")), pair[0])):
        names = entry.get("projects")
        if not isinstance(names, list) or not matched.intersection(n for n in names if isinstance(n, str)):
            continue
        data = _read_copy(base, entry, profile, calling)
        if data is None:
            continue   # `doctor` says why: the copy is missing, edited, or behind a link.
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        expanded, opaque = _expand(text, index)
        selection.sections.append(Section(str(entry.get("item_key")), str(entry["path"]), expanded, opaque))
    return selection


def render(selection: Selection, budget: int = INLINE_LIMIT) -> str:
    """The text to add to the session: each section under its heading, or a list of copies to read when it is too long to inline.

    `budget` is what remains of the app's limit after the context other hooks add, since the app cuts the whole added context.
    """
    if not selection.sections:
        return ""
    inline = [s for s in selection.sections if not s.opaque]
    text = "\n\n".join(HEADER.format(key=s.key) + "\n\n" + s.text.strip("\n") for s in inline)
    if _utf16_length(text) > budget:
        inline, text = [], ""
    listed = [s for s in selection.sections if s not in inline]
    if not listed:
        return text
    pointer = POINTER + "\n" + "\n".join(f"- {s.path}" for s in listed)
    if text and _utf16_length(text + pointer) > budget:
        # The text and the list together would pass the limit, so every section goes in the list, the shortest answer there is.
        pointer = POINTER + "\n" + "\n".join(f"- {s.path}" for s in selection.sections)
        text = ""
    return (text + "\n\n" if text else "") + pointer


def selection_for(layout_root, index: dict, app: str, calling: str, event: str, raw: dict, payload: dict) -> Selection:
    """The copies that apply to this startup event.

    `app` is the app whose registration ran the dispatcher (Claude Code for a Cursor call), `calling` the app that called, so
    Cursor reads the copy rendered for it from Claude Code's profile. Cursor's child event adds no context, so it gets none.
    """
    if event not in EVENTS or (calling == "cursor" and event == "subagent_start") or (calling == "antigravity" and event != "session_start") or (calling == "kiro" and event != "session_start"):
        return Selection()
    return select(layout_root, index, app, calling, session_roots(calling, raw, payload))


def record_failure(state: str, error: BaseException) -> None:
    """Keep the latest failure to deliver, so `doctor` can report it. A failure to keep it is ignored."""
    from .fsutil import atomic_write
    try:
        atomic_write(Path(state) / FAILURE_FILE, f"{type(error).__name__}: {error}"[:500].encode("utf-8", "replace"))
    except OSError:
        pass


def clear_failure(state: str) -> None:
    path = Path(state) / FAILURE_FILE
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def needs_child_event(layout, machine, app: str) -> bool:
    """Whether the index holds an installed copy for this app and its registering profile, which a child agent's startup must deliver.

    A layout or machine that lacks what the lookup needs, as a test double can, has no copies to deliver.
    """
    import json
    if app not in ("claude", "codex"):
        return False
    try:
        with open(layout.state / "index.json", encoding="utf-8") as handle:
            index = json.load(handle)
        profile = project_scope.profile_id(app, machine.app_homes[app])
        base = Path(os.path.abspath(layout.project_sections))
        for entry in index.get("copies", {}).values():
            if isinstance(entry, dict) and entry.get("scoped") and entry.get("app") == app:
                try:
                    parts = Path(os.path.abspath(entry["path"])).relative_to(base).parts
                except (KeyError, TypeError, ValueError):
                    continue   # One entry outside the folder of copies does not hide the others.
                if parts and parts[0] == profile:
                    return True
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False
    return False
