"""Kiro's copies of the instruction sections, written as steering files that are never read back.

Kiro loads every `inclusion: always` Markdown file in ~/.kiro/steering into each interaction
(https://kiro.dev/docs/steering.md). Each section meant for Kiro becomes one file there, with
each @path line that names an installed support file replaced by that file's text, because
steering has no @path imports. The files are output only, like Cursor's and Antigravity's
rule files: edits belong in CLAUDE.md, AGENTS.md, or the installed support file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Tuple

from . import cursor_rules
from .antigravity_rules import file_name, owners, write_rules  # The same names, markers, and cleanup.

__all__ = ["HEADER", "compose", "plan_rules", "owners", "write_rules", "size_warnings"]

# The front matter must be the first bytes of the file, so the marker comes after it.
HEADER = "---\ninclusion: always\n---\n\n"
# Kiro warns, in the editors and in a CLI V3 session, when one always-included file is over the first
# number of characters or all of them together are over the second. It does not cut them off.
FILE_WARNING = 40_000
TOTAL_WARNING = 100_000


def compose(module: str, item: str, body: str) -> cursor_rules.Rule:
    body = cursor_rules.normalized(body).strip("\n") + "\n"
    name = file_name(module, item)
    marker = f"<!-- agent-kit-sync rule file={name} item={module}/{item} sha256={cursor_rules._hash(HEADER + body)} -->\n"
    return cursor_rules.Rule(name, module, item, HEADER + marker + body)


def plan_rules(blocks: List[Tuple[str, str, str]], support: Dict[str, bytes]) -> cursor_rules.Planned:
    """Steering files for the (module, item, text) of each Kiro section."""
    planned = cursor_rules.Planned()
    for module, item, text in blocks:
        body, missing, unreadable = cursor_rules.expand_imports(text, support)
        planned.unmatched.extend(missing)
        planned.unreadable.extend(unreadable)
        planned.rules.append(compose(module, item, body))
    return planned


def size_warnings(folder: Path) -> List[str]:
    """What Kiro's size warnings would say about agent-kit-sync's steering files in `folder`."""
    sizes = {}
    for module, item in sorted(owners(folder)):
        try:
            sizes[file_name(module, item)] = len((folder / file_name(module, item)).read_bytes().decode("utf-8", "replace"))
        except OSError:
            continue
    found = [f"{folder / name} is {size:,} characters, and Kiro warns about an always-included steering file over {FILE_WARNING:,}."
             for name, size in sizes.items() if size > FILE_WARNING]
    total = sum(sizes.values())
    if total > TOTAL_WARNING:
        found.append(f"agent-kit-sync's steering files in {folder} are {total:,} characters together, and Kiro warns when always-included files pass {TOTAL_WARNING:,}.")
    return found
