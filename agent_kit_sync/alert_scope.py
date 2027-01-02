"""Filter in-session alert delivery by session kind and repository scope.

Desktop notifications and `agent-kit-sync status` remain global. In-session alerts
are suppressed in delegated child threads and in native subagent calls that
Claude Code or Codex marks as subagents (Cursor documents subagent fields only
on its subagent start and stop events, so a Cursor subagent's tool calls can
still receive them, and suppression is not verified for Antigravity or Kiro
native subagents). Repository-specific alerts appear only in matching
repositories, in agent-kit-sync itself, and in non-repository main sessions.

This module uses only the Python standard library, launches no subprocesses, and
reads Git's own files, `state/mirrors.json`, Codex session transcripts, and
(when needed for Codex, Cursor, or cross-machine launched threads) T3 Code's
state database read-only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import url2pathname

from . import project_scope, project_skills

SUBAGENT_EVENTS = ("subagent_start", "subagent_stop")
# Do not include agent_type here: Claude Code sends agent_type on main `claude --agent <name>` sessions too.
SUBAGENT_FIELDS = ("agent_id", "agent_transcript_path", "parent_tool_call_id", "subagent_id")
DELEGATED_THREAD_PREFIXES = ("thread:delegated-task:", "thread:subagent:")
LAUNCHED_THREAD_PREFIX = "mcp:launch:"
THREAD_VARIABLE = "T3CODE_THREAD_ID"
T3_DB_TIMEOUT_SECONDS = 0.25
SESSION_ID_FIELDS = {"codex": ("session_id",), "cursor": ("session_id", "conversation_id")}
THREAD_QUERY = (
    "SELECT DISTINCT thread_id FROM orchestration_v2_projection_provider_threads "
    "WHERE driver = ? AND CASE WHEN json_valid(payload_json) "
    "THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END = ? LIMIT 2"
)
LAUNCHED_QUERY = "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ? LIMIT 1"

# Alert key prefixes that belong to one repository instead of the whole machine.
_MIRROR_PREFIXES = ("mirror:", "mirror-start:", "mirror-loop:", "mirror-cap:")
_REPO_PREFIXES = _MIRROR_PREFIXES + ("mirror-edited:", "project-skill:", "project-hook:")
_PROJECT_COPY_RE = re.compile(r"^project-skill:project:(\d+):")
_CONFIG_MAX_BYTES = 256 * 1024
_SECTION_RE = re.compile(r'^\s*\[\s*remote\s+"([^"]+)"\s*\]\s*(?:[#;].*)?$', re.IGNORECASE)
_ANY_SECTION_RE = re.compile(r"^\s*\[")
_URL_RE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SCP_URL_RE = re.compile(r"^(?P<user>[^/\\:@]+@)?(?P<host>\[[^\]]+\]|[^/\\:]+):(?P<path>.+)$")


def _truthy_marker(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _codex_subagent_transcript(transcript_path) -> bool:
    if not isinstance(transcript_path, str) or not transcript_path:
        return False
    try:
        with open(os.path.expanduser(transcript_path), "r", encoding="utf-8", errors="replace") as handle:
            first = json.loads(handle.readline(256 * 1024))
        source = first.get("payload", {}).get("source")
        return isinstance(source, dict) and "subagent" in source
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _database_path(env) -> Optional[Path]:
    if "T3CODE_STATE_DB" in env:
        configured = str(env["T3CODE_STATE_DB"]).strip()
        return Path(configured) if configured else None
    home = str(env.get("T3CODE_HOME", "")).strip()
    return (Path(home) if home else Path.home() / ".t3") / "userdata" / "statev2.sqlite"


def _database_answer(env, query: str, parameters: tuple, read) -> str:
    try:
        import sqlite3
    except ImportError:
        return ""
    try:
        path = _database_path(env)
        if path is None or not path.is_file():
            return ""
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=T3_DB_TIMEOUT_SECONDS)
        try:
            rows = connection.execute(query, parameters).fetchall()
        finally:
            connection.close()
        return read(rows)
    except (sqlite3.Error, OSError, RuntimeError, TypeError, ValueError):
        return ""


def _only_thread(rows) -> str:
    return rows[0][0].strip() if len(rows) == 1 and isinstance(rows[0][0], str) else ""


def _delegator(rows) -> str:
    payload = json.loads(rows[0][0]) if rows else None
    source = payload.get("delegatedFrom") if isinstance(payload, dict) else None
    thread = source.get("threadId") if isinstance(source, dict) else None
    return thread.strip() if isinstance(thread, str) else ""


def _t3_thread_id(calling: str, raw: dict, payload: dict, env) -> str:
    try:
        variable = str(env.get(THREAD_VARIABLE, "")).strip()
    except (AttributeError, TypeError):
        return ""
    fields = SESSION_ID_FIELDS.get(calling, ())
    if not fields:
        return variable
    # Codex and Cursor share or omit T3CODE_THREAD_ID, so a unique database match wins over the env variable.
    seen: Set[str] = set()
    for field in fields:
        for source in (payload, raw):
            if not isinstance(source, dict):
                continue
            session_id = source.get(field)
            if not isinstance(session_id, str) or not session_id or session_id in seen:
                continue
            seen.add(session_id)
            thread = _database_answer(env, THREAD_QUERY, (calling, session_id), _only_thread)
            if thread:
                return thread
    return variable


def is_subagent_or_delegated(event: str, calling: str, raw: dict, payload: dict, env=None) -> bool:
    """True when this hook call is marked as a native subagent or belongs to a delegated T3 Code child thread."""
    env = os.environ if env is None else env
    if event in SUBAGENT_EVENTS:
        return True
    for source in (payload, raw):
        if isinstance(source, dict) and any(_truthy_marker(source.get(field)) for field in SUBAGENT_FIELDS):
            return True
    if calling == "codex":
        for source in (payload, raw):
            if isinstance(source, dict) and _codex_subagent_transcript(source.get("transcript_path")):
                return True
    thread_id = _t3_thread_id(calling, raw, payload, env)
    if thread_id.startswith(DELEGATED_THREAD_PREFIXES):
        return True
    if thread_id.startswith(LAUNCHED_THREAD_PREFIX):
        return bool(_database_answer(env, LAUNCHED_QUERY, (thread_id,), _delegator))
    return False


def alert_target(alert: dict) -> Optional[Tuple[str, str]]:
    """Return `(repository, root)` for a repository-specific alert, or None for a global alert."""
    if not isinstance(alert, dict):
        return None
    repo = alert.get("repository").strip() if isinstance(alert.get("repository"), str) else ""
    root = alert.get("root").strip() if isinstance(alert.get("root"), str) else ""
    key = alert.get("key") if isinstance(alert.get("key"), str) else ""
    key_repo = ""
    key_root = ""
    for prefix in _MIRROR_PREFIXES:
        if key.startswith(prefix):
            key_repo = key[len(prefix):].strip()
            break
    else:
        if key.startswith("mirror-edited:"):
            key_repo = key[len("mirror-edited:"):].split(":", 1)[0].strip()
        elif key.startswith("project-hook:"):
            key_root = key[len("project-hook:"):].strip()
        elif key.startswith("project-skill:"):
            match = _PROJECT_COPY_RE.match(key)
            if match:
                length = int(match.group(1))
                end = match.end() + length
                if end <= len(key) and key[end:end + 1] in ("", "|"):
                    key_root = key[match.end():end].strip()
            elif "|" in key[len("project-skill:"):]:
                key_root = key[len("project-skill:"):].split("|", 1)[1].strip()
    repo = repo or key_repo
    root = root or key_root
    if repo or root or key.startswith(_REPO_PREFIXES):
        return repo, root
    return None


def _session_folders(calling: str, raw: dict, payload: dict, env) -> List[str]:
    from .cursor import native_root
    found = [payload.get("cwd") if isinstance(payload, dict) else None]
    key = {"cursor": "workspace_roots", "antigravity": "workspacePaths"}.get(calling)
    roots = raw.get(key) if key and isinstance(raw, dict) else None
    found += [native_root(root) for root in (roots if isinstance(roots, list) else []) if isinstance(root, str)]
    if calling == "claude":
        found.append(env.get("CLAUDE_PROJECT_DIR"))
    return list(dict.fromkeys(folder for folder in found if isinstance(folder, str) and folder))


def _safe_path_key(path_text: str) -> str:
    try:
        return project_scope.path_key(path_text)
    except (OSError, ValueError):
        return project_scope._key(os.path.abspath(path_text))


_GIT_ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "b": "\b"}


def _strip_git_config_value(value: str) -> str:
    out: List[str] = []
    in_quotes = False
    escape = False
    for char in value.strip():
        if escape:
            out.append(_GIT_ESCAPES.get(char, char))
            escape = False
        elif char == "\\":
            escape = True
        elif char == '"':
            in_quotes = not in_quotes
        elif not in_quotes and char in ("#", ";"):
            break
        else:
            out.append(char)
    if escape:
        out.append("\\")
    return "".join(out).strip()


def _origin_urls(common_dir: Path) -> List[str]:
    config_path = common_dir / "config"
    try:
        with open(config_path, "rb") as handle:
            text = handle.read(_CONFIG_MAX_BYTES).decode("utf-8", "replace")
    except OSError:
        return []
    urls: List[str] = []
    in_origin = False
    for line in text.splitlines():
        section = _SECTION_RE.match(line)
        if section:
            # Git remote subsection names are case-sensitive.
            in_origin = section.group(1) == "origin"
            continue
        if _ANY_SECTION_RE.match(line):
            in_origin = False
            continue
        if in_origin:
            match = _URL_RE.match(line)
            if match:
                url = _strip_git_config_value(match.group(1))
                if url:
                    urls.append(url)
    return urls


def _strip_git_suffix(path: str) -> str:
    cleaned = path.rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned


def _normalize_local_origin(path_text: str) -> str:
    if os.name == "nt":
        if path_text.startswith("\\\\") or path_text.startswith("//"):
            # Normalize UNC paths lexically so an unreachable share never stalls a hook call.
            resolved = os.path.normcase(os.path.normpath(path_text))
            if resolved.endswith(".git"):
                resolved = os.path.normpath(resolved[:-4])
            return "local:" + resolved
        if _WINDOWS_DRIVE_RE.match(path_text):
            try:
                resolved = os.path.realpath(path_text)
            except (OSError, ValueError):
                resolved = os.path.abspath(path_text)
            resolved = os.path.normcase(os.path.normpath(resolved))
            if resolved.endswith(".git"):
                resolved = os.path.normpath(resolved[:-4])
            return "local:" + resolved
    elif path_text.startswith("/"):
        try:
            resolved = os.path.realpath(path_text)
        except (OSError, ValueError):
            resolved = os.path.normpath(path_text)
        resolved = os.path.normpath(resolved)
        if resolved.endswith(".git"):
            resolved = os.path.normpath(resolved[:-4])
        return "local:" + resolved
    cleaned = _strip_git_suffix(path_text.replace("\\", "/"))
    return "local:" + cleaned


def _normalize_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    if "://" in cleaned:
        try:
            parts = urlsplit(cleaned)
        except ValueError:
            return cleaned
        scheme = parts.scheme.lower()
        if scheme == "file":
            if parts.netloc.lower() in ("", "localhost"):
                # url2pathname already decodes percent escapes once; calling unquote first double-decodes %2520.
                try:
                    local_path = url2pathname(parts.path)
                except (OSError, ValueError):
                    return cleaned
                return _normalize_local_origin(local_path)
            if os.name == "nt" and parts.netloc:
                host = unquote(parts.netloc)
                if "/" not in host and "\\" not in host:
                    try:
                        tail = url2pathname(parts.path)
                    except (OSError, ValueError):
                        return cleaned
                    if tail.startswith("\\") and not tail.startswith("\\\\"):
                        return _normalize_local_origin("\\\\" + host + tail)
        userinfo, sep, hostport = parts.netloc.rpartition("@")
        # Lowercase only scheme and host; userinfo and path can be case-sensitive on non-GitHub servers.
        netloc = f"{userinfo}{sep}{hostport.lower()}"
        path = _strip_git_suffix(parts.path)
        return urlunsplit((scheme, netloc, path, parts.query, parts.fragment))
    if not _WINDOWS_DRIVE_RE.match(cleaned) and not cleaned.startswith("\\\\") and not cleaned.startswith("//"):
        scp = _SCP_URL_RE.match(cleaned)
        if scp:
            user = scp.group("user") or ""
            host = scp.group("host").lower()
            path = _strip_git_suffix(scp.group("path"))
            return f"{user}{host}:{path}"
    return _normalize_local_origin(cleaned)


def _origin_github_repos(common_dir: Path) -> Set[str]:
    repos: Set[str] = set()
    for url in _origin_urls(common_dir):
        match = project_skills._ORIGIN.fullmatch(url)
        if match:
            repos.add((match.group(1) + "/" + match.group(2)).casefold())
    return repos


def _has_tool_files(folder: Path) -> bool:
    return (folder / "agent_kit_sync" / "__init__.py").is_file() and (folder / "bootstrap.py").is_file()


def _is_agent_kit_sync_repo(
    checkout: project_scope.Checkout,
    tool_origin_urls: Set[str],
    tool_github_repos: Set[str],
) -> bool:
    # Verify actual tool files or match the installed tool repo's full origin identity;
    # a bare folder or repo name of "agent-kit-sync" could belong to an unrelated project.
    if _has_tool_files(checkout.root) or (checkout.common_dir.name == ".git" and _has_tool_files(checkout.common_dir.parent)):
        return True
    if not tool_origin_urls and not tool_github_repos:
        return False
    if tool_github_repos and (_origin_github_repos(checkout.common_dir) & tool_github_repos):
        return True
    return any(_normalize_url(url) in tool_origin_urls for url in _origin_urls(checkout.common_dir))


def _load_mirrors_state(layout_root) -> Dict[str, dict]:
    try:
        with open(os.path.join(str(layout_root), "state", "mirrors.json"), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _matches_checkout(
    alert_repo: str,
    alert_root: str,
    session_common_keys: Set[str],
    session_root_keys: Set[str],
    session_github_repos: Set[str],
    mirrors_state: Dict[str, dict],
    scope_projects: Dict[str, dict],
) -> bool:
    candidate_common_keys: Set[str] = set()
    candidate_root_keys: Set[str] = set()

    def add_root(path_text: str) -> None:
        candidate_root_keys.add(_safe_path_key(path_text))
        lookup = project_scope.identify_at(path_text)
        if lookup.state == project_scope.FOUND and lookup.checkout is not None:
            candidate_common_keys.add(project_scope._key(lookup.checkout.common_dir))

    if alert_root:
        add_root(alert_root)
    if alert_repo:
        folded = alert_repo.casefold()
        if "/" in alert_repo and folded in session_github_repos:
            return True
        for state_key, record in mirrors_state.items():
            if isinstance(state_key, str) and state_key.casefold() == folded and isinstance(record, dict):
                record_root = record.get("root")
                if isinstance(record_root, str) and record_root.strip():
                    add_root(record_root.strip())
        repo_name = (alert_repo.split("/", 1)[1] if "/" in alert_repo else alert_repo).casefold()
        for project_name, entry in scope_projects.items():
            if not isinstance(project_name, str) or project_name.casefold() != repo_name or not isinstance(entry, dict):
                continue
            entry_common = entry.get("common_dir")
            entry_root = entry.get("root")
            if isinstance(entry_common, str) and entry_common.strip():
                entry_repos = _origin_github_repos(Path(entry_common))
                if "/" in alert_repo and entry_repos and folded not in entry_repos:
                    continue
                candidate_common_keys.add(_safe_path_key(entry_common))
            if isinstance(entry_root, str) and entry_root.strip():
                candidate_root_keys.add(_safe_path_key(entry_root))

    return bool(candidate_common_keys & session_common_keys) or bool(candidate_root_keys & session_root_keys)


def filter_for_session(alerts: list, layout_root, index: dict, event: str, calling: str, raw: dict, payload: dict, env=None) -> list:
    """Return the alerts that should be delivered in-session for this hook call."""
    if not alerts:
        return []
    env = os.environ if env is None else env
    if is_subagent_or_delegated(event, calling, raw, payload, env):
        return []
    targets = [alert_target(alert) for alert in alerts]
    if all(target is None for target in targets):
        return list(alerts)
    folders = _session_folders(calling, raw, payload, env)
    found_checkouts: List[project_scope.Checkout] = []
    seen_common: Set[str] = set()
    for folder in folders:
        if not os.path.isdir(folder):
            continue
        lookup = project_scope.identify(folder)
        if lookup.state == project_scope.FOUND and lookup.checkout is not None:
            common_key = project_scope._key(lookup.checkout.common_dir)
            if common_key not in seen_common:
                seen_common.add(common_key)
                found_checkouts.append(lookup.checkout)
    if not found_checkouts:
        return list(alerts)
    tool_repo = Path(str(layout_root)) / "tool" / "repo.git"
    tool_origin_urls = {_normalize_url(url) for url in _origin_urls(tool_repo)}
    tool_github_repos = _origin_github_repos(tool_repo)
    if any(_is_agent_kit_sync_repo(checkout, tool_origin_urls, tool_github_repos) for checkout in found_checkouts):
        return list(alerts)
    session_common_keys = {project_scope._key(checkout.common_dir) for checkout in found_checkouts}
    session_root_keys = {project_scope._key(checkout.root) for checkout in found_checkouts}
    session_root_keys |= {
        project_scope._key(checkout.common_dir.parent)
        for checkout in found_checkouts
        if checkout.common_dir.name == ".git"
    }
    session_github_repos = {repo for checkout in found_checkouts for repo in _origin_github_repos(checkout.common_dir)}
    mirrors_state = _load_mirrors_state(layout_root)
    scope = index.get("scope") if isinstance(index, dict) and isinstance(index.get("scope"), dict) else {}
    scope_projects = scope.get("projects") if isinstance(scope.get("projects"), dict) else {}
    kept: List[dict] = []
    for alert, target in zip(alerts, targets):
        if target is None:
            kept.append(alert)
        elif _matches_checkout(
            target[0], target[1], session_common_keys, session_root_keys,
            session_github_repos, mirrors_state, scope_projects,
        ):
            kept.append(alert)
    return kept
