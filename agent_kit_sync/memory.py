"""Shared memory: rules that apply on every machine, one per file in the shared-memory module.

Each rule is a file in the module's `entries` folder, named by its id. The module's one section,
`sections/entries.md`, lists every rule and is built from those files; it is the text each app
installs. `remember` and `forget` change the entry files and build the section again, and so does
a sync when an entry file changed in the config repo checkout. An edit made to the installed
section is carried back to the section file like any section edit, and the sync then writes it
into the entry files it changed, so the entry files always hold every rule.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

MODULE = "shared-memory"
SECTION = "entries"
SECTION_FILE = "sections/entries.md"
ENTRIES_DIR = "entries"
HEADER = "## Shared memory\n\nRules learned on any machine that apply everywhere. Add one with `{{kit.cli}} remember \"TEXT\"`.\n"
_RULE = re.compile(r"(?P<text>.+) \((?P<id>[A-Za-z0-9._-]+)\)", re.S)
NEW_ID = re.compile(r"\d{8}-[0-9a-f]{6}")   # the ids `remember` gives; a list item may add an entry only with one


def module_rel() -> str:
    return f"modules/{MODULE}"


def section_rel() -> str:
    return f"{module_rel()}/{SECTION_FILE}"


def entries_rel() -> str:
    return f"{module_rel()}/{ENTRIES_DIR}"


def plain(text: str) -> str:
    """An entry's text as the section lists it."""
    return text.replace("\r\n", "\n").strip()


def render(entries: Dict[str, str]) -> str:
    """The section text for these entries, by id; each rule is one list item ending in its id."""
    parts = [HEADER]
    for entry_id in sorted(entries):
        parts.append(f"\n- {plain(entries[entry_id])} ({entry_id})\n")
    return "".join(parts)


def parse(text: str) -> Optional[Dict[str, str]]:
    """The entries a section text lists, by id, or None when the text is not a list of rules.

    The text must be the header followed only by list items that each end in an entry id, in
    the form `render` writes; any other text, a list item with no id, or one id listed twice
    cannot be written back to entry files. The order of the list items does not matter.
    """
    text = text.replace("\r\n", "\n")
    if not text.startswith(HEADER):
        return None
    rest = text[len(HEADER):]
    if not rest:
        return {}
    if not rest.startswith("\n- ") or not rest.endswith("\n"):
        return None
    found: Dict[str, str] = {}
    for part in rest[len("\n- "):-1].split("\n\n- "):
        match = _RULE.fullmatch(part)
        if match is None or match.group("id") in found or not match.group("text").strip():
            return None
        found[match.group("id")] = match.group("text")
    if "".join(f"\n- {value} ({key})\n" for key, value in found.items()) != rest:
        return None
    return {key: plain(value) for key, value in found.items()}


def read_entries(folder: Path) -> Dict[str, str]:
    """The entry files in `folder`, by id, with their text as `render` lists it."""
    if not folder.is_dir():
        return {}
    return {path.stem: plain(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.md")) if path.is_file()}


@dataclass
class Reconciled:
    entries: Dict[str, str]                  # every entry after the sync, by id
    section: str                             # the section text built from them
    unmatched: bool = False                  # the edited section had changes that could not be written to entry files
    written: List[str] = field(default_factory=list)   # ids whose entry file the section edit changed or added
    removed: List[str] = field(default_factory=list)   # ids whose entry file the section edit removed


def reconcile(work_entries: Dict[str, str], head_entries: Dict[str, str],
              work_section: Optional[str], head_section: Optional[str]) -> Reconciled:
    """Bring the entry files and the section together after local edits to either.

    `work_*` are the checkout's files and `head_*` the last commit's. A list item edited, added, or
    removed in the section changes its entry file, unless that entry file was also edited: then the
    entry file is kept, and the section edit counts as unmatched unless both made the same change.
    A section edit that is not a list of rules is unmatched as a whole. The section is then built
    from the entries, so every entry file edit reaches it.
    """
    entries = dict(work_entries)
    result = Reconciled(entries, "")
    edited_section = work_section is not None and (head_section is None or work_section.replace("\r\n", "\n") != head_section.replace("\r\n", "\n"))
    if edited_section:
        edited = parse(work_section)
        if edited is None:
            result.unmatched = True
        else:
            base = parse(head_section) if head_section is not None else None
            if base is None:
                base = head_entries
            for entry_id in sorted(set(edited) | set(base)):
                wanted = edited.get(entry_id)
                if wanted == base.get(entry_id):
                    continue  # This list item was not edited.
                if work_entries.get(entry_id) != head_entries.get(entry_id):
                    if wanted != work_entries.get(entry_id):
                        result.unmatched = True  # Its entry file was edited too, differently: the file wins.
                    continue
                if wanted is not None and entry_id not in base and entry_id not in work_entries and not NEW_ID.fullmatch(entry_id):
                    result.unmatched = True  # A new list item whose parentheses hold no entry id.
                    continue
                if wanted is None:
                    if entries.pop(entry_id, None) is not None:
                        result.removed.append(entry_id)
                elif wanted != work_entries.get(entry_id):
                    entries[entry_id] = wanted
                    result.written.append(entry_id)
    result.section = render(entries)
    return result
