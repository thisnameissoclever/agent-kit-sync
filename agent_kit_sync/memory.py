"""Shared memory: rules that apply on every machine, one per file in the shared-memory module.

Each rule is a file in the module's `entries` folder, named by its id. The section every app
installs is built from those files: the planner renders it from the entry files of the tree it
installs, so the entry files are the section's source, and a change to one reaches every
installed copy however it arrives, under the same policy as any change to an item. The module's
`sections/entries.md` holds the same text for versions of agent-kit-sync that read it; a sync
builds it again whenever it differs, and never treats it as a source. An edit made to an
installed copy is carried back rule by rule into the entry files.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional

MODULE = "shared-memory"
SECTION = "entries"
SECTION_FILE = "sections/entries.md"
ENTRIES_DIR = "entries"
HEADER = "## Shared memory\n\nRules learned on any machine that apply everywhere. Add one with `{{kit.cli}} remember \"TEXT\"`.\n"
NEW_ID = re.compile(r"\d{8}-[0-9a-f]{6}")   # the ids `remember` gives; a rule added in an installed copy needs one


def module_rel() -> str:
    return f"modules/{MODULE}"


def section_rel() -> str:
    return f"{module_rel()}/{SECTION_FILE}"


def entries_rel() -> str:
    return f"{module_rel()}/{ENTRIES_DIR}"


def entry_rel(entry_id: str) -> str:
    """An entry's path inside the module."""
    return f"{ENTRIES_DIR}/{entry_id}.md"


def is_memory_item(module_name: str, item) -> bool:
    """Whether `item` is the shared memory section, whose text is built from the entry files."""
    return (module_name == MODULE and item.kind == "section" and item.data.get("file") == SECTION_FILE
            and not item.data.get("variants"))


def plain(text: str) -> str:
    """An entry's text as the section lists it."""
    return text.replace("\r\n", "\n").strip()


def render(entries: Dict[str, str]) -> str:
    """The section text for these entries, by id; each rule is one list item ending in its id."""
    parts = [HEADER]
    for entry_id in sorted(entries):
        parts.append(f"\n- {plain(entries[entry_id])} ({entry_id})\n")
    return "".join(parts)


def parse(text: str, header: str, known: Iterable[str]) -> Optional[Dict[str, str]]:
    """The rules a section text lists, by id, or None when the text is not `header` and a list of rules.

    Each rule is a list item ending in ` (ID)`, where ID is one of `known` or has the form `remember`
    gives. A rule's text may hold blank lines and list items of its own: it ends at the first id that
    is followed by the next rule or by the end of the text. The order of the rules does not matter.
    For every entry whose text does not itself end a line with a known id before a list item,
    `parse(render(entries), HEADER, entries)` gives back the entries.
    """
    text = text.replace("\r\n", "\n")
    header = header.replace("\r\n", "\n")
    if not text.startswith(header):
        return None
    rest = text[len(header):]
    if not rest:
        return {}
    ids = sorted(set(known), key=len, reverse=True)
    choices = "|".join([re.escape(entry_id) for entry_id in ids] + [NEW_ID.pattern])
    marker = re.compile(r" \((" + choices + r")\)\n(?=\n- |\Z)")
    found: Dict[str, str] = {}
    position = 0
    while position < len(rest):
        if not rest.startswith("\n- ", position):
            return None
        match = marker.search(rest, position + len("\n- ") - 1)
        if match is None:
            return None
        entry_id = match.group(1)
        if entry_id in found:
            return None
        found[entry_id] = rest[position + len("\n- "):match.start()]
        position = match.end()
    return {entry_id: plain(value) for entry_id, value in found.items()}


def entry_files(tree) -> List[str]:
    """The entry files of a module tree, as paths inside the module, in id order."""
    return [f"{ENTRIES_DIR}/{rel}" for rel, _executable in tree.files(ENTRIES_DIR) if "/" not in rel and rel.endswith(".md")]


def tree_entries(tree) -> Dict[str, str]:
    """The entries of a module tree, by id. Raises UnicodeDecodeError for an entry that is not UTF-8."""
    found: Dict[str, str] = {}
    for rel in entry_files(tree):
        data = tree.read(rel)
        if data is not None:
            found[PurePosixPath(rel).stem] = plain(data.decode("utf-8"))
    return found


def read_entries(folder: Path) -> Dict[str, str]:
    """The entry files in `folder`, by id."""
    if not folder.is_dir():
        return {}
    return {path.stem: plain(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.md")) if path.is_file()}
