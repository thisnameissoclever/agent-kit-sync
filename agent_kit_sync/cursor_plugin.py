"""A copy of the global Cursor subagents in a local Cursor plugin, written as output only.

The Cursor SDK and the cursor-agent command-line app do not read ~/.cursor/agents. They can load the
agents of a local plugin, a folder in ~/.cursor/plugins/local; an SDK program does when its
`local.settingSources` has "plugins" or "all". So each global subagent agent-kit-sync
installs for Cursor is also written here, with the same bytes. Nothing here is carried back: the copy
in ~/.cursor/agents is the one to edit. Cursor ignores `model` and `tools` in a plugin's agents, and
its desktop app uses the ~/.cursor/agents copy of a name first (read in Cursor 3.36.4 and
cursor-agent 2026.12.23-045d656).

A subagent file must start with its header, so no marker can go above it. Instead a record in the
plugin folder names each file agent-kit-sync wrote, with the item it comes from and the hashes of
what it wrote. A file is agent-kit-sync's when the record names it, and edited when its hash is not
one of those. The record moves with the files, so it still applies after the kit folder is replaced.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Dict, Tuple

from . import VERSION, cursor_rules, plugin_manifest
from .fsutil import ChangedUnderneath, atomic_write, read_or_none, remove_file, sha256
from .paths import CURSOR_PLUGIN_NAME

RECORD = "agent-kit-sync-files.json"
MANIFEST = {
    "name": CURSOR_PLUGIN_NAME,
    "displayName": CURSOR_PLUGIN_NAME,
    "version": VERSION,
    "description": "Subagents synced across machines and coding agents by agent-kit-sync.",
    "agents": "./agents/",
}


def manifest_path(plugin_dir: Path) -> Path:
    return plugin_dir / ".cursor-plugin" / "plugin.json"


def _digest(data: bytes) -> str:
    """The hash of the file without regard to line breaks, which an editor may change on its own."""
    return sha256(data.replace(b"\r\n", b"\n"))


def read_record(plugin_dir: Path) -> Dict[str, dict]:
    """File name in agents/ to {"item": item key, "sha256": [hashes]}. A record that cannot be read
    is empty, so files that differ from what would be written are then left alone."""
    try:
        data = json.loads((read_or_none(plugin_dir / RECORD) or b"{}").decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry for name, entry in data.items()
            if Path(name).name == name and name.endswith(".md") and isinstance(entry, dict)
            and isinstance(entry.get("item"), str) and isinstance(entry.get("sha256"), list)}


def _save_record(plugin_dir: Path, record: Dict[str, dict]) -> None:
    path = plugin_dir / RECORD
    current = read_or_none(path)
    if not record:
        if current is not None:
            remove_file(path, expect=sha256(current))
        return
    data = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if data != current:
        atomic_write(path, data)


def write(plugin_dir: Path, wanted: Dict[str, Tuple[str, bytes]], keep: Callable[[str], bool], backups: Path) -> cursor_rules.Outcome:
    """Make the plugin match `wanted`, which maps a file name in agents/ to (item key, bytes).

    A recorded file that is not wanted is removed unless `keep(item key)` says to leave it, as for a
    held item. A file someone edited is backed up first. A file the record does not name is left alone,
    and so is the whole folder when its manifest names another plugin. The manifest exists only while
    a file does. Problems are listed in the outcome.
    """
    outcome = cursor_rules.Outcome()
    agents = plugin_dir / "agents"
    record = read_record(plugin_dir)
    if not wanted and not record:
        if plugin_manifest.read(manifest_path(plugin_dir), CURSOR_PLUGIN_NAME)[0] is not None:
            _finish(plugin_dir, record, outcome)
        return outcome
    _, foreign = plugin_manifest.read(manifest_path(plugin_dir), CURSOR_PLUGIN_NAME)
    if foreign:
        outcome.errors.append(foreign)
        return outcome
    for name in sorted(set(record) - set(wanted)):
        if keep(record[name]["item"]):
            continue
        path = agents / name
        state, raw = cursor_rules._read(path, outcome)
        if state == "error":
            continue
        if state == "file":
            if _digest(raw) not in record[name]["sha256"] and not cursor_rules._backup(path, raw, backups, outcome):
                continue
            try:
                remove_file(path, expect=sha256(raw))
            except (ChangedUnderneath, OSError) as error:
                outcome.errors.append(f"{path}: {error}")
                continue
            outcome.removed.append(str(path))
        del record[name]
    for name, (item, data) in sorted(wanted.items()):
        path = agents / name
        state, raw = cursor_rules._read(path, outcome)
        if state == "error":
            continue
        entry = record.get(name)
        if state == "other" or (state == "file" and entry is None and raw != data):
            outcome.foreign.append(str(path))
            continue
        written = {"item": item, "sha256": [_digest(data)]}
        if state == "file" and raw == data:
            record[name] = written
            continue
        if state == "file" and _digest(raw) not in entry["sha256"] and not cursor_rules._backup(path, raw, backups, outcome):
            continue
        try:
            # Recorded before the file is written, so a run that stops between the two still knows it.
            record[name] = {"item": item, "sha256": sorted({_digest(data), *(entry["sha256"] if entry else [])})}
            _save_record(plugin_dir, record)
            atomic_write(path, data, expect=sha256(raw) if state == "file" else None)
        except ChangedUnderneath:
            # Reported, because a read-only file ends here on every run and would go out of date unseen.
            outcome.errors.append(f"{path} is read-only, open in another program, or changed during the sync")
            continue
        except OSError as error:
            outcome.errors.append(f"{path}: {error}")
            continue
        record[name] = written
        outcome.written.append(str(path))
    _finish(plugin_dir, record, outcome)
    return outcome


def _finish(plugin_dir: Path, record: Dict[str, dict], outcome: cursor_rules.Outcome) -> None:
    """Save the record, and write the manifest or take it and the empty folders away."""
    agents = plugin_dir / "agents"
    present = any((agents / name).is_file() for name in record)
    try:
        _save_record(plugin_dir, record if present else {})
    except (ChangedUnderneath, OSError) as error:
        outcome.errors.append(f"{plugin_dir / RECORD}: {error}")
    manifest = manifest_path(plugin_dir)
    if present:
        error = plugin_manifest.ensure(manifest, MANIFEST)
    else:
        error = plugin_manifest.remove(manifest, CURSOR_PLUGIN_NAME)
    if error:
        outcome.errors.append(error)
    if not present:
        for folder in (manifest.parent, agents, plugin_dir):
            plugin_manifest.rmdir_if_empty(folder)
