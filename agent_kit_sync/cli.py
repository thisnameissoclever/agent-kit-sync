"""The agent-kit-sync command."""

from __future__ import annotations
from . import processes

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import VERSION, gitops, toml
from .fsutil import ChangedUnderneath
from .paths import Layout, antigravity_plugin_dir, kit_dir


def layout_from_env() -> Layout:
    return Layout(kit_dir())


def say(text: str = "") -> None:
    sys.stdout.write(text + "\n")


# ---------------------------------------------------------------- sync


def cmd_sync(args, layout: Layout) -> int:
    from .background import retain_worker_lease
    from .engine import Engine, QUIET_SECONDS
    from .model import ConfigError
    from .notify import notify
    from .state import LOCK_WAIT_SECONDS, LockBusy, allow_hook_work, hook_work_blocked, request_rerun, run_lock, take_rerun, uninstall_mark
    mark = uninstall_mark(layout)
    if args.background and hook_work_blocked(layout):
        return 0   # A worker asked for by a hook never installs again after an uninstall.
    if args.background and not retain_worker_lease(layout.root):
        request_rerun(layout)
        return 0
    if args.quiet_wait:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and _recent_edit(layout, QUIET_SECONDS):
            time.sleep(2)
    code = 0
    try:
        for round_ in range(2):
            engines: list = []
            with run_lock(layout, wait=0 if args.background else LOCK_WAIT_SECONDS):
                if uninstall_mark(layout) != mark:
                    if not args.background:
                        say("An uninstall of agent-kit-sync was started while this sync waited, so it did nothing.")
                    return code
                if not args.background:
                    allow_hook_work(layout)
                for attempt in range(3):
                    take_rerun(layout)
                    code = _one_run(args, layout, engines)
                    if not take_rerun(layout):
                        break
                    if attempt == 2:
                        request_rerun(layout)  # Preserve work deferred beyond the bounded loop.
            if engines:
                _push_mirrors(args, engines[-1])
            # A background run asked for while a push held this worker is done now rather than at the next edit.
            if not (args.background and round_ == 0 and (layout.state / "rerun").exists()):
                break
        return code
    except LockBusy:
        request_rerun(layout)
        if not args.background:
            say("Another agent-kit-sync run is in progress; it will run again when it finishes.")
        return 1 if getattr(args, "must_run", False) else 0   # A caller that goes on only after a sync.
    except Exception as error:  # Every failure must reach the user, not only the log.
        import traceback
        from .state import Alerts
        detail = f"{type(error).__name__}: {error}"
        message = f"An agent-kit-sync sync failed: {detail[:300]}. The full error is in {layout.logs / 'sync-background.log'}."
        notice, said = f"A sync failed: {detail[:150]}", detail
        if isinstance(error, gitops.GitError) and error.code == -1:   # Git ran past its time limit; nothing needs repair.
            message = said = f"An agent-kit-sync sync stopped before finishing: {error}. The next sync tries again."
            notice = "A sync stopped before finishing, because Git did not answer in time. The next sync tries again."
        try:
            Alerts(layout).raise_("run", message, "agent-kit-sync sync")
            from .notify import notify
            notify("agent-kit-sync", notice)
        except Exception:
            pass
        sys.stderr.write(traceback.format_exc())
        if not args.background:
            say(f"agent-kit-sync: {said}")
        return 2


def _recent_edit(layout: Layout, seconds: float) -> bool:
    try:
        index = json.loads((layout.state / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    now = time.time()
    for entry in index.get("copies", {}).values():
        try:
            if now - os.stat(entry["path"]).st_mtime < seconds:
                return True
        except OSError:
            continue
    return False


def _push_mirrors(args, engine) -> None:
    """The mirror pushes of the last run, made after the sync lock is released."""
    if not engine.mirrors_due:
        return
    from .dispatch import waits_for_user
    from .notify import notify
    before = {alert["id"] for alert in engine.alerts.open()}
    notes = len(engine.report.notes)
    engine.run_pending_mirrors()
    fresh = [alert for alert in engine.alerts.open() if alert["id"] not in before and not waits_for_user(alert)]
    if fresh:
        notify("agent-kit-sync", fresh[0]["message"] if len(fresh) == 1 else f"{len(fresh)} problems need your attention. Run agent-kit-sync status.")
    if not args.background:
        for note in engine.report.notes[notes:]:
            say(note)
        for alert in fresh:
            say(f"Alert: {alert['message']}")


def _one_run(args, layout: Layout, engines: Optional[list] = None) -> int:
    """One sync. With `engines`, the caller holds the sync lock: the engine is added to it and the caller pushes its mirrors after
    letting go of the lock. Without it, the run pushes its own mirrors."""
    from .dispatch import waits_for_user
    from .engine import Engine
    from .model import load_machine
    from .notify import notify
    from .register import register
    from .selfupdate import update
    from .state import Alerts
    machine = load_machine(layout)
    alerts = Alerts(layout)
    network = not args.offline
    if not machine.cloud and not getattr(args, "quiet_wait", False):
        outcome, detail = update(layout, machine.policy.get("tool_updates", "apply"), network)
        if outcome == "failed":
            alerts.raise_("tool-update", f"An agent-kit-sync update failed its self-test, so this machine stays on the version it has. {detail[-200:]}", "agent-kit-sync status")
        elif outcome == "held":
            alerts.raise_("tool-update", f"agent-kit-sync version {detail} is available. This machine's policy asks before updating.", "agent-kit-sync update --apply", waiting=True)
        elif outcome in ("updated", "current"):
            alerts.close("tool-update")
            _offline_count(layout, reset=True)
        if outcome == "offline" and network and _offline_count(layout) >= 20:
            alerts.raise_("tool-update", f"agent-kit-sync could not check its own repository in 20 runs, so it is not updating. {detail[-200:]}", "agent-kit-sync doctor")
    before = {alert["id"] for alert in alerts.open()}
    added_notes = _add_new_apps(layout, alerts)   # Before the engine reads the machine file, so this run installs for them.
    engine = Engine(layout)
    engine.throttle_fetch = bool(getattr(args, "quiet_wait", False))
    engine.run_mirrors = bool(getattr(args, "mirrors", True))
    engine.defer_mirrors = engines is not None
    if engines is not None:
        engines.append(engine)
    report = engine.run(network=network)
    report.notes[:0] = added_notes
    alerts.close("run")
    try:
        kiro_problems: list = []
        changed = register(layout, engine.machine, engine.index.hooks, kiro_problems)
        if kiro_problems:
            alerts.raise_("register-kiro", f"agent-kit-sync could not register its hooks in Kiro: {kiro_problems[0]}", "agent-kit-sync doctor")
        else:
            alerts.close("register-kiro")
        from .codex_trust import settle
        settle(layout, engine.machine, engine.index.hooks, alerts, bool(changed.get("codex")))
    except ValueError as error:
        alerts.raise_("register", f"agent-kit-sync could not register its hooks: {error}", "agent-kit-sync doctor")
    fresh = [alert for alert in alerts.open() if alert["id"] not in before and not waits_for_user(alert)]
    if fresh and not machine.cloud:
        notify("agent-kit-sync", fresh[0]["message"] if len(fresh) == 1 else f"{len(fresh)} problems need your attention. Run agent-kit-sync status.")
    if not args.background:
        _print_report(report)
        for alert in alerts.open():
            say(f"Alert: {alert['message']}")
    else:
        for note in added_notes:
            say(note)   # A background run's output goes to its log.
    return 1 if report.errors else 0


def _add_new_apps(layout: Layout, alerts) -> List[str]:
    """Add newly installed apps to the machine file and return a note for each; a failure is an alert, never a stopped sync."""
    from .commands import add_new_apps, new_app_note, record_added_apps
    try:
        added = add_new_apps(layout)
    except (OSError, ValueError, ChangedUnderneath) as error:
        alerts.raise_("new-apps", f"agent-kit-sync could not add newly installed apps to {layout.machine_file}: {type(error).__name__}: {error}", "agent-kit-sync doctor")
        return []
    alerts.close("new-apps")
    if not added:
        return []   # Nothing to remember, so the record is neither created nor rewritten.
    record_added_apps(layout, added)
    return [new_app_note(layout, name) for name in added]


def _offline_count(layout: Layout, reset: bool = False) -> int:
    path = layout.state / "tool-offline"
    try:
        count = 0 if reset else int(path.read_text() or "0") + 1
    except (OSError, ValueError):
        count = 0 if reset else 1
    try:
        layout.state.mkdir(parents=True, exist_ok=True)
        path.write_text(str(count))
    except OSError:
        pass
    return count


def _print_report(report) -> None:
    lines = []
    if report.edits:
        lines.append("Carried back: " + ", ".join(sorted(set(report.edits))))
    if report.deletions:
        lines.append("Deleted everywhere: " + ", ".join(report.deletions))
    if report.installed:
        lines.append(f"Wrote {len(report.installed)} installed copies or settings")
    if report.removed:
        lines.append(f"Removed {len(report.removed)} installed copies")
    if report.merged:
        lines.append("Merged changes from the config repo")
    if report.pushed:
        lines.append("Pushed to the config repo")
    if report.held:
        lines.append(f"Held {len(set(report.held))} changes; run agent-kit-sync held")
    for note in report.notes:
        lines.append(note)
    for error in report.errors:
        lines.append("Error: " + error)
    say("\n".join(lines) if lines else "Everything is in sync.")


# ---------------------------------------------------------------- hook


def cmd_hook(args, layout: Layout, launcher: Path) -> int:
    from .dispatch import main as dispatch_main
    return dispatch_main(layout.root, launcher, args.app, args.event)


def cmd_run_hook(args, layout: Layout) -> int:
    """Run one synced hook directly, as a subagent definition's own hook does."""
    import subprocess
    try:
        index = json.loads((layout.state / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    module, _, name = args.hook.partition("/")
    hook = next((h for h in index.get("hooks", []) if h["module"] == module and h["name"] == name), None)
    if hook is None:
        sys.stderr.write(f"agent-kit-sync has no hook {args.hook} on this machine.\n")
        return 2
    from . import runtimes
    runtime_name = hook.get("runtime", "python")
    runtime = [runtimes.bash() or "bash"] if runtime_name == "bash" else {"python": [sys.executable], "node": ["node"]}.get(runtime_name, [])
    data = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
    try:
        from .dispatch import DEFAULT_HOOK_SECONDS, caller, hook_args
        try:
            payload = json.loads(data.decode("utf-8")) if data else {}
        except (ValueError, UnicodeDecodeError):
            payload = {}
        # Claude Code runs the hook a subagent definition names, and Cursor runs Claude Code's.
        calling = os.environ.get("AGENT_KIT_SYNC_APP") or caller("claude", payload if isinstance(payload, dict) else {})
        result = processes.run(runtime + [hook["path"]] + hook_args(hook, calling) + list(args.rest), input=data, timeout=hook.get("timeout", DEFAULT_HOOK_SECONDS))
    except subprocess.TimeoutExpired:
        sys.stderr.write(f"agent-kit-sync: the {args.hook} hook timed out.\n")
        return 2 if hook.get("on_failure") == "closed" else 1
    if result.returncode not in (0, 2) and hook.get("on_failure") == "closed":
        return 2
    return result.returncode


def cmd_run_mcp(args, layout: Layout) -> int:
    """Run one synced MCP server directly with injected runtime secrets."""
    from . import mcp_sync
    return mcp_sync.run_mcp(layout, args.server)


# ---------------------------------------------------------------- status and held


def cmd_status(args, layout: Layout) -> int:
    from .engine import Engine
    from .state import Alerts, Held
    from .model import ConfigError, policy_lines
    engine = Engine(layout)
    say(f"agent-kit-sync {VERSION} on {engine.machine.name}; apps: {', '.join(engine.machine.apps) or 'none'}")
    from .state import HOOKS_BLOCKED_NOTE, hook_work_blocked
    if hook_work_blocked(layout):
        say(HOOKS_BLOCKED_NOTE)
    head, unread = None, None
    try:
        head = gitops.head(layout.config) if (layout.config / ".git").exists() else None
    except gitops.GitReadError as error:
        unread = error  # The rest of the status still shows; the command fails.
    say(f"Config repo commit: {head[:12] if head else 'could not be read' if unread else 'none'}")
    say("Policy, with where each row comes from:")
    for line in policy_lines(engine.machine) + engine.machine.policy_notes:
        say(line)
    for line in engine.machine.policy_problems:
        say(f"Policy problem: {line}")
    try:
        _inventory, modules = engine.load_modules()
    except ConfigError as error:
        # Show the rest of the status; a config repo that cannot be read still fails the command.
        config_error, skipped, scoped_decisions = str(error), {}, []
    else:
        from .plan import Planner
        from .tree import Tree
        scoped_keys = {item.key for module in modules for item in module.items if item.scoped_to_repositories} & set(engine.index.scoped_items)
        status_plan = Planner(layout, engine.machine, modules, lambda m, i: Tree(m.root), engine.index.scope, scoped_keys).build()
        config_error, skipped, scoped_decisions = None, status_plan.skipped, status_plan.scoped
    say(f"Installed copies: {len(engine.index.copies)}; sections: {len(engine._current_blocks())}; settings: {len(engine.index.settings)}; hooks: {len(engine.index.hooks)}")
    say(f"Vault files tracked: {len(engine.index.vault)}; managed MCP servers: {len(engine.index.mcp)}")
    for name, reason in sorted(skipped.items()):
        say(f"Skipped module {name}: {reason}")
    from .placement import report
    for line in report(engine.index, [] if config_error else modules):
        say(line)
    from . import hook_scope
    for line in hook_scope.report(engine.index.hooks, layout.root, [] if config_error else modules, engine.machine.overrides):
        say(line)
    if not config_error:
        from . import mirrors
        for line in mirrors.report(layout, status_plan.mirrors):
            say(line)
        for spec in status_plan.mirrors:
            if spec.key not in engine.index.items:
                say(f"Mirror {spec.key} is not installed on this computer yet, so no sync pushes its copies.")
    from .commands import scoped_report
    scoped_notes, scoped_problems = scoped_report(layout, engine.machine, engine.index, scoped_decisions)
    for line in scoped_notes:
        say(line)
    for line in scoped_problems:
        say(f"Sections for named repositories: {line}")
    from .engine import fields_digest, module_fields
    current = {} if config_error else {module.name: fields_digest(module_fields(module)) for module in modules if not module.local}
    for name, record in sorted(engine.index.modules.items()):
        if not record.get("declined"):
            continue
        if not config_error and current.get(name) != record["declined"]:
            say(f"Module {name}: this machine declined an earlier change to where it installs; the config repo has changed it since, and the next sync judges the new change.")
        elif "apps" in record:
            say(f"Module {name}: this machine declined the config repo's change to where it installs and keeps the earlier apps and requirements. Run agent-kit-sync override {name} remove to be asked again.")
        else:
            say(f"Module {name}: this machine declined the config repo's change to where it installs and has no earlier apps and requirements to install it with, so the module stays exactly as installed and its other changes wait. Run agent-kit-sync override {name} remove to be asked again.")
    from .plan import INSTRUCTION_FILES
    for app, file_name in INSTRUCTION_FILES.items():
        if app in engine.machine.apps:
            path = engine.machine.app_homes[app] / file_name
            if path.exists():
                say(f"{path}: {path.stat().st_size:,} bytes")
    if "antigravity" in engine.machine.apps:
        plugin_dir = antigravity_plugin_dir(engine.machine.app_homes["antigravity"])
        rules_dir = plugin_dir / "rules"
        if plugin_dir.is_dir() or rules_dir.is_dir():
            count = sum(1 for child in rules_dir.iterdir() if child.is_file()) if rules_dir.is_dir() else 0
            say(f"{plugin_dir}: {count} rule file(s)")
    if "kiro" in engine.machine.apps:
        steering = engine.machine.app_homes["kiro"] / "steering"
        if steering.is_dir():
            say(f"{steering}: {sum(1 for child in steering.glob('agent-kit-sync--*.md'))} steering file(s)")
    from .commands import added_app_lines, unlisted_apps
    for line in added_app_lines(layout, engine.machine) + unlisted_apps(engine.machine):
        say(line)
    held = Held(layout).all()
    alerts = Alerts(layout).open()
    if held:
        say(f"Held changes: {len(held)}; run agent-kit-sync held")
    for alert in alerts:
        say(f"Alert: {alert['message']}")
    unsynced = _unsynced(engine)
    if unsynced:
        say("Not in the inventory:")
        for path in unsynced[:30]:
            say(f"  {path}")
        if len(unsynced) > 30:
            say(f"  ... and {len(unsynced) - 30} more")
    if unread:
        say(f"Problem: agent-kit-sync could not read the config repo's history: {unread}")
    if config_error:
        say(f"Problem: agent-kit-sync cannot read the config repo, so nothing installs until it is corrected: {config_error}")
    return 1 if unread or config_error else 0


# The backup Kiro leaves beside an agent file it upgrades: NAME.json.bak, then NAME.json.bak.1 and so on.
KIRO_BACKUP = re.compile(r"(.+\.json)\.bak(\.\d+)?")


def _unsynced(engine) -> List[str]:
    from .fsutil import real
    known = {real(Path(entry["path"])) for entry in engine.index.copies.values()}
    found = []
    folders = []
    machine = engine.machine
    if "claude" in machine.apps:
        folders += [machine.app_homes["claude"] / "skills", machine.app_homes["claude"] / "agents"]
    if "codex" in machine.apps:
        folders += [Path.home() / ".agents" / "skills", machine.app_homes["codex"] / "skills", machine.app_homes["codex"] / "agents"]
    if "antigravity" in machine.apps:
        ag_home = machine.app_homes["antigravity"]
        plugin_dir = antigravity_plugin_dir(ag_home)
        folders += [plugin_dir / "skills", plugin_dir / "agents", ag_home / "config" / "skills", ag_home / "config" / "agents"]
    if "kiro" in machine.apps:
        folders += [machine.app_homes["kiro"] / "skills", machine.app_homes["kiro"] / "agents"]
    for folder in folders:
        if not folder.is_dir():
            continue
        for child in sorted(folder.iterdir()):
            if child.name.startswith("."):
                continue
            backup = KIRO_BACKUP.fullmatch(child.name)
            if backup and "kiro" in machine.apps and folder == machine.app_homes["kiro"] / "agents" and real(folder / backup.group(1)) in known:
                continue  # Kiro's backup of a copy this tool wrote.
            files = [child] if child.is_file() else [p for p in child.rglob("*") if p.is_file()]
            if not any(real(p) in known for p in files):
                found.append(str(child))
    return found


def cmd_held(args, layout: Layout) -> int:
    from .state import Held
    held = Held(layout)
    if args.action == "resolve":
        from .resolve import resolve
        return resolve(layout, args.id, args.choice)
    if args.action == "show":
        return _show_held(held, args.id)
    entries = held.all()
    if args.json:
        say(json.dumps(entries, indent=1))
        return 0
    if not entries:
        say("No held changes.")
        return 0
    for entry in entries:
        say(f"{entry['id']}  {entry['kind']}")
        say(f"  {entry['summary']}")
        say(f"  Choices: {', '.join(entry['choices'])}  (agent-kit-sync held resolve {entry['id']} CHOICE)")
        if entry.get("files") or entry.get("copies"):
            say(f"  What it saves: agent-kit-sync held show {entry['id']}")
    return 0


def _show_held(held, held_id: Optional[str]) -> int:
    """Print one held change with everything it saves: where each saved file is, and what is in it."""
    entry = held.find(held_id or "")
    if entry is None:
        say(f"No held change with the identifier {held_id}. Run agent-kit-sync held to list them.")
        return 2
    _show_text(f"{entry['id']}  {entry['kind']}\n{entry['summary']}\nChoices: {', '.join(entry['choices'])}")
    records = {record["name"]: record for record in entry.get("copies", []) if "name" in record}
    for name, path in entry.get("files", {}).items():
        if name in records:
            what = f"The edited {'block in' if records[name]['block'] else 'copy'} {records[name]['path']}"
        elif name in entry.get("sources", {}):
            what = f"{entry['sources'][name]} as approve would write it in the config repo"
        else:
            what = name
        _show_text(f"\n{what}, saved in {path}:")
        data = held.blob(entry, name)
        _show_text("(the saved file is missing)" if data is None else data.decode("utf-8", "replace"))
    for record in entry.get("copies", []):
        if "name" not in record:
            _show_text(f"\n{record['path']} was deleted, so there is nothing of it to save.")
    for rel in entry.get("deleted", []):
        _show_text(f"\napprove deletes {rel} from the config repo.")
    if not entry.get("files") and not entry.get("copies"):
        _show_text("\nThis held change saves no files.")
    return 0


def _show_text(text: str) -> None:
    """Print text that may hold characters the console cannot show."""
    encoding = sys.stdout.encoding or "utf-8"
    say(text.encode(encoding, "replace").decode(encoding, "replace"))


# ---------------------------------------------------------------- machine changes


def _machine_doc(layout: Layout) -> dict:
    return toml.load_file(layout.machine_file)


def _save_machine(layout: Layout, data: dict) -> None:
    from .fsutil import atomic_write
    text = toml.dumps(data)
    toml.loads(text)
    atomic_write(layout.machine_file, text.encode("utf-8"))


def cmd_disable(args, layout: Layout, enable: bool = False) -> int:
    data = _machine_doc(layout)
    overrides = data.setdefault("overrides", {})
    if enable:
        if overrides.get(args.target, {}).get("kind") == "disable":
            del overrides[args.target]
    else:
        overrides[args.target] = {"kind": "disable"}
    _save_machine(layout, data)
    say(("Enabled " if enable else "Disabled ") + args.target + " on this machine. The next sync applies it.")
    return 0


def cmd_override(args, layout: Layout) -> int:
    data = _machine_doc(layout)
    overrides = data.setdefault("overrides", {})
    if args.kind == "remove":
        overrides.pop(args.target, None)
        from .state import LOCK_WAIT_SECONDS, Index, run_lock
        with run_lock(layout, wait=LOCK_WAIT_SECONDS):
            index = Index(layout)
            record = index.modules.get(args.target)
            if record is not None and record.pop("declined", None) is not None:
                index.save()  # The next sync asks about the module's apps and requirements again.
    else:
        entry = {"kind": args.kind}
        if args.kind in ("replace", "prepend", "append"):
            if not args.file:
                say("Give the local file with --file.")
                return 2
            entry["file"] = str(Path(args.file).resolve())
        if args.kind == "pin":
            try:
                entry["commit"] = args.commit or gitops.head(layout.config)
            except gitops.GitReadError as error:
                say(f"agent-kit-sync could not read the config repo's current commit, so no override was saved: {error}")
                return 1
        overrides[args.target] = entry
    _save_machine(layout, data)
    say(f"Override for {args.target} saved. The next sync applies it.")
    return 0


def cmd_which(args, layout: Layout) -> int:
    from .fsutil import real
    from .state import Index
    index = Index(layout)
    target = real(Path(args.path))
    for entry in index.copies.values():
        if real(Path(entry["path"])) == target:
            say(f"{entry['item_key']} ({entry['kind']}), from {entry['source_rel']}, for {entry['app']}")
            return 0
    say("agent-kit-sync did not install that file.")
    return 1


# ---------------------------------------------------------------- local test run


def cmd_test(args, layout: Layout) -> int:
    from .testing import run_module_tests
    return run_module_tests(layout, args.module)


# ---------------------------------------------------------------- entry


def cmd_mirrors(args, layout: Layout) -> int:
    from types import SimpleNamespace
    from . import mirrors
    from .engine import Engine
    from .model import ConfigError
    from .plan import Planner
    from .state import LockBusy
    from .tree import Tree
    engine = Engine(layout)
    try:
        _inventory, modules = engine.load_modules()
    except ConfigError as error:
        say(str(error))
        return 1
    plan = Planner(layout, engine.machine, modules, lambda m, i: Tree(m.root), engine.index.scope).build()
    for error in plan.errors:
        say(error)
    if args.start:
        key = args.start.casefold()
        if key not in mirrors.by_repository(plan.mirrors):
            say(f"No mirror on this computer names {args.start}.")
            return 1
        try:
            mirrors.start(layout, key)
        except LockBusy:
            say(f"A sync is working on {args.start} right now. Run this command again when it finishes.")
            return 1
        return cmd_sync(SimpleNamespace(background=False, quiet_wait=False, now=True, offline=False), layout)
    for spec in plan.mirrors:
        if spec.key not in engine.index.items:
            say(f"Mirror {spec.key} is not installed on this computer yet, so a sync pushes nothing for it until it is.")
    return mirrors.dry_run(layout, engine.machine, plan.mirrors, say)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-kit-sync", description="Keep coding-agent skills, hooks, instructions, and settings the same on every machine.")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("sync", help="Run a sync now")
    p.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--quiet-wait", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--now", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--offline", action="store_true", help="Do not fetch or push")
    p = sub.add_parser("hook", help="Run registered hooks for an agent-app event (internal)")
    p.add_argument("app")
    p.add_argument("event")
    p = sub.add_parser("run-hook", help="Run one synced hook (internal)")
    p.add_argument("hook")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p = sub.add_parser("run-mcp", help="Run one synced MCP server with injected secrets (internal)")
    p.add_argument("server")
    p = sub.add_parser("vault", help="Manage the encrypted credential vault")
    vsub = p.add_subparsers(dest="vault_command", required=True)
    vp = vsub.add_parser("unlock", help="Store a vault passphrase in this machine's credential store")
    vp.add_argument("--vault", default="default")
    ug = vp.add_mutually_exclusive_group()
    ug.add_argument("--passphrase-stdin", action="store_true", help="Read the passphrase from standard input")
    ug.add_argument("--gui", action="store_true", help="Prompt for the passphrase using a native masked desktop dialog")
    vp = vsub.add_parser("enroll", help="Transfer a vault passphrase securely from an unlocked machine using an ephemeral keypair")
    vp.add_argument("--vault", default="default")
    eg = vp.add_mutually_exclusive_group(required=True)
    eg.add_argument("--init", action="store_true", help="Generate an ephemeral keypair on this locked machine and print its public token")
    eg.add_argument("--seal", metavar="PUBLIC_TOKEN", help="Encrypt this unlocked machine's stored passphrase for another machine's public token")
    eg.add_argument("--complete", metavar="SEALED_TOKEN", help="Decrypt a sealed token, verify it, store it in this machine's credential store, and delete the ephemeral key")
    eg.add_argument("--cancel", action="store_true", help="Delete any pending ephemeral enrollment key")
    vp = vsub.add_parser("rekey", help="Re-encrypt all bundles for a vault with a new passphrase and update this machine's credential store")
    vp.add_argument("--vault", default="default")
    rg = vp.add_mutually_exclusive_group()
    rg.add_argument("--passphrase-stdin", action="store_true", help="Read the new passphrase from standard input")
    rg.add_argument("--gui", action="store_true", help="Prompt for the new passphrase using a native masked desktop dialog")
    vp = vsub.add_parser("lock", help="Remove a vault passphrase from this machine's credential store")
    vp.add_argument("--vault", default="default")
    vp = vsub.add_parser("status", help="Show vault unlock state and declared vault files")
    vp.add_argument("--vault", default="default")
    vp = vsub.add_parser("add", help="Encrypt a credential file into a module's [[vault_files]]")
    vp.add_argument("path")
    vp.add_argument("--module", required=True)
    vp.add_argument("--name")
    vp.add_argument("--repository", help="Repository owner/name or remote fragment when the target lives in a repository checkout")
    vp.add_argument("--target", help="Target path relative to the repository root (or local secrets folder)")
    vp.add_argument("--vault", default="default")
    vp = vsub.add_parser("diff", help="Show safe key or size differences between local files and encrypted bundles")
    vp.add_argument("target", nargs="?")
    sub.add_parser("status", help="Show the last run, alerts, held changes, and unsynced items")
    p = sub.add_parser("mirrors", help="Show what the project mirrors would commit")
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--dry-run", action="store_true", help="Print the commits without writing or pushing anything")
    what.add_argument("--start", metavar="OWNER/REPO", help="Allow the first commit to a repository, then sync")
    p = sub.add_parser("held", help="List held changes, show what one saves, or resolve one")
    p.add_argument("action", nargs="?", choices=["list", "show", "resolve"], default="list")
    p.add_argument("id", nargs="?")
    p.add_argument("choice", nargs="?")
    p.add_argument("--json", action="store_true")
    for name in ("disable", "enable"):
        p = sub.add_parser(name, help=f"{name.capitalize()} a module or MODULE/ITEM on this machine")
        p.add_argument("target")
    p = sub.add_parser("override", help="Set or remove an override on this machine")
    p.add_argument("target")
    p.add_argument("kind", choices=["disable", "replace", "prepend", "append", "pin", "remove"])
    p.add_argument("--file")
    p.add_argument("--commit")
    p = sub.add_parser("which", help="Show which item an installed file came from")
    p.add_argument("path")
    p = sub.add_parser("test", help="Run the checks and module tests without pushing")
    p.add_argument("module", nargs="?")
    p = sub.add_parser("add", help="Add a local skill, subagent definition, hook, or instruction section to a module")
    p.add_argument("path")
    p.add_argument("--module", required=True)
    p.add_argument("--kind", choices=["skill", "agent", "hook", "section", "file"])
    p.add_argument("--name")
    p.add_argument("--local", action="store_true", help="Add to a local module that never syncs")
    p.add_argument("--heading", help="For an instruction file: the heading of the section to add")
    p.add_argument("--events", help="For a hook: comma-separated events")
    p.add_argument("--tests", help="For a hook: comma-separated test files, copied beside the hook; required unless --local")
    p = sub.add_parser("remember", help="Add a shared memory entry")
    p.add_argument("text")
    p = sub.add_parser("forget", help="Remove a shared memory entry")
    p.add_argument("id")
    sub.add_parser("doctor", help="Check this machine's setup")
    sub.add_parser("repair", help="Register the dispatcher again with this machine's Python")
    p = sub.add_parser("undo", help="Reverse this machine's most recent run that changed anything")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("uninstall", help="Remove agent-kit-sync's changes from this machine, after a last sync")
    p.add_argument("--yes", action="store_true", help="Confirm the removal")
    p.add_argument("--without-sync", action="store_true",
                   help="Remove without the last sync, for a machine that cannot sync; edits not yet synced are not carried back to the config repo")
    p = sub.add_parser("update", help="Show or apply a held tool update")
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("setup", help="First-time setup steps, run by the setup skill")
    p.add_argument("step", choices=["check", "init", "scan", "report", "apply", "register"])
    p.add_argument("--answers", help="For apply: a TOML file of the user's answers")
    p.add_argument("--config-url")
    p.add_argument("--tool-url")
    p.add_argument("--create", action="store_true")
    p = sub.add_parser("install", help="Install from an existing checkout without questions")
    p.add_argument("--cloud", action="store_true")
    p.add_argument("--config-url")
    return parser


def tolerate_console_encoding(*streams) -> None:
    """Write characters the console's encoding lacks as escapes instead of failing.

    Commands print text from other programs, such as a hook test's output, and a Windows
    console or pipe that uses a code page such as cp1252 cannot encode every character.
    Characters it can encode are written unchanged.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (ValueError, OSError):
            pass  # A closed or detached stream: the command runs as before.


def main(argv: Optional[List[str]] = None, launcher: Optional[Path] = None) -> int:
    words = sys.argv[1:] if argv is None else argv
    if words[:1] == ["place-project-items"]:
        # Git runs this from a checkout hook, so it is handled before anything that could exit with an error.
        from .placement import run_hook
        return run_hook(list(words[1:]), layout_from_env)
    parser = build_parser()
    args = parser.parse_args(argv)
    layout = layout_from_env()
    launcher = launcher or layout.launcher
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "hook":
        return cmd_hook(args, layout, launcher)
    if args.command == "run-hook":
        return cmd_run_hook(args, layout)
    if args.command == "run-mcp":
        return cmd_run_mcp(args, layout)
    # Hook commands are left out: their standard output is the app's hook protocol.
    tolerate_console_encoding()
    try:
        return _typed_command(args, layout, launcher)
    except gitops.GitUnanswered as error:
        say(f"agent-kit-sync: {error}. Run the command again.")
        return 2


def _typed_command(args, layout: Layout, launcher: Path) -> int:
    if args.command == "sync":
        return cmd_sync(args, layout)
    if args.command == "mirrors":
        return cmd_mirrors(args, layout)
    if args.command == "status":
        return cmd_status(args, layout)
    if args.command == "held":
        return cmd_held(args, layout)
    if args.command in ("disable", "enable"):
        return cmd_disable(args, layout, enable=args.command == "enable")
    if args.command == "override":
        return cmd_override(args, layout)
    if args.command == "which":
        return cmd_which(args, layout)
    if args.command == "test":
        return cmd_test(args, layout)
    from . import commands
    return commands.dispatch(args, layout, launcher)
