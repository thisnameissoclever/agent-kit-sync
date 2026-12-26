"""Kiro's copy of a subagent definition: a JSON agent file, and carrying an edit of it back.

Kiro accepts Markdown and JSON agent files, but Kiro CLI 3.8.1 lists only JSON ones, so
agent-kit-sync writes JSON with name, description, prompt, tools, and, only when the source
sets kiro.model, model. It never writes permissions or anything else that approves a tool
ahead of time. See https://kiro.dev/docs/custom-agents/configuration-reference.md.

Kiro agents keep Kiro's default resources (steering files, skills, and AGENTS.md), so no
`resources` entry is written; declaring `file://` resources would replace the parent's
resources when the agent runs as a subagent.
"""

from __future__ import annotations

import json
import re
from typing import Dict, List, Optional, Tuple

from .render import (ONLY_END, ONLY_START, RenderError, Values, carry_back_text, front_entries,
                     render_text, split_frontmatter, substitute, yaml_quote, yaml_scalar, FRONT_KEY)

# Claude Code's tool names and the Kiro category each one falls in. A denial removes the whole category.
SELECTORS = {
    "Read": "read", "Grep": "read", "Glob": "read", "LS": "read",
    "Write": "write", "Edit": "write", "MultiEdit": "write", "NotebookEdit": "write",
    "Bash": "shell", "PowerShell": "shell", "BashOutput": "shell", "KillShell": "shell", "KillBash": "shell",
    "WebFetch": "web", "WebSearch": "web",
    "Agent": "subagent", "Task": "subagent",
}
# These only read or stop a shell that is already running. Kiro's shell selectors can run any command, so
# allowing one grants nothing, and denying one still removes the category.
NO_GRANT = frozenset({"BashOutput", "KillShell", "KillBash"})
# Where Kiro has a tool of its own for one of them, an allow list names that tool instead of the category.
# See https://kiro.dev/docs/tools.md.
OWN_TOOLS = {"Glob": "file_search", "Grep": "grep_search", "LS": "list_directory", "WebFetch": "web_fetch",
             "WebSearch": "remote_web_search"}
# Claude Code's other tool names, past and present, which have no Kiro selector, so denying one changes nothing.
# See https://code.claude.com/docs/en/tools-reference.md.
UNMAPPED = frozenset("""Artifact AskUserQuestion CodeHost CronCreate CronDelete CronList EndConversation EnterPlanMode
EnterWorktree ExitPlanMode ExitWorktree LSP ListAgents ListConnectors ListMcpResourcesTool ListPlugins ListSkills
McpEvents Monitor NotebookRead PushNotification REPL ReadMcpResourceDirTool ReadMcpResourceTool ReadNotifications
RemoteTrigger ReportFindings ScheduleWakeup SearchMcpRegistry SearchPlugins SearchSkills SendFeedback SendMessage
SendUserFile SendUserMessage ShareOnboardingGuide Skill SlashCommand StructuredOutput SubagentHandback
SuggestConnectors SuggestPluginInstall SuggestSkills TaskCreate TaskGet TaskList TaskOutput TaskStop TaskUpdate
TeamCreate TeamDelete TodoRead TodoWrite ToolSearch WaitForMcpServers Workflow propose_skills""".split())
# The documented selector for every built-in tool, written when the source names no tools.
ALL_BUILTIN = "@builtin"
CATEGORIES = ("read", "write", "shell", "web", "subagent")
# The JSON keys an edited copy can change and have carried back.
KEYS = ("name", "description", "prompt", "tools", "model")
OWN_FIELDS = ("kiro.tools", "kiro.model")
TOOL_FIELDS = ("claude.tools", "tools", "claude.disallowedTools", "disallowedTools")
# Claude Code's and Cursor's settings that make a subagent read-only.
MODE_FIELDS = ("permissionMode", "claude.permissionMode")
READONLY_FIELDS = ("readonly", "cursor.readonly")
# Every value those fields may hold, in lower case, with "" for an empty one. Anything else refuses the copy.
MODE_VALUES = ("", "default", "manual", "acceptedits", "auto", "dontask", "bypasspermissions", "plan")
READONLY_VALUES = ("", "true", "yes", "on", "false", "no", "off")
# One tool name, such as Bash, Bash(git:*), mcp__server__*, @server/tool, or *.
TOOL_NAME = re.compile(r"(\*|@\*|@?\w[\w.*?/-]*)(\([^()]*(\([^()]*\)[^()]*)*\))?")
# A restricting field written in a way the header reader would not see, such as with a space before the colon.
HIDDEN_KEY = re.compile(r"""["']?(\w+\.)?(tools|disallowedTools|permissionMode|readonly)(["']\s*|\s+):""")


def _header_line(line: str, values: Optional[Values]) -> str:
    return line if values is None else substitute(line, values, header=True)


def _entries(source: str, lines: List[str], start: int, end: int) -> List[Tuple[str, int, int]]:
    """The header fields this copy is built from, as (key, first line, line after the last)."""
    if any(ONLY_START.match(line) or ONLY_END.match(line) for line in lines[start:end + 1]):
        raise RenderError("a {{kit.only}} block is in the header block; write a field for one app with its name in front, such as kiro.tools")
    for line in lines[start + 1:end]:
        if HIDDEN_KEY.match(line):
            raise RenderError(f"write the field name in {line.strip()!r} plainly, with no quotes and no space before the colon")
    wanted = []
    seen = set()
    for key, first, after in front_entries(lines, start, end):
        if key in TOOL_FIELDS + MODE_FIELDS + READONLY_FIELDS + OWN_FIELDS:
            if key in seen:   # Which value the app would use is not defined, so neither may widen the copy.
                raise RenderError(f"field {key} is written more than once")
            seen.add(key)
        if key.startswith("kiro.") and key not in OWN_FIELDS:
            raise RenderError(f"agent-kit-sync writes only kiro.tools and kiro.model to a Kiro agent, not {key}")
        if key in ("name", "description") or key in TOOL_FIELDS + MODE_FIELDS + READONLY_FIELDS + OWN_FIELDS:
            wanted.append((key, first, after))
    return wanted


def kiro_markdown(source: str, values: Values) -> str:
    """The source with this machine's values filled in, still Markdown, for local override text to go around."""
    lines = source.splitlines(keepends=True)
    _, start, end = split_frontmatter(source)
    if start < 0:
        return render_text(source, values).text
    for _key, first, after in _entries(source, lines, start, end):
        lines[first:after] = [_header_line(line, values) for line in lines[first:after]]
    return "".join(lines[:end + 1]) + render_text("".join(source.splitlines(keepends=True)[end + 1:]), values, end + 1).text


def _fields(source: str, values: Optional[Values]) -> Tuple[Dict[str, object], str, int]:
    """The header fields this copy is built from, the rendered body, and the body's first source line.

    With no `values`, the source is already rendered, so nothing in it is read as a placeholder.
    """
    lines = source.splitlines(keepends=True)
    _, start, end = split_frontmatter(source)
    fields: Dict[str, object] = {}
    if start < 0:
        return fields, source if values is None else render_text(source, values).text, 0
    for key, first, after in _entries(source, lines, start, end):
        first_value = _header_line(FRONT_KEY.match(lines[first]).group(2), values).strip()
        more = [_header_line(line, values).rstrip("\r\n") for line in lines[first + 1:after]]
        more = [line for line in more if line.strip() and not line.lstrip().startswith("#")]
        if key.endswith("ools"):
            fields[key] = _names(first_value, more, key)
        elif key in MODE_FIELDS + READONLY_FIELDS:
            fields[key] = _setting(first_value, more, key)
        else:
            fields[key] = _scalar(first_value, more)
    body = "".join(lines[end + 1:])
    return fields, body if values is None else render_text(body, values, end + 1).text, end + 1


def _setting(first: str, more: List[str], key: str) -> str:
    """The value of a read-only setting, in lower case. An unknown one refuses the copy, so it cannot widen it."""
    first = _uncommented(first)
    more = [_uncommented(line.strip()) for line in more]
    if not first and more:
        first, more = more[0], more[1:]
    value = str(_scalar(first, ["  " + line for line in more])).strip()
    known = MODE_VALUES if key in MODE_FIELDS else READONLY_VALUES
    if value.lower() not in known:
        raise RenderError(f"field {key} holds {value!r}, which is not a value agent-kit-sync knows")
    return value.lower()


def _scalar(first: str, more: List[str]):
    """A header value written on one line, as a | or > block, or continued on indented lines."""
    if not more:
        return yaml_scalar(first)
    if first[:1] in ("|", ">"):
        indent = min(len(line) - len(line.lstrip()) for line in more)
        return ("\n" if first[0] == "|" else " ").join(line[indent:].rstrip() for line in more)
    return yaml_scalar(" ".join([first] + [line.strip() for line in more]).strip())


def _uncommented(text: str) -> str:
    """One line of a header value without a trailing YAML comment. A `#` inside quotes is part of the value."""
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote and not (quote == '"' and text[index - 1] == "\\"):
                quote = ""
        elif char in "\"'" and (not text[:index].rstrip() or text[:index].rstrip()[-1] in "[,"):
            quote = char
        elif char == "#" and (index == 0 or text[index - 1] in " \t"):
            return text[:index].rstrip()
    return text.strip()


def _unquoted(text: str) -> str:
    """The value of one quoted YAML scalar, or the text as it is when it is not one."""
    if re.fullmatch(r"""\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'""", text):
        return str(yaml_scalar(text))
    return text


def _names(first: str, more: List[str], key: str) -> List[str]:
    """A list of tool names, read as YAML reads it: `a, b`, `"a, b"`, `[a, "b"]`, or one `- a` line each.

    Anything that does not come out as tool names refuses the copy, so a denial is never dropped unread.
    """
    first = _uncommented(first)
    # A comma inside parentheses, as in Bash(git add:*, git commit:*), does not separate two names.
    comma = r",(?![^()]*\))"
    if first.startswith("["):
        text = " ".join([first] + [_uncommented(line.strip()) for line in more])
        if not text.endswith("]"):
            raise RenderError(f"field {key} opens a [list] without closing it")
        items = re.split(comma, text[1:-1])
    elif more:
        if first or not all(line.lstrip().startswith("- ") for line in more):
            raise RenderError(f"field {key} must be a comma-separated list, a [list], or one - item per line")
        items = [_uncommented(line.lstrip()[2:].strip()) for line in more]
    else:
        items = [] if first == "null" else re.split(comma, _unquoted(first))
    names = [_unquoted(item.strip()).strip() for item in items if item.strip()]
    for name in names:
        if not TOOL_NAME.fullmatch(name):
            raise RenderError(f"field {key} holds {name!r}, which is not a tool name")
    return names


def _selector(name: str) -> Optional[str]:
    if name == "*":
        return "*"
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__"):].partition("__")
        return "@" + server + ("/" + tool if tool and tool != "*" else "")
    return SELECTORS.get(name)


def _granted(name: str) -> Optional[str]:
    """The selector that a tools entry gives the Kiro agent, or None when it gives nothing."""
    return None if name in NO_GRANT else OWN_TOOLS.get(name) or _selector(name)


def _denied(name: str) -> Optional[str]:
    """The selector that a disallowedTools entry takes away, or None for a tool Kiro has no selector for."""
    # A scoped rule such as Bash(git:*) cannot be expressed, so it takes the whole category.
    base = name.partition("(")[0]
    if ("*" in base or "?" in base) and not (base in ("*", "mcp__*") or re.fullmatch(r"mcp__[^*?]+__\*", base)):
        raise RenderError(f"disallowedTools holds {name!r}; Kiro cannot express that wildcard, only mcp__* or mcp__SERVER__*")
    if base != "*" and base not in SELECTORS and base not in UNMAPPED and not (base.startswith("mcp__") and len(base) > len("mcp__")):
        raise RenderError(f"disallowedTools holds {name!r}, which is not a tool name agent-kit-sync knows")
    return _selector(base)


def _source_tools(fields: Dict[str, object]) -> Optional[List[str]]:
    for key in ("claude.tools", "tools"):
        if key in fields:
            return fields[key]
    return None


def _disallowed(fields: Dict[str, object]) -> List[str]:
    """Every denial: the plain field and the claude. one both count."""
    return [name for key in ("claude.disallowedTools", "disallowedTools") for name in fields.get(key, [])]


# Kiro's category for each tool ID that a kiro.tools line may name on its own.
TOOL_CATEGORY = {
    "fs_read": "read", "read_file": "read", "list_directory": "read", "grep_search": "read", "file_search": "read",
    "fs_write": "write", "fs_append": "write", "str_replace": "write", "delete_file": "write", "code": "write",
    "semantic_rename": "write", "smart_relocate": "write",
    "execute_bash": "shell", "execute_pwsh": "shell", "control_bash_process": "shell", "control_pwsh_process": "shell",
    "web_fetch": "web", "remote_web_search": "web", "invoke_sub_agent": "subagent",
}


def _allowed(selector: str, denied: List[str]) -> List[str]:
    """What is left of one selector once the denied ones are taken out. Where Kiro cannot say "all of this
    except that", the whole selector goes."""
    if not denied:
        return [selector]
    if "*" in denied:
        return []
    if selector in ("*", ALL_BUILTIN):
        return [category for category in CATEGORIES if category not in denied]
    name = selector[len("@builtin/"):] if selector.startswith("@builtin/") else selector
    if "*" in name or "?" in name:
        return []   # A wildcard could reach a denied tool.
    servers = [d for d in denied if d.startswith("@")]
    if name == "@mcp" or name.startswith("mcp_"):
        blocked = bool(servers)
    elif name.startswith("@"):
        blocked = any(d == "@*" or d == name or d.startswith(name + "/") or name.startswith(d + "/") for d in servers)
    else:
        category = "subagent" if name.startswith("subagent/") else name if name in CATEGORIES else TOOL_CATEGORY.get(name)
        blocked = category is None or category in denied   # An unknown name could be a denied tool.
    return [] if blocked else [selector]


def _read_only(fields: Dict[str, object]) -> bool:
    return (any(fields.get(key) == "plan" for key in MODE_FIELDS)
            or any(fields.get(key) in ("true", "yes", "on") for key in READONLY_FIELDS))


def _tools(fields: Dict[str, object]) -> List[str]:
    """The agent's tools list, without anything the source denies, also when kiro.tools sets it. A read-only
    agent is denied writing and shell commands. A list
    works on both engines, as excludedTools would not."""
    denied = [d for d in (_denied(name) for name in _disallowed(fields)) if d]
    if _read_only(fields):
        denied += ["write", "shell"]
    if "kiro.tools" in fields:
        selectors = list(fields["kiro.tools"])
    else:
        named = _source_tools(fields)
        selectors = [ALL_BUILTIN] if named is None else [s for s in map(_granted, named) if s]
        # A category already holds its own tools, so they are not listed beside it.
        selectors = [s for s in selectors if TOOL_CATEGORY.get(s) not in selectors]
    tools: List[str] = []
    for selector in selectors:
        tools.extend(kept for kept in _allowed(selector, denied) if kept not in tools)
    return tools


def unmapped_tools(source: str, values: Optional[Values]) -> List[str]:
    """The tool names the source lists that the Kiro agent does not get."""
    fields = _fields(source, values)[0]
    if "kiro.tools" in fields:
        return []
    return [name for name in (_source_tools(fields) or []) if _granted(name) is None]


def render_agent_kiro(source: str, values: Optional[Values]) -> str:
    fields, body, _line = _fields(source, values)
    if "name" not in fields:
        raise RenderError("a subagent definition needs a name field")
    agent: Dict[str, object] = {"name": str(fields["name"])}
    if "description" in fields:
        agent["description"] = str(fields["description"])
    agent["prompt"] = body
    agent["tools"] = _tools(fields)
    if "kiro.model" in fields:
        agent["model"] = str(fields["kiro.model"])
    return json.dumps(agent, indent=2, ensure_ascii=False) + "\n"


def render_plain_agent_kiro(markdown: str) -> str:
    """The Kiro agent for a Claude-style subagent file that has no `kiro.` lines and no machine values to fill in.

    disallowedTools, `permissionMode: plan`, and `readonly: true` limit what the agent may do, and an unreadable
    tool list raises RenderError.
    """
    return render_agent_kiro(markdown, Values(home="", projects="", worktrees="", module="", app="kiro", os="", cli="", hooks={}))


def _parsed(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise RenderError(f"the edited Kiro agent file is not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise RenderError("the edited Kiro agent file is not a JSON object")
    return data


def carry_back_agent_kiro(source: str, old_render: str, edited: str, values: Values) -> str:
    """Map an edit of the Kiro JSON copy back to the Markdown source."""
    new, old = _parsed(edited), _parsed(old_render)
    if old != json.loads(render_agent_kiro(source, values)):
        raise RenderError("the subagent definition changed since this copy was written")
    lines = source.splitlines(keepends=True)
    _, start, end = split_frontmatter(source)
    if start < 0:
        raise RenderError("a subagent definition needs a --- header block")
    ranges = {key: (first, after) for key, first, after in front_entries(lines, start, end)}
    replaced: Dict[int, Tuple[int, str]] = {}
    additions: List[str] = []
    for key in sorted(set(old) | set(new)):
        if key == "prompt" or old.get(key) == new.get(key):
            continue
        if key not in KEYS:
            raise RenderError(f"the Kiro field {key} has no place in the module's file; make this change there, or remove it")
        source_key = {"tools": "kiro.tools", "model": "kiro.model"}.get(key, key)
        value = new.get(key)
        if value is None:
            if key == "name" or source_key not in ranges:
                raise RenderError(f"the Kiro field {key} cannot be removed here; make this change in the module's file")
            line = ""
        elif key == "tools":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise RenderError("the Kiro field tools must be a list of names")
            fields = _fields(source, values)[0]
            if _tools(dict(fields, **{"kiro.tools": value})) != value:
                raise RenderError("the edit adds a tool that disallowedTools or a read-only setting denies; make this change in the module's file")
            line = f"{source_key}: {json.dumps(value)}\n"
        elif isinstance(value, str) and "\n" not in value:
            line = f"{source_key}: {yaml_quote(value)}\n"
        else:
            raise RenderError(f"the Kiro field {key} must be one line of text")
        if source_key in ranges:
            first, after = ranges[source_key]
            replaced[first] = (after, line)
        else:
            additions.append(line)
    header: List[str] = []
    number = 0
    while number < end:
        if number in replaced:
            after, line = replaced[number]
            header.append(line)
            number = after
        else:
            header.append(lines[number])
            number += 1
    old_body, new_body = str(old.get("prompt", "")), str(new.get("prompt", ""))
    source_body = "".join(lines[end + 1:])
    body = source_body if old_body == new_body else carry_back_text(source_body, old_body, new_body, values, end + 1)
    return "".join(header + additions) + lines[end] + body
