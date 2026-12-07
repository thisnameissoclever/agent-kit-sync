"""Refuse config items that point at the retired `status` folder or at missing historical folders."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import toml

MAX_RECEIPT_BYTES = 4 * 1024 * 1024
MAX_SOURCE_PATHS = 32
COMPONENT_END = r"(?=$|[/\s`\"'<>()\[\]{},;:!?]|\.(?=$|\s))"


def normalized(value):
    return re.sub(r"[/\\]+", "/", str(value))


def reference_views(text):
    """Inspect raw text and string values in complete JSON or TOML documents."""
    yield normalized(text)
    try:
        decoded = json.loads(text)
    except (ValueError, RecursionError):
        try:
            decoded = toml.loads(text)
        except (ValueError, RecursionError):
            return
    pending = [decoded]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            yield normalized(value)
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


@dataclass(frozen=True)
class UnsafeReference:
    path: Path
    unverified: bool = False
    retired: bool = False
    line: Optional[int] = None


class StatusReferences:
    """Finds references that sync must not install.

    Every machine keeps its status files in `<projects>/_status`. A reference to
    `<projects>/status` is always refused, so no machine's agent can rename the shared folder
    again. A machine that still has a status-directory migration receipt from an earlier version
    also has references to the folders the receipt names refused while those folders are missing,
    so a rule never points at data that sits somewhere else.
    """

    def __init__(self, layout, projects, system):
        self.receipt = layout.state / "status-directory-migration.json"
        self.projects = projects
        self.enabled = projects is not None
        self.record = {}
        self.patterns = []
        if not self.enabled:
            return
        self.canonical = projects / "_status"
        self.retired = projects / "status"
        flags = re.I if system == "windows" else 0
        profiles = [(projects, "status", True)]
        # The retired name is refused in any letter case on every system, and in its template spelling.
        template = re.compile(r"\{\{\s*kit\.projects\s*\}\}/(?P<name>status)" + COMPONENT_END, re.I)
        self.patterns.append((template, projects, True))
        try:
            historical = self.receipt.is_file() or self.receipt.exists() or self.receipt.is_symlink()
        except OSError:
            historical = True
        if historical:
            self._read_receipt()
            recorded_sources = self._recorded_sources()
            profiles += [(projects, "(?i:" + re.escape(projects.name) + "_status)", False),
                         (projects.parent, re.escape(projects.name + "_status"), False)]
            spellings = recorded_sources | {Path(os.path.normpath(str(path))) for path in recorded_sources}
            profiles += [(path.parent, re.escape(path.name), False) for path in sorted(spellings)]
        for parent, component, retired in profiles:
            pattern = re.escape(normalized(parent).rstrip("/")) + "/(?P<name>" + component + ")" + COMPONENT_END
            self.patterns.append((re.compile(pattern, re.I if retired else flags), parent, retired))

    def _read_receipt(self):
        try:
            if not self.receipt.is_file():
                return
            with self.receipt.open("rb") as handle:
                raw = handle.read(MAX_RECEIPT_BYTES + 1)
            if len(raw) > MAX_RECEIPT_BYTES:
                return
            record = json.loads(raw.decode("utf-8"))
            if isinstance(record, dict):
                self.record = record
        except (OSError, ValueError, TypeError, RecursionError):
            self.record = {}

    def _recorded_sources(self):
        paths = set()
        def add(value):
            if not isinstance(value, str) or not Path(value).is_absolute():
                return
            paths.add(Path(value))
            if len(paths) > MAX_SOURCE_PATHS:
                raise RuntimeError(f"Migration receipt {self.receipt} exceeds {MAX_SOURCE_PATHS} distinct source paths; inspect it before syncing.")
        explicit = self.record.get("explicit_sources", [])
        if isinstance(explicit, list):
            for value in explicit:
                add(value)
        staged = self.record.get("staged", {})
        if isinstance(staged, dict):
            for value in staged:
                add(value)
        retired = self.record.get("retired", [])
        if isinstance(retired, list):
            for entry in retired:
                if isinstance(entry, dict):
                    add(entry.get("source"))
        move = self.record.get("posix_move")
        if isinstance(move, dict):
            add(move.get("source"))
        return paths

    def find_unsafe(self, text):
        """The first reference to refuse in `text`, with the line it is on in the raw text when it has one."""
        for number, view in enumerate(reference_views(text)):
            for pattern, parent, retired in self.patterns:
                for match in pattern.finditer(view):
                    path = parent / match.group("name")
                    line = view.count("\n", 0, match.start()) + 1 if number == 0 else None
                    if retired:
                        return UnsafeReference(path, retired=True, line=line)
                    try:
                        if not path.exists():
                            return UnsafeReference(path, line=line)
                    except OSError:
                        return UnsafeReference(path, unverified=True, line=line)
        return None
