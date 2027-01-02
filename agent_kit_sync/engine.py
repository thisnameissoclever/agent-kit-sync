"""The sync run: find local edits, carry them back, merge, apply policy, install, and push."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field, replace as replace_fields
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import checks, gitops, kiro_agents, placement, project_scope, project_skills, render, sections, settings, toml, tomledit
from .fsutil import WINDOWS, ChangedUnderneath, atomic_write, inside_without_links, prune_empty_dirs, read_or_none, real, remove_file, sha256, stat_signature
from .model import ConfigError, ITEM_TABLES, SCOPED_TABLE, Inventory, Item, Machine, Module, load_inventory, load_local_modules, load_machine, load_module, module_applies
from .paths import Layout, antigravity_plugin_dir, cursor_plugin_dir, default_app_home
from .plan import Copy, Plan, Planner, SectionBlock, SettingWrite, INSTRUCTION_FILES, SETTINGS_FILES, change_is_code, is_code_path, item_templates, runtimes_available, values_for
from .state import Alerts, Held, Index, Journal, OwnMerge, RunRecord, request_rerun
from .tree import CommitTree, Tree

DELETION_GUARD = 3
QUIET_SECONDS = 15
KIRO_OVERRIDDEN = ("this Kiro agent has a local override on this machine, so an edit of it has no place to go; "
                   "make the change in the override file or in the module's file")
STATE_UNREAD = "nothing was committed, merged, installed, or pushed this time"  # When the checkout's state cannot be read.


@dataclass
class Report:
    edits: List[str] = field(default_factory=list)
    deletions: List[str] = field(default_factory=list)
    installed: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)   # things left for the next sync that need no one's attention
    pushed: bool = False
    merged: bool = False


@dataclass
class LocalChange:
    kind: str                     # edit, delete, section-edit, section-delete, setting, added
    item_key: str
    module: str
    item: str
    app: str
    copy_key: str = ""
    path: Optional[Path] = None
    new: Optional[bytes] = None
    found: Optional[str] = None   # SHA-256 of the copy or block as it was on disk when the change was found
    source: Optional[str] = None  # an added file's path in the module


def saved_edit(record: dict, content: bytes, found: str) -> dict:
    """The fields of a held change's record of an edited copy: the name its saved content goes under,
    and the hash of the file or block as it was found."""
    digest = sha256(record["key"].encode("utf-8") + b"\0" + content)[:16]
    return {"name": f"edited-{record['app']}-{digest}-{Path(record['path']).name}", "found": found}


def same_line_breaks(edited: bytes, written: Optional[bytes]) -> bytes:
    """An edited text copy with the line breaks of the copy agent-kit-sync wrote.

    Editors on Windows can save a whole file with CRLF line breaks. When every line of the
    edit ends that way and the written copy used LF, the line breaks are formatting, not
    part of the edit, so they are put back before the edit is compared or carried back.
    """
    if written is None or b"\r\n" in written or b"\r\n" not in edited:
        return edited
    if edited.replace(b"\r\n", b"").count(b"\n") or edited.replace(b"\r\n", b"").count(b"\r"):
        return edited  # Mixed line breaks: keep them, so the edit is compared as the user saved it.
    return edited.replace(b"\r\n", b"\n")


def _not_checked(path, reason) -> str:
    """The message for a destination left alone because Git did not answer; there is nothing there to fix."""
    return f"agent-kit-sync left {path} alone because Git could not check it: {reason}. The next sync tries again."


def _tables_of(table: str) -> Tuple[str, ...]:
    """Tables that share an item identity across global and project-scoped versions."""
    if table in ("sections", SCOPED_TABLE):
        return ("sections", SCOPED_TABLE)
    if table in ("skills", "project_skills"):
        return ("skills", "project_skills")
    if table in ("agents", "project_agents"):
        return ("agents", "project_agents")
    if table in ("hooks", "project_hooks"):
        return ("hooks", "project_hooks")
    return (table,)


def scope_of(module: Module, item: Item) -> tuple:
    """(whether the item is a scoped section, the repositories it names) for comparing versions of an item."""
    if not item.scoped:
        return (False, ())
    return (True, tuple(sorted(item.projects if item.projects is not None else (module.projects or []))))


def item_fingerprint(module: Module, item: Item, tree: Tree) -> str:
    digest = hashlib.sha256(json.dumps(item.data, sort_keys=True, default=str).encode("utf-8"))
    if item.scoped:
        # The table and the repositories the section is meant for are part of the item, whether it lists them or takes them
        # from its module. A global section adds nothing here, so its fingerprint stays what it was.
        digest.update(b"\2scoped:" + json.dumps(sorted(item.projects if item.projects is not None else (module.projects or []))).encode("utf-8"))
    for rel in item_source_files(module, item, tree):
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(tree.read(rel) or b"")
        digest.update(b"\1" if tree.executable(rel) else b"\0")
    return digest.hexdigest()


def item_source_files(module: Module, item: Item, tree: Tree) -> List[str]:
    data = item.data
    if item.kind == "section":
        return [data["file"]] + sorted(dict(data.get("variants", {})).values())
    if item.kind == "skill":
        base = data["dir"].rstrip("/")
        return [f"{base}/{rel}" for rel, _x in tree.files(base, module.ignore)]
    if item.kind == "agent":
        return [data["file"]]
    if item.kind == "hook":
        return [data["file"]] + list(data.get("tests", []))
    if item.kind == "file":
        base = data["path"].rstrip("/")
        found = tree.files(base, module.ignore)
        return [f"{base}/{rel}" for rel, _x in found] if found else [base]
    if item.kind == "vault_file":
        return [data["bundle"]]
    return []


def item_is_code(module: Module, item: Item, tree: Tree) -> bool:
    from .plan import is_code_setting
    if item.kind in ("hook", "vault_file", "mcp_server", "mirror"):   # A mirror commits and pushes to a repository.
        return True
    if item.kind == "setting":
        return is_code_setting(item.data.get("app", ""), item.data.get("key", ""))
    if item.kind == "agent":
        from .plan import agent_is_code
        return agent_is_code(tree.read(item.data["file"]) or b"")
    if item.kind in ("skill", "file"):
        return any(is_code_path(rel, item.kind, tree.read(rel), tree.executable(rel)) for rel in item_source_files(module, item, tree))
    return False


def item_change_is_code(old_module: Module, old_item: Item, old_tree: Tree, new_module: Module, new_item: Item, new_tree: Tree) -> bool:
    """Whether the change from one version of an item to another changes code, judged by the files it touches.

    Each side lists its files with its own module's `ignore` patterns, so a script that a new
    ignore pattern leaves out counts as removed. A change to the item's entry in module.toml,
    or to a setting, is judged on the whole item instead: it is code when either version is. On
    Windows a file on disk never reports an executable bit, so a file in both versions keeps
    the bit of a version read from a commit.
    """
    if old_item.kind != new_item.kind or old_item.data != new_item.data or new_item.kind == "setting":
        return item_is_code(new_module, new_item, new_tree) or item_is_code(old_module, old_item, old_tree)
    old_files = {rel: (old_tree.read(rel), old_tree.executable(rel)) for rel in item_source_files(old_module, old_item, old_tree)}
    new_files = {rel: (new_tree.read(rel), new_tree.executable(rel)) for rel in item_source_files(new_module, new_item, new_tree)}
    if WINDOWS and getattr(new_tree, "commit", None) is None and getattr(old_tree, "commit", None) is not None:
        new_files = {rel: (data, old_files[rel][1] if rel in old_files else executable) for rel, (data, executable) in new_files.items()}
    return change_is_code(new_item.kind, old_files, new_files)


# ---------------------------------------------------------------- this machine's own version of an item
#
# When this machine carries an edit back, or approves one held before it left, it records the version it
# now installs: the version it had installed, with only the files of that edit laid over it, as a local
# commit under gitops.LOCAL_REFS. The item's `commit` names that version, and `own` the installed commit it
# was built on. A change from another machine is then judged against it, so this machine's own edit never
# carries another machine's change past the policy, and a decline or an undo pins that version.


def _unix_breaks(data: Optional[bytes]) -> Optional[bytes]:
    return None if data is None else data.replace(b"\r\n", b"\n")


def source_digest(data: Optional[bytes]) -> Optional[str]:
    """A source file's SHA-256 ignoring line breaks, or None for a missing file."""
    return None if data is None else sha256(_unix_breaks(data))


class PinNotMoved(Exception):
    """The own version was recorded, but the machine file could not be rewritten to pin it."""

    def __init__(self, key: str, reason: str):
        super().__init__(reason)
        self.key = key


def pin_in_effect(machine: Machine, item_key: str) -> Optional[str]:
    """The key of the pin that sets which version of an item installs here: the item's, else its module's."""
    for key in (item_key, item_key.split("/", 1)[0]):
        pin = machine.overrides.get(key)
        if pin:
            return key if pin.get("kind") == "pin" and pin.get("commit") else None
    return None


def _installed_commit(machine: Machine, index: Index, item_key: str) -> Optional[str]:
    """The commit of an item this machine installs: its pin, else the commit recorded when it installed."""
    key = pin_in_effect(machine, item_key)
    return machine.overrides[key]["commit"] if key else (index.items.get(item_key) or {}).get("commit")


def own_failure_text(item_key: str, pin_key: str, recorded: bool) -> str:
    """What happens to a pinned item's copies when its own version, or the pin to it, could not be
    recorded, and how to get the edit back."""
    text = (f"This machine keeps installing the version pinned for {pin_key}, so its copies of {item_key} go back to that "
            f"version without the edit. To get the edit back, run agent-kit-sync override {pin_key} remove")
    if recorded:
        # The version with the edit exists, so the config repo's version is judged against it.
        return (text + ", after fixing the machine file if it cannot be read. This machine then installs the config repo's "
                "version or asks about the other changes in it, and declining them keeps the edit.")
    return (text + f" and apply the change to {item_key} if this machine asks about it. That change holds the edit together "
            "with any change the pin kept out, and declining it leaves the edit out again.")


def installed_base(checkout: Path, machine: Machine, index: Index, module: Module, item_key: str) -> Optional[str]:
    """The commit this machine's copies of an item come from: its pin, else the commit recorded when it
    installed. None for a local module, an item with no recorded commit, or one that cannot be read."""
    if module.local:
        return None
    base = _installed_commit(machine, index, item_key)
    if not base or not (checkout / ".git").exists() or gitops.rev(checkout, base) is None:
        return None
    return base


def moved_sources(checkout: Path, module: Module, base: str, files: Dict[str, Optional[bytes]], before: Dict[str, Optional[bytes]]) -> List[str]:
    """The files an edit writes whose source in the checkout, before the write, is not the one this machine
    installed from `base`, ignoring line breaks. Carrying an edit onto such a file would mix a change this
    machine has not installed, possibly in lines only another app's copy shows, into its own edit."""
    installed = CommitTree(checkout, base, module.root.relative_to(checkout).as_posix())
    return sorted(rel for rel, data in files.items()
                  if data != before.get(rel) and _unix_breaks(before.get(rel)) != _unix_breaks(installed.read(rel)))


def record_own_version(layout: Layout, machine: Machine, index: Index, module: Module, item_key: str, base: str,
                       files: Dict[str, Optional[bytes]], executable: Dict[str, Optional[bool]]) -> Optional[str]:
    """Record `base` with `files` laid over it as the version of the item this machine installs.

    A file whose edit gives it no executable bit, as on Windows, keeps the bit it has at `base`. A pin
    in effect for the item moves to the new version with it. Returns the new commit, or None when the
    files are what `base` already has.
    """
    checkout = layout.config
    prefix = module.root.relative_to(checkout).as_posix()
    installed = CommitTree(checkout, base, prefix)
    changed: Dict[str, Optional[tuple]] = {}
    for rel, data in files.items():
        old = installed.read(rel)
        if _unix_breaks(data) == _unix_breaks(old):
            continue
        if data is None:
            changed[f"{prefix}/{rel}"] = None
            continue
        bit = executable.get(rel) or (old is not None and installed.executable(rel))
        changed[f"{prefix}/{rel}"] = (data, "100755" if bit else "100644")
    if not changed:
        return None
    commit = gitops.commit_with_files(checkout, base, changed, f"agent-kit-sync: this machine's own edit to {item_key}", machine.git_identity)
    info = index.items.setdefault(item_key, {})
    info["own"] = info["own"] if info.get("own") and info.get("commit") == base else base
    info["commit"] = commit
    for key in (item_key, item_key.split("/", 1)[0]):
        pin = machine.overrides.get(key)
        if pin and pin.get("kind") == "pin" and pin.get("commit") == base:
            if _move_pin(layout, key, base, commit):
                pin["commit"] = commit
            break
    return commit


def _move_pin(layout: Layout, key: str, base: str, commit: str) -> bool:
    """Point the pin for `key` in the machine file from `base` to `commit`; False when the file no longer
    pins `key` at `base`. The file is read again just before the write, and the write is refused if the
    file changed since that read, so an edit made to it meanwhile is never overwritten. The rest of the
    file is written back as it was read, as every writer of the machine file does, without its comments.
    Raises PinNotMoved when the file cannot be read or written, or changes during every attempt."""
    try:
        for _attempt in range(3):
            raw = layout.machine_file.read_bytes()
            data = toml.loads(raw.decode("utf-8"))
            written = data.get("overrides", {}).get(key)
            if not (isinstance(written, dict) and written.get("kind") == "pin" and written.get("commit") == base):
                return False
            written["commit"] = commit
            try:
                atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"), expect=sha256(raw))
                return True
            except ChangedUnderneath:
                continue
    except (OSError, UnicodeDecodeError, toml.TOMLDecodeError) as error:
        raise PinNotMoved(key, f"{type(error).__name__}: {error}") from None
    raise PinNotMoved(key, "the machine file changed during each of 3 attempts to rewrite it")


def module_fields(module: Module) -> dict:
    """The module.toml fields that decide where a module installs, as this machine records them.

    A missing `apps` key is recorded as "default", so a tool update that supports another app is
    not read as a change to the module.
    """
    return {"apps": "default" if module.apps_default else list(module.apps), "requires": dict(module.requires),
            **({"projects": sorted(module.projects)} if module.projects is not None else {})}


def fields_digest(fields: dict) -> str:
    # `projects` counts only when the module sets it, so a module without it keeps the digest it always had.
    return sha256(json.dumps({"apps": fields["apps"], "requires": fields["requires"], **({"projects": fields["projects"]} if "projects" in fields else {})}, sort_keys=True).encode("utf-8"))


def with_fields(module: Module, fields: dict) -> Module:
    """The module with other `apps` and `requires`, as recorded by module_fields."""
    from .model import APPS
    default = fields["apps"] == "default"
    return Module(module.name, module.root, module.local, module.description, list(APPS) if default else list(fields["apps"]),
                  dict(fields["requires"]), module.ignore, module.items, module.source, default,
                  list(fields["projects"]) if "projects" in fields else None)


CHECKOUT_SETTLE_SECONDS = 30   # a checkout file written this recently may still be being written, so a sync leaves it alone
CHECKOUT_DEFER_LIMIT_SECONDS = 600   # a file kept waiting this long is checked as usual, so a file written without pause is never left forever
CLOCK_SKEW_SECONDS = 2   # a file dated further ahead than this was not written just now


class Engine:
    def __init__(self, layout: Layout):
        self.layout = layout
        self.settle_seconds = CHECKOUT_SETTLE_SECONDS
        self._started = time.time()
        self._checkout_deferred = False   # set when a file being written made this run skip the merge and push
        self._waiting_paths: Set[str] = set()   # checkout files left alone this run because they are still being written
        self._noted_waiting: Set[str] = set()   # paths already named in the report this run
        self.index = Index(layout)
        self.alerts = Alerts(layout)
        self.held = Held(layout)
        self.journal = Journal(layout)
        self.machine: Machine = load_machine(layout)
        self.blocklist = checks.read_terms(layout.blocklist)
        self.checker = checks.Checker(self.blocklist)
        self.record = RunRecord(layout)
        self.report = Report()
        if self.machine.policy_problems and self._recently_written("kit.toml") and self._kit_file_changed():
            # A half-written kit.toml is not reported; the next run reads it. A committed kit.toml that a merge
            # or checkout just rewrote is finished, so its problems are reported now.
            self.machine.policy_problems = []
            self.machine.policy_notes = self.machine.policy_notes + ["kit.toml is still being written, so any problem with its policy is reported by the next sync."]
        self.failed_modules: Set[str] = set()   # modules that could not be rendered this run
        self._retest: Set[str] = set()           # unchanged hooks tested again because their module changed
        self._touched: Set[str] = set()          # modules whose installed files change in this sync
        self.held_back: Dict[str, str] = {}       # modules kept as installed because a new version breaks a hook
        self.throttle_fetch = False             # set for runs started after a file write
        self.run_mirrors = True                 # off for the sync that precedes an uninstall
        self._mirror_plan = ([], {})            # the last install's mirrors, and why any of them waits
        self._mirror_inputs = None              # what that is decided from, once the run has pushed the config repo
        self.mirrors_due = False                # set by a run that has mirrors to push
        self.defer_mirrors = False              # the command line pushes them after letting go of the sync lock
        self.approve_new: Set[str] = set()      # item keys approved during setup
        self.start_head: Optional[str] = None
        self.frozen_fields: Set[str] = set()     # modules kept as installed while a change to where they install, or a removal from an unreadable version, is held
        self.field_accepts: Dict[str, dict] = {}  # module fields to record once the module installs; see _judge_module_fields
        self.config_modules: Optional[Set[str]] = None
        self.unread: Set[str] = set()            # frozen modules Git could not read a version of in this install
        self._history_failed = False             # a failed read of the config repo stopped part of this run
        self.carry_modules: List[Module] = []   # the modules edits are carried back to, for {{kit.hook}} commands
        self.replace_existing: Set[str] = set() # "app|module/item" allowed to overwrite unmanaged files
        self.carried: Dict[str, Optional[str]] = {}  # copy or block keys carried back, with their hash when found
        self.carried_text: Dict[str, str] = {}       # the same keys, with the hash of the text that was carried back
        self._carry_unanswered: Set[str] = set()     # items whose edit waits because Git did not answer about it
        self._carried_fixed_source: Dict[str, Tuple[str, str, bytes]] = {}  # fixed-place copy_key: (item_key, source_rel, carried bytes)
        self._current_modules: List[Module] = []
        self._collision_observations = {}
        self.restoring = False                  # uninstall: put back files the tool replaced
        self._own_only: Set[str] = set()       # items whose config repo version is only this machine's own work; see record_own_version
        self._carried_from: Dict[str, str] = {}  # items carried back this run: the version installed before the run
        self._own_built: Set[str] = set()      # items whose own version this run recorded
        self._earlier_own_alerts: Set[str] = set()  # own-version alerts open when the run started
        self._scoped_keys: Set[str] = set()     # keys of the sections the config repo scopes and this machine has accepted as scoped
        self._project_keys: Set[str] = set()
        self._tracked: Dict[object, object] = {}   # Each checkout's tracked paths, asked of Git at most once a sync, and why Git failed.
        self._recovered: Set[str] = set()               # Alerts crash recovery raised, which this run leaves open.
        self._refusals: Dict[Tuple[str, str], list] = {}   # What the last write of copies left alone in checkouts.
        self._checked: Set[str] = set()                 # Copies Git confirmed it ignores, to record what decides that.
        self._scoped_in_config: Set[str] = set()   # keys of every section the config repo scopes
        self._vault_carried: Set[str] = set()      # vault item keys encrypted locally before merge in this run
        self._vault_unchecked: Set[str] = set()    # vault item keys Git did not let this run carry back

    # ------------------------------------------------------------ loading

    @property
    def checkout(self) -> Path:
        return self.layout.config

    def load_modules(self) -> Tuple[Optional[Inventory], List[Module]]:
        inventory = load_inventory(self.checkout) if (self.checkout / "kit.toml").is_file() else None
        modules = list(inventory.modules) if inventory else []
        modules += load_local_modules(self.layout)
        builtin = Path(__file__).resolve().parent.parent / "kit"
        if (builtin / "module.toml").is_file():
            modules.append(load_module(builtin, "agent-kit-sync", local=True, source="builtin"))
        names = [module.name for module in modules]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ConfigError(f"module names used by both the config repo and local modules: {', '.join(sorted(duplicates))}")
        return inventory, modules

    def tree(self, module: Module) -> Tree:
        return Tree(module.root)

    @staticmethod
    def module_systems(module: Module) -> Tuple[str, ...]:
        """The operating systems a module installs on, for the portability check; none for a local module."""
        if module.local:
            return ()
        wanted = module.requires.get("os")
        if not wanted:
            return checks.SYSTEMS
        return tuple(system for system in checks.SYSTEMS if system in wanted)

    # ------------------------------------------------------------ the run

    def _close_stale_own_alerts(self) -> None:
        """Close each own-version alert once this machine no longer installs the version it was raised about:
        its pin was removed or moved, or the config repo's version installed. An item no longer installed,
        such as one deleted from the config repo, has no index entry, so its alert closes too."""
        for alert in self.alerts.open():
            if not alert["key"].startswith("own-version:"):
                continue
            item_key = alert["key"].split(":", 1)[1]
            info = self.index.items.get(item_key)
            if info is None:
                self.alerts.close(alert["key"])
            elif "own_alert" in info and _installed_commit(self.machine, self.index, item_key) != info["own_alert"]:
                self.alerts.close(alert["key"])
                info.pop("own_alert")

    def run(self, network: bool = True) -> Report:
        self._fetched_for_recovery = False
        self._close_stale_own_alerts()
        self._earlier_own_alerts = {alert["key"] for alert in self.alerts.open() if alert["key"].startswith("own-version:")}
        self.recover()
        # Version 0.1.0 raised an alert for instruction files over 32 KiB, citing a Codex limit that
        # does not apply to the files this tool writes. Close any such alert left open by that version.
        for alert in self.alerts.open():
            if alert.get("key", "").startswith("size:"):
                self.alerts.close(alert["key"])
        state_unread = None
        try:
            if self._report_unfinished(gitops.unfinished(self.checkout)):
                return self._finish()
            self.alerts.close("unfinished-merge")
        except gitops.GitReadError as error:
            state_unread = error  # Nothing in the checkout changes, but a broken config's correction is still fetched.
        if state_unread is None:
            try:
                self._check_hand_finished_merge()  # Before anything loads the modules or installs from them.
            except gitops.GitReadError as error:
                self._history_unread(error, "nothing was committed, merged, installed, or pushed this time")
                return self._finish()
        # Taken before any merge: the fallback for what this machine last installed; see _seed_fields.
        self.start_head, remote, unread = None, False, None
        try:
            self.start_head = self._current_head()
        except gitops.GitReadError as error:
            unread = error
        try:
            remote = network and gitops.has_remote(self.checkout)  # Asked once for the whole run.
        except gitops.GitReadError as error:
            unread = error
        if self._kit_file_waiting():
            return self._finish()   # A half-written kit.toml is neither read nor reported; the next sync reads it.
        modules = self._load_or_alert(recover_from_remote=remote)
        if unread is not None:
            self._history_unread(unread)
        if state_unread is not None:
            self._history_unread(state_unread, STATE_UNREAD)
        if modules is None or unread is not None or state_unread is not None:
            return self._finish()
        changes = self.find_local_changes(modules)
        if changes:
            self.carry_modules = modules
            self.carry_back(modules, changes)
            # Forgotten at once: should a later step of this run fail, the next run would otherwise take
            # this machine's own deletion for a removal from the config repo, and could ask about it.
            for item_key in self.report.deletions:
                self.index.items.pop(item_key, None)
            self.index.save()  # The own versions recorded for the edits, which a later failure must not lose.
        for alert in self.alerts.open():
            if alert["key"].startswith("carry:") and alert["key"][len("carry:"):] not in self._carry_unanswered:
                self.alerts.close(alert["key"])
        self._vault_carried, self._vault_unchecked = set(), set()
        self._carry_back_vault(modules)
        try:
            self.commit_local("Sync edits from " + self.machine.name)
        except gitops.GitReadError as error:
            # A merge would set the uncommitted edits aside as files that failed the checks, so the run stops.
            self._history_unread(error, "nothing was committed, merged, installed, or pushed this time")
            return self._finish()
        if self._checkout_unfinished():
            return self._finish()  # Started since this run began; commit_local committed nothing.
        if self._kit_file_waiting():
            return self._finish()
        modules = self._load_or_alert()
        if modules is None:
            return self._finish()
        self._provision_status_folders()
        if not self.install(modules, incoming=False):
            return self._finish()  # Its report says everything stays as installed, so nothing later installs.
        config_current = True   # False when the config repo could not be fetched or merged, so a mirror's definition may be old.
        if remote:
            if not self._fetched_for_recovery:
                config_current = self.merge_remote()
            if not self._checkout_unfinished():
                self._close_superseded_checkout_holds()
            if self._checkout_unfinished():
                return self._finish()
            if self._kit_file_waiting():
                return self._finish()
            # A config repo another machine broke stops the run here; this machine keeps what it has installed.
            modules = self._load_or_alert()
            if modules is None:
                return self._finish()
            self._close_deletions_of_removed_items(modules)
        self.install(modules, incoming=True)
        if remote and not self.machine.cloud and not self._checkout_deferred:
            self.push()   # A merge that waited on a file being written would only be refused as behind.
        self._record_mirrors(config_current)   # After the push: a definition this run published is not one only this computer has.
        self.mirrors_due = bool(network and config_current and self.run_mirrors and not self.machine.cloud and not self._checkout_deferred
                                and (self._mirror_plan[0] or (self.layout.state / "mirrors.json").exists()))
        if not self._history_failed:
            self.alerts.close("history")
        report = self._finish()
        if not self.defer_mirrors:
            self.run_pending_mirrors()
        return report

    def _record_mirrors(self, config_current: bool) -> None:
        """Decide which mirrors wait, and write the plan the pushes go by, while the sync lock is still held."""
        from . import mirrors
        if self._mirror_inputs is not None:
            plan, modules, effective, trees = self._mirror_inputs
            paused = (self._mirror_pauses(plan, modules, effective, trees) if config_current
                      else {spec.key: "waits, because the config repo could not be read" for spec in plan.mirrors})
            self._mirror_plan = (plan.mirrors, paused)
            mirrors.write_plan(self.layout, *self._mirror_plan)

    def run_pending_mirrors(self) -> None:
        """Push the copies of this run's mirrors. Each repository has its own lock, so this needs no sync lock."""
        if self.mirrors_due:
            from . import mirrors
            self.mirrors_due = False
            mirrors.run(self)

    def _mirror_pauses(self, plan: Plan, modules: List[Module], effective: List[Module], trees) -> Dict[str, str]:
        """Which mirrors wait, and why: this computer runs a definition that differs from the config repo's, for whatever
        reason (held, pinned, declined, or not yet pushed), so its commits would fight the other computers' ones."""
        from . import mirrors

        def definition(module, name: str):
            item = next((item for item in module.items if item.kind == "mirror" and item.name == name), None) if module else None
            return None if item is None else (mirrors.spec_for(module, item), module.requires, item.data)

        current = {module.name: module for module in modules}
        mine = {module.name: module for module in effective}
        paused: Dict[str, str] = {}
        for spec in plan.mirrors:
            name, _, item = spec.key.partition("/")
            module = current.get(name)
            wanted = definition(mine.get(name), item)
            same = spec.key not in trees and wanted == definition(module, item)
            unread = None
            if same and not module.local and (self.checkout / ".git").exists():
                try:
                    tracked = gitops.upstream(self.checkout)
                    commit = gitops.rev(self.checkout, tracked) if tracked else None
                    if commit:
                        found = self._module_at(module, commit)
                        same = bool(found) and definition(found[0], item) == wanted
                except gitops.GitError as error:
                    same, unread = False, error
            if unread is not None:
                paused[spec.key] = f"waits, because Git could not read the config repo's version of {spec.key}: {unread}{gitops.retry_note(unread)}"
            elif not same:
                paused[spec.key] = f"waits, because this computer keeps an earlier version of {spec.key}, or has one the config repo does not"
        return paused

    def _current_head(self) -> Optional[str]:
        """The checkout's commit; None without a checkout or a first commit. Raises gitops.GitReadError."""
        return gitops.head(self.checkout) if (self.checkout / ".git").exists() else None

    def _history_unread(self, error: gitops.GitError, outcome: str = "this machine keeps everything as installed for now") -> None:
        """Report that Git failed to read the config repo, and what this run leaves undone because of it."""
        self._history_failed = True
        message = f"agent-kit-sync could not read the config repo, so {outcome}. {error}{gitops.retry_note(error)}"
        self.alerts.raise_("history", message, "agent-kit-sync status")
        if message not in self.report.errors:
            self.report.errors.append(message)

    def _checkout_unfinished(self) -> bool:
        """True while the run must leave the checkout alone: an operation in it is unfinished, a file is
        unmerged, or HEAD is detached, with the unfinished-merge alert raised, or Git cannot say, which is reported.

        A person may be resolving it, and its files may hold conflict markers, so the run leaves the
        checkout as it is and neither commits, merges, installs, nor pushes from it.
        """
        try:
            return self._report_unfinished(gitops.unfinished(self.checkout))
        except gitops.GitReadError as error:
            self._history_unread(error, STATE_UNREAD)
            return True

    def _report_unfinished(self, state: Optional[str]) -> bool:
        """Raise the unfinished-merge alert for a state gitops.unfinished found; False for none."""
        if state is None:
            return False
        message = gitops.unfinished_advice(self.checkout, state) + " Until then, agent-kit-sync does not commit, merge, install, or push."
        self.alerts.raise_("unfinished-merge", message, "agent-kit-sync status")
        if message not in self.report.errors:
            self.report.errors.append(message)
        return True

    def _abort_own_merge(self) -> bool:
        """Abort the merge this run started; True when Git did. A merge still there afterwards is reported."""
        try:
            aborted = gitops.run(self.checkout, "merge", "--abort", check=False).returncode == 0
        except (gitops.GitError, OSError):
            aborted = False
        self._checkout_unfinished()
        return aborted

    def _check_hand_finished_merge(self) -> None:
        """Give back the module.toml entry of each file kept over a deletion by a merge that a sync
        started and a person finished, as after the sync was killed.

        Git merges the manifest without the deleted item's entry, and the sync that adds it back may
        not have reached the file, so the item would be gone and the next install would remove its
        installed copies. Raises gitops.GitReadError, and a later sync checks again.
        """
        own = OwnMerge(self.layout)
        noted = own.pending()
        if not noted:
            return
        local, remote = noted["local"], noted["remote"]
        head = gitops.head(self.checkout)
        if head is None or gitops.rev(self.checkout, local) is None or gitops.rev(self.checkout, remote) is None \
                or not gitops.is_ancestor(self.checkout, remote, head):
            own.finish()  # The merge was canceled, or never made.
            return
        base = gitops.merge_base(self.checkout, local, remote)
        ours = gitops.changes(self.checkout, base, local) if base else {}
        theirs = gitops.changes(self.checkout, base, remote) if base else {}
        kept = []
        for path in sorted(set(ours) & set(theirs)):
            parts = PurePosixPath(path).parts
            if {ours[path], theirs[path]} in ({"D", "M"}, {"D", "T"}) and len(parts) > 2 and parts[0] == "modules" \
                    and (self.checkout / path).is_file():
                kept.append((path, parts[1], "/".join(parts[2:])))
        manifests = {f"modules/{module}/module.toml" for _path, module, _rel in kept}
        for rel in sorted(manifests | ({"kit.toml"} if kept else set())):
            try:
                toml.loads((read_or_none(self.checkout / rel) or b"").decode("utf-8"))
            except (UnicodeDecodeError, toml.TOMLDecodeError):
                return  # Loading the config repo reports it; the files are checked once it is corrected.
        clean = not gitops.status_entries(self.checkout)
        written: Dict[str, Optional[bytes]] = {}
        restored = [path for path, module, rel in kept if self._restore_manifest_entries(module, local, remote, written, covering=rel)]
        if written and clean:  # Otherwise they are committed, after the checks, with what else is uncommitted.
            gitops.commit_all(self.checkout, "Keep the entries of files a merge kept", self.machine.git_identity, paths=sorted(written))
        for path in restored:
            self.alerts.raise_(f"kept:{path}", f"{path} was deleted on one machine and edited on the other, and a merge a sync started "
                               "was finished by hand with the file kept. Its missing entry was added back, so the item stays.", "agent-kit-sync status")
        own.finish()

    def _close_deletions_of_removed_items(self, modules: List[Module]) -> None:
        """Close each held deletion of an item the merged config repo no longer has. The item's index
        entries stay, so install removes its blocks and copies as for any item deleted upstream."""
        existing = {item.key for module in modules for item in module.items}
        closed = [entry for entry in self.held.all() if entry["kind"] == "deletion" and entry.get("item_key") not in existing]
        for entry in closed:
            self.held.remove(entry["id"])
            self.index.items.get(entry["item_key"], {}).pop("frozen", None)
            self.report.held = [identifier for identifier in self.report.held if identifier != entry["id"]]
        if closed and not any(entry["kind"] == "deletion" for entry in self.held.all()):
            self.alerts.close("deletions")

    def _load_or_alert(self, recover_from_remote: bool = False) -> Optional[List[Module]]:
        try:
            _inventory, modules = self.load_modules()
        except ConfigError as error:
            if recover_from_remote:
                self._fetched_for_recovery = True
                self.merge_remote()
                return None if self._checkout_unfinished() else self._load_or_alert()
            self.alerts.raise_("config", f"agent-kit-sync cannot read the config repo: {error}", "agent-kit-sync status")
            self.report.errors.append(str(error))
            return None
        self.alerts.close("config")
        self.alerts.close("status-directory-migration")
        return modules

    def _finish(self) -> Report:
        self.refresh_signatures()
        self.index.save()
        self.record.data["edits"] = sorted(set(self.report.edits))
        self.record.save()
        self._prune_own_versions()
        return self.report

    def _prune_own_versions(self) -> None:
        """Delete the refs of own versions nothing names any more: no item, pin, or kept run record."""
        if not (self.checkout / ".git").exists():
            return
        try:
            if gitops.unfinished(self.checkout) is not None:
                return
            keep = {value for info in self.index.items.values() for value in (info.get("commit"), info.get("own")) if value}
            overrides = toml.load_file(self.layout.machine_file).get("overrides", {}) if self.layout.machine_file.is_file() else {}
            keep |= {entry.get("commit") for entry in overrides.values() if isinstance(entry, dict) and entry.get("commit")}
            runs = self.layout.state / "runs"
            for folder in runs.iterdir() if runs.is_dir() else ():
                try:
                    data = json.loads((folder / "record.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                keep |= set((data.get("incoming") or {}).values()) if isinstance(data, dict) else set()
            keep |= set(self.record.data.get("incoming", {}).values())
            gitops.prune_local_refs(self.checkout, keep)
        except (gitops.GitError, OSError, ValueError, toml.TOMLDecodeError):
            pass  # A ref left behind only keeps a commit; the next run tries again.

    def refresh_signatures(self) -> None:
        """Save each installed copy's size and modification time, which the dispatcher compares cheaply."""
        for copy_key, entry in self.index.copies.items():
            before = stat_signature(entry["path"])
            try:
                current = read_or_none(Path(entry["path"]))
            except OSError:
                if not entry.get("project_root"):
                    raise
                current = None   # A checkout that cannot be read now.
            same = current is not None and (sha256(current) == entry["hash"] or self._line_breaks_only(copy_key, entry, current))
            # A save between the read and the stat would give the edited file the signature of the one
            # read, and the dispatcher would not start a sync for it.
            after = stat_signature(entry["path"]) if same else None
            entry["sig"] = after if after is not None and after == before else None

    # ------------------------------------------------------------ crash recovery

    def recover(self) -> None:
        pending = self.journal.pending()
        if not pending:
            return
        for entry in pending.get("entries", []):
            project_root = entry.get("project_root") or entry.get("index", {}).get("project_root")
            if project_root and not project_skills.safe_path(Path(project_root), Path(entry["path"]), self._tracked):
                continue
            if project_root and os.path.lexists(entry["path"]) and not Path(entry["path"]).is_file():
                continue
            if project_root and not entry.get("remove"):
                previous = self.index.copies.get(entry.get("copy_key"), {})
                incoming = entry.get("index", {})
                # Matching bytes establish an update only when the prior index proves ownership.
                if (not entry.get("previous_hash") or previous.get("hash") != entry["previous_hash"]
                        or previous.get("path") != incoming.get("path")
                        or previous.get("project_root") != incoming.get("project_root")
                        or previous.get("item_key") != incoming.get("item_key")
                        or not project_skills.safe_path(Path(project_root), Path(previous.get("path", "")), self._tracked)
                        or real(Path(previous["path"])) != real(Path(entry["path"]))):
                    current = read_or_none(Path(entry["path"]))
                    if current is not None and sha256(current) == entry["hash"]:
                        self._recovered.add(f"project-skill:{entry['copy_key']}")
                        self.alerts.raise_(f"project-skill:{entry['copy_key']}", f"An interrupted sync left {entry['path']} with unconfirmed ownership. agent-kit-sync left it alone. Inspect the file and move or remove it before syncing again.", "agent-kit-sync status", root=str(entry.get("main_root") or incoming.get("main_root") or project_root))
                    continue
            current = read_or_none(Path(entry["path"]))
            if entry.get("remove"):
                self._recover_removal(entry, current)
                continue
            if current is not None and sha256(current) == entry["hash"] and entry.get("blocks") is not None:
                # An instruction file was written but the index was not: adopt the written blocks.
                try:
                    present = sections.extract(current.decode("utf-8"))
                except (sections.MarkerError, UnicodeDecodeError):
                    present = {}
                for block_key, block_hash in entry["blocks"].items():
                    record = self.index.blocks.get(block_key)   # A key from an earlier version is on no record.
                    if record is None or record["key"] not in present:
                        continue
                    key = record["key"]
                    # A file saved with Windows line breaks gets its blocks written the same way; see _write_sections.
                    content = same_line_breaks(present[key].encode("utf-8"), b"").decode("utf-8")
                    if sha256(content.encode("utf-8")) == block_hash:
                        self.index.blocks[block_key]["hash"] = block_hash
                        self.index.blocks[block_key]["content"] = content
            if entry.get("blocks") is not None:
                # Blocks the run was removing from this machine: once they are gone from the file, the
                # index must not keep them, or the next run reads them as deletions for every machine.
                try:
                    present = sections.extract(current.decode("utf-8")) if current is not None else {}
                except (sections.MarkerError, UnicodeDecodeError):
                    present = None
                for block_key in entry.get("removed", []) if present is not None else []:
                    record = self.index.blocks.get(block_key)
                    if record is not None and record["key"] not in present:
                        self.index.blocks.pop(block_key, None)
                continue
            if current is not None and sha256(current) == entry["hash"] and entry.get("copy_key"):
                index_entry = entry["index"]
                self.index.copies[entry["copy_key"]] = index_entry
                if entry.get("rendered") is not None:
                    atomic_write(self.index.rendered_path(entry["copy_key"]), current)
        self.index.save()
        self.journal.finish()

    def _recover_removal(self, entry: dict, current: Optional[bytes]) -> None:
        """Finish a removal a run had started: drop the copy from the index once its file is gone,
        and put back the user's own file that the copy had replaced."""
        copy_key = entry["copy_key"]
        if copy_key not in self.index.copies:
            return
        backup = Path(entry["backup"]) if entry.get("backup") else None
        if current is None:
            if backup is not None and backup.exists():
                atomic_write(Path(entry["path"]), backup.read_bytes())
                backup.unlink()
            self.index.drop_copy(copy_key)
        elif backup is not None and not backup.exists():
            self.index.drop_copy(copy_key)  # The user's file was put back and its backup deleted, the removal's last step.
        elif backup is not None and sha256(current) == entry["restored"]:
            # The file holds what the backup does, whether or not the copy was removed first: finish the removal.
            backup.unlink()
            self.index.drop_copy(copy_key)

    # ------------------------------------------------------------ finding local edits

    def forced(self, item_key: str) -> bool:
        return bool(self.index.items.get(item_key, {}).get("force"))

    def _disabled_here(self, item_key: str) -> bool:
        return any(self.machine.overrides.get(key, {}).get("kind") == "disable" for key in (item_key.split("/", 1)[0], item_key))

    def frozen(self, item_key: str) -> bool:
        if item_key in self._carry_unanswered:
            return True   # Its edited copies stay as they are until a sync can carry the edit back.
        info = self.index.items.get(item_key, {})
        frozen = info.get("frozen")
        if frozen and self.held.find(frozen) is None:
            info.pop("frozen", None)
            return False
        return bool(frozen)

    def find_local_changes(self, modules: List[Module]) -> List[LocalChange]:
        known = {module.name: module for module in modules}
        runtimes: Optional[Dict[str, bool]] = None
        changes: List[LocalChange] = []
        for copy_key, entry in sorted(self.index.copies.items()):
            item_key = entry["item_key"]
            if self.frozen(item_key) or self.forced(item_key):
                continue
            if entry.get("scoped") or entry.get("project_root"):
                continue  # Both are output-only. Project skill edits remain in the checkout.
            path = Path(entry["path"])
            if entry.get("fixed_place"):
                module_obj, item_obj = self._module_item(modules, item_key)
                if runtimes is None:
                    runtimes = runtimes_available()
                if self._disabled_here(item_key) or module_obj is None or item_obj is None or module_applies(module_obj, self.machine, runtimes) is not None:
                    continue  # Retired locally: let _remove_stale remove unmodified copies and keep edited ones.
                if os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
                    continue  # A folder or link in the file's place is not a local edit or deletion to carry back.
            current = read_or_none(path)
            module, item = item_key.split("/", 1)
            if current is None and entry.get("fixed_place") and not path.parent.is_dir():
                # Its folder is gone (a moved or unmounted projects folder), so nobody deleted the file. Forget the copy:
                # the plan then writes the file again where the projects folder is now, checking for a collision there.
                self.index.drop_copy(copy_key)
                continue
            if current is None:
                if not self._disabled_here(item_key):  # Install removes a disabled item's copies; a missing one is no deletion.
                    changes.append(LocalChange("delete", item_key, module, item, entry["app"], copy_key, path))
            elif sha256(current) != entry["hash"]:
                found = sha256(current)
                if entry.get("render_kind", "copy") != "copy":
                    current = same_line_breaks(current, self.index.rendered(copy_key))
                    if sha256(current) == entry["hash"]:
                        continue  # Only the line breaks changed, as an editor on Windows may do; nothing to carry back.
                changes.append(LocalChange("edit", item_key, module, item, entry["app"], copy_key, path, current, found))
        changes += self._new_skill_files(known)
        # Decided from the files on disk, not from the index: a block the index does not record still counts.
        present: Dict[str, Set[str]] = {}   # item key: the apps whose file has the section's block
        unsure: Dict[str, Set[str]] = {}    # item key: the apps whose file has unpaired markers, so may have it
        for app, path in self._instruction_paths().items():
            text = read_or_none(path)
            try:
                blocks = sections.extract(text.decode("utf-8")) if text is not None else {}
            except sections.MarkerError as error:
                self.alerts.raise_(f"markers:{app}", f"The agent-kit-sync markers in {path} do not pair up: {error}. Fix the markers by hand.", "agent-kit-sync status")
                named = {entry["item_key"] for entry in self._blocks_of(app, path).values()}
                for item_key in named | sections.marker_keys(text.decode("utf-8", errors="replace")):
                    unsure.setdefault(item_key, set()).add(app)
                continue
            self.alerts.close(f"markers:{app}")
            for key in blocks:  # A block's marker key is its section's item key.
                present.setdefault(key, set()).add(app)
            for block_key, entry in sorted(self._blocks_of(app, path).items()):
                if self.frozen(entry["item_key"]) or self.forced(entry["item_key"]):
                    continue
                module, item = entry["item_key"].split("/", 1)
                if entry["key"] not in blocks:
                    if text is not None and not self._disabled_here(entry["item_key"]):
                        changes.append(LocalChange("section-delete", entry["item_key"], module, item, app, block_key, path))
                    continue
                if sha256(blocks[entry["key"]].encode("utf-8")) != entry["hash"]:
                    block = same_line_breaks(blocks[entry["key"]].encode("utf-8"), entry.get("content", "").encode("utf-8"))
                    if sha256(block) != entry["hash"]:
                        changes.append(LocalChange("section-edit", entry["item_key"], module, item, app, block_key, path, block,
                                                   sha256(blocks[entry["key"]].encode("utf-8"))))
        self._rule_files_present(present)
        for setting_key, entry in sorted(self.index.settings.items()):
            if entry.get("force") or (entry.get("held") and self.held.find(entry["held"])):
                continue
            path = Path(entry["path"])
            try:
                current = settings.read_value(path, entry["key"])
            except settings.SettingsError:
                continue
            written = entry.get("written", settings.MISSING)
            if current is settings.MISSING and "written" not in entry:
                continue
            if entry.get("mode") == "contains":
                wanted = entry.get("value") or []
                if current is not settings.MISSING and settings.satisfied(current, wanted, "contains"):
                    continue  # Other software or the user added entries; that is not a change to the synced ones.
            if json.dumps(current, sort_keys=True, default=str) != json.dumps(written, sort_keys=True, default=str):
                module, item = entry["item_key"].split("/", 1)
                change = LocalChange("setting", entry["item_key"], module, item, entry["app"], setting_key, path)
                change.new = json.dumps(None if current is settings.MISSING else current).encode("utf-8")
                changes.append(change)
        return self._guard_deletions(changes, known, present, unsure)

    def _instruction_paths(self) -> Dict[str, Path]:
        return {app: self.machine.app_homes[app] / name for app, name in INSTRUCTION_FILES.items() if app in self.machine.apps}

    def _blocks_of(self, app: str, path: Path) -> Dict[str, dict]:
        """The records of the section blocks the tool wrote into one instruction file.

        A file is compared only with what was written into that file. One machine can see two folders
        for an app, such as another CODEX_HOME, and a record of the other folder's file says nothing here.
        """
        where = str(real(path))
        return {key: entry for key, entry in self.index.blocks.items() if entry["app"] == app and entry["path"] == where}

    def _current_blocks(self) -> Dict[str, dict]:
        """The records of the blocks in the instruction files this run reads."""
        return {key: entry for app, path in self._instruction_paths().items() for key, entry in self._blocks_of(app, path).items()}

    def _block_record(self, block: SectionBlock, path: Path) -> dict:
        return {"app": block.app, "path": str(real(path)), "key": block.key, "item_key": f"{block.module}/{block.item}", "source_rel": block.source_rel,
                "hash": sha256(block.content.encode("utf-8")), "content": block.content, "local": block.local}

    @staticmethod
    def _as_recorded(entry: dict, text: str) -> bool:
        """Whether a block holds the text a record says was written, apart from its line breaks."""
        found, written = text.encode("utf-8"), entry.get("content", "").encode("utf-8")
        return entry["hash"] in (sha256(found), sha256(same_line_breaks(found, written)))

    def _adopt_legacy_blocks(self, app: str, path: Path, present: Dict[str, str]) -> None:
        """Record, for this file, each block an earlier version recorded that the file still holds as written.

        That version kept one record per app, whichever of its files it wrote last. A file whose block is
        not that text may never have held it, so it has no record yet; see _settle_legacy_blocks. A record
        adopted once stays in `legacy_blocks`, marked consumed, so no other file adopts it too.
        """
        for entry in self.index.legacy_blocks.values():
            text = present.get(entry["key"])
            if entry["app"] == app and text is not None and not entry.get("consumed") and self._as_recorded(entry, text):
                record = {name: value for name, value in entry.items() if name != "consumed"}
                self.index.blocks[self.index.block_key(app, path, entry["key"])] = dict(record, path=str(real(path)))
                entry["consumed"] = True

    def _legacy_blocks_of(self, app: str) -> List[dict]:
        return [entry for entry in self.index.legacy_blocks.values() if entry["app"] == app]

    def _hold_unrecorded_blocks(self, app: str, path: Path, present: Dict[str, str], desired: Dict[str, str]) -> None:
        """Save, before anything is written, the text an earlier version's record cannot vouch for.

        A block with no record of this file is written over, as it is anywhere, and a block of a section
        the config repo no longer has is removed. Text that is neither the earlier record's nor what is
        written may be a hand edit made before the update, or text another folder left; it is not carried
        back, and it is saved in a held change so the choice is the person's. Text the person already
        discarded is not saved again.
        """
        own = {entry["key"] for entry in self._blocks_of(app, path).values()}
        for entry in self._legacy_blocks_of(app):
            key, text = entry["key"], present.get(entry["key"])
            if text is None or key in own or self.restoring or self._as_recorded(entry, text):
                continue
            wanted = desired[key].encode("utf-8") if key in desired else None
            found = same_line_breaks(text.encode("utf-8"), wanted if wanted is not None else entry.get("content", "").encode("utf-8"))
            if found != wanted and sha256(found) not in entry.get("discarded", []):
                self._hold_unrecorded_text(app, path, entry["item_key"], key, found, removed=wanted is None)

    def _consume_legacy_blocks(self, app: str) -> None:
        """Mark this app's earlier records used. They stay, so every other folder of the app is judged the same way."""
        for entry in self._legacy_blocks_of(app):
            entry["consumed"] = True

    def _hold_unrecorded_text(self, app: str, path: Path, item_key: str, key: str, found: bytes, removed: bool = False) -> None:
        block_key = self.index.block_key(app, path, key)
        record = {"key": block_key, "app": app, "path": str(path), "block": True}
        record.update(saved_edit(record, found, sha256(found)))
        why = "It may be an edit made before this version of agent-kit-sync, or text left by another folder of the same app, so it was not carried back. "
        if removed:
            summary = (f"The block of {item_key} in {path}, which the config repo no longer has, held text that differs from what agent-kit-sync last wrote. "
                       + why + "The block was removed and the old text is saved here. discard drops the saved text.")
        else:
            summary = (f"The block of {item_key} in {path} held text that is neither what agent-kit-sync last wrote nor what the config repo has now. "
                       + why + "The config repo's text was written over it and the old text is saved here. discard keeps the config repo's text; "
                       "use-this puts the saved text back into that block, for the next sync to carry back.")
        entry = self.held.add(f"edit-conflict:{block_key}:{record['name']}", "edit-conflict", summary, ["discard"] if removed else ["discard", "use-this"],
                              {record["name"]: found}, item_key=item_key, copies=[record], unrecorded=True, removed=removed)
        self.report.held.append(entry["id"])
        self.alerts.raise_(f"edit-conflict:{item_key}", f"agent-kit-sync saved text of {item_key} that it could not tell from an edit. {summary}", "agent-kit-sync held", waiting=True)

    def _rule_folders(self) -> Dict[str, Path]:
        """The folders of Cursor's, Antigravity's, and Kiro's rule files, for the apps this machine has."""
        folders = {"cursor": Path.home() / ".cursor" / "rules",   # The folder Cursor reads; it has no setting to move it.
                   "antigravity": antigravity_plugin_dir(self.machine.app_homes.get("antigravity") or default_app_home("antigravity")) / "rules",
                   "kiro": (self.machine.app_homes.get("kiro") or default_app_home("kiro")) / "steering"}
        return {app: folder for app, folder in folders.items() if app in self.machine.apps}

    def _rule_files_present(self, present: Dict[str, Set[str]]) -> None:
        """Add to `present` each app whose rule file for a section is on disk with agent-kit-sync's marker.
        Rule files are never carried back, and a lost one is written again, so a rule file only ever
        counts as a copy that still has its section."""
        from . import antigravity_rules, cursor_rules
        for app, folder in self._rule_folders().items():
            for module, item in (cursor_rules if app == "cursor" else antigravity_rules).owners(folder):   # Kiro's files carry the same names and markers.
                present.setdefault(f"{module}/{item}", set()).add(app)

    def _skill_folders(self, modules: Dict[str, Module]) -> Dict[Tuple[str, str, str], Path]:
        folders: Dict[Tuple[str, str, str], Path] = {}
        for copy_key, entry in self.index.copies.items():
            if entry.get("kind") != "skill" or entry.get("project_root"):
                continue
            rel = entry["source_rel"]
            module = modules.get(entry["item_key"].split("/", 1)[0])
            if module is None:
                continue
            item = next((i for i in module.of("skill") if i.key == entry["item_key"]), None)
            if item is None:
                continue
            base = item.data["dir"].rstrip("/")
            inner = rel[len(base) + 1:]
            root = Path(entry["path"])
            for _ in PurePosixPath(inner).parts:
                root = root.parent
            folders[(entry["app"], entry["item_key"], base)] = root
        return folders

    def _new_skill_files(self, modules: Dict[str, Module], roots=None) -> List[LocalChange]:
        """Files an agent added inside an installed skill folder."""
        found: List[LocalChange] = []
        folders = self._skill_folders(modules)
        indexed = {real(Path(entry["path"])) for entry in self.index.copies.values()}
        for (app, item_key, base), root in sorted(folders.items()):
            if roots is not None and (app, item_key, real(root)) not in roots:
                continue
            if self.frozen(item_key) or not root.is_dir():
                continue
            module_name = item_key.split("/", 1)[0]
            ignore = modules[module_name].ignore
            for rel, _x in Tree(root).files("", ignore):
                path = root / Path(*PurePosixPath(rel).parts)
                if real(path) not in indexed:
                    data = read_or_none(path)
                    if data is not None:
                        # The key the planner gives this file's copy, so the write step finds what was carried back.
                        found.append(LocalChange("added", item_key, module_name, item_key.split("/", 1)[1], app, f"{app}|{item_key}|{rel}", path, data,
                                                 sha256(data), f"{base}/{rel}"))
        return found

    def _guard_deletions(self, changes: List[LocalChange], modules: Dict[str, Module], present: Dict[str, Set[str]],
                         unsure: Dict[str, Set[str]]) -> List[LocalChange]:
        deleted_items = {change.item_key for change in changes if change.kind in ("delete", "section-delete")}
        vanished_apps = {
            app for app in self.machine.apps
            if not (antigravity_plugin_dir(self.machine.app_homes[app]) if app == "antigravity" else self.machine.app_homes[app]).is_dir()
        }
        guarded: Set[str] = set()
        if len(deleted_items) > DELETION_GUARD:
            guarded = deleted_items
            reason = f"{len(deleted_items)} items vanished in one run"
        else:
            guarded = {change.item_key for change in changes if change.kind in ("delete", "section-delete") and change.app in vanished_apps}
            reason = "an agent app's whole folder is missing"
        partial = self._partial_section_deletions(changes, modules, present, unsure)
        if not guarded and not partial:
            return changes
        for item_key in sorted(guarded | set(partial)):
            summary = partial.get(item_key) or f"{item_key} is missing on this machine, and {reason}, which usually means an app was removed or reset rather than a choice to delete it everywhere."
            module = modules.get(item_key.split("/", 1)[0])
            # An item that comes with agent-kit-sync itself has no config repo entry to delete.
            choices = ["restore", "disable-here"] if module is not None and module.source == "builtin" else ["restore", "delete-everywhere", "disable-here"]
            entry = self.held.add(f"deletion:{item_key}", "deletion", summary, choices, item_key=item_key)
            self.index.items.setdefault(item_key, {})["frozen"] = entry["id"]
            self.report.held.append(entry["id"])
        messages = []
        if guarded - set(partial):
            messages.append(f"agent-kit-sync held {len(guarded - set(partial))} deletions because {reason}.")
        if len(partial) == 1:
            messages.extend(f"agent-kit-sync held the deletion of {item_key}. {summary}" for item_key, summary in partial.items())
        elif partial:
            messages.append(f"agent-kit-sync held the deletion of {len(partial)} sections whose copy in one app on this machine is missing while another app's copy may still have them: {', '.join(sorted(partial))}.")
        self.alerts.raise_("deletions", " ".join(messages), "agent-kit-sync held", waiting=True)
        return [change for change in changes if change.item_key not in guarded and change.item_key not in partial]

    def _partial_section_deletions(self, changes: List[LocalChange], modules: Dict[str, Module], present: Dict[str, Set[str]],
                                   unsure: Dict[str, Set[str]]) -> Dict[str, str]:
        """Sections whose block is missing from an instruction file while another copy on this machine
        still has them, or may, with the summary of the held deletion for each.

        A section's copies on this machine are its marker blocks in CLAUDE.md and AGENTS.md and its
        Cursor and Antigravity rule files, for the apps this machine has and the module lists. Only a
        recorded block that is now missing counts as a deletion: rule files are never carried back,
        and a lost one is written again. Presence is read from the files on disk, never from the
        index, because `restore` forgets every block, so the index can lack a block that a file still
        has. `present` holds the apps whose readable file has the section's block or whose rule file
        exists, and `unsure` the apps whose instruction file has markers that do not pair up, when a
        marker names the section or the index records it there, since that file may still hold it; a missing file is not evidence that
        the section is there. A block deleted alongside an edit of the same section is left to the
        edit, which writes it back.
        """
        by_item: Dict[str, List[LocalChange]] = {}
        for change in changes:
            by_item.setdefault(change.item_key, []).append(change)
        held: Dict[str, str] = {}
        for item_key, group in sorted(by_item.items()):
            if any(change.kind != "section-delete" for change in group):
                continue
            module = modules.get(item_key.split("/", 1)[0])
            if module is None or module.source == "builtin" or item_key not in {i.key for i in module.items}:
                continue
            lost = {change.app for change in group}
            apps = self._installed_apps(module)
            kept = sorted(app for app in present.get(item_key, set()) - lost if app in apps)
            maybe = sorted(app for app in unsure.get(item_key, set()) - lost - set(kept) if app in apps)
            if not kept and not maybe:
                continue
            lost_text = " and ".join(f"{self._app_label(change.app)}'s {change.path}" for change in sorted(group, key=lambda c: c.app))
            others = []
            if kept:
                others.append(f"the {' and '.join(self._app_label(app) for app in kept)} " + ("copies on this machine still have it" if len(kept) > 1 else "copy on this machine still has it"))
            if maybe:
                others.append(f"the {' and '.join(self._app_label(app) for app in maybe)} copy may still have it, because the agent-kit-sync markers in its file do not pair up")
            held[item_key] = (f"The block of {item_key} is missing from {lost_text}, but {', and '.join(others)}. "
                              "Something may have rewritten that file; that is not a choice to delete the section everywhere.")
        return held

    # ------------------------------------------------------------ carrying edits back

    def _module_item(self, modules: List[Module], item_key: str) -> Tuple[Optional[Module], Optional[Item]]:
        name, item_name = item_key.split("/", 1)
        module = next((m for m in modules if m.name == name), None)
        if module is None:
            return None, None
        return module, next((i for i in module.items if i.name == item_name and i.kind != "setting"), None) or next((i for i in module.items if i.name == item_name), None)

    def carry_back(self, modules: List[Module], changes: List[LocalChange]) -> None:
        # The last edit written wins when two copies of one item were edited; the others are saved in held changes.
        by_item: Dict[str, List[LocalChange]] = {}
        for change in changes:
            by_item.setdefault(change.item_key, []).append(change)
        for item_key, item_changes in sorted(by_item.items()):
            module, item = self._module_item(modules, item_key)
            if module is None or item is None:
                continue
            try:
                self._carry_item(module, item, item_changes)
            except gitops.GitUnanswered as error:
                # Nothing is known about the edit, so there is nothing to hold or ask about, and this run treats
                # the item as frozen. The config repo is not written yet. This machine's override file for the item
                # may be already, and the sync that retries writes the same text to it.
                self._carry_unanswered.add(item_key)
                for change in item_changes:
                    self.carried.pop(change.copy_key, None)
                    self.carried_text.pop(change.copy_key, None)
                paths = " and ".join(sorted({str(change.path) for change in item_changes if change.path}))
                self.alerts.raise_(f"carry:{item_key}", _not_checked(paths or item_key, error), "agent-kit-sync status")
            except (render.RenderError, sections.MarkerError, settings.SettingsError, UnicodeDecodeError, gitops.GitReadError) as error:
                # A GitReadError: the version installed here could not be read, so the edit cannot be told
                # apart from a change to it that is not installed here.
                self._hold_edit(module, item, item_changes, f"agent-kit-sync could not carry this edit back exactly: {error}")

    def _carry_back_vault(self, modules: List[Module]) -> None:
        from . import vault
        res = vault.carry_back_vault(self.layout, self.machine, modules, self.index, self.held, self.alerts)
        self._vault_carried, self._vault_unchecked = set(res.encrypted), res.unanswered
        if res.encrypted:
            for key in res.encrypted:
                if key not in self.report.edits:
                    self.report.edits.append(key)
            self.index.save()
        for err in res.errors:
            if err not in self.report.errors:
                self.report.errors.append(err)

    def _carry_item(self, module: Module, item: Item, changes: List[LocalChange]) -> None:
        if module.source == "builtin":
            raise render.RenderError("this item comes with agent-kit-sync itself; put local changes in an override instead")
        for change in changes:
            if change.kind != "setting":
                # The copy as it was on disk when the change was found, which can differ from change.new in
                # its line breaks only. A later read could see an edit saved since, and treat it as carried.
                if change.found is not None:
                    self.carried[change.copy_key] = change.found
                else:
                    self.carried[change.copy_key] = sha256(change.new) if change.new is not None else None
                if change.new is not None:
                    self.carried_text[change.copy_key] = sha256(change.new)
        settings_changes = [c for c in changes if c.kind == "setting"]
        for change in settings_changes:
            self._hold_setting(module, item, change)
        changes = [c for c in changes if c.kind != "setting"]
        if not changes:
            return
        deletes = [c for c in changes if c.kind in ("delete", "section-delete")]
        edits = [c for c in changes if c.kind not in ("delete", "section-delete")]
        if item.kind == "section" and edits:
            deletes = []  # Another copy's edit wins over a deleted block, which install writes back with the edit.
        whole = self._deletes_whole_item(item, deletes, edits)
        if whole:
            reason = None if module.local else self._outgoing_deletion_hold(module, item)
            if reason:
                self._hold_edit(module, item, changes, reason, {}, outgoing=True, deletes_item=True)
                return
            self._delete_item(module, item)
            self.report.deletions.append(item.key)
            return
        tree = Tree(module.root)
        new_files: Dict[str, Optional[bytes]] = {}
        winners: List[LocalChange] = []
        others: List[Tuple[LocalChange, LocalChange]] = []   # (a change to the same source, the change that wins)
        by_source: Dict[str, List[LocalChange]] = {}
        for change in edits + deletes:
            source_rel = self._source_rel(change)
            by_source.setdefault(source_rel, []).append(change)
        for source_rel, group in by_source.items():
            group.sort(key=lambda c: (stat_signature(c.path) or [0, 0])[1] if c.path else 0)
            winner = group[-1]
            # Only the winner is carried back; each other change is compared with the result below.
            new_files[source_rel] = self._source_bytes(module, item, winner, tree, source_rel)
            winners.append(winner)
            others.extend((change, winner) for change in group[:-1])
        for change in winners:
            if change.kind in ("edit", "section-edit"):
                self._verify_render(module, item, change, new_files)
        conflicts = [(change, winner) for change, winner in others if not self._reproduced(module, item, change, winner, new_files)]
        base = installed_base(self.checkout, self.machine, self.index, module, item.key)
        if base is not None:
            moved = moved_sources(self.checkout, module, base, new_files, {rel: tree.read(rel) for rel in new_files})
            if moved:
                raise render.RenderError(f"the config repo changed {', '.join(moved)} since this machine installed {item.key}, and that change is not "
                                         "installed here, so this edit cannot be told apart from it")
        problems = self._check_sources(module, item, new_files, tree)
        if not problems and item.kind == "hook":
            problems = self._run_hook_tests(module, item, new_files)
        # Which of two differing copies a held edit's source files hold, for its summary.
        differing = "".join(f" The copies were edited differently; the source here holds the {self._app_label(winner.app)} edit of {rel}."
                            for rel, winner in sorted({self._source_rel(winner): winner for _change, winner in conflicts}.items()))
        if problems:
            self._hold_edit(module, item, changes, "This edit failed agent-kit-sync's checks: " + "; ".join(str(p) for p in problems[:5]) + differing, new_files)
            return
        if not module.local and self._outgoing_held(module, item, tree, new_files, changes):
            self._hold_edit(module, item, changes, "This machine's policy holds edits like this one before they leave it." + differing, new_files, outgoing=True)
            return
        for change, winner in conflicts:
            self._hold_conflict(item, change, winner)  # Saved before anything is written over the copy.
        for source_rel, data in new_files.items():
            target = module.root / Path(*PurePosixPath(source_rel).parts)
            if data is None:
                if target.exists():
                    target.unlink()
                    prune_empty_dirs(target.parent, module.root)
            else:
                atomic_write(target, data, executable=self._executable_for(changes, source_rel))
        for change in winners:
            if change.kind == "edit" and self.index.copies.get(change.copy_key, {}).get("fixed_place"):
                source_rel = self._source_rel(change)
                carried_data = new_files.get(source_rel)
                if carried_data is not None:
                    self._carried_fixed_source[change.copy_key] = (item.key, source_rel, carried_data)
        if base is not None:
            # The source files are written, so a failure here must not stop the carry-back; it is reported.
            alert = f"own-version:{item.key}"
            pin_key = pin_in_effect(self.machine, item.key)
            try:
                if record_own_version(self.layout, self.machine, self.index, module, item.key, base, new_files,
                                      {rel: self._executable_for(changes, rel) for rel in new_files}):
                    self._carried_from.setdefault(item.key, base)
                    self._own_built.add(item.key)
                self.alerts.close(alert)
                self.index.items.setdefault(item.key, {}).pop("own_alert", None)
            except gitops.GitError as error:
                after = (own_failure_text(item.key, pin_key, recorded=False) if pin_key else
                         "Until the config repo's version of the item installs here, a change from another machine to it is judged together "
                         "with this edit, so this machine may ask about the edit as if it came from another machine.")
                if error.code == -1 and not pin_key:   # Git ran past its time limit; a pinned item still needs the step above.
                    after = "Nothing needs repair: the next sync tries again to install the config repo's version, which holds the edit. " + after
                self.alerts.raise_(alert, f"agent-kit-sync could not record the version of {item.key} that this machine installs with its own edit: {error}. "
                                   "The edit is committed and pushed as usual. " + after, "agent-kit-sync status")
                # Open while this machine installs `base`, the version without the edit.
                self.index.items.setdefault(item.key, {})["own_alert"] = base
            except PinNotMoved as error:
                self.alerts.raise_(alert, f"agent-kit-sync could not move the pin of {error.key} in the machine file to the version with this machine's "
                                   f"edit to {item.key}: {error}. The edit is committed and pushed as usual. "
                                   + own_failure_text(item.key, error.key, recorded=True), "agent-kit-sync status")
                self.index.items.setdefault(item.key, {})["own_alert"] = base
        self.report.edits.append(item.key)

    def _reproduced(self, module: Module, item: Item, change: LocalChange, winner: LocalChange, new_files: Dict[str, Optional[bytes]]) -> bool:
        """True when carrying back `winner` also gives the copy `change` found: nothing of that change is lost."""
        if change.new is None or winner.new is None:
            return change.new is None and winner.new is None
        try:
            if change.kind == "added":
                return new_files.get(self._source_rel(change)) == change.new
            if change.kind == "section-edit":
                mine, theirs = sections.split_local(change.new.decode("utf-8")), sections.split_local(winner.new.decode("utf-8"))
                if (mine[0], mine[2]) != (theirs[0], theirs[2]):
                    return False  # This machine's own text around the section, which the source does not hold.
            else:
                kind = self.index.copies[change.copy_key]["render_kind"]
                if kind.startswith("override-replace-"):
                    return change.new == winner.new
                if kind.startswith("override-local-"):
                    if sections.unwrap_local(change.new.decode("utf-8"))[1:] != sections.unwrap_local(winner.new.decode("utf-8"))[1:]:
                        return False
            self._verify_render(module, item, change, new_files)
        except (render.RenderError, sections.MarkerError, UnicodeDecodeError, toml.TOMLDecodeError):
            return False
        return True

    def _saved_edits(self, changes: List[LocalChange]) -> Tuple[Dict[str, bytes], List[dict]]:
        """What a held change saves of each edited copy or block, and where each came from."""
        data: Dict[str, bytes] = {}
        records: List[dict] = []
        for change in sorted(changes, key=lambda c: c.copy_key):
            if change.kind == "setting":
                continue
            record = {"key": change.copy_key, "app": change.app, "path": str(change.path), "block": change.kind.startswith("section-")}
            if change.new is not None:
                record.update(saved_edit(record, change.new, change.found or sha256(change.new)))
                data[record["name"]] = change.new
            records.append(record)
        return data, records

    def _hold_conflict(self, item: Item, change: LocalChange, kept: LocalChange) -> None:
        """Hold what one copy held that carrying back another copy's edit does not."""
        data, records = self._saved_edits([change])
        mine, other = self._app_label(change.app), self._app_label(kept.app)
        if change.new is None:
            summary = (f"The {mine} copy {change.path} of {item.key} was deleted and the {other} copy was edited before a sync. "
                       "The edit was kept, so the deleted copy is written again. To delete it everywhere, delete it in every app.")
            choices = ["discard"]
        else:
            summary = (f"Two copies of {item.key} on this machine were edited differently before a sync. The {other} edit was kept; "
                       f"the {mine} edit of {change.path} is saved here. discard keeps the {other} edit; use-this puts the saved edit "
                       "back into that copy, for the next sync to carry back instead.")
            choices = ["discard", "use-this"]
        # Keyed by what is saved, so a later conflict in the same copy never replaces an edit saved before.
        key = f"edit-conflict:{change.copy_key}:{records[0].get('name', 'deleted')}"
        entry = self.held.add(key, "edit-conflict", summary, choices, data, item_key=item.key, copies=records)
        self.report.held.append(entry["id"])
        self.alerts.raise_(f"edit-conflict:{item.key}", f"agent-kit-sync kept one of two differing changes to copies of {item.key}. {summary}", "agent-kit-sync held", waiting=True)

    def _verify_render(self, module: Module, item: Item, change: LocalChange, new_files: Dict[str, Optional[bytes]]) -> None:
        """Raise RenderError unless rendering the carried-back source reproduces the edited copy exactly."""
        source_rel = self._source_rel(change)
        source = new_files.get(source_rel)
        if source is None:
            return
        if change.kind == "section-edit":
            entry = self.index.blocks[change.copy_key]
            values = values_for(self.layout, self.machine, module.name, change.app, self._hook_commands(module))
            _p, edited_base, _a = sections.split_local(change.new.decode("utf-8"))
            if render.render_text(source.decode("utf-8"), values).text != edited_base:
                raise render.RenderError("rendering the carried-back section does not reproduce the edit")
            self._renders_for_every_app(module, "text", source.decode("utf-8"))
            return
        entry = self.index.copies[change.copy_key]
        kind = entry["render_kind"]
        if kind == "local-agent-kiro":
            raise render.RenderError(KIRO_OVERRIDDEN)
        if kind.startswith("override-replace-"):
            return  # The edit went to this machine's replacement file; the config repo's version is unchanged.
        if kind.startswith("override-local-"):
            # Compare without this machine's own text, which went to its prepend and append files.
            kind = kind[len("override-local-"):]
            edited_text, _prepend, _append = sections.unwrap_local(change.new.decode("utf-8"))
            change = LocalChange(change.kind, change.item_key, change.module, change.item, change.app, change.copy_key, change.path, edited_text.encode("utf-8"))
        values = values_for(self.layout, self.machine, module.name, change.app, self._hook_commands(module))
        text = source.decode("utf-8") if kind != "copy" else None
        if kind == "copy":
            again = source
        elif kind == "text":
            again = render.render_text(text, values).text.encode("utf-8")
        elif kind == "agent-md":
            again = render.render_agent_md(text, change.app, values).text.encode("utf-8")
        elif kind == "agent-kiro":
            again = kiro_agents.render_agent_kiro(text, values).encode("utf-8")
            try:
                if json.loads(again.decode("utf-8")) == json.loads(change.new.decode("utf-8")):
                    again = change.new  # Same values; formatting differences in JSON do not matter.
            except ValueError:
                raise render.RenderError("the edited Kiro agent file is not valid JSON") from None
        else:
            again = render.render_agent_codex(text, values).encode("utf-8")
            if toml.loads(again.decode("utf-8")) == toml.loads(change.new.decode("utf-8")):
                again = change.new  # Same values; Codex reads TOML, so formatting differences do not matter.
        if again != change.new:
            raise render.RenderError("rendering the carried-back source does not reproduce the edited file exactly")
        if text is not None:
            header = item.kind in ("skill", "file") and source_rel.endswith(".md")
            self._renders_for_every_app(module, "text" if kind == "text" else "agent", text, header)

    def _renders_for_every_app(self, module: Module, kind: str, text: str, header: bool = False) -> None:
        """Raise RenderError unless the carried-back source still renders for every app the module installs to, such as a header Codex can hold."""
        from .paths import SUPPORTED_APPS
        for app in [app for app in module.apps if app in SUPPORTED_APPS]:
            values = values_for(self.layout, self.machine, module.name, app, self._hook_commands(module))
            try:
                if kind == "text":
                    render.render_text(text, values, header=header)
                elif app == "codex":
                    render.render_agent_codex(text, values)
                elif app == "kiro":
                    kiro_agents.render_agent_kiro(text, values)
                else:
                    render.render_agent_md(text, app, values)
            except kiro_agents.KiroRefused:
                continue  # Only Kiro's copy is left out; the next sync removes it and says why.
            except render.RenderError as error:
                raise render.RenderError(f"after this edit, the {self._app_label(app)} copy cannot be written: {error}") from None

    def _app_label(self, app: str) -> str:
        return {"claude": "Claude Code", "codex": "Codex", "cursor": "Cursor", "antigravity": "Antigravity", "kiro": "Kiro", "kit": "hook"}.get(app, app)

    def _executable_for(self, changes: List[LocalChange], source_rel: str) -> Optional[bool]:
        from .fsutil import is_executable
        for change in changes:
            if change.path is not None and self._source_rel(change) == source_rel and change.path.exists():
                return is_executable(change.path) or None
        return None

    def _source_rel(self, change: LocalChange) -> str:
        if change.kind in ("section-edit", "section-delete"):
            return self.index.blocks[change.copy_key]["source_rel"]
        if change.kind == "added":
            return change.source
        return self.index.copies[change.copy_key]["source_rel"]

    def _deletes_whole_item(self, item: Item, deletes: List[LocalChange], edits: List[LocalChange]) -> bool:
        if not deletes or edits:
            return False
        if item.kind == "section":
            return True
        if item.kind == "skill":
            # The whole skill folder is gone in at least one app.
            apps = {d.app for d in deletes}
            for app in apps:
                entries = [e for e in self.index.copies.values() if e["item_key"] == item.key and e["app"] == app]
                if entries and all(read_or_none(Path(e["path"])) is None for e in entries):
                    return True
            return False
        return item.kind in ("agent", "hook", "file") and any(
            self.index.copies[d.copy_key]["source_rel"] == item.data.get("file", item.data.get("path")) for d in deletes if d.copy_key in self.index.copies)

    def _source_bytes(self, module: Module, item: Item, change: LocalChange, tree: Tree, source_rel: str) -> Optional[bytes]:
        if change.kind in ("delete", "section-delete"):
            return None
        source = tree.read(source_rel)
        if change.kind == "added":
            return change.new
        if change.kind == "section-edit":
            entry = self.index.blocks[change.copy_key]
            old_render = entry["content"]
            edited = change.new.decode("utf-8")
            prepend, edited_base, append = sections.split_local(edited)
            self._update_local_text(module.name, item.name, prepend, append)
            _p, old_base, _a = sections.split_local(old_render)
            values = values_for(self.layout, self.machine, module.name, change.app, self._hook_commands(module))
            return self._carry_onto(module, item, change, source_rel, source,
                                    lambda text: render.carry_back_text(text, old_base, edited_base, values))
        entry = self.index.copies[change.copy_key]
        found = change   # With any local text of an override still around it, as _verify_render reads it.
        old_render = self.index.rendered(change.copy_key)
        if old_render is None or source is None:
            raise render.RenderError("the copy this edit started from is not on record")
        kind = entry["render_kind"]
        if kind == "local-agent-kiro":
            raise render.RenderError(KIRO_OVERRIDDEN)
        if kind.startswith("override-replace-"):
            self._write_override_file(module.name, item.name, "replace", change.new)
            return source  # The config repo's version is unchanged.
        if kind.startswith("override-local-"):
            kind = kind[len("override-local-"):]
            edited_text, prepend, append = sections.unwrap_local(change.new.decode("utf-8"))
            old_text, _p, _a = sections.unwrap_local(old_render.decode("utf-8"))
            self._update_local_text(module.name, item.name, prepend, append)
            change = LocalChange(change.kind, change.item_key, change.module, change.item, change.app, change.copy_key, change.path, edited_text.encode("utf-8"))
            old_render = old_text.encode("utf-8")
        values = values_for(self.layout, self.machine, module.name, change.app, self._hook_commands(module))
        if kind == "copy":
            if source != old_render and source != change.new:   # Equal to the edit: it is carried already.
                raise render.RenderError("the source changed since this copy was written")
            return change.new
        edited = change.new.decode("utf-8")
        if kind == "text":
            carry = lambda text: render.carry_back_text(text, old_render.decode("utf-8"), edited, values)
        elif kind == "agent-md":
            carry = lambda text: render.carry_back_agent_md(text, change.app, old_render.decode("utf-8"), edited, values)
        elif kind == "agent-codex":
            carry = lambda text: render.carry_back_agent_codex(text, old_render.decode("utf-8"), edited, values)
        elif kind == "agent-kiro":
            carry = lambda text: kiro_agents.carry_back_agent_kiro(text, old_render.decode("utf-8"), edited, values)
        else:
            raise render.RenderError(f"unknown copy kind {kind}")
        return self._carry_onto(module, item, found, source_rel, source, carry)

    def _carry_onto(self, module: Module, item: Item, change: LocalChange, source_rel: str, source: bytes,
                    carry: Callable[[str], str]) -> bytes:
        """The source with the edit carried onto it by `carry`, or as it is when it already holds the edit."""
        try:
            return carry(source.decode("utf-8")).encode("utf-8")
        except render.RenderError:
            if not self._already_carried(module, item, change, source_rel, source, carry):
                raise
            return source

    def _already_carried(self, module: Module, item: Item, change: LocalChange, source_rel: str, source: bytes,
                         carry: Callable[[str], str]) -> bool:
        """True when the source holds the edit already, as after a sync that wrote it there and failed
        before it wrote the copies.

        The source must render to the edited copy. For a config repo module it must also be the version
        this machine installs, which then records the edit, or what carrying the edit onto that version
        gives, because a source that only renders to this copy may hold, in lines another app's copy
        shows, a change this machine has not installed.
        """
        try:
            self._verify_render(module, item, change, {source_rel: source})
            if module.local:
                return True
            base = installed_base(self.checkout, self.machine, self.index, module, item.key)
            if base is None:
                return False
            installed = CommitTree(self.checkout, base, module.root.relative_to(self.checkout).as_posix()).read(source_rel)
            if installed is None:
                return False
            if _unix_breaks(installed) == _unix_breaks(source):
                return True
            return _unix_breaks(carry(installed.decode("utf-8")).encode("utf-8")) == _unix_breaks(source)
        except render.RenderError:
            return False

    def _write_override_file(self, module: str, item: str, kind: str, data: bytes) -> None:
        override = self.machine.overrides.get(f"{module}/{item}") or {}
        target = Path(override.get("file", ""))
        if not target.is_absolute():
            target = self.layout.root / target
        atomic_write(target, data)

    def _update_local_text(self, module: str, item: str, prepend: Optional[str], append: Optional[str]) -> None:
        for kind, text in (("prepend", prepend), ("append", append)):
            override = self.machine.overrides.get(f"{module}/{item}")
            if text is None or not override or override.get("kind") != kind or not override.get("file"):
                continue
            target = Path(override["file"])
            if not target.is_absolute():
                target = self.layout.root / target
            atomic_write(target, text.encode("utf-8"))

    def _hook_commands(self, module: Module) -> Dict[str, str]:
        """Commands for every hook an item in `module` can name with {{kit.hook}}.

        These are the hooks in the inventory and the ones installed here. A module in the
        config repo reaches other machines, so it can name only hooks from the config repo;
        a hook from a local module stays a plain command there, and the checks hold it.
        """
        from .plan import hook_command, hook_commands
        commands = {f"{h['module']}/{h['name']}": hook_command(self.layout, self.machine, h["module"], h["name"]) for h in self.index.hooks}
        commands.update(hook_commands(self.layout, self.machine, self.carry_modules))
        if module.local:
            return commands
        local = {m.name for m in self.carry_modules if m.local}
        if self.layout.local_modules.is_dir():
            local |= {folder.name for folder in self.layout.local_modules.iterdir() if folder.is_dir()}
        return {key: command for key, command in commands.items() if key.split("/", 1)[0] not in local}

    def _check_sources(self, module: Module, item: Item, new_files: Dict[str, Optional[bytes]], tree: Tree) -> List[checks.Finding]:
        problems: List[checks.Finding] = []
        templated = set()
        if item.kind in ("section", "agent"):
            templated = set(new_files)
        elif item.kind in ("skill", "file"):
            templated = set(item_templates(item))
        for source_rel, data in new_files.items():
            if data is None:
                continue
            old = tree.read(source_rel)
            header = item.kind == "agent" or (item.kind in ("skill", "file") and source_rel.endswith(".md") and source_rel in templated)
            problems += self.checker.file(source_rel, data, own=True, templated=source_rel in templated, header=header,
                                          added_lines=checks.added_line_numbers(old, data), systems=self.module_systems(module))
        return problems

    def _kept_version(self, module: Module, item: Item) -> Optional[Tuple[Item, Tree, Module]]:
        """The version of an item this machine keeps installing in place of the config repo's, because
        it is pinned or its change from the config repo waits here; None when the config repo's installs."""
        base = installed_base(self.checkout, self.machine, self.index, module, item.key)
        pin = self.machine.overrides.get(item.key) or self.machine.overrides.get(module.name)
        pinned = bool(pin and pin.get("kind") == "pin" and pin.get("commit"))
        waiting = any(entry.get("item_key") == item.key and entry["kind"] == "incoming" for entry in self.held.all())
        if base is None or not (pinned or waiting):
            return None
        return self._item_module_at(module, item.name, base)

    def _run_hook_tests(self, module: Module, item: Item, new_files: Dict[str, Optional[bytes]]) -> List[checks.Finding]:
        """Run a hook's tests against the files this machine would install with the edit applied."""
        import tempfile
        from .testing import SKIPPED, UNPLANNED, missing_tests, run_staged_tests
        missing = missing_tests(module, item)
        if missing:
            return [checks.Finding("module-tests", item.data.get("file", item.key), 0, missing)]
        if not item.data.get("tests"):
            return []
        # A change to the hook from the config repo that waits here, or a pin, keeps an earlier version
        # installed: the edit installs on top of that version, so the tests run against it.
        installing = self._kept_version(module, item)
        with tempfile.TemporaryDirectory(prefix="aks-module-") as tmp:
            copy_root = Path(tmp) / module.name
            shutil.copytree(module.root, copy_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
            if installing is not None:
                kept_item, kept_tree, kept_module = installing
                for rel in item_source_files(module, item, Tree(module.root)):
                    target = copy_root / Path(*PurePosixPath(rel).parts)
                    if target.exists():
                        target.unlink()
                for rel in item_source_files(kept_module, kept_item, kept_tree):
                    data = kept_tree.read(rel)
                    if data is not None:
                        atomic_write(copy_root / Path(*PurePosixPath(rel).parts), data, executable=kept_tree.executable(rel) or None)
            for rel, data in new_files.items():
                target = copy_root / Path(*PurePosixPath(rel).parts)
                if data is None:
                    if target.exists():
                        target.unlink()
                else:
                    atomic_write(target, data)
            try:
                edited = load_module(copy_root, module.name, module.local, module.source)
            except ConfigError as error:
                return [checks.Finding("module-tests", "module.toml", 0, str(error))]
            edited_item = next((i for i in edited.items if i.key == item.key), None)
            if edited_item is not None and installing is not None:
                edited_item = installing[0]  # Its module.toml entry as that version has it.
            if edited_item is None:
                return []  # The edit removes the hook, so there is nothing left to test.
            # Test against what this machine installs: an item held for approval here is left out, or kept
            # at the version this machine has, so a hook that needs it cannot be pushed to other machines.
            held = {e.get("item_key"): e["kind"] for e in self.held.all() if e["kind"] in ("new-item", "incoming")}
            items: List[Item] = []
            trees: Dict[str, Tree] = {}
            for other in edited.items:
                pin = self.machine.overrides.get(other.key) or self.machine.overrides.get(module.name)
                if other.key != item.key and pin and pin.get("kind") == "pin" and pin.get("commit"):
                    pinned = self._item_at(module, other.name, pin["commit"])
                    if pinned is not None:
                        items.append(pinned[0])
                        trees[other.key] = pinned[1]
                    continue
                kind = held.get(other.key) if other.key != item.key else None
                if kind is None:
                    items.append(edited_item if other.key == item.key else other)
                    continue
                info = self.index.items.get(other.key) or {}
                old = self._item_at(module, other.name, info["commit"]) if kind == "incoming" and info.get("commit") else None
                if old is not None:
                    items.append(old[0])
                    trees[other.key] = old[1]
            staged = Module(edited.name, edited.root, edited.local, edited.description, edited.apps, edited.requires, edited.ignore, items, edited.source, projects=edited.projects)
            others = [m for m in (getattr(self, "carry_modules", None) or []) if m.name != module.name]
            failure = run_staged_tests(self.layout, self.machine, staged, others + [staged], edited_item,
                                       lambda m, i: trees.get(i.key) or Tree(m.root))
            if failure == SKIPPED:
                failure = None  # The hook does not run here; each machine that installs it tests it first.
            elif failure == UNPLANNED:
                failure = "agent-kit-sync could not plan this module with the edit applied; run agent-kit-sync status"
            return [checks.Finding("module-tests", edited_item.data.get("file", item.key), 0, failure)] if failure else []

    def _needs_incoming_tests(self, module: Module, item: Item, tree: Tree) -> bool:
        """Whether a new or changed hook from the config repo must pass its tests here before it installs.

        A hook with no tests is refused, and so is one whose tests fail or cannot run on this machine.
        """
        return item.kind == "hook" and not module.local and getattr(tree, "commit", None) is None

    def _outgoing_held(self, module: Module, item: Item, tree: Tree, new_files: Dict[str, Optional[bytes]], changes: List[LocalChange]) -> bool:
        """Whether this machine's policy holds an edit before it leaves this machine.

        With `ask-code`, the edit is held when it changes code: the config checkout's files are
        compared with the files the edit writes, with the executable bit the write gives each.
        """
        policy = self.machine.policy.get("outgoing", "push")
        if policy == "ask":
            return True
        if policy == "ask-code":
            old_files = {rel: (tree.read(rel), tree.executable(rel)) for rel in new_files}
            written = {}
            for rel, data in new_files.items():
                old_data, old_executable = old_files[rel]
                # atomic_write keeps an existing file's bit unless the edited copy is executable.
                executable = bool(self._executable_for(changes, rel)) or (old_data is not None and old_executable)
                written[rel] = (data, executable if data is not None else False)
            return change_is_code(item.kind, old_files, written)
        return False

    def _outgoing_deletion_hold(self, module: Module, item: Item) -> Optional[str]:
        """Why this machine's policy holds the deletion of a whole item before it leaves this machine, or None."""
        policy = self.machine.policy.get("outgoing", "push")
        if policy == "ask":
            return "This machine's policy holds every edit, including deletions, before it leaves this machine."
        if policy == "ask-code" and item_is_code(module, item, Tree(module.root)):
            return "This machine's policy holds the deletion of an item that contains code, such as a hook or a script, before it leaves this machine."
        return None

    def _hold_edit(self, module: Module, item: Item, changes: List[LocalChange], summary: str, new_files: Optional[Dict[str, Optional[bytes]]] = None, outgoing: bool = False, deletes_item: bool = False) -> None:
        data = {}
        for number, (rel, blob) in enumerate(sorted((new_files or {}).items())):
            if blob is not None:
                data[f"{number}"] = blob
        files = {f"{number}": rel for number, (rel, _b) in enumerate(sorted((new_files or {}).items()))}
        # An entry that deletes the whole item says so, because it has no source files for approve to write.
        extra = {"deletes_item": True} if deletes_item else {}
        # Every edited copy is saved as it is, since resolving the entry may write over any of them.
        edited, extra["copies"] = self._saved_edits(changes)
        data.update(edited)
        if new_files:
            # Each source as it was when the edit was held, so approving it can refuse to write over a change since.
            extra["before"] = {rel: source_digest(Tree(module.root).read(rel)) for rel in new_files}
        entry = self.held.add(f"edit:{item.key}", "outgoing" if outgoing else "edit", summary, ["approve", "discard"] if outgoing else ["discard", "retry"], data, item_key=item.key, sources=files, deleted=[rel for rel, blob in (new_files or {}).items() if blob is None], **extra)
        self.index.items.setdefault(item.key, {})["frozen"] = entry["id"]
        self.report.held.append(entry["id"])
        what = "the deletion of" if deletes_item else "an edit to"
        self.alerts.raise_(f"held:{item.key}", f"agent-kit-sync held {what} {item.key}. {summary}", "agent-kit-sync held", waiting=True)

    def _hold_setting(self, module: Module, item: Item, change: LocalChange) -> None:
        entry = self.index.settings[change.copy_key]
        current = json.loads(change.new.decode("utf-8"))
        if change.copy_key in self.index.always_restore:
            entry["force"] = True
            return
        held = self.held.add(
            f"setting:{change.copy_key}", "setting",
            f"{entry['key']} in {self._app_label(entry['app'])}'s settings now holds {json.dumps(current)}, but agent-kit-sync last wrote {json.dumps(entry.get('written'))}. Another program or a person changed it.",
            ["keep-and-sync", "restore", "always-restore"], {"value": change.new}, item_key=item.key, setting_key=change.copy_key)
        entry["held"] = held["id"]
        self.report.held.append(held["id"])
        self.alerts.raise_(f"setting:{change.copy_key}", f"agent-kit-sync held a change to the setting {entry['key']}, which another program changed.", "agent-kit-sync held", waiting=True)

    def _delete_item(self, module: Module, item: Item) -> None:
        array = item.table
        manifest = module.root / "module.toml"
        text = manifest.read_text(encoding="utf-8")
        atomic_write(manifest, tomledit.remove_entry(text, array, item.name).encode("utf-8"))
        tree = Tree(module.root)
        for rel in item_source_files(module, item, tree):
            target = module.root / Path(*PurePosixPath(rel).parts)
            if target.exists():
                target.unlink()
                prune_empty_dirs(target.parent, module.root)
        if item.kind == "skill":
            folder = module.root / item.data["dir"]
            if folder.is_dir():
                shutil.rmtree(folder)

    # ------------------------------------------------------------ git

    def commit_local(self, message: str) -> None:
        """Commit changed files in the checkout that pass the checks; leave the rest uncommitted.

        Commits nothing while an operation is unfinished, a file is unmerged, or HEAD is detached. Raises gitops.GitReadError,
        with nothing set back or committed, when Git cannot read that, the commit, or a version the checks need.
        """
        if not (self.checkout / ".git").exists() or gitops.unfinished(self.checkout) is not None:
            return
        from .tree import ignored
        head = gitops.head(self.checkout)
        paths, failed = [], []
        earlier: Dict[str, Optional[bytes]] = {}   # path: its bytes at the commit before this one
        templated_paths, header_paths = self._templated_paths()
        systems = self._systems_by_module()
        unstaged: Dict[str, bool] = {}   # changed path: whether `git add` still has to stage it
        renamed: Dict[str, str] = {}     # new path of a rename: the path it was renamed from
        all_entries = gitops.status_entries(self.checkout)
        waiting, _staged = self._still_being_written([entry for entry in all_entries if not ignored(entry[1], ())], all_entries)
        self._note_waiting(waiting)
        for status, path, renamed_from in all_entries:
            if ignored(path, ()):
                # Never commit a cache or junk file; drop it from the checkout.
                if "?" in status:
                    (self.checkout / path).unlink()
                continue
            if path in waiting:
                continue
            # A change staged by hand, such as a `git rm`, can name a path that `git add` would not find.
            unstaged[path] = unstaged.get(path, False) or status[1] != " "
            if renamed_from:
                renamed[path] = renamed_from
        for path in unstaged:
            target = self.checkout / path
            data = read_or_none(target)
            if data is not None:
                old = earlier[path] = gitops.show(self.checkout, "HEAD", path) if head else None
                templated = path in templated_paths or (path.endswith(".md") and "/sections/" in path) or "/agents/" in path
                header = path in header_paths or ("/agents/" in path and path.endswith(".md"))
                parts = PurePosixPath(path).parts
                module_systems = systems.get(parts[1], checks.SYSTEMS) if len(parts) > 2 and parts[0] == "modules" else checks.SYSTEMS
                problems = self.checker.file(path, data, own=True, templated=templated, header=header, added_lines=checks.added_line_numbers(old, data), systems=module_systems)
                if problems:
                    failed.append((path, problems))
                    continue
            paths.append(path)
        test_failures, manifest_fixes = self._hook_test_failures(paths, head)
        for path, problems in test_failures:
            paths.remove(path)
            failed.append((path, problems))
        # Every version a file may be set back to is read before the first file is written.
        for path, _problems in failed:
            if path not in earlier:
                earlier[path] = gitops.show(self.checkout, "HEAD", path) if head else None
        for path, (fixed, names, problems) in manifest_fixes.items():
            # Only the failing hooks' entries go back to their last commit; the rest of module.toml is committed.
            target = self.checkout / path
            current = read_or_none(target)
            if current is not None:
                self._hold_checkout_file(path, f"The entries for {', '.join(names)} in {path} failed the checks, so they were set back: " + "; ".join(str(p) for p in problems[:3]), current, fixed)
            atomic_write(target, fixed)
            self.alerts.raise_(f"checkout:{path}", f"agent-kit-sync did not commit the entries for {', '.join(names)} in {path}, because they failed the checks: " + "; ".join(str(p) for p in problems[:3]) + ". They were set back to the last synced version.", "agent-kit-sync status")
        for path, problems in failed:
            # Save the failing file as a held change, then put it back to its last commit so it never blocks a later merge.
            data = read_or_none(self.checkout / path)
            committed = earlier[path]
            renamed_from = renamed.get(path)
            undone = f" Its rename from {renamed_from} was undone." if renamed_from else ""
            if data is not None:
                ending = "." + undone if undone else ""  # The list of problems ends without a period.
                self._hold_checkout_file(path, f"{path} was changed in the config repo checkout but failed the checks, so it was set back: " + "; ".join(str(p) for p in problems[:3]) + ending, data, committed)
            if committed is not None:
                gitops.run(self.checkout, "checkout", "HEAD", "--", path, check=False)
            else:
                # Never committed: unstage it if staged, then delete it.
                gitops.run(self.checkout, "rm", "-fq", "--cached", "--ignore-unmatch", "--", path, check=False)
                remove_file(self.checkout / path)
                prune_empty_dirs((self.checkout / path).parent, self.checkout)
            if renamed_from in paths and not os.path.lexists(self.checkout / renamed_from):
                # The whole rename goes back, so the removal of the earlier file is never committed alone.
                gitops.run(self.checkout, "checkout", "-q", "HEAD", "--", renamed_from)
                paths.remove(renamed_from)
            self.alerts.raise_(f"checkout:{path}", f"agent-kit-sync did not commit {path} in the config repo, because it failed the checks: " + "; ".join(str(p) for p in problems[:3]) + ". It was set back to the last synced version." + undone, "agent-kit-sync status")
        for path in [path for path in self.index.deferred if path not in waiting]:
            del self.index.deferred[path]   # Checked, or set back, or gone: it no longer waits.
        for path in paths:
            if path not in manifest_fixes:
                self.alerts.close(f"checkout:{path}")
        to_add = [path for path in paths if unstaged[path] or path in manifest_fixes]
        try:
            commit = gitops.commit_all(self.checkout, message, self.machine.git_identity, paths=to_add, staged=len(to_add) < len(paths))
        except gitops.GitReadError as error:
            # The commit is made and only its name could not be read, so nothing in it is recorded as own work.
            self._history_unread(error, "the changes this machine just committed are not recorded as its own work")
            return
        if commit:
            self.record.data["commits"].append(commit)
            for path in paths:
                # A deleted path keeps its hold, and so does a manifest, whose failing entries were just held.
                if path not in manifest_fixes and (self.checkout / path).is_file():
                    self._close_checkout_hold(path)
            for path in paths:
                parts = PurePosixPath(path).parts
                if len(parts) < 3 or parts[0] != "modules" or parts[2:] == ("module.toml",):
                    continue  # Only an item's own files can arrive before the manifest lists them.
                try:
                    committed = self._own_file_mark(commit, path)
                    before = self._own_file_mark(head, path) if head else None
                except gitops.GitReadError as error:
                    # Whether another machine wrote the file before is unknown, so it is not counted as this machine's own.
                    self.index.drop_own_file(path)
                    self.report.errors.append(f"agent-kit-sync could not tell whether {path} is this machine's own work, so a later change to it follows the policy: {error}")
                    continue
                if committed is None:
                    continue
                if before is None or self.index.own_files.get(path) == before:
                    self.index.own_files[path] = committed
                elif path in self.index.own_files:
                    # Built on a version this machine did not write, so the file is not wholly its own.
                    self.index.drop_own_file(path)
            self._approve_own_items(paths, head, commit)

    def _close_checkout_hold(self, path: str) -> None:
        """Remove the held change and alert for a checkout file that is now committed or has moved on."""
        key = f"checkout:{path}"
        held = self.held.by_key(key)
        if held is not None and held.get("kind") == "checkout-edit":
            self.held.remove(held["id"])
            self.report.held = [identifier for identifier in self.report.held if identifier != held["id"]]
            self.alerts.close(key)

    def _close_superseded_checkout_holds(self) -> None:
        """Remove each checkout-edit hold whose file is clean and now holds exactly the version the hold saved.

        That happens when another machine commits the finished file. A file at any other version keeps its
        hold, so a person's saved edit is never discarded. A hold made in this run stays. A Git read
        failure leaves the hold."""
        for held in self.held.all():
            if held.get("kind") != "checkout-edit" or not held.get("path") or held.get("time", 0) >= self._started:
                continue
            path = held["path"]
            try:
                if any(entry[1] == path for entry in gitops.status_entries(self.checkout)):
                    continue
                at_head = gitops.show(self.checkout, "HEAD", path)
            except gitops.GitReadError:
                continue
            if at_head is not None and at_head == self.held.blob(held, "ours"):
                self._close_checkout_hold(path)

    def _recently_written(self, path: str) -> bool:
        """Whether a checkout file changed within the settle window; a missing file did not.

        This reads only the modification time, so a file copied in with its original time kept looks settled.
        A time further ahead than the clock skew allowed is a settled file with a wrong clock, not one being written."""
        if self.settle_seconds <= 0:
            return False
        try:
            written = os.stat(self.checkout / path).st_mtime_ns
        except OSError:
            return False
        age = time.time_ns() - written
        return -CLOCK_SKEW_SECONDS * 1_000_000_000 <= age < self.settle_seconds * 1_000_000_000

    def _still_being_written(self, entries: List[Tuple[str, str, str]], everything: Optional[List[Tuple[str, str, str]]] = None) -> Tuple[Set[str], bool]:
        """Changed checkout paths a sync leaves alone this time, because a person or agent may still be writing them,
        and whether any of them is staged.

        Both sides of a rename wait together, so half of it is never committed or set back. A recent path
        that is also staged makes every changed path wait, since a commit would take the staged change. A path
        that has waited longer than CHECKOUT_DEFER_LIMIT_SECONDS is checked as usual; the time it first waited is
        kept in the index until it is committed, set back, settled, or gone. `everything` is the whole checkout
        status when `entries` is only part of it, so a path that left the status is forgotten whichever part is asked about."""
        now = time.time()
        recent = {path for _code, path, _from in entries if self._recently_written(path)}
        waited = self.index.deferred
        present = {path for _code, path, _from in (everything if everything is not None else entries)}
        asked = {path for _code, path, _from in entries}
        for path in [path for path in waited if path not in present or (path in asked and path not in recent)]:
            del waited[path]
        for path in sorted(recent):
            if now - waited.setdefault(path, now) > CHECKOUT_DEFER_LIMIT_SECONDS:
                recent.discard(path)
        if not recent:
            return set(), False
        if any(code[0] not in " ?" and path in recent for code, path, _from in entries):
            return {path for _code, path, _from in entries}, True
        for _code, path, renamed_from in entries:
            if renamed_from and (path in recent or renamed_from in recent):
                recent.update((path, renamed_from))
        return recent, False

    def _kit_file_changed(self) -> bool:
        """Whether kit.toml differs from its committed version in the checkout, which a file still being written does."""
        if not (self.checkout / ".git").exists():
            return False
        try:
            return any(path == "kit.toml" for _code, path, _from in gitops.status_entries(self.checkout))
        except gitops.GitReadError:
            return False   # Unknown: report its problems rather than hide them.

    def _kit_file_waiting(self) -> bool:
        """Whether kit.toml, which every load of the modules and the policy reads, is still being written.

        If so the run reads nothing from the checkout and installs nothing, and says so once."""
        if not (self.checkout / ".git").exists():
            return False
        try:
            everything = gitops.status_entries(self.checkout)
        except gitops.GitReadError:
            return False   # The checkout's state is reported where it is read next.
        waiting, _staged = self._still_being_written([entry for entry in everything if entry[1] == "kit.toml"], everything)
        if not waiting:
            return False
        if "kit.toml" not in self._noted_waiting:
            self._noted_waiting.add("kit.toml")
            self.report.notes.append("kit.toml is still being written, so nothing was read from the config repo or installed this time.")
        return True

    def _note_waiting(self, waiting: Set[str]) -> None:
        """Report each path that waits, once a sync, and remember them for the install."""
        self._waiting_paths |= waiting
        for path in sorted(waiting - self._noted_waiting):
            self.report.notes.append(f"{path} is still being written, so it waits for the next sync.")
        self._noted_waiting |= waiting

    def _modules_with_waiting_files(self) -> Set[str]:
        """Modules with a file left alone this run; they stay as installed, so a file that was not checked never installs."""
        return {PurePosixPath(path).parts[1] for path in self._waiting_paths if path.startswith("modules/") and len(PurePosixPath(path).parts) > 2}

    def _hold_checkout_file(self, path: str, summary: str, ours: bytes, set_back: Optional[bytes]) -> None:
        """Save a checkout file that was set back, with what it was set back to, so `use-this` can tell if it changed since."""
        data = {"ours": ours}
        if set_back is not None:
            data["set-back"] = set_back
        self.held.add(f"checkout:{path}", "checkout-edit", summary, ["discard", "use-this"], data, path=path, set_back_absent=set_back is None)

    def _approve_own_items(self, paths: List[str], parent: Optional[str], commit: Optional[str] = None) -> None:
        """Items this machine just committed, such as a `remember` entry or an `add`, are its own
        work, so the policy for changes from the config repo does not hold them here.

        An item is approved only when it is new in this commit, or when this machine had
        installed or approved exactly the version before this commit, so a held change from
        another machine is never approved along with it.

        A module whose files this machine commits before kit.toml lists it is approved the
        same way, so listing it later installs it here without asking. The approval holds the
        item's exact fingerprint, so a change another machine makes before it is listed is held.
        """
        touched = {PurePosixPath(path).parts[1] for path in paths if path.startswith("modules/") and len(PurePosixPath(path).parts) > 2}
        if not touched:
            return
        try:
            _inventory, modules = self.load_modules()
        except ConfigError:
            return
        try:
            listed = {str(entry.get("name")) for entry in toml.load_file(self.checkout / "kit.toml").get("modules", [])}
        except (OSError, toml.TOMLDecodeError):
            listed = {module.name for module in modules}
        loaded = {module.name for module in modules}
        for name in sorted(touched - listed - loaded):
            # Not in kit.toml yet: read it from the checkout so its items can be approved now.
            if (self.checkout / "modules" / name / "module.toml").is_file():
                try:
                    modules.append(load_module(self.checkout / "modules" / name, name, local=False))
                except ConfigError:
                    continue
        for module in modules:
            if module.name not in touched or module.local:
                continue
            prefix = module.root.relative_to(self.checkout).as_posix()
            # The commit decides which items are this machine's own, so a hook file whose tests failed and
            # was left out of it is not approved. The approval is the working tree's fingerprint, which is
            # what the install check compares; Git may store the same text with other line breaks.
            committed = CommitTree(self.checkout, commit, prefix) if commit else None
            tree = Tree(module.root)
            try:
                previous = self._module_at(module, parent) if parent else None
                if previous is False:
                    continue  # The module did not load before this commit, so nothing here is known to be this machine's.
                for item in module.items:
                    before = next((i for i in previous[0].items if i.name == item.name), None) if previous else None
                    if before is not None:
                        info = self.index.items.get(item.key) or {}
                        old = item_fingerprint(module, before, previous[1])
                        if info.get("fp") != old and self.index.approvals.get(item.key) != old:
                            continue  # Not what this machine had installed or approved; leave it to the policy.
                    elif parent and not self._own_before(parent, [f"{prefix}/{rel}" for rel in item_source_files(module, item, tree)]):
                        continue  # New to the manifest, but its files were already in the config repo from elsewhere.
                    if committed is not None and not self._same_as_committed(module, item, tree, committed):
                        continue  # Part of the item was left out of the commit, such as a hook whose tests failed.
                    self.index.approvals[item.key] = item_fingerprint(module, item, tree)
            except gitops.GitReadError as error:
                # Git could not read a version, so no further item of the module is approved; each follows the policy.
                self.report.errors.append(f"agent-kit-sync could not tell which items of module {module.name} this machine just committed as its own work, so they follow the policy: {error}")
        # A file that belongs to a listed item is tracked through that item from now on.
        for module in modules:
            if module.local:
                continue
            prefix = module.root.relative_to(self.checkout).as_posix()
            current = Tree(module.root)
            for item in module.items:
                for rel in item_source_files(module, item, current):
                    if f"{prefix}/{rel}" in self.index.own_files:
                        self.index.drop_own_file(f"{prefix}/{rel}")
        for path in [p for p in self.index.own_files if read_or_none(self.checkout / p) is None]:
            self.index.drop_own_file(path)

    def _own_before(self, parent: str, paths: List[str]) -> bool:
        """True when every one of these files that existed at `parent` is exactly what this machine committed.

        An item's files can reach the config repo in one run and its manifest entry in the next, for
        example when an agent writes a section file and then lists it a few seconds later. Those
        files are still this machine's own work, unless another machine changed them in between.
        """
        for path in paths:
            before = self._own_file_mark(parent, path)
            if before is not None and self.index.own_files.get(path) != before:
                return False
        return True

    def _own_file_mark(self, commit: str, path: str) -> Optional[str]:
        """The Git file mode and the SHA-256 of the committed bytes of a file at a commit.

        Both sides of every comparison are committed blobs, so the bytes are compared exactly,
        which also holds for binary files.
        """
        data = gitops.show(self.checkout, commit, path)
        if data is None:
            return None
        parent, _, name = path.rpartition("/")
        mode = next((m for m, rel in gitops.ls_tree(self.checkout, commit, parent) if rel == name), "") if parent else ""
        digest = sha256(data)
        return f"{mode}:{digest}"

    @staticmethod
    def _same_content(module: Module, item: Item, tree: Tree, other: Tuple[Item, Tree, Module]) -> bool:
        """True when an item in the working tree has the content of another version: the same entry, the
        same files with the same bytes apart from line breaks, and the same executable bits where the
        working tree can report them, which it cannot on Windows."""
        other_item, other_tree, other_module = other
        if item.kind != other_item.kind or item.data != other_item.data:
            return False
        # A move between [[sections]] and [[project_sections]], or a change to the repositories, is a change to where it installs.
        if tuple(scope_of(module, item)) != tuple(scope_of(other_module, other_item)):
            return False
        here = set(item_source_files(module, item, tree))
        if here != set(item_source_files(other_module, other_item, other_tree)):
            return False
        for rel in here:
            if _unix_breaks(tree.read(rel)) != _unix_breaks(other_tree.read(rel)):
                return False
            if not WINDOWS and tree.executable(rel) != other_tree.executable(rel):
                return False
        return True

    @staticmethod
    def _same_as_committed(module: Module, item: Item, tree: Tree, committed: Tree) -> bool:
        """True when every file of the item in the working tree is the committed file, ignoring line breaks."""
        for rel in item_source_files(module, item, tree):
            here, there = tree.read(rel), committed.read(rel)
            if here is None or there is None or here.replace(b"\r\n", b"\n") != there.replace(b"\r\n", b"\n"):
                return False
        return True

    def _module_at(self, module: Module, commit: str):
        """The module as it was at `commit`, with its tree; None when it did not exist; False when it did not load."""
        prefix = module.root.relative_to(self.checkout).as_posix()
        tree = CommitTree(self.checkout, commit, prefix)
        if tree.read("module.toml") is None:
            return None
        try:
            old_module = load_module(module.root, module.name, False, tree=tree)
        except ConfigError:
            return False
        tree.own_ignore = tuple(old_module.ignore)
        return old_module, tree

    def _hook_test_failures(self, paths: List[str], head: Optional[str]) -> Tuple[List[Tuple[str, List[checks.Finding]]], Dict[str, Tuple[bytes, List[str], List[checks.Finding]]]]:
        """Changed checkout files of synced hooks with no tests or with failing tests.

        Returns the hook files to leave uncommitted, with their problems, and, for each module.toml
        that changed a failing hook's entry, that file with only those entries set back to their last
        commit, the hooks' names, and the problems. The rest of module.toml is committed as usual.
        """
        from .testing import missing_tests, run_test
        changed = set(paths)
        touched = {PurePosixPath(path).parts[1] for path in paths if path.startswith("modules/") and len(PurePosixPath(path).parts) > 2}
        if not touched:
            return [], {}
        try:
            _inventory, modules = self.load_modules()
        except ConfigError:
            return [], {}
        failures: Dict[str, List[checks.Finding]] = {}
        manifests: Dict[str, Tuple[bytes, List[str], List[checks.Finding]]] = {}
        for module in modules:
            if module.name not in touched or module.local or module.source:
                continue
            base = f"modules/{module.name}"
            manifest_rel = f"{base}/module.toml"
            tree = Tree(module.root)
            previous = self._module_at(module, head) if head else None
            before = {item.name: (item.table, item.data) for item in previous[0].of("hook")} if previous else {}
            old_manifest = gitops.show(self.checkout, "HEAD", manifest_rel) if head else None
            for item in module.of("hook"):
                files = {f"{base}/{rel}" for rel in item_source_files(module, item, tree)}
                entry_changed = before.get(item.name) != (item.table, item.data) and manifest_rel in changed
                hit = sorted(files & changed)
                if not hit and not entry_changed:
                    continue
                problem = missing_tests(module, item)
                if problem is None:
                    for rel in item.data["tests"]:
                        result, detail = run_test(module.root, rel)
                        if result != "passed":
                            detail = detail.strip() or result
                            problem = f"{item.key}: {rel} failed: {detail}" if result == "failed" else f"{item.key}: {rel}: {detail}"
                            break
                if problem is None:
                    continue
                finding = checks.Finding("module-tests", item.data.get("file", item.key), 0, problem)
                for path in hit:
                    failures.setdefault(path, []).append(finding)
                if entry_changed:
                    current = manifests[manifest_rel][0] if manifest_rel in manifests else (read_or_none(self.checkout / manifest_rel) or b"")
                    # The entry may have moved between [[hooks]] and [[project_hooks]]; the old text goes back under its own header.
                    old_table = before[item.name][0] if item.name in before else item.table
                    old_raw = tomledit.entry_text(old_manifest.decode("utf-8"), old_table, item.name) if old_manifest else None
                    text = current.decode("utf-8")
                    if old_table != item.table:
                        text = tomledit.remove_entry(text, item.table, item.name)
                    fixed = tomledit.replace_entry(text, old_table, item.name, old_raw).encode("utf-8")
                    names = (manifests[manifest_rel][1] if manifest_rel in manifests else []) + [item.key]
                    found = (manifests[manifest_rel][2] if manifest_rel in manifests else []) + [finding]
                    manifests[manifest_rel] = (fixed, names, found)
        return sorted(failures.items()), manifests

    def _systems_by_module(self) -> Dict[str, Tuple[str, ...]]:
        """The operating systems each config repo module installs on, by module name."""
        try:
            _inventory, modules = self.load_modules()
        except ConfigError:
            return {}
        return {module.name: self.module_systems(module) for module in modules if not module.local and not module.source}

    def _templated_paths(self) -> Tuple[Set[str], Set[str]]:
        """Config repo paths whose placeholders are replaced, and those among them that may start with a --- header block.

        Placeholders are replaced in sections, subagent definitions, and skill templates. Subagent
        definitions and Markdown skill templates may start with a header block.
        """
        found: Set[str] = set()
        headers: Set[str] = set()
        try:
            _inventory, modules = self.load_modules()
        except ConfigError:
            return found, headers
        for module in modules:
            if module.local or module.source:
                continue
            base = f"modules/{module.name}"
            for item in module.items:
                if item.kind in ("section", "agent"):
                    found.add(f"{base}/{item.data.get('file', '')}")
                    found.update(f"{base}/{rel}" for rel in dict(item.data.get("variants", {})).values())
                    if item.kind == "agent":
                        headers.add(f"{base}/{item.data.get('file', '')}")
                elif item.kind in ("skill", "file"):
                    paths = {f"{base}/{rel}" for rel in item_templates(item)}
                    found |= paths
                    headers |= {path for path in paths if path.endswith(".md")}
        return found, headers

    def merge_remote(self) -> bool:
        """Fetch and merge the config repo; False when that failed, which an alert or error then reports."""
        merged = self._merge_remote()
        # The merge can bring a new kit.toml [policy] table, which applies in this same sync.
        if self._kit_file_waiting():
            return merged   # Its policy is read once it is written.
        fresh = load_machine(self.layout)
        for name in ("policy", "policy_sources", "policy_notes", "policy_problems"):
            setattr(self.machine, name, getattr(fresh, name))
        return merged

    def _merge_remote(self) -> bool:
        # A run started after a file write fetches at most once a minute; every other run fetches.
        if not self.throttle_fetch or time.time() - self.index.last_fetch >= 60 or self.report.edits or self.report.deletions:
            try:
                gitops.fetch(self.checkout)
                self.index.last_fetch = time.time()
            except gitops.GitError as error:
                self.alerts.raise_("fetch", f"agent-kit-sync could not fetch the config repo: {error}{gitops.retry_note(error)}", "agent-kit-sync status")
                self.report.errors.append(str(error))
                return False
            self.alerts.close("fetch")
        try:
            return self._merge_fetched()
        except gitops.GitReadError as error:
            self._history_unread(error, "nothing from the config repo was merged this time")
            return False

    def _merge_fetched(self) -> bool:
        """Merge the fetched upstream into the checkout; False when it could not be merged. A merge this
        starts and cannot finish is aborted."""
        if self._checkout_unfinished():
            return False  # Someone else's, started since this run began.
        upstream = gitops.upstream(self.checkout)
        remote = gitops.rev(self.checkout, upstream)
        local = gitops.head(self.checkout)
        if remote is None or (local and gitops.is_ancestor(self.checkout, remote, local)):
            return True
        if local is None:
            gitops.run(self.checkout, "reset", "-q", "--hard", remote)
            self.report.merged = True
            return True
        fast_forward = gitops.is_ancestor(self.checkout, local, remote)  # Asked before anything is set aside.
        waiting, staged = self._still_being_written(gitops.status_entries(self.checkout))
        self._note_waiting(waiting)
        if waiting:
            base = gitops.merge_base(self.checkout, local, remote) or local
            changed = set(gitops.changes(self.checkout, base, remote))
            # A file and a folder of the same name overlap: the merge changing x/y changes x, and the reverse.
            touched = any(path == other or other.startswith(path + "/") or path.startswith(other + "/") for path in waiting for other in changed)
            if staged or touched:
                # The merge would change a file that is still being written, or commit a change staged with it.
                self.report.notes.append("The merge of the config repo waits for the next sync, because a file it changes is still being written.")
                self._checkout_deferred = True
                return False
        self._set_aside_uncommitted(waiting)
        env = gitops.identity_env(self.machine.git_identity)
        if fast_forward:
            gitops.run(self.checkout, "merge", "-q", "--ff-only", upstream, env=env)
            self.report.merged = True
            return True
        take_back: List[Callable[[], object]] = []
        own = OwnMerge(self.layout)
        own.begin(local, remote)  # Before the merge starts, so a run killed at any later point leaves it noted.
        try:
            result = gitops.run(self.checkout, "merge", "--no-edit", "-q", upstream, check=False, env=env)
            if result.returncode != 0:
                if not gitops.unmerged(self.checkout):
                    if self._abort_own_merge():
                        own.finish()
                    self.alerts.raise_("merge", f"agent-kit-sync could not merge the config repo: {gitops.messages(result).strip()[-300:]}", "agent-kit-sync status")
                    self.report.errors.append("merge failed")
                    return False
                self._resolve_conflicts(local, remote, take_back)
                gitops.run(self.checkout, "commit", "-q", "--no-verify", "--no-edit", env=env)
        except BaseException:
            # This run's own merge never stays: committed later, it could hold entries missing.
            if self._abort_own_merge():
                own.finish()
                for undo in reversed(take_back):
                    undo()
            raise
        own.finish()
        self.report.merged = True
        return True

    def _set_aside_uncommitted(self, waiting: Set[str] = frozenset()) -> None:
        """Save files left uncommitted in the checkout as held changes, so they never block a merge.

        A file in `waiting` is still being written and is left exactly as it is."""
        aside = []
        for _code, path, _renamed_from in gitops.status_entries(self.checkout):
            if path not in waiting:
                aside.append((path, read_or_none(self.checkout / path), gitops.show(self.checkout, "HEAD", path)))
        for path, data, committed in aside:
            self._hold_checkout_file(path, f"{path} was changed in the config repo checkout but failed the checks, so it was set aside before merging.", data or b"", committed)
        if not waiting:
            gitops.run(self.checkout, "reset", "-q", "--hard", "HEAD", check=False)
            gitops.run(self.checkout, "clean", "-fdq", check=False)
            return
        for path, _data, committed in aside:
            if committed is not None:
                gitops.run(self.checkout, "checkout", "HEAD", "--", path, check=False)
            else:
                gitops.run(self.checkout, "rm", "-fq", "--cached", "--ignore-unmatch", "--", path, check=False)
                remove_file(self.checkout / path)
                prune_empty_dirs((self.checkout / path).parent, self.checkout)

    def _resolve_conflicts(self, local: str, remote: str, take_back: List[Callable[[], object]]) -> None:
        """Resolve each conflicted file in the checkout.

        Each held change and alert is recorded before its file is written, so a run killed at any point
        loses neither. A person may finish such a merge by hand, so a file kept over a deletion is staged
        together with its module.toml entry. `take_back` receives what takes each record back, for a
        merge the run then aborts; it is filled as the files are resolved, so a failure part way leaves
        it complete."""
        for path, code in sorted(gitops.unmerged(self.checkout).items(), key=self._resolution_order):
            target = self.checkout / path
            if code in ("UU", "AA"):
                ours = gitops.conflict_side(self.checkout, 2, path)
                if path.endswith("module.toml"):
                    # A manifest: keep both sides' entries by taking theirs and re-adding ours that are missing.
                    theirs = gitops.conflict_side(self.checkout, 3, path)
                    merged = self._union_manifest(ours, theirs)
                    atomic_write(target, merged)
                elif self._is_vault_bundle_conflict(path, ours):
                    # Concurrent vault bundle conflicts resolve cleanly via vault-conflict after decrypt.
                    gitops.run(self.checkout, "checkout", "--theirs", "--", path)
                else:
                    take_back.append(self._record_conflict(path, ours))
                    gitops.run(self.checkout, "checkout", "--theirs", "--", path)
                gitops.run(self.checkout, "add", "--", path)
            elif code in ("UD", "DU"):
                # One side deleted, the other edited: the edit wins and the item stays.
                take_back.append(self._record_kept(path, "Another machine" if code == "UD" else "This machine"))
                gitops.run(self.checkout, "checkout", "--ours" if code == "UD" else "--theirs", "--", path, check=False)
                parts = PurePosixPath(path).parts
                written: Dict[str, Optional[bytes]] = {}
                try:
                    if len(parts) >= 2 and parts[0] == "modules":
                        self._restore_manifest_entries(parts[1], local, remote, written)
                    gitops.run(self.checkout, "add", "--", path, *written)  # One write of the index.
                except BaseException:
                    self._write_back(written)  # `git merge --abort` refuses over a manifest changed and not staged.
                    raise
            else:
                if target.exists():
                    gitops.run(self.checkout, "rm", "-q", "--", path)
                else:
                    gitops.run(self.checkout, "rm", "-q", "--cached", "--", path, check=False)

    def _is_vault_bundle_conflict(self, path: str, ours: bytes) -> bool:
        parts = PurePosixPath(path).parts
        if len(parts) < 3 or parts[0] != "modules" or not path.lower().endswith(".enc"):
            return False
        manifest = self.checkout / "modules" / parts[1] / "module.toml"
        raw = read_or_none(manifest)
        if raw is None:
            return False
        try:
            data = toml.loads(raw.decode("utf-8"))
        except (toml.TOMLDecodeError, UnicodeDecodeError):
            return False
        rel = "/".join(parts[2:])
        if not any(isinstance(e, dict) and e.get("bundle") == rel for e in data.get("vault_files", [])):
            return False
        from . import vault
        return vault.is_valid_envelope(ours)

    @staticmethod
    def _resolution_order(conflict: Tuple[str, str]) -> Tuple[int, str]:
        """Manifests first, so no entry is added to a file that holds conflict markers; then removals, so
        no entry is added back for a file the merge removes; then the rest."""
        path, code = conflict
        if PurePosixPath(path).name in ("module.toml", "kit.toml"):
            return 0, path
        return 1 if code not in ("UU", "AA", "UD", "DU") else 2, path

    def _record_conflict(self, path: str, ours: bytes) -> Callable[[], None]:
        """Hold this machine's version of a conflicted file; returns what takes that back."""
        key = f"merge:{path}"
        before = self.held.snapshot(key)
        summary = (f"This machine and another changed {path} in the same place. This machine's version is saved here, "
                   "and a merge that agent-kit-sync finishes keeps the other machine's.")
        self.held.add(key, "merge-conflict", summary, ["discard", "use-this"], {"ours": ours}, path=path)
        self.report.held.append(path)

        def take_back() -> None:
            self.held.put_back(key, before)
            self.report.held.remove(path)

        return take_back

    def _record_kept(self, path: str, who: str) -> Callable[[], object]:
        """Alert that an edited file stayed although one side deleted it; returns what takes that back."""
        key = f"kept:{path}"
        before = next((alert for alert in self.alerts.open() if alert.get("key") == key), None)
        self.alerts.raise_(key, f"{who} deleted {path}, which the other machine had edited. A merge that agent-kit-sync finishes keeps the edit, and the item stays.", "agent-kit-sync status")
        if before is None:
            return partial(self.alerts.close, key)
        return partial(self.alerts.raise_, key, before["message"], before.get("command", ""))

    def _union_manifest(self, ours: bytes, theirs: bytes) -> bytes:
        """Take the other machine's module.toml and add back any entries only this machine has."""
        text = theirs.decode("utf-8")
        mine = ours.decode("utf-8")
        for array in ITEM_TABLES:
            try:
                ours_entries = toml.loads(mine).get(array, [])
                # A section is one name whether it sits in [[sections]] or [[project_sections]], so a move between them is not undone.
                their_names = {e.get("name") for table in _tables_of(array) for e in toml.loads(text).get(table, [])}
            except toml.TOMLDecodeError:
                return theirs
            for entry in ours_entries:
                name = entry.get("name")
                if name and name not in their_names:
                    raw = tomledit.entry_text(mine, array, name)
                    if raw:
                        text = tomledit.append_entry_text(text, raw)
        return text.encode("utf-8")

    def _write_back(self, written: Dict[str, Optional[bytes]]) -> None:
        """Give each checkout file in `written` the content it had; None for a file that was not there."""
        if not written:
            return
        for rel, before in written.items():
            if before is None:
                (self.checkout / rel).unlink(missing_ok=True)
            else:
                atomic_write(self.checkout / rel, before)
        # A file written back has a new timestamp, which `git merge --abort` refuses until the index records it.
        gitops.run(self.checkout, "update-index", "-q", "--unmerged", "--refresh", check=False)

    def _restore_manifest_entries(self, module: str, local: str, remote: str, written: Dict[str, Optional[bytes]],
                                  covering: Optional[str] = None) -> bool:
        """Put back module.toml entries for items whose files the merge kept because of an edit. The caller
        stages the files written; `written` receives each one's earlier content before it is written.

        `covering`, a path inside the module, limits the entries to those of that file, and leaves the
        manifest unwritten when none is missing. Returns whether an entry was added, for a module in
        kit.toml or for an item in module.toml."""
        manifest_rel = f"modules/{module}/module.toml"
        current = read_or_none(self.checkout / manifest_rel)
        sources = [gitops.show(self.checkout, commit, manifest_rel) for commit in (local, remote)]
        text = current.decode("utf-8") if current else 'description = ""\n'
        added = False
        for source in sources:
            if source is None:
                continue
            old = source.decode("utf-8")
            try:
                old_data = toml.loads(old)
                names = {(_tables_of(a)[0], e.get("name")) for a in ITEM_TABLES for e in toml.loads(text).get(a, [])}
            except toml.TOMLDecodeError:
                continue
            for array in tuple(table for table in ITEM_TABLES if table != "settings"):
                for entry in old_data.get(array, []):
                    name = entry.get("name")
                    rel = entry.get("file") or entry.get("dir") or entry.get("path") or entry.get("bundle")
                    if covering is not None and rel and not (covering + "/").startswith(rel.rstrip("/") + "/"):
                        continue
                    if name and (_tables_of(array)[0], name) not in names and rel and (self.checkout / "modules" / module / rel).exists():
                        raw = tomledit.entry_text(old, array, name)
                        if raw:
                            text = tomledit.append_entry_text(text, raw)
                            names.add((_tables_of(array)[0], name))
                            added = True
        if covering is None or added:
            written[manifest_rel] = current
            atomic_write(self.checkout / manifest_rel, text.encode("utf-8"))
        kit = self.checkout / "kit.toml"
        try:
            kit_text = kit.read_text(encoding="utf-8") if kit.exists() else "format = 1\n"
            listed = {m.get("name") for m in toml.loads(kit_text).get("modules", [])}
        except (OSError, UnicodeDecodeError, toml.TOMLDecodeError):
            return added  # Loading the config repo after the merge reports the unreadable kit.toml.
        if module not in listed:
            written["kit.toml"] = read_or_none(kit)
            atomic_write(kit, tomledit.append_entry(kit_text, "modules", {"name": module}).encode("utf-8"))
            added = True
        return added

    def _clear_pushed_vault_carried(self) -> None:
        held_keys = {entry.get("item_key") for entry in self.held.all() if entry.get("kind") in ("incoming", "vault-conflict")}
        changed = False
        for item_key, rec in self.index.vault.items():
            if "carried_bundle_sha256" in rec and item_key not in held_keys:
                rec.pop("carried_bundle_sha256", None)
                changed = True
        if changed:
            self.index.save()

    def push(self) -> None:
        try:
            local = gitops.head(self.checkout)
            remote = gitops.rev(self.checkout, gitops.upstream(self.checkout))
            if local is None or local == remote or (remote and gitops.is_ancestor(self.checkout, local, remote)):
                self._clear_pushed_vault_carried()
                return
        except gitops.GitReadError as error:
            self._history_unread(error, "nothing was pushed this time")
            return
        for attempt in range(2):
            if self._checkout_unfinished():
                return  # Started since the merge; during a rebase, HEAD is not the branch to push.
            try:
                if gitops.push(self.checkout, gitops.branch(self.checkout)):
                    self.report.pushed = True
                    self.record.data["pushed"] = True
                    self.alerts.close("push")
                    self._clear_pushed_vault_carried()
                    return
            except gitops.GitReadError as error:
                self._history_unread(error, "nothing was pushed this time")
                return
            except gitops.GitError as error:
                self.alerts.raise_("push", f"agent-kit-sync could not push to the config repo: {error}{gitops.retry_note(error)}", "agent-kit-sync status")
                return
            if attempt == 0:
                if not self.merge_remote():
                    return  # Its own alert or error says why; the push would only be refused again.
                modules = self._load_or_alert()
                if modules is None:
                    return  # A config repo the merge broke: keep what is installed; run() still finishes.
                self.install(modules, incoming=True)
        self.alerts.raise_("push", "agent-kit-sync could not push because another machine keeps pushing first. The next sync will try again.", "agent-kit-sync status")

    # ------------------------------------------------------------ policy for incoming changes

    def _effective_modules(self, modules: List[Module], incoming: bool, head: Optional[str]) -> Tuple[List[Module], Dict[str, Tree]]:
        """Replace held or pinned items with the version this machine last approved."""
        latest = Index(self.layout)
        for key, value in latest.approvals.items():
            self.index.approvals.setdefault(key, value)
        trees: Dict[str, Tree] = {}
        result = []
        present = set()
        self.frozen_fields = set()
        self.unread = set()
        self._own_only = set()
        for held in self.held.all():
            if held.get("kind") in ("new-item", "incoming", "removal") and held.get("item_key"):
                self._disabled_incoming(held["item_key"])
        self._mark_unregistered_hooks_untested(modules)
        pending: List[Tuple[Module, Item, Optional[str]]] = []  # Hooks to test once every item is decided.
        for module in modules:
            kept = []
            tree = Tree(module.root)
            for item in module.items:
                present.add(item.key)
                if module.name in self.unread:
                    kept.append(item)  # Not judged; its name is still there for rendering other modules.
                    continue
                try:
                    if self._disabled_incoming(item.key):
                        kept.append(item)  # Retain hook names for rendering other enabled items.
                        continue
                    info = self.index.items.get(item.key)
                    if module.local or head is None:
                        kept.append(item)
                        continue
                    pin = self.machine.overrides.get(item.key) or self.machine.overrides.get(module.name)
                    if pin and pin.get("kind") == "pin" and pin.get("commit"):
                        old = self._item_at(module, item.name, pin["commit"])
                        target = item.key if self.machine.overrides.get(item.key) else module.name
                        if old is not None:
                            kept.append(old[0])
                            trees[item.key] = old[1]
                            self.alerts.close(f"pin:{item.key}")
                        else:
                            # Nothing can be planned from it, so the module stays exactly as installed.
                            self.frozen_fields.add(module.name)
                            self.alerts.raise_(f"pin:{item.key}", f"agent-kit-sync cannot read {item.key} at the commit this machine pins it to ({pin['commit'][:12]}), "
                                               f"so module {module.name} stays as installed. Run agent-kit-sync override {target} remove, or pin it to a commit "
                                               "the config repo has.", "agent-kit-sync status")
                        continue
                    fingerprint = item_fingerprint(module, item, tree)
                    own = self._item_module_at(module, item.name, info["commit"]) if info and info.get("own") and info.get("commit") else None
                    if own is not None and self._same_content(module, item, tree, own):
                        kept.append(item)  # Only this machine's own edit: nothing from another machine to judge.
                        self._own_only.add(item.key)
                        self._clear_incoming_approval(item.key)
                        continue
                    approved = self.index.approvals.get(item.key) == fingerprint
                    skill_policy = self.machine.policy.get("skills") if item.kind == "skill" else None
                    if info is None or "fp" not in info:
                        policy = skill_policy or self.machine.policy["new_items"]
                        code = item_is_code(module, item, tree)
                        if policy == "apply" or (policy == "ask-code" and not code) or item.key in self.approve_new or approved:
                            kept.append(item)
                            self._clear_incoming_approval(item.key)
                            if self._needs_incoming_tests(module, item, tree):
                                pending.append((module, item, None))
                            continue
                        self._hold_incoming(item, "new-item", f"{item.key} is new from the config repo.", head,
                                            self._incoming_reason("new-item", code, policy, skill_policy is not None))
                        continue
                    if info["fp"] == fingerprint and not info.get("own"):
                        kept.append(item)
                        self._clear_incoming_approval(item.key)
                        if info.get("untested") and self._needs_incoming_tests(module, item, tree):
                            # Never tested here, so no earlier version has run here either: treat it as new.
                            pending.append((module, item, None))
                        continue
                    old = None
                    rows_agree = skill_policy is None and self.machine.policy["code_changes"] == self.machine.policy["other_changes"]
                    if skill_policy in ("apply", "ask") or rows_agree:
                        # The decision is the same for text and code; `code` only words the held entry.
                        code = item_is_code(module, item, tree)
                        policy = skill_policy or self.machine.policy["code_changes"]
                    else:
                        # Judged against the version this machine installed, so a held code change stays code
                        # after a later commit that changes only text. When that version cannot be read, the
                        # change could have removed code from it unseen, so it counts as code.
                        baseline = self._item_module_at(module, item.name, info["commit"]) if info.get("commit") else None
                        old = baseline[:2] if baseline is not None else None
                        code = (item_change_is_code(baseline[2], baseline[0], baseline[1], module, item, tree) if baseline is not None
                                else True)
                        if skill_policy == "ask-code":
                            policy = "ask" if code else "apply"
                        else:
                            policy = self.machine.policy["code_changes" if code else "other_changes"]
                    if policy == "apply" or approved:
                        kept.append(item)
                        self._clear_incoming_approval(item.key)
                        if self._needs_incoming_tests(module, item, tree):
                            pending.append((module, item, info["commit"]))
                        continue
                    if skill_policy in ("apply", "ask") or rows_agree:
                        old = self._item_at(module, item.name, info["commit"])
                    reason = ("This machine's policy asks before installing any change to an item." if rows_agree
                              else self._incoming_reason("incoming", code, skill_policy or policy, skill_policy is not None))
                    if old is None:
                        # Nothing can be planned from it, so the whole module stays exactly as installed.
                        self.frozen_fields.add(module.name)
                        reason += f" The version installed here cannot be read, so module {module.name} stays as installed until you decide."
                    self._hold_incoming(item, "incoming", f"{item.key} changed in the config repo.", head, reason)
                    if old is not None:
                        kept.append(old[0])
                        trees[item.key] = old[1]
                except gitops.GitReadError as error:
                    # Not "cannot be read" above, which is a version the config repo lacks: Git failed, so
                    # nothing about the change is known, and the module stays as installed without a question.
                    self._keep_unread(module.name, error)
                    kept.append(item)
            clone = Module(module.name, module.root, module.local, module.description, module.apps, module.requires, module.ignore, kept, module.source, module.apps_default, module.projects)
            result.append(clone)
        self._incoming_removals(modules, present, head, result, trees)
        self._judge_module_fields(modules, result, trees, pending, head)
        self._retest_unchanged_hooks(pending, result, trees)
        self._test_incoming_hooks(pending, result, trees)
        return result, trees

    def _retest_unchanged_hooks(self, pending, result: List[Module], trees: Dict[str, Tree]) -> None:
        """Add the installed hooks of every module whose installed files change in this sync.

        A hook can import a support file, a template, or another hook's file. When any item of its
        module is new, changed, removed, or left out here, the unchanged hook is tested again with the
        files this machine will install, and keeps running only if its tests still pass.
        """
        self._retest = set()
        self._touched: Set[str] = set()
        queued = {item.key for _module, item, _old in pending}
        touched = {module.name for module, item, _old in pending if not (self.index.items.get(item.key) or {}).get("untested")}
        for item_key, info in self.index.items.items():
            module_name = item_key.split("/", 1)[0]
            effective = next((m for m in result if m.name == module_name), None)
            if effective is None or info.get("local"):
                continue
            if not any(i.key == item_key for i in effective.items):
                touched.add(module_name)  # Removed, held, or left out here: its files will be gone.
        for module in result:
            if module.local:
                continue
            current = Tree(module.root)
            installed_items = {entry.get("item_key") for entry in self.index.copies.values()}
            for item in module.items:
                if self._disabled_incoming(item.key):
                    if item.key in installed_items:
                        touched.add(module.name)  # Newly disabled: its installed files are about to go.
                        break
                    continue
                if item.key in trees:
                    if item.key in self._own_built:
                        touched.add(module.name)  # Kept at the own version this run recorded, whose files changed.
                        break
                    continue  # Kept at a pinned or held version: its files do not change.
                info = self.index.items.get(item.key) or {}
                if "fp" not in info or info.get("fp") != item_fingerprint(module, item, current):
                    touched.add(module.name)
                    break
        touched -= self.frozen_fields  # Kept exactly as installed this sync, so nothing of it is tested.
        self._touched = set(touched)
        for module in result:
            if module.name not in touched or module.local:
                continue
            for item in module.items:
                if item.kind != "hook" or item.key in queued or self._disabled_incoming(item.key):
                    continue
                info = self.index.items.get(item.key) or {}
                if "fp" not in info or item.key in trees:
                    continue  # Not installed yet, or kept at a pinned or held version tested with it.
                pending.append((module, item, info.get("commit")))
                queued.add(item.key)
                self._retest.add(item.key)

    def _clear_incoming_approval(self, item_key: str) -> None:
        key = f"incoming:{item_key}"
        held = self.held.by_key(key)
        if held is None or held.get("kind") in ("new-item", "incoming", "removal"):
            if held is not None:
                self.held.remove(held["id"])
                self.report.held = [identifier for identifier in self.report.held if identifier != held["id"]]
            self.alerts.close(key)

    def _disabled_incoming(self, item_key: str) -> bool:
        module_name = item_key.split("/", 1)[0]
        if not any(self.machine.overrides.get(key, {}).get("kind") == "disable" for key in (module_name, item_key)):
            return False
        key = f"incoming:{item_key}"
        held = self.held.by_key(key)
        if held is not None:
            self.held.remove(held["id"])
        self.alerts.close(key)
        self.alerts.close(f"tests:{item_key}")  # A disabled hook does not run here, so its test result no longer applies.
        return True

    def _test_incoming_hooks(self, pending, result: List[Module], trees: Dict[str, Tree]) -> None:
        """Run each new or changed hook's tests against the files this machine is about to install.

        The tests run in a folder holding the files this machine installs into the module's folder,
        as the planner renders them: an item held for approval, disabled, or failing its own tests is
        left out, and a pinned or held item has its earlier version. A hook that imports a file this
        machine does not install therefore fails here instead of failing in every agent app.
        """
        from .testing import SKIPPED, UNPLANNED, run_staged_tests
        by_name = {module.name: module for module in result}
        failures: Dict[str, str] = {}
        held_back: Dict[str, str] = {}  # Module name -> why it stays at the installed version this sync.
        self.held_back = held_back
        self.untested: Set[str] = set()

        def tree_for(module: Module, item: Item) -> Tree:
            return trees.get(item.key) or Tree(module.root)
        changed = True
        while changed:
            # Leaving out a failing hook changes what the others are tested with, so test again until nothing changes.
            changed = False
            for module, item, old_commit in pending:
                effective = by_name.get(module.name)
                if item.key in self._retest or item.key in failures or effective is None or item not in effective.items:
                    continue  # Unchanged hooks are tested after the changed ones have settled, below.
                if module.name in self.unread:
                    continue
                try:
                    failure = run_staged_tests(self.layout, self.machine, effective, result, item, tree_for)
                except gitops.GitReadError as error:
                    self._keep_unread(module.name, error)  # Untested, so nothing of the module installs.
                    continue
                if failure == UNPLANNED:
                    continue  # The install fails the whole module, reports why, and keeps its previous copies.
                if failure == SKIPPED:
                    if item.key not in self._retest:
                        self.untested.add(item.key)  # Tested again once it runs on this machine.
                    continue
                if failure is None:
                    self.untested.discard(item.key)
                    continue
                failures[item.key] = failure
                position = effective.items.index(item)
                try:
                    old = self._item_at(module, item.name, old_commit) if old_commit else None
                except gitops.GitReadError as error:
                    self._keep_unread(module.name, error)  # Not left out of the module: the whole module stays as installed.
                    continue
                if old is not None:
                    effective.items[position] = old[0]  # This machine keeps the version it has, in its place.
                    trees[item.key] = old[1]
                else:
                    del effective.items[position]
                changed = True
        # Every hook that will run in a module whose files change must pass with the files this machine will
        # install: an unchanged hook, a changed hook set back to its earlier version, and a pinned or held
        # hook. Changed hooks still at their new version passed in the last round above. A hook that fails
        # here but passes with the files installed now is broken by the module's new version, so the whole
        # module stays as this machine installed it.
        settled = {item.key for _m, item, _o in pending if item.key not in self._retest and item.key not in failures}
        originals = {module.name: module for module, _i, _o in pending}
        for name in sorted(self._touched | set(originals)):
            effective = by_name.get(name)
            if effective is None or effective.local or name in held_back or name in self.unread:
                continue
            module = originals.get(name) or effective
            for item in [i for i in effective.items if i.kind == "hook"]:
                if item.key in settled:
                    continue
                try:
                    failure = run_staged_tests(self.layout, self.machine, effective, result, item, tree_for)
                except gitops.GitReadError as error:
                    self._keep_unread(name, error)
                    break
                if failure in (None, SKIPPED, UNPLANNED):
                    continue
                if self._installed_tests_pass(module, item):
                    held_back[name] = f"{item.key}: {failure}"
                    break
                if item.key in self._retest:
                    failures[item.key] = failure
        for name, failure in held_back.items():
            self.alerts.raise_(f"tests:{name}", f"agent-kit-sync kept module {name} at the version this machine has, because with the new version of the module an installed hook of it fails its tests here. The next sync tries again. {failure}", "agent-kit-sync test")
        for alert in self.alerts.open():
            key = alert.get("key", "")
            if key.startswith("tests:") and "/" not in key and key[len("tests:"):] not in set(held_back) | self.unread:
                self.alerts.close(key)
        for module, item, old_commit in pending:
            effective = by_name.get(module.name)
            failure = failures.get(item.key)
            if effective is None or module.name in self.unread:
                continue
            if failure is None or (module.name in held_back and item.key not in self._retest):
                self.alerts.close(f"tests:{item.key}")  # Passed, or the module alert says why nothing changed.
                continue
            if item.key in self._retest:
                if module.name in held_back:
                    self.alerts.close(f"tests:{item.key}")  # The module alert says why.
                else:
                    self.alerts.raise_(f"tests:{item.key}", f"The installed hook {item.key} fails its tests on this machine with the files it has now. {failure}", "agent-kit-sync test")
                continue
            left_out = sorted(i.key for i in module.items if i.key != item.key and not any(k.key == i.key for k in effective.items))
            note = f" This machine does not install these items from its module yet: {', '.join(left_out)}." if left_out else ""
            if old_commit is None:
                message = f"agent-kit-sync did not install the new hook {item.key} on this machine, because it failed its tests here.{note} {failure}"
            else:
                message = f"An incoming change to {item.key} failed its tests on this machine, so this machine keeps the earlier version.{note} {failure}"
            self.alerts.raise_(f"tests:{item.key}", message, "agent-kit-sync test")

    def _installed_tests_pass(self, module: Module, item: Item) -> bool:
        """Whether a hook's tests pass with the files installed for its module on this machine now."""
        import tempfile
        from .testing import run_test
        installed = self.layout.installed_module(module.name)
        if not item.data.get("tests") or not installed.is_dir():
            return False
        with tempfile.TemporaryDirectory(prefix="aks-installed-") as tmp:
            stage = Path(tmp) / module.name
            shutil.copytree(installed, stage, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            return all(run_test(stage, rel)[0] == "passed" for rel in item.data.get("tests", []))

    def _incoming_removals(self, modules, present, head, result, trees) -> None:
        for item_key, info in list(self.index.items.items()):
            if item_key in present or "commit" not in info or info.get("local") or item_key in self.report.deletions:
                continue
            if self._disabled_incoming(item_key):
                continue
            module_name, item_name = item_key.split("/", 1)
            if module_name in self.unread:
                continue
            pin = self.machine.overrides.get(item_key) or self.machine.overrides.get(module_name)
            pinned = bool(pin and pin.get("kind") == "pin" and pin.get("commit"))
            # The version this machine has, pinned or installed, which decides whether the removal removes code.
            source = Module(module_name, self.checkout / "modules" / module_name, False)
            commit = pin["commit"] if pinned else info.get("commit")
            # Judged with that version's module, whose ignore patterns decide which files it had. A recorded
            # version that cannot be read, or whose module does not load, may have held code, so it counts as
            # code. A readable version without the item, or no recorded version, keeps the earlier rule, under
            # which the removal goes ahead, unless what this machine installed for the item includes code.
            # When Git fails while reading that version, the removal never goes ahead: the module stays as installed.
            try:
                found = self._item_module_at(source, item_name, commit) if commit else None
                unreadable = found is None and bool(commit) and (gitops.rev(self.checkout, commit) is None or self._module_at(source, commit) is False)
                code_here = found is None and not unreadable and self._installed_code(item_key)
                code = unreadable or code_here or (found is not None and item_is_code(found[2], found[0], found[1]))
            except gitops.GitReadError as error:
                self._keep_unread(module_name, error)
                continue
            old = found[:2] if found is not None else None
            reason = self._removal_reason(code)
            if reason is None and not pinned:
                self._clear_incoming_approval(item_key)  # A removal held under an earlier policy is applied now.
                continue
            if old is None and not (unreadable or code_here):
                continue  # No version to keep it at, as before, so the removal goes ahead.
            module = next((m for m in result if m.name == module_name), None)
            if not pinned:
                if old is None:
                    why = "cannot be read" if unreadable else "is not in the config repo's history as recorded here"
                    reason += (f" The version installed here {why}, so module {module_name} stays as installed; after a decline it"
                               f" stays that way until you run agent-kit-sync override {item_key} remove.")
                self._hold_incoming_raw(item_key, "removal", f"{item_key} was removed from the config repo.", head, reason)
            if old is None:
                # Nothing can be planned from a version that cannot be read, so the whole module stays as installed.
                self.frozen_fields.add(module_name)
                continue
            if module is None:
                # The whole module left the config repo. Its held items install where that version of the
                # module did, not with the defaults of an empty module.toml.
                base = found[2]
                module = Module(module_name, self.checkout / "modules" / module_name, False, base.description, list(base.apps),
                                dict(base.requires), list(base.ignore), [], None, base.apps_default, base.projects)
                result.append(module)
            module.items.append(old[0])
            trees[item_key] = old[1]

    def _installed_code(self, item_key: str) -> bool:
        """True when what this machine installed for an item includes code: a hook registration, a code
        setting, or a copy that is code."""
        from .plan import agent_is_code, is_code_setting

        def copy_is_code(entry: dict) -> bool:
            data = read_or_none(Path(entry["path"]))
            if entry["kind"] == "agent":
                return agent_is_code(data or b"")
            return is_code_path(entry["source_rel"], entry["kind"], data, bool(entry.get("executable")))
        if any(f"{hook['module']}/{hook['name']}" == item_key for hook in self.index.hooks):
            return True
        if any(entry.get("item_key") == item_key and is_code_setting(entry["app"], entry["key"]) for entry in self.index.settings.values()):
            return True
        if item_key in self.index.vault or any(entry.get("item_key") == item_key for entry in self.index.mcp.values()):
            return True
        return any(entry["item_key"] == item_key and copy_is_code(entry) for entry in self.index.copies.values())

    def _keep_unread(self, module_name: str, error: gitops.GitError) -> None:
        """Keep a module exactly as installed because Git could not read a version of it, and show Git's error.

        A failed read says nothing about the files, so nothing more of the module is judged, held,
        installed, or removed this sync; the next sync judges it again.
        """
        self.frozen_fields.add(module_name)
        self.unread.add(module_name)
        message = f"agent-kit-sync could not read module {module_name} from the config repo's history, so this machine keeps the module as installed. {error}{gitops.retry_note(error)}"
        self.alerts.raise_(f"module:{module_name}", message, "agent-kit-sync status")
        if message not in self.report.errors:
            self.report.errors.append(message)

    # ------------------------------------------------------------ where a module installs

    def _judge_module_fields(self, modules: List[Module], result: List[Module], trees: Dict[str, Tree], pending, head: Optional[str]) -> None:
        """Apply this machine's policy to a config repo change of a module's `apps` or `requires`.

        The fields this machine accepted and the config repo's are compared by planning the module with
        each on this machine as it is now, so a change to the machine itself never asks. A change the
        policy asks about leaves the whole module as installed until it is applied or declined; after a
        decline the module installs with the accepted fields. A failure here keeps the module as
        installed and raises an alert.
        """
        self.field_accepts = {}  # frozen_fields was reset before _incoming_removals, which can add to it.
        config = {module.name for module in modules if not module.local}
        self.config_modules = config
        self._note_scoped(modules)   # The policy comparison plans a pinned global version of a now-scoped section as scoped too.
        for entry in self.held.all():
            if entry.get("module_fields") and entry.get("item_key") not in config:
                self._clear_incoming_approval(entry["item_key"])  # The module left the config repo.
        if head is None:
            return
        planners: List[Planner] = []

        def get_planners() -> List[Planner]:
            if not planners:
                def tree_for(module: Module, item: Item) -> Tree:
                    return trees.get(item.key) or Tree(module.root)
                real = Planner(self.layout, self.machine, result, tree_for, self.index.scope, self._scoped_keys, project_keys=self._project_keys)
                # As if every runtime were present and nothing disabled, so a change that only hides behind
                # them now is judged when they change, instead of being accepted unseen.
                hypothetical = Planner(self.layout, self.machine, result, tree_for, self.index.scope, self._scoped_keys, project_keys=self._project_keys)
                hypothetical.runtimes = {name: True for name in hypothetical.runtimes}
                hypothetical.overrides = {key: value for key, value in self.machine.overrides.items() if value.get("kind") != "disable"}
                planners.extend([real, hypothetical])
            return planners
        for position, clone in enumerate(result):
            if clone.name not in config or clone.name in self.unread:
                continue
            try:
                replacement = self._module_fields_verdict(clone, get_planners, head)
            except Exception as error:  # noqa: BLE001 -- any failure keeps the module as installed, with the reason shown.
                self.frozen_fields.add(clone.name)
                self.alerts.raise_(f"module-fields:{clone.name}", f"agent-kit-sync could not check whether the config repo changed where module {clone.name} installs, so this machine keeps the module as installed. {type(error).__name__}: {error}{gitops.retry_note(error)}", "agent-kit-sync status")
                continue
            self.alerts.close(f"module-fields:{clone.name}")
            if replacement is not None:
                result[position] = replacement
        if self.frozen_fields:
            pending[:] = [entry for entry in pending if entry[0].name not in self.frozen_fields]

    def _module_fields_verdict(self, clone: Module, get_planners, head: str) -> Optional[Module]:
        """Decide one module; returns the module to install instead of `clone`, if any. See _judge_module_fields."""
        name = clone.name
        record = self.index.modules.get(name)
        candidate = module_fields(clone)
        digest = fields_digest(candidate)
        if record is None or "apps" not in record:
            if not any(key.startswith(name + "/") and "fp" in info for key, info in self.index.items.items()):
                self.field_accepts[name] = candidate  # New here: each of its items takes the new-item path.
                self._clear_incoming_approval(name)
                return None
            seed = self._seed_fields(clone)
            if seed is not None:
                record = dict(record or {}, **seed)
                self.index.modules[name] = record
        accepted = {"apps": record["apps"], "requires": record["requires"], **({"projects": record["projects"]} if "projects" in record else {})} if record and "apps" in record else None
        if record and record.get("declined") == digest:
            self._clear_incoming_approval(name)
            if accepted is None:
                self.frozen_fields.add(name)  # Declined, with no accepted fields to install instead.
                return None
            return with_fields(clone, accepted)
        if accepted == candidate:
            # The repo is back at what this machine has, so an earlier answer no longer applies: the same
            # change made again asks again.
            self._clear_incoming_approval(name)
            self.index.drop_approval("fields:" + name)
            record.pop("declined", None)
            return None
        real, hypothetical = get_planners()
        gained, lost = self._field_changes(real, clone, accepted)
        if not gained and not lost:
            self._clear_incoming_approval(name)
            if not any(self._field_changes(hypothetical, clone, accepted)):
                self.field_accepts[name] = candidate
            return None  # Nothing installs or goes here now; any other difference is judged when it would.
        reason = self._field_reason(clone, gained, lost)
        if reason is None or self.index.approvals.get("fields:" + name) == digest:
            self._clear_incoming_approval(name)
            self.field_accepts[name] = candidate
            return None
        self.frozen_fields.add(name)
        self._hold_incoming_raw(name, "incoming", self._field_summary(real, clone, accepted), head, reason, module_fields=True, digest=digest)
        return None

    def _seed_fields(self, module: Module) -> Optional[dict]:
        """The fields of the module version this machine last installed, for a module with no record yet.

        That is the newest commit recorded on any of its items, because install records the commit only
        for what it installed; the run's starting commit is the fallback. A pinned item's commit is left
        out: earlier versions installed it with the module's fields at the head, not at the pin. None when
        that version cannot be read, which then counts as a module that applied nowhere. Only recorded
        commits at which the module loads count, taken in a fixed order so the choice never depends on
        the order of a set.
        """
        def pinned(key: str) -> bool:
            pin = self.machine.overrides.get(key) or self.machine.overrides.get(module.name)
            return bool(pin and pin.get("kind") == "pin" and pin.get("commit"))
        newest = None
        # An own version is a local commit on top of the one it was built from, with the same module.toml.
        for commit in sorted({info.get("own") or info["commit"] for key, info in self.index.items.items() if key.startswith(module.name + "/") and info.get("commit") and not pinned(key)}):
            found = self._module_at(module, commit)
            if found and (newest is None or gitops.is_ancestor(self.checkout, newest[0], commit)):
                newest = (commit, found)
        found = newest[1] if newest else (self._module_at(module, self.start_head) if self.start_head else None)
        return module_fields(found[0]) if found else None

    def _field_changes(self, planner: Planner, clone: Module, accepted: Optional[dict]) -> Tuple[Dict[tuple, Tuple[str, bool]], Dict[tuple, Tuple[str, bool]]]:
        """What would install and what would go if the module took the config repo's fields: each output with its item and whether it is code."""
        before = self._plan_outputs(planner.plan_one(with_fields(clone, accepted))) if accepted is not None else {}
        after = self._plan_outputs(planner.plan_one(clone))
        return ({key: after[key] for key in after.keys() - before.keys()}, {key: before[key] for key in before.keys() - after.keys()})

    @staticmethod
    def _plan_outputs(plan: Plan) -> Dict[tuple, Tuple[str, bool]]:
        outputs: Dict[tuple, Tuple[str, bool]] = {}
        for copy in plan.copies:
            outputs[("copy", copy.key)] = (copy.item, copy.code)
        for block in plan.sections:
            outputs[("section", block.app, block.key)] = (block.item, False)
        for app, blocks in (("cursor", plan.cursor_blocks), ("antigravity", plan.antigravity_blocks), ("kiro", plan.kiro_blocks)):
            for _module, item, _text in blocks:
                outputs[(app, item)] = (item, False)
        for write in plan.settings:
            outputs[("setting", write.app, write.key, write.item_key)] = (write.item_key.split("/", 1)[1], write.code)
        for hook in plan.hooks:
            for app in hook.apps:
                outputs[("hook", hook.name, app)] = (hook.name, True)
        for spec in plan.vault_files:
            outputs[("vault_file", spec.item_key)] = (spec.item_key.split("/", 1)[1], True)
        for spec in plan.mcp_servers:
            outputs[("mcp_server", spec.item_key)] = (spec.item_key.split("/", 1)[1], True)
        for spec in plan.mirrors:
            for app in spec.apps:
                outputs[("mirror", spec.key, app)] = (spec.key.split("/", 1)[1], True)
        return outputs

    def _field_reason(self, module: Module, gained, lost) -> Optional[str]:
        """None when this machine's policy applies the change, else the sentence that says why it waits.

        What would install follows the rows for incoming changes, with the `skills` row deciding skills
        when it is set; what would go follows the rule for removals; see _removal_reason.
        """
        policy = self.machine.policy
        kinds = {item.name: item.kind for item in module.items}
        for item_name, code in sorted(gained.values(), key=lambda value: not value[1]):
            skills = policy.get("skills") if kinds.get(item_name) == "skill" else None
            if skills is not None:
                if skills == "ask" or (skills == "ask-code" and code):
                    return "This machine's policy asks before installing skills where they were not installed before."
            elif policy["code_changes" if code else "other_changes"] != "apply":
                return f"This machine's policy asks before installing {'code' if code else 'text'} where it was not installed before."
        for _item_name, code in sorted(lost.values(), key=lambda value: not value[1]):
            reason = self._removal_reason(code)
            if reason is not None:
                return reason
        return None

    def _field_summary(self, planner: Planner, module: Module, accepted: Optional[dict]) -> str:
        def where(candidate: Optional[Module]) -> Optional[Set[str]]:
            if candidate is None or planner.skip_reason(candidate) is not None:
                return None
            return set(planner.apps_for(candidate))
        before, after = where(with_fields(module, accepted) if accepted is not None else None), where(module)
        if before is None and after is not None:
            change = "now applies to this machine"
        elif before is not None and after is None:
            change = f"no longer applies to this machine ({planner.skip_reason(module)})"
        else:
            parts = []
            if after - before:
                parts.append("now installs to " + " and ".join(self._app_label(app) for app in sorted(after - before)))
            if before - after:
                parts.append("no longer installs to " + " and ".join(self._app_label(app) for app in sorted(before - after)))
            change = (" and ".join(parts) or "changes where its items install") + " on this machine"
        return f"The config repo changed the apps or requirements of module {module.name}: it {change}. The module stays as installed until this is resolved."

    def _mark_unregistered_hooks_untested(self, modules: List[Module]) -> None:
        """For a module with no record yet, mark its installed hooks that are not registered as untested.

        A module that does not apply here keeps its items in the index, and install marks their hooks
        untested; an earlier version did not, so this does it once, and each such hook is tested before
        it runs here again.
        """
        registered = {(hook.get("module"), hook.get("name")) for hook in self.index.hooks}
        for module in modules:
            if module.local or module.name in self.index.modules:
                continue
            for item in module.of("hook"):
                info = self.index.items.get(item.key)
                if info and "fp" in info and (module.name, item.name) not in registered:
                    info["untested"] = True

    def _installed_apps(self, module: Module) -> List[str]:
        """The apps a module installs to here: the accepted ones while a change to them is held or declined."""
        record = self.index.modules.get(module.name) or {}
        if "apps" not in record:
            return module.apps
        held = self.held.by_key(f"incoming:{module.name}")
        if (held is not None and held.get("module_fields")) or record.get("declined") == fields_digest(module_fields(module)):
            return with_fields(module, record).apps
        return module.apps

    def _item_at(self, module: Module, item_name: str, commit: str) -> Optional[Tuple[Item, Tree]]:
        found = self._item_module_at(module, item_name, commit)
        return (found[0], found[1]) if found is not None else None

    def _item_module_at(self, module: Module, item_name: str, commit: str) -> Optional[Tuple[Item, Tree, Module]]:
        """An item as it was at `commit`, with its tree and its module as it was then.

        The tree keeps that module's `ignore` list, so every caller that lists the item's files
        from it, including the planner, hook-test staging, and fingerprints, gets the files that
        version had, whichever module's list the caller passes."""
        prefix = module.root.relative_to(self.checkout).as_posix()
        tree = CommitTree(self.checkout, commit, prefix)
        try:
            old_module = load_module(module.root, module.name, False, tree=tree)
        except ConfigError:
            return None
        tree.own_ignore = tuple(old_module.ignore)
        item = next((i for i in old_module.items if i.name == item_name), None)
        if item is not None and item.scoped and item.projects is None:
            item.projects = list(old_module.projects or [])   # The repositories that version of the module meant it for.
        return (item, tree, old_module) if item is not None else None

    def _hold_incoming(self, item: Item, kind: str, summary: str, head: str, reason: str) -> None:
        self._hold_incoming_raw(item.key, kind, summary, head, reason)

    @staticmethod
    def _incoming_reason(kind: str, code: bool, policy: str, skill: bool) -> str:
        """The sentence a held incoming change gives for being held, from the policy value that held it.

        `kind` is new-item or incoming; `policy` is the value of the row that decided, and `skill`
        says whether that row is the `skills` row. Removals are worded by _removal_reason.
        """
        things = "skills" if skill else "items"
        if kind == "new-item":
            if policy == "ask-code":
                return f"This machine's policy asks before installing new {things} that contain code."
            return f"This machine's policy asks before installing new {things}."
        if skill and policy == "ask":
            return "This machine's policy asks before installing any change to a skill."
        return f"This machine's policy asks before installing {'changes to code' if code else 'text changes'}."

    def _removal_reason(self, code: bool) -> Optional[str]:
        """None when this machine's policy applies an incoming removal, else the sentence that says which row asked.

        A removal of an item that holds no code follows `other_changes`. A removal of an item that
        holds code removes its text too, so it applies only when both `code_changes` and
        `other_changes` are `apply`.
        """
        policy = self.machine.policy
        if code and policy["code_changes"] != "apply":
            return "This machine's policy asks before removing an item that contains code."
        if policy["other_changes"] != "apply":
            if code:
                return "This machine's policy asks before applying text changes, and removing an item that contains code removes its text too."
            return "This machine's policy asks before applying text changes, including the removal of an item that contains no code."
        return None

    def _hold_incoming_raw(self, item_key: str, kind: str, summary: str, head: str, reason: str, **extra) -> None:
        entry = self.held.add(f"incoming:{item_key}", kind, summary + " " + reason, ["apply", "decline"], item_key=item_key, commit=head, **extra)
        if entry["id"] not in self.report.held:
            self.report.held.append(entry["id"])
        action = {"new-item": f"installs {item_key}, a new item from your config repo", "removal": f"removes {item_key}, which was deleted from your config repo"}.get(kind, f"installs a change to {item_key} from your config repo")
        if extra.get("module_fields"):
            action = f"changes where module {item_key} installs, as your config repo now says"
        self.alerts.raise_(f"incoming:{item_key}", f"agent-kit-sync is waiting for your approval before it {action}. Ask your agent to resolve it, or run `agent-kit-sync held` to see it and the choices.", "agent-kit-sync held", waiting=True)

    # ------------------------------------------------------------ installing

    def _provision_status_folders(self) -> None:
        """Create the projects folder's `_status` folders and starter file; alert about a `status` folder and about failures."""
        from . import status_folder
        found = status_folder.provision(self.machine.projects)
        if found.errors:
            self.alerts.raise_("status-folder-create", f"agent-kit-sync could not create its status folder under the projects folder: {'; '.join(found.errors)}. Rules that read {status_folder.STATUS_NAME}/exclusions.md and {status_folder.STATUS_NAME}/state/commitments.md will find nothing until it exists.", "agent-kit-sync sync")
        else:
            self.alerts.close("status-folder-create")
        if found.retired_name_found:
            retired = found.retired_name_found[0]
            current = retired.parent / status_folder.STATUS_NAME
            self.alerts.raise_("status-folder-retired", f"Both {retired} and {current} exist under the projects folder. Every machine keeps its status files in {current}, and agent-kit-sync never moves, renames, merges, or deletes {retired}. Ask the user whether {retired} holds files to copy into {current}, then let the user remove it.", "agent-kit-sync status")
        else:
            self.alerts.close("status-folder-retired")

    def _preserve_migrated_references(self, plan: Plan, modules=(), trees=None) -> None:
        from .status_references import StatusReferences
        projects = self.machine.projects
        references = StatusReferences(self.layout, projects, self.machine.os)
        if not references.enabled:
            return
        module_roots = {module.name: module.root for module in modules}
        items = {(module.name, item.name): item for module in modules for item in module.items}
        overrides = getattr(self.machine, "overrides", {})

        def origin(module, item, app, relative, local_text=False):
            key = module + "/" + item
            root = module_roots.get(module, self.checkout / "modules" / module)
            tree = (trees or {}).get(key)
            revision = getattr(tree, "commit", None)
            selected = str(root / relative)
            if revision:
                selected += " at held or pinned revision " + revision
            override = overrides.get(key) or overrides.get(module) or {}
            if local_text and override.get("kind") in ("replace", "prepend", "append") and override.get("file"):
                path = Path(override["file"])
                if not path.is_absolute():
                    path = self.layout.root / path
                selected += f"; local {override['kind']} source {path}"
            return key + " (" + app + ")", selected, revision

        texts = []
        for copy in plan.copies:
            texts.append((copy.module, copy.data.decode("utf-8", "replace"), origin(copy.module, copy.item, copy.app, copy.source_rel, copy.kind in ("skill", "agent", "file", "project-section"))))
        for block in plan.sections:
            texts.append((block.module, block.content, origin(block.module, block.item, block.app, block.source_rel, True)))
        for module, item, text in plan.cursor_blocks:
            data = items[(module, item)].data if (module, item) in items else {}
            relative = data.get("variants", {}).get("cursor", data.get("file", "module.toml"))
            texts.append((module, text, origin(module, item, "cursor", relative, True)))
        for module, item, text in plan.antigravity_blocks:
            data = items[(module, item)].data if (module, item) in items else {}
            relative = data.get("variants", {}).get("antigravity", data.get("file", "module.toml"))
            texts.append((module, text, origin(module, item, "antigravity", relative, True)))
        for module, item, text in plan.kiro_blocks:
            data = items[(module, item)].data if (module, item) in items else {}
            relative = data.get("variants", {}).get("kiro", data.get("file", "module.toml"))
            texts.append((module, text, origin(module, item, "kiro", relative, True)))
        for write in plan.settings:
            module, item = write.item_key.split("/", 1)
            texts.append((module, json.dumps(write.value, ensure_ascii=False), origin(module, item, write.app, "module.toml"), False))
        for hook in plan.hooks:
            texts.append((hook.module, json.dumps(hook.args, ensure_ascii=False), origin(hook.module, hook.name, "hooks", "module.toml"), False))
        affected = {}
        for module, text, details, *dumped in texts:
            unsafe = references.find_unsafe(text)
            if unsafe is not None and dumped:
                unsafe = replace_fields(unsafe, line=None)  # The text is a dump of a setting or hook argument, so it has no source line.
            if unsafe is not None:
                affected.setdefault(module, (details, unsafe))
        for module in sorted(affected):
            plan.drop_module(module)
            (item, selected, revision), unsafe = affected[module]
            action = "Resolve the held decision or pin, then run agent-kit-sync sync." if revision else "Correct the active source, then run agent-kit-sync sync."
            where = f" on line {unsafe.line} of the installed text" if unsafe.line else ""
            if unsafe.retired:
                problem = f"references {unsafe.path}{where} but every machine keeps its status files in {references.canonical}. Inspect {selected}. The active source must refer to {references.canonical}, never to {references.retired}."
            elif unsafe.unverified:
                problem = f"references {unsafe.path}{where} and agent-kit-sync could not check that it exists. Inspect receipt {references.receipt} for the recorded source directories, and inspect source candidates {selected}."
            else:
                problem = f"references missing directory {unsafe.path}{where}. Inspect receipt {references.receipt} for the recorded source directories, and inspect {selected}. The active source must refer to {references.canonical}."
            plan.errors.append(f"module {module}: {item} {problem} {action} Existing installed configuration is preserved.")

    def _carried_fixed_survived(self, copy_key: str) -> bool:
        """Whether a fixed-place edit carried back earlier in this run still lives in the active config checkout."""
        carried = self._carried_fixed_source.get(copy_key)
        if carried is None:
            return True
        item_key, source_rel, data = carried
        module, item = self._module_item(self._current_modules, item_key)
        if module is None or item is None:
            return False
        current = read_or_none(module.root / Path(*PurePosixPath(source_rel).parts))
        return current is not None and same_line_breaks(current, data) == data

    def install(self, modules: List[Module], incoming: bool) -> bool:
        """Install the modules; False, with nothing installed, when Git cannot say what to install."""
        self._current_modules = list(modules)
        try:
            head = self._current_head()  # Read once, before anything is written.
            effective, trees = self._effective_modules(modules, incoming, head)
        except gitops.GitReadError as error:
            # The commit's name, or a read no single module accounts for: nothing is known about
            # what to install, so nothing changes this time.
            self._history_unread(error)
            return False

        def tree_for(module: Module, item: Item) -> Tree:
            return trees.get(item.key) or Tree(module.root)

        self.frozen_fields |= self._modules_with_waiting_files()   # Kept as installed, so an unchecked file never installs.
        self._note_scoped(modules)
        plan = Planner(self.layout, self.machine, effective, tree_for, self.index.scope, self._scoped_keys, project_keys=self._project_keys).build()
        self._preserve_migrated_references(plan, effective, trees)
        own_edits: Set[str] = set()  # Items of modules kept as installed whose copies now record this run's own edit.
        for name in set(self.held_back) | self.frozen_fields:
            if name not in plan.failed:
                try:
                    own_edits |= self._record_own_edits(self._installed_plan(plan, name, effective, tree_for), name)
                except gitops.GitReadError as error:
                    self._keep_unread(name, error)  # Its copies stay on record as they were, as for a module that cannot be planned.
                # Keep everything this machine installed for the module, exactly as a module that cannot be planned keeps it.
                plan.drop_module(name)
        self._record_scope(plan)   # After modules kept as installed are dropped, so only a scope this sync installs is accepted.
        for name in (set(self.held_back) | self.frozen_fields) - self.unread - set(plan.unread):
            self.alerts.close(f"module:{name}")  # Kept for another reason now, so an earlier failure no longer applies.
        self.failed_modules = set(plan.failed)
        for name, fields in self.field_accepts.items():
            if name not in plan.failed:
                # Recorded together with dropping the approval, once the module is planned with these fields.
                self.index.modules[name] = dict(fields)
                self.index.drop_approval("fields:" + name)
        for error in plan.errors:
            if error not in self.report.errors:
                self.report.errors.append(error)
        for name in plan.failed:
            if name in self.held_back or name in self.frozen_fields:
                continue  # Its tests alert, or its held change, says why.
            reason = next((e for e in plan.errors if e.startswith(f"module {name}:")), "")
            if name in plan.unread:
                reason += gitops.retry_note(plan.unread[name])
            self.alerts.raise_(f"module:{name}", f"agent-kit-sync could not install module {name}, so this machine keeps its previous version. {reason}", "agent-kit-sync status")
        for name in {m.name for m in effective} - set(plan.failed):
            self.alerts.close(f"module:{name}")
        for alert in self.alerts.open():
            name = alert.get("key", "")[len("module:"):] if alert.get("key", "").startswith("module:") else None
            if name and name not in plan.failed and not any(m.name == name for m in effective):
                self.alerts.close(alert["key"])  # Such as a module kept while it left the config repo, now removed.
        previous_hooks = [h for h in self.index.hooks if h["module"] in self.failed_modules]
        hooks = previous_hooks + [
            {"module": h.module, "name": h.name, "path": str(h.path), "events": h.events, "tools": h.tools, "exclude_tools": h.exclude_tools, "protocol": h.protocol,
             "args": h.args, "runtime": h.runtime, "timeout": h.timeout, "on_failure": h.on_failure, "apps": h.apps, "order": h.order, **({"fork": True} if h.fork else {}),
             **({"project": True, "repositories": h.repositories, "checkouts": h.checkouts} if h.project else {})}
            for h in plan.hooks]
        # A mirror planned from an older version here (held or pinned) would undo what other computers push, so it waits.
        self._mirror_inputs = (plan, modules, effective, trees)
        self._write_copies(plan, hooks, effective)
        self._report_kiro_refusals(plan)
        self._write_sections(plan)
        self.index.save()
        self.write_cursor_rules(plan)
        self.write_cursor_plugin(plan)
        self.write_antigravity_plugin(plan)
        self.write_kiro_steering(plan)
        self._write_settings(plan)
        self._sync_vault_and_mcp(plan, effective, trees, incoming=incoming)
        self.index.save()
        for module in effective:
            if module.name in self.failed_modules and not any(item.key in own_edits for item in module.items):
                continue
            for item in module.items:
                if module.name in self.failed_modules and item.key not in own_edits:
                    continue
                if self._disabled_incoming(item.key):
                    continue  # A disabled source version has not been approved or installed.
                if item.key in self._carry_unanswered:
                    continue  # Nothing of it installed, so a change merged just now is not yet its installed version.
                tree = tree_for(module, item)
                info = self.index.items.setdefault(item.key, {})
                if item.key in trees and not module.local:
                    continue
                fingerprint = item_fingerprint(module, item, tree)
                # A change that waited here installs at the first install after `apply`, before the merge.
                arrived = incoming or self.index.approvals.get(item.key) == fingerprint
                if arrived and info.get("fp") and info["fp"] != fingerprint and info.get("commit") and item.key not in self._own_only:
                    # Undo pins the version before this run, so it also reverses an edit this run carried back.
                    self.record.data["incoming"][item.key] = self._carried_from.get(item.key, info["commit"])
                info["fp"] = fingerprint
                info["commit"] = head
                info.pop("own", None)
                if f"own-version:{item.key}" in self._earlier_own_alerts:
                    # The config repo's version is installed, so a warning from an earlier run no longer applies.
                    self.alerts.close(f"own-version:{item.key}")
                    info.pop("own_alert", None)
                info["local"] = module.local
                info.pop("approved", None)
                if item.key in getattr(self, "untested", ()) or (item.kind == "hook" and module.name in plan.skipped):
                    # A hook of a module that does not apply here is tested before it runs here again.
                    info["untested"] = True
                else:
                    info.pop("untested", None)
        if incoming:
            for key in list(self.index.items):
                if self.index.items[key].get("force"):
                    self.index.clear_force(key)
                if "outgoing:" + key in self.index.approvals:
                    self.index.drop_approval("outgoing:" + key)
        present = {item.key for module in effective for item in module.items}
        for item_key in list(self.index.items):
            if item_key.split("/", 1)[0] in self.failed_modules:
                continue
            if item_key not in present and item_key not in self._carry_unanswered and not self.index.items[item_key].get("frozen") and not (self.restoring and self.index.items[item_key].get("adopted")):
                del self.index.items[item_key]
        for item_key in list(self.index.vault):
            if item_key.split("/", 1)[0] in self.failed_modules:
                continue
            if item_key not in present and not self.index.items.get(item_key, {}).get("frozen"):
                del self.index.vault[item_key]
        if self.config_modules is not None:
            for name in [name for name in self.index.modules if name not in self.config_modules]:
                del self.index.modules[name]  # No longer a module of the config repo.
        self.index.save()
        return True

    def _sync_vault_and_mcp(self, plan: Plan, effective: List[Module], trees: Dict[str, Tree], *, incoming: bool = True) -> None:
        from . import mcp_sync, vault
        vault_res = vault.apply_vault(
            self.layout,
            self.machine,
            effective,
            plan.vault_files,
            self.index,
            self.held,
            self.alerts,
            trees=trees,
            carried_this_run=self._vault_carried,
            clear_carried=False,
            unchecked=self._vault_unchecked,
        )
        for entry in vault_res.conflicts:
            entry_id = entry.get("id")
            if entry_id and entry_id not in self.report.held:
                self.report.held.append(entry_id)
        mcp_errors = mcp_sync.sync_mcp_servers(
            self.layout,
            self.machine,
            plan.mcp_servers,
            self.index,
            self.alerts,
            kept_modules=self.failed_modules,
        )
        for err in vault_res.errors + mcp_errors:
            if err not in self.report.errors:
                self.report.errors.append(err)

    def _note_scoped(self, modules: List[Module]) -> None:
        """Remember which sections the config repo scopes and this machine has accepted as scoped.

        A planner never installs an older global version of one of them globally. A section whose scope this machine has not
        accepted yet, because the move is held or was declined, keeps its global version until the machine accepts.
        """
        self._scoped_in_config = {item.key for module in modules for item in module.items if item.scoped_to_repositories}
        self._project_keys = {item.key for module in modules for item in module.items if item.project}
        self._scoped_keys = self._scoped_in_config & set(self.index.scoped_items)

    def _record_scope(self, plan: Plan) -> None:
        """Keep what this install accepted for the repositories scoped sections name, and say what could not be confirmed.

        The record is saved with the index after the copies are written, so the copies on disk and the record agree. A name
        whose checkout looks lost but whose loss is not confirmed keeps its earlier checkout, and an alert says why.
        """
        record = plan.scope.record if plan.scope is not None else {}
        earlier = self.index.scope
        if (plan.failed or self.held_back or self.frozen_fields) and earlier.get("projects") and (not record or record.get("folder") == earlier.get("folder")):
            # A module kept as installed may still need a repository this plan no longer names, so its record stays until the module plans again.
            assessed = {v.name for v in plan.scope.verdicts} if plan.scope is not None else set()   # These were judged this sync, lost or not.
            record = {"folder": earlier.get("folder"), "mount": record.get("mount", earlier.get("mount", False)),
                      "projects": {**{n: e for n, e in earlier["projects"].items() if n not in assessed}, **record.get("projects", {})}}
        self.index.scope = record
        accepted = {d.key for d in plan.scoped if not d.earlier} | {f"{h.module}/{h.name}" for h in plan.hooks if h.project}
        accepted_before = set(self.index.scoped_items)
        if accepted - accepted_before:
            self.record.data["scoped"] = sorted(set(self.record.data.get("scoped", [])) | (accepted - accepted_before))   # `undo` takes these back.
        self.index.scoped_items = sorted(accepted | (accepted_before & self._scoped_in_config))
        self._close_edited_notice("project-section-edited")   # The notice of an edited copy stays a day; a new edit raises it again.
        kept = {v.name: v.detail for v in (plan.scope.verdicts if plan.scope is not None else ()) if v.standing == project_scope.KEPT}
        for name, detail in kept.items():
            self.alerts.raise_(f"project-scope:{name}", f"agent-kit-sync could not confirm that the repository {name} is gone, so the instructions meant for it stay installed. {detail}. To end this alert, put its folder back or mount its volume. If it is gone for good, take its name out of the section's projects in the config checkout, or disable the section on this machine.", "agent-kit-sync status")
        for alert in self.alerts.open():
            key = alert.get("key", "")
            if key.startswith("project-scope:") and key[len("project-scope:"):] not in kept:
                self.alerts.close(key)

    def _report_kiro_refusals(self, plan: Plan) -> None:
        """Alert for each Kiro agent left unwritten, once the copies that could be removed are gone."""
        for key, message in plan.refused.items():
            for entry in self.index.copies.values():
                if entry["item_key"] != key or entry.get("render_kind") not in ("agent-kiro", "local-agent-kiro"):
                    continue
                path = Path(entry["path"])
                current = read_or_none(path)
                if current is not None:
                    why = "it was edited on this computer" if sha256(current) != entry["hash"] else "it could not be removed"
                    message += f" The earlier copy at {path} is still in place because {why}. Kiro still uses it, and it may allow more than the new source."
            self.alerts.raise_(f"kiro-refused:{key}", message, "agent-kit-sync status")
        for alert in self.alerts.open():
            prefix, _, key = alert.get("key", "").partition(":")
            if prefix == "kiro-refused" and key not in plan.refused and key.split("/", 1)[0] not in plan.failed:
                self.alerts.close(alert["key"])

    def _write_copies(self, plan: Plan, hooks: Optional[List[dict]] = None, modules=None) -> None:
        self._tracked.clear()   # A file may have been committed since this run last asked.
        self._refusals, self._checked = {}, set()
        noted = placement.adopt_placed(self)
        wanted: Dict[str, Copy] = {}
        for copy in plan.copies:
            if self.frozen(f"{copy.module}/{copy.item}"):
                continue
            if copy.scoped and not self._inside_scoped_folder(copy.path):
                # A link in the private folder would send the write to a file elsewhere, such as one in a checkout.
                self.alerts.raise_("project-section-link", f"agent-kit-sync did not write {copy.path}, because a link makes it resolve outside {self.layout.project_sections}. Remove the link, and the next sync writes the copy.", "agent-kit-sync status")
                continue
            wanted[copy.key] = copy
        if not any(c.scoped and not self._inside_scoped_folder(c.path) for c in plan.copies):
            self.alerts.close("project-section-link")
        skill_modules = {module.name: module for module in modules} if modules is not None else {}
        old_roots = {(app, item, real(root)) for (app, item, _base), root in self._skill_folders(skill_modules).items()}
        self._collision_observations = {}
        collisions = self._collisions(wanted)
        collided_fixed = {copy_key for copy_key, copy in wanted.items() if copy.fixed_place and f"{copy.app}|{copy.module}/{copy.item}" in collisions}
        for copy_key in list(wanted):
            if f"{wanted[copy_key].app}|{wanted[copy_key].module}/{wanted[copy_key].item}" in collisions:
                del wanted[copy_key]
        snapshots = {key: read_or_none(copy.path) for key, copy in wanted.items() if key in self._collision_observations}
        changed_groups = {f"{wanted[key].app}|{wanted[key].module}/{wanted[key].item}" for key, data in snapshots.items()
                          if (sha256(data) if data is not None else None) != self._collision_observations[key]}
        if changed_groups:
            request_rerun(self.layout)
            wanted = {key: copy for key, copy in wanted.items() if f"{copy.app}|{copy.module}/{copy.item}" not in changed_groups}
        deferred_groups = collisions | changed_groups
        deferred_keys = {key for key, entry in self.index.copies.items()
                         if f"{entry['app']}|{entry['item_key']}" in deferred_groups}
        self._follow_moved_checkouts(wanted)
        seen_targets: Dict[Path, str] = {}
        journal = []
        checked: Dict[str, Optional[str]] = {}   # copy key: the hash of the file when it was checked
        adopted_checks = []
        rebased = False
        for copy in wanted.values():
            target = real(copy.path)
            if target in seen_targets:
                continue
            seen_targets[target] = copy.key
            entry = self.index.copies.get(copy.key)
            if copy.fixed_place and os.path.lexists(copy.path) and (copy.path.is_symlink() or not copy.path.is_file()):
                self.alerts.raise_(f"fixed-place:{copy.key}", f"agent-kit-sync left {copy.path} alone because it is no longer a regular file. Check it before syncing again.", "agent-kit-sync status")
                continue
            if copy.project_root and self._project_copy_settled(copy, entry):
                continue
            current = snapshots[copy.key] if copy.key in snapshots else read_or_none(copy.path)
            expected = entry["hash"] if entry else None
            if copy.key in self.carried:
                expected = self.carried[copy.key]
            if self.forced(f"{copy.module}/{copy.item}") and current is not None:
                expected = sha256(current)
            # An installed copy of a scoped section is output only and is read by its hash, so other line breaks are an edit to rebuild.
            breaks_only = (not copy.scoped and entry is not None and current is not None and sha256(current) != expected
                           and self._copy_line_breaks_only(copy.key, entry, current))
            if breaks_only and copy.data == self.index.rendered(copy.key):
                continue  # Saved again with other line breaks, and nothing to update: leave it as saved.
            known = entry is not None or copy.key in self.carried
            if copy.scoped and entry is not None and current is not None and sha256(current) != expected and not breaks_only:
                self._backup_scoped_edit(copy.path, current)   # Output only: rebuilt from the config repo.
                expected = sha256(current)
            if known and current is not None and sha256(current) != expected and not breaks_only:
                # Edited since this run started; the next run carries it back.
                if self.carried_text.get(copy.key) == sha256(copy.data):
                    # This run carried an earlier edit to this copy back, and the config repo now
                    # renders to that edit. Record it as the copy written here, so the next run
                    # compares the newer edit with the earlier one and not with the copy before both.
                    self.index.put_copy(copy.key, self._copy_entry(copy), copy.data)
                    self._settled(copy.key)
                    rebased = True
                continue
            if current is None and not copy.scoped and not copy.project_root and self._deleted_since_found(copy.key, entry, target, f"{copy.module}/{copy.item}", copy.data, self.index.rendered(copy.key)):
                continue  # Deleted since this run found it; the next run carries the deletion.
            if current == copy.data:
                if entry is None:
                    adopted_checks.append((copy.path, sha256(current)))
                if copy.fixed_place:
                    self.alerts.close(f"fixed-place:{copy.key}")
                if entry is None and copy.key not in self.carried and not copy.scoped and not copy.project_root:
                    # The file was already here, written by someone else: keep a copy so uninstall leaves it.
                    self._backup_unmanaged(copy, current, None)
                if entry is None or entry["hash"] != sha256(copy.data) or (copy.scoped and entry.get("projects") != list(copy.projects)):
                    # A scoped copy is recorded again when only its repositories changed, because the startup hook matches against them.
                    self.index.put_copy(copy.key, self._copy_entry(copy), copy.data)
                self._settled(copy.key)
                continue
            checked[copy.key] = sha256(current) if current is not None else None
            journal.append({"path": str(target), "hash": sha256(copy.data), "copy_key": copy.key, "index": self._copy_entry(copy), "rendered": True,
                            **({"previous_hash": entry["hash"]} if copy.project_root and entry else {})})
        if rebased:
            self.index.save()  # Rebased entries do not depend on a write, so a crash below must not lose them.
        self.journal.begin(journal)
        current_tracked: Dict[Path, Optional[set]] = {}   # Asked again now, just before anything in a checkout is replaced.
        for record in journal:
            copy = wanted[record["copy_key"]]
            if copy.project_root and self._refused_now(f"{copy.module}/{copy.item}", copy.project_root, copy.main_root, copy.path, current_tracked,
                                                       f"agent-kit-sync could not safely install {copy.path}. Check the destination and sync again."):
                continue
            entry = self.index.copies.get(copy.key)
            current = read_or_none(copy.path)
            if (sha256(current) if current is not None else None) != checked[copy.key]:
                request_rerun(self.layout)
                continue  # Changed since it was checked; the next run sees the change.
            backup = None if copy.project_root or copy.key in self.carried else self._backup_unmanaged(copy, current, entry)
            try:
                atomic_write(copy.path, copy.data, executable=copy.executable, expect=checked[copy.key])
            except ChangedUnderneath:
                if backup is not None:
                    backup.unlink()  # Nothing was replaced, so there is nothing to put back.
                request_rerun(self.layout)
                continue
            self.record.file(real(copy.path), current, kind="project-skill" if copy.project_root else "copy")
            if copy.fixed_place:
                self.alerts.close(f"fixed-place:{copy.key}")
            self.index.put_copy(copy.key, record["index"], copy.data)
            self._settled(copy.key)
            self.report.installed.append(copy.key)
        if hooks is not None:
            # After the hook files are written and before removals, listing only hooks whose file is
            # here, so a saved index never names a missing hook.
            self.index.hooks = [h for h in hooks if Path(h["path"]).is_file()]
        self.index.save()
        for path, expected_hash in adopted_checks:
            current = read_or_none(path)
            if current is None or sha256(current) != expected_hash:
                request_rerun(self.layout)
                break
        self.journal.finish()
        new_roots = {(app, item, real(root)) for (app, item, _base), root in self._skill_folders(skill_modules).items()} - old_roots
        if new_roots and self._new_skill_files(skill_modules, new_roots):
            request_rerun(self.layout)
        self._listed: Dict[str, Optional[set]] = {}
        kept = set(wanted) | deferred_keys | self._placed_after_plan(noted, wanted)
        self._drop_removed_worktrees(kept)
        self._remove_stale(kept, plan)
        self._raise_project_alerts(plan)
        self._record_ignore_checks()
        placement.update_git_hooks(self, set(wanted) | deferred_keys, set(plan.failed))
        self._close_retired_fixed_place_alerts(set(wanted) | deferred_keys, collided_fixed)
        self._sweep_scoped_orphans(plan)

    def _refuse_project(self, item_key: str, root: Path, main: Optional[Path], path: Path, message: str, *, cause: str = "") -> None:
        """Note that a destination in a checkout is left alone; `_raise_project_alerts` reports the notes together.

        Only a definite answer from Git, a `cause` of "tracked" or "unignored", is remembered; anything else is tried again.
        """
        self._refusals.setdefault((item_key, str(main or root)), []).append((str(root), str(path), message, cause))

    def _refused_before(self, item_key: str, root: Path, main: Optional[Path], path: Path) -> str:
        """The cause Git gave against this destination at an earlier sync, when nothing that decides it has changed since."""
        wanted = f"project-skill:{item_key}|{main or root}"
        for alert in self.alerts.open():
            if alert.get("key") == wanted:
                try:
                    signature = json.loads(alert.get("detail") or "{}").get(str(path))
                    cause = json.loads(signature)[0] if signature else ""
                except (ValueError, AttributeError, IndexError, TypeError):
                    return ""
                return cause if cause and signature == project_skills.refusal_signature(root, path, cause) else ""
        return ""

    def _record_ignore_checks(self) -> None:
        """Keep on each checked copy what Git's answer depended on, read after this sync's last exclude rule is written."""
        for key in self._checked:
            entry = self.index.copies.get(key)
            if entry:
                entry["ignore_signature"] = project_skills.refusal_signature(entry["project_root"], entry["path"], "unignored")
        if self._checked:
            self.index.save()

    def _refused_now(self, item_key: str, root: Path, main: Optional[Path], path: Path, cache: dict, message: str) -> bool:
        """Check a destination again just before it is written or removed; note it and return True when it must be left."""
        if not project_skills.contained(root, path):
            self._refuse_project(item_key, root, main, path, message)
            return True
        held = project_skills.tracked(root, path, cache)
        if held is False:
            return False
        if held is None:
            message = _not_checked(path, project_skills.failure(cache, root, path))
        self._refuse_project(item_key, root, main, path, message, cause="tracked" if held else "")
        return True

    def _raise_project_alerts(self, plan: Plan) -> None:
        """One alert for each item and repository that left something alone, and none for what no longer does."""
        raised = set()
        for (item_key, main), notes in self._refusals.items():
            key = f"project-skill:{item_key}|{main}"
            count = len({root for root, _path, _message, _cause in notes})
            # Read now, after this sync's last exclude rule is written.
            detail = json.dumps({path: project_skills.refusal_signature(root, path, cause) for root, path, _message, cause in notes if cause}, sort_keys=True)
            self.alerts.raise_(key, f"{notes[0][2]} Checkouts of {main} where {item_key} is left alone: {count}.", "agent-kit-sync status", detail, root=str(main))
            raised.add(key)
        for alert in self.alerts.open():
            key = alert.get("key", "")
            if not key.startswith("project-skill:") or key in raised or key in self._recovered:
                continue
            found = re.match(r"project-skill:project:(\d+):", key)
            # An interrupted write is reported for one copy, under its key: root, app folder, item, and source file.
            item_key = key[found.end() + int(found.group(1)):].split("|")[2] if found else key[len("project-skill:"):].split("|")[0]
            if not self.frozen(item_key) and item_key.split("/", 1)[0] not in plan.failed:
                self.alerts.close(key)

    def _follow_moved_checkouts(self, wanted: Dict[str, Copy]) -> None:
        """Move the record of a file to its new path when a checkout's real folder changed, as when a parent folder became a link.

        The old record names the same file as a wanted copy, so retiring it would delete what the new copy installs.
        """
        stale = [key for key, entry in self.index.copies.items() if entry.get("project_root") and key not in wanted]
        if not stale:
            return
        files = {project_scope.path_key(copy.path): copy for copy in wanted.values() if copy.project_root}
        for key in stale:
            entry = self.index.copies[key]
            copy = files.get(project_scope.path_key(entry["path"]))
            if copy is None:
                continue
            installed = self.index.rendered(key)
            if copy.key not in self.index.copies and installed is not None:
                self.index.put_copy(copy.key, dict(entry, path=str(copy.path), project_root=str(copy.project_root),
                                                   main_root=str(copy.main_root), sig=None), installed)
            self.index.drop_copy(key)

    def _placed_after_plan(self, noted: Set[str], wanted: Dict[str, Copy]) -> Set[str]:
        """The copies the checkout hook placed that the plan leaves out, whose item it still wants in that repository and app folder.

        The plan lists a repository's worktrees separately for each item, so a worktree added while it was being built can
        be missing for one item and not another. A file that should go is removed by the next sync.
        """
        planned = {(f"{copy.module}/{copy.item}", str(copy.main_root), copy.path.relative_to(copy.project_root).parts[0])
                   for copy in wanted.values() if copy.project_root}
        found = set()
        for key in noted:
            entry = self.index.copies.get(key)
            if entry and key not in wanted:
                folder = Path(entry["path"]).relative_to(entry["project_root"]).parts[0]
                if (entry["item_key"], entry.get("main_root"), folder) in planned:
                    found.add(key)
        return found

    def _worktree_record(self, entry: dict) -> str:
        """What to do with the record of a copy in a checkout that no plan wants: "drop", "keep", "linked main", or "judge".

        A record is dropped only when the repository no longer lists the worktree and the worktree has left its folder.
        A worktree that is listed and away, as on a drive that is not mounted, and anything that cannot be read, keeps it.
        "judge" leaves it to the ordinary rules for retiring a copy.
        "linked main" keeps it too, because the main checkout is reached through a link; this covers that checkout's own copies.
        """
        root, main = entry.get("project_root"), entry.get("main_root")
        if not root or not main:
            return "judge"
        if project_skills.behind_link(main):
            return "linked main"   # The plan refuses such a main checkout, which says nothing about the item.
        if main == root:
            return "judge"
        if main not in self._listed:
            self._listed[main] = project_skills.listed_worktrees(main)
        listed, absent = self._listed[main], project_skills.gone(root)
        if listed is None or absent is None:
            return "keep"
        if project_scope.path_key(root) in listed:
            return "keep" if absent else "judge"
        if absent or (project_skills.gone(entry["path"]) and not project_skills.belongs(root, main)):
            return "drop"   # Removed, or removed leaving empty folders, as Git can on Windows.
        return "judge"

    def _drop_removed_worktrees(self, wanted: Set[str]) -> None:
        """Forget the copies of a removed linked worktree. Removing a worktree is ordinary work, so nothing is reported."""
        for copy_key, entry in list(self.index.copies.items()):
            if copy_key in wanted:
                continue
            verdict = self._worktree_record(entry)
            if verdict == "linked main" and os.path.lexists(entry["path"]):
                self._refuse_project(entry["item_key"], Path(entry["project_root"]), Path(entry["main_root"]), Path(entry["path"]),
                                     f"agent-kit-sync left {entry['path']} in place, still active, because the main checkout {entry['main_root']} is reached "
                                     "through a link or junction. Make it a real folder again and sync, or remove the file by hand.")
            if verdict == "drop":
                self.index.drop_copy(copy_key)
            elif verdict in ("keep", "linked main") and not os.path.lexists(entry["path"]):
                entry["away"] = True   # So the dispatcher does not start a sync for a file it cannot see; see copies_changed.
            else:
                entry.pop("away", None)

    def _project_copy_settled(self, copy: Copy, entry: Optional[dict]) -> bool:
        """Deal with a copy in a checkout that must not or need not be written. False when the ordinary write follows.

        Reading files is enough for every copy that is left alone or already in place, so Git is asked only about a
        checkout where something is about to be written or taken over.
        """
        root, path, key = copy.project_root, copy.path, copy.key

        item_key = f"{copy.module}/{copy.item}"
        if entry is not None:
            entry.pop("away", None)

        def refuse(message: str, cause: str = "") -> bool:
            self._refuse_project(item_key, root, copy.main_root, path, message, cause=cause)
            return True

        unsafe = f"agent-kit-sync left {path} alone because its destination is linked, tracked, or unavailable. Fix the destination and sync again."
        if not project_skills.contained(root, path):
            return refuse(unsafe)
        unowned = f"agent-kit-sync left {path} alone because it did not install that file. Move or remove the conflicting file before syncing again."
        exists = os.path.lexists(path)
        if exists and not path.is_file():
            return refuse(unowned)
        current = read_or_none(path) if exists else None
        linked = copy.main_root is not None and copy.main_root != root
        planned = current is not None and current == copy.data
        if entry is None:
            # In a linked worktree, a file with exactly the bytes this sync would write is taken over.
            if current is not None and not (linked and planned):
                return refuse(unowned)
        elif current is not None and sha256(current) != entry["hash"] and not (linked and planned):
            return refuse(f"agent-kit-sync left the edited project file {path} alone. Move or remove that edit before syncing again. Edit the source in the config checkout to share changes.")
        elif planned and entry["hash"] == sha256(copy.data):
            if not project_skills.add_exclude_rule(root, path):
                return refuse(f"agent-kit-sync could not protect {path} from Git. Check the destination and sync again.")
            # Git is asked again only when something that decides what it ignores here has changed since it last confirmed.
            if entry.get("ignore_signature") != project_skills.refusal_signature(root, path, "unignored"):
                exposed = (f"agent-kit-sync installed {path}, but Git no longer ignores it, so `git add -A` would include it. "
                           "Remove the .gitignore or info/exclude line that un-ignores it, then sync again.")
                before = self._refused_before(item_key, root, copy.main_root, path)
                if before == "unignored":
                    return refuse(exposed, before)
                ignored = project_skills.ignored(root, path, self._tracked)
                if ignored is None:
                    reason = project_skills.failure(self._tracked, root, path)
                    return refuse(f"agent-kit-sync installed {path}, but could not check whether Git still ignores it: {reason}. The next sync tries again; "
                                  f"if this stays, run `git -C \"{root}\" check-ignore -v --no-index \"{path}\"` to see what fails.")
                if not ignored:
                    return refuse(exposed, "unignored")
                self._checked.add(key)
            self._settled(key)
            return True
        unprotected = f"agent-kit-sync could not protect {path} from Git. Check the destination and sync again."
        before = self._refused_before(item_key, root, copy.main_root, path)
        if before:
            return refuse(unsafe if before == "tracked" else unprotected, before)
        held = project_skills.tracked(root, path, self._tracked)
        if held is None:
            return refuse(_not_checked(path, project_skills.failure(self._tracked, root, path)))
        if held:
            return refuse(unsafe, "tracked")
        ignored = project_skills.ensure_excluded(root, path, self._tracked)
        if not ignored:
            reason = project_skills.failure(self._tracked, root, path)
            if ignored is None and reason:
                return refuse(_not_checked(path, reason))
            return refuse(unprotected, "unignored" if ignored is False else "")
        self._checked.add(key)
        if planned and entry is not None:
            # The record is from an earlier worktree at this place, and the file already holds what belongs there now.
            self.index.put_copy(key, self._copy_entry(copy), copy.data)
            self._settled(key)
            return True
        return False

    def _inside_scoped_folder(self, path: Path) -> bool:
        """Whether `path` is inside the folder of installed copies and no part of it, from that folder down, is a link.

        The kit folder above may be a link, as a dotfile manager makes it, so only the folder of installed copies and what
        lies below it count.
        """
        return inside_without_links(self.layout.project_sections, path)

    def _sweep_scoped_orphans(self, plan: Plan) -> None:
        """Remove Markdown files in the installed-copies folder that no index entry names, such as copies an `undo` restored while
        the repository they were installed for is still gone. Each file is saved first. A module kept as installed this sync keeps
        its files, and a link or a file that cannot be read or removed is left alone, so the sweep leaves every sync running."""
        base = self.layout.project_sections
        if base.is_symlink() or not base.is_dir():
            return
        known = {str(real(Path(entry["path"]))) for entry in self.index.copies.values() if entry.get("scoped")}
        kept = set(plan.failed) | set(self.held_back) | set(self.frozen_fields) | set(self.unread)
        for path in sorted(base.rglob("*.md")):
            try:
                if not self._inside_scoped_folder(path) or not path.is_file() or str(real(path)) in known:
                    continue
                parts = path.relative_to(base).parts
                if len(parts) > 2 and parts[2] in kept:
                    continue   # <profile>/<app>/<module>/<section>.md: the module is kept exactly as installed.
                data = read_or_none(path)
                if data is None:
                    continue
                self._backup_scoped_edit(path, data, label="orphan")
                remove_file(path, expect=sha256(data))   # A file that changed after it was saved stays for the next sync.
            except (OSError, ChangedUnderneath):
                continue
            prune_empty_dirs(path.parent, base)

    def _other_profile_copy(self, entry: dict, plan: Plan) -> bool:
        """Whether `entry` is the copy of a section for another app profile than the ones this sync plans, while the section still installs.

        A second `CODEX_HOME` or `CLAUDE_CONFIG_DIR` has its own copies. A sync run with the other settings does not plan them, and
        removing them would take away what that profile's startup hook reads, so they stay until the section no longer installs.
        """
        if not entry.get("scoped"):
            return False
        ours = {c.path.relative_to(self.layout.project_sections).parts[0] for c in plan.copies if c.scoped}
        installing = {(f"{c.module}/{c.item}", c.app) for c in plan.copies if c.scoped}
        try:
            profile = Path(entry["path"]).relative_to(self.layout.project_sections).parts[0]
        except (ValueError, IndexError):
            return False
        # Only while this sync plans the same section for the same app under another profile; an app the section no longer reaches loses its copy.
        return profile not in ours and (entry["item_key"], entry["app"]) in installing

    def _backup_scoped_edit(self, path: Path, current: bytes, label: str = "edited") -> None:
        """Save an edit of an installed copy of a scoped section before it is rebuilt, and report it.

        Scoped sections are edited only in the config checkout, so an edit of the installed copy is saved and the copy rebuilt. It
        is kept under the backups folder with the hash of its content in the name, which keeps one file per distinct edit.
        """
        target = real(path)
        try:
            rel = target.relative_to(real(Path.home()))
        except ValueError:
            rel = Path(*target.parts[1:])
        backup = self.layout.state / "backups" / rel.parent / f"{rel.name}.{label}-{sha256(current)[:12]}"
        if not backup.exists():
            atomic_write(backup, current)
        if label != "edited":
            return   # A file no record names is saved without an alert.
        self.alerts.raise_("project-section-edited", f"An installed copy of a section meant for named repositories was edited. agent-kit-sync saved the edit as {backup} and then rebuilt or removed the copy. Edit such a section in the config checkout.", "agent-kit-sync status")

    def _deleted_since_found(self, key: str, entry: Optional[dict], target: Optional[Path], item_key: str, planned: bytes, written: Optional[bytes]) -> bool:
        """Whether a copy or block that is missing now was there when this run found the local changes,
        or was written by this run's first install. Writing it again would undo a deletion the user
        made during the run; left missing, the next run finds the deletion and carries it.

        `planned` is what this install would write, and `written` what the index says was there. A
        change to the item from another machine or another app's copy wins over the deletion, as it
        does when a merge meets a deletion, and the item stays."""
        if entry is None or self.forced(item_key):
            return False
        if target is not None and real(Path(entry["path"])) != target:
            return False  # The copy moves to a new place this run; nothing was deleted.
        if key in self.carried and self.carried[key] is None:
            return False  # Already missing when the run found it.
        if planned == written or self.carried_text.get(key) == sha256(planned):
            return True  # Nothing new, or only the user's own edit, which the user then deleted.
        name = entry.get("path") or f"the {entry['key']} block in {self._app_label(entry['app'])}'s instructions"
        self.alerts.raise_(f"kept:{key}", f"{name} was deleted while agent-kit-sync was syncing, and a change to {item_key} arrived in the same sync. The change was kept, and the item stays. Delete it again to delete it everywhere.", "agent-kit-sync status")
        return False

    def _settled(self, key: str) -> None:
        """Forget that this run carried `key` back, once the index records what is on disk for it or
        what it was rebased to. A run installs twice, before and after it merges the remote, and the
        second install must compare the file with what the first one wrote."""
        self.carried.pop(key, None)
        self.carried_text.pop(key, None)
        self._recovered.discard(f"project-skill:{key}")   # On record now, so an interrupted write of it is settled.

    def _line_breaks_only(self, copy_key: str, entry: dict, current: bytes) -> bool:
        """True when an installed copy differs from the one written only in its line breaks, which
        find_local_changes does not count as an edit."""
        if entry.get("render_kind", "copy") == "copy":
            return False
        return sha256(same_line_breaks(current, self.index.rendered(copy_key))) == entry["hash"]

    def _copy_line_breaks_only(self, copy_key: str, entry: dict, current: bytes) -> bool:
        """The same, for a copy this run did not carry back, so it can be replaced or removed."""
        return copy_key not in self.carried and self._line_breaks_only(copy_key, entry, current)

    def _installed_plan(self, plan: Plan, name: str, effective: List[Module], tree_for) -> Plan:
        """The plan for a module kept as installed, with the fields this machine accepted for it.

        The run's plan uses the config repo's fields, which may place the module elsewhere or nowhere
        here while a change to them is held; what is on disk was installed with the accepted ones.
        """
        record = self.index.modules.get(name) or {}
        module = next((m for m in effective if m.name == name), None)
        if module is None or name not in self.frozen_fields or "apps" not in record:
            return plan
        return Planner(self.layout, self.machine, effective, tree_for, self.index.scope, self._scoped_keys, project_keys=self._project_keys).plan_one(with_fields(module, record))

    def _record_own_edits(self, plan: Plan, name: str) -> Set[str]:
        """Record this run's own carried-back edits in a module kept as installed; returns their items.

        Nothing is written. A copy or section block on record is recorded as the one on disk only
        when it is the edit this run carried back and the config repo now renders to exactly that,
        so the next run does not read the edit again as a change against a source that moved. An
        item counts only when every copy and block of it on record was recorded this way.
        """
        settled: Set[str] = set()
        items: Set[str] = set()
        for copy in plan.copies:
            item_key = f"{copy.module}/{copy.item}"
            if copy.module != name or item_key not in self.report.edits or copy.key not in self.index.copies:
                continue
            if read_or_none(copy.path) == copy.data and self.carried_text.get(copy.key) == sha256(copy.data):
                self.index.put_copy(copy.key, self._copy_entry(copy), copy.data)
                self._settled(copy.key)
                settled.add(copy.key)
                items.add(item_key)
        present_by_app: Dict[str, Dict[str, str]] = {}
        for block in plan.sections:
            path = self.machine.app_homes[block.app] / INSTRUCTION_FILES[block.app]
            item_key, block_key = f"{block.module}/{block.item}", self.index.block_key(block.app, path, block.key)
            if block.module != name or item_key not in self.report.edits or block_key not in self.index.blocks:
                continue
            if block.app not in present_by_app:
                raw = read_or_none(path)
                try:
                    present_by_app[block.app] = sections.extract(raw.decode("utf-8")) if raw is not None else {}
                except sections.MarkerError:
                    present_by_app[block.app] = {}
            content = block.content.encode("utf-8")
            present = present_by_app[block.app].get(block.key)
            if (present is not None and same_line_breaks(present.encode("utf-8"), content) == content
                    and self.carried_text.get(block_key) == sha256(content)):
                self.index.blocks[block_key] = self._block_record(block, path)
                self._settled(block_key)
                settled.add(block_key)
                items.add(item_key)
        on_record = [(key, entry["item_key"]) for key, entry in list(self.index.copies.items()) + list(self._current_blocks().items())]
        return {item_key for item_key in items if all(key in settled for key, owner in on_record if owner == item_key)}

    def _copy_entry(self, copy: Copy) -> dict:
        project = {"project_root": str(copy.project_root), "main_root": str(copy.main_root)} if copy.project_root else {}
        return {**project, "path": str(copy.path), "app": copy.app, "item_key": f"{copy.module}/{copy.item}", "kind": copy.kind,
                "source_rel": copy.source_rel, "render_kind": copy.render_kind, "hash": sha256(copy.data),
                "executable": copy.executable, "local": copy.local, "sig": None, **({"fixed_place": True} if copy.fixed_place else {}), **({"scoped": True, "projects": list(copy.projects)} if copy.scoped else {})}

    def _collisions(self, wanted: Dict[str, Copy]) -> Set[str]:
        """App items whose destination holds a file the tool did not write."""
        found: Set[str] = set()
        fixed: Dict[str, Path] = {}
        for copy in wanted.values():
            group = f"{copy.app}|{copy.module}/{copy.item}"
            if copy.project_root:
                continue  # Project destinations never replace or adopt a file they did not install.
            # Files under installed/ belong to the tool; a file at a fixed place in the user's projects folder does not.
            approved = self.index.approvals.get("replace:" + group)
            if copy.fixed_place:
                approved = approved == str(copy.path)  # An approval covers the place it was given for, not a later one.
            if copy.key in self.index.copies or copy.key in self.carried or group in self.replace_existing or approved or (copy.app == "kit" and not copy.fixed_place) or copy.scoped:
                continue
            current = read_or_none(copy.path)
            self._collision_observations[copy.key] = sha256(current) if current is not None else None
            not_a_file = copy.fixed_place and current is None and os.path.lexists(copy.path)  # A folder, or a link to nothing, in the file's place.
            if not_a_file or (current is not None and current != copy.data):
                found.add(group)
                if copy.fixed_place:
                    fixed[group] = copy.path
        for group in sorted(found):
            app, item_key = group.split("|", 1)
            if group in fixed:
                summary = f"{fixed[group]} already exists and is not the file agent-kit-sync would install there (different contents, or not a file), and the config repo has a file for that place. Nothing was overwritten."
            else:
                summary = f"{self._app_label(app)} already has a {item_key.split('/', 1)[1]} that agent-kit-sync did not install, and the config repo has one with the same name. Nothing was overwritten."
            entry = self.held.add(f"collision:{group}", "collision", summary, ["config-replaces-local", "local-replaces-config", "merge", "skip"], item_key=item_key, app=app, **({"place": str(fixed[group])} if group in fixed else {}))
            if entry["id"] not in self.report.held:
                self.report.held.append(entry["id"])
            self.alerts.raise_(f"collision:{group}", f"agent-kit-sync did not overwrite {fixed[group]}, because a different file is already there." if group in fixed else f"agent-kit-sync did not overwrite {item_key} in {self._app_label(app)}, because a different one is already there.", "agent-kit-sync held", waiting=True)
        return found

    def _backup_unmanaged(self, copy: Copy, current: Optional[bytes], entry: Optional[dict]) -> Optional[Path]:
        """Keep a file the tool did not write before replacing it. Returns the backup when this call made it."""
        if entry is not None or current is None:
            return None
        backup = self._backup_path(copy.path)
        if backup is None or backup.exists():
            return None
        atomic_write(backup, current)
        return backup

    def _remove_stale(self, wanted: Set[str], plan: Plan) -> None:
        failed = set(plan.failed)
        stale = [key for key in self.index.copies if key not in wanted and not self.frozen(self.index.copies[key]["item_key"])
                 and self.index.copies[key]["item_key"].split("/", 1)[0] not in failed
                 and not self._other_profile_copy(self.index.copies[key], plan)
                 and not (self.index.copies[key].get("scoped") and not self._inside_scoped_folder(Path(self.index.copies[key]["path"])))]
        removals = []
        dropped = False
        for copy_key in stale:
            entry = self.index.copies[copy_key]
            fixed_place = bool(entry.get("fixed_place"))
            path = Path(entry["path"])
            project_root = Path(entry["project_root"]) if entry.get("project_root") else None
            if project_root and self._worktree_record(entry) in ("keep", "linked main"):
                continue
            main = Path(entry["main_root"]) if entry.get("main_root") else project_root
            unsafe = f"agent-kit-sync left {path} alone because its destination is linked, tracked, or unavailable. Check it before removing the file."
            if project_root and not project_skills.contained(project_root, path):
                self._refuse_project(entry["item_key"], project_root, main, path, unsafe)
                continue
            if project_root and os.path.lexists(path) and not path.is_file():
                self._refuse_project(entry["item_key"], project_root, main, path, f"agent-kit-sync left {path} alone because it is no longer a file. Check it before removing it.")
                continue
            if fixed_place and os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
                backup = self._backup_path(path)
                if backup is not None and backup.is_file():
                    self._set_aside(backup)
                self.index.drop_copy(copy_key)
                dropped = True
                self.alerts.raise_(f"fixed-place:{copy_key}", f"agent-kit-sync stopped syncing {path} and left it alone because it is no longer a regular file. Check it before removing it.", "agent-kit-sync status")
                continue
            current = read_or_none(path)
            expected = self.carried.get(copy_key, entry["hash"]) if copy_key in self.carried else entry["hash"]
            breaks_only = not project_root and current is not None and sha256(current) != expected and self._copy_line_breaks_only(copy_key, entry, current)
            if entry.get("scoped") and current is not None and sha256(current) != expected and not breaks_only:
                self._backup_scoped_edit(path, current)   # Retired with the edit saved first.
                breaks_only = True   # The edit is saved, so the file is removed as it stands.
            unpreserved_fixed = fixed_place and current is not None and not self._carried_fixed_survived(copy_key)
            if current is not None and ((sha256(current) != expected and not breaks_only) or unpreserved_fixed):
                if project_root:
                    self._refuse_project(entry["item_key"], project_root, main, path, f"agent-kit-sync left the edited project file {path} alone. Remove it by hand when it is no longer needed.")
                elif fixed_place:
                    backup = self._backup_path(path)
                    if backup is not None and backup.is_file():
                        self._set_aside(backup)
                    # Leave edited data in the projects folder and stop tracking it, rather than carrying edits back or overwriting user data.
                    self.index.drop_copy(copy_key)
                    dropped = True
                    self.alerts.raise_(f"fixed-place:{copy_key}", f"agent-kit-sync stopped syncing {path} and left it in place because it was edited locally. Review or remove it yourself when it is no longer needed.", "agent-kit-sync status")
                continue  # Edited by someone; leave it for the next run to carry back.
            # The user's own file comes back when the copy that replaced it is retired. When the copy is
            # already gone, someone deleted it, and bringing the older file back would undo that.
            if project_root and current is not None:
                if self._refused_before(entry["item_key"], project_root, main, path) == "tracked":
                    self._refuse_project(entry["item_key"], project_root, main, path, unsafe, cause="tracked")
                    continue
                if self._refused_now(entry["item_key"], project_root, main, path, self._tracked, unsafe):
                    continue
            backup = None if project_root else self._backup_path(path)
            if current is None and backup is not None and backup.is_file():
                self._set_aside(backup)
            saved = read_or_none(backup) if backup is not None and current is not None else None
            removals.append((copy_key, entry, path, current, expected, breaks_only, backup if saved is not None else None,
                             {"path": str(path), "copy_key": copy_key, "remove": True,
                              "project_root": str(project_root) if project_root else None,
                              "backup": str(backup) if saved is not None else None, "restored": sha256(saved) if saved is not None else None}))
        if not removals:
            if dropped:
                self.index.save()
            return
        # Record the removals first, so a run that stops halfway is finished by the next run instead of
        # its missing copies being read as deletions to carry to every machine.
        self.journal.begin([removal[-1] for removal in removals])
        current_tracked: Dict[Path, Optional[set]] = {}   # Asked again now, just before anything in a checkout is removed.
        for copy_key, entry, path, current, expected, breaks_only, backup, _journal in removals:
            project_root = Path(entry["project_root"]) if entry.get("project_root") else None
            if project_root and current is not None and self._refused_now(
                    entry["item_key"], project_root, Path(entry.get("main_root") or project_root), path, current_tracked,
                    f"agent-kit-sync left {path} alone because its destination is linked, tracked, or unavailable. Check it before removing the file."):
                continue
            if entry.get("fixed_place") and os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
                continue
            if current is not None:
                try:
                    remove_file(path, expect=sha256(current) if breaks_only else expected)
                except ChangedUnderneath:
                    continue
                if project_root:
                    skill_dir = project_root.joinpath(*path.relative_to(project_root).parts[:3])
                    prune_empty_dirs(path.parent, skill_dir.parent)
                elif entry.get("kind") == "skill":
                    prune_empty_dirs(path.parent, path.parent.parent.parent)
                elif entry.get("scoped"):
                    prune_empty_dirs(path.parent, self.layout.project_sections)
                elif entry.get("fixed_place"):
                    pass  # Never delete folders in the user's projects tree when retiring a fixed-place file.
                else:
                    prune_empty_dirs(path.parent, self.layout.installed if entry["app"] == "kit" else path.parent.parent)
            restored = self._restore_backup(path, backup)
            self.record.file(real(path), current, kind="project-skill" if project_root else "remove", backup=restored)
            self.index.drop_copy(copy_key)
            if entry.get("fixed_place"):
                self.alerts.close(f"fixed-place:{copy_key}")
            self.report.removed.append(copy_key)
        self.index.save()
        self.journal.finish()

    def _close_retired_fixed_place_alerts(self, wanted: Set[str], collided_fixed: Set[str]) -> None:
        """Close retired fixed-place alerts once the path is gone, superseded by a collision, or shown for a day."""
        now = time.time()
        for alert in self.alerts.open():
            key = alert.get("key", "")
            if not key.startswith("fixed-place:"):
                continue
            copy_key = key[len("fixed-place:"):]
            if copy_key in collided_fixed:
                self.alerts.close(key)
                continue
            if copy_key in wanted or copy_key in self.index.copies:
                continue
            if "|at:" in copy_key:
                at_path = Path(copy_key.split("|at:", 1)[1])
                if not os.path.lexists(at_path):
                    self.alerts.close(key)
                    continue
            if now - float(alert.get("time", 0)) > 86400:
                self.alerts.close(key)

    def _backup_path(self, path: Path) -> Optional[Path]:
        """Where `_backup_unmanaged` keeps the file the user had at `path` before agent-kit-sync."""
        target = real(path)
        try:
            rel = target.relative_to(real(Path.home()))
        except ValueError:
            if len(target.parts) <= 1:
                return None
            rel = Path(*target.parts[1:])
        return self.layout.state / "backups" / rel

    def _set_aside(self, backup: Path) -> None:
        """Keep a backup under another name, where no later removal at the same path restores it."""
        target = backup.with_name(f"{backup.name}.deleted-{self.record.run_id}")
        atomic_write(target, backup.read_bytes())
        backup.unlink()

    def _restore_backup(self, path: Path, backup: Optional[Path]) -> Optional[Path]:
        """Put the user's own file back at `path`. Returns the backup it came from, now deleted."""
        if backup is None or not backup.exists():
            return None
        atomic_write(path, backup.read_bytes())
        backup.unlink()
        return backup

    def _write_sections(self, plan: Plan) -> None:
        by_app: Dict[str, List[SectionBlock]] = {}
        for block in plan.sections:
            if not self.frozen(f"{block.module}/{block.item}"):
                by_app.setdefault(block.app, []).append(block)
        frozen_keys = {entry["key"] for entry in list(self.index.blocks.values()) + list(self.index.legacy_blocks.values()) if self.frozen(entry["item_key"])}
        apps = set(by_app) | {entry["app"] for entry in list(self.index.blocks.values()) + list(self.index.legacy_blocks.values())}
        for app in sorted(apps):
            if app not in self.machine.apps:
                continue
            path = self.machine.app_homes[app] / INSTRUCTION_FILES[app]
            raw = read_or_none(path)
            text = raw.decode("utf-8") if raw is not None else ""
            try:
                present = sections.extract(text)
            except sections.MarkerError:
                continue
            self._adopt_legacy_blocks(app, path, present)
            desired = {block.key: block.content for block in by_app.get(app, [])}
            for entry in list(self._blocks_of(app, path).values()) + self._legacy_blocks_of(app):
                if entry["key"].split("/", 1)[0] in getattr(self, "failed_modules", set()) and entry["key"] in present:
                    desired.setdefault(entry["key"], present[entry["key"]])
            for key in frozen_keys:
                if key in present:
                    desired.setdefault(key, present[key])
            skip = set()
            vanished = set()
            if raw is not None:
                for block_key, entry in self._blocks_of(app, path).items():
                    if (entry["key"] in desired and entry["key"] not in present and not self.frozen(entry["item_key"])
                            and self._deleted_since_found(block_key, entry, None, entry["item_key"], desired[entry["key"]].encode("utf-8"), entry.get("content", "").encode("utf-8"))):
                        vanished.add(entry["key"])  # Deleted during this run; keep its record so the next run carries the deletion.
                        desired.pop(entry["key"], None)
            skip |= vanished
            # Blocks edited again after this run carried an earlier edit back; see _write_copies.
            rebase = {block.key for block in by_app.get(app, []) if self.carried_text.get(self.index.block_key(app, path, block.key)) == sha256(block.content.encode("utf-8"))}
            for block_key, entry in self._blocks_of(app, path).items():
                if entry["key"] not in present:
                    continue
                found = sha256(present[entry["key"]].encode("utf-8"))
                expected = self.carried.get(block_key, entry["hash"]) if block_key in self.carried else entry["hash"]
                if self.forced(entry["item_key"]):
                    expected = found
                if block_key not in self.carried and found != expected:
                    # A block saved with Windows line breaks is not an edit; see find_local_changes.
                    same = same_line_breaks(present[entry["key"]].encode("utf-8"), entry.get("content", "").encode("utf-8"))
                    if sha256(same) == expected:
                        expected = found
                        if desired.get(entry["key"]) == entry.get("content"):
                            desired[entry["key"]] = present[entry["key"]]  # Nothing to update: leave it as saved.
                if found != expected:
                    desired[entry["key"]] = present[entry["key"]]
                    skip.add(entry["key"])
            early = [block for block in by_app.get(app, []) if block.key in rebase and block.key in skip]
            for block in early:
                self.index.blocks[self.index.block_key(app, path, block.key)] = self._block_record(block, path)
                self._settled(self.index.block_key(app, path, block.key))
            if early:
                self.index.save()  # These do not depend on the write below, so a failed write or a crash must not lose them.
            managed = [entry["key"] for entry in self._blocks_of(app, path).values()] + list(desired)
            # A section the config repo dropped leaves a file that has no record of its block too. Uninstall removes only
            # what an earlier record says the tool wrote, and leaves an edited block as it is.
            managed += [entry["key"] for entry in self._legacy_blocks_of(app) if entry["key"] in present and entry["key"] not in desired
                        and (not self.restoring or self._as_recorded(entry, present[entry["key"]]))]
            self._hold_unrecorded_blocks(app, path, present, desired)
            unwrap = []
            if self.restoring:
                for entry in self._blocks_of(app, path).values():
                    adopted = self.index.items.get(entry["item_key"], {}).get("adopted", [])
                    if str(real(path)) in adopted:
                        unwrap.append(entry["key"])
            new_text = sections.apply(text, desired, managed, unwrap)
            if raw is not None and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""):
                # Saved with Windows line breaks throughout: write the blocks the same way, so the file does not
                # end up with LF lines inside a CRLF file. Blocks are compared with their line breaks restored.
                new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
            if new_text != text:
                # Record what is about to be written, so a crash between the write and the index save
                # is finished by the next run instead of being read as an edit.
                pending = {self.index.block_key(app, path, block.key): sha256(block.content.encode("utf-8")) for block in by_app.get(app, [])}
                removed = [key for key, entry in self._blocks_of(app, path).items() if entry["key"] not in desired and entry["key"] not in vanished]
                self.journal.begin([{"path": str(real(path)), "hash": sha256(new_text.encode("utf-8")), "blocks": pending, "removed": removed, "app": app}])
                try:
                    atomic_write(path, new_text.encode("utf-8"), expect=sha256(raw) if raw is not None else None)
                except ChangedUnderneath:
                    self.journal.finish()
                    continue
                self.record.file(real(path), raw, kind="instructions")
            self._consume_legacy_blocks(app)
            for key, entry in self._blocks_of(app, path).items():
                if entry["key"] not in desired and entry["key"] not in vanished:
                    del self.index.blocks[key]
            for block in by_app.get(app, []):
                if block.key in skip and block.key not in rebase:
                    continue
                self.index.blocks[self.index.block_key(app, path, block.key)] = self._block_record(block, path)
                self._settled(self.index.block_key(app, path, block.key))
            self.index.save()
            self.journal.finish()

    def write_cursor_rules(self, plan: Plan, everything_removed: bool = False) -> None:
        """Write Cursor's rule files from the sections meant for Cursor. They are output only: nothing
        in them is carried back, so no state of Cursor's rules folder can change the config repo, and
        a problem with them raises an alert instead of stopping the run."""
        try:
            self._write_cursor_rules(plan, everything_removed)
        except Exception as error:  # noqa: BLE001 - Cursor's output must never stop a sync.
            self.alerts.raise_("cursor-rules", f"agent-kit-sync could not write Cursor's rule files: {error}", "agent-kit-sync status")

    def _write_cursor_rules(self, plan: Plan, everything_removed: bool) -> None:
        from . import cursor_rules
        folder = Path.home() / ".cursor" / "rules"   # The folder Cursor reads; it has no setting to move it.
        backups = self.layout.state / "backups" / "cursor-rules"
        if "cursor" not in self.machine.apps or everything_removed:
            # Cursor left this machine, or agent-kit-sync is being removed: take only its own files away.
            outcome = cursor_rules.write_rules(folder, [], set(), backups)
            for key in ("cursor-rules", "cursor-rule-import", "cursor-rule-size", "cursor-rule-foreign"):
                self.alerts.close(key)
            self._close_edited_notice()
            if outcome.backed_up:
                self._alert_list("cursor-rule-edited", outcome.backed_up, "agent-kit-sync removed its Cursor rule files, and saved the ones that had been edited as: {listed}")
            if outcome.errors:
                self._alert_list("cursor-rules", outcome.errors, "agent-kit-sync could not remove some of its Cursor rule files: {listed}")
            return
        support = self._support_files(plan)
        failed = set(plan.failed)
        blocks = [b for b in plan.cursor_blocks if not self.frozen(f"{b[0]}/{b[1]}")]
        planned = cursor_rules.plan_rules(blocks, support)
        # A module that failed this run, or an item with a held edit, keeps its rule files as they are.
        keep = {(module, item) for module, item in cursor_rules.owners(folder) if module in failed or self.frozen(f"{module}/{item}")}
        outcome = cursor_rules.write_rules(folder, planned.rules, keep, backups)
        self._alert_list("cursor-rule-import", planned.unmatched + planned.unreadable, "Cursor does not follow @path lines, and these lines in synced sections name no file agent-kit-sync installs as text, so Cursor gets the bare line: {listed}. Install the file with a [[files]] item, or write its text into the section.")
        self._alert_list("cursor-rule-size", planned.oversized, f"Cursor reads only the first {cursor_rules.RULE_LIMIT:,} bytes of a rule, and these rule files are still larger after splitting: {{listed}}. Shorten the section's longest paragraph.")
        self._alert_list("cursor-rule-foreign", outcome.foreign, "agent-kit-sync did not write these Cursor rule files, because a file it did not write is at the same name: {listed}. Rename the file, then run agent-kit-sync sync.")
        self._alert_list("cursor-rules", outcome.errors, "agent-kit-sync could not write some of Cursor's rule files: {listed}")
        if outcome.backed_up:
            self._alert_list("cursor-rule-edited", outcome.backed_up, "Cursor's rule files are written by agent-kit-sync and never carried back, so edits in them were replaced. Make the change in CLAUDE.md, AGENTS.md, or the installed file instead. The edited files were saved as: {listed}")
        else:
            self._close_edited_notice()

    def write_cursor_plugin(self, plan: Plan, everything_removed: bool = False) -> None:
        """Write the plugin copy of Cursor's global subagents. It is output only, like the rule files,
        and a problem with it raises an alert instead of stopping the run."""
        try:
            self._write_cursor_plugin(plan, everything_removed)
        except Exception as error:  # noqa: BLE001 - Cursor's output must never stop a sync.
            self.alerts.raise_("cursor-plugin", f"agent-kit-sync could not write Cursor's plugin copy of subagents: {error}", "agent-kit-sync status")

    def _write_cursor_plugin(self, plan: Plan, everything_removed: bool) -> None:
        from . import cursor_plugin
        leaving = "cursor" not in self.machine.apps or everything_removed
        wanted: Dict[str, Tuple[str, bytes]] = {}
        unsettled: Set[str] = set()   # Items planned here whose copy in ~/.cursor/agents is not the planned one.
        for copy in [] if leaving else plan.copies:
            if copy.app != "cursor" or copy.kind != "agent" or copy.project_root:
                continue
            item_key = f"{copy.module}/{copy.item}"
            entry = self.index.copies.get(copy.key)
            if not self.frozen(item_key) and entry is not None and entry["hash"] == sha256(copy.data):
                wanted[copy.path.name] = (item_key, copy.data)
            else:
                unsettled.add(item_key)
        failed = set() if leaving else set(plan.failed)

        def keep(item_key: str) -> bool:
            return not leaving and (item_key in unsettled or item_key.split("/", 1)[0] in failed or self.frozen(item_key))

        outcome = cursor_plugin.write(cursor_plugin_dir(), wanted, keep, self.layout.state / "backups" / "cursor-plugin")
        self._alert_list("cursor-plugin-foreign", outcome.foreign, "agent-kit-sync did not write these files in its Cursor plugin, so it left them alone: {listed}. Move each file elsewhere, then run agent-kit-sync sync.")
        self._alert_list("cursor-plugin", outcome.errors, "agent-kit-sync could not write or remove part of Cursor's plugin copy of subagents: {listed}")
        if outcome.backed_up:
            agents = self.machine.app_homes.get("cursor") or default_app_home("cursor")
            listed = [f"{backup} (edit {agents / 'agents' / (Path(backup).name.split('.md.')[0] + '.md')} instead)" for backup in outcome.backed_up]
            self._alert_list("cursor-plugin-edited", listed, "Cursor's plugin copies of subagents are written by agent-kit-sync and never carried back, so edits in them were replaced or removed. The edited files were saved as: {listed}")
        else:
            self._close_edited_notice("cursor-plugin-edited")

    def write_antigravity_plugin(self, plan: Plan, everything_removed: bool = False) -> None:
        """Write Antigravity's managed plugin manifest and rule files. They are output only: nothing
        in them is carried back, so no state of Antigravity's plugin can change the config repo, and
        a problem with them raises an alert instead of stopping the run."""
        try:
            self._write_antigravity_plugin(plan, everything_removed)
        except Exception as error:  # noqa: BLE001 - Antigravity's output must never stop a sync.
            self.alerts.raise_("antigravity-plugin", f"agent-kit-sync could not write Antigravity's plugin files: {error}", "agent-kit-sync status")

    def _write_antigravity_plugin(self, plan: Plan, everything_removed: bool) -> None:
        from . import antigravity_rules
        app_home = self.machine.app_homes.get("antigravity") or default_app_home("antigravity")
        plugin_dir = antigravity_plugin_dir(app_home)
        folder = plugin_dir / "rules"
        backups = self.layout.state / "backups" / "antigravity-rules"
        if "antigravity" not in self.machine.apps or everything_removed:
            outcome = antigravity_rules.write_rules(folder, [], set(), backups)
            manifest_error = antigravity_rules.remove_manifest(plugin_dir)
            for key in ("antigravity-rules", "antigravity-rule-import", "antigravity-rule-size", "antigravity-rule-foreign"):
                self.alerts.close(key)
            self._close_edited_notice("antigravity-rule-edited")
            if manifest_error:
                self.alerts.raise_("antigravity-plugin", f"agent-kit-sync could not remove Antigravity's plugin manifest: {manifest_error}", "agent-kit-sync status")
            else:
                self.alerts.close("antigravity-plugin")
            if outcome.backed_up:
                self._alert_list("antigravity-rule-edited", outcome.backed_up, "agent-kit-sync removed its Antigravity rule files, and saved the ones that had been edited as: {listed}")
            if outcome.errors:
                self._alert_list("antigravity-rules", outcome.errors, "agent-kit-sync could not remove some of its Antigravity rule files: {listed}")
            return
        manifest_error = antigravity_rules.ensure_manifest(plugin_dir)
        if manifest_error:
            self.alerts.raise_("antigravity-plugin", f"agent-kit-sync could not write Antigravity's plugin manifest: {manifest_error}", "agent-kit-sync status")
        else:
            self.alerts.close("antigravity-plugin")
        support = self._support_files(plan)
        failed = set(plan.failed)
        blocks = [b for b in plan.antigravity_blocks if not self.frozen(f"{b[0]}/{b[1]}")]
        planned = antigravity_rules.plan_rules(blocks, support)
        keep = {(module, item) for module, item in antigravity_rules.owners(folder) if module in failed or self.frozen(f"{module}/{item}")}
        outcome = antigravity_rules.write_rules(folder, planned.rules, keep, backups)
        self._alert_list("antigravity-rule-import", planned.unmatched + planned.unreadable, "Antigravity plugins do not follow @path lines, and these lines in synced sections name no file agent-kit-sync installs as text, so Antigravity gets the bare line: {listed}. Install the file with a [[files]] item, or write its text into the section.")
        self._alert_list("antigravity-rule-size", planned.oversized, f"Antigravity reads only the first {antigravity_rules.RULE_LIMIT:,} bytes of a rule, and these rule files are still larger after splitting: {{listed}}. Shorten the section's longest paragraph.")
        self._alert_list("antigravity-rule-foreign", outcome.foreign, "agent-kit-sync did not write these Antigravity rule files, because a file it did not write is at the same name: {listed}. Rename the file, then run agent-kit-sync sync.")
        self._alert_list("antigravity-rules", outcome.errors, "agent-kit-sync could not write some of Antigravity's rule files: {listed}")
        if outcome.backed_up:
            self._alert_list("antigravity-rule-edited", outcome.backed_up, "Antigravity's rule files are written by agent-kit-sync and never carried back, so edits in them were replaced. Make the change in CLAUDE.md, AGENTS.md, or the installed file instead. The edited files were saved as: {listed}")
        else:
            self._close_edited_notice("antigravity-rule-edited")

    def write_kiro_steering(self, plan: Plan, everything_removed: bool = False) -> None:
        """Write Kiro's steering files from the sections meant for Kiro. They are output only, like
        Cursor's and Antigravity's rule files, and a problem with them never stops the run."""
        try:
            self._write_kiro_steering(plan, everything_removed)
        except Exception as error:  # noqa: BLE001 - Kiro's output must never stop a sync.
            self.alerts.raise_("kiro-steering", f"agent-kit-sync could not write Kiro's steering files: {error}", "agent-kit-sync status")

    def _write_kiro_steering(self, plan: Plan, everything_removed: bool) -> None:
        from . import kiro_rules
        from .cursor_rules import Outcome
        folder = (self.machine.app_homes.get("kiro") or default_app_home("kiro")) / "steering"
        backups = self.layout.state / "backups" / "kiro-steering"
        leaving = "kiro" not in self.machine.apps or everything_removed
        blocks = [] if leaving else [b for b in plan.kiro_blocks if not self.frozen(f"{b[0]}/{b[1]}")]
        planned = kiro_rules.plan_rules(blocks, {} if leaving else self._support_files(plan))
        failed = set() if leaving else set(plan.failed)
        owned = kiro_rules.owners(folder)
        keep = set() if leaving else {(module, item) for module, item in owned if module in failed or self.frozen(f"{module}/{item}")}
        # With nothing to write or remove, the folder, which may be the user's own, is left alone.
        outcome = kiro_rules.write_rules(folder, planned.rules, keep, backups) if planned.rules or owned else Outcome()
        self._alert_list("kiro-steering-import", planned.unmatched + planned.unreadable, "Kiro steering files do not follow @path lines, and these lines in synced sections name no file agent-kit-sync installs as text, so Kiro gets the bare line: {listed}. Install the file with a [[files]] item, or write its text into the section.")
        self._alert_list("kiro-steering-foreign", outcome.foreign, "agent-kit-sync did not write these Kiro steering files, because a file it did not write is at the same name: {listed}. Rename the file, then run agent-kit-sync sync.")
        self._alert_list("kiro-steering", outcome.errors, "agent-kit-sync could not write or remove some of Kiro's steering files: {listed}")
        if outcome.backed_up:
            self._alert_list("kiro-steering-edited", outcome.backed_up, "Kiro's steering files are written by agent-kit-sync and never carried back, so edits in them were replaced or removed. Make the change in CLAUDE.md, AGENTS.md, or the installed file instead. The edited files were saved as: {listed}")
        else:
            self._close_edited_notice("kiro-steering-edited")

    def _support_files(self, plan: Plan) -> Dict[str, bytes]:
        support = {str(copy.path): copy.data for copy in plan.copies if copy.app == "kit" and copy.kind == "file"}
        failed = set(plan.failed)
        for entry in self.index.copies.values():
            # A failed module keeps its earlier installed files; a section importing one still gets its text.
            if entry.get("app") == "kit" and entry.get("kind") == "file" and entry.get("item_key", "").split("/", 1)[0] in failed:
                path = Path(entry["path"])
                try:
                    data = read_or_none(path)
                except OSError:
                    data = None
                if data is not None:
                    support.setdefault(str(path), data)
        return support

    def _close_edited_notice(self, key: str = "cursor-rule-edited") -> None:
        """The notice of replaced edits stays a day, so every app's next session shows it, then closes."""
        for alert in self.alerts.open():
            if alert.get("key") == key and time.time() - float(alert.get("time", 0)) > 86400:
                self.alerts.close(key)

    def _alert_list(self, key: str, items: List[str], message: str) -> None:
        if not items:
            self.alerts.close(key)
            return
        unique = sorted(set(items))
        listed = ", ".join(unique[:5]) + (f", and {len(unique) - 5} more" if len(unique) > 5 else "")
        self.alerts.raise_(key, message.format(listed=listed), "agent-kit-sync status")

    def _write_settings(self, plan: Plan) -> None:
        wanted = {}
        for write in plan.settings:
            if self.frozen(write.item_key):
                continue
            wanted[f"{write.app}|{write.key}"] = write
        for setting_key, write in sorted(wanted.items()):
            entry = self.index.settings.get(setting_key)
            if entry and entry.get("held") and self.held.find(entry["held"]):
                continue
            path = self.machine.app_homes[write.app] / SETTINGS_FILES[write.app]
            self._apply_setting(path, write.key, write.value, write.mode, setting_key, write.item_key, write.app, entry)
        for setting_key in list(self.index.settings):
            if setting_key in wanted:
                continue
            entry = self.index.settings[setting_key]
            if entry["item_key"].split("/", 1)[0] in getattr(self, "failed_modules", set()):
                continue
            path = Path(entry["path"])
            current = settings.read_value(path, entry["key"])
            if entry.get("mode") == "contains" and isinstance(current, list):
                # Remove only the entries this tool added; keep everything else in the list.
                added = entry.get("added", entry.get("value") or [])
                self._change_setting(path, entry["key"], [v for v in current if v not in added])
            elif json.dumps(current, default=str) == json.dumps(entry.get("written"), default=str):
                replaced = entry.get("replaced", None)
                if entry.get("was_missing"):
                    self._change_setting(path, entry["key"], settings.MISSING)
                elif replaced is not None and json.dumps(replaced, default=str) != json.dumps(current, default=str):
                    self._change_setting(path, entry["key"], replaced)
            del self.index.settings[setting_key]

    def _apply_setting(self, path: Path, key: str, value, mode: str, setting_key: str, item_key: str, app: str, entry: Optional[dict]) -> None:
        try:
            current = settings.read_value(path, key)
        except settings.SettingsError as error:
            self.alerts.raise_(f"settings:{path}", f"agent-kit-sync cannot read {path}: {error}", "agent-kit-sync status")
            return
        desired = settings.desired_value(None if current is settings.MISSING else current, value, mode)
        changed_elsewhere = False
        if entry is not None and current is not settings.MISSING:
            changed_elsewhere = json.dumps(current, sort_keys=True, default=str) != json.dumps(entry.get("written"), sort_keys=True, default=str)
        if mode == "contains" and changed_elsewhere and settings.satisfied(current, value, mode):
            changed_elsewhere = False
        if entry is not None and not entry.get("force") and changed_elsewhere:
            return  # Changed by something else and not yet decided; find_local_changes holds it.
        if current is not settings.MISSING and settings.satisfied(current, value, mode):
            if entry is None:
                entry = self.index.settings[setting_key] = {"app": app, "key": key, "path": str(path), "item_key": item_key, "written": current, "was_missing": False, "replaced": current}
            else:
                entry["written"] = current
                entry.pop("force", None)
            entry["mode"], entry["value"] = mode, value
            return
        if not self._change_setting(path, key, desired):
            return
        if entry is None:
            entry = self.index.settings[setting_key] = {"app": app, "key": key, "path": str(path), "item_key": item_key,
                                                        "was_missing": current is settings.MISSING, "replaced": None if current is settings.MISSING else current}
        entry["written"] = desired
        entry["mode"], entry["value"] = mode, value
        if mode == "contains" and isinstance(entry.get("replaced"), list):
            entry["added"] = [v for v in value if v not in entry["replaced"]]
        entry.pop("force", None)
        self.report.installed.append(f"setting {setting_key}")

    def _change_setting(self, path: Path, key: str, value) -> bool:
        fmt = settings.file_format(path)
        for _attempt in range(3):
            raw = read_or_none(path)
            text = raw.decode("utf-8") if raw is not None else ""
            try:
                new_text = settings.change(text, fmt, key, value)
            except settings.SettingsError as error:
                self.alerts.raise_(f"settings:{path}:{key}", f"agent-kit-sync did not change {key} in {path}: {error}", "agent-kit-sync status")
                return False
            if new_text == text:
                return True
            try:
                old_value = settings.read_value(path, key)
            except settings.SettingsError:
                old_value = settings.MISSING
            try:
                atomic_write(path, new_text.encode("utf-8"), expect=sha256(raw) if raw is not None else None)
                self.record.data.setdefault("settings", []).append({"path": str(path), "key": key, "missing": old_value is settings.MISSING, "old": None if old_value is settings.MISSING else old_value})
                return True
            except ChangedUnderneath:
                time.sleep(0.05)
        self.alerts.raise_(f"settings:{path}:{key}", f"agent-kit-sync did not change {key} in {path}, because the file kept changing while it wrote. The next sync tries again.", "agent-kit-sync status")
        return False
