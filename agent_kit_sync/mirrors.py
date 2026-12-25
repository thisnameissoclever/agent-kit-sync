"""Make a repository's own subagents and skills available to every app, by committing generated copies.

A [[project_mirrors]] item names repositories. For each one with a main checkout on this machine, a sync reads the primary
branch as `origin` holds it (never a working folder), builds the copies each app is missing, and pushes one commit to that
branch. It works with Git's plumbing commands and a private index file, so the checkout, its index, its branch, and its
files stay as they are.

A committed manifest (`MANIFEST`) records every generated file with the file it came from and the hash of both. Only a file
the manifest lists, whose committed bytes still have the recorded hash, is ever updated or deleted. A generated file that was
edited leaves the manifest and counts as hand-written from then on. A file the manifest does not list is never touched.

Every computer must produce the same bytes from the same input, so nothing here depends on the machine: the target apps come
from the module's own list, and no {{kit}} placeholder is filled in.

`compute` is pure. It takes what the branch holds and returns the changes. The rest of the module reads the branch, writes
the commit, pushes it, and keeps a small record per repository under the kit's state folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import gitops, project_scope, project_skills, render
from .fsutil import atomic_write, read_or_none, sha256
from .paths import APPS, Layout

MANIFEST = ".agents/agent-kit-sync-copies.json"
# The manifest's format and the way copies are rendered. Raise it when either changes: a tool that knows only an earlier
# number leaves the repository alone, so two versions never rewrite each other's copies.
VERSION = 1
DEFAULT_SKIP_MARKER = "[skip ci]"
KINDS = ("agents", "skills")
FETCH_TIMEOUT = 20      # Seconds. Being offline must not hold up a sync.
PUSH_TIMEOUT = 600      # A pre-push hook can run a repository's checks.
ATTEMPTS = 3
NOTICE_SECONDS = 24 * 3600

# The folders a subagent or skill is copied from, in order of preference.
AGENT_SOURCES = (".claude/agents", ".agents/agents")
TOML_AGENTS = ".codex/agents"      # Reported, but not copied from in this version.
SKILL_SOURCES = (".claude/skills", ".agents/skills")

# Claude Code's tool names and Antigravity's names for them, all of which dispatch.APP_TOOLS lists.
ANTIGRAVITY_TOOLS = {
    "Read": ("view_file", "read_file"), "Grep": ("grep_search",), "Glob": ("find_by_name", "list_dir"), "Bash": ("run_command",),
    "Edit": ("replace_file_content", "multi_replace_file_content"), "Write": ("write_to_file",),
    "WebFetch": ("read_url_content",), "WebSearch": ("search_web",),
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

@dataclass(frozen=True)
class Agent:
    """A repository's subagent definition, reduced to what every app understands."""

    name_line: str
    description_line: str
    tools: Optional[Tuple[str, ...]]       # Claude Code's names; None means every tool.
    unknown: Tuple[str, ...]               # tools with no Claude Code name, from an Antigravity source
    disallowed: Tuple[str, ...]
    body: str

    def can_edit(self) -> bool:
        if self.tools is None:
            return not {"Edit", "Write"} <= set(self.disallowed)
        return any(tool.split("(", 1)[0] in EDITING_TOOLS for tool in self.tools)


def _list_value(lines: List[str]) -> List[str]:
    """The items of a header field written as `a, b`, `[a, b]`, or a block of `- a` lines."""
    head = render.FRONT_KEY.match(lines[0]).group(2).strip()
    if head:
        if head.startswith("["):
            head = head.strip("[]")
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
        found = [line.strip()[1:] for line in lines[1:] if line.strip().startswith("-")]
    return [text for text in (part.strip().strip("\"'").strip() for part in found) if text]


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
    fields = {key: lines[first:after] for key, first, after in render.front_entries(lines, start, end)}
    if "name" not in fields or "description" not in fields:
        raise Unrenderable("its header needs both name and description")
    tools, unknown = None, []
    listed = fields.get("tools") or fields.get("antigravity.tools") or fields.get("claude.tools")
    if listed:
        from .antigravity import TOOL_NAMES
        names = _list_value(listed)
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
    return Agent(_one_line("name", fields["name"]), _one_line("description", fields["description"]), tools, tuple(unknown), disallowed,
                 "".join(lines[end + 1:]))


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


def _claude_copy(agent: Agent) -> str:
    tools = _known_tools(agent)
    extra = [] if tools is None else [f"claude.tools: {tools}"]
    if agent.disallowed:
        extra.append(f"claude.disallowedTools: {', '.join(agent.disallowed)}")
    return render.render_agent_md(_canonical(agent, extra), "claude", _no_values()).text


def _cursor_copy(agent: Agent) -> str:
    extra = [] if agent.can_edit() else ["cursor.readonly: true"]
    return render.render_agent_md(_canonical(agent, extra), "cursor", _no_values()).text


def _codex_copy(agent: Agent) -> str:
    sandbox = "workspace-write" if agent.can_edit() else "read-only"
    return render.render_agent_codex(_canonical(agent, [f"codex.sandbox_mode: {sandbox}"]), _no_values())


def _antigravity_copy(agent: Agent) -> str:
    wanted = list(ANTIGRAVITY_TOOLS) if agent.tools is None else list(agent.tools)
    refused = set(agent.disallowed)
    names = [name for tool in wanted if tool not in refused for name in ANTIGRAVITY_TOOLS.get("Edit" if tool == "MultiEdit" else tool, ())]
    names = list(dict.fromkeys(names))
    if not names:
        raise Unrenderable("none of its tools has an Antigravity name")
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


TARGETS: Dict[str, Target] = {
    "claude": Target(".claude/agents", ".md", _claude_copy, ".claude/skills"),
    "codex": Target(".codex/agents", ".toml", _codex_copy, ".agents/skills"),
    "antigravity": Target(".agents/agents", ".md", _antigravity_copy, ".agents/skills"),
    "cursor": Target(".cursor/agents", ".md", _cursor_copy, ".agents/skills", also_reads=("claude", "codex")),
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


def compute(specs: List[Spec], files: Dict[str, Tuple[str, str]], blob: Callable[[str], bytes], known_keys) -> Result:
    """The changes that bring one repository's primary branch up to date.

    `files` maps every path under the app folders to (mode, blob id), `blob` reads a blob, and `known_keys` holds the keys of
    every mirror the configuration names, including those this computer does not run.
    """
    result = Result()
    specs = sorted(specs, key=lambda spec: spec.key)
    active = {spec.key for spec in specs}
    held = files.get(MANIFEST)
    recorded, result.problem = read_manifest(blob(held[1]) if held and _regular(held[0]) else None)
    if held and not _regular(held[0]):
        result.problem = f"{MANIFEST} is not a regular file, so nothing was copied."
    if result.problem:
        return result

    owned: Dict[str, dict] = {}
    entries: Dict[str, dict] = {}       # the manifest as it will be
    for path, entry in recorded.items():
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
    hand = set(files) - set(owned)
    desired: Dict[str, Tuple[str, str, Optional[bytes], dict]] = {}   # path: (mode, blob id, new bytes, manifest entry)
    keep: set = set()                                                 # owned copies of a source that cannot be rendered now

    def skip(item: str, reason: str) -> None:
        if (item, reason) not in result.skipped:
            result.skipped.append((item, reason))

    def want(spec: Spec, path: str, mode: str, ident: str, data: Optional[bytes], source: str, source_hash: str, copy_hash: str) -> None:
        desired.setdefault(path, (mode, ident, data, {"mirror": spec.key, "source": source, "source_hash": source_hash, "copy_hash": copy_hash}))

    _agents(specs, files, blob, hand, owned, active, known_keys, desired, keep, want, skip)
    _skills(specs, files, blob, hand, owned, entries, result, keep, want, skip)

    for path, entry in owned.items():
        if path not in entries:
            continue    # released above, with its folder
        owner = entry.get("mirror")
        if owner not in active and owner in known_keys:
            desired.pop(path, None)   # Another mirror's copy, which this computer does not run.
            continue
        if path in desired:
            mode, ident, data, fresh = desired.pop(path)
            content = data if data is not None else blob(ident)
            if content != blob(files[path][1]) or mode != files[path][0]:
                result.changes[path] = (mode, "" if data is not None else ident, data)
                result.updated.append(path)
            entries[path] = fresh
        elif owner in active and path not in keep:
            result.changes[path] = None
            result.removed.append(path)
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
    new = manifest_bytes(entries) if entries else b""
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


def _agents(specs, files, blob, hand, owned, active, known_keys, desired, keep, want, skip) -> None:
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
            if path in hand:
                continue
            others = [f"{TARGETS[a].agents}/{name}{TARGETS[a].suffix}" for a in target.also_reads]
            if any(other in hand or other in desired or (other in owned and owned[other].get("mirror") not in active and owned[other].get("mirror") in known_keys)
                   for other in others):
                continue
            if agent is None:
                skip(item, broken)
                keep.add(path)
                continue
            try:
                data = target.render(agent).encode("utf-8")
            except (Unrenderable, render.RenderError) as error:
                skip(item, f"no copy for {app}: {error}")
                keep.add(path)
                continue
            want(spec, path, "100644", "", data, source, sha256(blob(files[source][1])), sha256(data))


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
        for spec in specs:
            if "skills" in spec.kinds:
                for app in spec.apps:
                    if not spec.excluded(app, "skills", name):
                        wanted.setdefault(TARGETS[app].skills, spec)
        paths = sorted(by_folder[source])
        broken = ""
        if any(not _regular(files[path][0]) for path in paths):
            broken = "it holds a link or a submodule"
        elif any(blob(files[path][1]).startswith(b"version https://git-lfs.github.com/") for path in paths):
            broken = "it holds files stored with Git LFS"
        for folder, spec in sorted(wanted.items()):
            if folder in by_hand:
                continue
            if broken:
                skip(f"skills/{name}", broken)
                keep.update(path for path in owned if path.startswith(f"{folder}/{name}/"))
                continue
            for path in paths:
                mode, ident = files[path]
                digest = sha256(blob(ident))
                want(spec, folder + path[len(source):], mode, ident, None, path, digest, digest)


# ------------------------------------------------------------------------------------ reading the branch

def redact(text: str) -> str:
    """`text` with the sign-in part of any URL, and anything shaped like an access token, replaced."""
    text = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s'\"]*@", r"\1***@", text)
    return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,})", "***", text)


def _git(root: Path, *args: str, env: Optional[dict] = None, data: Optional[bytes] = None, check: bool = True, timeout: int = gitops.LOCAL_TIMEOUT):
    return gitops.run(root, *args, env=env, input_bytes=data, check=check, timeout=timeout, strip_config=True)


def _remote(root: Path, *args: str, timeout: int = FETCH_TIMEOUT):
    """A command that talks to origin, run as the repository configures Git. This tool's own `-c` settings would reach the
    repository's hooks through the environment, so none are passed."""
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


def read_branch(root: Path, base: str, specs: List[Spec], known_keys) -> Result:
    """`compute` for the commit `base`, reading only. Gitlinks and links are listed, so `compute` can refuse them."""
    files = _listing(_git(root, "ls-tree", "-r", "-z", base, "--", *top_folders()).stdout)
    inside = tuple(folder + "/" for folder in watched_folders())
    blobs = _read_blobs(root, [ident for path, (mode, ident) in files.items() if mode != "160000" and (path == MANIFEST or path.startswith(inside))])
    return compute(specs, files, blobs.__getitem__, known_keys)


def fingerprint(root: Path, base: str, specs: List[Spec], known_keys) -> str:
    """What decides the outcome: the trees of the watched folders and the manifest, and the mirrors that read them."""
    trees = _git(root, "ls-tree", "-z", base, "--", *watched_folders(), MANIFEST).stdout
    spec_text = json.dumps([[VERSION, spec.key, spec.kinds, spec.exclude, spec.trailers, spec.skip_marker, spec.apps] for spec in specs]
                           + [sorted(known_keys)], sort_keys=True)
    return sha256(trees + spec_text.encode("utf-8"))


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
    body = [f"Add: {path}" for path in result.added] + [f"Update: {path}" for path in result.updated] + [f"Remove: {path}" for path in result.removed]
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


def push(root: Path, commit: str, primary: str) -> Tuple[str, str]:
    """("pushed" | "behind" | "offline" | "refused", the reason). Never forces and never skips a hook."""
    args = ("push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", "origin", f"{commit}:refs/heads/{primary}")
    try:
        done = _remote(root, *args, timeout=PUSH_TIMEOUT)
    except gitops.GitError as error:
        return "refused", redact(str(error))
    if done.returncode == 0:
        return "pushed", ""
    text = redact(gitops.messages(done))
    refused = [line for line in done.stdout.decode("utf-8", "replace").splitlines() if line.startswith("!\t")]
    races = ("(non-fast-forward)", "(fetch first)", "(stale info)", "cannot lock ref", "incorrect old value", "failed to update ref")
    if any(word in line for line in refused for word in races):
        return "behind", text
    network = ("could not resolve host", "failed to connect", "connection timed out", "network is unreachable", "connection refused", "could not read from remote repository")
    if not refused and any(word in text.lower() for word in network):
        probe = _remote(root, "ls-remote", "--heads", "origin", primary)
        if probe.returncode:
            return "offline", text
    return "refused", (redact("; ".join(refused)) + " " + text.strip()[-600:]).strip()


# ------------------------------------------------------------------------------------ the record per repository

def _state_path(layout: Layout) -> Path:
    return layout.state / "mirrors.json"


def load_state(layout: Layout) -> Dict[str, dict]:
    try:
        data = json.loads((read_or_none(_state_path(layout)) or b"{}").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(layout: Layout, state: Dict[str, dict]) -> None:
    if state or _state_path(layout).exists():
        atomic_write(_state_path(layout), (json.dumps(state, indent=1, sort_keys=True) + "\n").encode("utf-8"))


def unblock(layout: Layout) -> None:
    """Let every repository a push was refused for try again; `repair` calls this."""
    state = load_state(layout)
    for record in state.values():
        if record.pop("blocked", None) is not None:
            record.pop("fingerprint", None)
    save_state(layout, state)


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


def primary_branch(root: Path, known: str, ask: bool) -> str:
    """The branch origin calls its primary one: from origin/HEAD, else as remembered, else by asking the remote once."""
    head = _git(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False)
    prefix = "refs/remotes/origin/"
    text = head.stdout.decode("utf-8", "replace").strip()
    if head.returncode == 0 and text.startswith(prefix):
        return text[len(prefix):]
    if known or not ask:
        return known
    answer = _remote(root, "ls-remote", "--symref", "origin", "HEAD")
    found = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", answer.stdout.decode("utf-8", "replace"), re.MULTILINE)
    return found.group(1) if answer.returncode == 0 and found else ""


def fetch_primary(root: Path, primary: str) -> Tuple[bool, str]:
    """Fetch the one branch, without pruning or tags. (whether it worked, why not)."""
    try:
        done = _remote(root, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-auto-gc", "origin",
                       f"+refs/heads/{primary}:refs/remotes/origin/{primary}")
    except gitops.GitError as error:
        return False, redact(str(error))
    return done.returncode == 0, "" if done.returncode == 0 else redact(gitops.messages(done).strip()[-300:])


def _base(root: Path, primary: str) -> Optional[str]:
    found = _git(root, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{primary}^{{commit}}", check=False)
    return found.stdout.decode("ascii").strip() if found.returncode == 0 else None


# ------------------------------------------------------------------------------------ a sync

def run(engine, specs: List[Spec], paused: Dict[str, str], known_keys) -> None:
    """Bring every mirrored repository up to date. A failure in one is reported and leaves the others to run."""
    layout, alerts = engine.layout, engine.alerts
    state = load_state(layout)
    for alert in alerts.open():
        if alert.get("key", "").startswith("mirror-edited:") and time.time() - alert.get("since", alert.get("time", 0)) > NOTICE_SECONDS:
            alerts.close(alert["key"])
    repositories = by_repository(specs)
    origins: dict = {}
    for key, (repository, mine) in repositories.items():
        record = state.setdefault(key, {})
        record.update(repository=repository, mirrors=[spec.key for spec in mine])
        record.pop("waiting", None)   # Why the last run could not finish; this run says so again if it still cannot.
        waiting = [paused[spec.key] for spec in mine if spec.key in paused]
        if waiting:
            record["waiting"] = waiting[0]   # Running an older version of a mirror would undo the newer one's copies, so all wait.
            continue
        try:
            _one(engine, key, repository, mine, record, known_keys, origins)
        except Exception as error:  # noqa: BLE001 -- one repository's failure must never fail the sync.
            record["waiting"] = redact(str(error))[:600]
            alerts.raise_(f"mirror:{key}", f"agent-kit-sync could not update the copies in {repository}: {record['waiting']}", "agent-kit-sync status")
        save_state(layout, state)
    for key in list(state):
        if key not in repositories:
            del state[key]   # No mirror runs for it any more. The committed files stay.
            alerts.close(f"mirror:{key}")
    save_state(layout, state)


def _one(engine, key: str, repository: str, specs: List[Spec], record: dict, known_keys, origins: dict) -> None:
    alerts, alert = engine.alerts, f"mirror:{key}"
    root, why = checkout_of(engine.machine, repository, origins)
    if root is None:
        record["waiting"] = why
        return
    primary = primary_branch(root, record.get("primary", ""), True)
    if not primary:
        record["waiting"] = "origin's primary branch is unknown and the remote could not be asked"
        return
    record["primary"] = primary
    fetch = not engine.throttle_fetch or time.time() - record.get("last_fetch", 0) >= 60
    for _attempt in range(ATTEMPTS):
        if fetch:
            fetched, why = fetch_primary(root, primary)
            if not fetched:
                record["waiting"] = "could not fetch, as when offline: " + why
                return
            record["last_fetch"] = time.time()
        base = _base(root, primary)
        if base is None:
            record["waiting"] = f"origin/{primary} has not been fetched yet"
            return
        seen = fingerprint(root, base, specs, known_keys)
        if record.get("fingerprint") == seen:
            return
        result = read_branch(root, base, specs, known_keys)
        record["skipped"] = result.skipped   # `copies` changes only once the branch holds them.
        record.pop("note", None)
        record.pop("blocked", None)
        if result.problem:
            record.update(note=result.problem, fingerprint=seen)
            alerts.raise_(alert, f"agent-kit-sync: {repository}: {result.problem}", "agent-kit-sync status")
            return
        if not result.changes and result.manifest is None:
            record.update(copies=result.copies, fingerprint=seen)
            alerts.close(alert)
            return
        author = identity(root, engine.machine.git_identity)
        if author is None:
            record["waiting"] = "there is no Git identity to commit with"
            alerts.raise_(alert, f"agent-kit-sync has copies to commit in {repository} but no author name and email. Set them in that repository's Git "
                                 "configuration or under [git_identity] in machine.toml.", "agent-kit-sync status")
            return
        commit = make_commit(engine.layout, root, base, result, commit_message(result, specs), author)
        if commit is None:
            record.update(copies=result.copies, fingerprint=seen)
            return
        outcome, reason = push(root, commit, primary)
        if outcome == "pushed":
            record.update(copies=result.copies, fingerprint=fingerprint(root, commit, specs, known_keys))
            alerts.close(alert)
            engine.report.notes.append(f"Pushed copies of {repository}'s agents and skills to {primary}.")
            for path in result.released:
                alerts.raise_(f"mirror-edited:{key}:{path}", f"{path} in {repository} was edited, so agent-kit-sync now treats it as written by hand "
                                                            "and will not update or delete it.", "agent-kit-sync status")
            return
        if outcome == "offline":
            record["waiting"] = "could not push, as when offline"
            return
        if outcome == "refused":
            record.update(fingerprint=seen, blocked=reason[:800], note="the push was refused")
            alerts.raise_(alert, f"agent-kit-sync could not push copies to {primary} of {repository}: {reason[:500]} It tries again when the agents or "
                                 "skills there change, or after agent-kit-sync repair.", "agent-kit-sync status")
            return
        fetch = True   # Another push landed first: fetch it and build again.
    record["waiting"] = "other pushes kept landing first; the next sync tries again"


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


def dry_run(layout: Layout, machine, specs: List[Spec], known_keys, say: Callable[[str], None]) -> int:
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
            primary = primary_branch(root, state.get(key, {}).get("primary", ""), False)
            base = _base(root, primary) if primary else None
            if base is None:
                say(f"{repository}: its primary branch has not been fetched, so run a sync first.")
                continue
            result = read_branch(root, base, mine, known_keys)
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
