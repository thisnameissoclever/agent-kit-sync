"""Kiro: agents, skills, steering files, MCP servers, and hooks, all in fake home folders."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import TwoMachines, as_home, git
from test_antigravity import _write_test_launcher

from agent_kit_sync import cli, commands, dispatch, kiro, kiro_agents, kiro_rules, paths, processes, project_scope, register, render, setup
from agent_kit_sync.fsutil import sha256
from agent_kit_sync.model import Machine as MachineModel
from agent_kit_sync.paths import Layout, os_name
from agent_kit_sync import engine as engine_module
from agent_kit_sync.plan import scoped_routes
from agent_kit_sync.state import Alerts, Held, Index


def _values(app="kiro"):
    return render.Values(home="/home/sample", projects="/home/sample/Projects", worktrees="", module="/kit/m", app=app, os="linux", cli="kit", hooks={})


def _agent(header: str, body: str = "Help.\n") -> str:
    return "---\nname: helper\ndescription: Helps\n" + header + "---\n" + body


def _render(header: str) -> dict:
    return json.loads(kiro_agents.render_agent_kiro(_agent(header), _values()))


class HomeTests(unittest.TestCase):
    def test_kiro_home_is_honored_only_where_kiro_would_use_it(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-home-") as folder:
            home = Path(folder) / "home"
            home.mkdir()
            elsewhere = Path(folder) / "profile"
            with as_home(home):
                self.assertEqual(paths.default_app_home("kiro"), home / ".kiro")
                os.environ["KIRO_HOME"] = str(elsewhere)
                self.assertEqual(paths.default_app_home("kiro"), elsewhere)
                for refused in ("relative", str(home), str(home.parent), Path(folder).anchor):
                    os.environ["KIRO_HOME"] = refused
                    self.assertEqual(paths.default_app_home("kiro"), home / ".kiro", refused)

    def test_kiro_is_detected_by_its_folder_or_its_program(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-detect-") as folder:
            home = Path(folder)
            with as_home(home):
                with mock.patch.object(paths.shutil, "which", return_value=None):
                    self.assertNotIn("kiro", paths.detect_apps())
                    (home / ".kiro").mkdir()
                    self.assertIn("kiro", paths.detect_apps())
                    (home / ".kiro").rmdir()
                with mock.patch.object(paths.shutil, "which", side_effect=lambda name: "x" if name == "kiro-cli" else None):
                    self.assertIn("kiro", paths.detect_apps())

    def test_an_installed_app_that_machine_toml_leaves_out_is_named(self):
        machine = SimpleNamespace(apps=["claude"])
        with mock.patch.object(commands, "detect_apps", return_value={"claude": Path("a"), "kiro": Path("b")}):
            lines = commands.unlisted_apps(machine)
        self.assertEqual(len(lines), 1)
        self.assertIn('leaves out "kiro"', lines[0])


class AgentRenderTests(unittest.TestCase):
    def test_claude_tools_map_to_kiro_selectors_and_nothing_is_pre_approved(self):
        agent = _render("claude.tools: Read, Grep, Glob, Write, Edit, Bash, WebFetch, WebSearch, mcp__sample__lookup\nclaude.model: sonnet\n")
        self.assertEqual(agent["tools"], ["read", "write", "shell", "web_fetch", "remote_web_search", "@sample/lookup"])
        self.assertEqual(sorted(agent), ["description", "name", "permissions", "prompt", "tools"])
        self.assertEqual(agent["prompt"], "Help.\n")

    def test_every_copy_has_an_empty_rule_list_so_kiro_does_not_upgrade_it(self):
        # Without a permissions block Kiro takes web_fetch for an old name and adds web and an allow rule.
        for header in ("", "tools: WebFetch\n", "kiro.tools: [fs_read, web_search]\n", "readonly: true\n"):
            with self.subTest(header=header):
                self.assertEqual(_render(header)["permissions"], {"rules": []})
                plain = json.loads(kiro_agents.render_plain_agent_kiro(_agent(header)))
                self.assertEqual(plain["permissions"], {"rules": []})

    def test_a_permission_rule_added_to_a_copy_is_not_carried_back(self):
        source = _agent("tools: Read\n")
        old = kiro_agents.render_agent_kiro(source, _values())
        rules = {"rules": [{"capability": "fs_read", "match": ["./**"], "effect": "allow"}]}
        for edited in (dict(json.loads(old), permissions=rules), {k: v for k, v in json.loads(old).items() if k != "permissions"}):
            with self.assertRaisesRegex(render.RenderError, "permissions"):
                kiro_agents.carry_back_agent_kiro(source, old, json.dumps(edited), _values())

    def test_no_tools_field_gives_the_built_in_tools(self):
        self.assertEqual(_render("")["tools"], ["@builtin"])

    def test_kiro_fields_set_tools_and_model(self):
        agent = _render('claude.tools: Bash\nkiro.tools: ["read", "web"]\nkiro.model: sample-model\nmodel: other\n')
        self.assertEqual((agent["tools"], agent["model"]), (["read", "web"], "sample-model"))

    def test_block_lists_and_block_descriptions_are_read(self):
        source = "---\nname: helper\ndescription: >\n  Helps with\n  sample tasks\ntools:\n  - Read\n  - Bash\n---\nHelp.\n"
        agent = json.loads(kiro_agents.render_agent_kiro(source, _values()))
        self.assertEqual(agent["description"], "Helps with sample tasks")
        self.assertEqual(agent["tools"], ["read", "shell"])

    def test_restrictions_are_never_widened(self):
        self.assertEqual(_render("claude.tools: Read, Bash(git add:*, git commit:*)\n")["tools"], ["read"])
        self.assertEqual(_render("claude.disallowedTools: Write\n")["tools"], ["read", "shell", "web", "subagent"])
        self.assertEqual(_render("tools: mcp__sample, Read\ndisallowedTools: mcp__sample__remove\n")["tools"], ["read"])
        self.assertEqual(_render("tools: Read, Edit\ndisallowedTools: Write\n")["tools"], ["read"])

    def test_a_denied_tool_is_never_rendered(self):
        self.assertEqual(_render('tools: "*"\ndisallowedTools: Write\n')["tools"], ["read", "shell", "web", "subagent"])
        self.assertEqual(_render('tools: "*"\ndisallowedTools: mcp__sample\n')["tools"], ["read", "write", "shell", "web", "subagent"])
        self.assertEqual(_render('tools: "*"\n')["tools"], ["*"])
        self.assertEqual(_render('kiro.tools: ["@sample/remove", "@other"]\ndisallowedTools: mcp__sample\n')["tools"], ["@other"])
        self.assertEqual(_render('kiro.tools: ["@sample", "read"]\ndisallowedTools: mcp__sample__remove\n')["tools"], ["read"])
        self.assertEqual(_render('kiro.tools: ["@builtin", "@mcp", "fs_write", "knowledge"]\ndisallowedTools: Write, mcp__sample\n')["tools"],
                         ["read", "shell", "web", "subagent"])
        self.assertEqual(_render('tools: Read, mcp__sample__lookup\ndisallowedTools: mcp__*\n')["tools"], ["read"])
        with self.assertRaisesRegex(kiro_agents.KiroRefused, "no tool is left"):
            _render('tools: Read\ndisallowedTools: "*"\n')

    def test_no_selector_that_could_reach_a_denied_tool_is_kept(self):
        for denied in ("Agent", "Task"):
            self.assertEqual(_render(f'kiro.tools: ["subagent/reviewer", "read"]\ndisallowedTools: {denied}\n')["tools"], ["read"])
        self.assertEqual(_render('kiro.tools: ["subagent/reviewer"]\ndisallowedTools: Bash\n')["tools"], ["subagent/reviewer"])
        self.assertEqual(_render('kiro.tools: ["execute_*", "web"]\ndisallowedTools: Bash\n')["tools"], ["web"])
        self.assertEqual(_render('kiro.tools: ["fs_*", "@sample/*", "made_up", "web"]\ndisallowedTools: Write\n')["tools"], ["web"])
        self.assertEqual(_render('kiro.tools: ["execute_*", "made_up"]\n')["tools"], ["execute_*", "made_up"])

    def test_an_edit_that_adds_a_denied_tool_is_not_carried_back(self):
        source = _agent("tools: Read\ndisallowedTools: Write\n")
        old = kiro_agents.render_agent_kiro(source, _values())
        edited = json.dumps(dict(json.loads(old), tools=["read", "write"]))
        with self.assertRaisesRegex(render.RenderError, "disallowedTools"):
            kiro_agents.carry_back_agent_kiro(source, old, edited, _values())

    def test_tools_without_a_selector_are_reported(self):
        source = _agent("claude.tools: Read, TodoWrite\n")
        self.assertEqual(kiro_agents.unmapped_tools(source, _values()), ["TodoWrite"])

    def test_other_kiro_fields_are_refused(self):
        with self.assertRaises(render.RenderError):
            _render("kiro.permissions: all\n")

    def test_other_apps_drop_kiro_fields(self):
        text = render.render_agent_md(_agent("kiro.tools: read\n"), "claude", _values("claude")).text
        self.assertNotIn("kiro", text)

    def test_edits_of_the_json_copy_are_carried_back(self):
        source = _agent("claude.tools: Read\ncodex.sandbox_mode: workspace-write\n", "Keep {{kit.projects}}.\n")
        old = kiro_agents.render_agent_kiro(source, _values())
        edited = json.loads(old)
        edited.update(description="Helps more", tools=["read", "shell"], model="sample-model")
        edited["prompt"] += "Check twice.\n"
        new = kiro_agents.carry_back_agent_kiro(source, old, json.dumps(edited), _values())
        self.assertIn("claude.tools: Read\n", new)
        self.assertIn('kiro.tools: ["read", "shell"]\n', new)
        self.assertIn("kiro.model: sample-model\n", new)
        self.assertIn("description: Helps more\n", new)
        self.assertIn("Keep {{kit.projects}}.\nCheck twice.\n", new)
        self.assertEqual(json.loads(kiro_agents.render_agent_kiro(new, _values())), edited)

    def test_added_permissions_cannot_be_carried_back(self):
        source = _agent("")
        old = kiro_agents.render_agent_kiro(source, _values())
        edited = dict(json.loads(old), permissions={"rules": [{"capability": "all", "effect": "allow"}]})
        with self.assertRaises(render.RenderError):
            kiro_agents.carry_back_agent_kiro(source, old, json.dumps(edited), _values())
        with self.assertRaises(render.RenderError):
            kiro_agents.carry_back_agent_kiro(source, old, "{not json", _values())


class RestrictionFormTests(unittest.TestCase):
    """Header forms YAML reads, which must never leave a denied tool in the Kiro agent."""

    DENY = ("Write, Edit, Bash", "Write, Edit, Bash # read only", "[Write, Edit, Bash] # ro", "[Write, Edit, Bash]", '"Write, Edit, Bash"',
            "'Write, Edit, Bash' # ro", '["Write", "Edit", "Bash"]', "['Write', 'Edit', 'Bash'] # ro", "\n- Write\n- Edit # no edits\n- 'Bash'",
            "# ro\n  - Write\n  - Edit\n  - Bash", "[Write,\n  Edit,\n  Bash]", "Write, Edit, Bash(git push:*) # ro")

    def test_every_form_of_a_denial_is_read(self):
        for value in self.DENY:
            for key in ("disallowedTools", "claude.disallowedTools"):
                with self.subTest(key=key, value=value):
                    self.assertEqual(_render(f"{key}: {value}\n")["tools"], ["read", "web", "subagent"])

    def test_every_form_of_a_tool_list_is_read(self):
        for value in ("Read, Bash # c", "[Read, Bash] # c", '"Read, Bash"', "['Read', \"Bash\"]", "\n- Read\n- Bash # c"):
            with self.subTest(value=value):
                self.assertEqual(_render(f"tools: {value}\n")["tools"], ["read", "shell"])

    def test_an_entry_that_is_not_a_tool_name_refuses_the_copy(self):
        for header in ("disallowedTools: Bash]\n", 'disallowedTools: "Write\n', "disallowedTools: [Bash\n", "disallowedTools: Write Edit\n",
                       "disallowedTools: >\n  Bash\n", "disallowedTools: {Bash: no}\n", "disallowedTools: *anchor, Bash]\n",
                       'tools: Read, "Bash\n', '"disallowedTools": Bash\n', "disallowedTools : Bash\n"):
            with self.subTest(header=header), self.assertRaisesRegex(render.RenderError, "tool|field"):
                _render(header)

    def test_a_known_tool_without_a_selector_is_still_ignored(self):
        self.assertEqual(_render("tools: Read, TodoWrite\ndisallowedTools: TodoWrite\n")["tools"], ["read"])

    def test_a_read_only_agent_gets_no_write_or_shell(self):
        for header in ("permissionMode: plan\n", "permissionMode: 'plan' # safe\n", "claude.permissionMode: plan\n", "readonly: true\n",
                       "readonly: true # safe\n", "cursor.readonly: true\n"):
            with self.subTest(header=header):
                self.assertEqual(_render(header)["tools"], ["read", "web"])
                self.assertEqual(_render(header + "tools: Read, Write, Bash\n")["tools"], ["read"])
                self.assertEqual(_render(header + 'kiro.tools: ["*", "fs_write", "execute_bash"]\n')["tools"], ["read", "web"])
                plain = kiro_agents.render_plain_agent_kiro(_agent(header))
                self.assertEqual(json.loads(plain)["tools"], ["read", "web"])
        for header in ("permissionMode: default\n", "readonly: false\n"):
            self.assertEqual(_render(header)["tools"], ["@builtin"], header)


class ReadOnlyValueTests(unittest.TestCase):
    NEXT_LINE = ("readonly:\n  true", "permissionMode:\n  plan", "permissionMode: >-\n  plan", "permissionMode: |\n  plan",
                 "readonly: # c\n  true", 'claude.permissionMode:\n  "plan"')
    REFUSED = ("readonly: !!bool true", "permissionMode: &a plan", "permissionMode: plam", "readonly: maybe", "readonly: 1",
               "permissionMode:\n  - plan", "permissionMode: *a")

    def renderers(self, header):
        yield lambda: _render(header + "\n")["tools"]
        yield lambda: json.loads(kiro_agents.render_plain_agent_kiro(_agent(header + "\n")))["tools"]

    def test_a_value_on_a_later_line_is_read(self):
        for header in self.NEXT_LINE:
            for tools in self.renderers(header):
                with self.subTest(header=header):
                    self.assertEqual(tools(), ["read", "web"])

    def test_an_unknown_value_refuses_the_copy(self):
        for header in self.REFUSED:
            for tools in self.renderers(header):
                with self.subTest(header=header), self.assertRaisesRegex(render.RenderError, "permissionMode|readonly"):
                    tools()

    def test_every_real_value_is_accepted(self):
        for mode in ("default", "manual", "acceptEdits", "auto", "bypassPermissions", ""):
            self.assertEqual(_render(f"permissionMode: {mode}\n")["tools"], ["@builtin"], mode)
        for value in ("false", "False", "no", "off", ""):
            self.assertEqual(_render(f"readonly: {value}\n")["tools"], ["@builtin"], value)
        with self.assertRaisesRegex(kiro_agents.KiroRefused, "dontAsk"):
            _render("permissionMode: dontAsk\n")


class ToolNameTests(unittest.TestCase):
    def test_a_denial_that_is_not_understood_refuses_the_copy(self):
        for name in ("Bahs", "bash", "fs_write", "execute_bash", "Wr*", "Bash*", "@sample/remove"):
            with self.subTest(name=name), self.assertRaisesRegex(render.RenderError, re.escape(name)):
                _render(f"disallowedTools: {name}\n")

    def test_a_partial_mcp_wildcard_denial_refuses_the_copy(self):
        for header in ("tools: mcp__srv__write_file\ndisallowedTools: mcp__srv__write_*\n", "tools: mcp__server\ndisallowedTools: mcp__serv*\n",
                       "disallowedTools: mcp__srv__wri?e\n", "disallowedTools: mcp__*__write\n"):
            with self.subTest(header=header), self.assertRaisesRegex(render.RenderError, "mcp__"):
                _render(header)
        self.assertEqual(_render("tools: mcp__sample, Read\ndisallowedTools: mcp__sample__*\n")["tools"], ["read"])

    def test_known_names_with_no_selector_can_be_denied(self):
        names = "AskUserQuestion, ExitPlanMode, Skill, TodoWrite, TaskOutput, Monitor, NotebookRead, SendMessage, mcp__sample__x"
        for denied in (names, "null"):
            self.assertEqual(_render(f"tools: Read\ndisallowedTools: {denied}\n")["tools"], ["read"])

    def test_ls_and_the_background_shell_tools(self):
        self.assertEqual(_render("tools: LS\n")["tools"], ["list_directory"])
        self.assertNotIn("read", _render("disallowedTools: LS\n")["tools"])
        for name in ("BashOutput", "KillShell", "KillBash"):
            with self.subTest(name=name):
                # They only read or stop a shell that is already running, so allowing one grants nothing.
                with self.assertRaisesRegex(kiro_agents.KiroRefused, "no tool is left"):
                    _render(f"tools: {name}\n")
                self.assertEqual(_render(f"tools: Read, {name}\n")["tools"], ["read"])
                self.assertEqual(kiro_agents.unmapped_tools(_agent(f"tools: {name}\n"), _values()), [name])
                self.assertNotIn("shell", _render(f"disallowedTools: {name}\n")["tools"])

    def test_a_repeated_restriction_key_refuses_the_copy(self):
        for header in ("permissionMode: plan\npermissionMode: default\n", "readonly: true\nreadonly: false\n",
                       "disallowedTools: Bash\ndisallowedTools: Write\n", "tools: Read\ntools: Bash\n",
                       "claude.tools: Read\nclaude.tools: Bash\n", "claude.disallowedTools: Bash\nclaude.disallowedTools: Write\n",
                       "claude.permissionMode: plan\nclaude.permissionMode: default\n", "cursor.readonly: true\ncursor.readonly: false\n",
                       "kiro.tools: [read]\nkiro.tools: [shell]\n"):
            with self.subTest(header=header), self.assertRaisesRegex(render.RenderError, "more than once"):
                _render(header)

    def test_a_denial_or_read_only_setting_in_either_form_counts(self):
        for header in ("disallowedTools: Write\nclaude.disallowedTools: Bash\n", "claude.disallowedTools: Write\ndisallowedTools: Bash\n"):
            self.assertEqual(_render(header)["tools"], ["read", "web", "subagent"], header)
        for header in ("permissionMode: default\nclaude.permissionMode: plan\n", "claude.permissionMode: default\npermissionMode: plan\n",
                       "readonly: false\ncursor.readonly: true\n", "cursor.readonly: false\nreadonly: true\n"):
            self.assertEqual(_render(header)["tools"], ["read", "web"], header)

    def test_search_and_web_tools_map_to_kiros_own_tools(self):
        for name, tool in (("Glob", "file_search"), ("Grep", "grep_search"), ("WebFetch", "web_fetch"), ("WebSearch", "remote_web_search")):
            category = "web" if name.startswith("Web") else "read"
            with self.subTest(name=name):
                self.assertEqual(_render(f"tools: {name}\n")["tools"], [tool])
                with self.assertRaisesRegex(kiro_agents.KiroRefused, "no tool is left"):
                    _render(f"tools: {name}\ndisallowedTools: {name}\n")
                self.assertNotIn(category, _render(f"disallowedTools: {name}\n")["tools"])
        self.assertEqual(_render("tools: Read, Grep, Glob\n")["tools"], ["read"])


# Header lines added to a subagent, to show that none of them can widen the Kiro copy.
TOOL_VALUES = ("Read", "Bash", "Write, Agent", "*", "[Bash]", "")
VALUES = {
    "tools": TOOL_VALUES, "claude.tools": TOOL_VALUES, "disallowedTools": TOOL_VALUES, "claude.disallowedTools": TOOL_VALUES,
    "permissionMode": ("default", "manual", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan", ""),
    "claude.permissionMode": ("default", "manual", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan", ""),
    "readonly": ("true", "yes", "on", "false", "no", "off", ""), "cursor.readonly": ("true", "yes", "on", "false", "no", "off", ""),
    "codex.sandbox_mode": ("read-only", "workspace-write", "danger-full-access", "other"),
    "kiro.model": ("sample-model",),
}
# `kiro.tools: ...` written plainly is the author's own grant, so it is left out; its disguised forms are not.
UNMAPPED_KEYS = ("sampleKey", "Tools", "allowed-tools", "disallowed-tools", "readOnly", "permission-mode", "hooks", "mcpServers", "skills")
APP_NAMES = ("claude", "codex", "cursor", "antigravity", "kiro")


def _added_lines():
    lines = [f"{key}: {value}" for key, values in VALUES.items() for value in values]
    lines += [f"{key}: Bash" for key in UNMAPPED_KEYS]
    for app in APP_NAMES:
        for key in ("tools", "disallowedTools", "permissionMode", "readonly", "model", "effort", "color", "name", "experimental") + UNMAPPED_KEYS:
            if f"{app}.{key}" != "kiro.tools" and f"{app}.{key}" not in VALUES:
                lines.append(f"{app}.{key}: Bash")
    for key in ("tools", "claude.tools", "kiro.tools", "disallowedTools", "readonly"):
        lines += [f'"{key}": [shell]', f"'{key}': [shell]", f"{key} : [shell]", f"<<: {{{key}: [shell]}}", f"? {key}\n: [shell]",
                  f"  {key}: [shell]", f"{{{key}: [shell]}}"]
    return lines + ["  , Bash", "  Bash", "  - Bash", "- Bash"]


def _reach(tools) -> set:
    return set(kiro_agents.CATEGORIES) | (set(tools) - {"@builtin"}) if "@builtin" in tools else set(tools)


class HeaderTableTests(unittest.TestCase):
    def assert_never_wider(self, bases):
        for base in bases:
            allowed = _reach(_render(base)["tools"])
            own = base.splitlines(keepends=True)
            for line in _added_lines():
                for at in (0, len(own)):   # Before the base's fields, and after them.
                    header = "".join(own[:at]) + line + "\n" + "".join(own[at:])
                    try:
                        tools = _render(header)["tools"]
                    except render.RenderError:
                        continue
                    self.assertLessEqual(_reach(tools), allowed, repr(header))

    def test_no_added_line_widens_a_tool_list(self):
        self.assert_never_wider(("tools: Read\n", "claude.tools: Read, Bash\n", "tools: Read\ndisallowedTools: Write\n",
                                 "claude.tools: Read, Write\ncodex.sandbox_mode: read-only\n", "tools: [Read, Grep]\n"))

    def test_no_added_line_widens_a_kiro_grant(self):
        bases = ("kiro.tools: [read]\n", "tools: Bash\nkiro.tools: [read]\n",
                 "kiro.tools: [read, shell]\ndisallowedTools: Bash\n", "kiro.tools: [read, write]\nreadonly: true\n")
        for base in bases:
            self.assertEqual(_render(base)["tools"], ["read"], base)   # A denial or read-only setting still applies.
        self.assert_never_wider(bases)
        for line in ("hooks: {}", "mcpServers: [sample]", "permissionMode: dontAsk"):
            with self.subTest(line=line), self.assertRaises(kiro_agents.KiroRefused):
                _render(f"kiro.tools: [read]\n{line}\n")

    # Every field https://code.claude.com/docs/en/sub-agents documents for a subagent file.
    DOCUMENTED = (
        ("tools", "Read", "mapped"), ("disallowedTools", "Write", "mapped"), ("permissionMode", "plan", "mapped"),
        ("model", "sonnet", "inert"), ("effort", "high", "inert"), ("color", "red", "inert"),
        ("experimental", "\n  cacheTtl: 1h", "inert"), ("experimental", "\n  cacheTtl: 1h\n  other: true", "refused"),
        ("experimental", "{cacheTtl: 1h}", "refused"), ("maxTurns", "3", "refused"), ("autoCompactWindow", "200000", "inert"),
        ("skills", "[sample]", "refused"), ("mcpServers", "[sample]", "refused"), ("hooks", "{}", "refused"),
        ("memory", "user", "refused"), ("background", "true", "refused"), ("omitClaudeMd", "true", "refused"),
        ("isolation", "worktree", "refused"), ("initialPrompt", "Start.", "refused"),
    )

    def test_each_documented_field_is_mapped_inert_or_refused(self):
        plain = _render("")
        for field, value, outcome in self.DOCUMENTED:
            for key in (field, "claude." + field):
                with self.subTest(key=key, value=value):
                    header = f"{key}: {value}\n"
                    if outcome == "refused":
                        with self.assertRaisesRegex(kiro_agents.KiroRefused, re.escape(key)):
                            _render(header)
                    elif outcome == "mapped":
                        self.assertIn(key, kiro_agents.MAPPED)
                        self.assertNotEqual(_render(header), plain)
                    else:
                        self.assertEqual(_render(header), plain)
        # name and description are converted, and an app name in front of them is not a documented form.
        self.assertEqual((plain["name"], plain["description"]), ("helper", "Helps"))

    def test_the_codex_reasoning_effort_is_inert_and_other_codex_fields_are_refused(self):
        self.assertEqual(_render("tools: Read\ncodex.model_reasoning_effort: high\n"), _render("tools: Read\n"))
        self.assertEqual(_render("codex.model_reasoning_effort: high\n"), _render(""))
        for key in ("cursor.autoCompactWindow", "model_reasoning_effort", "codex.sample"):
            with self.subTest(key=key), self.assertRaisesRegex(kiro_agents.KiroRefused, re.escape(key)):
                _render(f"tools: Read\n{key}: high\n")

    def test_a_repeated_inert_field_and_a_kit_only_line_are_refused(self):
        for header, words in (("model: sonnet\nmodel: opus\n", "more than once"),
                              ("claude.effort: high\nclaude.effort: low\n", "more than once"),
                              ("{{kit.only claude}}\ntools: Bash\n{{kit.end}}\n", "kit.only")):
            with self.subTest(header=header), self.assertRaisesRegex(kiro_agents.KiroRefused, words):
                _render(header)

    def test_other_apps_own_fields_need_a_tool_list(self):
        for line in ("antigravity.tools: [run_command]", "antigravity.subagent: true", "antigravity.mainAgent: false",
                     "codex.sandbox_mode: workspace-write", "codex.sandbox_mode: danger-full-access"):
            with self.subTest(line=line):
                with self.assertRaisesRegex(kiro_agents.KiroRefused, "no tools field"):
                    _render(line + "\n")
                for tools in ("tools", "claude.tools", "kiro.tools"):
                    self.assertEqual(_render(f"{tools}: [read]\n{line}\n" if tools == "kiro.tools" else f"{tools}: Read\n{line}\n")["tools"], ["read"])
        for line in ("antigravity.sample: true", "codex.sample: true", "codex.sandbox_mode: ''", "cursor.sample: true"):
            with self.subTest(line=line), self.assertRaises(kiro_agents.KiroRefused):
                _render(f"tools: Read\n{line}\n")

    def test_a_read_only_sandbox_takes_write_shell_and_subagents(self):
        self.assertEqual(_render("codex.sandbox_mode: read-only\n")["tools"], ["read", "web"])
        self.assertEqual(_render("tools: Read, Bash, Agent\ncodex.sandbox_mode: read-only\n")["tools"], ["read"])
        self.assertEqual(_render("kiro.tools: [subagent, shell, web, '@sample']\nreadonly: true\n")["tools"], ["web", "@sample"])

    def test_both_forms_of_the_tool_list_and_an_empty_result_are_refused(self):
        for header, words in (("tools: Read\nclaude.tools: Read\n", "both tools and claude.tools"), ("kiro.tools: []\n", "no tool is left"),
                              ("tools:\n", "no tool is left"), ("tools: TodoWrite\n", "no tool is left")):
            with self.subTest(header=header), self.assertRaisesRegex(kiro_agents.KiroRefused, words):
                _render(header)
        source = _agent("tools: Read\n")
        old = kiro_agents.render_agent_kiro(source, _values())
        with self.assertRaisesRegex(render.RenderError, "no tool is left"):
            kiro_agents.carry_back_agent_kiro(source, old, json.dumps(dict(json.loads(old), tools=[])), _values())

    def test_a_header_that_cannot_be_read_exactly_is_refused_and_crlf_is_read(self):
        good = _agent("tools: Read\n")
        self.assertEqual(json.loads(kiro_agents.render_agent_kiro(good.replace("\n", "\r\n"), _values()))["tools"], ["read"])
        for source in ("\ufeff" + good, "\n" + good, good.replace("tools: Read", "tools:Read"), good.replace("\ntools", "\rtools"),
                       good.replace("---\nHelp", "--- x\nHelp")):
            with self.subTest(source=source), self.assertRaisesRegex(kiro_agents.KiroRefused, "header block"):
                kiro_agents.render_agent_kiro(source, _values())

    # Header shapes of subagent files in use, with invented names and text.
    SHARED = ("codex.sandbox_mode: {sandbox}\nantigravity.subagent: true\nantigravity.mainAgent: false\n"
              "antigravity.tools: [read_file, run_command]\nclaude.experimental:\n  cacheTtl: 5m\n")

    def test_header_shapes_in_use_keep_their_tools(self):
        shapes = (
            ("claude.tools: Read, Grep, Glob, Bash, WebFetch, WebSearch, ToolSearch\ncursor.readonly: true\n", "read-only",
             ["read", "web_fetch", "remote_web_search"]),
            ("claude.tools: Read, Glob\nclaude.model: sonnet\ncursor.readonly: true\n", "read-only", ["read"]),
            ("claude.tools: Read, Grep, Glob, Bash\nclaude.model: sonnet\ncursor.readonly: true\n", "read-only", ["read"]),
            ("claude.tools: Read, Glob, Grep, Write, Edit, Bash\nclaude.model: opus\n", "workspace-write", ["read", "write", "shell"]),
        )
        for own, sandbox, tools in shapes:
            with self.subTest(own=own):
                self.assertEqual(_render(own + self.SHARED.format(sandbox=sandbox))["tools"], tools)


class SteeringTests(unittest.TestCase):
    def test_front_matter_comes_first_and_large_files_are_reported(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-rules-") as folder:
            steering = Path(folder) / "steering"
            planned = kiro_rules.plan_rules([("m", "a", "x" * 41_000), ("m", "b", "y" * 30_000), ("m", "c", "z" * 30_000)], {})
            self.assertTrue(planned.rules[0].text.startswith("---\ninclusion: always\n---\n\n<!-- agent-kit-sync rule"))
            kiro_rules.write_rules(steering, planned.rules, set(), Path(folder) / "backups")
            warnings = kiro_rules.size_warnings(steering)
            self.assertEqual(len(warnings), 2, warnings)
            self.assertIn("agent-kit-sync--m--a.md", warnings[0])
            self.assertIn("together", warnings[1])


def _config(case: TwoMachines) -> None:
    case.standard_config()
    case.seed_files({
        "kit.toml": """
            format = 1

            [[modules]]
            name = "writing"

            [[modules]]
            name = "other"
        """,
        "modules/writing/module.toml": (case.seed / "modules" / "writing" / "module.toml").read_text(encoding="utf-8") + textwrap.dedent("""

            [[mcp_servers]]
            name = "sample-server"
            transport = "http"
            url = "https://example.com/mcp"
        """),
        "modules/other/module.toml": """
            description = "Claude only"
            apps = ["claude"]

            [[sections]]
            name = "only-claude"
            file = "a.md"

            [[skills]]
            name = "claude-skill"
            dir = "skills/claude-skill"

            [[agents]]
            name = "claude-agent"
            file = "agent.md"

            [[mcp_servers]]
            name = "claude-server"
            transport = "http"
            url = "https://example.com/claude"
        """,
        "modules/other/a.md": "Only Claude.\n",
        "modules/other/skills/claude-skill/SKILL.md": "---\nname: claude-skill\ndescription: d\n---\nBody\n",
        "modules/other/agent.md": "---\nname: claude-agent\ndescription: d\n---\nBody\n",
    })


class KiroSyncTests(TwoMachines):
    def test_status_does_not_list_kiros_backup_of_a_copy(self):
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        engine, _report = m1.sync()
        agents = m1.path(".kiro", "agents")
        for name in ("helper.json.bak", "helper.json.bak.1", "mine.json.bak", "mine.json"):
            m1.write(agents / name, "{}")
        listed = sorted(Path(path).name for path in cli._unsynced(engine) if Path(path).parent.name == "agents")
        self.assertEqual(listed, ["mine.json", "mine.json.bak"])

    def test_sync_installs_each_kind_carries_agent_edits_back_and_uninstalls(self):
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        mcp = m1.path(".kiro", "settings", "mcp.json")
        m1.write(mcp, json.dumps({"mcpServers": {"mine": {"command": "sample"}}, "other": 1}))
        user_steering = m1.path(".kiro", "steering", "product.md")
        m1.write(user_steering, "Mine.\n")
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(["sync"])
            self.assertEqual(code, 0, output.getvalue())

        agent = m1.path(".kiro", "agents", "helper.json")
        data = json.loads(agent.read_text(encoding="utf-8"))
        self.assertEqual(data["tools"], ["read"])
        self.assertTrue(m1.path(".kiro", "skills", "review", "SKILL.md").is_file())
        steering = m1.path(".kiro", "steering", "agent-kit-sync--writing--plain.md")
        self.assertIn("Write plainly.", steering.read_text(encoding="utf-8"))
        servers = json.loads(mcp.read_text(encoding="utf-8"))
        self.assertEqual(servers["other"], 1)
        self.assertEqual(sorted(servers["mcpServers"]), ["mine", "sample-server"])
        self.assertEqual(servers["mcpServers"]["sample-server"], {"url": "https://example.com/mcp"})
        # A module that names its apps without Kiro puts nothing there.
        kiro_files = [path.name for path in m1.path(".kiro").rglob("*")]
        self.assertFalse([name for name in kiro_files if "claude" in name or "only-claude" in name], kiro_files)
        hooks = json.loads(kiro.hooks_path(m1.path(".kiro")).read_text(encoding="utf-8"))
        self.assertEqual(hooks["version"], "v1")
        self.assertEqual({h["trigger"] for h in hooks["hooks"]}, {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"})

        data["prompt"] += "Verify edge cases.\n"
        m1.write(agent, json.dumps(data))
        m1.write(steering, steering.read_text(encoding="utf-8") + "Local edit.\n")
        engine, report = m1.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Verify edge cases.", engine.layout.config.joinpath("modules", "writing", "agents", "helper.md").read_text(encoding="utf-8"))
        self.assertNotIn("Local edit.", steering.read_text(encoding="utf-8"))
        self.assertIn("kiro-steering-edited", [a["key"] for a in Alerts(m1.layout).open()])

        data = json.loads(agent.read_text(encoding="utf-8"))
        data["permissions"] = {"rules": [{"capability": "shell", "effect": "allow"}]}
        m1.write(agent, json.dumps(data))
        m1.sync()
        self.assertTrue(Held(m1.layout).all())
        self.assertIn("shell", agent.read_text(encoding="utf-8"))

        output = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(output):
            code = commands.cmd_uninstall(SimpleNamespace(yes=True, without_sync=True), m1.layout)  # The held edit stops the sync.
        self.assertEqual(code, 0, output.getvalue())
        self.assertFalse(kiro.hooks_path(m1.path(".kiro")).exists())
        self.assertFalse(steering.exists())
        self.assertEqual(user_steering.read_text(encoding="utf-8"), "Mine.\n")
        self.assertEqual(sorted(json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]), ["mine"])

    def test_a_local_override_of_a_subagent_reaches_the_kiro_copy(self):
        _config(self)
        m1 = self.machine("m1", apps=("kiro",))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        m1.sync()
        agent = m1.path(".kiro", "agents", "helper.json")
        source = m1.layout.config / "modules" / "writing" / "agents" / "helper.md"
        before = source.read_bytes()
        local = m1.path("local.md")
        for kind, text in (("append", "Only look.\n"), ("prepend", "Be brief.\n"),
                           ("replace", "---\nname: helper\ndescription: Narrow\ntools: Grep\n---\nSearch only.\n")):
            with self.subTest(kind=kind):
                m1.write(local, text)
                data = m1.machine_data()
                data["overrides"] = {"writing/helper": {"kind": kind, "file": str(local)}}
                m1.write_machine(data)
                engine, report = m1.sync()
                self.assertEqual(report.errors, [])
                copy = json.loads(agent.read_text(encoding="utf-8"))
                self.assertIn(text.splitlines()[-1], copy["prompt"])
                self.assertEqual(copy["tools"], ["grep_search"] if kind == "replace" else ["read"])
        edited = json.dumps(dict(copy, prompt="Do anything.\n"))
        m1.write(agent, edited)
        m1.sync()
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(local.read_text(encoding="utf-8"), text)
        self.assertEqual(agent.read_text(encoding="utf-8"), edited)

    def _override(self, machine, kind, text):
        local = machine.path("local.md")
        machine.write(local, text)
        data = machine.machine_data()
        data["overrides"] = {"writing/helper": {"kind": kind, "file": str(local)}}
        machine.write_machine(data)

    def test_local_text_is_literal_and_a_refusal_takes_only_the_kiro_copy(self):
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        m1.sync()
        agent = m1.path(".kiro", "agents", "helper.json")
        claude = m1.path(".claude", "agents", "helper.md")
        template = "Docs: write {{kit.name}} at {{kit.home}}.\n{{kit.only claude}}\n"
        for kind, text in (("append", template), ("prepend", template), ("replace", "---\nname: helper\ndescription: d\n---\n" + template)):
            with self.subTest(kind=kind):
                self._override(m1, kind, text)
                engine, report = m1.sync()
                self.assertEqual(report.errors, [])
                self.assertIn(template.strip(), json.loads(agent.read_text(encoding="utf-8"))["prompt"].replace("\r", ""))
        refused = "---\nname: helper\ndescription: d\ndisallowedTools: Bahs\n---\nNarrow.\n"
        self._override(m1, "replace", refused)
        engine, report = m1.sync()
        self.assertFalse(agent.exists())
        self.assertEqual(claude.read_text(encoding="utf-8"), refused)
        self.assertTrue(m1.path(".kiro", "skills", "review", "SKILL.md").is_file())
        self.assertEqual([a["key"] for a in Alerts(m1.layout).open()], ["kiro-refused:writing/helper"])
        self.assertIn("Bahs", Alerts(m1.layout).open()[0]["message"])
        self._override(m1, "replace", refused.replace("Bahs", "Bash"))
        m1.sync()
        self.assertTrue(agent.is_file())
        self.assertEqual(Alerts(m1.layout).open(), [])

    def _bad_module_file(self, line, where):
        """Install an overridden subagent, then add `line` to the module's file (`where`: "header" or "body")."""
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        m1.sync()
        source = self.seed / "modules" / "writing" / "agents" / "helper.md"
        good = source.read_text(encoding="utf-8")
        bad = good.replace("---\n", f"---\n{line}\n", 1) if where == "header" else good + line + "\n"
        texts = {"append": "Only look.\n", "prepend": "Be brief.\n", "replace": "---\nname: helper\ndescription: d\n---\nNarrow.\n"}
        for kind, text in texts.items():
            for order in ("override first", "module first"):
                with self.subTest(kind=kind, order=order):
                    if source.read_text(encoding="utf-8") != good:   # Git refuses an empty commit.
                        self.seed_files({"modules/writing/agents/helper.md": good}, "good")
                    data = m1.machine_data()
                    data["overrides"] = {}
                    m1.write_machine(data)
                    m1.sync()
                    if order == "override first":
                        self._override(m1, kind, text)
                        m1.sync()
                        self.seed_files({"modules/writing/agents/helper.md": bad}, "bad")
                    else:
                        self.seed_files({"modules/writing/agents/helper.md": bad}, "bad")
                        m1.sync()
                        self._override(m1, kind, text)
                    m1.sync()
                    yield m1, {a["key"]: a["message"] for a in Alerts(m1.layout).open()}

    def test_a_header_refusal_in_the_module_file_takes_only_the_kiro_copy_even_under_an_override(self):
        for m1, alerts in self._bad_module_file("permissionMode: plam", "header"):
            self.assertFalse(m1.path(".kiro", "agents", "helper.json").exists())
            self.assertNotIn("module:writing", alerts)
            self.assertIn("plam", alerts["kiro-refused:writing/helper"])
            self.assertIn("module's file", alerts["kiro-refused:writing/helper"])
            self.assertNotIn("override", alerts["kiro-refused:writing/helper"])
            self.assertTrue(m1.path(".claude", "agents", "helper.md").is_file())   # A replace override gives it other text.

    def test_a_bad_placeholder_in_the_module_file_is_the_modules_error_even_under_an_override(self):
        for m1, alerts in self._bad_module_file("Use {{kit.nothing}}.", "body"):
            self.assertTrue(m1.path(".kiro", "agents", "helper.json").is_file())
            self.assertIn("kit.nothing", alerts["module:writing"])
            self.assertNotIn("kiro-refused:writing/helper", alerts)

    def _hooks_installed(self, header="hooks: {}"):
        """An installed subagent whose module file then gains `header`, synced."""
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        m1.sync()
        source = self.seed / "modules" / "writing" / "agents" / "helper.md"
        good = source.read_text(encoding="utf-8")
        self.seed_files({"modules/writing/agents/helper.md": good.replace("---\n", f"---\n{header}\n", 1)}, "guard")
        return m1, good

    def test_hooks_take_the_kiro_copy_and_leave_the_others_until_they_are_removed(self):
        m1, good = self._hooks_installed()
        agent, claude = m1.path(".kiro", "agents", "helper.json"), m1.path(".claude", "agents", "helper.md")
        self.assertTrue(agent.is_file())
        m1.sync()
        self.assertFalse(agent.exists())
        self.assertIn("hooks: {}", claude.read_text(encoding="utf-8"))
        message = {a["key"]: a["message"] for a in Alerts(m1.layout).open()}["kiro-refused:writing/helper"]
        for words in ("not available in Kiro", "hooks", "module's file"):
            self.assertIn(words, message)
        self.seed_files({"modules/writing/agents/helper.md": good}, "unguarded")
        m1.sync()
        self.assertTrue(agent.is_file())
        self.assertNotIn("kiro-refused:writing/helper", [a["key"] for a in Alerts(m1.layout).open()])

    def test_the_alert_says_when_the_earlier_copy_could_not_be_removed(self):
        m1, _good = self._hooks_installed()
        agent = m1.path(".kiro", "agents", "helper.json")
        real = engine_module.remove_file

        def refuse(path, *args, **kwargs):
            if Path(path).name == "helper.json":
                raise engine_module.ChangedUnderneath(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(engine_module, "remove_file", side_effect=refuse):
            m1.sync()
        self.assertTrue(agent.is_file())
        message = {a["key"]: a["message"] for a in Alerts(m1.layout).open()}["kiro-refused:writing/helper"]
        self.assertIn("could not be removed", message)
        self.assertNotIn("edited on this computer", message)

    def test_an_edit_from_another_app_is_carried_back_past_a_kiro_refusal(self):
        m1, _good = self._hooks_installed("disallowedTools: Bahs")
        m1.sync()
        claude = m1.path(".claude", "agents", "helper.md")
        m1.write(claude, claude.read_text(encoding="utf-8") + "Check twice.\n")
        _engine, report = m1.sync()
        self.assertEqual(report.errors, [])
        self.assertFalse(Held(m1.layout).all())
        source = m1.layout.config / "modules" / "writing" / "agents" / "helper.md"
        self.assertIn("Check twice.", source.read_text(encoding="utf-8"))

    def test_the_alert_says_when_an_edited_earlier_copy_is_still_in_place(self):
        _config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        self._override(m1, "replace", "---\nname: helper\ndescription: d\ntools: Read\n---\nNarrow.\n")
        m1.sync()
        agent = m1.path(".kiro", "agents", "helper.json")
        edited = agent.read_text(encoding="utf-8").replace("Narrow.", "Mine.")
        agent.write_text(edited, encoding="utf-8")
        self._override(m1, "replace", "---\nname: helper\ndescription: d\ndisallowedTools: Bahs\n---\nNarrower.\n")
        for _sync in range(2):
            engine, _report = m1.sync()
            self.assertEqual(agent.read_text(encoding="utf-8"), edited)
            message = {a["key"]: a["message"] for a in Alerts(m1.layout).open()}["kiro-refused:writing/helper"]
            for words in ("still in place", "edited on this computer", "Kiro still uses it", "may allow more"):
                self.assertIn(words, message)

    def test_doctor_reads_the_text_an_overridden_kiro_copy_was_made_from(self):
        _config(self)
        m1 = self.machine("m1", apps=("kiro",))
        with m1.env(), contextlib.redirect_stdout(io.StringIO()):
            commands.write_launcher(m1.layout)
        self._override(m1, "replace", "---\nname: helper\ndescription: d\ntools: Read, TodoWrite\n---\nOnly read.\n")
        m1.sync()
        out = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(out):
            cli.main(["doctor"])
        self.assertIn("does not get TodoWrite", out.getvalue())

    def test_sync_and_uninstall_carry_on_past_a_broken_kiro_hooks_file(self):
        self.standard_config()
        m1 = self.machine("m1", apps=("claude", "codex", "kiro"))
        path = kiro.hooks_path(m1.path(".kiro"))
        m1.write(path, "{ broken")
        output = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(output), mock.patch("agent_kit_sync.codex_trust.settle") as settle:
            commands.write_launcher(m1.layout)
            cli.main(["sync"])
        self.assertTrue(settle.called, output.getvalue())
        self.assertIn("register-kiro", [a["key"] for a in Alerts(m1.layout).open()])
        output = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(output):
            commands.cmd_uninstall(SimpleNamespace(yes=True, without_sync=True), m1.layout)
        self.assertIn("agent-kit-sync.json is not valid JSON", output.getvalue())
        self.assertIn("Removed agent-kit-sync from this machine", output.getvalue())
        self.assertEqual(path.read_text(encoding="utf-8"), "{ broken")

    def test_codex_skill_folder_serves_kiro_unless_the_module_leaves_codex_out(self):
        self.standard_config()
        m1 = self.machine("m1", apps=("codex", "kiro"))
        self.assertEqual(m1.sync()[1].errors, [])
        self.assertTrue(m1.path(".agents", "skills", "review", "SKILL.md").is_file())
        self.assertFalse(m1.path(".kiro", "skills").exists())
        module = self.seed / "modules" / "writing" / "module.toml"
        self.seed_files({"modules/writing/module.toml": 'apps = ["claude", "kiro"]\n' + module.read_text(encoding="utf-8")}, "narrow")
        m2 = self.machine("m2", apps=("claude", "codex", "kiro"))
        self.assertEqual(m2.sync()[1].errors, [])
        self.assertTrue(m2.path(".kiro", "skills", "review", "SKILL.md").is_file())
        self.assertFalse(m2.path(".agents", "skills", "review").exists())


def _guard_config(case: TwoMachines, apps: str = "") -> None:
    case.standard_config()
    case.seed_files({
        "kit.toml": """
            format = 1

            [[modules]]
            name = "guard"
        """,
        "modules/guard/module.toml": apps + textwrap.dedent("""
            description = "A guard"

            [[hooks]]
            name = "guard"
            file = "sample_guard.py"
            events = ["pre_tool_use"]
            tools = ["shell"]
            tests = ["tests/test_guard.py"]
        """),
        "modules/guard/sample_guard.py": "import sys\n",
        "modules/guard/tests/test_guard.py": "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_nothing(self):\n        pass\n",
    })


class SetupKeepsGuardsTests(TwoMachines):
    """The user's own Kiro registration of an adopted guard stays unless agent-kit-sync's replaces it."""

    def apply(self, broken=False, unwritable=False, apps=""):
        _guard_config(self, apps)
        m1 = self.machine("m1", apps=("claude", "kiro"), policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply"})
        own = m1.path(".kiro", "hooks", "mine.json")
        original = json.dumps({"version": "v1", "hooks": [{"name": "m", "trigger": "PreToolUse", "action": {"type": "command", "command": "python sample_guard.py"}}]})
        m1.write(own, original)
        if broken:
            m1.write(kiro.hooks_path(m1.path(".kiro")), "{ broken")
        answers = m1.layout.root / "answers.toml"
        m1.write(answers, m1.layout.machine_file.read_text(encoding="utf-8") + "\n[[remove_registrations]]\n"
                 f"file = {json.dumps(str(own))}\nevent = \"PreToolUse\"\ncommand = \"python sample_guard.py\"\n")
        output = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(output), mock.patch("agent_kit_sync.codex_trust.settle", return_value=None):
            if unwritable:
                with mock.patch.object(kiro, "shell_command", return_value=None):
                    code = setup.apply(SimpleNamespace(answers=str(answers)), m1.layout)
            else:
                code = setup.apply(SimpleNamespace(answers=str(answers)), m1.layout)
        result = json.loads(output.getvalue()[output.getvalue().index("{"):])
        return code, result, own.read_text(encoding="utf-8") == original

    def test_a_registration_replaced_by_the_dispatcher_is_removed(self):
        code, result, unchanged = self.apply()
        self.assertEqual((code, unchanged, result["kept_registrations"]), (0, False, []), result)

    def test_a_broken_hooks_file_keeps_the_guard(self):
        code, result, unchanged = self.apply(broken=True)
        self.assertEqual((code, unchanged, result["kept_registrations"]), (1, True, ["python sample_guard.py"]), result)

    def test_a_command_that_cannot_be_written_keeps_the_guard_and_is_reported(self):
        code, result, unchanged = self.apply(unwritable=True)
        self.assertEqual((code, unchanged, result["kept_registrations"]), (1, True, ["python sample_guard.py"]), result)
        self.assertIn("pre_tool_use", " ".join(result["kiro_hooks_errors"]))

    def test_a_guard_the_dispatcher_does_not_run_in_kiro_is_kept(self):
        code, result, unchanged = self.apply(apps='apps = ["claude"]\n')
        self.assertEqual((code, unchanged, result["kept_registrations"]), (0, True, ["python sample_guard.py"]), result)

    def test_repair_fails_when_kiro_is_not_registered(self):
        _guard_config(self)
        m1 = self.machine("m1", apps=("claude", "kiro"), policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply"})
        self.assertEqual(m1.sync()[1].errors, [])
        for patch, content in ((mock.patch.object(kiro, "shell_command", return_value=None), None), (contextlib.nullcontext(), "{ broken")):
            if content:
                m1.write(kiro.hooks_path(m1.path(".kiro")), content)
            output = io.StringIO()
            with m1.env(), contextlib.redirect_stdout(output), mock.patch("agent_kit_sync.codex_trust.settle", return_value=None), patch:
                code = commands.cmd_repair(SimpleNamespace(), m1.layout)
            self.assertEqual(code, 1, output.getvalue())
            self.assertIn("Kiro's hooks were not registered", output.getvalue())

    def test_uninstall_says_what_to_remove_and_names_each_broken_file(self):
        self.standard_config()
        m1 = self.machine("m1", apps=("claude", "kiro"))
        self.assertEqual(m1.sync()[1].errors, [])
        other = m1.path(".claude", "sample-hooks.json")
        m1.write(other, "{ broken")
        m1.write(m1.layout.state / "backups" / "registrations" / "removed.json", json.dumps([{"file": str(other), "event": "Stop", "command": "x"}]))
        m1.write(kiro.hooks_path(m1.path(".kiro")), "{ broken")
        output = io.StringIO()
        with m1.env(), contextlib.redirect_stdout(output):
            code = commands.cmd_uninstall(SimpleNamespace(yes=True, without_sync=True), m1.layout)
        text = output.getvalue()
        self.assertEqual(code, 1, text)
        self.assertIn("before you delete the kit folder", text)
        self.assertNotIn("Correct it", text)
        self.assertNotIn("delete it yourself when", text)
        about_other = [line for line in text.splitlines() if "sample-hooks.json" in line]
        self.assertTrue(about_other and not any("Kiro" in line for line in about_other), text)


class HooksFileTests(unittest.TestCase):
    def _setup(self, home: Path):
        layout = Layout(home / ".agent-kit-sync")
        layout.state.mkdir(parents=True)
        machine = MachineModel(name="box", apps=["kiro"], app_homes={"kiro": home / ".kiro"}, python=sys.executable, tags=[],
                               projects=None, worktrees=None, git_identity={}, policy={}, overrides={}, cloud=False)
        return layout, machine

    def test_registration_keeps_other_entries_and_removes_only_its_own(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-reg-") as folder:
            home = Path(folder)
            layout, machine = self._setup(home)
            hooks = [{"name": "g", "events": ["pre_tool_use", "user_prompt"], "tools": ["edit"], "timeout": 90}]
            self.assertTrue(register.register(layout, machine, hooks)["kiro"])
            self.assertFalse(register.register(layout, machine, hooks)["kiro"])
            path = kiro.hooks_path(home / ".kiro")
            data = json.loads(path.read_text(encoding="utf-8"))
            by_trigger = {h["trigger"]: h for h in data["hooks"]}
            self.assertEqual(set(by_trigger), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"})
            self.assertEqual(by_trigger["PreToolUse"]["matcher"], "^(?:code|delete_file|fs_append|semantic_rename|smart_relocate|str_replace)$")
            self.assertNotIn("matcher", by_trigger["Stop"])
            self.assertEqual(by_trigger["PreToolUse"]["timeout"], 150)   # The hook's 90 seconds plus 60.
            self.assertEqual(by_trigger["Stop"]["timeout"], 120)         # The least any entry gets.
            foreign = {"name": "agent-kit-sync-mine", "trigger": "Stop", "action": {"type": "command", "command": "echo mine"}}
            data["hooks"].append(foreign)
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertTrue(register.unregister(layout, machine)["kiro"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["hooks"], [foreign])

    def test_a_file_of_another_version_is_left_alone(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-ver-") as folder:
            path = Path(folder) / "agent-kit-sync.json"
            path.write_text('{"version": "v2", "hooks": []}', encoding="utf-8")
            with self.assertRaises(ValueError):
                kiro.update_hooks_file(path, Path(folder) / "launcher.py", [])

    def test_windows_command_needs_no_quoting_in_any_shell(self):
        command = kiro.shell_command([r"C:\Tools\python.exe", "-I", r"C:\kit\launcher.py"], True)
        self.assertEqual(command, "C:/Tools/python.exe -I C:/kit/launcher.py")
        with mock.patch.object(kiro, "_short_path", side_effect=lambda part: part.replace("a b", "AB~1")):
            self.assertEqual(kiro.shell_command([r"C:\a b\python.exe"], True), "C:/AB~1/python.exe")
        with mock.patch.object(kiro, "_short_path", side_effect=lambda part: part):
            self.assertIsNone(kiro.shell_command([r"C:\a b\python.exe"], True))

    def test_doctor_names_what_an_older_kiro_cannot_do(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-doc-") as folder:
            home = Path(folder)
            layout, machine = self._setup(home)
            machine.apps.append("codex")
            machine.app_homes["codex"] = home / ".codex"
            register.register(layout, machine, [])
            with mock.patch.object(kiro, "version", return_value=(3, 3, 0)):
                notes, problems = commands.kiro_report(layout, machine, Index(layout))
            text = "\n".join(problems)
            self.assertIn("cannot block or change a tool call", text)
            self.assertIn(".agents/skills", text)
            self.assertIn("V3 engine", "\n".join(notes))
            with mock.patch.object(kiro, "version", return_value=(3, 12, 0)):
                self.assertEqual(commands.kiro_report(layout, machine, Index(layout))[1], [])

    def test_a_slow_version_check_is_read_and_a_stalled_one_is_named(self):
        def slow(cmd, **kwargs):
            if kwargs["timeout"] < 90:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, b"kiro-cli 3.12.0", b"")

        with mock.patch("shutil.which", return_value="kiro-cli"):
            self.assertEqual(kiro.version(run=slow), (3, 12, 0))
        with tempfile.TemporaryDirectory(prefix="aks-kiro-slow-") as folder:
            layout, machine = self._setup(Path(folder))
            stalled = subprocess.TimeoutExpired(["kiro-cli", "--version"], kiro.VERSION_SECONDS)
            with mock.patch.object(kiro, "version", side_effect=stalled):
                notes = commands.kiro_report(layout, machine, Index(layout))[0]
        self.assertIn(f"`kiro-cli --version` timed out after {kiro.VERSION_SECONDS} seconds", "\n".join(notes))

    def test_doctor_says_a_stop_hook_gets_no_reply_text(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-stop-") as folder:
            layout, machine = self._setup(Path(folder))
            hooks = [{"module": "m", "name": "h", "events": ["stop"], "apps": ["kiro"]}]
            register.register(layout, machine, hooks)
            index = SimpleNamespace(hooks=hooks, items={}, copies={})
            with mock.patch.object(kiro, "version", return_value=(3, 12, 0)):
                notes = commands.kiro_report(layout, machine, index)[0]
            self.assertIn("no reply text", "\n".join(notes))

    def test_a_hooks_file_that_cannot_be_read_stops_only_kiro(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-bad-") as folder:
            home = Path(folder)
            layout, machine = self._setup(home)
            machine.apps.insert(0, "claude")
            machine.app_homes["claude"] = home / ".claude"
            path = kiro.hooks_path(home / ".kiro")
            path.parent.mkdir(parents=True)
            path.write_text("{ broken", encoding="utf-8")
            problems = []
            changed = register.register(layout, machine, [], problems)
            self.assertTrue(changed["claude"])
            self.assertIn("not valid JSON", problems[0])
            problems = []
            self.assertTrue(register.unregister(layout, machine, problems)["claude"])
            self.assertIn("not valid JSON", problems[0])
            record = layout.state / "backups" / "registrations" / "removed.json"
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps([{"file": str(path), "event": "Stop", "command": "x"}]), encoding="utf-8")
            problems = []
            self.assertEqual(setup.restore_registrations(layout, problems), [])
            self.assertEqual(len(problems), 1)
            self.assertTrue(record.exists())

    def test_setup_scan_remove_and_restore(self):
        with tempfile.TemporaryDirectory(prefix="aks-kiro-setup-") as folder:
            home = Path(folder)
            layout = Layout(home / ".agent-kit-sync")
            layout.state.mkdir(parents=True)
            hooks = home / ".kiro" / "hooks" / "mine.json"
            hooks.parent.mkdir(parents=True)
            original = {"version": "v1", "hooks": [{"name": "m", "trigger": "Stop", "action": {"type": "command", "command": "python stop.py"}}]}
            hooks.write_text(json.dumps(original), encoding="utf-8")
            (home / ".kiro" / "agents").mkdir()
            (home / ".kiro" / "agents" / "mine.json").write_text("{}", encoding="utf-8")
            (home / ".kiro" / "steering").mkdir()
            (home / ".kiro" / "steering" / "product.md").write_text("# Product\n", encoding="utf-8")
            with as_home(home), mock.patch.object(setup, "find_projects_folders", return_value=[]):
                found = setup.scan_machine()
            self.assertTrue(any(a["app"] == "kiro" and a["name"] == "mine" for a in found["agents"]))
            self.assertTrue(any(i["app"] == "kiro" and i["headings"] == ["Product"] for i in found["instructions"]))
            entries = [h for h in found["hooks"] if h["app"] == "kiro"]
            self.assertEqual(len(setup.remove_registrations(layout, entries)), 1)
            self.assertEqual(json.loads(hooks.read_text(encoding="utf-8"))["hooks"], [])
            setup.restore_registrations(layout)
            self.assertEqual(json.loads(hooks.read_text(encoding="utf-8")), original)


class ToolInputTests(unittest.TestCase):
    def _claude(self, tool, given):
        return kiro.to_claude("pre_tool_use", {"tool_name": tool, "tool_input": given}, "no-state")["tool_input"]

    def test_hooks_get_claude_argument_names_for_kiro_file_tools(self):
        write = self._claude("fs_write", {"path": "a.txt", "text": "new"})
        self.assertEqual((write["file_path"], write["content"]), ("a.txt", "new"))
        append = self._claude("fs_append", {"path": "a.txt", "text": "more"})
        self.assertEqual((append["file_path"], append["content"], append["new_string"]), ("a.txt", "more", "more"))
        edit = self._claude("str_replace", {"path": "a.txt", "oldStr": "a", "newStr": "b"})
        self.assertEqual((edit["file_path"], edit["old_string"], edit["new_string"]), ("a.txt", "a", "b"))
        self.assertEqual(self._claude("delete_file", {"targetFile": "a.txt", "explanation": "x"})["file_path"], "a.txt")
        self.assertEqual(self._claude("semantic_rename", {"path": "a.py", "line": 1})["file_path"], "a.py")
        self.assertEqual(self._claude("smart_relocate", {"sourcePath": "a.py", "destinationPath": "b.py"})["file_path"], "b.py")
        moved = {"sourcePath": "a.py", "destinationPath": "b.py"}
        self.assertEqual(kiro._updated_input({"file_path": "c.py", "sourcePath": "a.py"}, {"tool_name": "smart_relocate", "tool_input": moved}),
                         {"sourcePath": "a.py", "destinationPath": "c.py"})

    def test_a_rewritten_input_changes_kiros_own_fields(self):
        def back(tool, sent, updated):
            return kiro._updated_input(updated, {"tool_name": tool, "tool_input": sent})

        sent = {"path": "a.txt", "text": "new"}
        # A hook that copies the input and changes a Claude Code name.
        full = dict(self._claude("fs_write", sent), content="checked")
        self.assertEqual(back("fs_write", sent, full), {"path": "a.txt", "text": "checked"})
        # A hook that returns only Claude Code names.
        self.assertEqual(back("fs_write", sent, {"file_path": "b.txt", "content": "c"}), {"path": "b.txt", "text": "c"})
        self.assertEqual(back("str_replace", {"path": "a", "oldStr": "o", "newStr": "n"}, {"file_path": "a", "old_string": "o2", "new_string": "n2"}),
                         {"path": "a", "oldStr": "o2", "newStr": "n2"})
        appended = dict(self._claude("fs_append", sent), new_string="edited")
        self.assertEqual(back("fs_append", sent, appended), {"path": "a.txt", "text": "edited"})
        self.assertEqual(back("delete_file", {"targetFile": "a", "explanation": "x"}, {"file_path": "b", "explanation": "x"}),
                         {"targetFile": "b", "explanation": "x"})
        # A hook that changes Kiro's own name keeps its change.
        self.assertEqual(back("fs_write", sent, dict(self._claude("fs_write", sent), text="own")), {"path": "a.txt", "text": "own"})

    def test_every_tool_that_writes_or_runs_a_command_reaches_guards(self):
        for name in ("semantic_rename", "smart_relocate"):
            self.assertIn(name, dispatch.APP_TOOLS["kiro"]["edit"])
            self.assertIn(name, dispatch.WRITE_TOOLS["kiro"])
        for name, claude in (("control_bash_process", "Bash"), ("control_pwsh_process", "PowerShell")):
            self.assertIn(name, dispatch.APP_TOOLS["kiro"]["shell"])
            self.assertEqual(kiro.tool_name(name, "no-state"), claude)


HOOK = """
    import json, sys
    data = json.load(sys.stdin)
    event = data["hook_event_name"]
    tool = data.get("tool_name")
    given = data.get("tool_input") or {}
    if event == "PreToolUse" and given.get("command") == "crash":
        sys.exit(1)
    elif event == "PreToolUse" and tool in ("Write", "Edit"):
        if given["file_path"].endswith(".env"):
            sys.stderr.write("secret")
            sys.exit(2)
    elif event == "PreToolUse" and tool in ("Bash", "PowerShell"):
        if given.get("command") == "ask":
            print(json.dumps({"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "confirm"}}))
        else:
            sys.stderr.write("refused")
            sys.exit(2)
    elif event == "PreToolUse" and tool == "Read":
        print(json.dumps({"hookSpecificOutput": {"updatedInput": dict(given, file_path="other.txt")}}))
    elif event == "UserPromptSubmit":
        print(json.dumps({"decision": "block", "reason": "not yet"}) if data["prompt"] == "bad" else "prompt context")
    elif event == "Stop":
        sys.stderr.write("seen" if data["stop_hook_active"] else "first")
        sys.exit(2)
    elif event == "PostToolUse":
        print(json.dumps({"decision": "block", "reason": "fix it"}))
    elif event == "SessionStart":
        print("start context")
"""


class DispatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="aks-kiro-disp-")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.layout = Layout(self.home / ".agent-kit-sync")
        self.layout.state.mkdir(parents=True)
        script = self.layout.root / "hook.py"
        script.write_text(textwrap.dedent(HOOK), encoding="utf-8")
        self.index = {"hooks": [{"module": "m", "name": "h", "path": str(script), "protocol": "native", "args": [], "runtime": "python",
                                 "tools": ["shell", "read", "edit"], "timeout": 10, "on_failure": "open", "apps": ["kiro"], "order": 0,
                                 "events": ["session_start", "user_prompt", "pre_tool_use", "post_tool_use", "stop"]}], "copies": {}}
        self._save()
        with as_home(self.home):
            _write_test_launcher(self.layout)

    def _save(self):
        (self.layout.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")

    def call(self, event: str, **payload):
        with as_home(self.home):
            env = dict(os.environ, AGENT_KIT_SYNC_NO_BACKGROUND="1", AGENT_KIT_SYNC_TEST="1", T3CODE_HOME=str(self.home / ".t3"))
            for var in ("T3CODE_THREAD_ID", "T3CODE_STATE_DB", "CLAUDE_PROJECT_DIR"):
                env.pop(var, None)
        payload = {"hook_event_name": dispatch.APP_EVENTS["kiro"][event], "session_id": "s1", "cwd": str(self.home), **payload}
        result = processes.run([sys.executable, "-I", "-S", str(self.layout.launcher), "hook", "kiro", event],
                               input=json.dumps(payload).encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.decode("utf-8")

    def test_tool_calls_are_blocked_and_rewritten_in_kiro_fields(self):
        refused = json.loads(self.call("pre_tool_use", tool_name="execute_bash", tool_input={"command": "x"}))
        self.assertEqual(refused["hookSpecificOutput"], {"permissionDecision": "deny", "permissionDecisionReason": "refused"})
        asked = json.loads(self.call("pre_tool_use", tool_name="execute_pwsh", tool_input={"command": "ask"}))["hookSpecificOutput"]
        self.assertEqual(asked["permissionDecision"], "deny")
        rewritten = json.loads(self.call("pre_tool_use", tool_name="read_file", tool_input={"path": "a.txt"}))
        self.assertEqual(rewritten["hookSpecificOutput"], {"updatedInput": {"path": "other.txt"}})
        self.assertEqual(json.loads(self.call("post_tool_use", tool_name="fs_append", tool_input={})), {"decision": "block", "reason": "fix it"})

    def test_a_guard_on_file_path_refuses_a_kiro_write(self):
        self.index["hooks"][0]["tools"] = ["write", "edit"]
        self._save()
        for tool, given in (("fs_write", {"path": "a/.env", "text": "x"}), ("str_replace", {"path": ".env", "oldStr": "a", "newStr": "b"}),
                            ("fs_append", {"path": ".env", "text": "x"})):
            answer = json.loads(self.call("pre_tool_use", tool_name=tool, tool_input=given))
            self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny", tool)

    def _log(self):
        path = self.layout.logs / "kiro-hooks.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_a_failed_guard_that_lets_the_call_through_is_logged(self):
        self.assertEqual(self.call("pre_tool_use", tool_name="execute_bash", tool_input={"command": "crash"}), "")
        self.assertIn("m/h hook failed", self._log())

    def test_alerts_a_blocked_prompt_cannot_carry_wait_for_the_next_one(self):
        with as_home(self.home):
            Alerts(self.layout).raise_("sample", "sample alert", "agent-kit-sync status")
        self.assertNotIn("sample alert", self.call("user_prompt", prompt="bad"))
        self.assertIn("sample alert", self.call("user_prompt", prompt="good"))

    def test_alerts_come_before_long_hook_output(self):
        (self.layout.root / "hook.py").write_text("print('x' * 3500)\n", encoding="utf-8")
        with as_home(self.home):
            Alerts(self.layout).raise_("sample", "sample alert", "agent-kit-sync status")
        for event in ("session_start", "user_prompt"):
            answer = self.call(event, prompt="good", session_id=event)
            self.assertIn("sample alert", answer[:kiro.CONTEXT_LIMIT], event)

    def test_context_is_plain_text_and_prompts_can_be_rejected(self):
        with as_home(self.home):
            Alerts(self.layout).raise_("sample", "sample alert", "agent-kit-sync status")
        started = self.call("session_start")
        self.assertIn("start context", started)
        self.assertIn("sample alert", started)
        self.assertEqual(self.call("user_prompt", prompt="good"), "prompt context")   # The alert was shown at the start.
        self.assertEqual(json.loads(self.call("user_prompt", prompt="bad")), {"decision": "block", "reason": "not yet"})

    def test_with_one_stop_for_each_prompt_no_stop_is_taken_for_a_continuation(self):
        # Kiro CLI 3.8.1 runs Stop once for a prompt: a continued turn ends without another Stop.
        machine = MachineModel(name="box", apps=["kiro"], app_homes={"kiro": self.home / ".kiro"}, python=sys.executable, tags=[],
                               projects=None, worktrees=None, git_identity={}, policy={}, overrides={}, cloud=False)
        self.index["hooks"][0]["events"] = ["stop"]
        self._save()
        registered = register.kiro_commands(self.layout, machine, self.index["hooks"])[0]
        self.assertIn("user_prompt", registered)
        for prompt in ("one", "two", "three"):
            if "user_prompt" in registered:
                self.call("user_prompt", prompt=prompt)
            self.assertEqual(json.loads(self.call("stop")), {"decision": "block", "reason": "first"}, prompt)

    def test_an_engine_that_runs_stop_on_a_continued_turn_cannot_loop_forever(self):
        self.assertEqual(json.loads(self.call("stop")), {"decision": "block", "reason": "first"})
        self.call("user_prompt", prompt="first")   # The reason sent back as a prompt does not reset the count.
        self.assertEqual(json.loads(self.call("stop")), {"decision": "block", "reason": "seen"})
        for _turn in range(kiro.STOP_LIMIT - 2):
            self.call("stop")
        self.assertEqual(self.call("stop"), "")

    def test_a_crashing_dispatch_is_logged_and_never_asks_for_another_turn(self):
        with mock.patch.object(dispatch, "_run", side_effect=RuntimeError("boom")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dispatch.main(self.layout.root, self.layout.launcher, "kiro", "stop"), 0)
            self.assertEqual(dispatch.main(self.layout.root, self.layout.launcher, "kiro", "pre_tool_use"), 1)
            with self.assertRaises(RuntimeError):
                dispatch.main(self.layout.root, self.layout.launcher, "claude", "pre_tool_use")
        self.assertIn("pre_tool_use dispatch failed: boom", self._log())

    def test_sections_for_a_named_repository_arrive_at_session_start(self):
        repo = self.home / "sample-app"
        git(None, "init", "-q", str(repo))
        found = project_scope.identify_at(repo).checkout
        with as_home(self.home):
            profile = project_scope.profile_id("kiro", paths.default_app_home("kiro"))
        text = b"Sample rules.\n"
        copy = self.layout.project_sections / profile / "kiro" / "m" / "rules.md"
        copy.parent.mkdir(parents=True)
        copy.write_bytes(text)
        self.index = {"hooks": [], "scope": {"projects": {"sample-app": {"root": str(found.root), "common_dir": str(found.common_dir)}}},
                      "copies": {"k": {"scoped": True, "app": "kiro", "item_key": "m/rules", "path": str(copy), "hash": sha256(text), "projects": ["sample-app"]}}}
        self._save()
        self.assertIn("Sample rules.", self.call("session_start", cwd=str(repo)))
        self.assertEqual(self.call("session_start", cwd=str(self.home)), "")
        machine = SimpleNamespace(apps=["kiro"], app_homes={"kiro": self.home / ".kiro"})
        self.assertEqual(scoped_routes(machine, ["kiro"]), [(profile, "kiro")])

    def test_managed_mcp_tools_get_claude_names(self):
        (self.layout.state / "index.json").write_text(json.dumps({"mcp": {"a": {"app": "kiro", "name": "sample-server"}}}), encoding="utf-8")
        state = str(self.layout.state)
        self.assertEqual(kiro.tool_name("mcp_sample_server_look_up", state), "mcp__sample-server__look_up")
        self.assertEqual(kiro.tool_name("mcp_unknown_tool", state), "mcp_unknown_tool")
        (self.layout.state / "index.json").write_text(json.dumps({"mcp": {"a": {"app": "kiro", "name": "sample.docs-server"}}}), encoding="utf-8")
        self.assertEqual(kiro.tool_name("mcp_sampledocs_server_look_up", state), "mcp__sample.docs-server__look_up")
        self.assertEqual(dispatch.tool_kind("kiro", "mcp_unknown_tool"), "mcp")


class FailOpenCommandTests(unittest.TestCase):
    """The registered command itself, run by the shells that could run it, against a broken or removed kit."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="aks-kiro-open-")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.layout = Layout(self.home / "kit")
        self.layout.root.mkdir()
        self.template = Path(kiro.__file__).with_name("launcher_template.py")
        self.errors = {}

    def command(self, event, closed=False, python=None):
        machine = MachineModel(name="box", apps=["kiro"], app_homes={"kiro": self.home / ".kiro"}, python=python or sys.executable, tags=[],
                               projects=None, worktrees=None, git_identity={}, policy={}, overrides={}, cloud=False)
        hook = {"name": "h", "events": [event], "on_failure": "closed" if closed else "open"}
        return register.kiro_commands(self.layout, machine, [hook])[0][event]["command"]

    def codes(self, command):
        """The exit code under each shell. Kiro CLI starts a hook with Node's shell option: cmd on Windows, sh elsewhere."""
        shells = {"sh": ["/bin/sh", "-c", command]}
        if os_name() == "windows":
            shells = {"cmd": f'{os.environ.get("COMSPEC", "cmd.exe")} /d /s /c "{command}"',
                      "powershell": ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]}
        codes = {}
        for name, args in shells.items():
            result = processes.run(args, input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            codes[name] = result.returncode
            self.errors[name] = result.stderr.decode("utf-8", "replace")[-600:]   # Says why, such as a shell that could not start.
        return codes

    def broken_tool(self, body):
        package = self.layout.root / "tool" / "v1" / "agent_kit_sync"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "dispatch.py").write_text(body, encoding="utf-8")
        (self.layout.root / "tool" / "current").write_text("v1", encoding="utf-8")

    def assert_open(self, states):
        for event in ("session_start", "user_prompt", "pre_tool_use", "post_tool_use", "stop", "pre_compact"):
            for name, code in self.codes(self.command(event)).items():
                self.assertEqual(code, 0, (states, event, name, self.errors.get(name)))

    def test_a_removed_launcher_blocks_nothing(self):
        self.assert_open("no launcher")
        for name, code in self.codes(self.command("pre_tool_use", closed=True)).items():
            self.assertNotEqual(code, 0, name)

    def test_a_kit_with_no_tool_or_a_crashing_one_blocks_nothing(self):
        shutil.copyfile(self.template, self.layout.launcher)
        self.assert_open("no tool")
        self.broken_tool("raise RuntimeError('broken')\n")
        self.assert_open("crash")

    def test_a_missing_python_blocks_nothing(self):
        shutil.copyfile(self.template, self.layout.launcher)
        for event in ("pre_tool_use", "user_prompt"):
            for name, code in self.codes(self.command(event, python=str(self.home / "gone" / "python.exe"))).items():
                self.assertEqual(code, 0, (event, name))

    def test_a_working_dispatchers_exit_code_and_output_still_arrive(self):
        shutil.copyfile(self.template, self.layout.launcher)
        self.broken_tool("def main(root, launcher, app, event):\n    print(event)\n    return 2 if event == 'pre_compact' else 0\n")
        for name, code in self.codes(self.command("pre_compact")).items():
            self.assertEqual(code, 2 if name != "powershell" else code, name)
            self.assertNotEqual(code, 0, name)
        args = self.command("pre_tool_use")
        shell = f'{os.environ.get("COMSPEC", "cmd.exe")} /d /s /c "{args}"' if os_name() == "windows" else ["/bin/sh", "-c", args]
        result = processes.run(shell, input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, b"pre_tool_use"))


class PlainRenderTests(unittest.TestCase):
    def test_plain_markdown_needs_no_kiro_header(self):
        text = ("---\nname: reader\ndescription: Read only\n"
                "claude.tools: Read, Grep, Bash\nclaude.disallowedTools: Bash\n---\nRead it.\n")
        expected = {"name": "reader", "description": "Read only", "prompt": "Read it.\n", "tools": ["read"], "permissions": {"rules": []}}
        for source in (text, text.replace("claude.", "")):
            with self.subTest(source=source):
                self.assertEqual(json.loads(kiro_agents.render_plain_agent_kiro(source)), expected)


if __name__ == "__main__":
    unittest.main()
