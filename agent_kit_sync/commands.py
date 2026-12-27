"""Commands other than sync: setup, install, add, shared memory, doctor, repair, undo, uninstall, and update."""

from __future__ import annotations
from . import processes

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

from . import VERSION, gitops, sections, toml, tomledit
from .dispatch import DEFAULT_HOOK_SECONDS
from .fsutil import ChangedUnderneath, atomic_write, inside_without_links, read_or_none, real, sha256
from .cursor_plugin import read_record
from .paths import ANTIGRAVITY_PLUGIN_NAME, Layout, antigravity_plugin_dir, cursor_plugin_dir, default_app_home, detect_apps, os_name

SHARED_MEMORY_MODULE = "shared-memory"
SHARED_MEMORY_SECTION = "entries"
HOOK_CHECK_SECONDS = 300    # The limit on doctor's run of the installed hook command.
GUI_PROMPT_SECONDS = 900    # A person types into this prompt.


def say(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def dispatch(args, layout: Layout, launcher: Path) -> int:
    handler = {
        "add": cmd_add, "remember": cmd_remember, "forget": cmd_forget, "doctor": cmd_doctor, "repair": cmd_repair,
        "undo": cmd_undo, "uninstall": cmd_uninstall, "update": cmd_update, "setup": cmd_setup, "install": cmd_install,
        "vault": cmd_vault,
    }[args.command]
    return handler(args, layout)


def _refused_while_unfinished(layout: Layout, undone: str = "changed") -> bool:
    """True, having said why, while the config repo checkout holds an unfinished merge, cherry-pick,
    revert, rebase, or am, an unmerged file, or a detached HEAD, so a command that needs to write or commit there leaves
    the checkout to whoever is finishing it; True too when Git cannot say. `undone` says what the
    command therefore did not do."""
    try:
        state = gitops.unfinished(layout.config)
        advice = None if state is None else gitops.unfinished_advice(layout.config, state)
    except gitops.GitReadError as error:
        say(f"Git could not read the state of the config repo checkout, so nothing was {undone}: {error}")
        return True
    if advice is None:
        return False
    say(advice + f" Nothing was {undone}; run this command again after that.")
    return True


# ---------------------------------------------------------------- kit folder


def write_launcher(layout: Layout) -> None:
    template = Path(__file__).with_name("launcher_template.py").read_bytes()
    atomic_write(layout.launcher, template)
    python = sys.executable
    if os_name() == "windows":
        script = (f'@echo off\r\nif exist "{python}" (\r\n  "{python}" -I -S "{layout.launcher}" %*\r\n) else (\r\n'
                  f'  py -3 -I -S "{layout.launcher}" %*\r\n)\r\n')
        atomic_write(layout.bin / "agent-kit-sync.cmd", script.encode("utf-8"))
    else:
        script = (f'#!/bin/sh\nPY="{python}"\n[ -x "$PY" ] || PY=$(command -v python3 || command -v python)\n'
                  f'exec "$PY" -I -S "{layout.launcher}" "$@"\n')
        atomic_write(layout.bin / "agent-kit-sync", script.encode("utf-8"), executable=True)


def ensure_tool(layout: Layout, tool_url: Optional[str]) -> str:
    """Make sure a tool version is installed and current. Returns its folder name."""
    from .selfupdate import current_name, install_version, switch
    layout.tool.mkdir(parents=True, exist_ok=True)
    here = Path(__file__).resolve().parents[1]
    source = tool_url or str(here)
    if not layout.tool_repo.exists():
        # Follow the public repository the clone came from, not the clone itself, which may be deleted.
        # Read before cloning: a failed read then leaves no tool repo that follows the clone.
        upstream = tool_url
        if upstream is None and gitops.has_remote(here):
            upstream = gitops.remote_url(here)
        gitops.run(None, "clone", "-q", "--bare", source, str(layout.tool_repo), timeout=gitops.NETWORK_TIMEOUT)
        if upstream:
            gitops.run(layout.tool_repo, "remote", "set-url", "origin", upstream)
    # A failed read raises here, before a version is installed, instead of falling back to HEAD.
    commit = gitops.rev(layout.tool_repo, "main") or gitops.rev(layout.tool_repo, "HEAD")
    if commit is None:
        raise RuntimeError(f"the tool repo at {source} has no commits")
    if current_name(layout) != commit[:12]:
        version = install_version(layout, commit)
        switch(layout, version)
    return commit[:12]


# ---------------------------------------------------------------- setup


def cmd_setup(args, layout: Layout) -> int:
    from . import setup as setup_steps
    return setup_steps.run(args, layout)


def cmd_install(args, layout: Layout) -> int:
    """Install without questions, for cloud sessions and machines whose machine file already exists."""
    from .cli import cmd_sync
    from .fsutil import private_dir
    layout.root.mkdir(parents=True, exist_ok=True)
    private_dir(layout.root)
    try:
        ensure_tool(layout, None)
    except gitops.GitReadError as error:
        say(f"agent-kit-sync could not read the tool repo, so nothing was installed: {error}")
        return 1
    write_launcher(layout)
    if not layout.config.exists():
        if not args.config_url:
            say("Give the config repo with --config-url.")
            return 2
        gitops.run(None, "clone", "-q", args.config_url, str(layout.config), timeout=gitops.NETWORK_TIMEOUT)
    if not layout.machine_file.exists():
        apps = detect_apps()
        data = {
            "name": "cloud" if args.cloud else (os.environ.get("HOSTNAME") or "machine"),
            "apps": sorted(apps), "tags": ["cloud"] if args.cloud else [], "python": sys.executable, "cloud": bool(args.cloud),
            "policy": {"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push", "tool_updates": "apply"},
        }
        atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
    from types import SimpleNamespace
    return cmd_sync(SimpleNamespace(background=False, quiet_wait=False, now=True, offline=False), layout)


# ---------------------------------------------------------------- add


def _module_root(layout: Layout, module: str, local: bool) -> Path:
    return (layout.local_modules if local else layout.config / "modules") / module


def _ensure_module(layout: Layout, module: str, local: bool) -> Path:
    from .model import ConfigError, check_name
    check_name(module, "module name")
    root = _module_root(layout, module, local)
    manifest = root / "module.toml"
    if not manifest.exists():
        kit = layout.config / "kit.toml"
        try:
            text = kit.read_text(encoding="utf-8") if kit.exists() and not local else "format = 1\n"
            toml.loads(text)
        except (OSError, UnicodeDecodeError, toml.TOMLDecodeError) as error:
            raise ConfigError(f"{kit} cannot be read, so module {module} cannot be added to it: {error}") from None
        atomic_write(manifest, f'description = ""\n'.encode("utf-8"))
        if not local:
            if not re.search(r'^name\s*=\s*"' + re.escape(module) + '"', text, re.M):
                text = tomledit.append_entry(text, "modules", {"name": module})
                atomic_write(kit, text.encode("utf-8"))
    return root


def guess_kind(path: Path) -> str:
    if path.is_dir() and (path / "SKILL.md").is_file():
        return "skill"
    if path.suffix == ".toml" and path.parent.name == "agents":
        return "agent"
    if path.suffix == ".md" and path.parent.name == "agents":
        return "agent"
    if path.name in ("CLAUDE.md", "AGENTS.md"):
        return "section"
    if path.suffix in (".py", ".sh", ".mjs", ".js", ".ps1"):
        return "hook"
    return "file"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "item"


def _name_taken(manifest_text: str, name: str) -> bool:
    """Whether any table of the module already has an item with this name; every item of a module needs its own."""
    from .model import ITEM_TABLES
    try:
        data = toml.loads(manifest_text)
    except toml.TOMLDecodeError:
        return False
    return any(isinstance(entry, dict) and entry.get("name") == name for table in ITEM_TABLES for entry in data.get(table, []))


def _name_taken_message(module: str, name: str) -> str:
    return f"Module {module} already has an item named {name}. Give the new item another name with --name."


def cmd_add(args, layout: Layout) -> int:
    source = Path(args.path).expanduser().resolve()
    if not source.exists():
        say(f"{source} does not exist.")
        return 2
    plugin = cursor_plugin_dir().resolve()
    if plugin == source or plugin in source.parents:
        from .model import ConfigError, load_machine
        try:
            home = load_machine(layout).app_homes.get("cursor")
        except ConfigError:
            home = None
        real_file = (home or default_app_home("cursor")) / "agents" / source.name
        if source.name in read_record(plugin):
            say(f"agent-kit-sync writes {source} and never reads it back. The file to edit or add is {real_file}.")
        else:
            say(f"{plugin} is agent-kit-sync's output, so nothing in it is added. Move the file to {real_file}, then add it from there.")
        return 2
    if not args.local and _refused_while_unfinished(layout):
        return 1
    kind = args.kind or guess_kind(source)
    from .model import ConfigError
    try:
        root = _ensure_module(layout, args.module, args.local)
    except ConfigError as error:
        say(f"agent-kit-sync: {error}")
        return 1
    manifest = root / "module.toml"
    text = manifest.read_text(encoding="utf-8")
    try:
        meant_for_repositories = "projects" in toml.loads(text)
    except toml.TOMLDecodeError:
        meant_for_repositories = False
    if meant_for_repositories:
        say(f"Module {args.module} sets projects, so it holds only sections for named repositories, written in [[project_sections]], which this command does not write. Add the {kind} to another module, or edit the module in the config checkout.")
        return 1
    if kind == "skill":
        name = args.name or slug(source.name)
        if _name_taken(text, name):
            say(_name_taken_message(args.module, name))
            return 2
        dest = root / "skills" / name
        if dest.exists():
            say(f"{dest} already exists.")
            return 2
        from .tree import Tree
        for rel, executable in Tree(source).files(""):
            atomic_write(dest / Path(*PurePosixPath(rel).parts), (source / rel).read_bytes(), executable=executable)
        text = tomledit.append_entry(text, "skills", {"name": name, "dir": f"skills/{name}"})
    elif kind == "agent":
        name = args.name or slug(source.stem)
        if _name_taken(text, name):
            say(_name_taken_message(args.module, name))
            return 2
        data = source.read_bytes()
        if source.suffix == ".toml":
            data = _agent_from_codex(source).encode("utf-8")
        atomic_write(root / "agents" / f"{name}.md", data)
        text = tomledit.append_entry(text, "agents", {"name": name, "file": f"agents/{name}.md"})
    elif kind == "hook":
        name = args.name or slug(source.stem)
        if _name_taken(text, name):
            say(_name_taken_message(args.module, name))
            return 2
        rel = f"hooks/{source.name}"
        tests = [Path(t).expanduser().resolve() for t in (args.tests or "").split(",") if t.strip()]
        if not tests and not args.local:
            say("Every synced hook needs tests, because each machine runs them before it installs the hook. "
                "Write them as the portable-scripts skill describes, then add the hook again with --tests TEST[,TEST], or add --local to keep it on this machine only.")
            return 2
        for test in tests:
            if not test.is_file():
                say(f"{test} does not exist.")
                return 2
        atomic_write(root / rel, source.read_bytes(), executable=True)
        test_rels = []
        for test in tests:
            # Keep each test where it sits relative to the hook, so a path such as ../hook.py still works.
            try:
                inner = PurePosixPath(test.relative_to(source.parent).as_posix())
            except ValueError:
                inner = PurePosixPath("tests") / test.name
            test_rel = f"hooks/{inner}"
            atomic_write(root / Path(*PurePosixPath(test_rel).parts), test.read_bytes())
            test_rels.append(test_rel)
        events = [e.strip() for e in (args.events or "pre_tool_use").split(",") if e.strip()]
        runtime = "node" if source.suffix in (".mjs", ".js", ".cjs") else ("bash" if source.suffix == ".sh" else "python")
        entry = {"name": name, "file": rel, "events": events, "protocol": "native", "runtime": runtime, "timeout": DEFAULT_HOOK_SECONDS, "on_failure": "open"}
        if test_rels:
            entry["tests"] = test_rels
        text = tomledit.append_entry(text, "hooks", entry)
    elif kind == "section":
        if not args.heading:
            say("Give the heading of the section to add with --heading.")
            return 2
        body, start, stop = _section_text(source, args.heading)
        if body is None:
            say(f"No heading {args.heading!r} in {source}.")
            return 2
        name = args.name or slug(args.heading)
        if _name_taken(text, name):
            say(_name_taken_message(args.module, name))
            return 2
        atomic_write(root / "sections" / f"{name}.md", body.encode("utf-8"))
        text = tomledit.append_entry(text, "sections", {"name": name, "file": f"sections/{name}.md"})
        # Mark the original text in place, so the tool manages it from now on.
        original = source.read_bytes().decode("utf-8")
        backup = layout.state / "backups" / ("adopted-" + time.strftime("%Y%m%d-%H%M%S") + "-" + source.name)
        atomic_write(backup, original.encode("utf-8"))
        atomic_write(source, sections.adopt(original, start, stop, f"{args.module}/{name}").encode("utf-8"))
        from .state import LOCK_WAIT_SECONDS, Index, run_lock
        with run_lock(layout, wait=LOCK_WAIT_SECONDS):
            index = Index(layout)
            adopted = index.items.setdefault(f"{args.module}/{name}", {})
            adopted.setdefault("adopted", []).append(str(real(source)))
            index.save()
    else:
        name = args.name or slug(source.name)
        if _name_taken(text, name):
            say(_name_taken_message(args.module, name))
            return 2
        rel = f"files/{source.name}"
        atomic_write(root / rel, source.read_bytes())
        text = tomledit.append_entry(text, "files", {"name": name, "path": rel})
    toml.loads(text)
    atomic_write(manifest, text.encode("utf-8"))
    from .model import load_module, ConfigError
    try:
        load_module(root, args.module, args.local)
    except ConfigError as error:
        say(f"The module no longer loads: {error}")
        return 1
    say(f"Added {kind} {name} to {'local ' if args.local else ''}module {args.module}. Run agent-kit-sync sync to install it everywhere.")
    if kind == "hook" and not args.local:
        say("Run agent-kit-sync test MODULE before the next sync; it runs the hook's tests and the check for code that fails on macOS, Windows, or Linux.")
    return 0


def _section_text(path: Path, heading: str):
    lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
    target = heading.strip().lstrip("#").strip()
    fence = None
    for number, line in enumerate(lines):
        marker = re.match(r"^\s*(```+|~~~+)", line)
        if marker:
            fence = None if fence and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) else (fence or marker.group(1))
            continue
        if fence:
            continue
        match = re.match(r"^(#+)\s+(.*?)\s*$", line)
        if match and match.group(2) == target:
            level = len(match.group(1))
            stop = len(lines)
            inner = None
            for later in range(number + 1, len(lines)):
                marker = re.match(r"^\s*(```+|~~~+)", lines[later])
                if marker:
                    inner = None if inner and marker.group(1)[0] == inner[0] and len(marker.group(1)) >= len(inner) else (inner or marker.group(1))
                    continue
                if inner:
                    continue
                other = re.match(r"^(#+)\s", lines[later])
                if other and len(other.group(1)) <= level:
                    stop = later
                    break
            while stop > number + 1 and lines[stop - 1].strip() == "":
                stop -= 1
            return "".join(lines[number:stop]), number, stop
    return None, 0, 0


def _agent_from_codex(path: Path) -> str:
    data = toml.load_file(path)
    from .render import yaml_quote
    header = ["---\n"]
    for key, value in data.items():
        if key == "developer_instructions":
            continue
        name = key if key in ("name", "description") else "codex." + key
        if isinstance(value, (str, int, float, bool)):
            header.append(f"{name}: {yaml_quote(value)}\n")
        else:
            raise SystemExit(f"{path} has the field {key}, which holds a list or table; agent-kit-sync can sync only single values in subagent fields. Move it out of the file before adding it.")
    header.append("---\n")
    body = str(data.get("developer_instructions", ""))
    return "".join(header) + (body if body.endswith("\n") else body + "\n")


# ---------------------------------------------------------------- shared memory


def _memory_root(layout: Layout) -> Path:
    return layout.config / "modules" / SHARED_MEMORY_MODULE


def _ensure_memory_module(layout: Layout) -> Path:
    root = _ensure_module(layout, SHARED_MEMORY_MODULE, False)
    manifest = root / "module.toml"
    text = manifest.read_text(encoding="utf-8")
    if "[[sections]]" not in text:
        text = 'description = "Rules agents learned that apply on every project and machine"\n'
        text = tomledit.append_entry(text, "sections", {"name": SHARED_MEMORY_SECTION, "file": "sections/entries.md"})
        atomic_write(manifest, text.encode("utf-8"))
    return root


def rebuild_memory(layout: Layout) -> None:
    root = _ensure_memory_module(layout)
    entries = sorted((root / "entries").glob("*.md")) if (root / "entries").is_dir() else []
    parts = ["## Shared memory\n\nRules learned on any machine that apply everywhere. Add one with `{{kit.cli}} remember \"TEXT\"`.\n"]
    for path in entries:
        text = path.read_text(encoding="utf-8").strip()
        parts.append(f"\n- {text} ({path.stem})\n")
    atomic_write(root / "sections" / "entries.md", "".join(parts).encode("utf-8"))


def cmd_remember(args, layout: Layout) -> int:
    from .checks import Checker, read_terms
    text = " ".join(args.text.split())
    if not text:
        say("Give the rule to remember.")
        return 2
    problems = Checker(read_terms(layout.blocklist)).file("shared memory entry", text.encode("utf-8"), own=True)
    if problems:
        say("Not saved: " + "; ".join(str(p) for p in problems))
        return 1
    if _refused_while_unfinished(layout):
        return 1
    from .model import ConfigError
    try:
        root = _ensure_memory_module(layout)
    except ConfigError as error:
        say(f"agent-kit-sync: {error}")
        return 1
    entry_id = time.strftime("%Y%m%d") + "-" + secrets.token_hex(3)
    atomic_write(root / "entries" / f"{entry_id}.md", (text + "\n").encode("utf-8"))
    rebuild_memory(layout)
    say(f"Saved shared memory entry {entry_id}. It reaches every app and machine at the next sync.")
    return 0


def cmd_forget(args, layout: Layout) -> int:
    path = _memory_root(layout) / "entries" / f"{args.id}.md"
    if not path.exists():
        say(f"No shared memory entry {args.id}.")
        return 2
    if _refused_while_unfinished(layout):
        return 1
    path.unlink()
    rebuild_memory(layout)
    say(f"Removed shared memory entry {args.id}.")
    return 0


# ---------------------------------------------------------------- doctor and repair


def cmd_doctor(args, layout: Layout) -> int:
    from .model import load_machine
    from .register import claude_version
    problems = []
    notes = []
    machine = load_machine(layout)
    from .state import HOOKS_BLOCKED_NOTE, hook_work_blocked
    if hook_work_blocked(layout):
        notes.append(HOOKS_BLOCKED_NOTE)
    if shutil.which("git") is None:
        problems.append("Git is not on the command path.")
    for folder in machine.defaulted:
        path = getattr(machine, folder)
        where = "" if path.is_dir() else ", which does not exist on this machine"
        notes.append(f"The machine file sets no {folder} folder, so {path} is used{where}. Set {folder} in {layout.machine_file} to change it.")
    from .model import folder_name, kit_defaults, policy_lines
    notes.append("Policy, with where each row comes from:\n" + "\n".join(policy_lines(machine)))
    notes.extend(machine.policy_notes)
    problems.extend(machine.policy_problems)
    for key, value in kit_defaults(layout).items():
        if key in ("projects_folder_name", "worktrees_folder_name") and folder_name(value) is None:
            problems.append(f"kit.toml sets defaults.{key} to {value!r}, which is not a plain folder name on this system, so it is ignored.")
    if sys.version_info < (3, 9):
        problems.append(f"Python {sys.version.split()[0]} is older than 3.9.")
    if machine.python and not Path(machine.python).exists():
        problems.append(f"The Python registered for hooks, {machine.python}, is gone. Run agent-kit-sync repair from a terminal.")
    if not layout.launcher.exists():
        problems.append(f"{layout.launcher} is missing. Run agent-kit-sync repair.")
    for app in machine.apps:
        home = machine.app_homes[app]
        if not home.is_dir():
            problems.append(f"{app}'s folder {home} is missing.")
    if "claude" in machine.apps:
        path = machine.app_homes["claude"] / "settings.json"
        data = _json(path)
        mine = _registered(data, layout)
        notes.append(f"Claude Code: {len(mine)} agent-kit-sync hook entries in {path}.")
        broken = _interpreter_only(data, machine.python or sys.executable)
        if broken:
            problems.append(f"{path} has {len(broken)} hook entries that run only {machine.python or sys.executable}, with no script ({', '.join(broken)}). "
                            "Each fails on every event. Another program probably rewrote the file and dropped the arguments. Delete those entries, then run agent-kit-sync repair.")
        if not mine:
            problems.append("No agent-kit-sync hook entries in Claude Code's settings. Run agent-kit-sync repair.")
        unshelled = _powershell_without_shell(data, layout)
        if unshelled:
            problems.append(f"{path} has {len(unshelled)} agent-kit-sync hook entries written for PowerShell that no longer set \"shell\" to \"powershell\" ({', '.join(unshelled)}). "
                            "Where Git Bash is installed, Claude Code runs them there, and they block every prompt and tool call. Another program probably rewrote the file. "
                            "Run agent-kit-sync repair from a terminal.")
        bash_form = _bash_form_without_git_bash(data, layout)
        if bash_form:
            problems.append(f"Git Bash is not installed, so Claude Code runs hooks in PowerShell, which cannot run {len(bash_form)} agent-kit-sync entries written for Git Bash ({', '.join(bash_form)}). "
                            "Run agent-kit-sync repair.")
        version = claude_version()
        if version and version < (2, 1, 295):
            notes.append("This Claude Code is older than 2.1.295, so hooks set to block on failure fail open if the dispatcher cannot start.")
    if "codex" in machine.apps:
        path = machine.app_homes["codex"] / "hooks.json"
        mine = _registered(_json(path), layout)
        notes.append(f"Codex: {len(mine)} agent-kit-sync hook entries in {path}.")
        override = machine.app_homes["codex"] / "AGENTS.override.md"
        if override.is_file() and override.read_text(encoding="utf-8").strip():
            problems.append(f"{override} exists, so Codex ignores AGENTS.md and none of the synced sections.")
        unapproved = _codex_unapproved(machine.app_homes["codex"], path, layout)
        if unapproved:
            problems.append(f"Codex has not approved {len(unapproved)} agent-kit-sync hook entries ({', '.join(unapproved)}). Run agent-kit-sync repair, which approves them, or open /hooks in Codex and approve them.")
    if "antigravity" in machine.apps:
        plugin_dir = antigravity_plugin_dir(machine.app_homes["antigravity"])
        manifest = plugin_dir / "plugin.json"
        manifest_data = _json(manifest)
        if not manifest.is_file() or manifest_data.get("name") != ANTIGRAVITY_PLUGIN_NAME:
            problems.append(f"Antigravity's plugin manifest at {manifest} is missing or belongs to another plugin. Run agent-kit-sync sync.")
        hooks_path = plugin_dir / "hooks.json"
        mine = _antigravity_registered(_json(hooks_path), layout)
        notes.append(f"Antigravity: {len(mine)} agent-kit-sync hook entries in {hooks_path}.")
        if not mine:
            problems.append("No agent-kit-sync hook entries in Antigravity's plugin hooks.json. Run agent-kit-sync repair.")
    if (Path.home() / ".cursor").is_dir():
        notes.append("Cursor is installed. It runs the hooks registered for Claude Code; if the dispatcher cannot start there, Cursor lets every action continue.")
        exec_form = [event for event, handler in _own_entries(_json(machine.app_homes["claude"] / "settings.json"), layout) if handler.get("args")] if "claude" in machine.apps else []
        if exec_form:
            problems.append(f"Cursor cannot run {len(exec_form)} agent-kit-sync entries in Claude Code's settings ({', '.join(exec_form)}), because it ignores their \"args\" and starts Python with no script. "
                            "agent-kit-sync writes that form only when the path to Python or to agent-kit-sync holds an apostrophe together with $, a backtick, a typographic double quote, or two backslashes in a row. "
                            "Run agent-kit-sync repair; if this stays, install Python or agent-kit-sync under a path without an apostrophe.")
    if "claude" in machine.apps or "codex" in machine.apps:
        for event in ("session_start", "pre_tool_use", "stop"):
            code, out = _dry_dispatch(layout, "claude" if "claude" in machine.apps else "codex", event)
            if code not in (0,):
                problems.append(f"The dispatcher exited with {code} on a sample {event} event: {out[:200]}")
    if "antigravity" in machine.apps:
        for event in ("session_start", "pre_tool_use", "stop"):
            code, out = _dry_dispatch(layout, "antigravity", event)
            if code not in (0,):
                problems.append(f"The Antigravity dispatcher exited with {code} on a sample {event} event: {out[:200]}")
            else:
                try:
                    parsed = json.loads(out) if out.strip() else None
                except ValueError:
                    parsed = None
                if not isinstance(parsed, dict):
                    problems.append(f"The Antigravity dispatcher returned non-JSON output on a sample {event} event: {out[:200]}")
    from .state import Index
    if "kiro" in machine.apps:
        kiro_notes, kiro_problems = kiro_report(layout, machine, Index(layout))
        notes.extend(kiro_notes)
        problems.extend(kiro_problems)
        for event in ("session_start", "pre_tool_use", "stop"):
            code, out = _dry_dispatch(layout, "kiro", event)
            if code != 0:
                problems.append(f"The Kiro dispatcher exited with {code} on a sample {event} event: {out[:200]}")
    notes.extend(unlisted_apps(machine))
    scoped_notes, scoped_problems = scoped_report(layout, machine, Index(layout))
    from .placement import report
    notes.extend(report(Index(layout), []))
    from . import hook_scope
    notes.extend(hook_scope.report(Index(layout).hooks, layout.root))
    notes.extend(scoped_notes)
    problems.extend(scoped_problems)
    for line in notes:
        say(line)
    for line in problems:
        say("Problem: " + line)
    if not problems:
        say("No problems found.")
    return 1 if problems else 0


def unlisted_apps(machine) -> List[str]:
    """One line for each supported app this computer has and machine.toml does not list, so nothing is synced to it."""
    skipped = getattr(machine, "skip_apps", [])
    return [f"{name} is installed, but machine.toml's apps list leaves out \"{name}\", so agent-kit-sync installs nothing for it. "
            "Add it to apps, then run agent-kit-sync sync and agent-kit-sync repair, or list it in skip_apps to stop this message."
            for name in sorted(detect_apps()) if name not in machine.apps and name not in skipped]


def add_new_apps(layout: Layout) -> List[str]:
    """When `new_apps` is "apply" here, add every app this computer has that machine.toml neither lists
    nor skips to its `apps`, and return the added names. A cloud machine is left as it is.

    Every attempt decides from the bytes it just read, and the write is refused if the file changed
    since, so an edit made meanwhile (a new skip_apps entry, say) is never overwritten. The file is
    written back without its comments, as every writer of the machine file does. Raises OSError,
    ValueError, or ChangedUnderneath when the file cannot be read or written.
    """
    from .model import kit_defaults
    for attempt in range(3):
        raw = layout.machine_file.read_bytes()
        data = toml.loads(raw.decode("utf-8"))
        setting = data.get("policy", {}).get("new_apps", kit_defaults(layout).get("new_apps"))
        if setting != "apply" or data.get("cloud"):
            return []
        apps = list(data.get("apps", []))
        added = [name for name in sorted(detect_apps()) if name not in apps and name not in data.get("skip_apps", [])]
        if not added:
            return []
        data["apps"] = apps + added
        try:
            atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"), expect=sha256(raw))
            return added
        except ChangedUnderneath:
            if attempt == 2:
                raise
    return []


def new_app_note(layout: Layout, name: str) -> str:
    return (f"Added {name} to apps in {layout.machine_file}, because it is installed here and new_apps is \"apply\". "
            f"To leave it out, put \"{name}\" in skip_apps and remove it from apps there.")


def record_added_apps(layout: Layout, names: List[str]) -> None:
    """Remember what a sync added, so `status` can still say so after a background run."""
    path = layout.state / "added-apps.json"
    try:
        known = _json(path)
        known.update({name: time.strftime("%Y-%m-%d") for name in names})
        layout.state.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(known, indent=1, sort_keys=True).encode("utf-8"))
    except OSError:
        pass  # Only the reminder is lost; the sync report and the machine file still show the change.


def added_app_lines(layout: Layout, machine) -> List[str]:
    """One line for each app a sync added that machine.toml still lists."""
    return [f"A sync added {name} to this machine's apps on {day}. To leave it out, put \"{name}\" in skip_apps and remove it from apps in {layout.machine_file}."
            for name, day in sorted(_json(layout.state / "added-apps.json").items()) if name in machine.apps]


def kiro_report(layout: Layout, machine, index) -> Tuple[List[str], List[str]]:
    """(notes, problems) about what agent-kit-sync installed for Kiro."""
    from . import kiro, kiro_agents, kiro_rules
    from .register import kiro_commands, kiro_unwritable_message
    home = machine.app_homes["kiro"]
    notes, problems = [], []
    path = kiro.hooks_path(home)
    mine = kiro.registered(_json(path), layout.launcher)
    notes.append(f"Kiro: {len(mine)} agent-kit-sync hook entries in {path}. Only the Kiro CLI V3 engine reads that file; a V2 or V1 session, "
                 "including a headless run without --v3, runs none of these hooks. Kiro has no child-agent start event, and alerts reach a session only at its start and on a prompt.")
    wanted, unwritable = kiro_commands(layout, machine, index.hooks)
    if unwritable:
        problems.append(kiro_unwritable_message(unwritable))
    missing = [spec["trigger"] for spec in wanted.values() if spec["trigger"] not in mine]
    if missing:
        problems.append(f"{path} has no agent-kit-sync entry for {', '.join(missing)}. Run agent-kit-sync repair.")
    unread = "The Kiro CLI version could not be read"
    try:
        found = kiro.version()
    except subprocess.TimeoutExpired as error:
        found, unread = None, f"`{error.cmd[0]} --version` timed out after {kiro.VERSION_SECONDS} seconds"
    if found is None:
        notes.append(f"{unread}, so agent-kit-sync cannot say which hook features Kiro CLI has.")
    else:
        for minimum, effect in kiro.VERSION_LIMITS:
            if found < minimum:
                problems.append(f"Kiro CLI {'.'.join(map(str, found))} is older than {'.'.join(map(str, minimum))}, so {effect}.")
        if found < kiro.SHARED_SKILLS_VERSION and "codex" in machine.apps:
            problems.append(f"Kiro CLI {'.'.join(map(str, found))} is older than {'.'.join(map(str, kiro.SHARED_SKILLS_VERSION))}, so it does not read ~/.agents/skills, and skills that Codex gets do not reach it. Update Kiro.")
    if any("stop" in h.get("events", []) and (not h.get("apps") or "kiro" in h["apps"]) for h in index.hooks):
        notes.append("Kiro's Stop input has no reply text or transcript, so a Stop hook that checks the reply finds nothing to check in Kiro.")
    log = layout.logs / kiro.LOG_FILE
    if log.is_file() and time.time() - log.stat().st_mtime < 7 * 86400:
        notes.append(f"Kiro could not show some hook messages in a session, such as a failed hook that let a tool call through. Read {log}.")
    notes.extend(kiro_rules.size_warnings(home / "steering"))
    notes.extend(_kiro_dropped_tools(layout, machine, index))
    return notes, problems


def _kiro_dropped_tools(layout: Layout, machine, index) -> List[str]:
    """A line for each installed Kiro agent that lacks a tool its source names."""
    from . import kiro_agents
    from .model import load_inventory, load_local_modules
    from .plan import Planner, values_for
    from .tree import Tree
    notes: List[str] = []
    try:
        modules = {m.name: m for m in list(load_inventory(layout.config).modules) + list(load_local_modules(layout))}
    except Exception as error:  # noqa: BLE001 - doctor reports the config repo's problems elsewhere.
        return [f"Kiro agents' tools were not checked: {error}"]
    planner = Planner(layout, machine, list(modules.values()), lambda module, item: Tree(module.root))
    for entry in index.copies.values():
        if entry.get("render_kind") not in ("agent-kiro", "local-agent-kiro"):
            continue
        name, _, item = entry["item_key"].partition("/")
        module = modules.get(name)
        if module is None:
            continue
        source = read_or_none(module.root / entry["source_rel"])
        if source is None:
            continue
        try:
            text, values = source.decode("utf-8"), values_for(layout, machine, module.name, "kiro", {})
            if entry["render_kind"] == "local-agent-kiro":
                text, values = planner.kiro_overridden(module.name, item, text, values), None
            dropped = kiro_agents.unmapped_tools(text, values)
        except Exception:  # noqa: BLE001 - such as a hook placeholder, which only a sync can fill in.
            continue
        if dropped:
            notes.append(f"Kiro agent {entry['item_key']} does not get {', '.join(dropped)}, because Kiro has no selector that grants only what they allow. A kiro.tools line in its file sets the list.")
    return list(dict.fromkeys(notes))   # A project agent has one copy in each checkout.


def _snake(event: str) -> str:
    import re as _re
    return _re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def _codex_unapproved(codex_home: Path, hooks_path: Path, layout: Layout) -> List[str]:
    """Codex keys each approval by hooks file, event, group position, and handler position."""
    from .register import _entry_command, ours
    data = _json(hooks_path)
    try:
        config = toml.load_file(codex_home / "config.toml")
    except (OSError, toml.TOMLDecodeError):
        config = {}
    state = ((config.get("hooks") or {}).get("state") or {})
    missing = []
    for event, groups in (data.get("hooks") or {}).items():
        for g, group in enumerate(groups if isinstance(groups, list) else []):
            for h, handler in enumerate(group.get("hooks", []) if isinstance(group, dict) else []):
                if isinstance(handler, dict) and ours(_entry_command(handler), layout.launcher):
                    key = f"{hooks_path}:{_snake(event)}:{g}:{h}"
                    if not (state.get(key) or {}).get("trusted_hash"):
                        missing.append(event)
    return missing


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _handlers(data: dict):
    """Every hook handler in an app's hook settings, with the app's name for its event."""
    for event, groups in (data.get("hooks") or {}).items():
        for group in groups if isinstance(groups, list) else []:
            for handler in group.get("hooks", []) if isinstance(group, dict) else []:
                if isinstance(handler, dict):
                    yield event, handler


def _own_entries(data: dict, layout: Layout):
    from .register import _entry_command, ours
    return [(event, handler) for event, handler in _handlers(data) if ours(_entry_command(handler), layout.launcher)]


def _interpreter_only(data: dict, python: str) -> List[str]:
    from .register import interpreter_only
    return [event for event, handler in _handlers(data) if interpreter_only(handler, python)]


def _powershell_without_shell(data: dict, layout: Layout) -> List[str]:
    """Events whose agent-kit-sync entry starts with PowerShell's & but has lost its "shell" field."""
    return [event for event, handler in _own_entries(data, layout)
            if str(handler.get("command", "")).startswith("& ") and handler.get("shell") != "powershell"]


def _bash_form_without_git_bash(data: dict, layout: Layout) -> List[str]:
    """On Windows without Git Bash, events whose agent-kit-sync entry is written for Git Bash.

    Claude Code then runs hooks in PowerShell, which reads such an entry as a string and runs nothing.
    """
    from .paths import os_name
    from .register import git_bash
    if os_name() != "windows" or git_bash() is not None:
        return []
    return [event for event, handler in _own_entries(data, layout)
            if not handler.get("args") and handler.get("shell") != "powershell" and not str(handler.get("command", "")).startswith("& ")]


def _registered(data: dict, layout: Layout) -> List[str]:
    return [event for event, _handler in _own_entries(data, layout)]


SCOPED_LAUNCH_LIMIT = ("A session gets the sections for the repositories it opened when it starts. A session that starts outside a matching repository and later works inside one gets none of them, "
                       "and so does a coordinator that works from another folder. Start a new session in the checkout.")
SCOPED_UNREACHED = "Nothing reaches a session of Claude Code started with --bare, an Agent SDK client that leaves out user settings, or an app that has disabled or not approved its hooks."


def scoped_report(layout: Layout, machine, index, decisions=None):
    """(notes, problems) about how sections for named repositories reach sessions on this machine.

    `decisions` are the planner's `ScopedDecision`s, which say why a section installs or does not. The check reads the
    installed copies and each app's hook registration; it starts no session.
    """
    notes: List[str] = []
    problems: List[str] = []
    try:
        from .startup_sections import needs_child_event
    except Exception as error:
        return notes, [f"Cannot load startup sections: {error}"]
    entries = [entry for entry in index.copies.values() if entry.get("scoped")]
    decisions = list(decisions or [])
    if not entries and not decisions:
        return notes, problems
    for decision in decisions:
        meant = f", meant for {', '.join(decision.projects)}" if decision.projects else ""
        notes.append(f"Section {decision.key}{meant}: {decision.reason}.")
    if entries:
        notes.append(SCOPED_LAUNCH_LIMIT)
        notes.append(SCOPED_UNREACHED)
    apps = {entry.get("app") for entry in entries}
    registered: Dict[str, List[str]] = {}
    if "claude" in machine.apps:
        registered["claude"] = _registered(_json(machine.app_homes["claude"] / "settings.json"), layout)
    if "codex" in machine.apps:
        registered["codex"] = _registered(_json(machine.app_homes["codex"] / "hooks.json"), layout)
    if "kiro" in machine.apps:
        from . import kiro
        registered["kiro"] = kiro.registered(_json(kiro.hooks_path(machine.app_homes["kiro"])), layout.launcher)
    if "antigravity" in machine.apps:
        registered["antigravity"] = _antigravity_registered(_json(antigravity_plugin_dir(machine.app_homes["antigravity"]) / "hooks.json"), layout)
    names = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "kiro": "Kiro"}
    try:
        failure_path = layout.state / "startup-error.txt"
        failure = read_or_none(failure_path) if failure_path.is_file() else None
    except OSError as error:
        failure = None
        problems.append(f"Cannot read startup error record: {error}")
    if failure is not None:
        problems.append(f"The last attempt to deliver sections for named repositories failed: {failure.decode('utf-8', 'replace')}")
    from .paths import default_app_home
    from .project_scope import profile_id
    # Cursor reads Claude Code's registration, so a section only for Cursor still needs that registration checked.
    checked = (apps | ({"claude"} if "cursor" in apps else set())) & set(machine.apps)   # A copy of an app removed from the machine waits for the sync that prunes it.
    for app in ("claude", "codex"):
        if app not in checked:
            continue
        # A session reads the copies of the profile its own settings folder names; the sync wrote them for the folder it saw.
        here, wrote = profile_id(app, default_app_home(app)), profile_id(app, machine.app_homes[app])
        if here != wrote:
            problems.append(f"In this environment {names[app]}'s settings folder is {default_app_home(app)}, but the copies were written for {machine.app_homes[app]}, so a session started from this environment gets no sections for named repositories.")
        events = registered.get(app, [])
        if app in apps:
            notes.append(f"{names[app]} reads its copies at SessionStart ({'registered' if 'SessionStart' in events else 'not registered'}) and, for a child agent, at SubagentStart ({'registered' if 'SubagentStart' in events else 'not registered'}).")
        if "SessionStart" not in events:
            problems.append(f"{names[app]} has no agent-kit-sync SessionStart entry, so sections for named repositories do not reach it. Run agent-kit-sync repair.")
        elif needs_child_event(layout, machine, app) and "SubagentStart" not in events:
            problems.append(f"{names[app]} has no agent-kit-sync SubagentStart entry, so a child agent does not get sections for named repositories. Run agent-kit-sync repair.")
    if "cursor" in apps:
        if "claude" in machine.apps:
            notes.append("Cursor reads the copies rendered for it through Claude Code's SessionStart entry. agent-kit-sync adds no context to Cursor's child-agent start, because it has not verified that Cursor reads it, so a child agent Cursor starts does not get them. No real Cursor session has confirmed delivery.")
        else:
            problems.append("Cursor has no agent-kit-sync hook registration without Claude Code on this machine, so sections for named repositories do not reach it.")
    if "antigravity" in apps:
        notes.append("Antigravity gets its copies at SessionStart through the plugin's hooks. That route has been checked only against a saved startup request and response, not a real session, and the dispatcher has no child-agent start event for it.")
        if "SessionStart" not in registered.get("antigravity", []):
            problems.append("Antigravity's plugin has no agent-kit-sync SessionStart entry, so sections for named repositories do not reach it. Run agent-kit-sync repair.")
    if "kiro" in apps:
        notes.append("Kiro gets its copies at SessionStart, which only the CLI V3 engine runs. No real session has confirmed delivery, Kiro has no child-agent start event, and text over 3,000 characters is given as a list of copies to read.")
        if "SessionStart" not in registered.get("kiro", []):
            problems.append("Kiro has no agent-kit-sync SessionStart entry, so sections for named repositories do not reach it. Run agent-kit-sync repair.")
    for entry in entries:
        path = Path(entry["path"])
        base = layout.project_sections
        if not inside_without_links(base, path):
            problems.append(f"The installed copy {path} is behind a link, so it is not delivered. Remove the link; the next sync writes the copy.")
            continue
        try:
            if path.exists() and not path.is_file():
                problems.append(f"The installed copy {path} must be a regular file. Check what occupies that path before syncing again.")
                continue
            data = read_or_none(path)
        except OSError as error:
            problems.append(f"Cannot read installed copy {path}: {error}")
            continue
        if data is None:
            problems.append(f"The installed copy {path} is missing, so it is not delivered. The next sync writes it again.")
        elif sha256(data) != entry.get("hash"):
            problems.append(f"The installed copy {path} was edited, so it is not delivered. The next sync saves the edit under state/backups and rebuilds it.")
        elif not isinstance(entry.get("projects"), list):
            problems.append(f"The installed copy {path} has no record of the repositories its section names, so it is not delivered. The next sync records them.")
    return notes, problems


def _antigravity_registered(data: dict, layout: Layout) -> List[str]:
    from .register import _entry_command, ours
    entry = data.get(ANTIGRAVITY_PLUGIN_NAME)
    if not isinstance(entry, dict):
        return []
    found = []
    for event, items in entry.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("hooks"), list):
                for handler in item["hooks"]:
                    if isinstance(handler, dict) and ours(_entry_command(handler), layout.launcher):
                        found.append(event)
            elif ours(_entry_command(item), layout.launcher):
                found.append(event)
    return found


def _dry_dispatch(layout: Layout, app: str, event: str):
    if app == "antigravity":
        from .dispatch import APP_EVENTS
        payload = {"conversationId": "agent-kit-sync-doctor", "hookEventName": APP_EVENTS["antigravity"].get(event, event), "cwd": str(Path.home())}
        if event == "pre_tool_use":
            payload["toolCall"] = {"id": "doctor-1", "name": "read_file", "args": {"Path": str(Path.home() / "x")}}
        elif event == "stop":
            payload["terminationReason"] = "NO_TOOL_CALL"
    else:
        payload = {"session_id": "agent-kit-sync-doctor", "hook_event_name": event, "cwd": str(Path.home())}
        if event == "pre_tool_use":
            payload.update({"tool_name": "Read", "tool_input": {"file_path": str(Path.home() / "x")}})
    env = dict(os.environ, AGENT_KIT_SYNC_NO_BACKGROUND="1")
    try:
        result = processes.run([sys.executable, "-I", "-S", str(layout.launcher), "hook", app, event], input=json.dumps(payload).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=HOOK_CHECK_SECONDS, env=env)
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {HOOK_CHECK_SECONDS} seconds"
    except OSError as error:
        return 1, str(error)
    # A dispatcher that succeeded is judged by its answer alone; a failed one is reported with all it printed.
    said = result.stdout if result.returncode == 0 else result.stderr + result.stdout
    return result.returncode, said.decode("utf-8", "replace")


def cmd_repair(args, layout: Layout) -> int:
    from .model import load_machine
    from .register import register
    from .state import Index
    data = toml.load_file(layout.machine_file)
    data["python"] = sys.executable
    atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
    write_launcher(layout)
    machine = load_machine(layout)
    from .state import allow_hook_work
    allow_hook_work(layout)
    from . import mirrors
    mirrors.unblock(layout)   # A refused push is tried again at the next sync.
    hooks = Index(layout).hooks
    kiro_problems: List[str] = []
    changed = register(layout, machine, hooks, kiro_problems)
    say(f"Registered the dispatcher again with {sys.executable}.")
    for problem in kiro_problems:
        say(f"Kiro's hooks were not registered: {problem}")
    from .codex_trust import settle
    from .state import Alerts
    trust = settle(layout, machine, hooks, Alerts(layout), bool(changed.get("codex")), force=True)
    if trust is not None:
        if trust.approved:
            say(f"Approved {len(trust.approved)} agent-kit-sync hook entries in Codex.")
        if not trust.ok:
            say(f"Could not approve agent-kit-sync's hook entries in Codex: {trust.error}. Open /hooks in Codex and approve them.")
            return 1
    return 1 if kiro_problems else 0


# ---------------------------------------------------------------- undo


def cmd_undo(args, layout: Layout) -> int:
    from .model import load_machine
    from .state import LOCK_WAIT_SECONDS, Index, RunRecord, run_lock
    record = RunRecord.latest(layout)
    if record is None:
        say("No run to undo.")
        return 0
    if not args.yes:
        say(f"Run {record['run']} changed {len(record['files'])} files, made {len(record['commits'])} commits{', pushed' if record.get('pushed') else ''}, and installed {len(record.get('incoming', {}))} changes from other machines.")
        say("Run agent-kit-sync undo --yes to reverse it.")
        return 0
    machine = load_machine(layout)
    with run_lock(layout, wait=LOCK_WAIT_SECONDS):
        own = [c for c in record["commits"] if c]
        if own and (layout.config / ".git").exists():
            if _refused_while_unfinished(layout):
                return 1
            env = gitops.identity_env(machine.git_identity)
            for commit in reversed(own):
                result = gitops.run(layout.config, "revert", "--no-edit", commit, env=env, check=False)
                if result.returncode != 0:
                    gitops.run(layout.config, "revert", "--abort", check=False)
                    say(f"Could not reverse commit {commit[:12]}, because later changes touch the same lines. Nothing was undone; edit the files back by hand, then sync.")
                    return 1
        index = Index(layout)
        touched = {str(Path(entry["path"])) for entry in record["files"]}
        for entry in reversed(record["files"]):
            path = Path(entry["path"])
            if entry.get("kind") == "project-skill":
                # A checkout may have changed ownership or contents since the recorded run.
                say(f"agent-kit-sync left project file {path} alone during undo. Review it by hand. The next sync applies the current configuration safely.")
                touched.discard(str(path))
                continue
            if entry.get("kind") in ("instructions", "settings"):
                continue  # Shared files: restored key by key and block by block below.
            if _escapes_scoped_folder(layout, path):
                # A link in the private folder would send the write or the removal to a file elsewhere, such as one in a checkout.
                say(f"agent-kit-sync did not restore {path}, because a link makes it resolve outside {layout.project_sections}. Remove the link, and the next sync writes the copy the configuration calls for.")
                touched.discard(str(path))   # Left alone, so its index entry stays too.
                continue
            if entry.get("backup"):
                # The run put the user's own file back here when it removed the copy. Keep that file,
                # with any change made to it since, as the backup it came from before reversing.
                _keep_as_backup(path, Path(entry["backup"]), record["run"])
            if entry.get("saved"):
                atomic_write(path, Path(entry["saved"]).read_bytes())
            elif entry.get("kind") == "remove":
                continue  # The copy was already gone, so the run removed nothing here.
            elif path.exists():
                path.unlink()
        for change in reversed(record.get("settings", [])):
            from . import settings
            path = Path(change["path"])
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            new = settings.change(text, settings.file_format(path), change["key"], settings.MISSING if change["missing"] else change["old"])
            atomic_write(path, new.encode("utf-8"))
        for entry in record["files"]:
            if entry.get("kind") == "instructions" and entry.get("saved"):
                _restore_blocks(Path(entry["path"]), Path(entry["saved"]).read_text(encoding="utf-8"))
        # Items this run carried back: put their edited copies back to the reversed version at the next sync.
        for item_key in record.get("edits", []):
            index.items.setdefault(item_key, {})["force"] = True
        for key in [k for k, e in index.copies.items() if str(real(Path(e["path"]))) in touched or str(Path(e["path"])) in touched]:
            index.drop_copy(key)
        # A section this run first accepted as scoped is global again, as the restored block shows; a later pin may keep it so.
        index.scoped_items = [key for key in index.scoped_items if key not in record.get("scoped", [])]
        index.save()
        data = toml.load_file(layout.machine_file)
        for item_key, commit in record.get("incoming", {}).items():
            data.setdefault("overrides", {})[item_key] = {"kind": "pin", "commit": commit}
        atomic_write(layout.machine_file, toml.dumps(data).encode("utf-8"))
        marker = Path(record["_dir"]) / "record.json"
        saved = json.loads(marker.read_text(encoding="utf-8"))
        saved["undone"] = time.time()
        atomic_write(marker, json.dumps(saved).encode("utf-8"))
    say("Reversed the run. Changes it brought from other machines are pinned on this machine; run agent-kit-sync sync to push the reversal of this machine's own changes.")
    return 0


def _escapes_scoped_folder(layout: Layout, path: Path) -> bool:
    """Whether `path`, a file a run recorded, lies in the folder of installed copies for named repositories but now resolves outside it.

    A run records the resolved path of a file, so the folder of copies is matched under both its own spelling and its parent's
    resolved spelling, and the check runs on the spelling a sync would write to.
    """
    base = Path(os.path.abspath(layout.project_sections))
    for root in (base, real(base.parent) / base.name):
        try:
            relative = Path(os.path.abspath(path)).relative_to(root)
        except ValueError:
            continue
        return not inside_without_links(base, base / relative)
    return False


def _keep_as_backup(path: Path, backup: Path, run_id: str) -> None:
    current = read_or_none(path)
    if current is None:
        return
    if backup.exists():
        if backup.read_bytes() == current:
            return
        backup = backup.with_name(f"{backup.name}.before-undo-{run_id}")
    atomic_write(backup, current)


def _restore_blocks(path: Path, old_text: str) -> None:
    """Put the tool's blocks back as they were in `old_text`, keeping every other change."""
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        old_blocks = sections.extract(old_text)
        now = sections.extract(current)
    except sections.MarkerError:
        return
    managed = list(set(old_blocks) | set(now))
    atomic_write(path, sections.apply(current, old_blocks, managed).encode("utf-8"))


# ---------------------------------------------------------------- uninstall


WITHOUT_SYNC = (" To remove agent-kit-sync without that sync, as from an installation too broken to sync, run "
                "agent-kit-sync uninstall --yes --without-sync: edits not yet synced are then not carried back to the config repo.")


def cmd_uninstall(args, layout: Layout) -> int:
    from .engine import Engine
    from .model import ConfigError, load_machine
    from .register import unregister
    from .state import LOCK_WAIT_SECONDS, LockBusy, run_lock
    skip = getattr(args, "without_sync", False)
    if not args.yes:
        said = "This removes agent-kit-sync's blocks, settings, hook entries, and installed copies from this machine and restores what they replaced."
        if skip:
            say(said + " It does so without a last sync, so edits not yet synced are not carried back to the config repo. "
                       "Run agent-kit-sync uninstall --yes --without-sync to continue.")
        else:
            say(said + " Run agent-kit-sync uninstall --yes to continue.")
        return 0
    if not skip:
        code = _sync_before_uninstall(layout)
        if code:
            return code
    try:
        machine = load_machine(layout)
    except ConfigError as error:
        say(f"agent-kit-sync cannot read this machine's file, which says what it installed where. Nothing was removed. Correct it, then run this command again: {error}")
        return 1
    try:
        with run_lock(layout, wait=LOCK_WAIT_SECONDS):
            engine = Engine(layout)
            engine.restoring = True
            from .plan import Plan
            plan = Plan()
            from .state import mark_uninstalled, take_rerun
            mark_uninstalled(layout)   # Before the first removal: one that fails part way must not be undone by a hook.
            engine.index.hooks = []
            engine._write_copies(plan)
            engine._write_sections(plan)
            engine.write_cursor_rules(plan, everything_removed=True)
            engine.write_cursor_plugin(plan, everything_removed=True)
            engine._write_settings(plan)
            engine.index.save()
            from . import mcp_sync, placement
            placement.remove_git_hooks(engine)
            from . import mirrors
            mirrors.forget_plan(layout)   # A push still running sees this and cleans up after itself.
            mirrors.cleanup(layout)
            mcp_sync.sync_mcp_servers(layout, machine, [], engine.index, engine.alerts, removing=True)
            engine.index.save()
            kiro_problems: List[str] = []
            restore_problems: List[str] = []
            unregister(layout, machine, kiro_problems)
            engine.write_antigravity_plugin(plan, everything_removed=True)
            engine.write_kiro_steering(plan, everything_removed=True)
            from .setup import restore_registrations
            restore_registrations(layout, restore_problems)
            take_rerun(layout)   # Last: no request made before now may start another install.
    except LockBusy:
        say("Another agent-kit-sync run is in progress. Nothing was removed; run this command again when it finishes.")
        return 1
    # Entries left in Kiro's file run the kit folder's launcher, so deleting the folder first would make an entry for a hook that fails closed block.
    later = "" if kiro_problems else "; delete it yourself when you no longer need its backups and logs"
    say(f"Removed agent-kit-sync from this machine. The kit folder {layout.root} is left in place{later}. Codex keeps its approval records for the removed entries until you clear them in /hooks.")
    from .placement import left_behind
    left = left_behind(layout, engine.index)
    if left:
        say("Project files left in place:")
        for path in left:
            say("  " + path)
    if skip:
        say("The last sync was skipped, so edits not yet synced were not carried back to the config repo. Copies, instruction blocks, "
            "and settings edited since agent-kit-sync last wrote them are left as they are, except an installed copy of a section for named "
            "repositories, which is saved under state/backups first and then removed. The config repo checkout, with any commit "
            f"it has not pushed, and any held changes stay in {layout.root}.")
    for problem in restore_problems:
        say(problem)
    for problem in kiro_problems:
        say(f"agent-kit-sync's entries are still in Kiro's hooks file. Remove them before you delete the kit folder, or Kiro blocks what a hook set to fail closed guards: {problem}")
    return 1 if kiro_problems or restore_problems else 0


def _sync_before_uninstall(layout: Layout) -> int:
    """Run the sync that carries this machine's edits to the config repo. 0 when they got there and
    nothing waits for a decision; otherwise a failing code, having said why nothing was removed."""
    from types import SimpleNamespace
    from .cli import cmd_sync
    from .model import ConfigError, load_machine
    from .state import Alerts, Held
    from .vault import UNANSWERED
    started = time.time()
    code = cmd_sync(SimpleNamespace(background=False, quiet_wait=False, now=True, offline=False, must_run=True, mirrors=False), layout)
    if _refused_while_unfinished(layout, "removed"):   # The sync could not carry local edits into the checkout.
        say(WITHOUT_SYNC.strip())
        return 1
    if code:
        say("The sync that carries your edits back to the config repo failed, as shown above. Nothing was removed. Correct that and "
            "run agent-kit-sync uninstall --yes again; if this machine is offline, run it once it is online." + WITHOUT_SYNC)
        return code
    if Held(layout).all():
        say("Resolve the held changes first (agent-kit-sync held), so no edit is lost. Nothing was removed." + WITHOUT_SYNC)
        return 1
    # A sync that leaves something waiting for Git ends like any other, with only its alerts to say so.
    alerts = Alerts(layout).open()
    waiting = [alert["message"] for alert in alerts if alert["key"].startswith("carry:")]
    # Only this sync's: an item that has since left the config repo keeps an old alert, which must not stop every uninstall.
    unchecked = [alert["message"] for alert in alerts if alert.get("detail") == UNANSWERED and alert["time"] >= started]
    if waiting or unchecked:
        say("\n".join(waiting + unchecked))
        what = "an edit on this machine is not" if waiting else "an edit to a vault file on this machine may not be"
        say(f"Git did not answer, so {what} in the config repo yet. Nothing was removed. Run agent-kit-sync uninstall --yes again." + WITHOUT_SYNC)
        return 1
    try:
        reason = _not_pushed(layout, load_machine(layout))
    except ConfigError as error:
        reason = f"agent-kit-sync cannot read this machine's file: {error}"
    if reason:
        say(f"{reason}\nNothing was removed. Run agent-kit-sync uninstall --yes again once the push works." + WITHOUT_SYNC)
        return 1
    return 0


def _not_pushed(layout: Layout, machine) -> Optional[str]:
    """Why this machine's commits are not known to be in the config repo it pushes to; None when they
    are, or when it pushes to none. A sync that could not push reports that with an alert only."""
    from .state import Alerts
    try:
        if machine.cloud or not gitops.has_remote(layout.config):
            return None
        head = gitops.head(layout.config)
        if head is None:
            return None
        remote = gitops.rev(layout.config, gitops.upstream(layout.config))
        if remote is not None and (remote == head or gitops.is_ancestor(layout.config, head, remote)):
            return None
    except gitops.GitReadError as error:
        return f"agent-kit-sync could not tell whether this machine's commits reached the config repo: {error}"
    alert = next((alert["message"] for alert in Alerts(layout).open() if alert["key"] == "push"), "")
    return f"Commits in the config repo checkout, {layout.config}, are not pushed. {alert}".rstrip()


# ---------------------------------------------------------------- vault


def _run_gui_prompt(argv: List[str], *, cancel_code: int, cancel_text: str = "") -> Optional[str]:
    """Run a native GUI prompt helper safely, returning None on cancel, timeout, or launch error."""
    from . import processes
    try:
        result = processes.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GUI_PROMPT_SECONDS)
    except subprocess.TimeoutExpired:
        say("Native password prompt timed out.")
        return None
    except OSError as error:
        say(f"Could not launch native password prompt: {error}")
        return None
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        is_cancel = result.returncode == cancel_code or (cancel_text and cancel_text.lower() in err.lower())
        if not is_cancel and err:
            say(f"Native password prompt failed: {err}")
        return None
    return result.stdout.decode("utf-8", "replace").rstrip("\r\n") or None


def _prompt_gui_passphrase_once(title: str, message: str) -> Optional[str]:
    """Open a native masked password dialog without requiring a terminal. Returns None if cancelled or unavailable."""
    if sys.platform == "darwin":
        if shutil.which("osascript") is None:
            say("Native password prompt (osascript) is unavailable on this machine.")
            return None
        esc_title = title.replace("\\", "\\\\").replace('"', '\\"')
        esc_msg = message.replace("\\", "\\\\").replace('"', '\\"')
        script = f'text returned of (display dialog "{esc_msg}" with title "{esc_title}" default answer "" with hidden answer)'
        return _run_gui_prompt(["osascript", "-e", script], cancel_code=-128, cancel_text="user canceled")
    if sys.platform.startswith("win"):
        ps = shutil.which("powershell.exe") or shutil.which("powershell")
        if ps is None:
            say("Native password prompt (PowerShell) is unavailable on this machine.")
            return None
        # Escape single quotes for PowerShell single-quoted string literals.
        esc_title = title.replace("'", "''")
        esc_msg = message.replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$f = New-Object System.Windows.Forms.Form; "
            f"$f.Text = '{esc_title}'; "
            "$f.Width = 420; $f.Height = 180; "
            "$f.StartPosition = 'CenterScreen'; "
            "$f.FormBorderStyle = 'FixedDialog'; "
            "$f.MaximizeBox = $false; $f.MinimizeBox = $false; "
            "$f.TopMost = $true; "
            "$lbl = New-Object System.Windows.Forms.Label; "
            f"$lbl.Text = '{esc_msg}'; "
            "$lbl.Left = 16; $lbl.Top = 16; $lbl.Width = 372; $lbl.Height = 40; "
            "$tb = New-Object System.Windows.Forms.TextBox; "
            "$tb.Left = 16; $tb.Top = 60; $tb.Width = 372; "
            "$tb.UseSystemPasswordChar = $true; "
            "$ok = New-Object System.Windows.Forms.Button; "
            "$ok.Text = 'Unlock'; $ok.Left = 224; $ok.Top = 96; $ok.Width = 78; "
            "$ok.DialogResult = [System.Windows.Forms.DialogResult]::OK; "
            "$cancel = New-Object System.Windows.Forms.Button; "
            "$cancel.Text = 'Cancel'; $cancel.Left = 310; $cancel.Top = 96; $cancel.Width = 78; "
            "$cancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel; "
            "$f.Controls.AddRange(@($lbl, $tb, $ok, $cancel)); "
            "$f.AcceptButton = $ok; $f.CancelButton = $cancel; "
            "$f.Add_Shown({ $f.Activate(); $tb.Focus() }); "
            "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "[Console]::Out.Write($tb.Text) "
            "} else { exit 2 }"
        )
        return _run_gui_prompt([ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script], cancel_code=2)
    if shutil.which("zenity"):
        return _run_gui_prompt(["zenity", "--password", f"--title={message}"], cancel_code=1)
    if shutil.which("kdialog"):
        return _run_gui_prompt(["kdialog", "--title", title, "--password", message], cancel_code=1)
    say("No native password prompt helper found (tried osascript, PowerShell, zenity, kdialog).")
    return None


def _prompt_gui_passphrase(vault_name: str, *, confirm: bool = False) -> Optional[str]:
    title = f"Unlock vault '{vault_name}'"
    first = _prompt_gui_passphrase_once(title, f"Enter passphrase for agent-kit-sync vault '{vault_name}':")
    if not first:
        return None
    if confirm:
        second = _prompt_gui_passphrase_once(title, f"Confirm passphrase for agent-kit-sync vault '{vault_name}':")
        if first != second:
            say("Passphrases do not match.")
            return None
    return first


def _read_passphrase(args, *, confirm: bool = False, allow_env: bool = True) -> Optional[str]:
    if getattr(args, "passphrase_stdin", False):
        line = sys.stdin.readline().rstrip("\r\n")
        return line or None
    if getattr(args, "gui", False):
        return _prompt_gui_passphrase(args.vault, confirm=confirm)
    env_val = os.environ.get("AGENT_KIT_SYNC_VAULT_PASSPHRASE") if allow_env else None
    if env_val:
        return env_val
    if not sys.stdin.isatty():
        say("Passphrase required. Use --gui for a native password dialog, --passphrase-stdin, or `vault enroll` from an unlocked machine.")
        return None
    import getpass
    first = getpass.getpass(f"Passphrase for vault '{args.vault}': ")
    if not first:
        say("Passphrase must not be empty.")
        return None
    if confirm:
        second = getpass.getpass(f"Confirm passphrase for vault '{args.vault}': ")
        if first != second:
            say("Passphrases do not match.")
            return None
    return first


def _find_vault_bundles(layout: Layout, vault_name: str) -> List[Path]:
    from .engine import Engine
    bundles: List[Path] = []
    try:
        _inv, modules = Engine(layout).load_modules()
        for module in modules:
            for item in module.items:
                if item.kind == "vault_file" and item.data.get("vault", "default") == vault_name:
                    candidate = module.root / Path(*PurePosixPath(item.data["bundle"]).parts)
                    if candidate.is_file():
                        bundles.append(candidate)
    except Exception:
        pass
    return bundles


def _verify_passphrase_against_bundles(bundles: List[Path], passphrase: str) -> bool:
    from . import vault
    if not bundles:
        return True
    try:
        vault.decrypt_bytes(bundles[0].read_bytes(), passphrase)
    except vault.VaultAuthError:
        say(f"Passphrase failed authentication against {bundles[0].name}. Nothing was stored.")
        return False
    except vault.VaultError as error:
        say(f"Could not verify passphrase against {bundles[0].name}: {error}")
        return False
    return True


def _vault_unlock(args, layout: Layout) -> int:
    from . import keychain
    from .state import Alerts
    bundles = _find_vault_bundles(layout, args.vault)
    passphrase = _read_passphrase(args, confirm=not bundles)
    if not passphrase:
        return 2
    if not _verify_passphrase_against_bundles(bundles, passphrase):
        return 1
    try:
        used_backend = keychain.set_passphrase(layout, passphrase, vault=args.vault)
    except keychain.KeychainError as error:
        say(f"Could not store passphrase for vault '{args.vault}': {error}")
        return 1
    Alerts(layout).close("vault-passphrase")
    say(f"Stored passphrase for vault '{args.vault}' ({used_backend}).")
    return 0


def _vault_enroll(args, layout: Layout) -> int:
    from . import keychain, vault
    from .state import Alerts
    if args.init:
        try:
            token = vault.enroll_init(layout, args.vault)
        except vault.VaultError as error:
            say(f"Could not start vault enrollment: {error}")
            return 1
        say(token)
        return 0
    if args.seal:
        try:
            passphrase = keychain.get_passphrase(layout, vault=args.vault)
        except keychain.KeychainError as error:
            say(f"Could not read passphrase for vault '{args.vault}': {error}")
            return 1
        if not passphrase:
            say(f"Vault '{args.vault}' is locked on this machine.")
            return 1
        try:
            box = vault.enroll_seal(args.seal, passphrase)
        except vault.VaultError as error:
            say(f"Could not seal vault passphrase: {error}")
            return 1
        say(box)
        return 0
    if args.complete:
        try:
            passphrase = vault.enroll_open(layout, args.complete, args.vault)
        except vault.VaultError as error:
            say(f"Could not open enrollment token: {error}")
            return 1
        bundles = _find_vault_bundles(layout, args.vault)
        if not _verify_passphrase_against_bundles(bundles, passphrase):
            return 1
        try:
            used_backend = keychain.set_passphrase(layout, passphrase, vault=args.vault)
        except keychain.KeychainError as error:
            say(f"Could not store passphrase for vault '{args.vault}': {error}")
            return 1
        vault.enroll_clear_key(layout, args.vault)
        Alerts(layout).close("vault-passphrase")
        say(f"Stored passphrase for vault '{args.vault}' ({used_backend}).")
        return 0
    try:
        vault.enroll_clear_key(layout, args.vault)
    except vault.VaultError as error:
        say(f"Could not clear enrollment key: {error}")
        return 1
    say(f"Cleared pending enrollment key for vault '{args.vault}'.")
    return 0


def _vault_lock(args, layout: Layout) -> int:
    from . import keychain
    try:
        removed = keychain.delete_passphrase(layout, vault=args.vault)
    except keychain.KeychainError as error:
        say(f"Could not remove passphrase for vault '{args.vault}': {error}")
        return 1
    if removed:
        say(f"Removed passphrase for vault '{args.vault}'.")
    else:
        say(f"No passphrase was stored for vault '{args.vault}'.")
    return 0


def _vault_status(args, layout: Layout) -> int:
    from . import keychain, vault
    from .engine import Engine
    from .model import ConfigError
    unlocked = False
    try:
        unlocked = bool(keychain.get_passphrase(layout, vault=args.vault))
    except keychain.KeychainError as error:
        say(f"Keychain error ({keychain.backend_name(layout)}): {error}")
    say(f"Vault '{args.vault}' ({keychain.backend_name(layout)}): {'unlocked' if unlocked else 'locked'}")
    engine = Engine(layout)
    try:
        _inv, modules = engine.load_modules()
    except ConfigError as error:
        say(f"Config repo error: {error}")
        return 1
    items = [(m, item) for m in modules for item in m.items if item.kind == "vault_file" and item.data.get("vault", "default") == args.vault]
    if not items:
        say("No [[vault_files]] declared for this vault.")
        return 0
    for _module, item in items:
        target = item.data["target"]
        repository = item.data.get("repository")
        _root, dest, status = vault.resolve_destination(layout, engine.machine, target, repository)
        if status == "ok" and dest is not None:
            state = "present" if dest.exists() else "missing on disk (sync to decrypt)"
        else:
            state = status
        where = f"{repository}:{target}" if repository else f"local:{target}"
        say(f"  {item.key} -> {where} [{state}]")
    return 0


def _owner_repo_from_url(url: str) -> Optional[str]:
    text = url.strip()
    if not text:
        return None
    if text.endswith(".git"):
        text = text[:-4]
    text = text.rstrip("/")
    m = re.search(r"[:/]([^/:]+/[^/:]+)$", text)
    if m:
        return m.group(1)
    return None


def _vault_add(args, layout: Layout) -> int:
    from . import keychain, project_scope, project_skills, vault
    from .model import ConfigError, load_machine, load_module
    from .state import LOCK_WAIT_SECONDS, Index, LockBusy, run_lock
    source = Path(args.path).expanduser().resolve()
    if not source.is_file():
        say(f"{source} does not exist or is not a file.")
        return 2
    if _refused_while_unfinished(layout):
        return 1
    machine = load_machine(layout)
    repository = args.repository or ""
    target = args.target or ""
    if repository and not project_skills._REPOSITORY.fullmatch(repository):
        say(f"Invalid repository {repository!r}; expected OWNER/REPO.")
        return 2
    if not target:
        if repository:
            root_dest = vault.find_primary_checkout(machine, repository)
            if root_dest is None:
                say(f"Repository {repository} is not cloned on this machine; pass --target explicitly.")
                return 2
            try:
                target = real(source).relative_to(real(root_dest)).as_posix()
            except ValueError:
                say(f"{source} is outside {root_dest}; pass --target explicitly.")
                return 2
        else:
            found = project_scope.identify(source.parent)
            if found.state == project_scope.FOUND:
                res = gitops.run(found.checkout.root, "config", "--get", "remote.origin.url", check=False, strip_config=True)
                inferred = _owner_repo_from_url(res.stdout.decode("utf-8", "replace")) if res.returncode == 0 else None
                if inferred:
                    try:
                        target = real(source).relative_to(real(found.checkout.root)).as_posix()
                        repository = inferred
                    except ValueError:
                        target = source.name
                else:
                    target = source.name
            else:
                target = source.name
    if not vault.safe_target_rel(target):
        say(f"Unsafe target path {target!r}; use a relative path inside the repository or local secrets directory.")
        return 2
    passphrase = keychain.get_passphrase(layout, vault=args.vault)
    if not passphrase:
        say(f"Vault '{args.vault}' is locked on this machine. Unlock it with `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui` first.")
        return 1
    if repository:
        repo_root = vault.find_primary_checkout(machine, repository)
        if repo_root is not None:
            if vault._is_git_tracked(repo_root, target):
                say(f"Refusing {target}: it is tracked by Git in {repo_root}.")
                return 1
            if not vault._ensure_git_ignored(repo_root, target):
                say(f"Could not add {target} to .git/info/exclude in {repo_root}.")
                return 1
    try:
        root = _ensure_module(layout, args.module, False)
    except ConfigError as error:
        say(f"agent-kit-sync: {error}")
        return 1
    manifest = root / "module.toml"
    text = manifest.read_text(encoding="utf-8")
    try:
        if "projects" in toml.loads(text):
            say(f"Module {args.module} sets projects, so it holds only sections for named repositories; add vault files to another module.")
            return 1
    except toml.TOMLDecodeError:
        pass
    default_name = slug(f"{repository.split('/', 1)[1]}-{target}" if repository else target)
    name = args.name or default_name
    if _name_taken(text, name):
        say(_name_taken_message(args.module, name))
        return 2
    plain = source.read_bytes()
    try:
        bundle_bytes = vault.encrypt_bytes(plain, passphrase)
    except vault.VaultError as error:
        say(f"Could not encrypt {source}: {error}")
        return 1
    bundle_rel = f"vault/{name}.enc"
    atomic_write(root / Path(*PurePosixPath(bundle_rel).parts), bundle_bytes)
    entry = {"name": name, "bundle": bundle_rel, "target": target}
    if repository:
        entry["repository"] = repository
    if args.vault != "default":
        entry["vault"] = args.vault
    text = tomledit.append_entry(text, "vault_files", entry)
    toml.loads(text)
    atomic_write(manifest, text.encode("utf-8"))
    try:
        load_module(root, args.module, False)
    except ConfigError as error:
        say(f"The module no longer loads: {error}")
        return 1
    try:
        with run_lock(layout, wait=LOCK_WAIT_SECONDS):
            index = Index(layout)
            bundle_sha = sha256(bundle_bytes)
            index.vault[f"{args.module}/{name}"] = {
                "plain_sha256": sha256(plain),
                "bundle_sha256": bundle_sha,
                "carried_bundle_sha256": bundle_sha,
                "target": target,
                "repository": repository,
            }
            index.save()
    except LockBusy:
        pass
    say(f"Encrypted {source} into {args.module}/{name}. Run agent-kit-sync sync to commit and share.")
    return 0


def _vault_diff(args, layout: Layout) -> int:
    from . import keychain, vault
    from .engine import Engine
    from .model import ConfigError
    engine = Engine(layout)
    try:
        _inv, modules = engine.load_modules()
    except ConfigError as error:
        say(f"Config repo error: {error}")
        return 1
    passphrases: Dict[str, Optional[str]] = {}
    matched = 0
    for module in modules:
        for item in module.items:
            if item.kind != "vault_file":
                continue
            if args.target and item.key != args.target:
                continue
            matched += 1
            vault_name = item.data.get("vault", "default")
            target = item.data["target"]
            repository = item.data.get("repository")
            _root, dest, status = vault.resolve_destination(layout, engine.machine, target, repository)
            if status != "ok" or dest is None:
                say(f"{item.key}: {status}")
                continue
            bundle_path = module.root / Path(*PurePosixPath(item.data["bundle"]).parts)
            bundle_bytes = read_or_none(bundle_path)
            if bundle_bytes is None:
                say(f"{item.key}: missing encrypted bundle {bundle_path}")
                continue
            if vault_name not in passphrases:
                passphrases[vault_name] = keychain.get_passphrase(layout, vault=vault_name)
            passphrase = passphrases[vault_name]
            if not passphrase:
                say(f"{item.key}: vault '{vault_name}' is locked")
                continue
            try:
                remote_plain = vault.decrypt_bytes(bundle_bytes, passphrase)
            except vault.VaultError as error:
                say(f"{item.key}: {error}")
                continue
            local_bytes = read_or_none(dest)
            if local_bytes is None:
                say(f"{item.key}: missing local file ({dest})")
            elif sha256(local_bytes) == sha256(remote_plain):
                say(f"{item.key}: in sync")
            else:
                say(f"{item.key}: {vault.safe_diff_summary(target, local_bytes, remote_plain)}")
    if not matched:
        say("No matching [[vault_files]] items.")
    return 0


def _vault_rekey(args, layout: Layout) -> int:
    from . import keychain, vault
    from .engine import Engine
    from .model import ConfigError
    from .state import LOCK_WAIT_SECONDS, Alerts, Index, LockBusy, run_lock
    if _refused_while_unfinished(layout):
        return 1
    try:
        old_pass = keychain.get_passphrase(layout, vault=args.vault)
    except keychain.KeychainError as error:
        say(f"Could not read current passphrase for vault '{args.vault}': {error}")
        return 1
    if not old_pass:
        say(f"Vault '{args.vault}' is locked on this machine. Unlock it before rekeying.")
        return 1
    bundles = _find_vault_bundles(layout, args.vault)
    if not bundles:
        say(f"No [[vault_files]] declared for vault '{args.vault}'.")
        return 0
    if not _verify_passphrase_against_bundles(bundles, old_pass):
        return 1
    # Collect and validate the new passphrase before taking the run lock or touching any bundle.
    new_pass = _read_passphrase(args, confirm=True, allow_env=False)
    if not new_pass:
        return 2
    try:
        keychain.validate_passphrase(new_pass)
    except keychain.KeychainError as error:
        say(f"Invalid new passphrase for vault '{args.vault}': {error}. Nothing was changed.")
        return 1
    try:
        with run_lock(layout, wait=LOCK_WAIT_SECONDS):
            if _refused_while_unfinished(layout):
                return 1
            engine = Engine(layout)
            try:
                _inv, modules = engine.load_modules()
            except ConfigError as error:
                say(f"Config repo error: {error}")
                return 1
            items = [
                (m, item)
                for m in modules
                for item in m.items
                if item.kind == "vault_file" and item.data.get("vault", "default") == args.vault
            ]
            if not items:
                say(f"No [[vault_files]] declared for vault '{args.vault}'.")
                return 0
            prepared = []
            for module, item in items:
                bundle_path = module.root / Path(*PurePosixPath(item.data["bundle"]).parts)
                old_bundle = read_or_none(bundle_path)
                if old_bundle is None:
                    say(f"Missing encrypted bundle for {item.key}: {bundle_path}. Nothing was changed.")
                    return 1
                try:
                    plain = vault.decrypt_bytes(old_bundle, old_pass)
                    new_bundle = vault.encrypt_bytes(plain, new_pass)
                    if vault.decrypt_bytes(new_bundle, new_pass) != plain:
                        say(f"Round-trip verification failed for {item.key}. Nothing was changed.")
                        return 1
                except vault.VaultError as error:
                    say(f"Could not re-encrypt {item.key}: {error}. Nothing was changed.")
                    return 1
                prepared.append((item, bundle_path, old_bundle, plain, new_bundle))
            written = []
            try:
                for _item, bundle_path, old_bundle, _plain, new_bundle in prepared:
                    atomic_write(bundle_path, new_bundle)
                    written.append((bundle_path, old_bundle))
                used_backend = keychain.set_passphrase(layout, new_pass, vault=args.vault)
            except (OSError, keychain.KeychainError) as error:
                for bundle_path, old_bundle in reversed(written):
                    try:
                        atomic_write(bundle_path, old_bundle)
                    except OSError:
                        pass
                say(f"Could not complete rekey for vault '{args.vault}': {error}. Restored previous bundles.")
                return 1
            index = Index(layout)
            for item, _bundle_path, _old_bundle, plain, new_bundle in prepared:
                new_bundle_sha = sha256(new_bundle)
                index.vault[item.key] = {
                    "plain_sha256": sha256(plain),
                    "bundle_sha256": new_bundle_sha,
                    "carried_bundle_sha256": new_bundle_sha,
                    "target": item.data["target"],
                    "repository": item.data.get("repository") or "",
                }
            index.save()
            Alerts(layout).close("vault-passphrase")
    except LockBusy:
        say("Another agent-kit-sync run is in progress. Nothing was changed.")
        return 1
    say(f"Rekeyed {len(prepared)} item(s) for vault '{args.vault}' ({used_backend}). Run agent-kit-sync sync to push and re-enroll other machines.")
    return 0


def cmd_vault(args, layout: Layout) -> int:
    action = args.vault_command
    if action == "unlock":
        return _vault_unlock(args, layout)
    if action == "enroll":
        return _vault_enroll(args, layout)
    if action == "rekey":
        return _vault_rekey(args, layout)
    if action == "lock":
        return _vault_lock(args, layout)
    if action == "status":
        return _vault_status(args, layout)
    if action == "add":
        return _vault_add(args, layout)
    return _vault_diff(args, layout)


# ---------------------------------------------------------------- update


def cmd_update(args, layout: Layout) -> int:
    from .model import load_machine
    from .selfupdate import update
    policy = "apply" if args.apply else load_machine(layout).policy.get("tool_updates", "apply")
    outcome, detail = update(layout, policy)
    say(f"Tool update: {outcome} {detail}".strip())
    return 0 if outcome in ("current", "updated", "pinned", "held") else 1
