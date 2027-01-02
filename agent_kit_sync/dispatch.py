"""The dispatcher: one registered command per event that runs every synced hook for it.

It must start fast, so it imports only the standard library modules it needs and reads
the index directly. Everything slow, such as a sync run, happens in a detached process.
"""

from __future__ import annotations
from . import forkrun, processes, runtimes

import json
import os
import sys
import time

# The tool's event names, and each app's name for them.
APP_EVENTS = {
    "claude": {"session_start": "SessionStart", "user_prompt": "UserPromptSubmit", "pre_tool_use": "PreToolUse", "post_tool_use": "PostToolUse",
               "stop": "Stop", "subagent_start": "SubagentStart", "subagent_stop": "SubagentStop", "pre_compact": "PreCompact", "session_end": "SessionEnd"},
    "codex": {"session_start": "SessionStart", "user_prompt": "UserPromptSubmit", "pre_tool_use": "PreToolUse", "post_tool_use": "PostToolUse",
              "stop": "Stop", "subagent_start": "SubagentStart", "subagent_stop": "SubagentStop", "pre_compact": "PreCompact", "session_end": "SessionEnd"},
    "antigravity": {"session_start": "SessionStart", "user_prompt": "PreInvocation", "pre_tool_use": "PreToolUse", "post_tool_use": "PostToolUse",
                    "stop": "Stop"},
    # Kiro has no child-agent start event.
    "kiro": {"session_start": "SessionStart", "user_prompt": "UserPromptSubmit", "pre_tool_use": "PreToolUse", "post_tool_use": "PostToolUse",
             "stop": "Stop", "subagent_stop": "SubagentStop", "pre_compact": "PreCompact", "session_end": "SessionEnd"},
}
# Each app's tool names, by the tool's own names.
APP_TOOLS = {
    "claude": {"shell": ["Bash", "PowerShell"], "read": ["Read"], "write": ["Write", "NotebookEdit"], "edit": ["Edit", "MultiEdit"],
               "search": ["Grep", "Glob"], "web": ["WebFetch", "WebSearch"], "task": ["Agent", "Task"], "mcp": ["mcp__.*"]},
    "codex": {"shell": ["Bash"], "read": [], "write": ["apply_patch"], "edit": ["apply_patch"], "search": [], "web": [], "task": ["Agent"], "mcp": ["mcp__.*"]},
    "antigravity": {"shell": ["run_command"], "read": ["read_file", "view_file", "view_file_outline", "view_code_item"],
                    "write": ["write_file", "write_to_file"],
                    "edit": ["edit_file", "replace_file_content", "multi_replace_file_content"],
                    "search": ["grep_search", "find_by_name", "list_dir"],
                    "web": ["search_web", "read_url_content"],
                    "task": ["invoke_subagent"], "mcp": ["call_mcp_tool", "mcp_.*"]},
    "kiro": {"shell": ["execute_bash", "execute_pwsh", "control_bash_process", "control_pwsh_process"], "read": ["read_file", "list_directory"], "write": ["fs_write"],
             "edit": ["str_replace", "fs_append", "delete_file", "code", "semantic_rename", "smart_relocate"], "search": ["grep_search", "file_search"],
             "web": ["web_fetch", "remote_web_search"], "task": ["invoke_sub_agent"], "mcp": ["mcp_.*"]},
}
# Cursor runs Claude Code's entries and tests each matcher as a regular expression against its own
# tool names, so a Claude Code matcher also lists these. Cursor reports every file edit as Write, and
# an MCP tool as MCP:<tool name>. Claude Code's own Write then also matches an edit hook's matcher;
# the tool-kind filter in main() still runs only the hooks for the tool that was used.
CURSOR_TOOLS = {"shell": ["Shell"], "edit": ["Write"], "mcp": ["MCP:.*"]}
WRITE_TOOLS = {
    "claude": ["Write", "Edit", "MultiEdit", "NotebookEdit"],
    "codex": ["apply_patch"],
    "antigravity": ["write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"],
    "kiro": ["fs_write", "fs_append", "str_replace", "delete_file", "semantic_rename", "smart_relocate"],
}
CLAUDE_MIN_ON_FAILURE = (2, 1, 295)
DEFAULT_HOOK_SECONDS = 300   # The time limit of a synced hook that declares none.


def tool_kind(app: str, name: str) -> str:
    if name.startswith(("mcp__", "MCP:")) or (app == "antigravity" and (name == "call_mcp_tool" or name.startswith("mcp_"))) or (app == "kiro" and name.startswith("mcp_")):
        return "mcp"
    for kind, names in APP_TOOLS.get(app, {}).items():
        if name in names:
            return kind
    if app == "codex" and name in ("exec_command", "functions.exec_command", "shell", "local_shell"):
        return "shell"
    return name.lower()


def _resolved_tool_kind(app: str, calling: str, tool_name: str) -> str:
    """Resolve tool kind after to_claude() translation, falling back to Antigravity's native names."""
    kind = tool_kind("claude" if calling in ("antigravity", "kiro") else app, tool_name)
    if calling == "kiro" and kind == tool_name.lower():
        kind = tool_kind("kiro", tool_name)
    if calling == "antigravity" and kind == tool_name.lower():
        kind = tool_kind("antigravity", tool_name)
    return kind


def _exclusion_kind(app: str, calling: str, raw: dict, translated: dict, translation_ok: bool):
    """Return a kind only for an exact native name and a successful translation."""
    if not translation_ok:
        return None
    if calling == "kiro":
        return None  # Kiro does not document its tools' argument names, so no call is known to be safe to skip.
    if calling == "antigravity":
        call = raw.get("toolCall")
        if not isinstance(call, dict) or not isinstance(call.get("args"), dict):
            return None
        name = call.get("name")
        tool_input = call["args"]
        names = APP_TOOLS["antigravity"]
    else:
        if not isinstance(raw.get("tool_input"), dict):
            return None
        name = raw.get("tool_name")
        tool_input = raw["tool_input"]
        names = APP_TOOLS.get(app, {})
    if not isinstance(name, str):
        return None
    # MCP names and wrappers can contain arbitrary operations; always run their hooks.
    known = any(name in values for kind, values in names.items() if kind != "mcp")
    if calling == "cursor":
        known = known or name in ("Shell", "StrReplace", "MultiStrReplace", "EditNotebook")
    elif calling == "codex":
        known = known or name in ("exec_command", "shell", "local_shell")
    translated_name = translated.get("tool_name")
    if not known or not isinstance(translated_name, str):
        return None
    kind = _resolved_tool_kind(app, calling, translated_name)
    if kind in ("read", "search") and (_contains_sensitive_field(tool_input)
                                       or _contains_sensitive_field(translated.get("tool_input"))):
        return None
    return kind if kind in ("shell", "read", "write", "edit", "search", "web", "task") else None


def _contains_sensitive_field(value):
    """Keep hooks on fields that could carry commands or edits, including nested fields."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            for key, child in current.items():
                if isinstance(key, str):
                    key = key.casefold()
                    if "command" in key or "script" in key or key in (
                        "cmd", "shell", "bash", "powershell", "code", "input", "patch", "content",
                        "file_text", "new_string", "new_source", "body", "text", "message", "edits",
                    ):
                        return True
                pending.append(child)
        elif isinstance(current, list):
            pending.extend(current)
    return False


def matcher_for(app: str, tools) -> str:
    """A regex matching the app's names for the tool kinds, or "*" for every tool."""
    if not tools:
        return "*"
    names = []
    for kind in tools:
        names.extend(APP_TOOLS.get(app, {}).get(kind, []))
        if app == "claude":
            names.extend(CURSOR_TOOLS.get(kind, []))
        elif app == "antigravity" and kind == "edit":
            # Antigravity can overwrite an existing file via write_file/write_to_file, which to_claude maps to Edit.
            names.extend(APP_TOOLS["antigravity"].get("write", []))
    names = sorted(set(names))
    return "^(?:" + "|".join(names) + ")$" if names else "*"


# ---------------------------------------------------------------- running hooks


def caller(app: str, payload: dict) -> str:
    """Cursor runs Claude Code's entries and puts cursor_version in every hook's input; report the app that actually called.

    The environment is not used: Claude Code started from a terminal inside Cursor inherits Cursor's variables.
    """
    if app == "claude" and isinstance(payload, dict) and "cursor_version" in payload:
        return "cursor"
    return app


# What {{kit.app}} in a hook's args is stored as, so {{kit.literal app}} still reaches the hook as text.
APP_ARG = "\x00kit.app\x00"


def hook_args(hook: dict, calling: str) -> list:
    """The hook's args with the calling app in place of {{kit.app}}; one registration serves every app."""
    return [str(arg).replace(APP_ARG, calling) for arg in hook.get("args", [])]


def run_one(hook: dict, app: str, event: str, raw: bytes, payload: dict, env: dict) -> dict:
    import subprocess
    import time
    args = hook_args(hook, env.get("AGENT_KIT_SYNC_APP") or caller(app, payload))
    path = hook["path"]
    runtime = hook.get("runtime", "python")
    if runtime == "python":
        cmd = [sys.executable, path] + args
    elif runtime == "node":
        cmd = ["node", path] + args
    elif runtime == "bash":
        cmd = [runtimes.bash() or "bash", path] + args
    else:
        cmd = [path] + args
    if hook.get("protocol") == "kit":
        data = json.dumps(kit_input(app, event, payload)).encode("utf-8")
    else:
        data = raw
    started = time.monotonic()
    if not os.path.isfile(path):
        # Python exits 2 when its script is missing, which would read as the hook blocking the action.
        return {"hook": hook, "code": None, "stdout": b"", "stderr": f"its file {path} is missing".encode("utf-8"), "seconds": 0.0}
    cwd = payload.get("cwd") or None
    if cwd and hook.get("project") and not os.path.isdir(cwd):
        cwd = None   # A guard that fails closed still runs when the session's folder is gone; it starts where this process is.
    try:
        result = None
        if hook.get("fork") is True and runtime == "python" and forkrun.available() and (cwd is None or os.path.isdir(cwd)):
            # A forked copy of this process skips the interpreter start; a failed fork, or a missing
            # folder (whose error text the subprocess path words), takes the subprocess path below.
            try:
                result = forkrun.run(path, args, data, env, cwd, hook.get("timeout", DEFAULT_HOOK_SECONDS))
            except forkrun.ForkUnavailable:
                result = None
        if result is None:
            result = processes.run(cmd, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=hook.get("timeout", DEFAULT_HOOK_SECONDS), env=env, cwd=cwd)
        return {"hook": hook, "code": result.returncode, "stdout": result.stdout, "stderr": result.stderr, "seconds": time.monotonic() - started}
    except subprocess.TimeoutExpired:
        return {"hook": hook, "code": None, "stdout": b"", "stderr": b"timed out", "timeout": True, "seconds": time.monotonic() - started}
    except OSError as error:
        return {"hook": hook, "code": None, "stdout": b"", "stderr": str(error).encode(), "seconds": time.monotonic() - started}


def kit_input(app: str, event: str, payload: dict) -> dict:
    calling = caller(app, payload)
    return {
        "app": calling, "event": event, "tool": _resolved_tool_kind(app, calling, str(payload.get("tool_name", ""))),
        "tool_input": payload.get("tool_input"), "session_id": payload.get("session_id", ""), "cwd": payload.get("cwd", ""),
        "stop_hook_active": bool(payload.get("stop_hook_active")), "prompt": payload.get("prompt"), "native": payload,
    }


def failed(result: dict) -> bool:
    if result.get("timeout") or result["code"] is None:
        return True
    if result["code"] not in (0, 2):
        return True
    if result["hook"].get("protocol") == "kit" and result["code"] == 0 and result["stdout"].strip():
        try:
            json.loads(result["stdout"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return True
    return False


def parse_json(blob: bytes):
    text = blob.decode("utf-8", "replace").strip()
    if not text.startswith("{"):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


class Combined:
    """Everything the matching hooks said, before it is written in the app's format."""

    def __init__(self):
        self.blocked = False
        self.decision = None          # allow, deny, ask, continue
        self.reasons = []
        self.context = []
        self.user = []
        self.updated_input = None
        self.extra = {}               # other JSON fields from a single native hook

    def note_decision(self, value: str, reason: str = "") -> None:
        rank = {"deny": 4, "block": 4, "continue": 3, "ask": 2, "allow": 1}
        if self.decision is None or rank.get(value, 0) > rank.get(self.decision, 0):
            self.decision = value
        if reason:
            self.reasons.append(reason)


def combine(app: str, event: str, results, child_plain: bool = False) -> Combined:
    """`child_plain` keeps plain text a hook prints at a child agent's start, which is context only when scoped text goes with it."""
    out = Combined()
    for result in results:
        hook = result["hook"]
        name = f"{hook['module']}/{hook['name']}"
        if failed(result):
            detail = "timed out" if result.get("timeout") else (result["stderr"].decode("utf-8", "replace").strip()[-300:] or f"exit code {result['code']}")
            if hook.get("on_failure") == "closed":
                message = f"The {name} hook failed ({detail}), and it is set to block when it fails."
                if event in ("pre_tool_use", "user_prompt", "stop", "subagent_stop", "post_tool_use"):
                    out.note_decision("deny" if event in ("pre_tool_use", "user_prompt", "post_tool_use") else "continue", message)
                    out.blocked = True
                else:
                    out.user.append("agent-kit-sync: " + message + " This event cannot be blocked, so the session continues.")
            else:
                out.user.append(f"agent-kit-sync: the {name} hook failed ({detail}) and was skipped.")
            continue
        if hook.get("protocol") == "kit":
            data = parse_json(result["stdout"]) or {}
            decision = data.get("decision", "allow")
            if decision in ("deny", "ask", "continue"):
                out.note_decision(decision, str(data.get("reason", "")))
            if data.get("agent_context"):
                out.context.append(str(data["agent_context"]))
            if data.get("user_message"):
                out.user.append(str(data["user_message"]))
            if data.get("updated_input") is not None:
                out.updated_input = data["updated_input"]
            continue
        # Native hook: read exit code 2, the app's JSON fields, or plain output.
        if result["code"] == 2:
            out.note_decision("deny" if event in ("pre_tool_use", "user_prompt") else "continue", result["stderr"].decode("utf-8", "replace").strip())
            out.blocked = True
            continue
        data = parse_json(result["stdout"])
        if data is None:
            text = result["stdout"].decode("utf-8", "replace").strip()
            if text and (event in ("session_start", "user_prompt") or (event == "subagent_start" and child_plain)):
                out.context.append(text)
            continue
        specific = data.get("hookSpecificOutput") if isinstance(data.get("hookSpecificOutput"), dict) else {}
        permission = specific.get("permissionDecision")
        if permission in ("deny", "ask", "allow"):
            out.note_decision(permission, str(specific.get("permissionDecisionReason", "")) if permission != "allow" else "")
        if data.get("decision") == "block":
            out.note_decision("deny" if event in ("pre_tool_use", "user_prompt", "post_tool_use") else "continue", str(data.get("reason", "")))
        if specific.get("additionalContext"):
            out.context.append(str(specific["additionalContext"]))
        if specific.get("updatedInput") is not None:
            out.updated_input = specific["updatedInput"]
        if data.get("systemMessage"):
            out.user.append(str(data["systemMessage"]))
        for key in ("continue", "stopReason", "suppressOutput"):
            if key in data:
                out.extra[key] = data[key]
    return out


def emit(app: str, event: str, combined: Combined, payload: dict, cursor_ask_is_deny: bool) -> tuple:
    """Return (exit code, stdout bytes) in the calling app's format."""
    native_event = APP_EVENTS.get(app, {}).get(event, event)
    decision = combined.decision
    if decision == "ask" and cursor_ask_is_deny:
        decision = "deny"
        combined.reasons.append("Ask the user before running this; the app does not support confirmation prompts from hooks.")
    if app == "codex" and decision == "ask":
        decision = "deny"
        combined.reasons.append("Ask the user before running this.")
    reason = "\n".join(r for r in combined.reasons if r)
    out = {}
    specific = {}
    if event == "pre_tool_use":
        if decision in ("deny", "ask"):
            specific = {"hookEventName": native_event, "permissionDecision": decision, "permissionDecisionReason": reason or "Blocked by a hook."}
        elif decision == "allow" or combined.updated_input is not None:
            specific = {"hookEventName": native_event, "permissionDecision": "allow"}
            if combined.updated_input is not None:
                specific["updatedInput"] = combined.updated_input
    elif event in ("stop", "subagent_stop"):
        if decision == "continue" or (decision == "deny"):
            out["decision"] = "block"
            out["reason"] = reason or "A hook asked the agent to keep working."
    elif event in ("user_prompt", "post_tool_use"):
        if decision in ("deny", "continue"):
            out["decision"] = "block"
            out["reason"] = reason or "Blocked by a hook."
    if combined.context and event not in ("stop", "subagent_stop") or (combined.context and app == "claude"):
        specific.setdefault("hookEventName", native_event)
        specific["additionalContext"] = "\n\n".join(combined.context)
    if specific:
        out["hookSpecificOutput"] = specific
    if combined.user:
        out["systemMessage"] = "\n".join(combined.user)
    out.update({k: v for k, v in combined.extra.items() if k not in out})
    if app == "codex" and event in ("stop", "subagent_stop") and not out:
        return 0, b"{}"
    return 0, (json.dumps(out).encode("utf-8") if out else b"")


# ---------------------------------------------------------------- entry point


def detach(argv, layout_root: str) -> None:
    """Reserve one worker before launch; busy triggers only record pending work."""
    from .background import start
    start(argv, layout_root)


def copies_changed(index: dict) -> bool:
    for entry in index.get("copies", {}).values():
        if entry.get("away"):
            continue   # A copy in a worktree that is listed but not there now; a sync could do nothing about it.
        try:
            st = os.stat(entry["path"])
        except OSError:
            return True
        sig = entry.get("sig")
        if sig is None or sig != [st.st_size, st.st_mtime_ns]:
            return True
    return False


def _write_paths(calling: str, raw: dict, payload: dict):
    """Return all known destinations, or None when the write cannot be classified safely."""
    import re
    name = raw.get("tool_name") if calling == "kiro" else payload.get("tool_name")
    args = raw.get("tool_input") if calling == "kiro" else payload.get("tool_input")
    if calling == "codex" and name == "apply_patch":
        if isinstance(args, dict):
            supplied = [args[key] for key in ("command", "patch", "input") if key in args]
            patch = supplied[0] if supplied and all(isinstance(value, str) and value == supplied[0] for value in supplied) else None
        else:
            patch = args if isinstance(args, str) else None
        if not patch or not patch.strip().startswith("*** Begin Patch") or not patch.strip().endswith("*** End Patch"):
            return None
        paths = []
        for line in patch.splitlines():
            match = re.match(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", line)
            if match:
                if match.group(1).startswith(('"', "'")):
                    return None
                paths.append(match.group(1))
            elif line.startswith("*** ") and line not in ("*** Begin Patch", "*** End Patch", "*** End of File"):
                return None
        return paths or None
    if not isinstance(args, dict):
        return None
    if calling == "kiro" and name == "semantic_rename":
        return None  # A symbol rename can edit files beyond the supplied location.
    if calling == "kiro" and name == "smart_relocate":
        fields = ("sourcePath", "destinationPath")
        return [args[k] for k in fields] if all(isinstance(args.get(k), str) and args[k] for k in fields) else None
    fields = ("file_path", "path", "notebook_path", "targetFile", "TargetFile", "Path")
    paths = [args[k] for k in fields if k in args]
    return paths if paths and all(isinstance(p, str) and p for p in paths) else None


def _sync_write_relevant(layout_root: str, index: dict, calling: str, raw: dict, payload: dict, translation_ok: bool) -> bool:
    """Skip only writes whose complete path set is known and outside managed destinations."""
    from pathlib import Path, PurePosixPath
    if not translation_ok or not isinstance(index, dict) or not isinstance(index.get("copies"), dict):
        return True
    paths = _write_paths(calling, raw, payload)
    if paths is None:
        return True
    cwd = payload.get("cwd")
    if any(not os.path.isabs(os.path.expanduser(p)) for p in paths) and (not isinstance(cwd, str) or not os.path.isabs(cwd)):
        return True

    normalized = {}

    def normal(path):
        if path not in normalized:
            normalized[path] = os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(path))))
        return normalized[path]

    def within(path, root):
        try:
            return os.path.commonpath((path, root)) == root
        except ValueError:
            return False

    targets = [normal(os.path.expanduser(p) if os.path.isabs(os.path.expanduser(p)) else os.path.join(cwd, p)) for p in paths]
    # Writers publish the journal before touching a copy, then save the index
    # before removing the journal. Read in that order to cover either snapshot.
    journal_path = os.path.join(layout_root, "state", "journal.json")
    try:
        with open(journal_path, encoding="utf-8") as handle:
            journal = json.load(handle)
    except FileNotFoundError:
        journal = {"entries": []}
    except (OSError, ValueError):
        return True
    if not isinstance(journal, dict) or not isinstance(journal.get("entries"), list):
        return True
    pending_copies = {}
    for number, entry in enumerate(journal["entries"]):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not os.path.isabs(entry["path"]):
            return True
        if any(within(normal(entry["path"]), p) for p in targets):
            return True
        if isinstance(entry.get("index"), dict):
            pending_copies[f"pending:{number}"] = entry["index"]
    try:
        with open(os.path.join(layout_root, "state", "index.json"), encoding="utf-8") as handle:
            latest = json.load(handle)
    except (OSError, ValueError):
        return True
    if not isinstance(latest, dict) or not isinstance(latest.get("copies"), dict):
        return True
    index = dict(index)
    for collection in ("copies", "blocks", "settings", "mcp", "vault"):
        before, after = index.get(collection, {}), latest.get(collection, {})
        if not isinstance(before, dict) or not isinstance(after, dict):
            return True
        index[collection] = {**before, **{f"latest:{key}": value for key, value in after.items()}}
    index["copies"].update(pending_copies)
    config = normal(os.path.join(layout_root, "config"))
    local_modules = normal(os.path.join(layout_root, "local", "modules"))
    installed = normal(os.path.join(layout_root, "installed"))
    if any(within(p, root) or within(root, p) for p in targets for root in (config, local_modules, installed)):
        return True
    # These files can be installed while the index still describes an earlier run.
    from .plan import INSTRUCTION_FILES, SETTINGS_FILES
    from .model import ConfigError, load_machine
    from .paths import Layout
    try:
        machine = load_machine(Layout(Path(layout_root)))
    except (ConfigError, OSError, ValueError, TypeError):
        return True
    for app, name in list(INSTRUCTION_FILES.items()) + list(SETTINGS_FILES.items()):
        if app not in machine.apps:
            continue
        home = machine.app_homes.get(app)
        if home is None or not home.is_absolute():
            return True
        destination = normal(str(home / name))
        if any(within(destination, p) for p in targets):
            return True
    legacy_homes = machine.app_homes
    for collection in ("copies", "blocks", "settings", "mcp"):
        entries = index.get(collection, {})
        if not isinstance(entries, dict):
            return True
        for entry in entries.values():
            if not isinstance(entry, dict):
                return True
            path = entry.get("path")
            if not isinstance(path, str) or not path or not os.path.isabs(path):
                if collection == "blocks" and entry.get("consumed") is True:
                    app = entry.get("app")
                    names = {"claude": "CLAUDE.md", "codex": "AGENTS.md"}
                    if app not in names:
                        return True
                    if any(os.path.normcase(os.path.basename(p)) == os.path.normcase(names[app]) for p in targets):
                        from .model import ConfigError, load_machine
                        from .paths import Layout
                        try:
                            if legacy_homes is None:
                                legacy_homes = load_machine(Layout(Path(layout_root))).app_homes
                            home = legacy_homes.get(app)
                            if home is None or normal(str(home / names[app])) in targets:
                                return True
                        except (ConfigError, OSError, ValueError, TypeError):
                            return True
                    continue
                return True
            if path and isinstance(path, str) and any(within(normal(path), p) for p in targets):
                return True
    # A new skill file has no index entry. Its installed root is derived from the
    # module's declared source directory and the relative path recorded for a copy.
    from . import toml
    manifests = {}
    for entry in index["copies"].values():
        if entry.get("kind") != "skill" or entry.get("project_root"):
            continue
        key, source, dest = entry.get("item_key"), entry.get("source_rel"), entry.get("path")
        if not all(isinstance(v, str) and v for v in (key, source, dest)) or "/" not in key:
            return True
        module, item = key.split("/", 1)
        manifest = (str(Path(__file__).resolve().parent.parent / "kit" / "module.toml") if module == "agent-kit-sync" and entry.get("local")
                    else os.path.join(layout_root, "local" if entry.get("local") else "config", "modules", module, "module.toml"))
        if manifest not in manifests:
            try:
                manifests[manifest] = toml.load_file(manifest)
            except (OSError, ValueError, UnicodeError):
                manifests[manifest] = None
        data = manifests[manifest]
        definition = next((s for s in data.get("skills", []) if isinstance(s, dict) and s.get("name") == item), None) if isinstance(data, dict) else None
        if not definition or not isinstance(definition.get("dir"), str):
            return True
        try:
            relative = PurePosixPath(source).relative_to(PurePosixPath(definition["dir"].rstrip("/")))
        except ValueError:
            return True
        root = Path(dest)
        for _ in relative.parts:
            root = root.parent
        if any(within(p, normal(str(root))) for p in targets):
            return True
    vault = index.get("vault", {})
    if not isinstance(vault, dict):
        return True
    for entry in vault.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
            return True
        target = entry["target"].replace("/", os.sep)
        if entry.get("repository"):
            # A repository destination may not be resolvable in the fast hook.
            if calling == "kiro" and raw.get("tool_name") == "smart_relocate":
                return True  # Either side may be a directory containing the target.
            if any(p == normal(target) or p.endswith(os.sep + os.path.normcase(target)) for p in targets):
                return True
        elif any(within(normal(os.path.join(layout_root, "local", "secrets", target)), p) for p in targets):
            return True
    return False


def _seen_path(state: str, session: str) -> str:
    return os.path.join(state, "seen", session.replace("/", "_").replace("\\", "_")[:120] + ".json")


def _seen(state: str, session: str) -> set:
    try:
        with open(_seen_path(state, session), encoding="utf-8") as handle:
            return set(json.load(handle))
    except (OSError, ValueError):
        return set()


def waits_for_user(alert: dict) -> bool:
    """True for an alert that only reports a change waiting for the user's decision.

    Such an alert is not delivered anywhere: no notification, no line in a session, no agent
    context. It stays in `status` and `held` until the user asks to see it.
    """
    return bool(alert.get("waiting"))


def unseen_alerts(state: str, session: str) -> list:
    """Open alerts this session has not been shown, leaving out the ones that wait for the user.

    mark_shown records the ones delivered.
    """
    try:
        with open(os.path.join(state, "alerts.json"), encoding="utf-8") as handle:
            alerts = [a for a in json.load(handle) if not a.get("closed") and not waits_for_user(a)]
    except (OSError, ValueError):
        return []
    if not alerts:
        return []
    seen = _seen(state, session)
    return [a for a in alerts if a.get("id") not in seen]


def mark_shown(state: str, session: str, alerts: list) -> None:
    if not alerts:
        return
    path = _seen_path(state, session)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(sorted(_seen(state, session) | {a["id"] for a in alerts}), handle)
        os.replace(tmp, path)
    except OSError:
        pass


def alert_lines(event: str, alerts: list) -> tuple:
    """The text for the user and the line for the agent that deliver these alerts."""
    user = ["agent-kit-sync: " + alert["message"] for alert in alerts]
    context = []
    if alerts and event != "stop":
        # Never an alert's own command here: that is what settles it, and it can change or push something.
        context.append(f"agent-kit-sync raised {len(alerts)} alert(s) for the user. Run `agent-kit-sync status` to see them, then follow the agent-kit-sync-resolve skill to help the user decide.")
    return user, context


def pass_through(app: str, event: str, results: list, alerts: list, ask_is_deny: bool, scoped: str = "", scoped_first: bool = False):
    """When one native hook ran and did not fail, return its own (exit code, stdout, stderr, delivered alerts).

    The output stays byte for byte what the hook printed unless alerts or the text of scoped sections (`scoped`) must be
    added, or the hook asked for confirmation where the app may not enforce it (Codex, and any machine with Cursor,
    as in emit), which becomes a refusal telling the agent to ask. Alerts that cannot be added without rewriting the
    output, after exit code 2, wait for the session's next event. Scoped text does not wait: after exit code 2 the hook's
    own decision stands and the text is not added, and with empty output or plain text the combining path adds it. Returns
    None when the combining path must handle the results.
    """
    if len(results) != 1:
        return None
    result = results[0]
    if result["hook"].get("protocol", "native") != "native" or failed(result):
        return None
    stdout, stderr = result["stdout"], result["stderr"]
    if result["code"] == 2:
        return 2, stdout, stderr, []
    if not stdout.strip():
        if alerts or scoped or (app == "codex" and event in ("stop", "subagent_stop")):
            return None  # The combining path adds the alerts and the scoped text, or the empty object Codex needs on stop.
        return 0, stdout, stderr, []
    data = parse_json(stdout)
    if data is None and (alerts or scoped) and event in ("session_start", "user_prompt", "subagent_start"):
        return None  # Plain text here is context; the combining path keeps it and adds the alerts and the scoped text.
    if not isinstance(data, dict):
        return 0, stdout, stderr, []
    specific = data.get("hookSpecificOutput") if isinstance(data.get("hookSpecificOutput"), dict) else None
    convert_ask = (ask_is_deny or app == "codex") and specific is not None and specific.get("permissionDecision") == "ask"
    if not alerts and not scoped and not convert_ask:
        return 0, stdout, stderr, []
    user, context = alert_lines(event, alerts)
    if user:
        data["systemMessage"] = "\n".join(([str(data["systemMessage"])] if data.get("systemMessage") else []) + user)
    if scoped:
        if specific is None:
            specific = data["hookSpecificOutput"] = {"hookEventName": APP_EVENTS.get(app, {}).get(event, event)}
        existing = [str(specific["additionalContext"])] if specific.get("additionalContext") else []
        specific["additionalContext"] = "\n\n".join(([scoped] + existing) if scoped_first else (existing + [scoped]))
    if context and (event not in ("stop", "subagent_stop") or app == "claude"):
        if specific is None:
            specific = data["hookSpecificOutput"] = {"hookEventName": APP_EVENTS.get(app, {}).get(event, event)}
        specific["additionalContext"] = "\n\n".join(([str(specific["additionalContext"])] if specific.get("additionalContext") else []) + context)
    if convert_ask:
        specific["permissionDecision"] = "deny"
        reason = str(specific.get("permissionDecisionReason") or "")
        note = "Ask the user before running this; the app does not support confirmation prompts from hooks." if ask_is_deny else "Ask the user before running this."
        specific["permissionDecisionReason"] = (reason + "\n" if reason else "") + note
    return 0, json.dumps(data).encode("utf-8"), stderr, alerts


def context_length(results: list) -> int:
    """The length, in UTF-16 code units, of the context the hooks that ran add, which counts against the app's limit."""
    total = 0
    for result in results:
        if failed(result):
            continue
        data = parse_json(result["stdout"])
        if result["hook"].get("protocol") == "kit":
            text = (data or {}).get("agent_context") or ""
        elif data is None:
            text = result["stdout"].decode("utf-8", "replace")
        else:
            specific = data.get("hookSpecificOutput") if isinstance(data.get("hookSpecificOutput"), dict) else {}
            text = specific.get("additionalContext") or ""
        total += len(str(text).encode("utf-16-le", "surrogatepass")) // 2
    return total


def without_transcripts(payload: dict) -> dict:
    """Cursor or Antigravity input without its transcripts, which a hook expecting Claude Code's format would misread."""
    return {key: value for key, value in payload.items() if key not in ("transcript_path", "agent_transcript_path", "transcriptPath")}


def cursor_fallback(event: str, combined: Combined) -> bytes:
    """The hooks' decision in Cursor's fields, for when the full translation of the answer fails."""
    reason = "\n".join(r for r in combined.reasons if isinstance(r, str) and r) or "A hook refused this."
    answer = {}
    if event == "pre_tool_use" and combined.updated_input is not None and combined.decision not in ("deny", "ask"):
        # A hook changed the input, and the change could not be passed on; running the original would ignore the hook.
        reason = "A hook changed this tool call, and agent-kit-sync could not pass the change to Cursor, so the call was refused. Try it again."
        answer = {"permission": "deny", "agent_message": reason, "user_message": reason}
    elif event == "pre_tool_use" and combined.decision in ("deny", "ask"):
        answer = {"permission": "deny", "agent_message": reason, "user_message": reason}
    elif event == "user_prompt" and combined.decision in ("deny", "continue"):
        answer = {"continue": False, "user_message": reason}
    elif event in ("stop", "subagent_stop") and combined.decision in ("deny", "continue"):
        answer = {"followup_message": reason}
    return json.dumps(answer).encode("utf-8")


def main(layout_root, launcher, app: str, event: str) -> int:
    if app == "kiro":
        # Kiro shows nothing for a dispatcher that crashed, so it is logged. At a stop, Kiro starts
        # another turn when a hook exits with 1, so a crash there exits 0 to avoid a loop.
        try:
            return _run(layout_root, launcher, app, event)
        except Exception as error:  # noqa: BLE001
            from . import kiro
            message = f"the {event} dispatch failed: {error}"
            sys.stderr.write(f"agent-kit-sync: {message}\n")
            kiro.log(str(layout_root), [message])
            return 0 if event in ("stop", "subagent_stop") else 1
    return _run(layout_root, launcher, app, event)


def _run(layout_root, launcher, app: str, event: str) -> int:
    layout_root = str(layout_root)
    raw = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
    try:
        payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    state = os.path.join(layout_root, "state")
    calling = caller(app, payload)
    raw_payload = payload
    run_user_prompt = True
    translation_ok = True
    if calling == "cursor":
        # Cursor sends its own input; every hook gets the input Claude Code would have sent. Each step
        # falls back instead of failing, because a dispatcher that crashes runs no hook at all.
        from . import cursor
        try:
            payload = cursor.to_claude(event, payload)
        except Exception:
            translation_ok = False
            # Keep at least Claude Code's event and tool names, which hooks check first.
            payload = dict(without_transcripts(payload), hook_event_name=APP_EVENTS["claude"].get(event, payload.get("hook_event_name")))
            name = payload.get("tool_name")
            if isinstance(name, str):
                payload["tool_name"] = cursor.TOOL_NAMES.get(name, name)
        if event == "session_start":
            try:
                cursor.remove_old(state)
            except Exception:
                pass
    elif calling == "antigravity":
        # Antigravity sends its own camelCase input; every hook gets the input Claude Code would have sent.
        from . import antigravity
        if event == "user_prompt":
            try:
                run_user_prompt = antigravity.should_run_user_prompt(raw_payload, state, record=False)
            except Exception:
                run_user_prompt = True
        try:
            payload = antigravity.to_claude(event, raw_payload)
        except Exception:
            translation_ok = False
            payload = dict(without_transcripts(raw_payload), hook_event_name=APP_EVENTS["claude"].get(event, raw_payload.get("hook_event_name")))
            name = antigravity.raw_tool_name(raw_payload)
            if name:
                payload["tool_name"] = antigravity.TOOL_NAMES.get(name, name)
        if event == "session_start":
            try:
                antigravity.remove_old(state)
            except Exception:
                pass
    elif calling == "kiro":
        from . import kiro
        try:
            payload = kiro.to_claude(event, raw_payload, state)
        except Exception:
            translation_ok = False
            payload = dict(raw_payload)
        if event == "session_start":
            kiro.remove_old(state)
        elif event == "user_prompt":
            kiro.note_prompt(state, raw_payload)
    try:
        with open(os.path.join(state, "index.json"), encoding="utf-8") as handle:
            index = json.load(handle)
    except (OSError, ValueError):
        index = {}
    hooks = [h for h in index.get("hooks", []) if event in h.get("events", [])]
    hooks = [h for h in hooks if not h.get("apps") or calling in h["apps"] or (calling == "cursor" and "claude" in h["apps"])]
    if calling == "antigravity":
        if event == "user_prompt" and not run_user_prompt:
            hooks = []
        elif event == "stop" and not antigravity.allow_stop_hooks(raw_payload):
            hooks = []
    elif calling == "kiro" and event == "stop" and not kiro.allow_stop_hooks(state, raw_payload):
        hooks = []
    if event in ("pre_tool_use", "post_tool_use") and hooks:
        kind = _resolved_tool_kind(app, calling, str(payload.get("tool_name", "")))
        hooks = [h for h in hooks if not h.get("tools") or kind in h["tools"]]
        if event == "pre_tool_use":
            excluded_kind = _exclusion_kind(app, calling, raw_payload, payload, translation_ok)
            if excluded_kind is not None:
                hooks = [h for h in hooks if not isinstance(h.get("exclude_tools"), list)
                         or excluded_kind not in h["exclude_tools"]]
    if hooks and any(h.get("project") for h in hooks):
        # Hooks meant for named repositories run only for a session in one of them. A failure to check costs only those.
        try:
            from . import hook_scope
            hooks = hook_scope.applicable(hooks, layout_root, calling, raw_payload, payload)
        except Exception as error:
            hooks = [h for h in hooks if not h.get("project") or h.get("on_failure") == "closed"]
            print(f"agent-kit-sync: could not check project hooks: {error}", file=sys.stderr)
    hooks.sort(key=lambda h: (h.get("order", 0), h.get("name", "")))
    if calling == "cursor":
        if hooks:
            try:
                payload = cursor.with_transcripts(payload, state)
            except Exception:
                payload = without_transcripts(payload)
        raw = json.dumps(payload).encode("utf-8")
    elif calling == "antigravity":
        if hooks:
            try:
                payload = antigravity.with_transcripts(payload, state, event)
            except Exception:
                payload = without_transcripts(payload)
        raw = json.dumps(payload).encode("utf-8")
    elif calling == "kiro":
        raw = json.dumps(payload).encode("utf-8")
    selection = None
    if event in ("session_start", "subagent_start") and any(isinstance(e, dict) and e.get("scoped") for e in index.get("copies", {}).values()):
        # The sections meant for the repositories this session opened. A failure here costs only their text, and `doctor` reports it.
        try:
            from . import startup_sections
        except Exception as error:
            startup_sections = None
            print(f"agent-kit-sync: could not load startup sections: {error}", file=sys.stderr)
        if startup_sections is not None:
            try:
                selection = startup_sections.selection_for(layout_root, index, app, calling, event, raw_payload, payload)
            except Exception as error:
                startup_sections.record_failure(state, error)
    results = []
    if hooks:
        env = dict(os.environ)
        env["AGENT_KIT_SYNC_APP"] = calling
        results = [run_one(h, app, event, raw, payload, env) for h in hooks]
    # Alerts: one line to the user and one to the agent, at most once per eligible session.
    session = str(payload.get("session_id") or "")
    fresh = []
    # Cursor shows nothing on stop; Antigravity surfaces messages via injectSteps on session_start and user_prompt.
    deliver_alerts = event in ("session_start", "user_prompt", "pre_tool_use", "post_tool_use", "stop") and not (calling == "cursor" and event == "stop")
    if calling == "antigravity":
        deliver_alerts = (event == "session_start") or (event == "user_prompt" and run_user_prompt)
    elif calling == "kiro":
        deliver_alerts = event in ("session_start", "user_prompt")   # The events whose output reaches the session.
    if session and deliver_alerts:
        fresh = unseen_alerts(state, session)
        if fresh:
            from . import alert_scope
            fresh = alert_scope.filter_for_session(fresh, layout_root, index, event, calling, raw_payload, payload, os.environ)
    cursor_ask_is_deny = calling == "cursor" or (app == "claude" and os.path.isdir(os.path.join(os.path.expanduser("~"), ".cursor")))
    scoped = ""
    scoped_first = False
    if selection is not None and selection.sections:
        # The app cuts the whole added context, so the text takes only what the hooks' own context leaves.
        try:
            hook_length = context_length(results)
            # Account for separators between hook contexts and the scoped text.
            limit, margin = startup_sections.INLINE_LIMIT, startup_sections.MARGIN
            if calling == "kiro":
                from .kiro import CONTEXT_LIMIT as limit, CONTEXT_MARGIN as margin
            budget = limit - margin - hook_length - 2 * len(results)
            if calling == "kiro":
                budget -= sum(len(line) + 2 for line in alert_lines(event, fresh)[0])   # They go ahead of this text.
            scoped = startup_sections.render(selection, budget)
            scoped_length = len(scoped.encode("utf-16-le", "surrogatepass")) // 2
            scoped_first = bool(scoped) and scoped_length > budget
        except Exception as error:
            startup_sections.record_failure(state, error)
    # Cursor and Antigravity get every answer through emit(), so stdout() reads one shape, not exit code 2 or plain text.
    passed = None if calling in ("cursor", "antigravity", "kiro") else pass_through(app, event, results, fresh, cursor_ask_is_deny, scoped, scoped_first)
    if passed is None:
        combined = combine(app, event, results, bool(scoped))
        user, context = alert_lines(event, fresh)
        combined.user = user + combined.user if calling == "kiro" else combined.user + user
        scoped_context = [scoped] if scoped else []
        combined.context = (scoped_context + combined.context if scoped_first else combined.context + scoped_context) + context
        delivered = fresh
    # Start a background sync when this event calls for one.
    want_sync = event == "session_start"
    if event == "post_tool_use":
        tool_name = str(payload.get("tool_name", ""))
        if tool_name in WRITE_TOOLS.get(app, []) or (calling == "antigravity" and tool_name in WRITE_TOOLS["claude"]) or (calling == "kiro" and raw_payload.get("tool_name") in WRITE_TOOLS["kiro"]):
            try:
                want_sync = _sync_write_relevant(layout_root, index, calling, raw_payload, payload, translation_ok)
            except (OSError, ValueError, TypeError):
                want_sync = True  # An unclassifiable write still needs sync.
    if event == "stop" and copies_changed(index):
        want_sync = True
    if want_sync and not os.environ.get("AGENT_KIT_SYNC_NO_BACKGROUND") and os.environ.get("AGENT_KIT_SYNC_TEST") != "1":
        try:
            detach([sys.executable, "-I", "-S", str(launcher), "sync", "--background", "--quiet-wait" if event == "post_tool_use" else "--now"], layout_root)
        except OSError as error:
            sys.stderr.write(f"agent-kit-sync could not start its background worker: {error}\n")
    if calling == "kiro":
        code, out, err = kiro.answer(event, combined, raw_payload, state)
        if not kiro.carries_lines(event, combined):
            delivered = []   # Alerts wait for an answer that carries them.
            dropped = combined.user[len(user):]
            if dropped:
                kiro.log(layout_root, [f"{event}: {line}" for line in dropped])
    elif passed is None:
        code, out = emit(app, event, combined, payload, cursor_ask_is_deny)
        # A lone native hook that succeeded keeps its own error text even when its answer is combined.
        lone = results[0] if len(results) == 1 else None
        err = lone["stderr"] if lone and lone["hook"].get("protocol", "native") == "native" and not failed(lone) else b""
    else:
        code, out, err, delivered = passed
    carries_text = bool(scoped) and code != 2
    if calling == "cursor":
        try:
            out = cursor.stdout(event, out, state, session, payload)
        except Exception as error:
            out = cursor_fallback(event, combined)
            delivered = []  # The fallback answer carries no alerts; show them at a later event.
            if carries_text:
                startup_sections.record_failure(state, error)   # The fallback answer carries no text either.
                carries_text = False
    elif calling == "antigravity":
        try:
            out = antigravity.stdout(event, out, raw_payload, payload)
        except Exception as error:
            out = antigravity.fallback(event, combined, raw_payload)
            delivered = []
            if carries_text:
                startup_sections.record_failure(state, error)
                carries_text = False
        if event == "user_prompt" and run_user_prompt and combined.decision not in ("deny", "continue"):
            try:
                antigravity.record_user_prompt(raw_payload, state)
            except Exception:
                pass
    if carries_text:
        startup_sections.clear_failure(state)   # Only an answer that carries the text shows that choosing it works again.
    if session:
        mark_shown(state, session, delivered)
    if err:
        sys.stderr.buffer.write(err)
    if out:
        sys.stdout.buffer.write(out)
    return code
