"""The index of installed copies, the run journal, the lock, alerts, and held changes."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from .fsutil import atomic_write, read_or_none, real
from .paths import Layout

# 2: a section block's record is keyed by the instruction file's path and holds it as "path".
# Nothing reads the number; a record with no "path" is what version 1 wrote.
INDEX_VERSION = 2


def _load(path: Path, default):
    data = read_or_none(path)
    if data is None:
        return default
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return default


def _save(path: Path, data) -> None:
    atomic_write(path, (json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))


class Index:
    """What the tool last wrote, per installed copy and per setting."""

    def __init__(self, layout: Layout):
        self.layout = layout
        self.path = layout.state / "index.json"
        raw = _load(self.path, {})
        self.copies: Dict[str, dict] = dict(raw.get("copies", {}))
        self.settings: Dict[str, dict] = dict(raw.get("settings", {}))
        # What the tool last wrote into each instruction file's section blocks, by Index.block_key. Records an
        # earlier version made have no path: they say what was written into one of an app's files, not which.
        # They wait in `legacy_blocks` until a file adopts them, see Engine._adopt_legacy_blocks.
        recorded = dict(raw.get("blocks", {}))
        self.blocks: Dict[str, dict] = {key: entry for key, entry in recorded.items() if "path" in entry}
        self.legacy_blocks: Dict[str, dict] = {key: entry for key, entry in recorded.items() if "path" not in entry}
        self.items: Dict[str, dict] = dict(raw.get("items", {}))
        self.registrations: Dict[str, dict] = dict(raw.get("registrations", {}))
        self.hooks: List[dict] = list(raw.get("hooks", []))
        self.instruction_sigs: Dict[str, list] = dict(raw.get("instruction_sigs", {}))
        self.approvals: Dict[str, str] = dict(raw.get("approvals", {}))
        # Per config-repo module: the `apps` and `requires` this machine last accepted, and the
        # digest of fields it declined, if any. See Engine._judge_module_fields.
        self.modules: Dict[str, dict] = dict(raw.get("modules", {}))
        # Config repo paths this machine committed itself, with the committed Git file mode and the
        # SHA-256 of the committed bytes, so a later run can tell its own earlier commit from
        # another machine's.
        self.own_files: Dict[str, str] = dict(raw.get("own_files", {}))
        self.always_restore: List[str] = list(raw.get("always_restore", []))
        # What the last install accepted for the repositories that scoped sections name; see project_scope.assess.
        self.scope: dict = dict(raw.get("scope", {}))
        # The sections this machine has accepted as scoped, which an older global version (a pin, a restore, an undo of
        # a later change) must never put back into the instruction files.
        self.scoped_items: List[str] = list(raw.get("scoped_items", []))
        # The checkout hook written into each main checkout's Git configuration, and what it places; see placement.
        self.project_hooks: Dict[str, dict] = dict(raw.get("project_hooks", {}))
        self.vault: Dict[str, dict] = dict(raw.get("vault", {}))
        self.mcp: Dict[str, dict] = dict(raw.get("mcp", {}))
        self.last_fetch: float = float(raw.get("last_fetch", 0))
        # Config repo checkout files a sync left alone because they were still being written: path, then when it first waited.
        self.deferred: Dict[str, float] = self._read_deferred(raw.get("deferred"))
        self._dropped_approvals: set = set()
        self._cleared_force: set = set()
        self._dropped_own_files: set = set()

    @staticmethod
    def _read_deferred(value) -> Dict[str, float]:
        """The saved deferral times; a value that is not a table, or an entry that is not a number, is dropped."""
        if not isinstance(value, dict):
            return {}
        times = {}
        for key, when in value.items():
            if isinstance(key, str) and isinstance(when, (int, float)) and not isinstance(when, bool) and when == when:
                times[key] = float(when)
        return times

    @staticmethod
    def block_key(app: str, path, key: str) -> str:
        """The key of the record of section `key`'s block in one app's instruction file at `path`."""
        return f"{app}|{real(path)}|{key}"

    def drop_approval(self, key: str) -> None:
        self.approvals.pop(key, None)
        self._dropped_approvals.add(key)

    def drop_own_file(self, path: str) -> None:
        self.own_files.pop(path, None)
        self._dropped_own_files.add(path)

    def clear_force(self, key: str) -> None:
        info = self.items.get(key)
        if info is not None:
            info.pop("force", None)
        self._cleared_force.add(key)

    def rendered_path(self, copy_key: str) -> Path:
        import hashlib
        return self.layout.state / "rendered" / hashlib.sha256(copy_key.encode("utf-8")).hexdigest()

    def rendered(self, copy_key: str) -> Optional[bytes]:
        return read_or_none(self.rendered_path(copy_key))

    def put_copy(self, copy_key: str, entry: dict, data: bytes) -> None:
        atomic_write(self.rendered_path(copy_key), data)
        self.copies[copy_key] = entry

    def drop_copy(self, copy_key: str) -> None:
        entry = self.copies.pop(copy_key, None)
        if entry and entry.get("fixed_place"):
            # An approval to replace a file at that place ends with the copy, so a different file there later is held.
            self.drop_approval(f"replace:{entry['app']}|{entry['item_key']}")
        path = self.rendered_path(copy_key)
        if path.exists():
            path.unlink()

    def save(self) -> None:
        # Decisions written by other commands while this run held an older copy are kept.
        on_disk = _load(self.path, {})
        for key, value in dict(on_disk.get("approvals", {})).items():
            if key not in self.approvals and key not in self._dropped_approvals:
                self.approvals[key] = value
        for key, value in dict(on_disk.get("own_files", {})).items():
            if key not in self._dropped_own_files:
                self.own_files.setdefault(key, value)
        for key in on_disk.get("always_restore", []):
            if key not in self.always_restore:
                self.always_restore.append(key)
        for key, info in dict(on_disk.get("items", {})).items():
            mine = self.items.get(key)
            if mine is not None and info.get("force") and not mine.get("force") and key not in self._cleared_force:
                mine["force"] = True
            if mine is not None and info.get("adopted"):
                mine.setdefault("adopted", info["adopted"])
        _save(self.path, {
            "version": INDEX_VERSION,
            "copies": self.copies,
            "settings": self.settings,
            "blocks": {**self.legacy_blocks, **self.blocks},
            "items": self.items,
            "registrations": self.registrations,
            "hooks": self.hooks,
            "instruction_sigs": self.instruction_sigs,
            "approvals": self.approvals,
            "modules": self.modules,
            "own_files": self.own_files,
            "always_restore": self.always_restore,
            "last_fetch": self.last_fetch,
            # Last writer wins if two runs overlap; a lost entry only restarts the path's ten-minute wait.
            **({"deferred": self.deferred} if self.deferred else {}),
            **({"scope": self.scope} if self.scope else {}),
            **({"scoped_items": sorted(set(self.scoped_items))} if self.scoped_items else {}),
            **({"project_hooks": self.project_hooks} if self.project_hooks else {}),
            **({"vault": self.vault} if self.vault else {}),
            **({"mcp": self.mcp} if self.mcp else {}),
        })


# ---------------------------------------------------------------- the sync's own merge


class OwnMerge:
    """The two commits a sync is merging, noted before Git starts the merge and cleared once the sync
    has committed or canceled it, so that a merge a person finishes instead can be checked."""

    def __init__(self, layout: Layout):
        self.path = layout.state / "merge.json"

    def pending(self) -> Optional[dict]:
        return _load(self.path, None)

    def begin(self, local: str, remote: str) -> None:
        _save(self.path, {"local": local, "remote": remote})

    def finish(self) -> None:
        if self.path.exists():
            self.path.unlink()


# ---------------------------------------------------------------- journal


class Journal:
    """The writes a run is about to make, so a run that stops halfway can be finished.

    Each entry holds a path, the SHA-256 the tool is about to write there, and the index
    update that goes with it. After a crash, an entry whose file already has that hash is
    completed in the index; any other entry did not happen and is dropped.
    """

    def __init__(self, layout: Layout):
        self.path = layout.state / "journal.json"

    def pending(self) -> Optional[dict]:
        return _load(self.path, None)

    def begin(self, entries: List[dict]) -> None:
        _save(self.path, {"entries": entries})

    def finish(self) -> None:
        if self.path.exists():
            self.path.unlink()


class RunRecord:
    """What one run changed, with old bytes, so `undo` can reverse it."""

    KEEP = 10

    def __init__(self, layout: Layout, run_id: Optional[str] = None):
        self.root = layout.state / "runs"
        self.run_id = run_id or new_id()
        self.dir = self.root / self.run_id
        self.data = {"run": self.run_id, "time": time.time(), "files": [], "commits": [], "pushed": False, "incoming": {}}

    def file(self, path: Path, old: Optional[bytes], kind: str = "copy", backup: Optional[Path] = None) -> None:
        """Note a file this run changed and its bytes before. `backup` is the backup of a file the
        user had before agent-kit-sync, which this run put back at `path` after removing the copy."""
        for entry in self.data["files"]:
            if entry["path"] == str(path):
                # Recorded already, with its bytes from before the run, when this run wrote the path first.
                if backup is not None:
                    entry["backup"] = str(backup)
                return
        saved = None
        if old is not None:
            saved = str(self.dir / "files" / str(len(self.data["files"])))
            atomic_write(Path(saved), old)
        entry = {"path": str(path), "saved": saved, "kind": kind}
        if backup is not None:
            entry["backup"] = str(backup)
        self.data["files"].append(entry)

    @property
    def changed(self) -> bool:
        return bool(self.data["files"] or self.data["commits"] or self.data["incoming"])

    def save(self) -> None:
        if not self.changed:
            return
        _save(self.dir / "record.json", self.data)
        runs = self._in_order(self.root)
        for old in runs[: max(0, len(runs) - self.KEEP)]:
            _remove_tree(old)

    @staticmethod
    def _in_order(root: Path) -> List[Path]:
        """Run folders, oldest first. A run's name holds its start time only to the second, followed by a
        random part, so two runs in one second are ordered by the time saved in each record."""
        if not root.is_dir():
            return []

        def started(folder: Path) -> tuple:
            data = _load(folder / "record.json", None)
            when = data.get("time") if isinstance(data, dict) else None
            return (float(when) if isinstance(when, (int, float)) else folder.stat().st_mtime, folder.name)

        return sorted((p for p in root.iterdir() if p.is_dir()), key=started)

    @classmethod
    def latest(cls, layout: Layout) -> Optional[dict]:
        for folder in reversed(cls._in_order(layout.state / "runs")):
            data = _load(folder / "record.json", None)
            if data and not data.get("undone"):
                data["_dir"] = str(folder)
                return data
        return None


def _remove_tree(folder: Path) -> None:
    for path in sorted(folder.rglob("*"), reverse=True):
        path.unlink() if path.is_file() or path.is_symlink() else path.rmdir()
    folder.rmdir()


# ---------------------------------------------------------------- lock


LOCK_WAIT_SECONDS = 3600   # How long a command a person typed waits for another run to finish.
STATE_LOCK_SECONDS = 600   # How long to wait to change one small record file that another process is writing.


class LockBusy(Exception):
    """Another sync run holds the lock."""


@contextmanager
def run_lock(layout: Layout, wait: float = 0.0) -> Iterator[None]:
    """Hold the machine's sync lock. The operating system releases it when the process ends."""
    with file_lock(layout.state / "lock", wait):
        yield


@contextmanager
def file_lock(path: Path, wait: float = 0.0) -> Iterator[None]:
    """Hold the lock file at `path`, waiting up to `wait` seconds. Raises LockBusy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                _lock(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusy(str(path)) from None
                time.sleep(0.2)
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        handle.close()


if sys.platform.startswith("win"):
    import msvcrt

    def _lock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle) -> None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _lock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


HOOKS_BLOCKED_NOTE = ("An uninstall of agent-kit-sync was started on this machine, so hook-started work stays off until a command that installs "
                      "runs, such as agent-kit-sync sync.")


def uninstall_mark(layout: Layout) -> bytes:
    """Changes with every uninstall. A sync that began before one must not install anything again."""
    try:
        return (layout.state / "uninstalled").read_bytes()
    except FileNotFoundError:
        return b""


def mark_uninstalled(layout: Layout) -> None:
    """Block what hooks start, then change the mark. The mark is never removed, so an older sync cannot miss it."""
    layout.state.mkdir(parents=True, exist_ok=True)
    (layout.state / "hooks-blocked").write_bytes(b"1")
    (layout.state / "uninstalled").write_bytes(new_id().encode("ascii"))


def hook_work_blocked(layout: Layout) -> bool:
    return (layout.state / "hooks-blocked").exists()


def allow_hook_work(layout: Layout) -> None:
    """A command that installs was run, so hooks may sync again."""
    (layout.state / "hooks-blocked").unlink(missing_ok=True)


def request_rerun(layout: Layout) -> None:
    layout.state.mkdir(parents=True, exist_ok=True)
    (layout.state / "rerun").write_bytes(b"1")


def take_rerun(layout: Layout) -> bool:
    path = layout.state / "rerun"
    if path.exists():
        path.unlink()
        return True
    return False


# ---------------------------------------------------------------- alerts


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


class Alerts:
    """Problems the user must see. A session is shown each alert at most once, and alert_scope decides which sessions see it.

    An alert raised with `waiting=True` only reports a change that waits for the user's decision.
    It shows in `status` and `held`, but no notification, session line, or agent context carries it."""

    def __init__(self, layout: Layout):
        self.path = layout.state / "alerts.json"
        self.seen_dir = layout.state / "seen"
        self.lock = layout.state / "alerts.lock"   # A push outside the sync lock raises alerts while a sync does too.

    def all(self) -> List[dict]:
        return list(_load(self.path, []))

    def open(self) -> List[dict]:
        return [alert for alert in self.all() if not alert.get("closed")]

    def raise_(self, key: str, message: str, command: str = "", detail: str = "", waiting: bool = False, repository: str = "", root: str = "") -> dict:
        """Raise an alert, or refresh the existing open alert with the same key."""
        with file_lock(self.lock, STATE_LOCK_SECONDS):
            alerts = self.all()
            for alert in alerts:
                if alert.get("key") == key and not alert.get("closed"):
                    alert.setdefault("since", alert.get("time", time.time()))
                    alert.update(message=message, command=command, detail=detail, time=time.time())
                    alert.pop("waiting", None)
                    if waiting:
                        alert["waiting"] = True
                    alert.pop("repository", None)
                    if repository:
                        alert["repository"] = str(repository)
                    alert.pop("root", None)
                    if root:
                        alert["root"] = str(root)
                    _save(self.path, alerts)
                    return alert
            now = time.time()
            alert = {"id": new_id(), "key": key, "message": message, "command": command, "detail": detail, "time": now, "since": now}
            if waiting:
                alert["waiting"] = True
            if repository:
                alert["repository"] = str(repository)
            if root:
                alert["root"] = str(root)
            alerts.append(alert)
            _save(self.path, alerts)
            return alert

    def close(self, key: str) -> None:
        with file_lock(self.lock, STATE_LOCK_SECONDS):
            alerts = self.all()
            changed = False
            for alert in alerts:
                if alert.get("key") == key and not alert.get("closed"):
                    alert["closed"] = time.time()
                    changed = True
            if changed:
                _save(self.path, alerts)


# ---------------------------------------------------------------- held changes


class Held:
    """Changes found on this machine that wait for the user's decision."""

    def __init__(self, layout: Layout):
        self.path = layout.state / "held.json"
        self.dir = layout.state / "held"

    def all(self) -> List[dict]:
        return list(_load(self.path, []))

    def find(self, held_id: str) -> Optional[dict]:
        return next((entry for entry in self.all() if entry["id"] == held_id), None)

    def by_key(self, key: str) -> Optional[dict]:
        return next((entry for entry in self.all() if entry.get("key") == key), None)

    def add(self, key: str, kind: str, summary: str, choices: List[str], data: Optional[Dict[str, bytes]] = None, **extra) -> dict:
        """Hold a change. Holding the same key again updates that entry and keeps its identifier."""
        entries = self.all()
        previous = next((entry for entry in entries if entry.get("key") == key), None)
        entries = [entry for entry in entries if entry.get("key") != key]
        entry = {"id": previous["id"] if previous else new_id(), "key": key, "kind": kind, "summary": summary, "choices": choices, "time": time.time(), "files": {}}
        entry.update(extra)
        for name, blob in (data or {}).items():
            path = self.dir / entry["id"] / name
            atomic_write(path, blob)
            entry["files"][name] = str(path)
        entries.append(entry)
        _save(self.path, entries)
        return entry

    def save_more(self, held_id: str, data: Dict[str, bytes], copies: List[dict]) -> None:
        """Add saved edits to an entry; each record in `copies` is one of its `copies`."""
        entries = self.all()
        entry = next(entry for entry in entries if entry["id"] == held_id)
        for name, blob in data.items():
            path = self.dir / held_id / name
            atomic_write(path, blob)
            entry["files"][name] = str(path)
        entry["copies"] = entry.get("copies", []) + copies
        _save(self.path, entries)

    def snapshot(self, key: str) -> Optional[Tuple[dict, Dict[str, bytes]]]:
        """The entry held for `key` with its saved files, for put_back; None when there is none."""
        entry = self.by_key(key)
        if entry is None:
            return None
        blobs = {name: self.blob(entry, name) for name in entry.get("files", {})}
        return entry, {name: blob for name, blob in blobs.items() if blob is not None}

    def put_back(self, key: str, before: Optional[Tuple[dict, Dict[str, bytes]]]) -> None:
        """Take back an `add` of `key`: remove the entry it made, or restore the one it replaced."""
        if before is None:
            added = self.by_key(key)
            if added is not None:
                self.remove(added["id"])
            return
        entry, blobs = before
        for name, blob in blobs.items():
            atomic_write(Path(entry["files"][name]), blob)
        _save(self.path, [other for other in self.all() if other.get("key") != key] + [entry])

    def blob(self, entry: dict, name: str) -> Optional[bytes]:
        path = entry.get("files", {}).get(name)
        return read_or_none(Path(path)) if path else None

    def remove(self, held_id: str) -> None:
        entries = [entry for entry in self.all() if entry["id"] != held_id]
        _save(self.path, entries)
        folder = self.dir / held_id
        if folder.is_dir():
            _remove_tree(folder)
