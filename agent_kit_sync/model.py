"""The inventory, modules, and machine file, read from TOML."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from . import FORMAT, toml
from .paths import APPS, Layout, os_name

NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ITEM_KINDS = ("sections", "skills", "agents", "hooks", "settings", "files", "vault_files", "mcp_servers")
# The table that holds a section meant for named repositories only. Its entries are sections (kind "section"), and a
# client that predates it ignores the whole table, so it installs none of them.
SCOPED_TABLE = "project_sections"
PROJECT_SKILLS_TABLE = "project_skills"
PROJECT_AGENTS_TABLE = "project_agents"
PROJECT_HOOKS_TABLE = "project_hooks"
# The tables whose items are meant for named repositories only, and the plural of the kind each one holds.
PROJECT_MIRRORS_TABLE = "project_mirrors"
PROJECT_TABLES = {PROJECT_SKILLS_TABLE: "skills", PROJECT_AGENTS_TABLE: "agents", PROJECT_HOOKS_TABLE: "hooks", PROJECT_MIRRORS_TABLE: "mirrors"}
ITEM_TABLES = ("sections", SCOPED_TABLE, "skills", PROJECT_SKILLS_TABLE, "agents", PROJECT_AGENTS_TABLE, "hooks", PROJECT_HOOKS_TABLE, "settings", "files", "vault_files", "mcp_servers", PROJECT_MIRRORS_TABLE)
DEFAULT_IGNORE = (
    ".DS_Store", "Thumbs.db", "desktop.ini", "__pycache__", "*.pyc", ".pytest_cache",
    "node_modules", ".git", "*~", "*.swp",
)
POLICY_DEFAULTS = {
    "new_items": "ask",
    "code_changes": "ask",
    "other_changes": "apply",
    "outgoing": "ask-code",
    "tool_updates": "apply",
    "approval": "agent",
}
POLICY_VALUES = {
    "skills": ("apply", "ask-code", "ask"),
    "new_items": ("apply", "ask-code", "ask"),
    "code_changes": ("apply", "ask"),
    "other_changes": ("apply", "ask"),
    "outgoing": ("push", "ask-code", "ask"),
    "tool_updates": ("apply", "ask", "pin"),
    "approval": ("agent", "terminal"),
    # Whether a sync adds an app this computer has to machine.toml's apps. Unset means "ask".
    "new_apps": ("apply", "ask"),
    "repository_policy": ("follow", "ignore"),
}
# The rows the config repo's kit.toml [policy] table may set for every machine that follows it.
# `outgoing`, `approval`, and `repository_policy` stay with each machine. `new_apps` is shared through
# `defaults.new_apps` instead, because a version without it refuses a whole table with an unknown row.
REPOSITORY_POLICY_KEYS = ("skills", "new_items", "code_changes", "other_changes", "tool_updates")
OVERRIDE_KINDS = ("disable", "replace", "prepend", "append", "pin")


class ConfigError(Exception):
    """A config repo, module, or machine file that cannot be used as written."""


def check_name(value, what: str) -> str:
    if not isinstance(value, str) or not NAME.match(value):
        raise ConfigError(f"{what} {value!r} must be lowercase letters, digits, and single hyphens")
    return value


@dataclass
class Item:
    module: str
    kind: str          # section, skill, agent, hook, setting, file
    name: str
    data: dict
    scoped: bool = False                  # a section from [[project_sections]]
    projects: Optional[List[str]] = None  # the scoped section's own list; None takes the module's `projects`
    project: bool = False                  # an item meant for named repositories

    @property
    def key(self) -> str:
        return f"{self.module}/{self.name}"

    @property
    def scoped_to_repositories(self) -> bool:
        """A section or hook for named repositories, whose older global version must not return once this machine accepts the scope."""
        return self.scoped or (self.project and self.kind == "hook")

    @property
    def table(self) -> str:
        """The module.toml table the item is written in."""
        if self.scoped:
            return SCOPED_TABLE
        return "project_" + self.kind + "s" if self.project else self.kind + "s"


@dataclass
class Module:
    name: str
    root: Path
    local: bool
    description: str = ""
    apps: List[str] = field(default_factory=lambda: list(APPS))
    requires: dict = field(default_factory=dict)
    ignore: List[str] = field(default_factory=list)
    items: List[Item] = field(default_factory=list)
    source: Optional[str] = None
    apps_default: bool = False   # module.toml has no `apps` key, so the module follows the tool's app list
    projects: Optional[List[str]] = None   # the repositories every section of the module is meant for; see project_list

    def of(self, kind: str) -> List[Item]:
        return [item for item in self.items if item.kind == kind]


@dataclass
class Inventory:
    root: Path
    format: int
    defaults: dict
    modules: List[Module]
    sources: dict


def _item_name(kind: str, entry: dict) -> str:
    if kind == "settings":
        return check_name(entry.get("name") or re.sub(r"[^a-z0-9]+", "-", f"{entry.get('app', '')}-{entry.get('key', '')}".lower()).strip("-"), "setting name")
    if kind == "files":
        return check_name(entry.get("name") or re.sub(r"[^a-z0-9]+", "-", str(entry.get("path", "")).lower()).strip("-"), "file name")
    if kind == "vault_files":
        return check_name(entry.get("name"), "vault_file name")
    if kind == "mcp_servers":
        return check_name(entry.get("name"), "mcp_server name")
    return check_name(entry.get("name"), kind[:-1] + " name")


def project_list(value, who: str) -> List[str]:
    """A nonempty list of distinct repository folder names, each one literal child folder name on every system."""
    from .project_scope import check_project_name
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{who}: projects must be a nonempty list of repository folder names")
    seen = set()
    for name in value:
        problem = check_project_name(name)
        if problem:
            raise ConfigError(f"{who}: the projects entry {name!r} is not usable: {problem}")
        if name in seen:
            raise ConfigError(f"{who}: projects lists {name!r} twice")
        seen.add(name)
    return list(value)


def repository_list(value, who: str) -> List[str]:
    """Validate literal GitHub owner/repository identities without patterns or URLs."""
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{who}: repositories must be a nonempty list of GitHub owner/repository pairs")
    seen = set()
    for pair in value:
        if not isinstance(pair, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9_.-]+", pair) or pair.split("/")[1] in (".", ".."):
            raise ConfigError(f"{who}: invalid GitHub owner/repository pair {pair!r}")
        if pair.lower() in seen:
            raise ConfigError(f"{who}: repositories lists {pair!r} twice")
        seen.add(pair.lower())
    return list(value)


def load_module(root: Path, name: str, local: bool, source: Optional[str] = None, tree=None) -> Module:
    """Read a module. `tree`, when given, reads its files from a commit instead of disk."""
    check_name(name, "module name")
    path = root / "module.toml"
    raw = tree.read("module.toml") if tree is not None else (path.read_bytes() if path.is_file() else None)
    if raw is None:
        raise ConfigError(f"module {name} has no module.toml at {path}")
    try:
        data = toml.loads(raw.decode("utf-8"))
    except (toml.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from None
    module = Module(
        name=name,
        root=root,
        local=local,
        description=str(data.get("description", "")),
        apps=list(data.get("apps", APPS)),
        requires=dict(data.get("requires", {})),
        ignore=list(data.get("ignore", [])),
        source=source,
        apps_default="apps" not in data,
        projects=project_list(data["projects"], f"module {name}") if "projects" in data else None,
    )
    for app in module.apps:
        if app not in APPS:
            raise ConfigError(f"module {name}: unknown app {app!r}")
    seen = set()
    named: Dict[str, str] = {}   # Lowercase item name: the kind that has it.
    for table in ITEM_TABLES:
        kind = "sections" if table == SCOPED_TABLE else PROJECT_TABLES.get(table, table)
        entries = data.get(table, [])
        if not isinstance(entries, list):
            raise ConfigError(f"module {name}: [[{table}]] must be a list of tables")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ConfigError(f"module {name}: each [[{table}]] entry must be a table")
            scoped = table == SCOPED_TABLE
            project = table in PROJECT_TABLES
            folder_named = table in (PROJECT_SKILLS_TABLE, PROJECT_AGENTS_TABLE)   # The name becomes a folder or file name in a checkout.
            project_name = entry.get("name") if folder_named else None
            item_kind = "vault_file" if kind == "vault_files" else "mcp_server" if kind == "mcp_servers" else kind[:-1]
            if folder_named and (not isinstance(project_name, str) or not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", project_name) or project_name.lower() in WINDOWS_DEVICE_NAMES):
                raise ConfigError(f"module {name}: project {item_kind} name {project_name!r} must be a safe hyphenated folder name")
            item = Item(module=name, kind=item_kind, name=project_name if folder_named else _item_name(kind, entry), data=entry, scoped=scoped, project=project)
            if project:
                repository_list(entry.get("repositories"), f"module {name}: project {item.kind} {item.name}")
            elif "repositories" in entry:
                raise ConfigError(f"module {name}: {item.kind} {item.name} sets repositories outside [[project_skills]], [[project_agents]], [[project_hooks]], and [[project_mirrors]]")
            if table == PROJECT_AGENTS_TABLE and "apps" in entry:
                narrowed = entry["apps"]
                if not isinstance(narrowed, list) or not narrowed or any(app not in APPS for app in narrowed):
                    raise ConfigError(f"module {name}: project agent {item.name} apps must be a nonempty list of app names: {', '.join(APPS)}")
            if scoped:
                if item.name in WINDOWS_DEVICE_NAMES:
                    raise ConfigError(f"module {name}: section {item.name} is written as a file named {item.name}.md, and Windows reserves that name; give it another name")
                item.projects = _section_projects(module, item)
            elif "projects" in entry:
                if kind == "sections":
                    raise ConfigError(f"module {name}: section {item.name} sets projects, but a section in [[sections]] installs for every project; write it in [[project_sections]]")
                raise ConfigError(f"module {name}: {item.kind} {item.name} sets projects, but only a section can be meant for named repositories; a {item.kind} installs for every project")
            folded = (item.kind, item.name.lower())
            if folded in seen:
                raise ConfigError(f"module {name}: two {kind} named {item.name}")
            seen.add(folded)
            # The key `module/name` identifies an item in every record (installed version, approval,
            # held change, alert), so two items of different kinds cannot share a name: each would
            # read the other's record as a change, and an approval would reach only one of them.
            other = named.setdefault(item.name.lower(), item.kind)
            if other != item.kind:
                raise ConfigError(f"module {name}: a {other} and a {item.kind} are both named {item.name}; every item of a module needs its own name")
            module.items.append(item)
    if module.projects is not None:
        unscoped = [item for item in module.items if not item.scoped]
        if unscoped:
            raise ConfigError(f"module {name} sets projects for the whole module, so every item in it must be a [[project_sections]] entry, but {unscoped[0].kind} {unscoped[0].name} is not; "
                              "put it in another module, or give each section its own projects list instead of the module's")
    excluded = module.requires.get("exclude_tags", [])
    if not isinstance(excluded, list) or any(not isinstance(tag, str) or not tag for tag in excluded):
        raise ConfigError(f"module {name}: requires.exclude_tags must be a list of nonempty strings")
    _check_files(module, tree)
    return module


def _section_projects(module: Module, item: Item) -> Optional[List[str]]:
    """The projects list a scoped section writes itself, checked against the module's; None when it inherits the module's."""
    who = f"module {module.name}: section {item.name}"
    if "projects" not in item.data:
        if module.projects is None:
            raise ConfigError(f"{who} is in [[project_sections]] but names no repositories; list them in its projects, or set projects for the whole module")
        return None
    own = project_list(item.data["projects"], who)
    if module.projects is not None:
        wider = [name for name in own if name not in module.projects]
        if wider:
            raise ConfigError(f"{who} lists {wider[0]!r}, which the module's projects leave out; a section's list must be a subset of the module's list")
    return own


def safe_rel(rel) -> bool:
    if not isinstance(rel, str) or not rel or "\0" in rel:
        return False
    parts = rel.replace("\\", "/").split("/")
    return not (rel.startswith(("/", "\\")) or ".." in parts or ":" in rel or rel.startswith("~"))


def _exists(module: Module, tree, rel: str) -> bool:
    if tree is None:
        return (module.root / rel).exists()
    return tree.read(rel) is not None or bool(tree.files(rel))


def _check_files(module: Module, tree=None) -> None:
    for item in module.items:
        rel = None
        if item.kind == "mirror":
            from . import mirrors
            problem = mirrors.field_problem(item.data)
            if problem:
                raise ConfigError(f"module {module.name}: project mirror {item.name}: {problem}")
            continue
        if item.kind == "hook" and "exclude_tools" in item.data:
            excluded_tools = item.data["exclude_tools"]
            kinds = ("shell", "read", "write", "edit", "search", "web", "task", "mcp")
            if not isinstance(excluded_tools, list) or any(not isinstance(kind, str) or kind not in kinds for kind in excluded_tools):
                raise ConfigError(f"module {module.name}: hook {item.name} exclude_tools must be a list of canonical tool kinds: {', '.join(kinds)}")
        if item.kind in ("section", "agent", "hook"):
            rel = item.data.get("file")
        elif item.kind == "skill":
            rel = item.data.get("dir")
        elif item.kind == "file":
            rel = item.data.get("path")
        if item.kind == "file" and "projects_path" in item.data:
            where = item.data["projects_path"]
            parts = where.split("/") if isinstance(where, str) else []
            if not safe_rel(where) or "\\" in where or where.endswith("/") or any(part in ("", ".") for part in parts):
                raise ConfigError(f"module {module.name}: file {item.name} has a projects_path that is not a file path inside the projects folder; write it with forward slashes")
            if parts[0].lower() == "status":
                raise ConfigError(f"module {module.name}: file {item.name} has a projects_path inside the retired status folder; every machine uses _status")
            if where.lower() == "_status/state/commitments.md":
                raise ConfigError(f"module {module.name}: file {item.name} has a projects_path that is each machine's own commitments list, which never syncs")
            if isinstance(item.data.get("path"), str) and (tree.files(item.data["path"]) if tree is not None else (module.root / item.data["path"]).is_dir()):
                raise ConfigError(f"module {module.name}: file {item.name} sets projects_path, but {item.data['path']} is a folder; name a single file")
        if item.kind == "setting":
            for required in ("app", "key", "value"):
                if required not in item.data:
                    raise ConfigError(f"module {module.name}: setting {item.name} has no {required}")
            continue
        if item.kind == "vault_file":
            from . import vault
            bundle = item.data.get("bundle")
            target = item.data.get("target")
            if not isinstance(bundle, str) or not bundle or not safe_rel(bundle):
                raise ConfigError(f"module {module.name}: vault_file {item.name} has an invalid bundle path")
            if not _exists(module, tree, bundle):
                raise ConfigError(f"module {module.name}: vault_file {item.name} lists {bundle}, which does not exist")
            if not vault.safe_target_rel(target):
                raise ConfigError(f"module {module.name}: vault_file {item.name} has an invalid target path {target!r}")
            repo = item.data.get("repository")
            if repo is not None:
                repository_list([repo], f"module {module.name}: vault_file {item.name}")
            vault_name = item.data.get("vault", "default")
            if not isinstance(vault_name, str) or not vault_name or any(ch.isspace() for ch in vault_name):
                raise ConfigError(f"module {module.name}: vault_file {item.name} has an invalid vault name {vault_name!r}")
            continue
        if item.kind == "mcp_server":
            from . import mcp_sync
            transport = item.data.get("transport")
            if transport not in ("stdio", "http"):
                raise ConfigError(f"module {module.name}: mcp_server {item.name} transport must be 'stdio' or 'http'")
            if "apps" in item.data:
                apps_val = item.data["apps"]
                if not isinstance(apps_val, list) or any(a not in mcp_sync.MCP_APPS for a in apps_val):
                    raise ConfigError(f"module {module.name}: mcp_server {item.name} apps must be a subset of {', '.join(mcp_sync.MCP_APPS)}")
            if transport == "stdio":
                cmd = item.data.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    raise ConfigError(f"module {module.name}: mcp_server {item.name} needs a non-empty command")
                args_val = item.data.get("args", [])
                if not isinstance(args_val, list) or any(not isinstance(a, str) for a in args_val):
                    raise ConfigError(f"module {module.name}: mcp_server {item.name} args must be a list of strings")
                for dict_field in ("env", "secret_env"):
                    val = item.data.get(dict_field, {})
                    if not isinstance(val, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in val.items()):
                        raise ConfigError(f"module {module.name}: mcp_server {item.name} {dict_field} must be a table of string values")
                for env_k, ref in item.data.get("secret_env", {}).items():
                    if mcp_sync.parse_secret_ref(ref) is None:
                        raise ConfigError(f"module {module.name}: mcp_server {item.name} secret_env.{env_k} must be '<file>:<KEY>'")
            else:
                url = item.data.get("url")
                if not isinstance(url, str) or not (url.startswith("https://") or url.startswith("http://")):
                    raise ConfigError(f"module {module.name}: mcp_server {item.name} url must start with https:// or http://")
                headers = item.data.get("headers", {})
                if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
                    raise ConfigError(f"module {module.name}: mcp_server {item.name} headers must be a table of string values")
            continue
        if not isinstance(rel, str) or not rel:
            raise ConfigError(f"module {module.name}: {item.kind} {item.name} has no file")
        templates = item.data.get("templates", [])
        if not (isinstance(templates, list) or (templates is True and item.kind == "file")):
            raise ConfigError(f"module {module.name}: {item.kind} {item.name} has templates that are neither a list of paths nor, for a single file, true")
        extra = list(dict(item.data.get("variants", {})).values()) + list(item.data.get("tests", [])) + (list(templates) if isinstance(templates, list) else [])
        if templates is True and (tree.files(rel) if tree is not None else (module.root / rel).is_dir()):
            raise ConfigError(f"module {module.name}: file {item.name} sets templates = true, but {rel} is a folder; list the files to fill in instead")
        if isinstance(templates, list) and item.kind in ("skill", "file"):
            for template in templates:
                if isinstance(template, str) and safe_rel(template) and not _exists(module, tree, f"{rel.rstrip('/')}/{template}"):
                    raise ConfigError(f"module {module.name}: {item.kind} {item.name} lists template {template}, which is not in {rel}")
        if not safe_rel(rel) or not all(safe_rel(path) for path in extra):
            raise ConfigError(f"module {module.name}: {item.kind} {item.name} lists a path outside the module")
        if not _exists(module, tree, rel):
            raise ConfigError(f"module {module.name}: {item.kind} {item.name} lists {rel}, which does not exist")
        for app, variant in dict(item.data.get("variants", {})).items():
            if not _exists(module, tree, variant):
                raise ConfigError(f"module {module.name}: section {item.name} variant for {app} lists {variant}, which does not exist")


def load_inventory(root: Path) -> Inventory:
    path = root / "kit.toml"
    if not path.is_file():
        raise ConfigError(f"no kit.toml in {root}")
    try:
        data = toml.load_file(path)
    except (toml.TOMLDecodeError, OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from None
    fmt = int(data.get("format", 1))
    if fmt > FORMAT:
        raise ConfigError(f"kit.toml uses format {fmt}; this agent-kit-sync reads format {FORMAT} and must update first")
    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConfigError(f"{path}: defaults must be a table")
    if defaults.get("skills") is not None and defaults["skills"] not in POLICY_VALUES["skills"]:
        raise ConfigError(f"{path}: defaults.skills must be one of {', '.join(POLICY_VALUES['skills'])}")
    if defaults.get("new_apps") is not None and defaults["new_apps"] not in POLICY_VALUES["new_apps"]:
        raise ConfigError(f"{path}: defaults.new_apps must be one of {', '.join(POLICY_VALUES['new_apps'])}")
    problems = repository_policy_problems(data.get("policy"))
    if problems:
        raise ConfigError(f"{path}: " + "; ".join(problems))
    modules = []
    names = set()
    for entry in data.get("modules", []):
        name = check_name(entry.get("name"), "module name")
        if name in names:
            raise ConfigError(f"kit.toml lists module {name} twice")
        names.add(name)
        if entry.get("source"):
            continue  # Modules from sources are installed by a later version.
        modules.append(load_module(root / "modules" / name, name, local=False))
    return Inventory(root=root, format=fmt, defaults=dict(defaults), modules=modules, sources=dict(data.get("sources", {})))


def load_local_modules(layout: Layout) -> List[Module]:
    if not layout.local_modules.is_dir():
        return []
    return [load_module(path, path.name, local=True) for path in sorted(layout.local_modules.iterdir()) if path.is_dir()]


@dataclass
class Machine:
    name: str
    apps: List[str]
    app_homes: Dict[str, Path]
    tags: List[str]
    python: str
    projects: Optional[Path]
    worktrees: Optional[Path]
    git_identity: dict
    policy: dict
    overrides: dict
    cloud: bool = False
    # Apps this machine deliberately leaves out, which a sync never adds.
    skip_apps: List[str] = field(default_factory=list)
    # Folders the machine file leaves out and that therefore come from the defaults, such as in a cloud session.
    defaulted: List[str] = field(default_factory=list)
    # Where each policy row's value came from, and what `status` and `doctor` should say about the policy.
    policy_sources: Dict[str, str] = field(default_factory=dict)
    policy_notes: List[str] = field(default_factory=list)
    policy_problems: List[str] = field(default_factory=list)

    @property
    def os(self) -> str:
        return os_name()


WINDOWS_DEVICE_NAMES = {"con", "prn", "aux", "nul"} | {f"{kind}{n}" for kind in ("com", "lpt") for n in range(1, 10)}


def folder_name(value) -> Optional[str]:
    """`value` when it is a plain folder name that works on every system, else None."""
    if isinstance(value, dict):
        value = value.get(os_name())
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text in (".", "..") or text != value or text.endswith((".", " ")):
        return None
    if any(char in text for char in '/\\:*?"<>|') or any(ord(char) < 32 for char in text):
        return None
    if text.split(".")[0].lower() in WINDOWS_DEVICE_NAMES:
        return None
    return text


def _kit_value(layout: Layout, name: str):
    """The raw value of a top-level key of the config repo's kit.toml, or None when it is absent or unreadable;
    `kit_problem` tells the two apart."""
    try:
        return toml.load_file(layout.config / "kit.toml").get(name)
    except (OSError, toml.TOMLDecodeError, ValueError, UnicodeDecodeError):
        return None


def kit_problem(layout: Layout) -> Optional[str]:
    """Why the config repo's kit.toml cannot be read, or None when it can be read or does not exist."""
    path = layout.config / "kit.toml"
    if not path.is_file():
        return None
    try:
        toml.load_file(path)
    except (OSError, toml.TOMLDecodeError, ValueError, UnicodeDecodeError) as error:
        return (f"{path} cannot be read ({error}), so this machine ignores its defaults and its [policy] table "
                "and keeps its own rows until it is corrected.")
    return None


def kit_defaults(layout: Layout) -> dict:
    defaults = _kit_value(layout, "defaults")
    return defaults if isinstance(defaults, dict) else {}


def repository_row_problem(key, value) -> Optional[str]:
    """Why kit.toml's [policy] table cannot set `key` to `value`, or None when it can."""
    if key in ("outgoing", "approval", "repository_policy"):
        return f"policy.{key} cannot be set in the config repo; each machine sets it in its own machine.toml"
    if key == "new_apps":
        return "policy.new_apps cannot be set in the [policy] table; write new_apps under [defaults] instead"
    if key not in REPOSITORY_POLICY_KEYS:
        return f"policy.{key} is not a row the config repo can set; it can set {', '.join(REPOSITORY_POLICY_KEYS)}"
    if value not in POLICY_VALUES[key]:
        return f"policy.{key} must be one of {', '.join(POLICY_VALUES[key])}"
    return None


def repository_policy_problems(value) -> List[str]:
    """Everything wrong with the raw `policy` value of kit.toml; empty when it can be used."""
    if value is None:
        return []
    if not isinstance(value, dict):
        if isinstance(value, list):
            shape = "an array of tables ([[policy]])" if value and all(isinstance(entry, dict) for entry in value) else "an array"
        else:
            shape = f"the value {str(value).lower() if isinstance(value, bool) else repr(value)}"
        return [f"policy must be one table, written [policy] with rows such as code_changes = \"apply\" under it, but kit.toml has {shape}"]
    return [problem for problem in (repository_row_problem(key, row) for key, row in value.items()) if problem]


def default_folders(layout: Layout, projects: Optional[Path] = None) -> Dict[str, Path]:
    """The projects and worktrees folders for a machine whose machine file does not set them.

    The names come from `defaults` in the config repo's kit.toml, as setup recommends them:
    `projects_folder_name` in the home folder, and `worktrees_folder_name` inside the projects
    folder, which is the one the machine file sets when it sets one. A name that is not a plain
    folder name is ignored. The folders need not exist; hooks that use them must handle that.
    """
    defaults = kit_defaults(layout)
    if projects is None:
        projects = Path.home() / (folder_name(defaults.get("projects_folder_name")) or "Projects")
    worktrees = projects / (folder_name(defaults.get("worktrees_folder_name")) or (".worktrees" if os_name() == "windows" else "_worktrees"))
    return {"projects": projects, "worktrees": worktrees}


def load_machine(layout: Layout) -> Machine:
    path = layout.machine_file
    if not path.is_file():
        raise ConfigError(f"no machine file at {path}; run setup first")
    try:
        data = toml.load_file(path)
    except toml.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from None
    policy, sources, notes, problems = _effective_policy(layout, path, data.get("policy", {}))
    overrides = dict(data.get("overrides", {}))
    for target, override in overrides.items():
        if override.get("kind") not in OVERRIDE_KINDS:
            raise ConfigError(f"{path}: override for {target} must have kind {', '.join(OVERRIDE_KINDS)}")
        if override.get("kind") in ("replace", "prepend", "append"):
            local_file = Path(str(override.get("file", "")))
            if not local_file.is_absolute():
                local_file = layout.root / local_file
            if not local_file.is_file():
                raise ConfigError(f"{path}: the {override['kind']} override for {target} lists {local_file}, which does not exist")
    apps = list(data.get("apps", []))
    homes = {app: Path(value) for app, value in dict(data.get("app_homes", {})).items()}
    for app in apps:
        if app not in APPS:
            raise ConfigError(f"{path}: unknown app {app!r}")
        if app not in homes:
            from .paths import default_app_home
            homes[app] = default_app_home(app)
    skip_apps = list(data.get("skip_apps", []))
    for app in skip_apps:
        if app not in APPS:
            raise ConfigError(f"{path}: unknown app {app!r} in skip_apps")
    both = [app for app in skip_apps if app in apps]
    if both:
        problems.append(f"{path} lists {', '.join(both)} in both apps and skip_apps, so apps wins and agent-kit-sync syncs to it.")
    defaulted = [folder for folder in ("projects", "worktrees") if not data.get(folder)]
    fallback = default_folders(layout, Path(data["projects"]) if data.get("projects") else None) if defaulted else {}
    return Machine(
        name=str(data.get("name", "machine")),
        apps=apps,
        app_homes=homes,
        tags=list(data.get("tags", [])),
        python=str(data.get("python", "")),
        projects=Path(data["projects"]) if data.get("projects") else fallback.get("projects"),
        worktrees=Path(data["worktrees"]) if data.get("worktrees") else fallback.get("worktrees"),
        git_identity=dict(data.get("git_identity", {})),
        policy=policy,
        overrides=overrides,
        cloud=bool(data.get("cloud", False)),
        skip_apps=skip_apps,
        defaulted=defaulted,
        policy_sources=sources,
        policy_notes=notes,
        policy_problems=problems,
    )


def _effective_policy(layout: Layout, path: Path, rows) -> tuple:
    """Each policy row's value and where it came from, in order of precedence.

    The built-in defaults come first, then `defaults.skills` and `defaults.new_apps` in kit.toml, then
    the machine file's own rows, then kit.toml's [policy] rows unless the machine sets `repository_policy = "ignore"`.
    When any repository row is not valid, the whole table is left out here and reported, so the
    machine keeps its own rows and can still fetch the correction; `load_inventory` refuses to
    install from such a config repo.
    """
    if not isinstance(rows, dict):
        raise ConfigError(f"{path}: policy must be a table")
    policy = dict(POLICY_DEFAULTS)
    sources = {key: "default" for key in policy}
    notes: List[str] = []
    problems: List[str] = []
    unreadable = kit_problem(layout)
    if unreadable:
        problems.append(unreadable)
    shared = kit_defaults(layout)
    for key in ("skills", "new_apps"):
        value = shared.get(key)
        if value in POLICY_VALUES[key]:
            policy[key] = value
            sources[key] = f"config repo kit.toml defaults.{key}"
        elif value is not None:
            problems.append(f"kit.toml sets defaults.{key} to {value!r}, which is not one of {', '.join(POLICY_VALUES[key])}, so it is ignored.")
    for key, value in rows.items():
        if key in POLICY_VALUES and value not in POLICY_VALUES[key]:
            raise ConfigError(f"{path}: policy {key} must be one of {', '.join(POLICY_VALUES[key])}")
        if key not in POLICY_VALUES:
            problems.append(f"{path} sets policy {key}, which agent-kit-sync does not know, so it has no effect. Check its spelling; the opt-out from the config repo's policy is repository_policy = \"ignore\".")
        policy[key] = value
        sources[key] = "this machine's machine.toml"
    repository = _kit_value(layout, "policy")
    if policy.get("repository_policy", "follow") == "ignore":
        if repository:
            notes.append(f"This machine ignores the config repo's [policy] table, because {path} sets repository_policy = \"ignore\".")
        return policy, sources, notes, problems
    refused = repository_policy_problems(repository)
    if refused:
        problems.extend(f"kit.toml: {problem}." for problem in refused)
        problems.append("Because of that, this machine ignores the whole [policy] table of kit.toml and keeps its own rows until the config repo is corrected.")
        return policy, sources, notes, problems
    for key, value in (repository or {}).items():
        if key in rows and rows[key] != value:
            sources[key] = f"config repo kit.toml [policy]; this machine's own row says {rows[key]}"
            notes.append(f"The config repo's [policy] sets {key} = {value}, which replaces this machine's own row ({rows[key]}). Set repository_policy = \"ignore\" in {path} to keep this machine's rows.")
        else:
            sources[key] = "config repo kit.toml [policy]"
        policy[key] = value
    return policy, sources, notes, problems


def policy_lines(machine: Machine) -> List[str]:
    """One line per policy row with its value and where it came from, for `status` and `doctor`.

    Rows no file sets are shown too: `repository_policy` as follow, and `skills` as left to the
    rows for new items and changes, which is what an unset `skills` row means.
    """
    shown = dict(machine.policy)
    shown.setdefault("repository_policy", "follow")
    shown.setdefault("skills", "not set, so new_items, code_changes, and other_changes decide skills")
    return [f"  {key} = {value} ({machine.policy_sources.get(key, 'default')})" for key, value in sorted(shown.items()) if key in POLICY_VALUES]


def module_applies(module: Module, machine: Machine, runtimes: Dict[str, bool]) -> Optional[str]:
    """Return None when the module applies here, else the reason it is skipped."""
    req = module.requires
    systems = req.get("os")
    if systems and machine.os not in systems:
        return f"needs {', '.join(systems)}"
    excluded_tags = [tag for tag in req.get("exclude_tags", []) if tag in machine.tags]
    if excluded_tags:
        return f"excluded by tag {', '.join(excluded_tags)}"
    missing_tags = [tag for tag in req.get("tags", []) if tag not in machine.tags]
    if missing_tags:
        return f"needs tag {', '.join(missing_tags)}"
    missing_runtimes = [name for name in req.get("runtimes", []) if not runtimes.get(name)]
    if missing_runtimes:
        return f"needs {', '.join(missing_runtimes)}"
    missing_apps = [app for app in req.get("apps", []) if app not in machine.apps]
    if missing_apps:
        return f"needs {', '.join(missing_apps)}"
    if not any(app in machine.apps for app in module.apps):
        return "targets no app on this machine"
    return None
