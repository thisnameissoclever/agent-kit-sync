"""Working out every installed copy, section block, and setting this machine should have."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

from . import gitops, project_scope, render
from . import kiro_agents
from .mcp_sync import MCP_APPS, McpSpec
from .model import Inventory, Item, Machine, Module, module_applies
from .paths import Layout, antigravity_plugin_dir, os_name
from .tree import Tree

INSTRUCTION_FILES = {"claude": "CLAUDE.md", "codex": "AGENTS.md"}
SETTINGS_FILES = {"claude": "settings.json", "codex": "config.toml"}
CODE_SUFFIXES = (".py", ".sh", ".ps1", ".bat", ".cmd", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl")
CODE_SETTING_ROOTS = ("hooks", "permissions", "env", "apiKeyHelper", "mcp_servers", "mcpServers", "sandbox_mode", "approval_policy", "shell_environment_policy")
KNOWN_TEXT_SETTINGS = ("model", "model_reasoning_effort", "theme", "outputStyle", "effortLevel", "autoUpdatesChannel", "tui")


@dataclass
class Copy:
    """One file the tool writes, rendered from one source file of an item."""

    key: str                 # stable identifier: app|module/item|relative path
    app: str                 # app it is for, or "kit" for files under installed/
    module: str
    item: str
    kind: str                # skill, agent, hook, file
    path: Path               # destination on this machine
    source_rel: str          # source file, relative to the module folder
    data: bytes              # rendered bytes
    executable: bool
    render_kind: str         # copy, text, agent-md, agent-codex, agent-kiro
    code: bool
    local: bool              # from a local module, which never syncs
    fixed_place: bool = False  # a file kept at a fixed place under the projects folder, not under installed/
    project_root: Optional[Path] = None  # checkout holding a project skill or subagent
    main_root: Optional[Path] = None     # the main checkout of that repository; differs from project_root in a linked worktree
    scoped: bool = False       # an installed copy of a section meant for named repositories; see Planner._scoped_section
    projects: Tuple[str, ...] = ()   # for a scoped copy, the repositories its section names; the startup hook matches a session against them


@dataclass
class SectionBlock:
    app: str
    key: str                 # module/section
    module: str
    item: str
    source_rel: str
    content: str
    local: bool


@dataclass
class ScopedDecision:
    """What planning decided for one scoped section, whether or not it installs a copy."""

    key: str                 # module/section
    module: str
    projects: List[str]      # the repositories it names
    present: List[str]       # the ones that qualify
    installed: bool
    reason: str              # in plain words: what it installs for, or why it installs nowhere
    earlier: bool = False    # an older global version, kept out because the machine accepted the scope


@dataclass
class SettingWrite:
    app: str
    key: str                 # dotted key
    item_key: str            # module/item
    value: object
    mode: str
    code: bool
    local: bool


@dataclass
class HookSpec:
    module: str
    name: str
    path: Path               # installed hook file
    events: List[str]
    tools: List[str]
    protocol: str
    args: List[str]
    runtime: str
    timeout: int
    on_failure: str
    apps: List[str]
    order: int
    fork: bool = False      # Run in a forked copy of the dispatcher, not a fresh interpreter (python hooks only)
    exclude_tools: List[str] = field(default_factory=list)
    project: bool = False   # from [[project_hooks]]: runs only for a session in one of `checkouts`
    repositories: List[str] = field(default_factory=list)
    checkouts: List[dict] = field(default_factory=list)


@dataclass
class VaultSpec:
    module: str
    name: str
    item_key: str
    bundle: str
    target: str
    repository: Optional[str] = None
    vault: str = "default"
    code: bool = True
    local: bool = False


@dataclass
class Plan:
    copies: List[Copy] = field(default_factory=list)
    sections: List[SectionBlock] = field(default_factory=list)
    settings: List[SettingWrite] = field(default_factory=list)
    hooks: List[HookSpec] = field(default_factory=list)
    vault_files: List[VaultSpec] = field(default_factory=list)
    mcp_servers: List[McpSpec] = field(default_factory=list)
    skipped: Dict[str, str] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)   # modules that could not be rendered
    refused: Dict[str, str] = field(default_factory=dict)   # item key to why one of its copies is not written
    unread: Dict[str, gitops.GitReadError] = field(default_factory=dict)   # failed modules Git could not read a file of
    cursor_blocks: List[Tuple[str, str, str]] = field(default_factory=list)   # (module, item, text) of each section for Cursor
    antigravity_blocks: List[Tuple[str, str, str]] = field(default_factory=list)   # (module, item, text) of each section for Antigravity
    kiro_blocks: List[Tuple[str, str, str]] = field(default_factory=list)   # (module, item, text) of each section for Kiro
    scoped: List[ScopedDecision] = field(default_factory=list)   # one per scoped section planned, installed or not
    scope: Optional[project_scope.Assessment] = None   # what this plan relied on for the repositories scoped sections name
    mirrors: list = field(default_factory=list)   # mirrors.Spec of each [[project_mirrors]] item

    def instruction_files(self, machine: Machine) -> Dict[str, Path]:
        return {app: machine.app_homes[app] / name for app, name in INSTRUCTION_FILES.items() if app in machine.apps}

    def drop_module(self, name: str) -> None:
        """Treat a module as one that could not be planned, so this machine keeps what it installed for it."""
        self.copies = [c for c in self.copies if c.module != name]
        self.sections = [s for s in self.sections if s.key.split("/", 1)[0] != name]
        self.settings = [s for s in self.settings if s.item_key.split("/", 1)[0] != name]
        self.hooks = [h for h in self.hooks if h.module != name]
        self.vault_files = [v for v in self.vault_files if v.module != name]
        self.mcp_servers = [m for m in self.mcp_servers if m.module != name]
        self.cursor_blocks = [b for b in self.cursor_blocks if b[0] != name]
        self.antigravity_blocks = [b for b in self.antigravity_blocks if b[0] != name]
        self.kiro_blocks = [b for b in self.kiro_blocks if b[0] != name]
        self.scoped = [d for d in self.scoped if d.module != name]
        self.mirrors = [m for m in self.mirrors if m.key.split("/", 1)[0] != name]
        self.refused = {key: why for key, why in self.refused.items() if key.split("/", 1)[0] != name}
        if name not in self.failed:
            self.failed.append(name)


def runtimes_available() -> Dict[str, bool]:
    return {"python": True, "node": shutil.which("node") is not None, "bash": shutil.which("bash") is not None, "powershell": shutil.which("pwsh") is not None or shutil.which("powershell") is not None}


TEXT_SUFFIXES = (".md", ".markdown")
# Header fields known to change nothing an agent may do. Every other field, including one these
# lists do not know, counts as code, as is_code_setting does for settings.
# Skills: the Claude Code skills reference (https://code.claude.com/docs/en/skills) lists these as
# naming, describing, or triggering a skill, as argument help, or as accepted and not acted on;
# `model` and `effort` choose the model and effort for the turn. `allowed-tools`,
# `disallowed-tools`, `hooks`, `shell`, `context`, `agent`, and `background` are code. No app
# reads `version`.
SKILL_INERT_KEYS = ("name", "description", "when_to_use", "argument-hint", "arguments", "disable-model-invocation",
                    "user-invocable", "paths", "metadata", "license", "compatibility", "version", "model", "effort")
# Subagents, with or without an app name in front such as `claude.` or `codex.`; see
# https://code.claude.com/docs/en/sub-agents.
AGENT_INERT_KEYS = ("name", "description", "model", "effort", "color")
AGENT_HOOK_TOKEN = re.compile(r"\{\{kit\.hook [^}]*\}\}")
APP_KEY_PREFIX = re.compile(r"^[a-z]+\.")
# A header line that starts a field: a plain key, then a colon followed by a space or the line's end.
HEADER_KEY = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*):(?:[ \t]|$)")
# Claude Code runs !`command` in a skill when the ! starts a line or follows whitespace, and runs a
# fenced block opened with ```!; see "Dynamic context injection" in the skills reference.
INLINE_COMMAND = re.compile(r"(?:^|(?<=\s))!`[^`\n]*`", re.M)
# A fence of backticks or tildes, with spaces allowed before the !, which reads as a command block
# however a renderer treats it.
FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*!")
EMPTY_SIGNATURE = ((), (), ())
# Characters other than \n that str.splitlines(), and so the renderer, or a YAML reader treats as a
# line break. A bare \r is one of them; the \r of a \r\n pair is removed before any check.
OTHER_LINE_BREAKS = "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"

# One file of an item on one side of a change: its bytes, or None when the file is absent, and its executable bit.
FileState = Tuple[Optional[bytes], bool]


def _after_invisible(text: str) -> str:
    """`text` from its first visible character: spaces of every kind, line breaks, control characters,
    and format characters such as a byte order mark or a zero-width space are skipped."""
    start = 0
    while start < len(text) and (text[start].isspace() or unicodedata.category(text[start]) in ("Cf", "Cc")):
        start += 1
    return text[start:]


def _header_fields(text: str, inert: Tuple[str, ...], app_prefixed: bool) -> Optional[tuple]:
    """The header fields of a Markdown file that are not in `inert`, each with its lines, sorted.

    Returns an empty tuple for a file with no header, and None for a header this cannot read
    exactly, which then counts as code: anything before the opening --- line, including a byte
    order mark, a zero-width or no-break space, or blank lines; an opening or closing line with
    more than ---; no closing line; or a line at the left margin that is not a `key:` line, a `- ` list item, a # comment, or
    blank, such as a quoted key, a key with a space before its colon, or a YAML merge key. A
    header that holds any line break other than \n is unreadable too, because the renderer and
    YAML readers split lines there and would see fields this reading does not.
    """
    if not text.startswith("---"):
        return None if _after_invisible(text).startswith("---") else ()
    lines = text.split("\n")
    if lines[0] != "---":
        return None
    end = next((number for number in range(1, len(lines)) if lines[number].startswith("---")), None)
    if end is None or lines[end] != "---":
        return None
    if any(char in OTHER_LINE_BREAKS for line in lines[1:end] for char in line):
        return None
    blocks: List[Tuple[str, List[str]]] = []
    for line in lines[1:end]:
        if not line.strip() or line.startswith("#"):
            if blocks and line.strip():
                blocks[-1][1].append(line.rstrip())
            continue
        if line[0] in " \t" or line == "-" or line.startswith("- "):
            if not blocks:
                return None  # Text before the first key.
            blocks[-1][1].append(line.rstrip())
            continue
        match = HEADER_KEY.match(line)
        if not match:
            return None
        blocks.append((match.group(1), [line.rstrip()]))
    fields = []
    for key, block in blocks:
        bare = APP_KEY_PREFIX.sub("", key) if app_prefixed else key
        if bare not in inert:
            fields.append((key, tuple(block)))
    return tuple(sorted(fields))


def _injected_commands(text: str) -> tuple:
    """Every !`command` placeholder and every fenced block opened with ```!.

    Fences are read twice, once with only \n as a line break and once with every break
    str.splitlines() knows, so a block that only one reading sees, or that ends at a different
    line in each, is still part of the signature.
    """
    found = list(INLINE_COMMAND.findall(text))
    found += _fenced_commands(text.split("\n"))
    if any(char in OTHER_LINE_BREAKS for char in text):
        found += _fenced_commands(text.splitlines())
    return tuple(found)


def _fenced_commands(lines: List[str]) -> List[str]:
    """Every fenced block opened with ```!, from its opening line through its closing fence."""
    found = []
    number = 0
    while number < len(lines):
        opened = FENCE_OPEN.match(lines[number])
        number += 1
        if not opened:
            continue
        fence = opened.group(1)
        block = [lines[number - 1]]
        while number < len(lines):
            line = lines[number]
            block.append(line)
            number += 1
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                break
        found.append("\n".join(block))
    return found


def markdown_code_signature(source: Optional[bytes], inert: Tuple[str, ...], app_prefixed: bool) -> Optional[tuple]:
    """The parts of a skill's SKILL.md or a subagent definition that make it code, or None when its header cannot be read.

    These are the header fields not in `inert`, each with the lines below it, every
    {{kit.hook MODULE/HOOK}} placeholder, and every command Claude Code runs when it reads the
    file: !`command` at a line's start or after whitespace, and fenced blocks opened with ```! or
    ~~~!, with or without spaces before the !. Two versions with the same signature differ only in text. A missing file has the empty
    signature, so a new or removed file is code when its signature is not empty.
    """
    if source is None:
        return EMPTY_SIGNATURE
    text = source.decode("utf-8", "replace").replace("\r\n", "\n")
    header = _header_fields(text, inert, app_prefixed)
    if header is None:
        return None
    return (header, tuple(sorted(AGENT_HOOK_TOKEN.findall(text))), _injected_commands(text))


def agent_code_signature(source: Optional[bytes]) -> Optional[tuple]:
    return markdown_code_signature(source, AGENT_INERT_KEYS, True)


def skill_code_signature(source: Optional[bytes]) -> Optional[tuple]:
    return markdown_code_signature(source, SKILL_INERT_KEYS, False)


def is_skill_main(rel: str) -> bool:
    """Whether a file of a skill is its SKILL.md, whose header and commands the app reads."""
    return PurePosixPath(rel).name.lower() == "skill.md"


def agent_is_code(source: bytes) -> bool:
    """A subagent definition is code when its signature is not empty or cannot be read; see agent_code_signature."""
    return agent_code_signature(source) != EMPTY_SIGNATURE


def is_code_path(rel: str, kind: str, data: Optional[bytes] = None, executable: bool = False) -> bool:
    """Code is anything that can run or widen what an agent may do: everything except Markdown text.

    A skill's SKILL.md is code when its header has a field outside SKILL_INERT_KEYS or cannot be
    read, or when it holds a command Claude Code runs; see skill_code_signature.
    """
    if kind == "hook" or executable:
        return True
    if data is not None and data.startswith(b"#!"):
        return True
    suffix = PurePosixPath(rel).suffix.lower()
    if kind == "skill" and data is not None and is_skill_main(rel):
        return skill_code_signature(data) != EMPTY_SIGNATURE
    if kind in ("skill", "file"):
        return suffix not in TEXT_SUFFIXES
    return suffix in CODE_SUFFIXES


def change_is_code(kind: str, old_files: Dict[str, FileState], new_files: Dict[str, FileState]) -> bool:
    """Whether a change to one item, given as its files before and after, changes code.

    A file counts when it was added, removed, or changed, or its executable bit flipped, and it
    is code on either side by `is_code_path`. A hook is always code and a section never is. A
    subagent definition, and a skill's SKILL.md, count when the parts that make them code
    differ; see markdown_code_signature. Settings are judged by `is_code_setting`, not here.
    """
    if kind in ("hook", "vault_file", "mcp_server"):
        return True
    if kind == "section":
        return False
    for rel in sorted(set(old_files) | set(new_files)):
        old_data, old_executable = old_files.get(rel, (None, False))
        new_data, new_executable = new_files.get(rel, (None, False))
        if old_data == new_data and (old_data is None or old_executable == new_executable):
            continue
        if kind == "agent" or (kind == "skill" and is_skill_main(rel)):
            signature = agent_code_signature if kind == "agent" else skill_code_signature
            if kind == "skill" and any(data is not None and (executable or data.startswith(b"#!"))
                                       for data, executable in ((old_data, old_executable), (new_data, new_executable))):
                return True
            old_signature, new_signature = signature(old_data), signature(new_data)
            if old_signature is None or new_signature is None or old_signature != new_signature:
                return True
            continue
        if old_data is not None and is_code_path(rel, kind, old_data, old_executable):
            return True
        if new_data is not None and is_code_path(rel, kind, new_data, new_executable):
            return True
    return False


def is_code_setting(app: str, key: str) -> bool:
    root = key.split(".")[0]
    if root in CODE_SETTING_ROOTS:
        return True
    return root not in KNOWN_TEXT_SETTINGS


def cli_command(layout: Layout, machine: Machine) -> str:
    """How an agent runs agent-kit-sync: the wrapper in bin/, with forward slashes, which every shell accepts."""
    if os_name() == "windows":
        path = (layout.bin / "agent-kit-sync.cmd").as_posix()
        return f'& "{path}"' if " " in path else path
    path = str(layout.bin / "agent-kit-sync")
    return shlex.quote(path)


def hook_cli(layout: Layout, machine: Machine) -> str:
    python = machine.python or sys.executable
    parts = [python, "-I", "-S", str(layout.launcher)]
    if os_name() == "windows":
        return windows_cli(parts)
    return " ".join(shlex.quote(part) for part in parts)


PLAIN_WORD = re.compile(r"[\w./:-]+")


def windows_cli(parts: List[str]) -> str:
    """A command for Windows that Git Bash and PowerShell both run as written.

    Paths use forward slashes, which Windows programs accept: Git Bash removes a backslash from an
    unquoted word, and a backslash in a JSON or YAML double-quoted string starts an escape. A part
    with a space or another character a shell reads is quoted for Bash and PowerShell alike. When
    the program itself is quoted, PowerShell needs its call operator in front, which Bash refuses,
    so it is added only where Claude Code runs hooks in PowerShell, on a machine without Git Bash.
    A part no quoting suits for both shells, a path holding both ' and $, gets Command Prompt
    quoting, which Git Bash runs and PowerShell does not. A command inside a double-quoted string is
    escaped where it is placed; see render.substitute.
    """
    from .register import git_bash, windows_hook_quote
    parts = [part.replace("\\", "/") for part in parts]
    quoted = [part if PLAIN_WORD.fullmatch(part) else windows_hook_quote(part) for part in parts]
    if None in quoted:
        return subprocess.list2cmdline(parts)  # No quoting suits both shells; Command Prompt quoting is the best left.
    command = " ".join(quoted)
    if quoted[0] != parts[0] and not git_bash():
        command = "& " + command
    return command


def hook_command(layout: Layout, machine: Machine, module: str, name: str) -> str:
    return hook_cli(layout, machine) + f" run-hook {module}/{name}"


def hook_commands(layout: Layout, machine: Machine, modules: List[Module]) -> Dict[str, str]:
    """The command for every hook in the inventory, which {{kit.hook MODULE/HOOK}} becomes."""
    return {item.key: hook_command(layout, machine, module.name, item.name) for module in modules for item in module.of("hook")}


def values_for(layout: Layout, machine: Machine, module: str, app: str, hooks: Dict[str, str]) -> render.Values:
    """This machine's placeholder values. A folder the machine file does not set is a default, so
    edits carried back never turn a path into that placeholder; the user did not choose it."""
    return render.Values(
        home=str(Path.home()),
        projects=str(machine.projects) if machine.projects else "",
        worktrees=str(machine.worktrees) if machine.worktrees else "",
        module=str(layout.installed_module(module)),
        app=app,
        os=machine.os,
        cli=cli_command(layout, machine),
        hooks=hooks,
        reverse_skip=tuple(machine.defaulted),
    )


def item_templates(item) -> List[str]:
    """Module paths of the files whose placeholders are replaced, for a skill or a files item.

    A files item lists its templates relative to its folder, or `templates = true` when its
    path is a single file.
    """
    listed = item.data.get("templates", [])
    if item.kind == "skill":
        base = item.data["dir"].rstrip("/")
    elif item.kind == "file":
        base = item.data["path"].rstrip("/")
        if listed is True:
            return [base]
    else:
        return []
    return [f"{base}/{rel}" for rel in listed] if isinstance(listed, list) else []


def skill_dest(machine: Machine, app: str, name: str, apps: Optional[List[str]] = None) -> Optional[Path]:
    """`apps` are the apps this item installs to on this machine."""
    homes = machine.app_homes
    if app == "kiro":
        if "codex" in (machine.apps if apps is None else apps):
            return None  # Kiro CLI 3.7.1 and later reads Codex's skill folder, ~/.agents/skills.
        return homes["kiro"] / "skills" / name
    if app == "claude":
        return homes["claude"] / "skills" / name
    if app == "codex":
        return Path.home() / ".agents" / "skills" / name
    if app == "cursor":
        if "claude" in machine.apps or "codex" in machine.apps:
            return None  # Cursor reads Claude Code's and Codex's skill folders.
        return homes["cursor"] / "skills" / name
    if app == "antigravity":
        return antigravity_plugin_dir(homes["antigravity"]) / "skills" / name
    return None


def agent_dest(machine: Machine, app: str, name: str) -> Optional[Path]:
    homes = machine.app_homes
    if app == "claude":
        return homes["claude"] / "agents" / f"{name}.md"
    if app == "codex":
        return homes["codex"] / "agents" / f"{name}.toml"
    if app == "cursor":
        return homes["cursor"] / "agents" / f"{name}.md"
    if app == "antigravity":
        return antigravity_plugin_dir(homes["antigravity"]) / "agents" / f"{name}.md"
    if app == "kiro":
        return homes["kiro"] / "agents" / f"{name}.json"  # Kiro CLI 3.8.1 lists JSON agents and ignores Markdown ones.
    return None


def project_key(root: Path, dest: Path, item_key: str, rel: str) -> str:
    """The index key of one copy in a checkout: its root, the app folder under it, the item, and the source file."""
    return f"project:{len(str(root))}:{root}|{dest.relative_to(root).parts[0]}|{item_key}|{rel}"


def scoped_routes(machine: Machine, apps: List[str]) -> List[Tuple[str, str]]:
    """The (profile, rendering app) pairs that each read their own installed copy of a scoped section.

    A profile is the app settings that register the startup hook; see project_scope.profile_id. Cursor reads Claude Code's hook
    registration when Claude Code is on the machine, so its copy sits under the Claude profile; otherwise it sits under Cursor's own.
    """
    homes = machine.app_homes
    routes = []
    for app in apps:
        if app == "cursor":
            owner = "claude" if "claude" in machine.apps else "cursor"
            routes.append((project_scope.profile_id(owner, homes[owner]), "cursor"))
        else:
            routes.append((project_scope.profile_id(app, homes[app]), app))
    return routes


class Planner:
    def __init__(self, layout: Layout, machine: Machine, modules: List[Module], tree_for, scope_last: Optional[dict] = None, scoped_keys: Optional[Set[str]] = None, *, project_keys: Optional[Set[str]] = None):
        """`tree_for(module, item)` returns the Tree to read one item's files from.

        `scope_last` is the record of the last install's view of the repositories scoped sections name (`Index.scope`), which
        decides whether a checkout that looks lost has been lost. `scoped_keys` holds the keys of the sections the current config
        repo scopes and this machine has accepted as scoped, so that an older version of one of them, kept by a pin, is not
        installed for every project. A scope the machine has not accepted yet (a held or declined move) keeps the global version.
        """
        self.scope_last = scope_last
        self.scoped_keys = scoped_keys or set()
        self.project_keys = project_keys or set()
        self.origins: Dict[str, Optional[str]] = {}   # What each main checkout's origin names, asked once.
        self.mains: Dict[Path, Path] = {}
        self.layout = layout
        self.machine = machine
        self.modules = modules
        self.tree_for = tree_for
        self.runtimes = runtimes_available()
        self.overrides = machine.overrides
        self.hook_commands = hook_commands(layout, machine, modules)

    def override(self, module: str, item: Optional[str] = None) -> Optional[dict]:
        if item and f"{module}/{item}" in self.overrides:
            return self.overrides[f"{module}/{item}"]
        return self.overrides.get(module)

    def disabled(self, module: str, item: Optional[str] = None) -> bool:
        found = self.overrides.get(module)
        if found and found.get("kind") == "disable":
            return True
        if item:
            found = self.overrides.get(f"{module}/{item}")
            return bool(found and found.get("kind") == "disable")
        return False

    def apps_for(self, module: Module) -> List[str]:
        from .paths import SUPPORTED_APPS
        return [app for app in module.apps if app in self.machine.apps and app in SUPPORTED_APPS]

    def skip_reason(self, module: Module) -> Optional[str]:
        """Why this machine does not install the module, or None when it does."""
        reason = module_applies(module, self.machine, self.runtimes)
        if reason is None and self.disabled(module.name):
            reason = "disabled on this machine"
        return reason

    def projects_of(self, module: Module, item: Item) -> List[str]:
        """The repositories a scoped section names: its own list, else its module's."""
        return list(item.projects if item.projects is not None else (module.projects or []))

    def _assess(self, modules: List[Module]) -> Optional[project_scope.Assessment]:
        """What this machine accepts for every repository the scoped sections of `modules` name; None when they name none.

        Only modules that apply here count, and an item disabled on this machine adds no name.
        """
        names: List[str] = []
        for module in modules:
            if self.skip_reason(module) is not None:
                continue
            for item in module.items:
                if item.scoped and not self.disabled(module.name, item.name):
                    names += [name for name in self.projects_of(module, item) if name not in names]
        if not names:
            return None
        return project_scope.assess(self.machine.projects, names, self.scope_last)

    def plan_one(self, module: Module) -> Plan:
        """Plan one module on its own, as build does, without catching its errors. Reads only."""
        plan = Plan()
        reason = self.skip_reason(module)
        if reason is not None:
            plan.skipped[module.name] = reason
        else:
            plan.scope = self._assess([module])
            self._module(plan, module, 0)
        return plan

    def build(self) -> Plan:
        plan = Plan()
        plan.scope = self._assess(self.modules)
        for order, module in enumerate(self.modules):
            reason = self.skip_reason(module)
            if reason is not None:
                plan.skipped[module.name] = reason
                continue
            before = (len(plan.copies), len(plan.sections), len(plan.settings), len(plan.hooks), len(plan.vault_files), len(plan.mcp_servers), len(plan.cursor_blocks), len(plan.antigravity_blocks), len(plan.scoped), len(plan.kiro_blocks), len(plan.mirrors))
            try:
                self._module(plan, module, order)
            except (render.RenderError, gitops.GitError, OSError, ValueError, UnicodeDecodeError) as error:
                # Drop whatever this module planned, so the engine keeps its previous copies. A file of a
                # pinned or held version that Git could not read fails the module with Git's own error.
                del plan.copies[before[0]:], plan.sections[before[1]:], plan.settings[before[2]:], plan.hooks[before[3]:], plan.vault_files[before[4]:], plan.mcp_servers[before[5]:], plan.cursor_blocks[before[6]:], plan.antigravity_blocks[before[7]:], plan.scoped[before[8]:], plan.kiro_blocks[before[9]:], plan.mirrors[before[10]:]
                plan.refused = {key: why for key, why in plan.refused.items() if key.split("/", 1)[0] != module.name}
                plan.errors.append(f"module {module.name}: {error}")
                plan.failed.append(module.name)
                plan.skipped[module.name] = f"error: {error}"
                if isinstance(error, gitops.GitReadError):
                    plan.unread[module.name] = error
        return plan

    def _local_text(self, module: str, item: str) -> Tuple[Optional[str], Optional[str], Optional[bytes]]:
        found = self.override(module, item)
        if not found:
            return None, None, None
        path = found.get("file")
        data = None
        if path:
            target = Path(path)
            if not target.is_absolute():
                target = self.layout.root / target
            data = target.read_bytes() if target.is_file() else None
        kind = found.get("kind")
        text = data.decode("utf-8") if data is not None else None
        if kind == "prepend":
            return text, None, None
        if kind == "append":
            return None, text, None
        if kind == "replace":
            return None, None, data
        return None, None, None

    def _overridden(self, module: Module, item: Item, data: bytes, main: bool) -> Tuple[bytes, Optional[str]]:
        """Apply a replace, prepend, or append override to an item's main file. Returns the bytes and the override kind."""
        if not main:
            return data, None
        prepend, append, replace = self._local_text(module.name, item.name)
        if replace is not None:
            return replace, "replace"
        if prepend is None and append is None:
            return data, None
        from .sections import wrap_local
        return wrap_local(data.decode("utf-8"), prepend, append).encode("utf-8"), "local"

    def _module(self, plan: Plan, module: Module, order: int) -> None:
        apps = self.apps_for(module)
        for item in module.items:
            if self.disabled(module.name, item.name):
                continue
            tree: Tree = self.tree_for(module, item)
            if item.kind == "section":
                (self._scoped_section if item.scoped else self._section)(plan, module, item, apps, tree)
            elif item.kind == "skill":
                self._skill(plan, module, item, apps, tree)
            elif item.kind == "agent":
                self._agent(plan, module, item, apps, tree)
            elif item.kind == "hook":
                self._hook(plan, module, item, apps, tree, order)
            elif item.kind == "file":
                self._file(plan, module, item, tree)
            elif item.kind == "setting":
                self._setting(plan, module, item)
            elif item.kind == "vault_file":
                self._vault_file(plan, module, item)
            elif item.kind == "mcp_server":
                self._mcp_server(plan, module, item)
            elif item.kind == "mirror":
                from . import mirrors
                plan.mirrors.append(mirrors.spec_for(module, item))

    def _main_of(self, root: Optional[Path]) -> Optional[Path]:
        if root is None:
            return None
        if root not in self.mains:
            from . import project_skills
            self.mains[root] = project_skills.main_root(root)
        return self.mains[root]

    def _values(self, module: Module, app: str) -> render.Values:
        return values_for(self.layout, self.machine, module.name, app, self.hook_commands)

    def _section(self, plan: Plan, module: Module, item: Item, apps: List[str], tree: Tree) -> None:
        if item.key in self.scoped_keys:
            # The config repo scopes this section now, and this is an older version of it, kept by a pin or a held change.
            # Installing it would publish it for every project again.
            plan.scoped.append(ScopedDecision(item.key, module.name, [], [], False,
                                              "an earlier version of this section installed it for every project, and this machine accepted the scope, so that version stays out while the scope is in force", earlier=True))
            return
        prepend, append, replace = self._local_text(module.name, item.name)
        for app in apps:
            if app not in ("cursor", "antigravity", "kiro") and app not in INSTRUCTION_FILES:
                continue
            rel = dict(item.data.get("variants", {})).get(app, item.data["file"])
            raw = replace if replace is not None else tree.read(rel)
            if raw is None:
                raise render.RenderError(f"section {item.name} file {rel} is missing")
            text = render.render_text(raw.decode("utf-8"), self._values(module, app)).text
            from .sections import with_local
            if prepend is not None or append is not None:
                text = with_local(text, prepend, append)
            if app == "cursor":
                # Cursor reads rule files, written as output only; see cursor_rules.
                plan.cursor_blocks.append((module.name, item.name, text))
            elif app == "antigravity":
                # Antigravity reads plugin rule files, written as output only; see antigravity_rules.
                plan.antigravity_blocks.append((module.name, item.name, text))
            elif app == "kiro":
                # Kiro reads steering files, written as output only; see kiro_rules.
                plan.kiro_blocks.append((module.name, item.name, text))
            else:
                plan.sections.append(SectionBlock(app, item.key, module.name, item.name, rel, text, module.local))

    def _scoped_section(self, plan: Plan, module: Module, item: Item, apps: List[str], tree: Tree) -> None:
        """Plan the installed copies of a section meant for named repositories.

        One copy is written for each profile and rendering app, but only while at least one repository the section names is
        accepted on this machine. All eligible repositories share those copies, and the startup hook reads them. Nothing is
        added to any instruction file, rule file, or checkout.
        """
        names = self.projects_of(module, item)
        scope = plan.scope
        present = [name for name in names if scope is not None and scope.eligible(name)]
        if not present:
            found = [f"{name}: {scope.verdict(name).detail}" for name in names if scope is not None and scope.verdict(name) is not None]
            plan.scoped.append(ScopedDecision(item.key, module.name, names, [], False, "no repository it names is on this machine" + (" (" + "; ".join(found) + ")" if found else "")))
            return
        prepend, append, replace = self._local_text(module.name, item.name)
        from .sections import with_local
        texts: Dict[str, Tuple[str, str]] = {}
        routes = scoped_routes(self.machine, [app for app in apps if app in INSTRUCTION_FILES or app in ("cursor", "antigravity", "kiro")])
        for profile, app in routes:
            if app not in texts:
                rel = dict(item.data.get("variants", {})).get(app, item.data["file"])
                raw = replace if replace is not None else tree.read(rel)
                if raw is None:
                    raise render.RenderError(f"section {item.name} file {rel} is missing")
                text = render.render_text(raw.decode("utf-8"), self._values(module, app)).text
                if prepend is not None or append is not None:
                    text = with_local(text, prepend, append)
                texts[app] = (rel, text)
            rel, text = texts[app]
            plan.copies.append(Copy(
                key=f"scoped|{profile}|{app}|{item.key}", app=app, module=module.name, item=item.name, kind="project-section",
                path=self.layout.project_sections / profile / app / module.name / f"{item.name}.md",
                source_rel=rel, data=text.encode("utf-8"), executable=False, render_kind="text", code=False, local=module.local, scoped=True, projects=tuple(names),
            ))
        plan.scoped.append(ScopedDecision(item.key, module.name, names, present, bool(routes), "installed for " + ", ".join(present) if routes else "no app on this machine reads it"))

    def _skill(self, plan: Plan, module: Module, item: Item, apps: List[str], tree: Tree) -> None:
        rel_dir = item.data["dir"].rstrip("/")
        templates = set(item.data.get("templates", []))
        files = tree.files(rel_dir, module.ignore)
        if item.project:
            from . import project_skills
            destinations = project_skills.destinations(self.machine, apps, item.data["repositories"], item.name, self.origins)
        elif item.key in self.project_keys:
            return
        else:
            destinations = [(app, None, skill_dest(self.machine, app, item.name, apps)) for app in apps]
        for app, root, dest in destinations:
            if dest is None:
                continue
            for rel, executable in files:
                raw = tree.read(f"{rel_dir}/{rel}")
                if raw is None:
                    continue
                if rel in templates:
                    data = render.render_text(raw.decode("utf-8"), self._values(module, app), header=rel.endswith(".md")).text.encode("utf-8")
                    kind = "text"
                else:
                    data, kind = raw, "copy"
                data, local = self._overridden(module, item, data, rel == "SKILL.md")
                if local:
                    kind = "override-" + local + "-" + kind
                plan.copies.append(Copy(
                    key=(project_key(root, dest, item.key, rel) if root is not None else f"{app}|{item.key}|{rel}"), app=app, module=module.name, item=item.name, kind="skill",
                    project_root=root, main_root=self._main_of(root), path=dest / Path(*PurePosixPath(rel).parts), source_rel=f"{rel_dir}/{rel}", data=data,
                    executable=executable, render_kind=kind, code=is_code_path(rel, "skill", raw, executable), local=module.local,
                ))

    def _agent(self, plan: Plan, module: Module, item: Item, apps: List[str], tree: Tree) -> None:
        rel = item.data["file"]
        raw = tree.read(rel)
        if raw is None:
            raise render.RenderError(f"subagent {item.name} file {rel} is missing")
        source = raw.decode("utf-8")
        has_hooks = agent_is_code(raw)
        if item.project:
            from . import project_skills
            narrowed = item.data.get("apps")
            chosen = [app for app in apps if narrowed is None or app in narrowed]
            destinations = project_skills.agent_destinations(self.machine, chosen, item.data["repositories"], item.name, self.origins)
        elif item.key in self.project_keys:
            return
        else:
            destinations = [(app, None, agent_dest(self.machine, app, item.name)) for app in apps]
        for app, root, dest in destinations:
            if dest is None:
                continue
            values = self._values(module, app)
            if app == "codex":
                data, kind = render.render_agent_codex(source, values), "agent-codex"
            elif app == "kiro":
                made = self._kiro_agent(plan, module, item, source, values)
                if made is None:
                    continue
                data, kind = made
            else:
                data, kind = render.render_agent_md(source, app, values).text, "agent-md"
            if app not in ("codex", "kiro"):
                encoded, local = self._overridden(module, item, data.encode("utf-8"), True)
                if local:
                    data, kind = encoded.decode("utf-8"), "override-" + local + "-" + kind
            plan.copies.append(Copy(
                key=(project_key(root, dest, item.key, rel) if root is not None else f"{app}|{item.key}|{rel}"), app=app, module=module.name, item=item.name, kind="agent",
                project_root=root, main_root=self._main_of(root), path=dest, source_rel=rel, data=data.encode("utf-8"), executable=False, render_kind=kind, code=has_hooks, local=module.local,
            ))

    def kiro_overridden(self, module: str, item: str, source: str, values: render.Values) -> Optional[str]:
        """The Markdown a Kiro subagent is made from when a local override changes it, or None when none does.

        The module's file is rendered first and the local text goes around it as written, as for the other apps.
        """
        prepend, append, replace = self._local_text(module, item)
        if replace is not None:
            return replace.decode("utf-8")
        if prepend is None and append is None:
            return None
        from .sections import wrap_local
        return wrap_local(kiro_agents.kiro_markdown(source, values), prepend, append)

    def _kiro_agent(self, plan: Plan, module: Module, item: Item, source: str, values: render.Values) -> Optional[Tuple[str, str]]:
        """(Kiro's JSON, its render kind), or None when a local override leaves a header Kiro's copy cannot be made from.

        The module's own file is converted first, so what is wrong in it is the module's error, not the override's.
        """
        own = kiro_agents.render_agent_kiro(source, values)
        text = self.kiro_overridden(module.name, item.name, source, values)
        if text is None:
            return own, "agent-kiro"
        try:
            return kiro_agents.render_agent_kiro(text, None), "local-agent-kiro"
        except render.RenderError as error:
            plan.refused[item.key] = f"agent-kit-sync wrote no Kiro copy of {item.key}, because with this machine's override {error}. Fix the override file, then sync again."
            return None

    def _hook_args(self, module: Module, item: Item) -> List[str]:
        """The hook's args with this machine's values; {{kit.app}} is filled in when the hook runs."""
        from .dispatch import APP_ARG
        values = self._values(module, APP_ARG)
        try:
            return [render.substitute(str(arg), values) for arg in item.data.get("args", [])]
        except render.RenderError as error:
            raise render.RenderError(f"hook {item.name} args: {error}") from None

    def _hook(self, plan: Plan, module: Module, item: Item, apps: List[str], tree: Tree, order: int) -> None:
        if not item.project and item.key in self.scoped_keys:
            return   # An earlier global version of a hook this machine accepted for named repositories only.
        rel = item.data["file"]
        raw = tree.read(rel)
        if raw is None:
            raise render.RenderError(f"hook {item.name} file {rel} is missing")
        dest = self.layout.installed_module(module.name) / Path(*PurePosixPath(rel).parts)
        plan.copies.append(Copy(
            key=f"kit|{item.key}|{rel}", app="kit", module=module.name, item=item.name, kind="hook", path=dest,
            source_rel=rel, data=raw, executable=True, render_kind="copy", code=True, local=module.local,
        ))
        runtime = item.data.get("runtime", "python")
        if not self.runtimes.get(runtime, False):
            plan.errors.append(f"hook {item.key} needs {runtime}, which this machine does not have")
            return
        plan.hooks.append(HookSpec(
            module=module.name, name=item.name, path=dest, events=list(item.data.get("events", [])),
            tools=list(item.data.get("tools", [])), exclude_tools=list(item.data.get("exclude_tools", [])),
            protocol=item.data.get("protocol", "native"),
            args=self._hook_args(module, item), runtime=runtime,
            timeout=int(item.data.get("timeout", 10)), on_failure=item.data.get("on_failure", "open"),
            apps=list(item.data.get("apps", apps)), order=order, fork=item.data.get("fork", False) is True,
            **self._hook_scope(item),
        ))
        for test in item.data.get("tests", []):
            test_raw = tree.read(test)
            if test_raw is not None:
                plan.copies.append(Copy(
                    key=f"kit|{item.key}|{test}", app="kit", module=module.name, item=item.name, kind="hook",
                    path=self.layout.installed_module(module.name) / Path(*PurePosixPath(test).parts),
                    source_rel=test, data=test_raw, executable=False, render_kind="copy", code=True, local=module.local,
                ))

    def _hook_scope(self, item: Item) -> dict:
        """For a hook from [[project_hooks]], the checkouts the dispatcher matches a session against."""
        if not item.project:
            return {}
        from . import project_skills
        repositories = list(item.data["repositories"])
        checkouts = [{"name": self.origins.get(project_scope.path_key(main.root)) or main.root.name, "root": str(main.root), "common_dir": str(main.common_dir)}
                     for main in project_skills.main_checkouts(self.machine, repositories, self.origins)]
        return {"project": True, "repositories": repositories, "checkouts": checkouts}

    def _file(self, plan: Plan, module: Module, item: Item, tree: Tree) -> None:
        rel = item.data["path"].rstrip("/")
        entries = tree.files(rel, module.ignore)
        targets = [(f"{rel}/{sub}", sub, executable) for sub, executable in entries] if entries else [(rel, PurePosixPath(rel).name, tree.executable(rel))]
        base = self.layout.installed_module(module.name)
        if "projects_path" in item.data:
            # One file kept at a fixed place under the projects folder, not under installed/.
            if self.machine.projects is None or not self.machine.projects.is_dir():
                raise ValueError(f"file {item.name} installs under the projects folder, and this machine's projects folder ({self.machine.projects}) does not exist")
            targets = [(rel, PurePosixPath(rel).name, tree.executable(rel))]
        # The copy is keyed by its place, so a new place (a changed projects_path, or a moved projects folder) is a new copy that is checked for a collision.
        dest = self.machine.projects / Path(*PurePosixPath(item.data["projects_path"]).parts) if "projects_path" in item.data else None
        templates = set(item_templates(item))
        for source_rel, _sub, executable in targets:
            raw = tree.read(source_rel)
            if raw is None:
                continue
            kind = "copy"
            if source_rel in templates:
                # A support file holds this machine's values; it has no app of its own.
                data = render.render_text(raw.decode("utf-8"), self._values(module, ""), header=source_rel.endswith(".md")).text.encode("utf-8")
                kind = "text"
            else:
                data = raw
            data, local = self._overridden(module, item, data, len(targets) == 1)
            plan.copies.append(Copy(
                key=f"kit|{item.key}|" + (f"at:{dest}" if dest is not None else source_rel), app="kit", module=module.name, item=item.name, kind="file",
                path=dest if dest is not None else base / Path(*PurePosixPath(source_rel).parts),
                source_rel=source_rel, data=data,
                executable=executable, render_kind=("override-" + local + "-" + kind) if local else kind, code=is_code_path(source_rel, "file", raw, executable), local=module.local,
                fixed_place="projects_path" in item.data,
            ))

    def _setting(self, plan: Plan, module: Module, item: Item) -> None:
        app = item.data["app"]
        if app not in self.machine.apps or app not in SETTINGS_FILES:
            return
        plan.settings.append(SettingWrite(
            app=app, key=item.data["key"], item_key=item.key, value=item.data["value"],
            mode=item.data.get("mode", "set"), code=is_code_setting(app, item.data["key"]), local=module.local,
        ))

    def _vault_file(self, plan: Plan, module: Module, item: Item) -> None:
        if module.local:
            return
        plan.vault_files.append(VaultSpec(
            module=module.name,
            name=item.name,
            item_key=item.key,
            bundle=item.data["bundle"],
            target=item.data["target"],
            repository=item.data.get("repository"),
            vault=item.data.get("vault", "default"),
            code=True,
            local=module.local,
        ))

    def _mcp_server(self, plan: Plan, module: Module, item: Item) -> None:
        apps = [a for a in item.data.get("apps", MCP_APPS) if a in MCP_APPS]
        if "apps" not in item.data and "kiro" not in module.apps:
            apps.remove("kiro")  # A module that names its apps without Kiro installs nothing into it.
        plan.mcp_servers.append(McpSpec(
            name=item.name,
            item_key=item.key,
            module=module.name,
            transport=item.data["transport"],
            command=str(item.data.get("command", "")),
            args=[str(a) for a in item.data.get("args", [])],
            env={str(k): str(v) for k, v in dict(item.data.get("env", {})).items()},
            secret_env={str(k): str(v) for k, v in dict(item.data.get("secret_env", {})).items()},
            url=str(item.data.get("url", "")),
            headers={str(k): str(v) for k, v in dict(item.data.get("headers", {})).items()},
            apps=apps,
            code=True,
            local=module.local,
        ))
