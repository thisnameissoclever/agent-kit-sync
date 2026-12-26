"""Applying the user's choice to a held change."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path, PurePosixPath
from typing import Optional

from . import gitops, sections, toml
from .fsutil import ChangedUnderneath, atomic_write, private_dir, prune_empty_dirs, read_or_none, real, sha256
from .model import ConfigError, load_machine
from .paths import Layout
from .plan import INSTRUCTION_FILES
from .state import Alerts, Held, Index


def _confirm_in_terminal(summary: str) -> bool:
    if os.environ.get("CLAUDECODE") or os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_THREAD_ID") or not sys.stdin.isatty():
        return False
    sys.stdout.write(summary + "\nType yes to approve: ")
    sys.stdout.flush()
    return sys.stdin.readline().strip().lower() == "yes"


def resolve(layout: Layout, held_id: str, choice: str) -> int:
    held = Held(layout)
    entry = held.find(held_id or "")
    if entry is None:
        print(f"No held change with the identifier {held_id}. Run agent-kit-sync held to list them.")
        return 2
    if choice not in entry["choices"]:
        print(f"{choice} is not a choice for this change. Choices: {', '.join(entry['choices'])}")
        return 2
    machine = load_machine(layout)
    approving = choice in ("approve", "apply", "keep-and-sync", "use-this", "use-local", "use-remote", "config-replaces-local", "local-replaces-config", "delete-everywhere", "retry")
    if approving and machine.policy.get("approval") == "terminal" and not _confirm_in_terminal(entry["summary"]):
        print("This machine requires approval typed in an interactive terminal outside any agent session. Run the same command there.")
        return 3
    from .state import LOCK_WAIT_SECONDS, run_lock
    with run_lock(layout, wait=LOCK_WAIT_SECONDS):
        return _resolve_locked(layout, machine, held, entry, choice)


# The alert the engine raises with each kind of held change. Several held deletions share one alert.
ALERT_KEYS = {
    "edit": "held:{item_key}", "outgoing": "held:{item_key}", "setting": "setting:{setting_key}",
    "incoming": "incoming:{item_key}", "new-item": "incoming:{item_key}", "removal": "incoming:{item_key}",
    "collision": "collision:{app}|{item_key}", "deletion": "deletions", "checkout-edit": "checkout:{path}",
    "edit-conflict": "edit-conflict:{item_key}", "vault-conflict": "vault:{item_key}",
}


def alert_key(entry: dict):
    template = ALERT_KEYS.get(entry.get("kind", ""))
    if template is None:
        return None
    return template.format(item_key=entry.get("item_key", ""), setting_key=entry.get("setting_key", ""), app=entry.get("app", ""), path=entry.get("path", ""))


# The choices, by kind of held change, whose handler writes in the config repo checkout.
WRITES_CHECKOUT = {
    "edit": ("approve",), "outgoing": ("approve",), "setting": ("keep-and-sync",), "deletion": ("delete-everywhere",),
    "merge-conflict": ("use-this",), "checkout-edit": ("use-this",), "vault-conflict": ("use-local",),
}


def _resolve_locked(layout, machine, held, entry, choice) -> int:
    index = Index(layout)
    alerts = Alerts(layout)
    kind = entry["kind"]
    item_key = entry.get("item_key", "")
    handler = HANDLERS.get(kind)
    if handler is None:
        print(f"agent-kit-sync cannot resolve a held change of kind {kind}.")
        return 2
    if choice in WRITES_CHECKOUT.get(kind, ()):
        try:
            state = gitops.unfinished(layout.config)
            advice = None if state is None else gitops.unfinished_advice(layout.config, state)
        except gitops.GitReadError as error:
            print(f"Git could not read the state of the config repo checkout, so this held change stays as it is: {error}")
            return 1
        if advice is not None:
            print(advice + " This held change stays as it is; resolve it again after that.")
            return 1
    try:
        message = handler(layout, machine, index, entry, choice)
    except Refused as refusal:
        print(str(refusal))
        return 1
    except ConfigError as error:
        print(f"agent-kit-sync cannot read the config repo, so this held change stays as it is until the config repo is corrected: {error}")
        return 1
    except gitops.GitUnanswered:
        raise   # It may be another repository that did not answer; the command entry point says to run it again.
    except gitops.GitReadError as error:
        print(f"Git could not read the config repo, so this held change stays as it is: {error}")
        return 1
    if kind in ("edit", "outgoing", "edit-conflict"):
        if choice == "discard":
            _remember_discard(held, index, entry)
        folder = _keep_saved(layout, entry)  # The choice may write over the copies these were saved from.
        if folder is not None:
            message += f" What this held change saved is kept in {folder}."
    held.remove(entry["id"])
    info = index.items.get(item_key)
    if info and info.get("frozen") == entry["id"]:
        info.pop("frozen", None)
    index.save()
    key = alert_key(entry)
    if key and not any(alert_key(other) == key for other in held.all()):
        alerts.close(key)
    print(message + " Run agent-kit-sync sync to apply it now, or wait for the next sync.")
    return 0


# ---------------------------------------------------------------- handlers


def _edit(layout, machine, index, entry, choice):
    """A local edit held because it failed the checks, could not be carried back, or waits on outgoing policy."""
    item_key = entry["item_key"]
    module, _item = item_key.split("/", 1)
    root = _module_root(layout, module)
    if choice == "approve" and entry.get("deletes_item"):
        _delete_from_config(layout, index, item_key)
        return f"Approved deleting {item_key}; it is deleted from the config repo, and the next sync commits and pushes the deletion."
    if choice in ("approve",):
        from .engine import PinNotMoved, installed_base, moved_sources, own_failure_text, pin_in_effect, record_own_version, source_digest
        from .model import Module
        files = {rel: Held(layout).blob(entry, number) for number, rel in entry.get("sources", {}).items()}
        owner = Module(module, root, root != layout.config / "modules" / module)
        before = {rel: read_or_none(root / Path(*PurePosixPath(rel).parts)) for rel in files}
        recorded = entry.get("before")
        if files and recorded is None:
            # Held by an earlier version, which recorded no sources, so nothing tells what the edit was based on.
            raise Refused(
                f"An earlier version of agent-kit-sync held this edit to {item_key} without recording what it was based on, so approving it "
                "could undo a change another machine made since. The edit stays held, and the copy you edited keeps it. Save your edit "
                f"somewhere else, run agent-kit-sync held resolve {entry['id']} discard, and make the edit again after the next sync.")
        missing = sorted(rel for rel, blob in files.items() if blob is None and rel not in entry.get("deleted", []))
        if missing:
            # A held file that is gone from this machine's state is not a deletion the edit made.
            raise Refused(
                f"The saved copy of {', '.join(missing)} from this held edit to {item_key} is missing, so approving it would delete "
                "that file from the config repo. The edit stays held, and the copy you edited keeps it. Save your edit somewhere else, "
                f"run agent-kit-sync held resolve {entry['id']} discard, and make the edit again after the next sync.")
        moved = sorted(rel for rel, blob in files.items() if blob != before[rel] and source_digest(before[rel]) != (recorded or {}).get(rel))
        if moved:
            raise Refused(
                f"The config repo changed {', '.join(moved)} of {item_key} since this edit was held, and approving it would write the held "
                "files over that change. The edit stays held, and the copy you edited keeps it. To keep both, "
                f"save your edit somewhere else, then run agent-kit-sync held resolve {entry['id']} discard: the next sync replaces the edited copies "
                "with the version this machine installs, and you can make your edit again on that version.")
        _save_later_edits(layout, machine, index, entry, choice)
        try:
            base = installed_base(layout.config, machine, index, owner, item_key)
            other_source = base is not None and moved_sources(layout.config, owner, base, files, before)
        except gitops.GitReadError as error:
            raise Refused(
                f"agent-kit-sync could not read the version of {item_key} installed here, so it cannot tell whether approving this edit "
                f"would write over a change that is not installed here: {error}. The edit stays held, and the copy you edited keeps it. "
                "Try again once Git can read the config repo.") from None
        if other_source:
            base = None  # The installed version is not the source the edit was held from, so it cannot be built on.
        for rel, blob in files.items():
            target = root / Path(*PurePosixPath(rel).parts)
            if blob is None:
                if target.exists():
                    target.unlink()
                    prune_empty_dirs(target.parent, root)
            else:
                atomic_write(target, blob)
        warning = ""
        if base is not None:
            pin_key = pin_in_effect(machine, item_key)
            try:
                # The approved edit is this machine's own work, so it is the version installed here from now on.
                record_own_version(layout, machine, index, owner, item_key, base, files, {})
            except gitops.GitError as error:
                if pin_key:
                    warning = f" agent-kit-sync could not record the version of {item_key} with this edit ({error}). " + own_failure_text(item_key, pin_key, recorded=False)
                elif error.code == -1:   # Git ran past its time limit.
                    warning = (f" agent-kit-sync could not record the version of {item_key} with this edit ({error}). Nothing needs repair: the next "
                               "sync tries again to install the config repo's version, which holds the edit. Until it installs here, a change from "
                               "another machine to it is judged together with the edit.")
                else:
                    warning = (f" agent-kit-sync could not record the version of {item_key} with this edit ({error}), so until the config repo's version "
                               "installs here, a change from another machine to it is judged together with the edit.")
            except PinNotMoved as error:
                warning = (f" agent-kit-sync could not move the pin of {error.key} in the machine file ({error}). "
                           + own_failure_text(item_key, error.key, recorded=True))
        # The next sync writes the approved source to this machine's copies, and does not read the
        # edited copies as a new edit.
        index.items.setdefault(item_key, {})["force"] = True
        index.approvals["outgoing:" + item_key] = "1"
        return f"Approved the edit to {item_key}; it is committed and pushed at the next sync." + warning
    if choice == "retry":
        return f"agent-kit-sync will try to carry the edit to {item_key} back again; fix the problem in the installed copy first."
    _save_later_edits(layout, machine, index, entry, choice)
    # Discard: the next run overwrites the installed copies and blocks with the config repo's version.
    index.items.setdefault(item_key, {})["force"] = True
    return f"Discarded the edit to {item_key}; its installed copies go back to the config repo's version."


def _setting(layout, machine, index, entry, choice):
    key = entry["setting_key"]
    record = index.settings.get(key)
    if record is None:
        return "That setting is no longer synced."
    record.pop("held", None)
    if choice == "keep-and-sync":
        value = json.loads(Held(layout).blob(entry, "value").decode("utf-8"))
        if record.get("mode") == "contains" and isinstance(value, list):
            value = [v for v in (record.get("value") or []) if v in value]
        module, item = entry["item_key"].split("/", 1)
        path = _module_root(layout, module) / "module.toml"
        from . import tomledit
        text = path.read_text(encoding="utf-8")
        atomic_write(path, tomledit.set_field(text, "settings", item, "value", value).encode("utf-8"))
        record["written"] = value
        return f"Kept the new value of {record['key']} and wrote it to the config repo."
    if choice == "always-restore":
        if key not in index.always_restore:
            index.always_restore.append(key)
    record["force"] = True
    return f"agent-kit-sync will put back the synced value of {record['key']}."


def _incoming(layout, machine, index, entry, choice):
    item_key = entry["item_key"]
    if entry.get("module_fields"):
        # A change to where a whole module installs. Both choices use the change as it was held, never
        # the working tree, which may hold a later one.
        if choice == "apply":
            index.approvals["fields:" + item_key] = entry["digest"]
            return f"Approved the change to where module {item_key} installs."
        record = index.modules.setdefault(item_key, {})
        record["declined"] = entry["digest"]
        kept = ("this machine keeps installing it as before" if "apps" in record else
                "this machine has no earlier apps and requirements to install it with, so the module stays exactly as installed and its other changes wait")
        return f"Declined the change to where module {item_key} installs; {kept}. Run agent-kit-sync override {item_key} remove to be asked again."
    if choice == "apply":
        from .engine import Engine, item_fingerprint
        engine = Engine(layout)
        _inv, modules = engine.load_modules()
        module = next((m for m in modules if m.name == item_key.split("/", 1)[0]), None)
        item = next((i for i in module.items if i.key == item_key), None) if module else None
        if item is not None:
            from .tree import Tree
            index.approvals[item_key] = item_fingerprint(module, item, Tree(module.root))
        else:
            index.items.pop(item_key, None)  # A removal: forget the item so it is removed.
        return f"Approved the change to {item_key}."
    data = toml.load_file(layout.machine_file)
    overrides = data.setdefault("overrides", {})
    if entry["kind"] == "new-item":
        overrides[item_key] = {"kind": "disable"}
        message = f"Declined {item_key}; it is disabled on this machine."
    else:
        commit = index.items.get(item_key, {}).get("commit") or gitops.head(layout.config)
        overrides[item_key] = {"kind": "pin", "commit": commit}
        message = f"Declined the change to {item_key}; this machine keeps the earlier version (pinned at {commit[:12]})."
    atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
    return message


def _deletion(layout, machine, index, entry, choice):
    item_key = entry["item_key"]
    if choice == "restore":
        for key in [k for k, e in index.copies.items() if e["item_key"] == item_key]:
            index.drop_copy(key)
        for records in (index.blocks, index.legacy_blocks):
            for key in [k for k, e in records.items() if e["item_key"] == item_key]:
                del records[key]
        return f"{item_key} will be installed again."
    if choice == "disable-here":
        data = toml.load_file(layout.machine_file)
        data.setdefault("overrides", {})[item_key] = {"kind": "disable"}
        atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
        return f"{item_key} is disabled on this machine and stays everywhere else."
    _delete_from_config(layout, index, item_key)
    return f"{item_key} is deleted from the config repo; every machine removes it at its next sync."


def _delete_from_config(layout, index, item_key: str) -> None:
    """Delete an item from the config repo checkout, for the next sync to commit and push.

    The item is also forgotten here, so the next sync removes its copies on this machine as a
    deletion this machine made, instead of holding it as a removal that came from the config repo.
    """
    from .engine import Engine
    engine = Engine(layout)
    _inv, modules = engine.load_modules()
    module, item = engine._module_item(modules, item_key)
    if module is not None and module.source == "builtin":
        raise Refused(f"{item_key} comes with agent-kit-sync, so it cannot be deleted everywhere; choose restore or disable-here.")
    if module is not None and item is not None:
        engine._delete_item(module, item)
    index.items.pop(item_key, None)


def _merge(layout, machine, index, entry, choice):
    path = entry.get("path")
    if choice == "use-this" and path:
        blob = Held(layout).blob(entry, "ours")
        if blob is not None:
            atomic_write(layout.config / path, blob)
            return f"Wrote this machine's version of {path} to the config repo checkout, for the next sync to commit if it differs."
    return f"Left {path} in the config repo checkout as it is."


class Refused(Exception):
    """A choice that cannot be applied now; the held change stays."""


def _checkout_edit(layout, machine, index, entry, choice):
    path = entry.get("path")
    if choice == "use-this" and path:
        held = Held(layout)
        blob = held.blob(entry, "ours")
        if blob is not None:
            target = layout.config / path
            expected = None if entry.get("set_back_absent") else held.blob(entry, "set-back")
            current = read_or_none(target)
            if current != expected and current != blob:
                saved = entry.get("files", {}).get("ours", "")
                raise Refused(f"{path} changed after agent-kit-sync set it back, so the saved version would replace those changes. "
                              f"Compare {saved} with {target}, copy what you need by hand, then resolve this with discard.")
            atomic_write(target, blob)
            return f"The saved version of {path} is back in the config repo checkout. Fix what the checks reported before the next sync, or it is set back again."
    return f"Discarded the saved version of {path}."


def _edit_conflict(layout, machine, index, entry, choice):
    """One copy's change that carrying back another copy's edit did not keep."""
    item_key = entry.get("item_key", "")
    record = (entry.get("copies") or [None])[0]
    if choice == "discard":
        if record and "name" not in record:
            return f"Dropped the deletion of {record['path']}; {item_key} keeps the edit."
        if entry.get("unrecorded"):
            return f"Dropped the saved text of {item_key}; " + ("the block stays removed." if entry.get("removed") else "the config repo's text stays.")
        return f"Kept the other edit of {item_key}."
    saved = Held(layout).blob(entry, record["name"]) if record and "name" in record else None
    if saved is None:
        # Such as an entry an earlier version made, which recorded no copy to write into.
        files = ", ".join(entry.get("files", {}).values()) or "none"
        raise Refused(f"agent-kit-sync cannot put this edit back itself. Saved files: {files}. Copy what you want into an installed "
                      f"copy of {item_key}, sync, then resolve this with discard.")
    path = Path(record["path"])
    on_record = (index.blocks if record["block"] else index.copies).get(record["key"])
    if on_record is None and record["block"]:
        # A change held by an earlier version, whose key for a block had no path.
        on_record = index.blocks.get(index.block_key(record["app"], record["path"], record["key"].rsplit("|", 1)[-1]))
    if on_record is None:
        raise Refused(f"agent-kit-sync no longer installs the copy at {path}. The edit stays saved; see agent-kit-sync held show {entry['id']}.")
    if any(other["kind"] in ("edit", "outgoing", "deletion", "collision") and other.get("item_key") == item_key for other in Held(layout).all()):
        raise Refused(f"Another held change of {item_key} waits; resolve it first. The edit stays saved here.")
    raw = read_or_none(path)
    if record["block"]:
        try:
            block = sections.extract(raw.decode("utf-8")).get(on_record["key"]) if raw is not None else None
        except (sections.MarkerError, UnicodeDecodeError):
            block = None
        current = None if block is None else block.encode("utf-8")
        written = on_record.get("content", "").encode("utf-8")
    else:
        current, written = raw, index.rendered(record["key"])
    if current is None or not _as_written(current, on_record["hash"], written):
        raise Refused(f"{path} changed since agent-kit-sync last wrote it, so writing the saved edit there could lose that change. "
                      "Run agent-kit-sync sync first, then choose again. The edit stays saved here.")
    replaced = layout.state / "resolved" / entry["id"] / ("replaced-" + record["name"])
    atomic_write(replaced, current)
    if record["block"]:
        text = sections.apply(raw.decode("utf-8"), {on_record["key"]: saved.decode("utf-8")}, [on_record["key"]])
        atomic_write(path, text.encode("utf-8"), expect=sha256(raw))
    else:
        atomic_write(path, saved, executable=on_record.get("executable"), expect=sha256(raw))
    return f"Wrote the saved edit into {path}; the next sync carries it back in place of the other edit. What it replaced there is kept in {replaced}."


def _as_written(current: bytes, written_hash: str, written: Optional[bytes]) -> bool:
    """Whether a copy or block is as agent-kit-sync last wrote it, apart from its line breaks."""
    from .engine import same_line_breaks
    return sha256(current) == written_hash or sha256(same_line_breaks(current, written)) == written_hash


def _save_later_edits(layout, machine, index, entry, choice) -> None:
    """Refuse `choice`, which writes over the item's copies, when one holds an edit the entry has not
    saved, such as one made while it was held; the entry saves it first."""
    from .engine import saved_edit
    item_key = entry["item_key"]
    records = entry.get("copies") or []
    found = []   # (record, content, hash of the file or block)
    for key, copy in index.copies.items():
        current = read_or_none(Path(copy["path"])) if copy["item_key"] == item_key and not copy.get("scoped") else None
        if current is not None and not _as_written(current, copy["hash"], index.rendered(key)):
            found.append(({"key": key, "app": copy["app"], "path": copy["path"], "block": False}, current, sha256(current)))
    own = {(block["app"], block["path"], block["key"]) for block in index.blocks.values()}
    for key, block in list(index.blocks.items()) + list(index.legacy_blocks.items()):
        if block["item_key"] != item_key or block["app"] not in machine.apps:
            continue
        path = machine.app_homes[block["app"]] / INSTRUCTION_FILES[block["app"]]
        # A file is compared with its own record, or with an earlier version's record when it has none.
        if block.get("path", str(real(path))) != str(real(path)) or ("path" not in block and (block["app"], str(real(path)), block["key"]) in own):
            continue
        raw = read_or_none(path)
        try:
            text = sections.extract(raw.decode("utf-8")).get(block["key"]) if raw is not None else None
        except (sections.MarkerError, UnicodeDecodeError):
            continue  # A sync writes no block into a file whose markers do not pair up.
        if text is None:
            continue
        current = text.encode("utf-8")
        if not _as_written(current, block["hash"], block.get("content", "").encode("utf-8")):
            found.append(({"key": key, "app": block["app"], "path": str(path), "block": True}, current, sha256(current)))
    data, unsaved = {}, []
    for record, content, digest in found:
        # A block's key from an earlier version has no path, so blocks are matched by their section.
        if any(other.get("found") == digest and (other["key"] == record["key"] or (
                record["block"] and other.get("block") and other["app"] == record["app"] and other["key"].rsplit("|", 1)[-1] == record["key"].rsplit("|", 1)[-1])) for other in records):
            continue
        record.update(saved_edit(record, content, digest))
        data[record["name"]] = content
        unsaved.append(record)
    if not unsaved:
        return
    Held(layout).save_more(entry["id"], data, unsaved)
    raise Refused(f"{', '.join(record['path'] for record in unsaved)} changed since this change to {item_key} was held, and {choice} "
                  f"would write over that. This held change saves it now; see agent-kit-sync held show {entry['id']}. "
                  f"Run the same command again to {choice}.")


def _remember_discard(held, index, entry) -> None:
    """Remember the text of each block a discarded change saved, on the earlier record of that block, so a sync
    in any other folder of the app does not save the same text again. A block saved as it was found keeps the
    line breaks of a file saved with Windows ones, which a sync compares without them, so both forms are kept."""
    from .engine import same_line_breaks
    for record in entry.get("copies") or []:
        saved = held.blob(entry, record["name"]) if record.get("block") and "name" in record else None
        for marker in index.legacy_blocks.values() if saved is not None else ():
            if (marker["item_key"], marker["app"], marker["key"]) == (entry.get("item_key"), record["app"], record["key"].rsplit("|", 1)[-1]):
                for text in (saved, same_line_breaks(saved, marker.get("content", "").encode("utf-8"))):
                    if sha256(text) not in marker.setdefault("discarded", []):
                        marker["discarded"].append(sha256(text))


def _keep_saved(layout, entry) -> Optional[Path]:
    """Copy what a held change saved to a folder that stays after the entry is gone."""
    held = Held(layout)
    folder = None
    for name in entry.get("files", {}):
        data = held.blob(entry, name)
        if data is not None:
            folder = layout.state / "resolved" / entry["id"]
            atomic_write(folder / name, data)
    return folder


def _collision(layout, machine, index, entry, choice):
    group = f"{entry['app']}|{entry['item_key']}"
    if choice == "config-replaces-local":
        index.approvals["replace:" + group] = entry.get("place", "1")  # A file kept at a fixed place is approved for that place only.
        return f"The config repo's {entry['item_key']} replaces the one already in that app, after a backup."
    if choice == "skip":
        data = toml.load_file(layout.machine_file)
        data.setdefault("overrides", {})[entry["item_key"]] = {"kind": "disable"}
        atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
        return f"{entry['item_key']} is disabled on this machine; the existing one stays."
    return "Use agent-kit-sync add with the existing file to replace or merge the config repo's version, then resolve this again with config-replaces-local."


def _vault_conflict(layout, machine, index, entry, choice):
    from . import keychain, vault
    from .engine import Engine
    item_key = entry["item_key"]
    _inv, modules = Engine(layout).load_modules()
    module = next((m for m in modules if m.name == item_key.split("/", 1)[0]), None)
    item = next((i for i in module.items if i.kind == "vault_file" and i.key == item_key), None) if module else None
    if module is None or item is None:
        return f"Vault item {item_key} is no longer in the config repo."
    target = item.data["target"]
    repository = item.data.get("repository")
    vault_name = item.data.get("vault", "default")
    root, dest, status = vault.resolve_destination(layout, machine, target, repository)
    if status != "ok" or dest is None:
        raise Refused(f"Target destination for {item_key} is unavailable on this machine ({status}).")
    passphrase = keychain.get_passphrase(layout, vault=vault_name)
    if not passphrase:
        raise Refused(f"Vault '{vault_name}' is locked on this machine. Unlock it via `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui` first.")
    bundle_path = module.root / Path(*PurePosixPath(item.data["bundle"]).parts)
    if choice == "use-local":
        local_bytes = read_or_none(dest)
        if local_bytes is None:
            raise Refused(f"Local target {dest} does not exist.")
        try:
            bundle_bytes = vault.encrypt_bytes(local_bytes, passphrase)
        except vault.VaultError as error:
            raise Refused(str(error)) from None
        atomic_write(bundle_path, bundle_bytes)
        bundle_sha = sha256(bundle_bytes)
        index.vault[item_key] = {
            "plain_sha256": sha256(local_bytes),
            "bundle_sha256": bundle_sha,
            "carried_bundle_sha256": bundle_sha,
            "target": target,
            "repository": repository or "",
        }
        return f"Encrypted the local copy of {item_key} into the vault."
    bundle_bytes = read_or_none(bundle_path)
    if bundle_bytes is None:
        raise Refused(f"Encrypted bundle {bundle_path} is missing.")
    try:
        remote_plain = vault.decrypt_bytes(bundle_bytes, passphrase)
    except vault.VaultError as error:
        raise Refused(str(error)) from None
    local_bytes = read_or_none(dest)
    recorded_local = entry.get("local_sha256")
    if local_bytes is not None and recorded_local and sha256(local_bytes) != recorded_local:
        raise Refused(f"{dest} changed since this conflict was held. Save any changes first or sync again.")
    if root is None:
        (layout.local / "secrets").mkdir(parents=True, exist_ok=True)
        private_dir(layout.local / "secrets")
    elif not vault._ensure_git_ignored(root, target):
        raise Refused(f"Could not add {target} to .git/info/exclude in {root}.")
    try:
        atomic_write(dest, remote_plain, mode=0o600, expect=None if local_bytes is None else sha256(local_bytes))
    except (OSError, ChangedUnderneath) as error:
        raise Refused(str(error)) from None
    index.vault[item_key] = {
        "plain_sha256": sha256(remote_plain),
        "bundle_sha256": sha256(bundle_bytes),
        "target": target,
        "repository": repository or "",
    }
    return f"Decrypted the vault bundle for {item_key} onto {dest}."


HANDLERS = {
    "edit": _edit, "outgoing": _edit, "setting": _setting, "incoming": _incoming, "new-item": _incoming, "removal": _incoming,
    "deletion": _deletion, "merge-conflict": _merge, "edit-conflict": _edit_conflict, "collision": _collision,
    "checkout-edit": _checkout_edit, "vault-conflict": _vault_conflict,
}


def _module_root(layout: Layout, module: str) -> Path:
    local = layout.local_modules / module
    return local if local.is_dir() else layout.config / "modules" / module
