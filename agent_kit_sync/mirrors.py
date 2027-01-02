"""Make a repository's own subagents and skills available to every app, by committing generated copies.

A [[project_mirrors]] item names repositories. For each one with a main checkout on this machine, a sync reads the primary
branch as `origin` holds it (never a working folder), builds the copies each app is missing, and pushes one commit to that
branch. It works with Git's plumbing commands and a private index file, so the checkout, its index, its branch, and its
files stay as they are.

Nothing is committed to a repository until it is started once (`mirrors --start`), which the manifest on the branch then
records for every computer. Deleting the manifest stops the mirror.

A committed manifest (`MANIFEST`) records every generated file with the file it came from and the hash of both. Only a file
the manifest lists, whose committed bytes still have the recorded hash, is ever updated or deleted. A generated file that was
edited leaves the manifest and counts as hand-written from then on. A file the manifest does not list is never touched.

Every computer must produce the same bytes from the same input, so nothing here depends on the machine: the target apps come
from the module's own list, and no {{kit}} placeholder is filled in.

`compute` is pure. It takes what the branch holds and returns the changes. The rest of the module reads the branch, writes
the commit, pushes it, and keeps a small record per repository under the kit's state folder. A sync runs it after letting
go of the sync lock, with one lock per repository, so a slow pre-push hook holds up nothing else; `mirror_push` says where
the push comes from.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import gitops, kiro_agents, mirror_push, project_scope, project_skills, render
from .fsutil import atomic_write, read_or_none, sha256
from .mirror_push import folder_of
from .paths import APPS, Layout
from .state import LOCK_WAIT_SECONDS, STATE_LOCK_SECONDS, LockBusy, file_lock

MANIFEST = ".agents/agent-kit-sync-copies.json"
# The manifest's format and the way copies are rendered. Raise it when either changes: a tool that knows only an earlier
# number leaves the repository alone, so two versions never rewrite each other's copies.
VERSION = 2
DEFAULT_SKIP_MARKER = "[skip ci]"
KINDS = ("agents", "skills")
FETCH_TIMEOUT = gitops.NETWORK_TIMEOUT
PUSH_TIMEOUT = 3600     # Seconds. A pre-push hook can run a repository's checks.
ATTEMPTS = 3
NOTICE_SECONDS = 24 * 3600
DAY_SECONDS = 24 * 3600
COMMITS_PER_DAY = 6     # Per repository and computer; more means something is putting copies back.
HISTORY = 50            # Corrected branch states remembered per repository.
FIRST_DELAY = 60        # Seconds before a second try after a network or server error; it doubles up to MAX_DELAY.
MAX_DELAY = 6 * 3600
SIZE_LIMIT = 1024 * 1024
PRIVATE = "refs/agent-kit-sync/mirror/"     # Where the primary branch is fetched to, so fetching moves no ref of the repository's.

# The folders a subagent or skill is copied from, in order of preference.
AGENT_SOURCES = (".claude/agents", ".agents/agents")
TOML_AGENTS = ".codex/agents"      # Reported, but not copied from in this version.
SKILL_SOURCES = (".claude/skills", ".agents/skills")

# Claude Code's tool names and Antigravity's non-colliding native names for them, all of which dispatch.APP_TOOLS lists.
ANTIGRAVITY_TOOLS = {
    "Read": ("read_file",),
    "Grep": ("read_file",),
    "Glob": ("read_file",),
    "Bash": ("run_command",),
    "Edit": ("edit_file",),
    "Write": ("write_file",),
    "WebFetch": ("search_web",),
    "WebSearch": ("search_web",),
}
EDITING_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")

_EXCLUDE = re.compile(r"^(?:([a-z]+):)?(agents|skills)/([^/\\:]+)$")


class Unrenderable(Exception):
    """A source that cannot be turned into one app's copy, with the reason in plain words."""


@dataclass(frozen=True)
class Spec:
    """One [[project_mirrors]] item as this machine runs it."""

    key: str                       # module/name
    repositories: Tuple[str, ...]
    kinds: Tuple[str, ...]
    exclude: Tuple[str, ...]
    trailers: Tuple[str, ...]
    skip_marker: str
    apps: Tuple[str, ...]          # the module's apps, whatever this machine has installed

    def excluded(self, app: str, kind: str, name: str) -> bool:
        return f"{kind}/{name}" in self.exclude or f"{app}:{kind}/{name}" in self.exclude


def field_problem(data: dict) -> Optional[str]:
    """What is wrong with the fields of a [[project_mirrors]] entry besides its name and repositories, or None."""
    kinds = data.get("kinds")
    if not isinstance(kinds, list) or not kinds or any(kind not in KINDS for kind in kinds) or len(set(kinds)) != len(kinds):
        return f"kinds must be a nonempty list of {', '.join(KINDS)}"
    exclude = data.get("exclude", [])
    for entry in exclude if isinstance(exclude, list) else [None]:
        match = _EXCLUDE.match(entry) if isinstance(entry, str) else None
        if match is None or (match.group(1) and match.group(1) not in APPS):
            return 'exclude must be a list of "agents/NAME", "skills/NAME", or "APP:agents/NAME" entries'
    trailers = data.get("commit_trailers", [])
    if not isinstance(trailers, list) or any(not isinstance(line, str) or not line.strip() or "\n" in line or "\r" in line for line in trailers):
        return "commit_trailers must be a list of single lines"
    if any(line.strip().lower().startswith("co-authored-by") for line in trailers):
        return "commit_trailers cannot add a Co-Authored-By trailer"
    marker = data.get("skip_marker", DEFAULT_SKIP_MARKER)
    if not isinstance(marker, str) or "\n" in marker or "\r" in marker or "co-authored-by" in marker.lower():
        return "skip_marker must be a single line"
    if "apps" in data:
        return "a mirror takes its target apps from the module's apps list, so the entry cannot set apps"
    return None


def spec_for(module, item) -> Spec:
    data = item.data
    return Spec(item.key, tuple(data["repositories"]), tuple(data["kinds"]), tuple(data.get("exclude", [])),
                tuple(data.get("commit_trailers", [])), data.get("skip_marker", DEFAULT_SKIP_MARKER),
                tuple(app for app in module.apps if app in TARGETS))


# ------------------------------------------------------------------------------------ rendering subagents

# Header fields a copy may leave out, because they limit nothing: how an app picks, shows, or runs a subagent. A field
# that is in neither this list nor the ones read below may restrict the agent, so it means no copy.
SAFE_TO_DROP = frozenset(("model", "color", "effort", "memory", "skills", "background", "subagent", "mainAgent",
                          "antigravity.subagent", "antigravity.mainAgent"))
READ_FIELDS = frozenset(("name", "description", "tools", "antigravity.tools", "claude.tools", "disallowedTools", "permissionMode", "readonly"))
# `permissionMode` values that add no limit beyond what a person is asked anyway. "plan" is read-only.
OPEN_MODES = ("", "default", "acceptEdits", "bypassPermissions", "auto")


@dataclass(frozen=True)
class Agent:
    """A repository's subagent definition, reduced to what every app understands."""

    name_line: str
    description_line: str
    tools: Optional[Tuple[str, ...]]       # Claude Code's names; None means every tool.
    unknown: Tuple[str, ...]               # tools with no Claude Code name, from an Antigravity source
    disallowed: Tuple[str, ...]
    body: str
    read_only: bool = False                # permissionMode: plan, or readonly: true
    other: Tuple[str, ...] = ()            # header fields that are not read; each target says which it may drop

    def can_edit(self) -> bool:
        if self.read_only:
            return False
        if self.tools is None:
            return not {"Edit", "Write"} <= set(self.disallowed)
        return any(tool.split("(", 1)[0] in EDITING_TOOLS for tool in self.tools)


def _uncommented(text: str) -> str:
    return re.sub(r"(^|\s)#.*$", "", text).strip()


def _list_value(lines: List[str]) -> List[str]:
    """The items of a header field written as `a, b`, `[a, b]`, or a block of `- a` lines. Any other form is refused,
    because reading part of a list of tools would give a copy more than its source allows."""
    head = _uncommented(render.FRONT_KEY.match(lines[0]).group(2).strip())
    rest = [line.strip() for line in lines[1:] if line.strip() and not line.strip().startswith("#")]
    unreadable = Unrenderable(f"its {lines[0].split(':', 1)[0]} list is written in a form this tool does not read")
    if head:
        if rest or head[:1] in "|>&*" or head.startswith("[") != head.endswith("]"):
            raise unreadable
        if head.startswith("["):
            head = head[1:-1]
        found, depth, current = [], 0, ""
        for char in head:
            depth += char == "("
            depth -= char == ")"
            if char == "," and depth <= 0:
                found.append(current)
                current = ""
            else:
                current += char
        found.append(current)
    else:
        if any(not line.startswith("-") for line in rest):
            raise unreadable
        found = [_uncommented(line[1:]) for line in rest]
    return [text for text in (part.strip().strip("\"'").strip() for part in found) if text]


def _word(lines: List[str]) -> str:
    """A header field holding one word."""
    if any(line.strip() and not line.strip().startswith("#") for line in lines[1:]):
        raise Unrenderable(f"its {lines[0].split(':', 1)[0]} is not one word")
    return _uncommented(render.FRONT_KEY.match(lines[0]).group(2).strip()).strip("\"'")


def _one_line(key: str, lines: List[str]) -> str:
    """A header field as one line: its own text when it already fits one, else its value folded and quoted."""
    rest = [line.strip() for line in lines[1:] if line.strip()]
    head = render.FRONT_KEY.match(lines[0]).group(2).strip()
    block = head in ("|", ">", "|-", ">-", "|+", ">+")
    if not rest and head and not block:
        return lines[0].rstrip("\n")
    value = " ".join(([] if block or not head else [head]) + rest)
    if not block and value[:1] in "\"'" and value[-1:] == value[:1]:
        value = str(render.yaml_scalar(value))
    if not value:
        raise Unrenderable(f"its {key} is empty")
    return f"{key}: {render.yaml_quote(value)}"


def _header_fields(lines: List[str], start: int, end: int) -> Dict[str, List[str]]:
    """{field: its lines} of a header block, refusing one that could hide a field from this reader."""
    for line in lines[start + 1:end]:
        if line.strip() and line[0] not in " \t#-" and not render.FRONT_KEY.match(line):
            raise Unrenderable("its header has a line this tool does not read")
    entries = render.front_entries(lines, start, end)
    fields = {key: lines[first:after] for key, first, after in entries}
    if len(fields) != len(entries):
        raise Unrenderable("its header sets a field twice")
    return fields


# SKILL.md header fields that limit nothing an app may do with the skill.
SKILL_HARMLESS = frozenset(("name", "description", "license", "metadata", "version", "compatibility", "when_to_use", "argument-hint",
                            "arguments", "allowed-tools", "model", "effort", "shell", "user-invocable"))
# Limits Claude Code reads from that header. Its copy keeps them; no other folder's readers all do.
SKILL_CLAUDE_LIMITS = frozenset(("disable-model-invocation", "disallowed-tools", "hooks", "context", "agent", "paths"))
_LIMIT_KEY = re.compile(r"(?:^\s*(?:-\s+)?|[{,]\s*)[\"']?(" + "|".join(sorted(SKILL_CLAUDE_LIMITS)) + r")[\"']?\s*:")
_SWITCHED_OFF = re.compile(r"^disable-model-invocation:\s*[\"']?false[\"']?\s*(?:#.*)?$", re.IGNORECASE)
_IMPLICIT = re.compile(r"allow_implicit_invocation[\"']?\s*:\s*([^\s,}#]+)")


def skill_refusal(folder: str, skill: bytes, openai: Optional[bytes]) -> str:
    """Why the skill gets no copy in `folder`, or "". `skill` is its SKILL.md and `openai` its agents/openai.yaml, which
    is where Codex reads that the model may not start it."""
    try:
        header = _skill_header(skill.decode("utf-8-sig"))
        fields = _header_fields(header, -1, len(header)) if header else {}
        if "disable-model-invocation" in fields and _word(fields["disable-model-invocation"]).lower() == "false":
            del fields["disable-model-invocation"]
    except (UnicodeDecodeError, Unrenderable) as error:
        return f"its SKILL.md header cannot be read ({error})"
    claude = folder == TARGETS["claude"].skills
    lost = set(fields) - SKILL_HARMLESS - (SKILL_CLAUDE_LIMITS if claude else frozenset())
    if not claude:
        # A second guard: a limit named anywhere in the header, however it is nested or written.
        for line in header or ():
            if not line.lstrip().startswith("#") and not _SWITCHED_OFF.match(line):
                lost.update(_LIMIT_KEY.findall(line))
    if lost:
        return f"its header sets {', '.join(sorted(lost))}, which an app reading that folder would not apply"
    if openai and not (claude and "disable-model-invocation" in fields):
        said = "\n".join(line for line in openai.decode("utf-8", "replace").splitlines() if not line.lstrip().startswith("#"))
        allowed = [value for value in _IMPLICIT.findall(said) if value.strip("\"'").lower() == "true"]
        if len(allowed) != said.count("allow_implicit_invocation"):
            return "its agents/openai.yaml says the model may not start it, which an app reading that folder would not apply"
    return ""


def _skill_header(text: str) -> List[str]:
    """The lines between the two `---` lines of a SKILL.md header, or none without one. Read more strictly than
    `render.split_frontmatter`, so that no way of writing the header hides a limit."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[0].strip() != "---":
        return []
    end = next((number for number in range(1, len(lines)) if lines[number] == "---"), None)
    if any(line.strip() == "---" for line in lines[1:end]):
        # A reader may or may not end the header there, so what follows could be read either way.
        raise Unrenderable("it has a --- line that is indented or followed by spaces")
    if end is None:
        raise Unrenderable("it is never closed")
    header = [line + "\n" for line in lines[1:end]]
    first = next((line for line in header if line.strip() and not line.lstrip().startswith("#")), "")
    if first and not render.FRONT_KEY.match(first):
        raise Unrenderable("it does not start with a field at the left margin")
    return header


def parse_agent(data: bytes) -> Agent:
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise Unrenderable("it is not UTF-8 text") from None
    if "{{kit." in text:
        raise Unrenderable("it holds a {{kit}} placeholder, whose value differs from one computer to the next")
    try:
        lines, start, end = render.split_frontmatter(text)
    except render.RenderError as error:
        raise Unrenderable(str(error)) from None
    if start < 0:
        raise Unrenderable("it has no --- header block")
    fields = _header_fields(lines, start, end)
    if "name" not in fields or "description" not in fields:
        raise Unrenderable("its header needs both name and description")
    tools, unknown = None, []
    listed = [_list_value(fields[key]) for key in ("tools", "antigravity.tools", "claude.tools") if key in fields]
    if listed:
        from .antigravity import TOOL_NAMES
        if any(sorted(other) != sorted(listed[0]) for other in listed[1:]):
            raise Unrenderable("it sets different tool lists for different apps")
        names = listed[0]
        antigravity_names = dict(TOOL_NAMES, view_file_outline="Read", view_code_item="Read")
        if "*" not in names:
            tools = []
            for name in names:
                mapped = antigravity_names.get(name, name)
                if mapped == name and name[:1].islower() and not name.startswith("mcp_"):
                    unknown.append(name)
                if mapped not in tools:
                    tools.append(mapped)
            tools = tuple(tools)
    disallowed = tuple(_list_value(fields["disallowedTools"])) if "disallowedTools" in fields else ()
    mode = _word(fields["permissionMode"]) if "permissionMode" in fields else ""
    if mode != "plan" and mode not in OPEN_MODES:
        raise Unrenderable(f"its permissionMode is {mode}, which only Claude Code can express")
    only = _word(fields["readonly"]).lower() if "readonly" in fields else "false"
    if only not in ("true", "false"):
        raise Unrenderable("its readonly is neither true nor false")
    return Agent(_one_line("name", fields["name"]), _one_line("description", fields["description"]), tools, tuple(unknown), disallowed,
                 "".join(lines[end + 1:]), mode == "plan" or only == "true", tuple(sorted(set(fields) - READ_FIELDS)))


def _canonical(agent: Agent, extra: List[str]) -> str:
    """A definition holding the shared fields and the fields of one app, for the existing renderers."""
    return "---\n" + "\n".join([agent.name_line, agent.description_line] + extra) + "\n---\n" + agent.body


def _no_values() -> render.Values:
    return render.Values(home="", projects="", worktrees="", module="", app="", os="", cli="", hooks={})


def _known_tools(agent: Agent) -> Optional[str]:
    """The `tools` value for an app that reads Claude Code's names, or None when the source limits no tools."""
    if agent.tools is None:
        return None
    if agent.unknown:
        raise Unrenderable(f"its tools name {', '.join(agent.unknown)}, which has no Claude Code name")
    if not agent.tools:
        raise Unrenderable("its tools list is empty")
    return ", ".join(agent.tools)


def _claude_fields(agent: Agent) -> List[str]:
    """The header lines that give a definition the source's limits under Claude Code's names."""
    tools = _known_tools(agent)
    extra = [] if tools is None else [f"claude.tools: {tools}"]
    if agent.disallowed:
        extra.append(f"claude.disallowedTools: {', '.join(agent.disallowed)}")
    if agent.read_only:
        extra.append("claude.permissionMode: plan")
    return extra


def _claude_copy(agent: Agent) -> str:
    return render.render_agent_md(_canonical(agent, _claude_fields(agent)), "claude", _no_values()).text


def _kiro_copy(agent: Agent) -> str:
    return kiro_agents.render_plain_agent_kiro(_canonical(agent, _claude_fields(agent)))   # Kiro's converter reads Claude Code's names.


def _shell_keeping(agent: Agent) -> None:
    """Refuse a source whose limits an app cannot express when the app can only choose between a sandbox that reads and
    one that writes, both of which run commands."""
    if any("(" in tool for tool in (agent.tools or ()) + agent.disallowed):
        raise Unrenderable("it limits a tool to certain uses")
    if agent.tools is not None and "Bash" not in agent.tools:
        raise Unrenderable("it gives no shell, and this app would still run commands")
    refused = [tool for tool in agent.disallowed if tool not in EDITING_TOOLS]
    if refused:
        raise Unrenderable(f"it disallows {', '.join(refused)}, which this app cannot take away")
    if agent.disallowed and agent.can_edit():
        raise Unrenderable("it disallows some editing tools and keeps others")


def _cursor_copy(agent: Agent) -> str:
    _shell_keeping(agent)
    extra = [] if agent.can_edit() else ["cursor.readonly: true"]
    return render.render_agent_md(_canonical(agent, extra), "cursor", _no_values()).text


def _codex_copy(agent: Agent) -> str:
    _shell_keeping(agent)
    sandbox = "workspace-write" if agent.can_edit() else "read-only"
    return render.render_agent_codex(_canonical(agent, [f"codex.sandbox_mode: {sandbox}"]), _no_values())


def _antigravity_copy(agent: Agent) -> str:
    wanted = list(ANTIGRAVITY_TOOLS) if agent.tools is None else list(agent.tools)
    refused = {tool.split("(", 1)[0] for tool in agent.disallowed}
    refused = {"Edit" if tool in ("MultiEdit", "NotebookEdit") else tool for tool in refused}
    if "*" in refused:
        raise Unrenderable("it disallows every tool")
    if agent.read_only:
        refused |= {"Bash", "Edit", "Write"}
    mapped = [
        name
        for tool in wanted
        for base in ["Edit" if tool == "MultiEdit" else tool]
        for name in ANTIGRAVITY_TOOLS.get(base, ())
    ]
    if not mapped:
        raise Unrenderable("none of its tools has an Antigravity name")
    refused_names = {name for tool in refused for name in ANTIGRAVITY_TOOLS.get(tool, ())}
    names = [
        name
        for tool in wanted
        for base in ["Edit" if tool == "MultiEdit" else tool]
        if base not in refused
        for name in ANTIGRAVITY_TOOLS.get(base, ())
        if name not in refused_names
    ]
    names = list(dict.fromkeys(names))
    if not names:
        raise Unrenderable("its limits leave no Antigravity tool")
    extra = ["antigravity.subagent: true", "antigravity.mainAgent: false", f"antigravity.tools: [{', '.join(names)}]"]
    return render.render_agent_md(_canonical(agent, extra), "antigravity", _no_values()).text


@dataclass(frozen=True)
class Target:
    """Where one app reads a repository's subagents and skills, and how its subagent copy is written."""

    agents: str
    suffix: str
    render: Callable[[Agent], str]
    skills: str
    also_reads: Tuple[str, ...] = ()   # apps whose subagent folders this app reads too, so it needs no copy when one exists
    safe: frozenset = SAFE_TO_DROP     # header fields this app's copy may leave out

    def copy(self, agent: "Agent") -> str:
        """This app's copy of `agent`, or Unrenderable when the copy would allow more than the source."""
        lost = [name for name in agent.other if name not in self.safe]
        if lost:
            raise Unrenderable(f"its header sets {', '.join(lost)}, which the copy cannot express")
        return self.render(agent)


TARGETS: Dict[str, Target] = {
    "claude": Target(".claude/agents", ".md", _claude_copy, ".claude/skills"),
    "codex": Target(".codex/agents", ".toml", _codex_copy, ".agents/skills"),
    "antigravity": Target(".agents/agents", ".md", _antigravity_copy, ".agents/skills"),
    "cursor": Target(".cursor/agents", ".md", _cursor_copy, ".agents/skills", also_reads=("claude", "codex")),
    "kiro": Target(".kiro/agents", ".json", _kiro_copy, ".agents/skills"),
}


def watched_folders() -> List[str]:
    """Every folder a copy is read from or written to."""
    folders = set(AGENT_SOURCES) | {TOML_AGENTS} | set(SKILL_SOURCES)
    for target in TARGETS.values():
        folders |= {target.agents, target.skills}
    return sorted(folders)


def top_folders() -> List[str]:
    return sorted({folder.split("/", 1)[0] for folder in watched_folders()} | {MANIFEST.split("/", 1)[0]})


# ------------------------------------------------------------------------------------ the pure computation

@dataclass
class Result:
    changes: Dict[str, Optional[Tuple[str, str, Optional[bytes]]]] = field(default_factory=dict)  # path: (mode, blob id or "", new bytes) or None to delete
    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    released: List[str] = field(default_factory=list)      # generated files that were edited, now hand-written
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    copies: List[str] = field(default_factory=list)        # every file the manifest holds afterwards
    manifest: Optional[bytes] = None                       # new manifest bytes, b"" to delete it, None when unchanged
    problem: str = ""                                      # why nothing at all was computed
    notes: Dict[str, str] = field(default_factory=dict)    # why a path was removed
    again: bool = False                                    # a copy waits for a path this pass removes
    started: bool = False                                  # the branch holds the manifest


def _in_targets(path: str) -> bool:
    """Whether `path` is a place this version writes copies. A manifest cannot make it change anything else."""
    parts = path.split("/")
    if any(part in ("", ".", "..") or "\\" in part for part in parts):
        return False
    folder = "/".join(parts[:2])
    if any(folder == t.agents and len(parts) == 3 and parts[2].endswith(t.suffix) for t in TARGETS.values()):
        return True
    return len(parts) >= 4 and any(folder == t.skills for t in TARGETS.values())


def _regular(mode: str) -> bool:
    return mode in ("100644", "100755")


def read_manifest(data: Optional[bytes]) -> Tuple[Dict[str, dict], str]:
    """(the manifest's files, why it cannot be used)."""
    if data is None:
        return {}, ""
    try:
        parsed = json.loads(data.decode("utf-8"))
        version, files = parsed["version"], parsed["files"]
        if not isinstance(version, int) or not isinstance(files, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return {}, f"{MANIFEST} cannot be read, so nothing was copied. Repair or delete it in the repository."
    if version > VERSION:
        return {}, f"{MANIFEST} was written by a newer agent-kit-sync, so this computer leaves the repository alone until it updates."
    return {path: entry for path, entry in files.items() if isinstance(entry, dict) and isinstance(entry.get("copy_hash"), str)}, ""


def manifest_bytes(files: Dict[str, dict]) -> bytes:
    return (json.dumps({"version": VERSION, "files": files}, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def compute(specs: List[Spec], files: Dict[str, Tuple[str, str]], blob: Callable[[str], bytes]) -> Result:
    """The changes that bring one repository's primary branch up to date.

    `files` maps every path under the app folders to (mode, blob id), and `blob` reads a blob. What the manifest records for a
    mirror that is not among `specs` is left exactly as it is, file and entry both.
    """
    result = Result()
    specs = sorted(specs, key=lambda spec: spec.key)
    active = {spec.key for spec in specs}
    held = files.get(MANIFEST)
    result.started = held is not None
    recorded, result.problem = read_manifest(blob(held[1]) if held and _regular(held[0]) else None)
    if held and not _regular(held[0]):
        result.problem = f"{MANIFEST} is not a regular file, so nothing was copied."
    if result.problem:
        return result

    owned: Dict[str, dict] = {}
    entries: Dict[str, dict] = {}       # the manifest as it will be
    others: set = set()                 # copies of mirrors this computer does not run
    for path, entry in recorded.items():
        if entry.get("mirror") not in active:
            entries[path] = entry
            others.add(path)
            continue
        if not _in_targets(path):
            entries[path] = entry        # A place a newer version writes: left exactly as recorded.
            continue
        if path not in files:
            continue
        mode, ident = files[path]
        if _regular(mode) and sha256(blob(ident)) == entry["copy_hash"]:
            owned[path] = entry
            entries[path] = entry
        else:
            result.released.append(path)
    hand = set(files) - set(owned) - others
    desired: Dict[str, Tuple[str, str, Optional[bytes], dict]] = {}   # path: (mode, blob id, new bytes, manifest entry)
    keep: set = set()                                                 # owned copies of a source that cannot be rendered now

    def skip(item: str, reason: str) -> None:
        if (item, reason) not in result.skipped:
            result.skipped.append((item, reason))

    def want(spec: Spec, path: str, mode: str, ident: str, data: Optional[bytes], source: str, source_hash: str, copy_hash: str) -> None:
        if path not in others:
            desired.setdefault(path, (mode, ident, data, {"mirror": spec.key, "source": source, "source_hash": source_hash, "copy_hash": copy_hash}))

    _agents(specs, files, blob, hand, others, desired, keep, want, skip)
    _skills(specs, files, blob, hand, owned, entries, result, keep, want, skip)

    for path, entry in owned.items():
        if path not in entries:
            continue    # released above, with its folder
        if path in desired:
            mode, ident, data, fresh = desired.pop(path)
            content = data if data is not None else blob(ident)
            if content != blob(files[path][1]) or mode != files[path][0]:
                result.changes[path] = (mode, "" if data is not None else ident, data)
                result.updated.append(path)
            entries[path] = fresh
        elif path not in keep:
            result.changes[path] = None
            result.removed.append(path)
            why = "which was deleted" if entry.get("source") not in files else "which is no longer copied"
            result.notes[path] = f"copy of {entry.get('source')}, {why}"
            del entries[path]
    lowered = {path.lower(): path for path in files}
    folders = {folder.lower(): folder for path in files for folder in _parents(path)}
    for path, (mode, ident, data, fresh) in sorted(desired.items()):
        if path in files:
            continue    # Somebody's own file: never touched.
        # A file where a folder is needed, a folder where the file is needed, or a name that differs only in case.
        clash = lowered.get(path.lower()) or folders.get(path.lower())
        for folder in _parents(path):
            clash = clash or lowered.get(folder.lower()) or (folders.get(folder.lower()) if folders.get(folder.lower(), folder) != folder else None)
        if clash:
            result.again = result.again or any(gone == clash or gone.startswith(clash + "/") for gone in result.removed)
            skip(path, f"{clash} is in the way")
            continue
        result.changes[path] = (mode, "" if data is not None else ident, data)
        result.added.append(path)
        entries[path] = fresh

    result.added.sort()
    result.updated.sort()
    result.removed.sort()
    result.released.sort()
    result.skipped.sort()
    result.copies = sorted(entries)
    new = manifest_bytes(entries) if entries or held else b""   # Once there, it stays: deleting it stops the mirror.
    old = blob(held[1]) if held else b""
    result.manifest = None if new == old else new
    return result


def _parents(path: str) -> List[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _named(paths, folder: str, suffix: str) -> Dict[str, str]:
    """{name: path} of the files directly in `folder` that end in `suffix`."""
    found = {}
    for path in paths:
        head, _, leaf = path.rpartition("/")
        if head == folder and leaf.endswith(suffix) and not project_scope.check_project_name(leaf[:-len(suffix)]):
            found[leaf[:-len(suffix)]] = path
    return found


def _agents(specs, files, blob, hand, others, desired, keep, want, skip) -> None:
    if not any("agents" in spec.kinds for spec in specs):
        return
    sources = [_named(hand, folder, ".md") for folder in AGENT_SOURCES]
    tomls = _named(hand, TOML_AGENTS, ".toml")
    for name in sorted(set().union(tomls, *sources)):
        source = next((found[name] for found in sources if name in found), None)
        item = f"agents/{name}"
        if source is None:
            skip(item, "it is written only as a Codex TOML file, which this version does not copy from")
            continue
        wanted: Dict[str, Spec] = {}
        for spec in specs:
            if "agents" in spec.kinds:
                for app in spec.apps:
                    if not spec.excluded(app, "agents", name):
                        wanted.setdefault(app, spec)
        agent, broken = None, ""
        if not _regular(files[source][0]):
            broken = "it is a link"
        else:
            try:
                agent = parse_agent(blob(files[source][1]))
            except Unrenderable as error:
                broken = str(error)
        # Apps that read another app's folder come last, when it is known what that folder will hold.
        for app in sorted(wanted, key=lambda a: (bool(TARGETS[a].also_reads), a)):
            target, spec = TARGETS[app], wanted[app]
            path = f"{target.agents}/{name}{target.suffix}"
            if path in hand or (app == "kiro" and f"{target.agents}/{name}.md" in hand):   # Kiro reads a Markdown agent too.
                continue
            read = [f"{TARGETS[a].agents}/{name}{TARGETS[a].suffix}" for a in target.also_reads]
            if any(other in hand or other in desired or other in others for other in read):
                continue
            if agent is None:
                skip(item, broken)    # No copy stays either: an old one may allow more than the source now does.
                continue
            try:
                data = target.copy(agent).encode("utf-8")
            except (Unrenderable, render.RenderError) as error:
                skip(item, f"no copy for {app}: {error}")
                continue
            want(spec, path, "100644", "", data, source, sha256(blob(files[source][1])), sha256(data))
        if "cursor" in wanted:
            _report_cursor(name, agent, broken, hand, desired, others, skip)


def _report_cursor(name, agent, broken, hand, desired, others, skip) -> None:
    """Say when Cursor reads another app's file for a subagent it would have got no copy of."""
    target = TARGETS["cursor"]
    for app in target.also_reads:
        path = f"{TARGETS[app].agents}/{name}{TARGETS[app].suffix}"
        if path not in hand and path not in desired and path not in others:
            continue
        why = broken
        if agent is not None:
            try:
                target.copy(agent)
            except (Unrenderable, render.RenderError) as error:
                why = str(error)
        if why:
            skip(f"agents/{name}", f"Cursor reads {path} itself, and a copy of its own would have been refused: {why}")
        return


def _skills(specs, files, blob, hand, owned, entries, result, keep, want, skip) -> None:
    folders: Dict[str, Dict[str, List[str]]] = {}
    targets = {target.skills for target in TARGETS.values()} | set(SKILL_SOURCES)
    for path in files:
        parts = path.split("/")
        if len(parts) >= 4 and "/".join(parts[:2]) in targets and not project_scope.check_project_name(parts[2]):
            folders.setdefault(parts[2], {}).setdefault("/".join(parts[:2]), []).append(path)
    for name, by_folder in sorted(folders.items()):
        by_hand = set()
        for folder, paths in by_folder.items():
            # A folder is hand-written when its SKILL.md is, or when it holds files and none of them is a generated one.
            if f"{folder}/{name}/SKILL.md" not in owned and any(path in hand for path in paths):
                by_hand.add(folder)
                for path in paths:
                    if path in owned:
                        entries.pop(path, None)     # Released, never deleted.
                        result.released.append(path)
        source = next((f for f in SKILL_SOURCES if f in by_hand and f"{f}/{name}/SKILL.md" in by_folder[f]), None)
        if source is None:
            continue
        wanted: Dict[str, Spec] = {}
        included: set = set()
        left_out: set = set()
        for spec in specs:
            if "skills" in spec.kinds:
                for app in spec.apps:
                    if spec.excluded(app, "skills", name):
                        left_out.add(app)
                    else:
                        included.add(app)
                        wanted.setdefault(TARGETS[app].skills, spec)
        for app in sorted(left_out - included):
            folder = TARGETS[app].skills
            if folder in wanted and folder not in by_hand:
                del wanted[folder]     # One folder serves several apps, so a copy there would reach the excluded one.
                skip(f"skills/{name}", f"it is excluded for {app}, which reads {folder} with other apps")
        paths = sorted(by_folder[source])
        broken = ""
        if any(not _regular(files[path][0]) for path in paths):
            broken = "it holds a link or a submodule"
        elif any(len(blob(files[path][1])) > SIZE_LIMIT for path in paths):
            broken = "it holds a file over 1 MB"
        elif any(blob(files[path][1]).startswith(b"version https://git-lfs.github.com/") for path in paths):
            broken = "it holds files stored with Git LFS"
        for folder, spec in sorted(wanted.items()):
            if folder in by_hand:
                continue
            if broken:
                skip(f"skills/{name}", broken)
                keep.update(path for path in owned if path.startswith(f"{folder}/{name}/"))
                continue
            openai = f"{source}/{name}/agents/openai.yaml"
            refusal = skill_refusal(folder, blob(files[f"{source}/{name}/SKILL.md"][1]), blob(files[openai][1]) if openai in paths else None)
            if refusal:
                skip(f"skills/{name}", f"no copy in {folder}: {refusal}")   # An earlier copy goes too.
                continue
            for path in paths:
                mode, ident = files[path]
                digest = sha256(blob(ident))
                want(spec, folder + path[len(source):], mode, ident, None, path, digest, digest)


# ------------------------------------------------------------------------------------ reading the branch

def redact(text: str) -> str:
    """`text` with the sign-in part of any URL, and anything shaped like an access token, replaced."""
    text = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s'\"]*@", r"\1***@", text)
    text = re.sub(r"(?i)\b(authorization:\s*(?:\w+\s+)?|[\w-]*(?:password|passwd|secret|token|api[_-]?key)[\w-]*\s*[=:]\s*)[^\s'\"]+", r"\1***", text)
    return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})", "***", text)


def _git(root: Path, *args: str, env: Optional[dict] = None, data: Optional[bytes] = None, check: bool = True, timeout: int = gitops.LOCAL_TIMEOUT):
    return gitops.run(root, *args, env=env, input_bytes=data, check=check, timeout=timeout, strip_config=True)


def _remote(root: Path, *args: str, timeout: int = FETCH_TIMEOUT):
    """A command that talks to origin, run as the repository configures Git. A `-c` setting reaches the repository's hooks
    through the environment, so this tool's usual ones are not passed. The one exception is the `core.hooksPath` that
    `mirror_push.map_hooks` asks a push to carry, which Git commands run by the hook inherit."""
    return gitops.run(root, *args, check=False, timeout=timeout, plain=True)


def _text(root: Path, *args: str, **kwargs) -> str:
    return _git(root, *args, **kwargs).stdout.decode("utf-8", "replace").strip()


def _listing(data: bytes) -> Dict[str, Tuple[str, str]]:
    found = {}
    for record in data.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, _kind, ident = meta.decode("ascii").split()
            found[path.decode("utf-8", "surrogateescape")] = (mode, ident)
    return found


def _read_blobs(root: Path, idents) -> Dict[str, bytes]:
    wanted = sorted(set(idents))
    if not wanted:
        return {}
    out = _git(root, "cat-file", "--batch", data=("\n".join(wanted) + "\n").encode("ascii")).stdout
    found, at = {}, 0
    for ident in wanted:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        if len(header) != 3:
            raise gitops.GitError(("cat-file",), 0, f"the object {ident} is missing")
        size = int(header[2])
        found[ident] = out[end + 1:end + 1 + size]
        at = end + 1 + size + 1
    return found


def read_branch(root: Path, base: str, specs: List[Spec]) -> Result:
    """`compute` for the commit `base`, reading only. Gitlinks and links are listed, so `compute` can refuse them."""
    files = _listing(_git(root, "ls-tree", "-r", "-z", base, "--", *top_folders()).stdout)
    inside = tuple(folder + "/" for folder in watched_folders())
    blobs = _read_blobs(root, [ident for path, (mode, ident) in files.items() if mode != "160000" and (path == MANIFEST or path.startswith(inside))])
    return compute(specs, files, blobs.__getitem__)


def _specs_digest(specs: List[Spec]) -> str:
    text = json.dumps([[VERSION, spec.key, spec.kinds, spec.exclude, spec.trailers, spec.skip_marker, spec.apps] for spec in specs], sort_keys=True)
    return sha256(text.encode("utf-8"))


def fingerprint(root: Path, base: str, specs: List[Spec]) -> str:
    """What decides the outcome: the trees of the watched folders and the manifest, and the mirrors that read them."""
    trees = _git(root, "ls-tree", "-z", base, "--", *watched_folders(), MANIFEST).stdout
    return sha256(trees + _specs_digest(specs).encode("ascii"))


def source_commit(root: Path, base: str, generated) -> str:
    """The last commit up to `base` that changed a subagent or skill, leaving out the `generated` paths.

    Putting a copy back, or taking one away, does not change it; a person's change to a source does, a deletion included.
    """
    paths = [f":(literal){folder}" for folder in sorted(set(AGENT_SOURCES) | {TOML_AGENTS} | set(SKILL_SOURCES))]
    paths += [f":(exclude,literal){path}" for path in sorted(generated)]
    asked = "".join(line + "\n" for line in [base, "--"] + paths)
    return _text(root, "rev-list", "-1", "--stdin", data=asked.encode("utf-8", "surrogateescape"))


# ------------------------------------------------------------------------------------ the commit

def commit_message(result: Result, specs: List[Spec]) -> str:
    paths = result.added + result.updated + result.removed
    items = sorted({"/".join([parts[1], parts[2].rsplit(".", 1)[0] if parts[1] == "agents" else parts[2]]) for parts in (p.split("/") for p in paths)})
    if not items:
        subject = "Update the record of generated agent and skill copies"
    else:
        subject = "Update app copies of " + ", ".join(items)
        if len(subject) > 72:
            counts = [(kind, sum(item.startswith(kind + "/") for item in items)) for kind in KINDS]
            subject = "Update app copies of " + " and ".join(f"{count} {kind}" for kind, count in counts if count)
    body = [f"Add: {path}" for path in result.added] + [f"Update: {path}" for path in result.updated]
    body += [f"Remove: {path}" + (f" ({result.notes[path]})" if path in result.notes else "") for path in result.removed]
    body += [f"Keep as hand-written: {path}" for path in result.released]
    parts = [subject]
    if body:
        parts.append("\n".join(body))
    marker = next((spec.skip_marker for spec in specs if spec.skip_marker), "")
    if marker:
        parts.append(marker)
    trailers = list(dict.fromkeys(line for spec in specs for line in spec.trailers))
    if trailers:
        parts.append("\n".join(trailers))
    return "\n\n".join(parts) + "\n"


def identity(root: Path, machine_identity: dict) -> Optional[dict]:
    """The author of a mirror commit: the repository's own configuration, else machine.toml's, else None. Never Git's guess."""
    own = {}
    for key in ("name", "email"):
        found = _git(root, "config", "--local", "--includes", "--get", "user." + key, check=False)
        own[key] = found.stdout.decode("utf-8", "replace").strip() if found.returncode == 0 else ""
    for source in (own, machine_identity):
        if source.get("name") and source.get("email"):
            return {"name": source["name"], "email": source["email"]}
    return None


def make_commit(layout: Layout, root: Path, base: str, result: Result, message: str, author: dict) -> Optional[str]:
    """A commit of `result` on top of `base`, built in a private index. None when it would change nothing."""
    layout.state.mkdir(parents=True, exist_ok=True)
    index = layout.state / f"mirror-index-{os.getpid()}"
    no_hooks = layout.state / "no-hooks"
    env = dict(gitops.identity_env(author), GIT_INDEX_FILE=str(index))
    plumbing = ("-c", f"core.hooksPath={no_hooks}", "-c", "core.fsmonitor=false", "-c", "core.splitIndex=false")

    def write(data: bytes) -> str:
        return _text(root, "hash-object", "-w", "--stdin", "--no-filters", data=data)

    changes = dict(result.changes)
    if result.manifest is not None:
        changes[MANIFEST] = ("100644", "", result.manifest) if result.manifest else None
    lines = []
    for path, change in sorted(changes.items()):
        if change is None:
            lines.append(f"0 {'0' * len(base)}\t{path}")
        else:
            mode, ident, data = change
            lines.append(f"{mode} {ident or write(data)}\t{path}")
    try:
        _git(root, *plumbing, "read-tree", base, env=env)
        _git(root, *plumbing, "update-index", "-z", "--index-info", env=env, data="".join(line + "\0" for line in lines).encode("utf-8", "surrogateescape"))
        tree = _text(root, *plumbing, "write-tree", env=env)
        if tree == _text(root, "rev-parse", base + "^{tree}"):
            return None
        return _text(root, "commit-tree", tree, "-p", base, "-F", "-", env=env, data=message.encode("utf-8"))
    finally:
        for leftover in (index, Path(str(index) + ".lock")):
            try:
                leftover.unlink()
            except OSError:
                pass


NETWORK_ERRORS = ("could not resolve host", "couldn't connect", "could not connect", "failed to connect", "timed out", "network is unreachable",
                  "no route to host", "connection refused", "connection reset", "connection closed", "remote end hung up", "early eof",
                  "returned error: 5", "internal server error", "ssl connect error", "recv failure", "send failure")
ACCESS_ERRORS = ("authentication failed", "permission denied", "access denied", "could not read username", "could not read password",
                 "repository not found", "returned error: 401", "returned error: 403", "terminal prompts disabled", "host key verification failed")


def _transient(text: str) -> bool:
    """Whether Git's own lines say the network or the server failed, rather than that something was refused."""
    said = [line.strip().lower() for line in text.splitlines()]
    said = [line for line in said if line.startswith(("fatal:", "ssh:", "error: rpc failed", "kex_exchange_identification", "remote: internal"))]
    if any(word in line for line in said for word in ACCESS_ERRORS):
        return False
    return any(word in line for line in said for word in NETWORK_ERRORS)


def _failure(text: str) -> Tuple[str, str]:
    """("offline" or "failed", the reason) for a command that could not reach or read origin."""
    return "offline" if _transient(text) else "failed", redact(text.strip()[-400:])


def _ask(root: Path, *args: str) -> Tuple[str, str]:
    """("ok", what the remote answered) | ("offline", why) | ("failed", why)."""
    try:
        done = _remote(root, "ls-remote", *args)
    except gitops.GitError as error:
        return "offline" if error.code == -1 else "failed", redact(str(error))
    if done.returncode:
        return _failure(gitops.messages(done))
    return "ok", done.stdout.decode("utf-8", "replace")


def ask_primary(root: Path) -> Tuple[str, str]:
    """("ok", the branch origin calls its primary one now) | ("offline", why) | ("failed", why)."""
    status, answer = _ask(root, "--symref", "origin", "HEAD")
    if status != "ok":
        return status, answer
    found = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", answer, re.MULTILINE)
    if not found:
        return "failed", "origin names no primary branch"
    return "ok", found.group(1)


def fetch_primary(root: Path, primary: str) -> Tuple[str, str]:
    """Fetch the one branch into PRIVATE, moving no other ref and writing no FETCH_HEAD. ("ok", "") or a failure."""
    try:
        done = _remote(root, "-c", "core.logAllRefUpdates=false", "-c", "remote.origin.followRemoteHEAD=never", "fetch", "--quiet", "--refmap=",
                       "--no-write-fetch-head", "--no-tags", "--no-prune", "--no-recurse-submodules", "--no-auto-gc", "origin",
                       f"+refs/heads/{primary}:{PRIVATE}{primary}")
    except gitops.GitError as error:
        return "offline" if error.code == -1 else "failed", redact(str(error))
    if done.returncode:
        return _failure(gitops.messages(done))
    forget_fetched(root, keep=primary)
    return "ok", ""


def forget_fetched(root: Path, keep: str = "") -> None:
    """Delete this tool's private refs, except the one of the branch `keep`."""
    for ref in _text(root, "for-each-ref", "--format=%(refname)", PRIVATE.rstrip("/")).splitlines():
        if ref != PRIVATE + keep:
            _git(root, "update-ref", "-d", ref)


def _base(root: Path, ref: str) -> Optional[str]:
    found = _git(root, "rev-parse", "--verify", "-q", ref + "^{commit}", check=False)
    return found.stdout.decode("ascii").strip() if found.returncode == 0 else None


def _tail(text: str) -> str:
    """The last lines a refused push printed, without credentials."""
    lines = [line.rstrip() for line in redact(text).splitlines() if line.strip()]
    return "\n".join(lines[-15:])[-1500:]


def _holds(root: Path, primary: str, commit: str) -> bool:
    """Whether origin's branch holds `commit` under commits pushed after it. False when that cannot be found out."""
    try:
        if fetch_primary(root, primary)[0] != "ok":
            return False
        return _git(root, "merge-base", "--is-ancestor", commit, PRIVATE + primary, check=False).returncode == 0
    except gitops.GitError:
        return False


def _advance_tracking(root: Path, primary: str, base: str) -> None:
    """Move origin's tracking branch forward to `base`, just fetched from origin, before a push. A pre-push hook may
    compare the pushed commit with that branch, and behind it would count other people's commits as part of this push.
    Fast-forward only, and only where the checkout's own fetch would move that ref."""
    ref = f"refs/remotes/origin/{primary}"
    try:
        specs = _git(root, "config", "--get-all", "remote.origin.fetch", check=False).stdout.decode("utf-8", "replace").split()
        if not {spec.lstrip("+") for spec in specs} & {"refs/heads/*:refs/remotes/origin/*", f"refs/heads/{primary}:{ref}"}:
            return
        if _git(root, "symbolic-ref", "-q", ref, check=False).returncode == 0:
            return
        old = _base(root, ref)
        if old is None or _git(root, "merge-base", "--is-ancestor", old, base, check=False).returncode != 0:
            return
        # With `old` given, a fetch that moved the ref meanwhile wins. A lock or such a race fails the update, which
        # is ignored on purpose: the push then goes ahead with the ref as it is.
        _git(root, "update-ref", "-m", "agent-kit-sync: fetched before a push", ref, base, old, check=False)
    except gitops.GitError:
        pass   # Git gave no answer: the same, the push goes ahead.


def push(root: Path, commit: str, primary: str, options=()) -> Tuple[str, str]:
    """("pushed" | "behind" | "offline" | "refused", the reason). Never forces and never passes --no-verify. `options`
    come from `mirror_push.map_hooks`, which has already stopped a push where the worktree would not run the checkout's
    hook, except one whose `hook.<name>.event` the configuration resets for linked worktrees.

    After a push that ran out of time, the remote is asked what it holds before anything is decided.
    """
    args = (*options, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", "origin", f"{commit}:refs/heads/{primary}")
    try:
        done = _remote(root, *args, timeout=PUSH_TIMEOUT)
    except gitops.GitError as error:
        if error.code != -1:
            return "refused", redact(str(error))
        status, answer = _ask(root, "--heads", "origin", f"refs/heads/{primary}")
        held = answer.split()[:1] if status == "ok" else []
        if held == [commit] or (held and _holds(root, primary, commit)):
            return "pushed", ""
        return "offline", f"the push did not finish within {PUSH_TIMEOUT // 60} minutes"
    if done.returncode == 0:
        return "pushed", ""
    text = gitops.messages(done)
    refused = [line for line in done.stdout.decode("utf-8", "replace").splitlines() if line.startswith("!\t")]
    races = ("(non-fast-forward)", "(fetch first)", "(stale info)", "cannot lock ref", "incorrect old value", "failed to update ref")
    if any(word in line for line in refused for word in races):
        return "behind", redact(text)
    # A pre-push hook's own output can look like a network failure, so with a hook the remote has the last word.
    if not refused and _transient(text) and (not mirror_push.active_hook(root, options) or _ask(root, "--heads", "origin", primary)[0] != "ok"):
        return "offline", redact(text.strip()[-400:])
    return "refused", _tail(text)


# ------------------------------------------------------------------------------------ the record per repository

def _state_path(layout: Layout) -> Path:
    return layout.state / "mirrors.json"


def load_state(layout: Layout) -> Dict[str, dict]:
    try:
        data = json.loads((read_or_none(_state_path(layout)) or b"{}").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def change_state(layout: Layout, change: Callable[[Dict[str, dict]], None]) -> None:
    """Read the records, change them, and write them back as one step. Two syncs can be mirroring different repositories."""
    with file_lock(layout.state / "mirror-state.lock", STATE_LOCK_SECONDS):
        state = load_state(layout)
        change(state)
        if state or _state_path(layout).exists():
            atomic_write(_state_path(layout), (json.dumps(state, indent=1, sort_keys=True) + "\n").encode("utf-8"))


def repository_lock(layout: Layout, key: str, wait: float = 0.0):
    """Held while one repository is fetched, committed to, and pushed."""
    return file_lock(layout.state / "mirror-locks" / f"{folder_of(key)}.lock", wait)


def unblock(layout: Layout) -> None:
    """Let every stopped or refused repository try again; `repair` calls this."""
    def change(state):
        for record in state.values():
            if any(word in record for word in ("blocked", "blocked_base", "refusal_retry", "stopped", "retry", "push_retry", "commits", "corrected")):
                for word in ("blocked", "blocked_base", "refusal_retry", "stopped", "retry", "push_retry", "commits", "corrected", "fingerprint"):
                    record.pop(word, None)
    change_state(layout, change)


def start(layout: Layout, key: str) -> None:
    """Allow the first commit to the repository `key`."""
    def change(state):
        record = state.setdefault(key, {})
        record["start"] = True
        for word in ("fingerprint", "retry", "push_retry", "blocked", "blocked_base", "refusal_retry"):
            record.pop(word, None)
    with repository_lock(layout, key, LOCK_WAIT_SECONDS):
        change_state(layout, change)


def by_repository(specs: List[Spec]) -> Dict[str, Tuple[str, List[Spec]]]:
    found: Dict[str, Tuple[str, List[Spec]]] = {}
    for spec in sorted(specs, key=lambda s: s.key):
        for repository in spec.repositories:
            found.setdefault(repository.casefold(), (repository, []))[1].append(spec)
    return found


def checkout_of(machine, repository: str, origins: dict) -> Tuple[Optional[Path], str]:
    """(the main checkout to work in, why there is none)."""
    for main in project_skills.main_checkouts(machine, [repository], origins):
        pushes = _git(main.root, "remote", "get-url", "--push", "--all", "origin").stdout.decode("utf-8", "replace").splitlines()
        fetches = _git(main.root, "remote", "get-url", "--all", "origin").stdout.decode("utf-8", "replace").splitlines()
        if pushes != fetches:
            return None, "origin pushes to another address than it fetches from"
        return main.root, ""
    return None, "no main checkout of it is in this computer's projects folder"


# ------------------------------------------------------------------------------------ a sync

def _plan_path(layout: Layout) -> Path:
    return layout.state / "mirror-plan.json"


def write_plan(layout: Layout, specs: List[Spec], paused: Dict[str, str]) -> None:
    """Record what the last sync decided, under the sync lock. The pushes, which run without it, go by this record."""
    if specs or _plan_path(layout).exists() or _state_path(layout).exists():
        data = {"specs": [asdict(spec) for spec in specs], "paused": paused}
        atomic_write(_plan_path(layout), (json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8"))


class PlanUnreadable(Exception):
    """The plan file is there and this version cannot read all of it, such as a field a newer version wrote."""


def read_plan(layout: Layout) -> Optional[Tuple[List[Spec], Dict[str, str]]]:
    """(the mirrors, why any of them waits) as the last sync left them; None when there is no plan, as after an uninstall.

    Raises PlanUnreadable rather than guess: an unknown field may be a limit. The next sync writes the file again.
    """
    content = read_or_none(_plan_path(layout))
    if content is None:
        return None
    try:
        data = json.loads(content.decode("utf-8"))
        if set(data) != {"specs", "paused"}:
            raise PlanUnreadable("unknown entries")
        specs = [Spec(**{key: tuple(value) if isinstance(value, list) else value for key, value in entry.items()}) for entry in data["specs"]]
        return specs, dict(data["paused"])
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError) as error:
        raise PlanUnreadable(str(error)) from None


def forget_plan(layout: Layout) -> None:
    try:
        _plan_path(layout).unlink()
    except FileNotFoundError:
        pass


def _named_now(layout: Layout) -> Optional[Dict[str, Tuple[str, List[Spec]]]]:
    plan = read_plan(layout)
    return None if plan is None else by_repository(plan[0])


def _still_planned(layout: Layout, key: str) -> bool:
    try:
        named = _named_now(layout)
    except PlanUnreadable:
        return False
    return named is not None and key in named


def run(engine) -> None:
    """Bring every mirrored repository up to date. A failure in one is reported and leaves the others to run.

    A repository another run is working on is skipped. Another sync may change the configuration, or an uninstall may
    run, while this one pushes, so the plan is read again before each repository. A plan that cannot be read stops the
    run and nothing is cleaned up.
    """
    try:
        _run_planned(engine)
    except PlanUnreadable:
        pass


def _run_planned(engine) -> None:
    layout, alerts = engine.layout, engine.alerts
    for alert in alerts.open():
        if alert.get("key", "").startswith("mirror-edited:") and time.time() - alert.get("since", alert.get("time", 0)) > NOTICE_SECONDS:
            alerts.close(alert["key"])
    origins: dict = {}
    for key in list(_named_now(layout) or ()):
        try:
            with repository_lock(layout, key):
                plan = read_plan(layout)
                if plan is None:
                    return
                named = by_repository(plan[0])
                if key not in named:
                    continue
                (repository, mine), paused = named[key], plan[1]
                record = load_state(layout).get(key, {})
                record.update(repository=repository, mirrors=[spec.key for spec in mine])
                record.pop("waiting", None)   # Why the last run could not finish; this run says so again if it still cannot.
                waiting = [paused[spec.key] for spec in mine if spec.key in paused]
                if waiting:
                    record["waiting"] = waiting[0]   # Running another version of a mirror would undo the newer one's copies, so all wait.
                else:
                    try:
                        _one(engine, key, repository, mine, record, origins)
                    except Exception as error:  # noqa: BLE001 -- one repository's failure must never fail the sync.
                        record["waiting"] = redact(str(error))[:600]
                        alerts.raise_(f"mirror:{key}", f"agent-kit-sync could not update the copies in {repository}: {record['waiting']}{gitops.retry_note(error)}",
                                      "agent-kit-sync status", repository=repository, root=str(record.get("root") or ""))
                if _named_now(layout) is None:
                    _clean_checkout(layout, key, record)   # Uninstalled during the push.
                    return
                change_state(layout, lambda state: state.__setitem__(key, record))
        except LockBusy:
            continue
    for key in load_state(layout):
        named = _named_now(layout)
        if named is not None and key not in named:
            _drop(engine, key)


def _drop(engine, key: str) -> None:
    """No mirror runs for this repository any more. The committed files stay; what this tool added to the checkout goes."""
    try:
        with repository_lock(engine.layout, key):
            named = _named_now(engine.layout)
            if named is None or key in named:
                return
            record = load_state(engine.layout).get(key, {})
            _clean_checkout(engine.layout, key, record)
            _close(engine.alerts, key)

            def change(state):
                if record.get("start"):
                    state[key] = {"start": True}   # Asked for, and not yet seen on the branch.
                else:
                    state.pop(key, None)
            change_state(engine.layout, change)
    except LockBusy:
        pass


def _clean_checkout(layout: Layout, key: str, record: dict) -> None:
    root = record.get("root")
    if root and (Path(root) / ".git").is_dir():
        try:
            mirror_push.remove_stale(layout, key, Path(root))
            forget_fetched(Path(root))
        except (gitops.GitError, OSError):
            pass


def cleanup(layout: Layout) -> None:
    """Remove the private refs and temporary worktrees from every mirrored checkout, before an uninstall."""
    for key, record in load_state(layout).items():
        try:
            with repository_lock(layout, key, 5):   # One being pushed is skipped: that push cleans up when it ends.
                _clean_checkout(layout, key, record)
        except LockBusy:
            pass


def _close(alerts, key: str) -> None:
    for kind in ("mirror", "mirror-start", "mirror-loop", "mirror-cap"):
        alerts.close(f"{kind}:{key}")


def _later(record: dict, why: str, before: Optional[int] = None) -> None:
    """Try again, after a delay that doubles with each failure in a row. `before` counts the earlier ones."""
    failures = (record.get("retry", {}).get("failures", 0) if before is None else before) + 1
    record["retry"] = {"failures": failures, "after": time.time() + min(FIRST_DELAY * 2 ** (failures - 1), MAX_DELAY), "why": why}
    record["waiting"] = why


def _later_push(record: dict, why: str, seen: str) -> None:
    """`_later` for a failed push. A successful fetch ends the wait, so pushes are counted apart from it, until one
    lands, nothing is left to push, or the folders change (`seen`)."""
    last = record.get("push_retry", {})
    _later(record, why, last["failures"] if last.get("seen") == seen else 0)
    record["push_retry"] = {"failures": record["retry"]["failures"], "seen": seen}
    # Folders changed back to the last handled state must be read again, so that the alert about this push is closed.
    record.pop("fingerprint", None)


def _record_refusal(record: dict, seen: str, base: str, reason: str) -> None:
    """Record a refused push with the branch commit it failed on and bounded exponential backoff for retries."""
    previous = record.get("refusal_retry") if isinstance(record.get("refusal_retry"), dict) else {}
    if previous.get("seen") == seen:
        prev_failures = previous.get("failures")
        if not isinstance(prev_failures, int) or isinstance(prev_failures, bool):
            prev_failures = 0
        failures = prev_failures + 1
        delay = min(FIRST_DELAY * 2 ** (failures - 1), MAX_DELAY)
        record["refusal_retry"] = {"seen": seen, "failures": failures, "after": time.time() + delay}
    else:
        # The first branch advance after a refusal retries right away (for example, right after merging a hook fix).
        # Repeat refusals for the same watched folders back off from FIRST_DELAY up to MAX_DELAY so unrelated merges
        # never hammer a slow or still-broken pre-push hook.
        record["refusal_retry"] = {"seen": seen, "failures": 0, "after": 0}
    record.update(fingerprint=seen, blocked=reason, blocked_base=base, note="the push was refused")


def _refresh(engine, key: str, repository: str, root: Path, record: dict) -> Optional[str]:
    """Ask origin for its primary branch and fetch it. The branch, or None when it could not be had."""
    status, answer = ask_primary(root)
    primary = answer
    if status == "ok":
        status, answer = fetch_primary(root, primary)
    if status == "ok":
        record.update(primary=primary, last_fetch=time.time())
        record.pop("retry", None)
        return primary
    if status == "offline":
        _later(record, "could not fetch, as when offline: " + answer)
        return None
    record["waiting"] = "could not fetch: " + answer
    engine.alerts.raise_(f"mirror:{key}", f"agent-kit-sync could not fetch {repository}: {answer}", "agent-kit-sync status",
                         repository=repository, root=str(root))
    return None


def _one(engine, key: str, repository: str, specs: List[Spec], record: dict, origins: dict) -> None:
    layout, alerts, alert = engine.layout, engine.alerts, f"mirror:{key}"
    root, why = checkout_of(engine.machine, repository, origins)
    if root is None:
        record["waiting"] = why
        return
    record["root"] = str(root)
    mirror_push.remove_stale(layout, key, root)
    retry = record.get("retry")
    if retry and time.time() < retry["after"]:
        record["waiting"] = retry["why"]
        return
    primary = record.get("primary", "")
    fetch = not primary or not engine.throttle_fetch or time.time() - record.get("last_fetch", 0) >= 60
    lost = 0
    while lost < ATTEMPTS:
        fresh = fetch
        if fetch:
            primary = _refresh(engine, key, repository, root, record)
            if primary is None:
                return
        base = _base(root, PRIVATE + primary)
        if base is None:
            if fresh:
                record["waiting"] = f"{primary} could not be read after fetching it"
                return
            fetch = True
            continue
        seen = fingerprint(root, base, specs)
        if isinstance(record.get("refusal_retry"), dict) and record["refusal_retry"].get("seen") != seen:
            record.pop("refusal_retry", None)
        if record.get("fingerprint") == seen:
            # A refused push stays idle on the same branch commit; legacy push refusals lack blocked_base and retry once
            # after upgrade, while local hook mapping refusals use note="nothing was pushed" and stay blocked until repair.
            blocked_base = record.get("blocked_base")
            legacy_refusal = not blocked_base and record.get("note") == "the push was refused"
            can_retry_refusal = bool(record.get("blocked")) and ((bool(blocked_base) and base != blocked_base) or legacy_refusal)
            if not can_retry_refusal:
                return
            refusal_retry = record.get("refusal_retry") if isinstance(record.get("refusal_retry"), dict) else {}
            after = refusal_retry.get("after", 0)
            if not isinstance(after, (int, float)) or isinstance(after, bool):
                after = 0
            if refusal_retry.get("seen") == seen and time.time() < after:
                record["waiting"] = "the push was refused; waiting before trying the updated branch again"
                return
            # Clear the cached fingerprint before retrying so an early exit, race exhaustion, or exception cannot silence future syncs.
            for word in ("fingerprint", "note", "blocked", "blocked_base"):
                record.pop(word, None)
        result = read_branch(root, base, specs)
        record["skipped"] = result.skipped   # `copies` changes only once the branch holds them.
        record.pop("note", None)
        record.pop("blocked", None)
        record.pop("blocked_base", None)
        if result.problem:
            record.pop("refusal_retry", None)
            record.update(note=result.problem, fingerprint=seen)
            alerts.raise_(alert, f"agent-kit-sync: {repository}: {result.problem}", "agent-kit-sync status",
                          repository=repository, root=str(root))
            return
        if result.started:
            record.pop("start", None)
            alerts.close(f"mirror-start:{key}")
        needed = bool(result.changes) or result.manifest is not None
        if not result.started and not record.get("start"):
            record.pop("refusal_retry", None)
            record.update(copies=[], fingerprint=seen)
            if needed:
                record["note"] = "waits for its first start"
                alerts.raise_(f"mirror-start:{key}", f"agent-kit-sync has copies for {repository} and commits none until you start it. "
                              "See them with agent-kit-sync mirrors --dry-run. Once the user approves them, run agent-kit-sync mirrors "
                              f"--start {repository}, which commits and pushes.", "agent-kit-sync mirrors --dry-run", waiting=True,
                              repository=repository, root=str(root))
            return
        if not needed:
            record.update(copies=result.copies)
            if not result.again:
                record["fingerprint"] = seen
            record.pop("stopped", None)
            record.pop("push_retry", None)
            record.pop("blocked_base", None)
            record.pop("refusal_retry", None)
            _close(alerts, key)
            return
        if not fresh:
            fetch = True     # Ask the server what it holds now, right before building on it.
            continue
        if _held_back(engine, key, repository, specs, root, base, seen, result, record):
            return
        author = identity(root, engine.machine.git_identity)
        if author is None:
            record["waiting"] = "there is no Git identity to commit with"
            alerts.raise_(alert, f"agent-kit-sync has copies to commit in {repository} but no author name and email. Set them in that repository's Git "
                                 "configuration or under [git_identity] in machine.toml.", "agent-kit-sync status",
                          repository=repository, root=str(root))
            return
        commit = make_commit(layout, root, base, result, commit_message(result, specs), author)
        if commit is None:
            record.update(copies=result.copies, fingerprint=seen)
            record.pop("push_retry", None)
            record.pop("blocked_base", None)
            record.pop("refusal_retry", None)
            _close(alerts, key)
            return
        if not _still_planned(layout, key):
            return    # Uninstalled or removed from the config while this ran.
        with mirror_push.pushing_from(layout, key, root, commit) as where:
            options, unhooked = mirror_push.map_hooks(layout, root, where)
            if unhooked:
                why = (f"this checkout has a pre-push hook that the temporary worktree would not run, because {unhooked}. "
                       "Commit the hooks folder, or have Git ignore a generated one, then run agent-kit-sync repair.")
                record.pop("blocked_base", None)
                record.pop("refusal_retry", None)
                record.update(fingerprint=seen, blocked=why, note="nothing was pushed")
                alerts.raise_(alert, f"agent-kit-sync did not push copies to {repository}: {why}", "agent-kit-sync repair",
                              repository=repository, root=str(root))
                return
            hooked = mirror_push.active_hook(where, options)
            _advance_tracking(root, primary, base)
            outcome, reason = push(where, commit, primary, options)
        if outcome == "pushed":
            _pushed(engine, key, repository, specs, root, base, commit, seen, primary, result, record)
            return
        if outcome == "offline":
            _later_push(record, "could not push, as when offline: " + reason, seen)
            if hooked and "did not finish" in reason:
                alerts.raise_(alert, f"agent-kit-sync: the push to {repository} did not finish within {PUSH_TIMEOUT // 60} minutes, which its pre-push hook "
                                     "may be taking. It tries again later.", "agent-kit-sync repair",
                              repository=repository, root=str(root))
            return
        if outcome == "refused":
            _record_refusal(record, seen, base, reason)
            alerts.raise_(alert, f"agent-kit-sync could not push copies to {primary} of {repository}. It tries again when {primary} updates, "
                                 f"when the agents or skills there change, or after agent-kit-sync repair. The push ended with:\n{reason}",
                          "agent-kit-sync repair", repository=repository, root=str(root))
            return
        lost += 1
        fetch = True   # Another push landed first: fetch it and build again.
    record["waiting"] = "other pushes kept landing first; the next sync tries again"


def _held_back(engine, key, repository, specs, root, base, seen, result, record) -> bool:
    """Whether loop protection keeps this correction from being made: the branch is back in a state this computer already
    corrected with no source changed since, or the day's commits are used up."""
    alerts = engine.alerts
    definition = _specs_digest(specs)
    if record.get("definition") != definition:
        record.update(definition=definition)
        record.pop("stopped", None)
        record.pop("corrected", None)
    generated = set(record.get("written", ())) | set(result.copies) | set(result.removed)
    source = source_commit(root, base, generated)
    if record.get("stopped") is not None:
        if record["stopped"] == source:
            record["waiting"] = "stopped, because its copies were put back"
            return True
        record.pop("stopped")
        record.pop("corrected", None)
        alerts.close(f"mirror-loop:{key}")
    if f"{seen}:{source}" in record.get("corrected", ()):
        record["stopped"] = source
        record["waiting"] = "stopped, because its copies were put back"
        alerts.raise_(f"mirror-loop:{key}", f"agent-kit-sync stopped updating the copies in {repository}: its branch is back in a state this computer "
                      "already corrected, so something else is putting it back, such as another computer with another version of this tool. It starts "
                      "again when an agent or skill there changes, or after agent-kit-sync repair.", "agent-kit-sync repair",
                      repository=repository, root=str(root))
        return True
    record["commits"] = [at for at in record.get("commits", ()) if time.time() - at < DAY_SECONDS]
    if len(record["commits"]) >= COMMITS_PER_DAY:
        record["waiting"] = f"reached {COMMITS_PER_DAY} commits in a day"
        alerts.raise_(f"mirror-cap:{key}", f"agent-kit-sync made {COMMITS_PER_DAY} commits to {repository} within a day and makes no more until a day has "
                      "passed or you run agent-kit-sync repair.", "agent-kit-sync repair",
                      repository=repository, root=str(root))
        return True
    record["correcting"] = f"{seen}:{source}"
    return False


def _pushed(engine, key, repository, specs, root, base, commit, seen, primary, result, record) -> None:
    alerts = engine.alerts
    record.update(copies=result.copies)
    record.pop("start", None)   # The manifest on the branch says it from now on.
    _git(root, "update-ref", PRIVATE + primary, commit)   # What origin holds now, so the next run need not fetch to know it.
    record["corrected"] = (record.get("corrected", []) + [record.pop("correcting")])[-HISTORY:]
    record["written"] = sorted(set(record.get("written", ())) | set(result.added) | set(result.updated) | set(result.removed))
    record["commits"] = record.get("commits", []) + [time.time()]
    for word in ("retry", "push_retry", "blocked", "blocked_base", "refusal_retry"):
        record.pop(word, None)
    if result.again:
        record.pop("fingerprint", None)
    else:
        record["fingerprint"] = fingerprint(root, commit, specs)
    _close(alerts, key)
    engine.report.notes.append(f"Pushed copies of {repository}'s agents and skills to {primary}.")
    for path in result.released:
        alerts.raise_(f"mirror-edited:{key}:{path}", f"{path} in {repository} was edited, so agent-kit-sync now treats it as written by hand "
                                                    "and will not update or delete it.", "agent-kit-sync status",
                      repository=repository, root=str(root))


# ------------------------------------------------------------------------------------ status and dry run

def report(layout: Layout, specs: List[Spec]) -> List[str]:
    """What `status` says about each mirror: its repositories, the copies it maintains, and what it left out and why."""
    state = load_state(layout)
    lines = []
    for spec in sorted(specs, key=lambda s: s.key):
        lines.append(f"Mirror {spec.key}: {', '.join(spec.repositories)}; apps: {', '.join(spec.apps) or 'none'}")
        for repository in spec.repositories:
            record = state.get(repository.casefold(), {})
            copies = record.get("copies", [])
            lines.append(f"  {repository}: {len(copies)} generated file(s)" + (f" on {record['primary']}" if record.get("primary") else ""))
            lines.extend(f"    copy: {path}" for path in copies)
            lines.extend(f"    skipped {item}: {reason}" for item, reason in record.get("skipped", []))
            lines.extend(f"    {record[word]}" for word in ("note", "waiting") if record.get(word))
            if record.get("blocked"):
                lines.append(f"    refused: {record['blocked']}")
    return lines


def dry_run(layout: Layout, machine, specs: List[Spec], say: Callable[[str], None]) -> int:
    """Print what a sync would commit from each repository's last fetched primary branch. Writes and pushes nothing."""
    import difflib
    state, origins, failed = load_state(layout), {}, 0
    repositories = by_repository(specs)
    if not repositories:
        say("No project mirror applies on this computer.")
    for key, (repository, mine) in repositories.items():
        try:
            root, why = checkout_of(machine, repository, origins)
            if root is None:
                say(f"{repository}: {why}")
                continue
            primary = state.get(key, {}).get("primary", "")
            if not primary:
                head = _git(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False)
                primary = head.stdout.decode("utf-8", "replace").strip().partition("/")[2]
            base = primary and (_base(root, PRIVATE + primary) or _base(root, "refs/remotes/origin/" + primary))
            if not base:
                say(f"{repository}: its primary branch has not been fetched, so run a sync first.")
                continue
            result = read_branch(root, base, mine)
            say(f"{repository}: origin/{primary} at {base[:12]}, as last fetched")
            if result.problem:
                say(f"  {result.problem}")
                continue
            for item, reason in result.skipped:
                say(f"  skipped {item}: {reason}")
            if not result.changes and result.manifest is None:
                say("  nothing to commit")
                continue
            say("Commit message:")
            say(redact(commit_message(result, mine)).rstrip("\n"))
            files = _listing(_git(root, "ls-tree", "-r", "-z", base, "--", *top_folders()).stdout)
            changes = dict(result.changes)
            if result.manifest is not None:
                changes[MANIFEST] = ("100644", "", result.manifest) if result.manifest else None
            for path, change in sorted(changes.items()):
                old = _read_blobs(root, [files[path][1]])[files[path][1]] if path in files else b""
                new = b"" if change is None else change[2] if change[2] is not None else _read_blobs(root, [change[1]])[change[1]]
                say(f"--- {path}: {'delete' if change is None else 'update' if path in files else 'add'} (mode {change[0] if change else files[path][0]})")
                try:
                    diff = difflib.unified_diff(old.decode("utf-8").splitlines(), new.decode("utf-8").splitlines(), "before", "after", lineterm="")
                    for line in diff:
                        say(line)
                except UnicodeDecodeError:
                    say(f"(binary, {len(new):,} bytes)")
        except (gitops.GitError, OSError, ValueError) as error:
            say(f"{repository}: {redact(str(error))}")
            failed = 1
    return failed
