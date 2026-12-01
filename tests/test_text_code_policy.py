"""Text spreads by itself; anything that runs code waits for approval, judged by the files a change touches.

`ask-code` for `new_items` and `skills` installs a new item without asking when it holds no code.
A removal of code follows `code_changes`, and `outgoing = "ask-code"` holds the deletion of code
before it leaves the machine. A change to an item that holds both text and code is judged by the
files it changes, in both directions. A skill's SKILL.md and a subagent definition are code when
their header has a field outside a list of fields known to grant nothing, when their header cannot
be read exactly, or when they hold a command Claude Code runs.
"""

import io
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from support import TwoMachines, as_home, git
from agent_kit_sync import toml
from agent_kit_sync.model import load_inventory, load_machine
from agent_kit_sync.paths import Layout

KIT = 'format = 2\n[[modules]]\nname = "work"\n'
HOOK = '[[hooks]]\nname = "guard"\nfile = "hooks/guard.py"\nevents = ["pre_tool_use"]\ntests = ["hooks/test_guard.py"]\n'
HOOK_FILES = {"modules/work/hooks/guard.py": "import sys\nsys.exit(0)\n", "modules/work/hooks/test_guard.py": "import sys\nsys.exit(0)\n"}
OPENAI = 'interface:\n  display_name: "Mixed"\n'
OPENAI_CHANGED = OPENAI + "policy:\n  allow_implicit_invocation: true\n"
HELPER = ("---\nname: helper\ndescription: Helps\nclaude.tools:\n  - Read\n  - Grep\ncodex.sandbox_mode: read-only\n---\n"
          "Help with the task.\n")
KEEPER = "---\nname: keeper\ndescription: Keeps\ncodex.sandbox_mode: read-only\n---\nKeep things.\n"
# Machine policies. Each says what happens to text and what happens to code.
CODE_ASKS = {"new_items": "apply", "code_changes": "ask", "other_changes": "apply", "outgoing": "push"}
PUSH_TEXT = {"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "ask-code"}


def section(name: str) -> str:
    return f'[[sections]]\nname = "{name}"\nfile = "sections/{name}.md"\n'


def skill(name: str) -> str:
    return f'[[skills]]\nname = "{name}"\ndir = "skills/{name}"\n'


def agent(name: str) -> str:
    return f'[[agents]]\nname = "{name}"\nfile = "agents/{name}.md"\n'


def file_item(name: str, path: str) -> str:
    return f'[[files]]\nname = "{name}"\npath = "{path}"\n'


def skill_md(name: str, body: str, header: str = "") -> str:
    return f"---\nname: {name}\ndescription: The {name} skill\n{header}---\n{body}\n"


def mixed_skill(body: str = "Follow the mixed procedure.") -> dict:
    """A skill with Markdown and a non-Markdown file, so the skill as a whole is code."""
    return {"modules/work/skills/mixed/SKILL.md": skill_md("mixed", body), "modules/work/skills/mixed/agents/openai.yaml": OPENAI}


# SKILL.md files that run code or grant tools, and one whose prose only mentions the syntax.
SHELL_SKILL = skill_md("shell", "Check the repository.", "allowed-tools: Bash(git status:*)\n")
INLINE_SKILL = skill_md("probe", "Current branch: !`git branch --show-current`")
FENCED_SKILL = skill_md("env", "## Environment\n```!\nnode --version\n```")
PROSE_SKILL = skill_md("prose", "Use the `!` operator to negate a test, and write KEY=!`cmd` to keep a placeholder as text.")


class TextCodeTestCase(TwoMachines):
    def held(self, engine, kind=None):
        return sorted(entry["item_key"] for entry in engine.held.all() if kind is None or entry["kind"] == kind)

    def remote_file(self, path: str) -> str:
        """A file as pushed to the config repo. Files written on Windows have Windows line breaks, read here as plain ones."""
        return git(self.remote, "show", f"main:{path}").replace("\r\n", "\n")

    def remote_has(self, path: str) -> bool:
        return path in git(self.remote, "ls-tree", "-r", "--name-only", "main").split()

    def resolve(self, machine, engine, item_key: str, choice: str) -> None:
        from agent_kit_sync.resolve import resolve
        entry = next(e for e in engine.held.all() if e.get("item_key") == item_key)
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(machine.layout, entry["id"], choice), 0)

    def hooks(self, engine):
        return [hook["name"] for hook in engine.index.hooks]

    def edit_installed(self, machine, parts, old: str, new: str) -> None:
        path = machine.path(*parts)
        text = machine.read(*parts)
        self.assertIn(old, text)
        machine.write(path, text.replace(old, new))


class NewItemTests(TextCodeTestCase):
    """B1: `new_items = "ask-code"` installs new text items and holds new code items."""

    EVERYTHING = ["work/guard", "work/guide", "work/helper", "work/notes", "work/plain", "work/reader", "work/script", "work/tooling"]

    def seed_new_items(self):
        manifest = (section("plain") + skill("notes") + file_item("guide", "docs/guide.md") + agent("reader")
                    + HOOK + skill("tooling") + file_item("script", "bin/tool.py") + agent("helper"))
        self.seed_files(dict(HOOK_FILES, **{
            "kit.toml": KIT,
            "modules/work/module.toml": manifest,
            "modules/work/sections/plain.md": "Write plainly.\n",
            "modules/work/skills/notes/SKILL.md": skill_md("notes", "Take notes."),
            "modules/work/docs/guide.md": "Read the guide.\n",
            "modules/work/agents/reader.md": "---\nname: reader\ndescription: Reads\nclaude.model: sonnet\ncolor: blue\n---\nRead carefully.\n",
            "modules/work/skills/tooling/SKILL.md": skill_md("tooling", "Run the tool."),
            "modules/work/skills/tooling/run.py": "print('run')\n",
            "modules/work/bin/tool.py": "print('tool')\n",
            "modules/work/agents/helper.md": HELPER,
        }))

    def test_ask_code_installs_new_text_items_and_holds_new_code_items(self):
        self.seed_new_items()
        a = self.machine("a", policy=dict(CODE_ASKS, new_items="ask-code"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "new-item"), ["work/guard", "work/helper", "work/script", "work/tooling"])
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertIn("Read the guide.", (a.layout.installed_module("work") / "docs" / "guide.md").read_text(encoding="utf-8"))
        self.assertIn("Read carefully.", a.read(".claude", "agents", "reader.md"))
        self.assertFalse(a.path(".claude", "skills", "tooling").exists())
        self.assertFalse(a.path(".claude", "agents", "helper.md").exists())
        self.assertFalse((a.layout.installed_module("work") / "bin" / "tool.py").exists())
        self.assertNotIn("guard", self.hooks(engine))
        held = {entry["item_key"]: entry["summary"] for entry in engine.held.all()}
        self.assertIn("asks before installing new items that contain code", held["work/guard"])

    def test_apply_installs_every_new_item(self):
        self.seed_new_items()
        engine, report = self.machine("a", policy=dict(CODE_ASKS, new_items="apply")).sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])

    def test_ask_holds_every_new_item(self):
        self.seed_new_items()
        engine, _report = self.machine("a", policy=dict(CODE_ASKS, new_items="ask")).sync()
        self.assertEqual(self.held(engine, "new-item"), self.EVERYTHING)

    def test_ask_code_holds_a_new_skill_whose_skill_md_grants_tools_or_runs_commands(self):
        self.seed_files({
            "kit.toml": KIT,
            "modules/work/module.toml": "".join(skill(name) for name in ("shell", "probe", "env", "prose")),
            "modules/work/skills/shell/SKILL.md": SHELL_SKILL,
            "modules/work/skills/probe/SKILL.md": INLINE_SKILL,
            "modules/work/skills/env/SKILL.md": FENCED_SKILL,
            "modules/work/skills/prose/SKILL.md": PROSE_SKILL,
        })
        a = self.machine("a", policy=dict(CODE_ASKS, new_items="ask-code"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "new-item"), ["work/env", "work/probe", "work/shell"])
        self.assertIn("KEY=!`cmd`", a.read(".claude", "skills", "prose", "SKILL.md"))

    def test_outgoing_ask_code_pushes_a_new_text_file_in_a_mixed_skill(self):
        self.seed_files(dict(mixed_skill(), **{"kit.toml": KIT, "modules/work/module.toml": skill("mixed")}))
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        a.write(a.path(".claude", "skills", "mixed", "notes.md"), "Extra notes.\n")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.remote_file("modules/work/skills/mixed/notes.md"), "Extra notes.\n")

    def test_outgoing_ask_code_holds_a_new_script_in_a_skill(self):
        self.seed_files(dict(mixed_skill(), **{"kit.toml": KIT, "modules/work/module.toml": skill("mixed")}))
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        a.write(a.path(".claude", "skills", "mixed", "run.py"), "print('run')\n")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/mixed"])
        self.assertFalse(self.remote_has("modules/work/skills/mixed/run.py"))


class RemovalTests(TextCodeTestCase):
    """B2: removals and deletions of code ask, in both directions."""

    def seed_removable(self):
        self.seed_files(dict(HOOK_FILES, **mixed_skill(), **{
            "kit.toml": KIT,
            "modules/work/module.toml": section("one") + section("two") + skill("notes") + skill("mixed") + HOOK,
            "modules/work/sections/one.md": "Rule one.\n",
            "modules/work/sections/two.md": "Rule two.\n",
            "modules/work/skills/notes/SKILL.md": skill_md("notes", "Take notes."),
            "modules/work/skills/mixed/extra.md": "Extra text.\n",
            "modules/work/skills/mixed/run.py": "print('run')\n",
        }))

    def remove_upstream(self, machine):
        machine.sync()
        self.seed_files({"modules/work/module.toml": section("one") + skill("mixed")}, "remove a hook, a section, and a skill")
        return machine.sync()

    def test_incoming_removal_of_a_hook_waits(self):
        self.seed_removable()
        a = self.machine("a", policy=CODE_ASKS)
        engine, report = self.remove_upstream(a)
        self.assertEqual(report.errors, [])
        self.assertEqual([(e["kind"], e["item_key"]) for e in engine.held.all()], [("removal", "work/guard")])
        self.assertIn("asks before removing an item that contains code", engine.held.all()[0]["summary"])
        self.assertIn("guard", self.hooks(engine))
        self.assertTrue((a.layout.installed_module("work") / "hooks" / "guard.py").is_file())

    def test_incoming_removals_of_text_apply_while_code_asks(self):
        self.seed_removable()
        a = self.machine("a", policy=CODE_ASKS)
        self.remove_upstream(a)
        self.assertNotIn("Rule two.", a.read(".claude", "CLAUDE.md"))
        self.assertFalse(a.path(".claude", "skills", "notes").exists())

    def test_outgoing_ask_code_holds_deleting_a_hook_and_approving_deletes_it_from_the_config_repo(self):
        self.seed_removable()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        (a.layout.installed_module("work") / "hooks" / "guard.py").unlink()
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(self.held(engine, "outgoing"), ["work/guard"])
        self.assertIn('name = "guard"', self.remote_file("modules/work/module.toml"))
        self.resolve(a, engine, "work/guard", "approve")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertNotIn('name = "guard"', self.remote_file("modules/work/module.toml"))
        self.assertFalse(self.remote_has("modules/work/hooks/guard.py"))
        self.assertNotIn("guard", self.hooks(engine))
        self.assertFalse((a.layout.installed_module("work") / "hooks" / "test_guard.py").exists())
        engine, report = a.sync()
        self.assertEqual(self.held(engine), [])

    def test_discarding_a_held_hook_deletion_puts_the_hook_back(self):
        self.seed_removable()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        hook = a.layout.installed_module("work") / "hooks" / "guard.py"
        hook.unlink()
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/guard"])
        self.resolve(a, engine, "work/guard", "discard")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertEqual(hook.read_text(encoding="utf-8"), "import sys\nsys.exit(0)\n")
        self.assertIn('name = "guard"', self.remote_file("modules/work/module.toml"))
        self.assertIn("guard", self.hooks(engine))

    def test_outgoing_ask_code_pushes_text_deletions(self):
        self.seed_removable()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        a.path(".claude", "skills", "mixed", "extra.md").unlink()
        shutil.rmtree(a.path(".claude", "skills", "notes"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertFalse(self.remote_has("modules/work/skills/mixed/extra.md"))
        self.assertNotIn('name = "notes"', self.remote_file("modules/work/module.toml"))

    def test_incoming_removal_of_a_hook_waits_when_only_other_changes_asks(self):
        self.seed_removable()
        a = self.machine("a", policy=dict(CODE_ASKS, code_changes="apply", other_changes="ask"))
        engine, report = self.remove_upstream(a)
        self.assertEqual(report.errors, [])
        self.assertEqual(sorted(e["item_key"] for e in engine.held.all() if e["kind"] == "removal"), ["work/guard", "work/notes", "work/two"])
        summary = next(e["summary"] for e in engine.held.all() if e["item_key"] == "work/guard")
        self.assertIn("removing an item that contains code removes its text too", summary)
        self.assertIn("guard", self.hooks(engine))

    def test_outgoing_ask_code_holds_deleting_a_script_inside_a_skill(self):
        self.seed_removable()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        a.path(".claude", "skills", "mixed", "run.py").unlink()
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/mixed"])
        self.assertTrue(self.remote_has("modules/work/skills/mixed/run.py"))


class MixedItemTests(TextCodeTestCase):
    """B3: a change to an item with text and code is judged by the files it changes."""

    def seed_mixed(self):
        self.seed_files(dict(mixed_skill(), **{
            "kit.toml": KIT,
            "modules/work/module.toml": skill("mixed") + agent("helper") + agent("keeper"),
            "modules/work/agents/helper.md": HELPER,
            "modules/work/agents/keeper.md": KEEPER,
        }))

    def seed_text_items(self):
        """A skill and a subagent that hold only text, so any code they gain is the change itself."""
        self.seed_files({
            "kit.toml": KIT,
            "modules/work/module.toml": skill("notes") + agent("reader"),
            "modules/work/skills/notes/SKILL.md": skill_md("notes", "Take notes."),
            "modules/work/agents/reader.md": "---\nname: reader\ndescription: Reads\n---\nRead carefully.\n",
        })

    def test_incoming_text_change_to_a_mixed_skill_installs(self):
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files(mixed_skill("Second procedure."), "text only")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("Second procedure.", a.read(".claude", "skills", "mixed", "SKILL.md"))

    def test_incoming_code_change_to_a_mixed_skill_waits(self):
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files({"modules/work/skills/mixed/agents/openai.yaml": OPENAI_CHANGED}, "code")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/mixed"])
        self.assertIn("asks before installing changes to code", engine.held.all()[0]["summary"])
        self.assertEqual(a.read(".claude", "skills", "mixed", "agents", "openai.yaml"), OPENAI)

    def test_a_held_code_change_stays_held_after_a_later_text_only_commit(self):
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files({"modules/work/skills/mixed/agents/openai.yaml": OPENAI_CHANGED}, "code")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/mixed"])
        self.seed_files({"modules/work/skills/mixed/SKILL.md": skill_md("mixed", "Third procedure.")}, "text after code")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/mixed"])
        self.assertIn("Follow the mixed procedure.", a.read(".claude", "skills", "mixed", "SKILL.md"))
        self.assertEqual(a.read(".claude", "skills", "mixed", "agents", "openai.yaml"), OPENAI)

    def seed_tooling(self, ignore: str) -> None:
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": ignore + skill("tooling") + section("plain"),
                         "modules/work/sections/plain.md": "Write plainly.\n",
                         "modules/work/skills/tooling/SKILL.md": skill_md("tooling", "Run the tool."),
                         "modules/work/skills/tooling/run.py": "print('run')\n"})

    def installed_skill_files(self, machine) -> list:
        folder = machine.path(".claude", "skills", "tooling")
        return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())

    def test_a_held_change_that_ignores_a_script_keeps_the_script_installed(self):
        self.seed_tooling("")
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md", "run.py"])
        self.seed_files({"modules/work/module.toml": 'ignore = ["*.py"]\n' + skill("tooling") + section("plain")}, "ignore the script")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "incoming"), ["work/tooling"])
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md", "run.py"])

    def test_a_held_change_that_stops_ignoring_a_script_does_not_install_it(self):
        self.seed_tooling('ignore = ["*.py"]\n')
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md"])
        self.seed_files({"modules/work/module.toml": skill("tooling") + section("plain")}, "stop ignoring the script")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "incoming"), ["work/tooling"])
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md"])
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/tooling"])
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md"])

    def test_a_pinned_item_keeps_the_ignore_list_of_its_pinned_commit(self):
        self.seed_tooling('ignore = ["*.py"]\n')
        a = self.machine("a", policy=dict(CODE_ASKS, code_changes="apply"))
        a.sync()
        head = git(a.layout.config, "rev-parse", "HEAD").strip()
        a.write_machine(dict(a.machine_data(), overrides={"work/tooling": {"kind": "pin", "commit": head}}))
        self.seed_files({"modules/work/module.toml": skill("tooling") + section("plain"),
                         "modules/work/skills/tooling/SKILL.md": skill_md("tooling", "Run the new tool.")}, "stop ignoring the script")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.installed_skill_files(a), ["SKILL.md"])
        self.assertIn("Run the tool.", a.read(".claude", "skills", "tooling", "SKILL.md"))

    def test_a_change_whose_installed_version_cannot_be_read_counts_as_code(self):
        from unittest import mock
        from agent_kit_sync.engine import Engine
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        plain = HELPER.replace("claude.tools:\n  - Read\n  - Grep\n", "").replace("codex.sandbox_mode: read-only\n", "")
        self.seed_files({"modules/work/agents/helper.md": plain}, "remove the tools list and the sandbox mode")
        with mock.patch.object(Engine, "_item_module_at", return_value=None):
            engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/helper"])
        self.assertIn("asks before installing changes to code", engine.held.all()[0]["summary"])

    def test_incoming_agent_body_and_description_change_installs(self):
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        body = HELPER.replace("description: Helps", "description: Helps with tasks").replace("Help with the task.", "Help with every task.")
        self.seed_files({"modules/work/agents/helper.md": body}, "description and body")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("Help with every task.", a.read(".claude", "agents", "helper.md"))

    def test_incoming_tools_list_and_sandbox_changes_wait(self):
        self.seed_mixed()
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files({"modules/work/agents/helper.md": HELPER.replace("  - Grep\n", "  - Grep\n  - Bash\n"),
                         "modules/work/agents/keeper.md": KEEPER.replace("read-only", "workspace-write")}, "tools and sandbox")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/helper", "work/keeper"])
        self.assertNotIn("Bash", a.read(".claude", "agents", "helper.md"))
        self.assertIn("read-only", a.read(".codex", "agents", "keeper.toml"))

    def test_incoming_skill_md_that_gains_allowed_tools_waits(self):
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": skill("shell"),
                         "modules/work/skills/shell/SKILL.md": skill_md("shell", "Check the repository.")})
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files({"modules/work/skills/shell/SKILL.md": SHELL_SKILL}, "grant a tool")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/shell"])
        self.assertNotIn("allowed-tools", a.read(".claude", "skills", "shell", "SKILL.md"))

    def test_incoming_body_edit_of_a_skill_that_grants_tools_installs(self):
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": skill("shell"), "modules/work/skills/shell/SKILL.md": SHELL_SKILL})
        a = self.machine("a", policy=dict(CODE_ASKS, new_items="apply"))
        a.sync()
        self.seed_files({"modules/work/skills/shell/SKILL.md": SHELL_SKILL.replace("Check the repository.", "Check the repository twice.")}, "body")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("twice", a.read(".claude", "skills", "shell", "SKILL.md"))

    def test_outgoing_text_edit_to_a_mixed_skill_pushes(self):
        self.seed_mixed()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        self.edit_installed(a, (".claude", "skills", "mixed", "SKILL.md"), "Follow the mixed procedure.", "Follow the edited procedure.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("Follow the edited procedure.", self.remote_file("modules/work/skills/mixed/SKILL.md"))

    def test_outgoing_code_edit_to_a_mixed_skill_waits(self):
        self.seed_mixed()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        a.write(a.path(".claude", "skills", "mixed", "agents", "openai.yaml"), OPENAI_CHANGED)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/mixed"])
        self.assertEqual(self.remote_file("modules/work/skills/mixed/agents/openai.yaml"), OPENAI)

    def test_outgoing_skill_md_edit_that_adds_a_command_waits(self):
        self.seed_text_items()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        self.edit_installed(a, (".claude", "skills", "notes", "SKILL.md"), "Take notes.", "Status: !`git status --short`")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/notes"])
        self.assertNotIn("git status", self.remote_file("modules/work/skills/notes/SKILL.md"))

    def test_outgoing_agent_body_edit_pushes(self):
        self.seed_mixed()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        self.edit_installed(a, (".claude", "agents", "helper.md"), "Help with the task.", "Help with every task.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("Help with every task.", self.remote_file("modules/work/agents/helper.md"))

    def test_outgoing_agent_tools_list_edit_waits(self):
        self.seed_mixed()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        self.edit_installed(a, (".claude", "agents", "helper.md"), "  - Grep\n", "  - Grep\n  - Bash\n")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/helper"])
        self.assertNotIn("Bash", self.remote_file("modules/work/agents/helper.md"))

    def test_outgoing_codex_field_added_as_model_pushes(self):
        self.seed_mixed()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        self.edit_installed(a, (".codex", "agents", "helper.toml"), 'sandbox_mode = "read-only"\n', 'sandbox_mode = "read-only"\nmodel = "gpt-5"\n')
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("codex.model: gpt-5", self.remote_file("modules/work/agents/helper.md"))

    def test_outgoing_codex_field_added_outside_the_inert_list_waits(self):
        self.seed_text_items()
        a = self.machine("a", policy=PUSH_TEXT)
        a.sync()
        path = a.path(".codex", "agents", "reader.toml")
        a.write(path, a.read(".codex", "agents", "reader.toml") + 'approval_policy = "never"\n')
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "outgoing"), ["work/reader"])
        self.assertNotIn("approval_policy", self.remote_file("modules/work/agents/reader.md"))


LINE_BREAKS = {"cr": "\r", "nel": "\u0085", "ls": "\u2028"}


def broken_agent(name: str, br: str) -> bytes:
    """A subagent whose code fields sit after a line break that only str.splitlines() and YAML see."""
    return f"---\nname: {name}\ndescription: Reads{br}codex.sandbox_mode: danger-full-access{br}claude.tools: Bash\n---\nRead.\n".encode()


def broken_skill(name: str, br: str) -> bytes:
    return f"---\nname: {name}\ndescription: Tools{br}allowed-tools: Bash\n---\nWork.\n".encode()


def plain_agent(name: str, body: str = "Read.") -> bytes:
    return f"---\nname: {name}\ndescription: Reads\n---\n{body}\n".encode()


def plain_skill(name: str, body: str = "Work.") -> bytes:
    return f"---\nname: {name}\ndescription: Tools\n---\n{body}\n".encode()


class LineBreakTests(TextCodeTestCase):
    """A header is read no more loosely than the renderer, which splits lines with str.splitlines()."""

    def seed_bytes(self, files: dict, message: str) -> None:
        """Write exact bytes, so the platform's newline translation cannot add or remove a \\r."""
        for rel, data in files.items():
            path = self.seed / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.seed_files({}, message)

    def manifest(self) -> str:
        names = [f"{kind}-{label}" for label in LINE_BREAKS for kind in ("agent", "skill")] + ["agent-crlf", "skill-crlf"]
        return "".join(agent(n) if n.startswith("agent") else skill(n) for n in names)

    def files(self, broken: bool) -> dict:
        files = {}
        for label, br in LINE_BREAKS.items():
            files[f"modules/work/agents/agent-{label}.md"] = broken_agent(f"agent-{label}", br) if broken else plain_agent(f"agent-{label}")
            files[f"modules/work/skills/skill-{label}/SKILL.md"] = broken_skill(f"skill-{label}", br) if broken else plain_skill(f"skill-{label}")
        body = "Read again." if broken else "Read."
        files["modules/work/agents/agent-crlf.md"] = plain_agent("agent-crlf", body).replace(b"\n", b"\r\n")
        files["modules/work/skills/skill-crlf/SKILL.md"] = plain_skill("skill-crlf", body).replace(b"\n", b"\r\n")
        return files

    BROKEN = sorted(f"work/{kind}-{label}" for label in LINE_BREAKS for kind in ("agent", "skill"))

    def test_new_items_with_a_field_after_another_line_break_wait(self):
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": self.manifest()})
        self.seed_bytes(self.files(broken=True), "broken headers")
        a = self.machine("a", policy=dict(CODE_ASKS, new_items="ask-code"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "new-item"), self.BROKEN)
        self.assertFalse(a.path(".codex", "agents", "agent-cr.toml").exists())
        self.assertFalse(a.path(".claude", "skills", "skill-ls").exists())
        self.assertTrue(a.path(".claude", "agents", "agent-crlf.md").is_file())
        self.assertTrue(a.path(".claude", "skills", "skill-crlf", "SKILL.md").is_file())

    def test_changes_that_add_a_field_after_another_line_break_wait(self):
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": self.manifest()})
        self.seed_bytes(self.files(broken=False), "plain headers")
        a = self.machine("a", policy=CODE_ASKS)
        engine, report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.seed_bytes(self.files(broken=True), "broken headers")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "incoming"), self.BROKEN)
        self.assertNotIn("danger-full-access", a.read(".codex", "agents", "agent-nel.toml"))
        self.assertIn("Read again.", a.read(".claude", "agents", "agent-crlf.md"))

    def test_commands_after_another_line_break_are_code(self):
        bodies = {"fence-cr": "Intro\r```!\rnode --version\r```", "fence-nel": "Intro\u0085```!\u0085node --version\u0085```",
                  "inline-ls": "Intro\u2028!`git status`"}
        self.seed_files({"kit.toml": KIT, "modules/work/module.toml": "".join(skill(name) for name in bodies)})
        self.seed_bytes({f"modules/work/skills/{name}/SKILL.md": plain_skill(name, body) for name, body in bodies.items()}, "commands")
        engine, report = self.machine("a", policy=dict(CODE_ASKS, new_items="ask-code")).sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine, "new-item"), ["work/fence-cr", "work/fence-nel", "work/inline-ls"])

    def test_signatures(self):
        from agent_kit_sync.plan import agent_code_signature, change_is_code, skill_code_signature
        for label, br in dict(LINE_BREAKS, vt="\x0b", ff="\x0c", fs="\x1c", ps="\u2029").items():
            with self.subTest(label):
                self.assertIsNone(agent_code_signature(broken_agent("x", br)))
                self.assertIsNone(skill_code_signature(broken_skill("x", br)))
                self.assertIsNone(skill_code_signature(f"{br}---\nname: x\n---\nBody.\n".encode()))
                rel = "skills/x/SKILL.md"
                self.assertTrue(change_is_code("skill", {rel: (plain_skill("x"), False)}, {rel: (broken_skill("x", br), False)}))
                fenced = plain_skill("x", f"Intro{br}```!{br}node --version{br}```")
                self.assertTrue(change_is_code("skill", {rel: (plain_skill("x"), False)}, {rel: (fenced, False)}))
        crlf = plain_agent("x").replace(b"\n", b"\r\n")
        self.assertEqual(agent_code_signature(crlf), ((), (), ()))
        self.assertFalse(change_is_code("agent", {"a.md": (plain_agent("x"), False)}, {"a.md": (crlf, False)}))
        self.assertFalse(change_is_code("skill", {"s/SKILL.md": (plain_skill("x"), False)},
                                        {"s/SKILL.md": (plain_skill("x", "A body\u2028with a separator."), False)}))


class SkillsRowTests(TextCodeTestCase):
    """B4: the `skills` row decides skills; `ask-code` installs text in skills and holds code in skills."""

    def seed_and_install(self, machine, policy):
        self.seed_files(dict(mixed_skill(), **{
            "kit.toml": 'format = 2\n[defaults]\nskills = "apply"\n[[modules]]\nname = "work"\n',
            "modules/work/module.toml": skill("mixed"),
        }))
        engine, _report = machine.sync()  # defaults.skills = "apply" installs the mixed skill.
        self.assertEqual(self.held(engine), [])
        data = machine.machine_data()
        data["policy"] = policy
        machine.write_machine(data)
        self.seed_files(dict(mixed_skill("Second procedure."), **{
            "modules/work/module.toml": skill("mixed") + skill("notes") + skill("tooling"),
            "modules/work/skills/notes/SKILL.md": skill_md("notes", "Take notes."),
            "modules/work/skills/tooling/SKILL.md": skill_md("tooling", "Run the tool."),
            "modules/work/skills/tooling/run.py": "print('run')\n",
        }), "a text edit and two new skills")
        return machine.sync()

    def test_skills_ask_code_overrides_the_repository_default(self):
        a = self.machine("a", policy=dict(CODE_ASKS))
        policy = dict(CODE_ASKS, new_items="ask", code_changes="apply", skills="ask-code", repository_policy="ignore")
        engine, report = self.seed_and_install(a, policy)
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), ["work/tooling"])
        self.assertIn("Second procedure.", a.read(".claude", "skills", "mixed", "SKILL.md"))
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertFalse(a.path(".claude", "skills", "tooling").exists())
        self.seed_files({"modules/work/skills/mixed/agents/openai.yaml": OPENAI_CHANGED}, "code")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine, "incoming"), ["work/mixed"])
        self.assertEqual(a.read(".claude", "skills", "mixed", "agents", "openai.yaml"), OPENAI)

    def test_skills_ask_still_holds_a_text_edit(self):
        a = self.machine("a", policy=dict(CODE_ASKS))
        engine, _report = self.seed_and_install(a, dict(CODE_ASKS, skills="ask"))
        self.assertEqual(self.held(engine), ["work/mixed", "work/notes", "work/tooling"])
        self.assertIn("Follow the mixed procedure.", a.read(".claude", "skills", "mixed", "SKILL.md"))


class PolicyValueTests(unittest.TestCase):
    """`ask-code` is a value for the skills and new_items rows wherever those rows are set."""

    def test_ask_code_is_accepted_in_kit_defaults_kit_policy_and_the_machine_file(self):
        with tempfile.TemporaryDirectory() as folder, as_home(Path(folder)):
            layout = Layout(Path(folder) / "kit")
            (layout.config / "modules" / "work").mkdir(parents=True)
            (layout.config / "modules" / "work" / "module.toml").write_text("", encoding="utf-8")
            (layout.config / "kit.toml").write_text(toml.dumps({
                "format": 2, "defaults": {"skills": "ask-code"}, "policy": {"new_items": "ask-code", "skills": "ask-code"},
                "modules": [{"name": "work"}]}), encoding="utf-8")
            layout.machine_file.write_text(toml.dumps({"name": "fixture", "apps": [], "python": sys.executable,
                                                       "policy": {"new_items": "ask-code", "skills": "ask-code"}}), encoding="utf-8")
            self.assertEqual(load_inventory(layout.config).defaults["skills"], "ask-code")
            machine = load_machine(layout)
            self.assertEqual((machine.policy["new_items"], machine.policy["skills"]), ("ask-code", "ask-code"))
            self.assertEqual(machine.policy_problems, [])


class ChangeIsCodeTests(unittest.TestCase):
    """The one judgement both directions use: does a change touch code? Imports stay in the
    methods, so the end-to-end tests above still load against a version without these helpers."""

    def test_skill_files(self):
        from agent_kit_sync.plan import change_is_code
        md, yaml, py = "skills/s/SKILL.md", "skills/s/agents/openai.yaml", "skills/s/run.py"
        base = {md: (b"text\n", False), yaml: (b"a: 1\n", False), py: (b"pass\n", False)}
        self.assertFalse(change_is_code("skill", base, dict(base, **{md: (b"new text\n", False)})))
        self.assertTrue(change_is_code("skill", base, dict(base, **{yaml: (b"a: 2\n", False)})))
        self.assertTrue(change_is_code("skill", base, {md: base[md], yaml: base[yaml]}))   # A script removed.
        self.assertFalse(change_is_code("skill", base, {yaml: base[yaml], py: base[py]}))  # Markdown removed.
        self.assertFalse(change_is_code("skill", base, dict(base, **{"skills/s/more.md": (b"more\n", False)})))
        self.assertTrue(change_is_code("skill", base, dict(base, **{"skills/s/more.py": (b"pass\n", False)})))
        self.assertTrue(change_is_code("skill", base, dict(base, **{md: (b"text\n", True)})))  # Made executable.
        self.assertFalse(change_is_code("skill", base, dict(base)))

    def test_skill_md_header_fields_and_commands(self):
        from agent_kit_sync.plan import change_is_code, is_code_path
        rel = "skills/s/SKILL.md"

        def judge(new: str, old: str = "") -> bool:
            before = {rel: (old.encode(), False)} if old else {}
            return change_is_code("skill", before, {rel: (new.encode(), False)})
        plain = skill_md("s", "Do the work.")
        for inert in ("argument-hint: [issue]\n", "disable-model-invocation: true\n", "metadata:\n  owner: docs\n", "model: sonnet\n"):
            with self.subTest(inert=inert):
                self.assertFalse(judge(skill_md("s", "Do the work.", inert), plain))
        for code in ("allowed-tools: Bash\n", "hooks:\n  PreToolUse: []\n", "shell: powershell\n", "context: fork\n", "agent: Explore\n",
                     "disallowed-tools: Read\n", "brand-new-field: x\n"):
            with self.subTest(code=code):
                self.assertTrue(judge(skill_md("s", "Do the work.", code), plain))
        self.assertTrue(judge(INLINE_SKILL, plain))
        self.assertTrue(judge(FENCED_SKILL, plain))
        self.assertFalse(judge(PROSE_SKILL, plain))
        self.assertTrue(judge(SHELL_SKILL))                      # A new SKILL.md that grants a tool.
        self.assertFalse(judge(plain))                           # A new SKILL.md with only text.
        self.assertTrue(change_is_code("skill", {rel: (SHELL_SKILL.encode(), False)}, {}))  # Removed.
        self.assertFalse(judge(SHELL_SKILL.replace("Check the repository.", "Check it twice."), SHELL_SKILL))
        self.assertTrue(judge(FENCED_SKILL.replace("node --version", "node --version\nrm -rf build"), FENCED_SKILL))
        self.assertTrue(judge(INLINE_SKILL.replace("--show-current", "-a"), INLINE_SKILL))
        # Case-insensitive name, and the whole-item judgement agrees.
        self.assertTrue(change_is_code("skill", {}, {"skills/s/skill.md": (SHELL_SKILL.encode(), False)}))
        self.assertTrue(is_code_path(rel, "skill", SHELL_SKILL.encode()))
        self.assertFalse(is_code_path(rel, "skill", PROSE_SKILL.encode()))
        self.assertFalse(is_code_path("skills/s/notes.md", "skill", INLINE_SKILL.encode()))  # Only SKILL.md runs commands.

    def test_unreadable_headers_are_code(self):
        from agent_kit_sync.plan import agent_code_signature, agent_is_code, skill_code_signature
        unreadable = {
            "byte order mark": "\ufeff---\nname: x\n---\nBody.\n",
            "blank line first": "\n---\nname: x\n---\nBody.\n",
            "opening line with more": "--- x\nname: x\n---\nBody.\n",
            "closing line with more": "---\nname: x\n----\nBody.\n",
            "unclosed": "---\nname: x\nBody.\n",
            "text before the first key": "---\n  stray\nname: x\n---\nBody.\n",
            "quoted key": '---\nname: x\n"hooks": {}\n---\nBody.\n',
            "complex key": "---\nname: x\n? hooks\n: {}\n---\nBody.\n",
            "merge key": "---\nname: x\n<<: *base\n---\nBody.\n",
            "flow mapping": "---\n{name: x, hooks: {}}\n---\nBody.\n",
            "space before the colon": "---\nname: x\ntools : Read\n---\nBody.\n",
            "no space after the colon": "---\nname: x\ntools:Read\n---\nBody.\n",
        }
        for label, text in unreadable.items():
            with self.subTest(label):
                self.assertIsNone(agent_code_signature(text.encode()))
                self.assertIsNone(skill_code_signature(text.encode()))
                self.assertTrue(agent_is_code(text.encode()))
        for readable in ("---\nname: x\n# a comment\ndescription: y\n---\nBody.\n", "No header at all.\n"):
            with self.subTest(readable=readable):
                self.assertFalse(agent_is_code(readable.encode()))

    def test_hooks_are_always_code_and_sections_never(self):
        from agent_kit_sync.plan import change_is_code
        same = {"hooks/h.py": (b"pass\n", False)}
        self.assertTrue(change_is_code("hook", same, same))
        self.assertFalse(change_is_code("section", {"s.md": (b"a\n", False)}, {"s.md": (b"b\n", False)}))

    def test_agents(self):
        from agent_kit_sync.plan import agent_is_code, change_is_code

        def judge(new: str, old: str = HELPER) -> bool:
            return change_is_code("agent", {"a.md": (old.encode(), False)}, {"a.md": (new.encode(), False)})
        self.assertFalse(judge(HELPER.replace("Help with the task.", "Help with every task.")))
        self.assertFalse(judge(HELPER.replace("description: Helps", "description: Helps more")))
        self.assertFalse(judge(HELPER.replace("\n", "\r\n")))
        self.assertFalse(judge(HELPER.replace("description: Helps\n", "description: Helps\nclaude.model: opus\ncolor: red\neffort: high\n")))
        self.assertTrue(judge(HELPER.replace("  - Grep\n", "  - Grep\n  - Bash\n")))
        self.assertTrue(judge(HELPER.replace("read-only", "workspace-write")))
        self.assertTrue(judge(HELPER.replace("Help with the task.", "Run {{kit.hook work/guard}}.")))
        for code in ("hooks: {}\n", "permissionMode: bypassPermissions\n", "cursor.readonly: false\n", "antigravity.subagent: true\n",
                     "memory: user\n", "skills:\n  - deploy\n", "isolation: worktree\n", "brand-new-field: x\n"):
            with self.subTest(code=code):
                self.assertTrue(judge(HELPER.replace("description: Helps\n", "description: Helps\n" + code)))
        self.assertTrue(agent_is_code(b"---\nname: x\ndescription: y\ncursor.readonly: true\n---\nBody.\n"))
        self.assertFalse(agent_is_code(b"---\nname: x\ndescription: y\nclaude.model: sonnet\ncolor: blue\n---\nBody.\n"))
        unclosed = "---\nname: helper\nHelp.\n"
        self.assertTrue(judge(unclosed + "More.\n", unclosed))


if __name__ == "__main__":
    unittest.main()



class ReviewFenceAndHeaderTests(unittest.TestCase):
    def test_r7_tilde_fences_and_a_space_before_the_bang_are_command_blocks(self):
        from agent_kit_sync.plan import EMPTY_SIGNATURE, skill_code_signature
        for opening in ("~~~!", "``` !", "~~~ !"):
            with self.subTest(opening):
                closing = opening.split()[0].rstrip("!")
                body = "---\nname: x\ndescription: x\n---\n" + opening + "\ngit status\n" + closing + "\n"
                self.assertNotEqual(skill_code_signature(body.encode("utf-8"))[2], (), opening)

    def test_r7_invisible_characters_before_a_header_make_it_unreadable(self):
        from agent_kit_sync.plan import skill_code_signature
        for name, char in (("no-break space", chr(0xA0)), ("zero-width space", chr(0x200B)), ("word joiner", chr(0x2060))):
            with self.subTest(name):
                body = char + "---\nname: x\nallowed-tools: Bash\n---\nBody.\n"
                self.assertIsNone(skill_code_signature(body.encode("utf-8")))

    def test_r7_an_inline_bang_elsewhere_is_still_text(self):
        from agent_kit_sync.plan import skill_code_signature
        body = "---\nname: x\ndescription: x\n---\nUse the ! operator and x!`y` freely.\n"
        self.assertEqual(skill_code_signature(body.encode("utf-8"))[2], ())
