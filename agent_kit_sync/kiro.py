"""Kiro's hooks: the file agent-kit-sync registers, and translation of what Kiro sends and reads.

Kiro CLI V3 loads every `*.json` file in ~/.kiro/hooks; agent-kit-sync owns one of them,
agent-kit-sync.json, version v1, with one dispatcher command for each event. The V2 and V1
engines do not read these files. See https://kiro.dev/docs/hooks.md and
https://kiro.dev/docs/hooks/types.md.

Kiro's payload already uses Claude Code's event names, so translation is mostly of tool
names. Its answers differ in three ways this module handles:

- Context at SessionStart and UserPromptSubmit is plain standard output.
- Blocks are written as JSON with exit code 0. Exit code 2 does nothing at Stop, exit code 1
  there starts another turn, and a shell between Kiro and the dispatcher can change an exit code.
- Stop input has no stop_hook_active, so agent-kit-sync keeps its own count per session.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Dict, List, Optional

HOOKS_FILE = "agent-kit-sync.json"
LOG_FILE = "kiro-hooks.log"
LOG_LIMIT = 200_000
NAME_PREFIX = "agent-kit-sync-"
# Kiro saves hook output over 3,000 characters to a file and gives the agent only the first part.
CONTEXT_LIMIT = 3000
CONTEXT_MARGIN = 200
# Stop hooks are not run again after they have asked for another turn this many times with no new prompt.
# Kiro CLI 3.8.1 runs Stop once for each prompt, so there the count never passes one; the limit guards an
# engine that runs Stop again on the continued turn.
STOP_LIMIT = 5
VERSION_SECONDS = 120   # The limit on `kiro-cli --version`; only a stalled one reaches it.
# Claude Code's name for each Kiro tool ID. A tool not listed keeps Kiro's name.
TOOL_NAMES = {
    "execute_bash": "Bash", "execute_pwsh": "PowerShell", "read_file": "Read", "fs_write": "Write",
    "str_replace": "Edit", "fs_append": "Edit", "grep_search": "Grep", "file_search": "Glob",
    "web_fetch": "WebFetch", "remote_web_search": "WebSearch", "invoke_sub_agent": "Agent",
    "control_bash_process": "Bash", "control_pwsh_process": "PowerShell",
}
# For each tool, Kiro's argument name and the names Claude Code gives the same value. Kiro CLI 3.8.1's
# names; hooks receive both, so a guard that reads `file_path` or `content` sees a Kiro call.
ARGUMENTS = {
    "read_file": {"path": ("file_path",)},
    "fs_write": {"path": ("file_path",), "text": ("content",)},
    "fs_append": {"path": ("file_path",), "text": ("content", "new_string")},
    "str_replace": {"path": ("file_path",), "oldStr": ("old_string",), "newStr": ("new_string",)},
    "delete_file": {"targetFile": ("file_path",)},
    "semantic_rename": {"path": ("file_path",)},
    "smart_relocate": {"destinationPath": ("file_path",)},
}
# The oldest Kiro CLI that reads ~/.agents/skills, where Codex's skills are.
SHARED_SKILLS_VERSION = (3, 7, 1)
# The oldest CLI that does each thing agent-kit-sync's hooks ask for.
VERSION_LIMITS = (
    ((3, 4, 0), "a hook cannot block or change a tool call"),
    ((3, 7, 0), "a hook cannot reject a prompt"),
    ((3, 10, 3), "a PostToolUse hook's findings do not reach the agent"),
)


def hooks_path(home: Path) -> Path:
    return home / "hooks" / HOOKS_FILE


# ---------------------------------------------------------------- the hook command


_PLAIN = re.compile(r"^[\w./:~+\-]+$")


def _short_path(path: str) -> str:
    """Windows' short 8.3 form of an existing path, which holds no space, or the path itself."""
    try:
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer))
    except (AttributeError, OSError):
        return path
    return buffer.value if 0 < length < len(buffer) else path


def shell_command(parts: List[str], windows: bool) -> Optional[str]:
    """The dispatcher's command for Kiro, before `fail_open` wraps it, or None when it cannot be written safely.

    On Windows each part must need no quoting, so it reads the same however the shell around it is
    written: forward slashes, and the short form of a path that holds a space. Elsewhere each part is
    quoted for sh. Kiro's documentation does not say which shell runs a hook; see `fail_open` for what
    the CLI does. No live Kiro session has run either form.
    """
    if not windows:
        return " ".join(shlex.quote(part) for part in parts)
    plain = []
    for part in parts:
        part = part.replace("\\", "/")
        if not _PLAIN.match(part):
            part = _short_path(part).replace("\\", "/")
        if not _PLAIN.match(part):
            return None
        plain.append(part)
    return " ".join(plain)


def fail_open(command: str, launcher: Path, event: str, windows: bool) -> str:
    """`command` for an event that no hook fails closed on, so a removed or broken kit blocks nothing.

    The Kiro editor blocks a tool call or prompt on any exit code but 0, and Python exits 2 for a missing
    launcher, which Kiro CLI blocks on too. The dispatcher answers with exit code 0, so any other code is a
    failure to run it. A compaction is the exception: a hook cancels it with exit code 2, so that code alone
    is kept, and only while the launcher is there. Which shell Kiro starts a hook in is not verified in a
    live session; these forms assume cmd on Windows and sh elsewhere, and `cmd /d /c` also gives the same
    result from PowerShell.
    """
    if not windows:
        if event != "pre_compact":
            return f"{command} || exit 0"
        return f"{command}; code=$?; test $code = 2 && test -f {shlex.quote(str(launcher))} && exit 2; exit 0"
    if event != "pre_compact":
        return f'cmd /d /c "{command} || exit 0"'
    path = command.split(" ")[3]   # Python, -I, -S, then the launcher, none of which holds a space.
    return f'cmd /d /c "{command} & if errorlevel 3 (exit 0) else if errorlevel 2 (if exist {path} (exit 2) else (exit 0)) else exit 0"'


def _ours(hook, launcher: Path) -> bool:
    from .register import ours
    if not isinstance(hook, dict) or not str(hook.get("name", "")).startswith(NAME_PREFIX):
        return False
    action = hook.get("action")
    command = str(action.get("command", "")) if isinstance(action, dict) else ""
    if ours(command, launcher):
        return True
    short = _short_path(str(launcher))
    return short != str(launcher) and ours(command, Path(short))


def registered(data: dict, launcher: Path) -> List[str]:
    """The triggers agent-kit-sync has an enabled entry for."""
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return [str(hook.get("trigger")) for hook in (hooks if isinstance(hooks, list) else [])
            if _ours(hook, launcher) and hook.get("enabled", True) is not False]


def entries(commands: Dict[str, dict]) -> List[dict]:
    """The hook definitions for {event: {trigger, matcher, command, timeout}}."""
    found = []
    for event, spec in commands.items():
        hook = {"name": NAME_PREFIX + event.replace("_", "-"), "trigger": spec["trigger"]}
        if spec["matcher"] not in (None, "", "*"):
            hook["matcher"] = spec["matcher"]
        hook["action"] = {"type": "command", "command": spec["command"]}
        hook["timeout"] = spec["timeout"]
        found.append(hook)
    return found


def update_hooks_file(path: Path, launcher: Path, desired: List[dict]) -> bool:
    """Make agent-kit-sync's entries in its hooks file match `desired`. Returns True if it changed.

    Entries someone else added to the file are kept. The file is removed when nothing is left in it.
    """
    from .fsutil import ChangedUnderneath, atomic_write, read_or_none, remove_file, sha256
    for _attempt in range(3):
        raw = read_or_none(path)
        try:
            data = json.loads(raw.decode("utf-8")) if raw and raw.strip() else {}
        except ValueError as error:
            raise ValueError(f"{path} is not valid JSON: {error}") from None
        if not isinstance(data, dict) or not isinstance(data.get("hooks", []), list):
            raise ValueError(f"{path} must hold a JSON object with a hooks list")
        if data and data.get("version") != "v1":
            raise ValueError(f"{path} does not have version v1, so agent-kit-sync left it as it is")
        others = [hook for hook in data.get("hooks", []) if not _ours(hook, launcher)]
        hooks = others + desired
        try:
            if not hooks and set(data) <= {"version", "hooks"}:
                if raw is None:
                    return False
                remove_file(path, expect=sha256(raw))
                return True
            updated = dict(data, version="v1", hooks=hooks)
            if updated == data:
                return False
            text = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
            atomic_write(path, text.encode("utf-8"), expect=sha256(raw) if raw is not None else None)
            return True
        except ChangedUnderneath:
            continue
    raise ValueError(f"{path} kept changing while agent-kit-sync updated it")


def version(run=None) -> Optional[tuple]:
    """The installed Kiro CLI's version, or None when it cannot be asked.

    A command that runs past VERSION_SECONDS raises subprocess.TimeoutExpired, so the caller can say so.
    """
    import shutil
    import subprocess
    from . import processes
    program = shutil.which("kiro-cli")
    if not program:
        return None
    try:
        out = (run or processes.run)([program, "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=VERSION_SECONDS).stdout.decode("utf-8", "replace")
    except OSError:
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(part) for part in match.groups()) if match else None


# ---------------------------------------------------------------- input


def _server_names(state: str) -> List[str]:
    try:
        with open(os.path.join(state, "index.json"), encoding="utf-8") as handle:
            managed = json.load(handle).get("mcp", {})
        return [str(entry["name"]) for entry in managed.values() if entry.get("app") == "kiro"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def _mcp_part(name: str) -> str:
    """A server or tool name as Kiro CLI 3.8.1 writes it inside an MCP tool ID."""
    return re.sub(r"[^a-zA-Z0-9_]", "", re.sub(r"[\s-]", "_", name)).lower()


def tool_name(name: str, state: str) -> str:
    """Claude Code's name for a Kiro tool. An MCP tool is mcp_<server>_<tool>, which splits only
    where the server is one agent-kit-sync manages; any other keeps Kiro's name."""
    if name.startswith("mcp_"):
        for server in sorted(_server_names(state), key=len, reverse=True):
            prefix = "mcp_" + _mcp_part(server) + "_"
            if name.startswith(prefix):
                return "mcp__" + server + "__" + name[len(prefix):]
        return name
    return TOOL_NAMES.get(name, name)


def to_claude(event: str, raw: dict, state: str) -> dict:
    """The input Claude Code would send for this event, built from Kiro's.

    A file tool's arguments are given under Kiro's names and under Claude Code's (ARGUMENTS).
    """
    out = dict(raw)
    name = raw.get("tool_name")
    if isinstance(name, str):
        out["tool_name"] = tool_name(name, state)
    tool_input = raw.get("tool_input")
    if name in ARGUMENTS and isinstance(tool_input, dict):
        added = {alias: tool_input[key] for key, aliases in ARGUMENTS[name].items() if key in tool_input
                 for alias in aliases if alias not in tool_input}
        out["tool_input"] = dict(tool_input, **added)
    if event == "subagent_stop" and raw.get("agent_name"):
        out["agent_type"] = raw["agent_name"]
    if event == "stop":
        out["stop_hook_active"] = _stop_state(state, raw).get("turns", 0) > 0
    return out


def _updated_input(updated, raw: dict):
    """A hook's replacement input in Kiro's field names.

    The hook may return the input it was given with either name changed, or only Claude Code's names.
    A change to Kiro's own name wins.
    """
    sent, fields = raw.get("tool_input"), ARGUMENTS.get(raw.get("tool_name"))
    if not fields or not isinstance(updated, dict) or not isinstance(sent, dict):
        return updated
    out = dict(updated)
    for key, aliases in fields.items():
        given = [out.pop(alias) for alias in aliases if alias in out and alias not in sent]
        if key in out and out[key] != sent.get(key):
            continue
        changed = [value for value in given if value != sent.get(key)]
        if changed:
            out[key] = changed[0]
        elif given and key not in out:
            out[key] = given[0]
    return out


# ---------------------------------------------------------------- Stop


def _state_file(state: str, raw: dict) -> str:
    session = re.sub(r"[^A-Za-z0-9_.-]", "_", str(raw.get("session_id") or "none"))[:120]
    return os.path.join(state, "kiro", session + ".json")


def _stop_state(state: str, raw: dict) -> dict:
    try:
        with open(_state_file(state, raw), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def allow_stop_hooks(state: str, raw: dict) -> bool:
    return _stop_state(state, raw).get("turns", 0) < STOP_LIMIT


def note_stop(state: str, raw: dict, reason: Optional[str]) -> bool:
    """Record that a Stop asked for another turn (`reason`), or that the response finished (None).
    Returns False when it could not be recorded."""
    path = _state_file(state, raw)
    try:
        if reason is None:
            if os.path.exists(path):
                os.remove(path)
            return True
        turns = _stop_state(state, raw).get("turns", 0) + 1   # Read before opening, which empties the file.
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"turns": turns, "reason": reason}, handle)
        return True
    except OSError:
        return False


def note_prompt(state: str, raw: dict) -> None:
    """A prompt from the user ends a run of continued turns; the reason Kiro sends back does not."""
    if _stop_state(state, raw).get("reason") != raw.get("prompt"):
        note_stop(state, raw, None)


def remove_old(state: str, days: int = 7) -> None:
    import time
    folder = os.path.join(state, "kiro")
    try:
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if time.time() - os.path.getmtime(path) > days * 86400:
                os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------- answers


def carries_lines(event: str, combined) -> bool:
    """Whether the answer holds the lines meant for the user, such as alerts and a failed hook's name."""
    return event == "session_start" or (event == "user_prompt" and combined.decision not in ("deny", "continue"))


def log(layout_root: str, lines: List[str]) -> None:
    """Keep what Kiro cannot show, such as a failed hook that let a tool call through."""
    import time
    path = os.path.join(layout_root, "logs", LOG_FILE)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > LOG_LIMIT:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def answer(event: str, combined, raw: dict, state: str) -> tuple:
    """(exit code, stdout bytes, stderr bytes) for the hooks' combined answer, as Kiro reads it."""
    decision = combined.decision
    reason = "\n".join(r for r in combined.reasons if isinstance(r, str) and r)
    out: dict = {}
    if event in ("session_start", "user_prompt"):
        if event == "user_prompt" and decision in ("deny", "continue"):
            out = {"decision": "block", "reason": reason or "Blocked by a hook."}
        else:
            # The user's lines come first, because Kiro gives the agent only the start of a long output.
            text = "\n\n".join(list(combined.user) + list(combined.context))
            return 0, text.encode("utf-8"), b""
    elif event == "pre_tool_use":
        specific: dict = {}
        if decision in ("deny", "ask"):
            # Before 3.4.0 no decision is read, and nothing shows that every version from then on
            # honors "ask", so a request to ask becomes a refusal that says to ask.
            if decision == "ask":
                reason = (reason + "\n" if reason else "") + "Ask the user before running this."
            specific = {"permissionDecision": "deny", "permissionDecisionReason": reason or "Blocked by a hook."}
        else:
            if decision == "allow":
                specific["permissionDecision"] = "allow"
            if combined.updated_input is not None:
                specific["updatedInput"] = _updated_input(combined.updated_input, raw)
        if specific:
            out = {"hookSpecificOutput": specific}
    elif event in ("stop", "subagent_stop"):
        if decision in ("deny", "continue"):
            message = reason or "A hook asked the agent to keep working."
            # Without the record the next Stop could not tell it is a continuation, so let this one finish.
            if event == "subagent_stop" or note_stop(state, raw, message):
                out = {"decision": "block", "reason": message}
        elif event == "stop":
            note_stop(state, raw, None)
    elif event == "post_tool_use":
        if decision in ("deny", "continue"):
            out = {"decision": "block", "reason": reason or "Blocked by a hook."}
        if combined.context:
            out["hookSpecificOutput"] = {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(combined.context)}
        if combined.user:
            out["systemMessage"] = "\n".join(combined.user)
    elif event == "pre_compact":
        if decision in ("deny", "continue"):
            return 2, b"", (reason or "A hook canceled the compaction.").encode("utf-8")
        return 0, "\n\n".join(combined.context).encode("utf-8"), b""
    return 0, (json.dumps(out).encode("utf-8") if out else b""), b""
