"""Cross-app MCP server synchronization and runtime secret injection (`run-mcp`)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

from . import processes, settings, toml
from .fsutil import atomic_write, inside_without_links, read_or_none
from .model import Machine
from .paths import Layout, os_name

MCP_APPS = ("antigravity", "t3", "claude", "codex", "cursor", "kiro")
MANAGED_HEADER_FIELDS = ("command", "args", "url", "http_headers")


@dataclass
class McpSpec:
    name: str
    item_key: str
    module: str
    transport: str          # "stdio" or "http"
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    secret_env: Dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    apps: List[str] = field(default_factory=lambda: list(MCP_APPS))
    code: bool = True
    local: bool = False


def t3_home() -> Path:
    override = os.environ.get("T3CODE_HOME")
    return Path(override) if override else Path.home() / ".t3"


def t3_settings_path() -> Path:
    return t3_home() / "userdata" / "settings.json"


def claude_mcp_path(app_home: Path) -> Path:
    # Claude Code stores user-level mcpServers in ~/.claude.json (sibling of ~/.claude)
    # unless CLAUDE_CONFIG_DIR moves the home elsewhere.
    if app_home.name == ".claude":
        return app_home.parent / ".claude.json"
    return app_home / ".claude.json"


def antigravity_mcp_path(app_home: Path) -> Path:
    return app_home / "config" / "mcp_config.json"


def cursor_mcp_path(app_home: Path) -> Path:
    return app_home / "mcp.json"


def kiro_mcp_path(app_home: Path) -> Path:
    return app_home / "settings" / "mcp.json"


def codex_mcp_path(app_home: Path) -> Path:
    return app_home / "config.toml"


def active_mcp_targets(machine: Machine) -> Dict[str, Path]:
    """Return `{app: config_path}` for every MCP-capable app active on this machine."""
    targets: Dict[str, Path] = {}
    if "antigravity" in machine.apps:
        targets["antigravity"] = antigravity_mcp_path(machine.app_homes["antigravity"])
    if "claude" in machine.apps:
        targets["claude"] = claude_mcp_path(machine.app_homes["claude"])
    if "cursor" in machine.apps:
        targets["cursor"] = cursor_mcp_path(machine.app_homes["cursor"])
    if "codex" in machine.apps:
        targets["codex"] = codex_mcp_path(machine.app_homes["codex"])
    if "kiro" in machine.apps:
        targets["kiro"] = kiro_mcp_path(machine.app_homes["kiro"])
    t3_settings = t3_settings_path()
    if t3_settings.is_file():
        targets["t3"] = t3_settings
    return targets


# ---------------------------------------------------------------- runtime secret loading & launcher


def parse_secret_ref(ref: str) -> Optional[Tuple[str, str]]:
    """Split `"global.env:KEY"` into `("global.env", "KEY")`, validating the relative path."""
    if not isinstance(ref, str) or ":" not in ref:
        return None
    rel, _, key = ref.partition(":")
    if not rel or not key or any(ch.isspace() for ch in key):
        return None
    if rel.startswith(("/", "\\", "~")) or "\\" in rel or ".." in rel.split("/"):
        return None
    return rel, key


def _unquote_dotenv_value(raw: str) -> str:
    trimmed = raw.strip()
    if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] and trimmed[0] in ('"', "'"):
        quote = trimmed[0]
        inner = trimmed[1:-1]
        if quote == "'":
            return inner
        return (
            inner.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    # Strip trailing inline comment separated by whitespace.
    for idx, ch in enumerate(trimmed):
        if ch == "#" and idx > 0 and trimmed[idx - 1].isspace():
            return trimmed[:idx].rstrip()
    return trimmed


def read_dotenv_map(data: bytes) -> Dict[str, str]:
    text = data.decode("utf-8")
    values: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        eq = stripped.find("=")
        if eq <= 0:
            continue
        key = stripped[:eq].strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        values[key] = _unquote_dotenv_value(stripped[eq + 1 :])
    return values


def _resolve_secret_env(layout: Layout, secret_env: Dict[str, str]) -> Tuple[Dict[str, str], Optional[str]]:
    base = layout.local / "secrets"
    parsed_files: Dict[str, Dict[str, str]] = {}
    resolved: Dict[str, str] = {}
    for env_var, ref in secret_env.items():
        pair = parse_secret_ref(ref)
        if pair is None:
            return {}, f"Invalid secret_env reference for {env_var}: {ref!r}"
        rel, source_key = pair
        if rel not in parsed_files:
            secret_path = base.joinpath(*PurePosixPath(rel).parts)
            if not inside_without_links(base, secret_path):
                return {}, f"Refusing secret file {rel} because a symbolic link sits on its path."
            raw = read_or_none(secret_path)
            if raw is None:
                return {}, f"Missing secret file {secret_path}. Unlock the vault and run `agent-kit-sync sync`."
            try:
                parsed_files[rel] = read_dotenv_map(raw)
            except UnicodeDecodeError:
                return {}, f"Secret file {secret_path} is not valid UTF-8."
        if source_key not in parsed_files[rel]:
            return {}, f"Key {source_key} was not found in {base / rel}."
        resolved[env_var] = parsed_files[rel][source_key]
    return resolved, None


def manifest_path(layout: Layout) -> Path:
    return layout.state / "mcp-servers.json"


def _std_stream(stream):
    """Return `stream` when it backs an OS file descriptor, else None."""
    try:
        stream.fileno()
        return stream
    except (AttributeError, OSError, ValueError):
        return None


def run_mcp(layout: Layout, server_key: str) -> int:
    """Launch a managed stdio MCP server with its `secret_env` resolved at spawn time."""
    raw = read_or_none(manifest_path(layout))
    if raw is None:
        sys.stderr.write("agent-kit-sync has no MCP server manifest on this machine. Run `agent-kit-sync sync`.\n")
        return 2
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        sys.stderr.write(f"agent-kit-sync could not read MCP server manifest: {error}\n")
        return 2
    spec = (manifest.get("servers") or {}).get(server_key)
    if not isinstance(spec, dict) or spec.get("transport") != "stdio":
        sys.stderr.write(f"agent-kit-sync has no stdio MCP server {server_key!r} on this machine.\n")
        return 2
    secrets_map, err = _resolve_secret_env(layout, dict(spec.get("secret_env") or {}))
    if err is not None:
        sys.stderr.write(f"agent-kit-sync run-mcp {server_key}: {err}\n")
        return 2
    command = str(spec.get("command") or "")
    resolved = command if (os.path.isabs(command) or "/" in command or "\\" in command) else shutil.which(command)
    if not resolved:
        sys.stderr.write(f"agent-kit-sync run-mcp {server_key}: command {command!r} was not found on PATH.\n")
        return 2
    child_env = dict(os.environ)
    for k, v in dict(spec.get("env") or {}).items():
        child_env[str(k)] = str(v)
    for k, v in secrets_map.items():
        child_env[str(k)] = str(v)
    args = [str(a) for a in (spec.get("args") or [])]
    try:
        proc = processes.popen(
            [resolved, *args],
            env=child_env,
            stdin=_std_stream(sys.stdin),
            stdout=_std_stream(sys.stdout),
            stderr=_std_stream(sys.stderr),
        )
    except OSError as error:
        sys.stderr.write(f"agent-kit-sync run-mcp {server_key}: could not start {resolved!r}: {error}\n")
        return 2

    def _forward(_signum, _frame):
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _forward)
            except (ValueError, OSError):
                pass
    try:
        return proc.wait()
    except KeyboardInterrupt:
        _forward(None, None)
        return proc.wait()


# ---------------------------------------------------------------- config file editors


def _load_json_dict(path: Path) -> Optional[dict]:
    raw = read_or_none(path)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _dump_json_dict(data: dict, original: Optional[bytes]) -> bytes:
    indent = 2
    trailing = "\n"
    if original is not None:
        text = original.decode("utf-8", "replace")
        indent = settings.json_indent(text)
        trailing = "\n" if text.endswith("\n") or not text else ""
    return (json.dumps(data, indent=indent, ensure_ascii=False) + trailing).encode("utf-8")


def _launcher_stdio_entry(layout: Layout, machine: Machine, spec: McpSpec) -> Tuple[str, List[str]]:
    python = machine.python or sys.executable
    return python, ["-I", "-S", str(layout.launcher), "run-mcp", spec.item_key]


def _json_server_payload(app: str, layout: Layout, machine: Machine, spec: McpSpec) -> dict:
    if spec.transport == "stdio":
        cmd, args = _launcher_stdio_entry(layout, machine, spec)
        if app == "t3":
            return {"enabled": True, "transport": {"type": "stdio", "command": cmd, "args": args, "env": []}}
        return {"command": cmd, "args": args, "env": {}}
    # http
    if app == "t3":
        headers = [{"key": str(k), "value": str(v)} for k, v in sorted(spec.headers.items())]
        return {"enabled": True, "transport": {"type": "http", "url": spec.url, "headers": headers}}
    entry: dict = {"url": spec.url}
    if app == "claude":
        entry["type"] = "http"
    if spec.headers or app in ("claude", "cursor"):
        entry["headers"] = {str(k): str(v) for k, v in sorted(spec.headers.items())}
    return entry


def _update_json_mcp_file(path: Path, app: str, desired: Dict[str, dict], remove_names: List[str]) -> Optional[str]:
    original = read_or_none(path)
    if original is None and not desired:
        return None
    data = _load_json_dict(path)
    if data is None:
        return f"{path} is not a JSON object, so agent-kit-sync left its MCP servers unchanged"
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    if not isinstance(servers, dict):
        return f"{path}: mcpServers is not a JSON object"
    changed = False
    for name in remove_names:
        if name in servers:
            del servers[name]
            changed = True
    for name, payload in desired.items():
        if servers.get(name) != payload:
            servers[name] = payload
            changed = True
    if not changed:
        return None
    atomic_write(path, _dump_json_dict(data, original))
    return None


def _remove_empty_toml_table(text: str, table_parts: List[str]) -> str:
    lines = text.splitlines(keepends=True)
    out: List[str] = []
    idx = 0
    while idx < len(lines):
        match = settings.HEADER.match(lines[idx])
        if match and not lines[idx].lstrip().startswith("[[") and settings._header_parts(match.group(1)) == table_parts:
            j = idx + 1
            while j < len(lines) and not settings.HEADER.match(lines[j]):
                if lines[j].strip() and not lines[j].lstrip().startswith("#"):
                    break
                j += 1
            else:
                # Only blank/comment lines before the next header or EOF: drop this empty header.
                idx = j
                continue
        out.append(lines[idx])
        idx += 1
    return "".join(out)


def _update_codex_toml(path: Path, layout: Layout, machine: Machine, desired: Dict[str, McpSpec], remove_names: List[str]) -> Optional[str]:
    original = read_or_none(path)
    if original is None and not desired:
        return None
    text = original.decode("utf-8", "replace") if original is not None else ""
    try:
        parsed = settings.toml_load(text) if text.strip() else {}
    except settings.SettingsError as error:
        return f"{path}: {error}"
    updated = text
    try:
        for name in remove_names:
            existing = ((parsed.get("mcp_servers") or {}).get(name) or {}) if isinstance(parsed.get("mcp_servers"), dict) else {}
            if not isinstance(existing, dict):
                continue
            for key in list(existing.keys()):
                if key in MANAGED_HEADER_FIELDS or key == "enabled":
                    if key == "http_headers" and isinstance(existing.get("http_headers"), dict):
                        for hk in list(existing["http_headers"].keys()):
                            updated = settings.toml_set(updated, ["mcp_servers", name, "http_headers", hk], settings.MISSING)
                        updated = _remove_empty_toml_table(updated, ["mcp_servers", name, "http_headers"])
                    else:
                        updated = settings.toml_set(updated, ["mcp_servers", name, key], settings.MISSING)
            updated = _remove_empty_toml_table(updated, ["mcp_servers", name])
        for name, spec in desired.items():
            existing = ((parsed.get("mcp_servers") or {}).get(name) or {}) if isinstance(parsed.get("mcp_servers"), dict) else {}
            if spec.transport == "stdio":
                cmd, args = _launcher_stdio_entry(layout, machine, spec)
                updated = settings.toml_set(updated, ["mcp_servers", name, "url"], settings.MISSING)
                if isinstance(existing, dict) and isinstance(existing.get("http_headers"), dict):
                    for hk in list(existing["http_headers"].keys()):
                        updated = settings.toml_set(updated, ["mcp_servers", name, "http_headers", hk], settings.MISSING)
                    updated = _remove_empty_toml_table(updated, ["mcp_servers", name, "http_headers"])
                updated = settings.toml_set(updated, ["mcp_servers", name, "command"], cmd)
                updated = settings.toml_set(updated, ["mcp_servers", name, "args"], args)
            else:
                updated = settings.toml_set(updated, ["mcp_servers", name, "command"], settings.MISSING)
                updated = settings.toml_set(updated, ["mcp_servers", name, "args"], settings.MISSING)
                updated = settings.toml_set(updated, ["mcp_servers", name, "url"], spec.url)
                old_headers = existing.get("http_headers") if isinstance(existing, dict) and isinstance(existing.get("http_headers"), dict) else {}
                for old_hk in list(old_headers.keys()):
                    if old_hk not in spec.headers:
                        updated = settings.toml_set(updated, ["mcp_servers", name, "http_headers", old_hk], settings.MISSING)
                for hk, hv in sorted(spec.headers.items()):
                    updated = settings.toml_set(updated, ["mcp_servers", name, "http_headers", hk], str(hv))
                if not spec.headers:
                    updated = _remove_empty_toml_table(updated, ["mcp_servers", name, "http_headers"])
    except settings.SettingsError as error:
        return f"{path}: {error}"
    if updated == text:
        return None
    atomic_write(path, updated.encode("utf-8"))
    return None


def sync_mcp_servers(layout: Layout, machine: Machine, specs: List[McpSpec], index, alerts, *, removing: bool = False, kept_modules=()) -> List[str]:
    """Write managed MCP server specs to each active app and clean up retired entries."""
    errors: List[str] = []
    kept = set(kept_modules)
    targets = active_mcp_targets(machine)
    manifest_servers: Dict[str, dict] = {}
    if not removing:
        old_manifest = {}
        if kept:
            raw_old = read_or_none(manifest_path(layout))
            if raw_old is not None:
                try:
                    old_manifest = dict((json.loads(raw_old.decode("utf-8")) or {}).get("servers") or {})
                except (ValueError, UnicodeDecodeError):
                    old_manifest = {}
        for item_key, entry in old_manifest.items():
            if item_key.split("/", 1)[0] in kept:
                manifest_servers[item_key] = entry
        for spec in specs:
            if spec.transport == "stdio":
                manifest_servers[spec.item_key] = {
                    "name": spec.name,
                    "transport": "stdio",
                    "command": spec.command,
                    "args": list(spec.args),
                    "env": dict(spec.env),
                    "secret_env": dict(spec.secret_env),
                }
    manifest_bytes = (json.dumps({"version": 1, "servers": manifest_servers}, indent=1, sort_keys=True) + "\n").encode("utf-8")
    if manifest_servers:
        atomic_write(manifest_path(layout), manifest_bytes)
    elif manifest_path(layout).exists():
        manifest_path(layout).unlink(missing_ok=True)

    desired_by_app: Dict[str, Dict[str, McpSpec]] = {app: {} for app in targets}
    if not removing:
        for spec in specs:
            for app in spec.apps:
                if app in desired_by_app:
                    desired_by_app[app][spec.name] = spec

    new_index: Dict[str, dict] = {}
    for app, path in targets.items():
        wanted = desired_by_app.get(app, {})
        kept_entries = {
            entry["name"]: entry
            for entry in index.mcp.values()
            if entry.get("app") == app and entry.get("item_key", "").split("/", 1)[0] in kept and entry.get("name") not in wanted
        }
        prev_names = [
            entry["name"]
            for entry in index.mcp.values()
            if entry.get("app") == app and entry.get("name") not in wanted and entry.get("name") not in kept_entries
        ]
        # Also detect legacy key removal when uninstalling all managed servers.
        if app == "codex":
            err = _update_codex_toml(path, layout, machine, wanted, prev_names)
        else:
            payloads = {name: _json_server_payload(app, layout, machine, spec) for name, spec in wanted.items()}
            err = _update_json_mcp_file(path, app, payloads, prev_names)
        if err:
            errors.append(err)
            alerts.raise_(f"mcp:{app}", f"agent-kit-sync could not update MCP servers for {app}: {err}", "agent-kit-sync status")
            for k, entry in index.mcp.items():
                if entry.get("app") == app:
                    new_index[k] = entry
        else:
            alerts.close(f"mcp:{app}")
            for name, spec in wanted.items():
                new_index[f"{app}|{name}"] = {"app": app, "name": name, "item_key": spec.item_key, "path": str(path)}
            for name, entry in kept_entries.items():
                new_index[f"{app}|{name}"] = entry
    # Keep index records for apps no longer active only until cleaned up; drop stale ones when removing.
    if not removing:
        for k, entry in index.mcp.items():
            if entry.get("app") not in targets and k not in new_index:
                new_index[k] = entry
    index.mcp = new_index
    return errors
