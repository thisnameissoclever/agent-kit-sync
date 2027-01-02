"""[[project_mirrors]] when things go wrong: loops, hooks, other computers, odd sources, and slow or refused pushes.

The fixtures are those of test_project_mirrors: local bare repositories in temporary folders.
"""

import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import git
from test_project_mirrors import AGENT, EDITOR, GENERATED, MANIFEST, SKILL, MirrorCase
from agent_kit_sync import cli, dispatch, gitops, mirror_push, mirrors, processes, project_skills, toml
from agent_kit_sync.cli import main
from agent_kit_sync.engine import Engine

KEY = "example-owner/sample-app"
CODEX = ".codex/agents/reviewer.toml"


def agent(extra="", tools="Read, Grep, Bash", name="reviewer"):
    lines = f"name: {name}\ndescription: Review a change\n" + (f"tools: {tools}\n" if tools else "") + extra
    return f"---\n{lines}---\nLook at the change.\n"


class HardCase(MirrorCase):
    def sync(self, machine):
        engine, report = machine.sync()
        return engine, report

    def keys(self, engine):
        return sorted(a["key"] for a in engine.alerts.open())

    def messages(self, engine):
        return " ".join(a["message"] for a in engine.alerts.open())

    def command(self, machine, *args):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            code = main(list(args))
        return code, out.getvalue()

    def hook(self, git_dir, name, text):
        path = git_dir / "hooks" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        path.chmod(0o755)
        return path


class TimeoutTests(HardCase):
    def test_a_timeout_ends_the_whole_process_tree(self):
        marker, script = self.tmp / "late.txt", self.tmp / "parent.py"
        script.write_text(
            "import subprocess, sys, time\n"
            f"child = {('import time, pathlib; time.sleep(9); pathlib.Path(' + repr(marker.as_posix()) + ').write_text(chr(120))')!r}\n"
            "subprocess.Popen([sys.executable, '-c', child])\n"
            "time.sleep(40)\n", encoding="utf-8")
        alias = f"alias.slow=!\"{Path(sys.executable).as_posix()}\" \"{script.as_posix()}\""
        started = time.monotonic()
        with self.assertRaises(gitops.GitError) as caught:
            gitops.run(None, "-c", alias, "slow", plain=True, timeout=4)   # limit-is-subject: the timeout under test.
        self.assertEqual(caught.exception.code, -1)
        self.assertLess(time.monotonic() - started, 30)
        time.sleep(max(0, 12 - (time.monotonic() - started)))
        self.assertFalse(marker.exists(), "a grandchild outlived the timeout")


class OwnershipTests(HardCase):
    def test_a_copy_of_an_unknown_mirror_is_never_taken_over(self):
        machine, _repo = self.setup_mirror()
        old = "stale = true\n"
        entry = {"mirror": "other/copies", "source": ".claude/agents/reviewer.md", "source_hash": "", "copy_hash": mirrors.sha256(old.encode())}
        self.publish({CODEX: old, mirrors.MANIFEST: mirrors.manifest_bytes({CODEX: entry}).decode()})
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.show(CODEX), old)
        self.assertEqual(self.manifest()[CODEX], entry)

    def test_a_declined_apps_change_pauses_the_mirror(self):
        narrow = 'apps = ["claude", "codex", "antigravity"]\n'
        ask = {"new_items": "apply", "code_changes": "ask", "other_changes": "ask", "outgoing": "push"}
        first, _ = self.setup_mirror(narrow + MANIFEST)
        second, _ = self.setup_mirror(narrow + MANIFEST, name="b", start=False, approve=False, policy=ask)
        self.sync(first)
        self.sync(second)
        self.assertIn(CODEX, self.files())
        self.change('apps = ["claude"]\n' + MANIFEST)
        self.sync(first)
        self.assertNotIn(CODEX, self.files())
        head = self.head()
        _engine, report = self.sync(second)
        self.assertEqual(self.head(), head, "a computer with the earlier definition brought the copies back")
        for held in report.held:
            self.command(second, "held", "resolve", held, "decline")
        self.sync(second)
        self.sync(first)
        self.assertEqual(self.head(), head)

    def test_a_pinned_mirror_waits(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/copies": {"kind": "pin", "commit": git(machine.layout.config, "rev-parse", "HEAD").strip()}}
        machine.write_machine(data)
        self.change(MANIFEST + 'exclude = ["agents/reviewer"]\n')
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head)
        self.assertIn("waits, because this computer keeps an earlier version", self.status(machine))


class LoopTests(HardCase):
    def test_a_branch_put_back_is_corrected_only_once(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.publish({".claude/agents/reviewer.md": agent().replace("Look", "Read")})
        self.sync(machine)
        corrected = self.head()
        git(self.dev, "pull", "-q", "--rebase", "origin", "main")
        git(self.dev, "revert", "--no-edit", corrected)
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        reverted = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), reverted)
        self.assertEqual(self.keys(engine), [f"mirror-loop:{KEY}"])
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), reverted)
        self.publish({".claude/agents/reviewer.md": agent().replace("Look", "Check")})
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertIn("Check", self.show(CODEX))

    def test_repair_resumes_a_stopped_repository(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.publish({".claude/agents/reviewer.md": agent().replace("Look", "Read")})
        self.sync(machine)
        git(self.dev, "pull", "-q", "--rebase", "origin", "main")
        git(self.dev, "revert", "--no-edit", "HEAD")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        reverted = self.head()
        self.sync(machine)
        mirrors.unblock(machine.layout)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotEqual(self.head(), reverted)

    def test_a_skill_removed_and_added_again_is_not_a_loop(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/skills/extra/SKILL.md": SKILL})
        self.sync(machine)
        for text in (None, SKILL, None, SKILL):
            self.publish({".claude/skills/extra/SKILL.md": text})
            engine, _report = self.sync(machine)
            self.clean(engine)
        self.assertIn(".agents/skills/extra/SKILL.md", self.files())

    def test_no_more_than_six_commits_a_day(self):
        machine, _repo = self.setup_mirror()
        for number in range(8):
            self.publish({".claude/agents/reviewer.md": agent().replace("Look", f"Look {number}")})
            engine, _report = self.sync(machine)
        self.assertEqual(git(self.bare, "log", "--grep", "Update app copies", "--format=%h", "main").count("\n"), 6)
        self.assertEqual(self.keys(engine), [f"mirror-cap:{KEY}"])


class RenderingTests(unittest.TestCase):
    """The exact bytes of every generated subagent. Change any of them only together with mirrors.VERSION: two computers
    on different versions of the renderer would otherwise rewrite each other's copies."""

    SOURCE = agent("model: opus\npermissionMode: plan\n")
    PINNED = {
        1: {
            "claude": "---\nname: reviewer\ndescription: Review a change\ntools: Read, Grep, Bash\npermissionMode: plan\n---\nLook at the change.\n",
            "codex": 'name = "reviewer"\ndescription = "Review a change"\nsandbox_mode = "read-only"\ndeveloper_instructions = \'\'\'\nLook at the change.\n\'\'\'\n',
            "antigravity": "---\nname: reviewer\ndescription: Review a change\nsubagent: true\nmainAgent: false\ntools: [view_file, read_file, grep_search]\n---\nLook at the change.\n",
            "cursor": "---\nname: reviewer\ndescription: Review a change\nreadonly: true\n---\nLook at the change.\n",
            "kiro": '{\n  "name": "reviewer",\n  "description": "Review a change",\n  "prompt": "Look at the change.\\n",\n  "tools": [\n    "read"\n  ],\n  "permissions": {\n    "rules": []\n  }\n}\n',
        },
        2: {
            "claude": "---\nname: reviewer\ndescription: Review a change\ntools: Read, Grep, Bash\npermissionMode: plan\n---\nLook at the change.\n",
            "codex": 'name = "reviewer"\ndescription = "Review a change"\nsandbox_mode = "read-only"\ndeveloper_instructions = \'\'\'\nLook at the change.\n\'\'\'\n',
            "antigravity": "---\nname: reviewer\ndescription: Review a change\nsubagent: true\nmainAgent: false\ntools: [read_file]\n---\nLook at the change.\n",
            "cursor": "---\nname: reviewer\ndescription: Review a change\nreadonly: true\n---\nLook at the change.\n",
            "kiro": '{\n  "name": "reviewer",\n  "description": "Review a change",\n  "prompt": "Look at the change.\\n",\n  "tools": [\n    "read"\n  ],\n  "permissions": {\n    "rules": []\n  }\n}\n',
        },
    }

    def test_generated_bytes_are_pinned_to_the_version(self):
        parsed = mirrors.parse_agent(self.SOURCE.encode())
        found = {app: target.render(parsed) for app, target in mirrors.TARGETS.items()}
        self.assertEqual(found, self.PINNED[mirrors.VERSION])

    def test_antigravity_emits_only_unique_native_tools_that_round_trip(self):
        legacy_aliases = {
            "view_file",
            "replace_file_content",
            "multi_replace_file_content",
            "write_to_file",
            "grep_search",
            "find_by_name",
            "list_dir",
            "read_url_content",
        }
        known = {
            name
            for kind, names in dispatch.APP_TOOLS["antigravity"].items()
            if kind != "mcp"
            for name in names
        }
        cases = (
            ("", ["read_file", "run_command", "edit_file", "write_file", "search_web"]),
            ("Read, Grep, Glob, Bash", ["read_file", "run_command"]),
            ("Read, Grep, Glob, Edit, Write, Bash", ["read_file", "edit_file", "write_file", "run_command"]),
            ("Read, Grep, Glob, Bash, WebSearch, WebFetch", ["read_file", "run_command", "search_web"]),
        )
        for tool_set, expected in cases:
            with self.subTest(tools=tool_set or "<all>"):
                rendered = mirrors.TARGETS["antigravity"].copy(mirrors.parse_agent(agent(tools=tool_set).encode("utf-8")))
                tools_line = next(line for line in rendered.splitlines() if line.startswith("tools: "))
                self.assertTrue(tools_line.startswith("tools: [") and tools_line.endswith("]"), tools_line)
                emitted = [part.strip() for part in tools_line[len("tools: ["):-1].split(",") if part.strip()]
                self.assertEqual(emitted, expected)
                self.assertEqual(len(emitted), len(set(emitted)))
                self.assertTrue(set(emitted).isdisjoint(legacy_aliases))
                self.assertLessEqual(set(emitted), known)
                round_tripped = mirrors.parse_agent(rendered.encode("utf-8"))
                self.assertEqual(round_tripped.unknown, ())
                self.assertTrue(round_tripped.tools)

    def test_antigravity_empty_tool_list_reports_missing_names_vs_limits(self):
        with self.assertRaisesRegex(mirrors.Unrenderable, "none of its tools has an Antigravity name"):
            mirrors.TARGETS["antigravity"].copy(mirrors.parse_agent(agent(tools="TodoWrite").encode("utf-8")))
        for extra, tool_set in (
            ("disallowedTools: Glob\n", "Read, Grep"),
            ("disallowedTools: WebFetch\n", "WebSearch"),
            ("permissionMode: plan\n", "Edit, Bash"),
        ):
            with self.subTest(extra=extra.strip(), tools=tool_set):
                with self.assertRaisesRegex(mirrors.Unrenderable, "its limits leave no Antigravity tool"):
                    mirrors.TARGETS["antigravity"].copy(mirrors.parse_agent(agent(extra, tools=tool_set).encode("utf-8")))


class VersionUpgradeTests(HardCase):
    def test_version_1_manifest_upgrades_to_version_2_without_releasing_copies(self):
        machine, _repo = self.setup_mirror()
        v1_copy = (
            "---\n"
            "name: reviewer\n"
            "description: Review a change\n"
            "subagent: true\n"
            "mainAgent: false\n"
            "tools: [view_file, read_file, grep_search, run_command]\n"
            "---\n"
            "Look at the change.\n"
        )
        v1_manifest = json.dumps(
            {
                "version": 1,
                "files": {
                    ".agents/agents/reviewer.md": {
                        "mirror": "sample-rules/copies",
                        "source": ".claude/agents/reviewer.md",
                        "source_hash": mirrors.sha256(AGENT.encode("utf-8")),
                        "copy_hash": mirrors.sha256(v1_copy.encode("utf-8")),
                    }
                },
            },
            indent=2,
            sort_keys=True,
        ) + "\n"
        self.publish({".agents/agents/reviewer.md": v1_copy, mirrors.MANIFEST: v1_manifest})
        engine, _report = self.sync(machine)
        self.clean(engine)
        upgraded = self.show(".agents/agents/reviewer.md")
        self.assertIn("tools: [read_file, run_command]\n", upgraded)
        self.assertNotIn("view_file", upgraded)
        self.assertNotIn("grep_search", upgraded)
        manifest_data = json.loads(self.show(mirrors.MANIFEST))
        self.assertEqual(manifest_data["version"], 2)
        self.assertEqual(
            manifest_data["files"][".agents/agents/reviewer.md"]["copy_hash"],
            mirrors.sha256(upgraded.encode("utf-8")),
        )
        message = git(self.bare, "log", "-1", "--format=%B", "main")
        self.assertNotIn("Keep as hand-written:", message)
        head = self.head()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.head(), head)


class RestrictionTests(HardCase):
    def copies(self, source):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/agents/reviewer.md": source, ".claude/agents/reviewer.md": source})
        self.sync(machine)
        return machine

    def test_plan_mode_is_read_only(self):
        self.copies(agent("permissionMode: plan\n", tools="Read, Edit, Write, Bash"))
        self.assertIn('sandbox_mode = "read-only"', self.show(CODEX))
        tools = self.show(".agents/agents/reviewer.md")
        self.assertIn("read_file", tools)
        self.assertNotIn("edit_file", tools)
        self.assertNotIn("run_command", tools)
        self.assertNotIn("write_file", tools)

    def test_a_field_an_app_cannot_express_takes_its_copy_away(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.assertIn(CODEX, self.files())
        for extra in ("hooks:\n  PreToolUse:\n    - matcher: Bash\n", "somethingNew: 1\n"):
            self.publish({".claude/agents/reviewer.md": agent(extra)})
            engine, _report = self.sync(machine)
            self.assertNotIn(CODEX, self.files(), extra)
            self.assertNotIn(".agents/agents/reviewer.md", self.files(), extra)
            self.assertIn("no copy for codex", self.status(machine))
            self.publish({".claude/agents/reviewer.md": agent()})
            self.sync(machine)
            self.assertIn(CODEX, self.files())

    def test_no_shell_means_no_copy_for_an_app_that_keeps_one(self):
        machine = self.copies(agent(tools="Read, Grep"))
        self.assertNotIn(CODEX, self.files())
        self.assertIn(".agents/agents/reviewer.md", self.files())
        self.assertIn("no copy for codex", self.status(machine))

    def test_disallowed_tools(self):
        machine = self.copies(agent("disallowedTools: WebFetch\n", tools=""))
        self.assertNotIn(CODEX, self.files())
        antigravity = self.show(".agents/agents/reviewer.md")
        self.assertNotIn("search_web", antigravity)
        self.assertNotIn("read_url_content", antigravity)
        self.assertIn("run_command", antigravity)
        self.publish({".claude/agents/reviewer.md": agent("disallowedTools: Read\n", tools="Read, Grep, Glob, Bash")})
        self.sync(machine)
        antigravity = self.show(".agents/agents/reviewer.md")
        self.assertNotIn("read_file", antigravity)
        self.assertIn("run_command", antigravity)
        self.publish({".claude/agents/reviewer.md": agent("disallowedTools: MultiEdit\n", tools="Read, Edit, MultiEdit, Bash")})
        self.sync(machine)
        antigravity = self.show(".agents/agents/reviewer.md")
        self.assertNotIn("edit_file", antigravity)
        self.assertIn("read_file", antigravity)
        self.assertIn("run_command", antigravity)


def skill(extra=""):
    return f"---\nname: deploy\ndescription: Deploy the app\n{extra}---\nRun the script.\n"


class SkillRestrictionTests(HardCase):
    COPY = ".agents/skills/deploy/SKILL.md"

    def test_a_skill_the_model_may_not_start_gets_no_shared_copy(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.assertIn(self.COPY, self.files())
        for extra in ("disable-model-invocation: true\n", "hooks:\n  Stop: []\n", "context: fork\nagent: Explore\n", "something-new: 1\n"):
            mirrors.unblock(machine.layout)     # These are more commits than one day allows.
            self.publish({".claude/skills/deploy/SKILL.md": skill(extra)})
            self.sync(machine)
            self.assertFalse([p for p in self.files() if p.startswith(".agents/skills/")], extra)
            self.assertIn("skipped skills/deploy: no copy in .agents/skills", self.status(machine))
            self.publish({".claude/skills/deploy/SKILL.md": skill()})
            self.sync(machine)
            self.assertIn(self.COPY, self.files())

    def test_harmless_skill_fields_are_copied(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/skills/deploy/SKILL.md": skill("allowed-tools: Bash\nargument-hint: target\ndisable-model-invocation: false\nmetadata:\n  team: a\n")})
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertIn(self.COPY, self.files())

    def test_a_codex_restriction_beside_a_shared_skill_reaches_no_other_folder(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/skills/deploy/SKILL.md": None, ".claude/skills/deploy/run.sh": None,
                      ".agents/skills/release/SKILL.md": skill(),
                      ".agents/skills/release/agents/openai.yaml": "policy:\n  allow_implicit_invocation: false\n"})
        self.sync(machine)
        self.assertNotIn(".claude/skills/release/SKILL.md", self.files())
        self.assertIn("skipped skills/release: no copy in .claude/skills", self.status(machine))

    def test_claude_keeps_a_restriction_it_can_express(self):
        machine, _repo = self.setup_mirror()
        self.publish({".agents/skills/release/SKILL.md": skill("disable-model-invocation: true\n")})
        self.sync(machine)
        self.assertIn(".claude/skills/release/SKILL.md", self.files())

    def test_excluding_one_app_of_a_shared_folder_skips_the_folder(self):
        machine, _repo = self.setup_mirror(MANIFEST + 'exclude = ["codex:skills/deploy"]\n')
        self.sync(machine)
        self.assertNotIn(self.COPY, self.files())
        self.assertIn("skipped skills/deploy: it is excluded for codex, which reads .agents/skills", self.status(machine))


class SkillHeaderFormTests(HardCase):
    """Ways of writing a restriction that must not get past the reader."""

    def test_forms_that_hide_a_restriction_get_no_shared_copy(self):
        body = "name: deploy\ndescription: Deploy the app\n"
        limit = "disable-model-invocation: true\n"
        indented = "".join("  " + line + "\n" for line in (body + limit).splitlines())
        forms = {
            "space after the opening line": f"--- \n{body}{limit}---\nRun.\n",
            "tab after the opening line": f"---\t\n{body}{limit}---\nRun.\n",
            "header indented as a whole": f"---\n{indented}---\nRun.\n",
            "a limit nested under another key": f"---\n{body}metadata:\n  {limit}---\nRun.\n",
            "a header never closed": f"---\n{body}{limit}Run.\n",
            "a --- inside a block value": f"---\n{body}metadata: |\n  ---\n{limit}---\nRun.\n",
            "an indented --- line": f"---\n{body}  ---\n{limit}---\nRun.\n",
            "a --- with a trailing space": f"---\n{body}--- \n{limit}---\nRun.\n",
        }
        for name, text in forms.items():
            with self.subTest(name):
                self.assertTrue(mirrors.skill_refusal(".agents/skills", text.encode(), None))
        self.assertEqual(mirrors.skill_refusal(".agents/skills", f"---\n{body}disable-model-invocation: false\n---\nRun.\n".encode(), None), "")
        self.assertEqual(mirrors.skill_refusal(".agents/skills", f"---\n{body}---\nRun.\n\n--- \nMore.\n  ---\n".encode(), None), "")
        self.assertEqual(mirrors.skill_refusal(".agents/skills", b"No header.\n", None), "")

    def test_every_form_of_the_codex_setting_counts(self):
        skill_md = b"---\nname: deploy\ndescription: d\n---\nRun.\n"
        for yaml in ("policy:\n  # allow_implicit_invocation: true\n  allow_implicit_invocation: false\n",
                     "policy:\n  allow_implicit_invocation: true\n  allow_implicit_invocation: false\n",
                     "policy:\n  allow_implicit_invocation:\n"):
            with self.subTest(yaml):
                self.assertTrue(mirrors.skill_refusal(".agents/skills", skill_md, yaml.encode()))
        for yaml in ("policy:\n  allow_implicit_invocation: true\n", "# allow_implicit_invocation: false\n"):
            with self.subTest(yaml):
                self.assertEqual(mirrors.skill_refusal(".agents/skills", skill_md, yaml.encode()), "")


class ExclusionTests(HardCase):
    def test_adding_an_exclusion_removes_the_earlier_copy(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.assertIn(CODEX, self.files())
        self.assertIn(".agents/skills/deploy/SKILL.md", self.files())
        self.change(MANIFEST + 'exclude = ["codex:agents/reviewer", "codex:skills/deploy"]\n')
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotIn(CODEX, self.files())
        self.assertFalse([p for p in self.files() if p.startswith(".agents/skills/")])
        self.assertIn(".agents/agents/reviewer.md", self.files())


class CursorReadsTests(HardCase):
    def test_a_file_cursor_reads_without_its_limits_is_reported(self):
        machine, _repo = self.setup_mirror('apps = ["claude", "cursor"]\n' + MANIFEST, apps=("claude", "cursor"))
        self.publish({".claude/agents/reviewer.md": agent(tools="Read, Grep")})
        self.sync(machine)
        self.assertNotIn(".cursor/agents/reviewer.md", self.files())
        self.assertIn("Cursor reads .claude/agents/reviewer.md", self.status(machine))


class CurrentPlanTests(HardCase):
    def deferred(self, machine):
        """A sync whose mirrors have not run yet, as between letting go of the sync lock and pushing."""
        from agent_kit_sync.engine import Engine
        with machine.env():
            engine = Engine(machine.layout)
            engine.defer_mirrors = True
            engine.run()
        return engine

    def finish(self, machine, engine):
        with machine.env():
            engine.run_pending_mirrors()

    def test_a_run_without_a_caller_to_push_later_pushes_its_own_mirrors(self):
        from types import SimpleNamespace
        machine, _repo = self.setup_mirror()
        with machine.env(), redirect_stdout(io.StringIO()):
            cli._one_run(SimpleNamespace(offline=False, quiet_wait=False, background=True), machine.layout)
        self.assertLessEqual(GENERATED, self.files())

    def uninstall_during_a_push(self, *flags):
        """A background worker is in a push when `uninstall` runs, and something asks for another sync."""
        from agent_kit_sync.state import request_rerun
        machine, _repo = self.setup_mirror()
        settings = machine.path(".claude", "settings.json")
        done = []

        def push(root, commit, primary, options=()):
            if not done:
                done.append(self.command(machine, "uninstall", "--yes", *flags))
                self.assertNotIn("launcher.py", settings.read_text(encoding="utf-8") if settings.exists() else "")
                request_rerun(machine.layout)
            return "behind", ""

        with machine.env(), redirect_stdout(io.StringIO()), mock.patch.object(mirrors, "push", push):
            main(["sync", "--background", "--now"])
        self.assertEqual(done[0][0], 0, done[0][1])
        self.assertNotIn("launcher.py", settings.read_text(encoding="utf-8") if settings.exists() else "", "the hooks came back")
        from agent_kit_sync.state import Index
        self.assertEqual(Index(machine.layout).hooks, [])
        self.assertEqual(Index(machine.layout).copies, {})

    def test_an_uninstall_during_a_push_stays_done(self):
        self.uninstall_during_a_push()

    def test_an_uninstall_without_a_sync_during_a_push_stays_done(self):
        self.uninstall_during_a_push("--without-sync")

    def test_uninstall_clears_a_pending_request_for_a_sync(self):
        from agent_kit_sync.state import request_rerun
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        request_rerun(machine.layout)
        code, text = self.command(machine, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 0, text)
        self.assertFalse((machine.layout.state / "rerun").exists())

    def damaged_during_a_push(self, damage):
        machine, repo = self.setup_mirror()
        real = mirrors.push

        def push(root, commit, primary, *options):
            outcome = real(root, commit, primary, *options)
            damage(machine.layout.state / "mirror-plan.json")
            return outcome

        with mock.patch.object(mirrors, "push", push):
            self.sync(machine)
        self.assertNotEqual(git(repo, "for-each-ref", "refs/agent-kit-sync/"), "", "cleaned up as after an uninstall")
        self.assertNotIn("copies", self.state(machine))   # The push landed, and this run stopped before recording it.
        head = self.head()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.head(), head, "the copies were committed twice")
        self.assertEqual(sorted(self.manifest()), self.state(machine)["copies"])

    def test_a_plan_that_cannot_be_read_is_not_an_uninstall(self):
        self.damaged_during_a_push(lambda path: path.write_bytes(b"\x00 not json"))

    def test_a_plan_from_a_newer_version_is_not_an_uninstall(self):
        def extra(path):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["specs"][0]["newer_limit"] = ["x"]
            path.write_text(json.dumps(data), encoding="utf-8")
        self.damaged_during_a_push(extra)

    def test_a_mirror_disabled_before_its_push_is_not_pushed(self):
        machine, _repo = self.setup_mirror()
        waiting = self.deferred(machine)
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/copies": {"kind": "disable"}}
        machine.write_machine(data)
        self.deferred(machine)
        head = self.head()
        self.finish(machine, waiting)
        self.assertEqual(self.head(), head)

    def test_an_uninstall_before_the_push_stops_it(self):
        machine, repo = self.setup_mirror()
        waiting = self.deferred(machine)
        head = self.head()
        code, text = self.command(machine, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 0, text)
        self.finish(machine, waiting)
        self.assertEqual(self.head(), head)
        self.assertEqual(git(repo, "for-each-ref", "refs/agent-kit-sync/"), "")

    def test_an_uninstall_while_the_commit_is_built_stops_the_push(self):
        machine, _repo = self.setup_mirror()
        waiting = self.deferred(machine)
        real, done = mirrors.make_commit, []

        def make_commit(*args):
            commit = real(*args)
            done.append(self.command(machine, "uninstall", "--yes", "--without-sync"))
            return commit

        with mock.patch.object(mirrors, "make_commit", make_commit), mock.patch.object(mirrors, "push", return_value=("pushed", "")) as pushed:
            self.finish(machine, waiting)
        self.assertEqual(done[0][0], 0, done[0][1])
        self.assertEqual(pushed.call_count, 0)

    def test_an_older_run_keeps_the_record_of_a_repository_named_since(self):
        machine, _repo = self.setup_mirror()
        waiting = self.deferred(machine)
        self.change(MANIFEST.replace('["example-owner/sample-app"]', '["example-owner/sample-app", "example-owner/other-app"]'))
        self.sync(machine)
        self.assertIn("example-owner/other-app", mirrors.load_state(machine.layout))
        self.finish(machine, waiting)
        self.assertIn("example-owner/other-app", mirrors.load_state(machine.layout))

    def test_the_sync_that_publishes_a_changed_mirror_runs_it(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        path = machine.layout.config / "modules" / "sample-rules" / "module.toml"
        path.write_bytes((MANIFEST + 'exclude = ["agents/reviewer"]\n').encode("utf-8"))
        self.sync(machine)
        self.assertNotIn("waits, because", self.status(machine))
        self.assertNotIn(CODEX, self.files())

    def test_the_server_is_asked_again_right_before_a_commit(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("behind", "")):
            self.sync(machine)     # Fetched, and nothing landed.
        git(self.bare, "branch", "trunk", "main")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/trunk")
        old = self.head()
        from agent_kit_sync.engine import Engine
        with machine.env():
            engine = Engine(machine.layout)
            engine.throttle_fetch = True   # Within a minute of the last fetch.
            engine.run()
        self.assertEqual(self.head(), old, "committed to the branch that was primary before")
        self.assertIn(CODEX, git(self.bare, "ls-tree", "-r", "--name-only", "trunk"))


class SourceTests(HardCase):
    def test_a_deletion_is_listed_with_its_source(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.publish({".claude/agents/reviewer.md": None})
        self.sync(machine)
        message = git(self.bare, "log", "-1", "--format=%B", "main")
        self.assertIn(f"Remove: {CODEX} (copy of .claude/agents/reviewer.md, which was deleted)", message)

    def test_a_file_that_becomes_a_folder_is_copied_at_the_next_sync(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/skills/deploy/notes": "one\n"})
        self.sync(machine)
        self.publish({".claude/skills/deploy/notes": None})
        self.publish({".claude/skills/deploy/notes/a.md": "two\n"})
        self.sync(machine)
        self.sync(machine)
        self.assertEqual(self.show(".agents/skills/deploy/notes/a.md"), "two\n")

    def test_a_skill_with_a_file_over_one_megabyte_is_skipped_whole(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/skills/deploy/big.bin": "x" * (1024 * 1024 + 1)})
        engine, _report = self.sync(machine)
        self.assertFalse([p for p in self.files() if p.startswith(".agents/skills/")])
        self.assertIn("skipped skills/deploy: it holds a file over 1 MB", self.status(machine))


class StartTests(HardCase):
    def test_nothing_is_pushed_until_the_repository_is_started(self):
        machine, _repo = self.setup_mirror(approve=False)
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head)
        self.assertEqual(self.keys(engine), [f"mirror-start:{KEY}"])
        for words in ("agent-kit-sync mirrors --dry-run", f"agent-kit-sync mirrors --start {KEY}"):
            self.assertIn(words, self.messages(engine))
        [alert] = engine.alerts.open()
        self.assertTrue(alert.get("waiting"), "only the user decides on a first push, so no session may be told about it")
        self.assertEqual(alert["command"], "agent-kit-sync mirrors --dry-run")
        code, text = self.command(machine, "mirrors", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"--- {CODEX}: add", text)
        self.assertEqual(self.head(), head)
        code, _text = self.command(machine, "mirrors", "--start", KEY)
        self.assertEqual(code, 0)
        self.assertLessEqual(GENERATED, self.files())
        second, _ = self.setup_mirror(name="b", start=False, approve=False)
        self.publish({".claude/agents/fixer.md": agent(name="fixer")})
        engine, _report = self.sync(second)
        self.clean(engine)
        self.assertIn(".codex/agents/fixer.toml", self.files())

    def test_deleting_the_manifest_stops_the_mirror(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.publish({mirrors.MANIFEST: None})
        self.publish({".claude/agents/fixer.md": agent(name="fixer")})
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head)
        self.assertEqual(self.keys(engine), [f"mirror-start:{KEY}"])

    def test_the_manifest_stays_when_the_last_copy_goes(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        self.publish({".claude/agents/reviewer.md": None, ".claude/skills/deploy/SKILL.md": None, ".claude/skills/deploy/run.sh": None})
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.manifest(), {})

    def test_start_refuses_an_unknown_repository(self):
        machine, _repo = self.setup_mirror(approve=False)
        self.sync(machine)
        code, text = self.command(machine, "mirrors", "--start", "example-owner/nothing")
        self.assertEqual(code, 1)
        self.assertIn("No mirror", text)


class ErrorTests(unittest.TestCase):
    def test_only_network_and_server_errors_are_retried_quietly(self):
        for text in ("fatal: unable to access 'x': Could not resolve host: example.invalid", "ssh: connect to host x port 22: Connection timed out",
                     "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502"):
            self.assertTrue(mirrors._transient(text), text)
        for text in ("fatal: Authentication failed for 'x'", "git@x: Permission denied (publickey).\nfatal: Could not read from remote repository.",
                     "fatal: unable to access 'x': The requested URL returned error: 403", "fatal: 'x' does not appear to be a git repository",
                     "remote: lint: connection refused by the test server"):
            self.assertFalse(mirrors._transient(text), text)


class RemoteTests(HardCase):
    def test_a_changed_primary_branch_is_followed(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        git(self.bare, "branch", "trunk", "main")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/trunk")
        git(self.dev, "fetch", "-q", "origin")
        git(self.dev, "checkout", "-q", "-B", "trunk", "origin/trunk")
        (self.dev / ".claude" / "agents" / "fixer.md").write_text(agent(name="fixer"), encoding="utf-8")
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", "on trunk")
        git(self.dev, "push", "-q", "origin", "HEAD:trunk")
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertIn(".codex/agents/fixer.toml", git(self.bare, "ls-tree", "-r", "--name-only", "trunk"))
        self.assertNotIn(".codex/agents/fixer.toml", self.files())

    def test_a_deleted_primary_branch_raises_an_alert(self):
        machine, _repo = self.setup_mirror()
        self.sync(machine)
        git(self.bare, "branch", "-m", "main", "gone")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])

    def test_an_unreachable_server_is_quiet_and_waits_longer_each_time(self):
        machine, repo = self.setup_mirror()
        git(repo, "remote", "set-url", "origin", "http://127.0.0.1:1/sample-app.git")
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.state(machine)["retry"]["failures"], 1)
        with mock.patch.object(mirrors, "fetch_primary", side_effect=AssertionError("too soon")):
            engine, _report = self.sync(machine)
        self.clean(engine)

    def test_a_push_that_keeps_failing_waits_longer_each_time_while_fetching_works(self):
        machine, _repo = self.setup_mirror()
        answer = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"fatal: unable to access 'x': The requested URL returned error: 503\n")
        real = gitops.run

        def fail(repo, *args, **kwargs):
            if "push" in args:
                return answer
            return real(repo, *args, **kwargs)

        def fail_once_more():
            """Let the wait run out, sync, and answer with the failures counted and the new delay."""
            mirrors.change_state(machine.layout, lambda state: state[KEY].get("retry", {}).update(after=0))
            before = time.time()
            engine, _report = self.sync(machine)
            after = time.time()
            self.clean(engine)
            retry = self.state(machine)["retry"]
            delay = mirrors.FIRST_DELAY * 2 ** (retry["failures"] - 1)
            self.assertTrue(before + delay <= retry["after"] <= after + delay, retry)
            return retry["failures"]

        with mock.patch.object(gitops, "run", fail):
            self.assertEqual([fail_once_more() for _ in range(3)], [1, 2, 3])
        # Publishing pushes too, so it happens while pushes work.
        self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")})
        with mock.patch.object(gitops, "run", fail):
            self.assertEqual(fail_once_more(), 1, "a changed folder starts the count again")
            self.assertEqual(fail_once_more(), 2)
        mirrors.change_state(machine.layout, lambda state: state[KEY]["retry"].update(after=0))
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotIn("retry", self.state(machine))
        self.assertNotIn("push_retry", self.state(machine))
        self.publish({".claude/agents/reviewer.md": agent(extra="model: opus\n")})
        with mock.patch.object(gitops, "run", fail):
            self.assertEqual(fail_once_more(), 1, "a landed push starts the count again")
            mirrors.unblock(machine.layout)
            self.assertNotIn("push_retry", self.state(machine), "repair starts the count again")
            self.assertEqual(fail_once_more(), 1)
            mirrors.start(machine.layout, KEY)
            self.assertNotIn("push_retry", self.state(machine), "--start starts the count again")

    def test_a_failed_pushs_alert_closes_when_the_change_is_taken_back(self):
        machine, _repo = self.setup_mirror()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")})
        timed_out = ("offline", "the push did not finish in time")
        with mock.patch.object(mirrors, "push", return_value=timed_out), mock.patch.object(mirror_push, "active_hook", return_value=True):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.publish({".claude/agents/reviewer.md": AGENT})
        mirrors.change_state(machine.layout, lambda state: state[KEY]["retry"].update(after=0))
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.publish({".claude/agents/reviewer.md": agent(extra="model: haiku\n")})
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"], "a refused push still needs the user")

    def test_a_slow_checkout_filter_is_ended_with_git_at_the_time_limit(self):
        machine, repo = self.setup_mirror()
        started_file, late, script = self.tmp / "started.txt", self.tmp / "late.txt", self.tmp / "slow.py"
        script.write_text(
            "import pathlib, sys, time\n"
            f"pathlib.Path({started_file.as_posix()!r}).write_text('x')\n"
            "time.sleep(25)\n"
            f"pathlib.Path({late.as_posix()!r}).write_text('x')\n"
            "sys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
        (repo / "slow.bin").write_bytes(b"data\n")
        (repo / ".gitattributes").write_bytes(b"slow.bin filter=slow\n")
        git(repo, "add", "slow.bin", ".gitattributes")
        git(repo, "commit", "-q", "-m", "A filtered file")
        git(repo, "config", "filter.slow.smudge", f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"')
        commit = gitops.out(repo, "rev-parse", "HEAD")
        with machine.env():
            layout = machine.layout
            with mock.patch.object(mirror_push, "CHECKOUT_TIMEOUT", 8):   # limit-is-subject: the timeout under test.
                started = time.monotonic()
                with self.assertRaises(gitops.GitError) as caught:
                    with mirror_push.pushing_from(layout, KEY, repo, commit):
                        pass
        self.assertEqual(caught.exception.code, -1)
        self.assertTrue(started_file.exists(), "the filter never ran")
        self.assertLess(time.monotonic() - started, 22)
        time.sleep(max(0, 30 - (time.monotonic() - started)))
        self.assertFalse(late.exists(), "the filter outlived the timeout")

    def test_a_locked_record_of_a_temporary_worktree_is_removed(self):
        machine, repo = self.setup_mirror()
        with machine.env():
            layout = machine.layout
            where = mirror_push._base(layout, KEY) / (mirror_push.TEMPORARY_PREFIX + "locked")
            where.parent.mkdir(parents=True, exist_ok=True)
            git(repo, "worktree", "add", "-q", "--detach", "--no-checkout", str(where), "HEAD")
            git(repo, "worktree", "lock", "--reason", "initializing", str(where))
            record = repo / ".git" / "worktrees" / where.name
            self.assertTrue((record / "locked").is_file())
            mirror_push.remove_stale(layout, KEY, repo)
        self.assertFalse(record.exists())
        self.assertFalse(where.exists())

    def test_a_server_error_on_push_is_retried_not_refused(self):
        machine, _repo = self.setup_mirror()
        answer = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"fatal: unable to access 'x': The requested URL returned error: 503\n")
        real = gitops.run

        def fail(repo, *args, **kwargs):
            if "push" in args:
                return answer
            return real(repo, *args, **kwargs)

        with mock.patch.object(gitops, "run", fail):
            engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotIn("blocked", self.state(machine))
        self.assertEqual(self.state(machine)["retry"]["failures"], 1)

    def test_a_mirror_stopped_by_a_time_limit_says_it_is_tried_again_and_no_other_failure(self):
        machine, _repo = self.setup_mirror()
        for code, retried in ((-1, True), (128, False)):
            with self.subTest(code=code), mock.patch.object(mirrors, "_one", side_effect=gitops.GitError(["config"], code, "no answer")):
                engine, _report = self.sync(machine)
                message, = [alert["message"] for alert in engine.alerts.open() if alert["key"] == f"mirror:{KEY}"]
                self.assertEqual(message.endswith(". The next sync tries again."), retried, message)

    def test_a_mirror_whose_definition_git_cannot_read_waits_and_says_so(self):
        from types import SimpleNamespace
        module = SimpleNamespace(name="sample-rules", items=[], local=False, requires=None)
        (self.tmp / ".git").mkdir(exist_ok=True)
        engine = SimpleNamespace(checkout=self.tmp, _module_at=mock.Mock(side_effect=gitops.GitUnanswered(["show"], -1, "no answer")))
        with mock.patch.object(gitops, "upstream", return_value="origin/main"), mock.patch.object(gitops, "rev", return_value="0" * 40):
            paused = Engine._mirror_pauses(engine, SimpleNamespace(mirrors=[SimpleNamespace(key="sample-rules/copies")]), [module], [module], {})
        why = paused["sample-rules/copies"]
        self.assertIn("Git could not read the config repo's version", why)
        self.assertTrue(why.endswith(". The next sync tries again."), why)

    def test_a_slow_answer_from_origin_is_not_cut_off(self):
        def slow(cmd, **kwargs):
            if "ls-remote" in cmd or "fetch" in cmd or "push" in cmd:
                if kwargs["timeout"] < 120:
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, b"answer\n", b"")

        with mock.patch.object(gitops.processes, "run", side_effect=slow):
            self.assertEqual(mirrors._ask(self.tmp, "--heads", "origin"), ("ok", "answer\n"))

    def test_a_push_that_timed_out_but_landed_counts_as_pushed(self):
        machine, _repo = self.setup_mirror()
        real = gitops.run

        def late(repo, *args, **kwargs):
            done = real(repo, *args, **kwargs)
            if "push" in args:
                raise gitops.GitError(args, -1, "timed out after 3600 seconds")
            return done

        with mock.patch.object(gitops, "run", late):
            engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, set(self.state(machine)["copies"]))

    def test_a_push_that_timed_out_under_a_later_commit_counts_as_pushed(self):
        machine, _repo = self.setup_mirror()
        real, pushed = gitops.run, []

        def late(repo, *args, **kwargs):
            done = real(repo, *args, **kwargs)
            if "push" in args and not pushed:   # The helper's own push comes through here too.
                pushed.append(True)
                self.publish({"later.txt": "somebody pushed after it\n"})
                raise gitops.GitError(args, -1, "timed out after 3600 seconds")
            return done

        with mock.patch.object(gitops, "run", late):
            engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotIn("retry", self.state(machine))
        self.assertLessEqual(GENERATED, set(self.state(machine)["copies"]))
        head = self.head()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.head(), head, "pushed again")

    def tracking(self, repo):
        return git(repo, "for-each-ref", "--format=%(objectname) %(symref)", "refs/remotes/origin/main").strip()

    def stale_mirror(self):
        """A computer whose checkout has not fetched the last commit on the primary branch."""
        machine, repo = self.setup_mirror()
        self.publish({"later.txt": "not fetched by the checkout\n"})
        return machine, repo

    def test_a_hook_that_compares_with_the_tracking_branch_sees_only_the_copies(self):
        machine, repo = self.stale_mirror()
        self.hook(repo / ".git", "pre-push",
                  "#!/bin/sh\n"
                  "base=$(git merge-base HEAD refs/remotes/origin/main) || exit 1\n"
                  "for path in $(git diff --name-only $base HEAD); do\n"
                  "  case $path in .codex/*|.agents/*|.kiro/*) ;; *) echo \"not a copy: $path\" >&2; exit 1;; esac\n"
                  "done\n")
        before = self.head()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(git(self.bare, "rev-list", "--count", f"{before}..main").strip(), "1")

    def test_a_diverged_absent_symbolic_or_unfetched_tracking_ref_is_left_alone(self):
        def diverged(repo):
            git(repo, "commit", "-q", "--allow-empty", "-m", "local only")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        def absent(repo):
            git(repo, "update-ref", "-d", "refs/remotes/origin/main")

        def symbolic(repo):
            git(repo, "update-ref", "refs/remotes/origin/other", "refs/remotes/origin/main")
            git(repo, "symbolic-ref", "refs/remotes/origin/main", "refs/remotes/origin/other")

        def unfetched(repo):
            git(repo, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")

        machine, repo = self.stale_mirror()
        behind = git(repo, "rev-parse", "HEAD").strip()
        usual = git(repo, "config", "remote.origin.fetch").strip()
        for number, arrange in enumerate((diverged, absent, symbolic, unfetched)):
            with self.subTest(arrange.__name__):
                git(repo, "config", "remote.origin.fetch", usual)
                if arrange is unfetched:   # Undo the symbolic ref of the case before.
                    git(repo, "symbolic-ref", "-d", "refs/remotes/origin/main")
                git(repo, "update-ref", "refs/remotes/origin/main", behind)
                arrange(repo)
                left = self.tracking(repo)
                self.publish({".claude/agents/reviewer.md": agent(extra=f"model: opus\nmaxTurns: {number + 2}\n")})
                with mock.patch.object(mirrors, "push", return_value=("refused", "stopped here")) as push:
                    self.sync(machine)
                push.assert_called_once()
                self.assertEqual(self.tracking(repo), left)

    def test_nothing_to_commit_and_a_dry_run_leave_a_stale_tracking_ref(self):
        machine, repo = self.setup_mirror()
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.publish({"later.txt": "not fetched by the checkout\n"})
        left = self.tracking(repo)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.tracking(repo), left, "nothing to commit")
        self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")})
        code, out = self.command(machine, "mirrors", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tracking(repo), left, "a dry run")

    def checkout_snapshot(self, repo):
        """The refs, reflogs and FETCH_HEAD of `repo`, without this tool's refs and origin's tracking branch."""
        refs = [line for line in git(repo, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
                if not line.startswith(("refs/agent-kit-sync/", "refs/remotes/origin/main ", "refs/remotes/origin/HEAD "))]
        logs = {p.relative_to(repo).as_posix(): p.read_bytes() for p in (repo / ".git" / "logs").rglob("*")
                if p.is_file() and not p.as_posix().endswith("refs/remotes/origin/main")}
        head = repo / ".git" / "FETCH_HEAD"
        return refs, logs, head.read_bytes() if head.is_file() else None

    def sync_without_publishing(self, patch):
        """Sync a stale checkout under `patch`, check that its snapshot stayed, and answer with where origin/main is."""
        machine, repo = self.stale_mirror()
        before = self.checkout_snapshot(repo)
        with patch:
            self.sync(machine)
        self.assertEqual(self.checkout_snapshot(repo), before)
        return repo, git(repo, "rev-parse", "refs/remotes/origin/main").strip()

    def test_a_tracking_ref_that_cannot_be_moved_does_not_stop_the_push(self):
        real, unanswered = gitops.run, []

        def no_answer(repo, *args, **kwargs):
            if "update-ref" in args and "refs/remotes/origin/main" in args:
                unanswered.append(args)
                raise gitops.GitError(args, -1, "timed out")
            return real(repo, *args, **kwargs)

        machine, repo = self.stale_mirror()
        behind = self.tracking(repo)
        lock = repo / ".git" / "refs" / "remotes" / "origin" / "main.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        for number, (name, patch) in enumerate((("locked", None), ("no answer", mock.patch.object(gitops, "run", no_answer)))):
            with self.subTest(name):
                if number:
                    self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")})
                    git(repo, "update-ref", "refs/remotes/origin/main", behind.split()[0])
                before = self.head()
                if patch is None:
                    lock.write_bytes(b"")
                    engine, _report = self.sync(machine)
                    lock.unlink()
                    self.assertEqual(self.tracking(repo), behind, "the update did not fail")
                else:
                    with patch:
                        engine, _report = self.sync(machine)
                self.clean(engine)
                self.assertEqual(git(self.bare, "rev-list", "--count", f"{before}..main").strip(), "1")
        self.assertTrue(unanswered, "the update was not asked for")

    def test_every_pass_after_a_lost_race_moves_the_tracking_branch(self):
        machine, repo = self.stale_mirror()
        real, seen = mirrors.push, []

        def race(*args, **kwargs):
            seen.append((self.tracking(repo), self.head()))
            if len(seen) == 1:
                self.publish({"meanwhile.txt": "landed first\n"})
            return real(*args, **kwargs)

        with mock.patch.object(mirrors, "push", race):
            engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0][1], seen[1][1])
        for tracked, fetched in seen:
            self.assertEqual(tracked, fetched)

    def test_a_fetch_moves_no_ref_fetch_head_or_reflog_of_the_checkout(self):
        repo, tracked = self.sync_without_publishing(mock.patch.object(mirrors, "_still_planned", return_value=False))
        self.assertEqual(tracked, git(repo, "rev-parse", "HEAD").strip(), "a fetch moved the tracking branch")

    def test_before_a_push_only_the_tracking_branch_moves_to_what_was_fetched(self):
        _repo, tracked = self.sync_without_publishing(mock.patch.object(mirrors, "push", return_value=("behind", "")))
        self.assertEqual(tracked, self.head())

    def test_a_push_adds_only_this_tools_own_ref_and_disable_removes_it(self):
        machine, repo = self.stale_mirror()
        before = self.checkout_snapshot(repo)
        self.sync(machine)
        self.assertEqual(self.checkout_snapshot(repo), before)
        refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/agent-kit-sync/")
        self.assertEqual(refs.split(), ["refs/agent-kit-sync/mirror/main"])
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/copies": {"kind": "disable"}}
        machine.write_machine(data)
        self.sync(machine)
        self.assertEqual(git(repo, "for-each-ref", "refs/agent-kit-sync/"), "")


CHECKING_HOOK = """#!/bin/sh
read local_ref local_sha remote_ref remote_sha
top=$(git rev-parse --show-toplevel) || exit 1
cd "$top" || exit 1
[ "$(git rev-parse HEAD)" = "$local_sha" ] || { echo "HEAD is not the pushed commit" >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "the checkout is not clean" >&2; exit 1; }
[ -f .claude/agents/reviewer.md ] || { echo "the files are missing" >&2; exit 1; }
printf '%s\\n' "$top" >> "$(git rev-parse --git-common-dir)/pushed-from"
exit 0
"""


class PrePushTests(HardCase):
    def worktrees(self, repo):
        return git(repo, "worktree", "list", "--porcelain")

    def temporary(self, machine):
        base = machine.layout.state / "mirror-worktrees"
        return [p for p in base.glob("*/*")] if base.is_dir() else []

    def test_the_hook_runs_in_a_clean_temporary_worktree_at_the_new_commit(self):
        machine, repo = self.setup_mirror()
        self.hook(repo / ".git", "pre-push", CHECKING_HOOK)
        self.hook(repo / ".git", "post-checkout", "#!/bin/sh\ntouch \"$(git rev-parse --git-common-dir)/post-checkout-ran\"\n")
        (repo / "untracked.txt").write_bytes(b"mine\n")
        before = self.worktrees(repo)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        where = (repo / ".git" / "pushed-from").read_text().strip()
        self.assertIn("agent-kit-sync-push-", where)
        self.assertFalse((repo / ".git" / "post-checkout-ran").exists())
        self.assertEqual(self.worktrees(repo), before)
        self.assertEqual(self.temporary(machine), [])

    def test_a_hook_that_writes_into_its_folder_leaves_nothing_behind(self):
        machine, repo = self.setup_mirror()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        script = self.tmp / "link.py"
        script.write_text(
            "import os, subprocess, sys\n"
            "open('written.txt', 'w').write('x')\n"
            "os.makedirs('deep/er', exist_ok=True)\n"
            f"target = {str(outside)!r}\n"
            "if os.name == 'nt':\n"
            "    import _winapi\n"
            "    _winapi.CreateJunction(target, os.path.abspath('deep/er/link'))\n"
            "else:\n"
            "    os.symlink(target, 'deep/er/link')\n", encoding="utf-8")
        self.hook(repo / ".git", "pre-push", f"#!/bin/sh\n\"{Path(sys.executable).as_posix()}\" \"{script.as_posix()}\" || exit 1\n")
        before = self.worktrees(repo)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertEqual(self.temporary(machine), [])
        self.assertEqual(self.worktrees(repo), before)
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_a_refusal_shows_the_end_of_the_output_and_the_retry_command(self):
        machine, repo = self.setup_mirror()
        self.hook(repo / ".git", "pre-push", "#!/bin/sh\nfor i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do echo \"line $i\" >&2; done\n"
                                             "echo 'fatal: connection refused; token=abc123secret' >&2\nexit 1\n")
        engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        alert, = engine.alerts.open()
        self.assertIn("line 30", alert["message"])
        self.assertNotIn("abc123secret", alert["message"])
        self.assertEqual(alert["command"], "agent-kit-sync repair")
        self.assertEqual(self.temporary(machine), [])

    def test_a_second_sync_skips_the_repository_while_a_slow_hook_runs(self):
        machine, repo = self.setup_mirror()
        started, release = self.tmp / "started", self.tmp / "release"
        self.hook(repo / ".git", "pre-push", f"#!/bin/sh\ntouch \"{started.as_posix()}\"\nn=0\nwhile [ ! -f \"{release.as_posix()}\" ] && [ $n -lt 300 ]; do sleep 1; n=$((n+1)); done\n")
        before = self.worktrees(repo)
        with machine.env():
            first = threading.Thread(target=lambda: main(["sync"]))
            with redirect_stdout(io.StringIO()):
                first.start()
                deadline = time.monotonic() + 120
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.2)
                self.assertTrue(started.exists(), "the hook never started")
                head = self.head()
                try:
                    began = time.monotonic()
                    said = io.StringIO()
                    with redirect_stdout(said), mock.patch.object(cli, "_one_run", wraps=cli._one_run) as ran:
                        self.assertEqual(main(["sync"]), 0)   # The sync lock is free while the hook runs.
                    self.assertEqual(ran.call_count, 1, "the second sync did not run")
                    self.assertNotIn("Another agent-kit-sync run is in progress", said.getvalue())
                    self.assertLess(time.monotonic() - began, 120)
                    self.assertTrue(first.is_alive())
                    self.assertEqual(self.head(), head)
                    held, = self.temporary(machine)
                    self.assertEqual(git(held, "status", "--porcelain", "--ignored"), "")   # Nothing was placed in it.
                finally:
                    release.write_text("go", encoding="utf-8")
                    first.join(300)
        self.assertFalse(first.is_alive())
        self.assertLessEqual(GENERATED, self.files())
        self.assertEqual(self.worktrees(repo), before)

    def test_a_hook_named_in_the_configuration_runs_in_the_temporary_worktree(self):
        if tuple(map(int, mirrors.mirror_push.gitops.out(self.tmp, "version").split()[2].split(".")[:2])) < (2, 54):
            self.skipTest("Git 2.54 or later reads hook.<name>.command")
        machine, repo = self.setup_mirror()
        git(repo, "config", "hook.check.command", "git rev-parse --show-toplevel >&2; echo refused-by-config >&2; false")
        git(repo, "config", "hook.check.event", "pre-push")
        engine, _report = self.sync(machine)
        self.assertIn("refused-by-config", self.messages(engine))
        self.assertIn("agent-kit-sync-push-", self.messages(engine))

    def test_uninstall_cleanup_removes_what_was_added_to_the_checkout(self):
        machine, repo = self.setup_mirror()
        self.sync(machine)
        self.assertNotEqual(git(repo, "for-each-ref", "refs/agent-kit-sync/"), "")
        mirrors.cleanup(machine.layout)
        self.assertEqual(git(repo, "for-each-ref", "refs/agent-kit-sync/"), "")

    def test_a_worktree_left_by_a_crash_is_removed_and_no_other(self):
        machine, repo = self.setup_mirror()
        self.sync(machine)
        theirs = self.tmp / "trees" / "agent-kit-sync-push-theirs"
        git(repo, "worktree", "add", "-q", "--detach", str(theirs))
        folder = machine.layout.state / "mirror-worktrees" / mirrors.folder_of(KEY)
        ours = folder / "agent-kit-sync-push-crashed"
        folder.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "add", "-q", "--detach", str(ours))
        self.publish({".claude/agents/reviewer.md": agent().replace("Look", "Read")})
        self.sync(machine)
        self.assertFalse(ours.exists())
        listed = self.worktrees(repo)
        self.assertNotIn("agent-kit-sync-push-crashed", listed)
        self.assertIn("agent-kit-sync-push-theirs", listed)
        self.assertTrue(theirs.is_dir())

    def local_hook(self, folder, text):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "pre-push"
        path.write_bytes(text.encode("utf-8"))
        path.chmod(0o755)
        return path

    def husky(self, repo):
        """The folder Husky 9 generates at install time: ignored by its own .gitignore, with a wrapper for every hook."""
        folder = repo / ".husky" / "_"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".gitignore").write_bytes(b"*")
        (folder / "h").write_bytes(b'#!/usr/bin/env sh\nn=$(basename "$0")\ns=$(dirname "$(dirname "$0")")/$n\n[ ! -f "$s" ] && exit 0\nsh -e "$s" "$@"\n')
        self.local_hook(folder, '#!/usr/bin/env sh\n. "$(dirname "$0")/h"\n')
        git(repo, "config", "core.hooksPath", ".husky/_")

    RECORD = 'pwd >> "$(git rev-parse --git-common-dir)/husky-ran"\n'

    def test_a_husky_hook_runs_once_from_the_temporary_worktree(self):
        machine, repo = self.setup_mirror()
        self.publish({".husky/pre-push": self.RECORD})
        git(repo, "pull", "-q")
        self.husky(repo)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        ran, = (repo / ".git" / "husky-ran").read_text().splitlines()
        self.assertIn("agent-kit-sync-push-", ran)
        self.assertEqual(self.temporary(machine), [])
        self.assertEqual(git(repo, "status", "--porcelain"), "")

    def test_a_husky_hook_newer_than_the_checkout_runs(self):
        machine, repo = self.setup_mirror()
        self.husky(repo)
        self.publish({".husky/pre-push": "echo 'new husky hook says no' >&2\nexit 1\n"})
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head)
        self.assertIn("new husky hook says no", self.messages(engine))

    def test_husky_without_a_pre_push_script_pushes(self):
        machine, repo = self.setup_mirror()
        self.husky(repo)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())

    def test_an_absolute_hooks_path_into_the_checkout_runs_the_new_commits_hook(self):
        machine, repo = self.setup_mirror()
        self.publish({".githooks/pre-push": "#!/bin/sh\nexit 0\n"})
        git(self.dev, "update-index", "--chmod=+x", ".githooks/pre-push")
        git(self.dev, "commit", "-q", "-m", "make the hook runnable")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        git(repo, "pull", "-q")
        git(repo, "config", "core.hooksPath", (repo / ".githooks").as_posix())
        self.publish({".githooks/pre-push": "#!/bin/sh\necho 'second version says no' >&2\nexit 1\n"})
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "the checkout's older hook ran")
        self.assertIn("second version says no", self.messages(engine))

    @unittest.skipIf(os.name == "nt", "Windows has no executable bit")
    def test_a_hook_file_git_would_not_run_counts_for_nothing(self):
        machine, repo = self.setup_mirror()
        folder = repo / ".local-hooks"
        self.local_hook(folder, "#!/bin/sh\nexit 1\n").chmod(0o644)
        git(repo, "config", "core.hooksPath", ".local-hooks")
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())

    def test_a_hooks_folder_that_cannot_be_copied_stops_the_push(self):
        machine, repo = self.setup_mirror()
        folder = repo / ".local-hooks"
        git(repo, "config", "core.hooksPath", ".local-hooks")

        def subfolder():
            (folder / "lib").mkdir()

        def link():
            outside = self.tmp / "elsewhere"
            outside.mkdir(exist_ok=True)
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(folder / "linked"))
            else:
                os.symlink(outside, folder / "linked")

        def many():
            for number in range(200):
                (folder / f"file{number}").write_bytes(b"x")

        def large():
            (folder / "large.bin").write_bytes(b"x" * (5 * 1024 * 1024 + 1))

        def not_ignored():
            (folder / ".gitignore").unlink()

        head = self.head()
        for spoil, words in ((subfolder, "a link or a subfolder"), (link, "a link or a subfolder"), (many, "more than 200 files"),
                             (large, "more than 5 MB"), (not_ignored, "neither committed nor ignored")):
            with self.subTest(words):
                if folder.exists():
                    mirrors.mirror_push._remove_tree(str(folder))
                self.local_hook(folder, "#!/bin/sh\nexit 0\n")
                (folder / ".gitignore").write_bytes(b"*")
                spoil()
                mirrors.unblock(machine.layout)
                engine, _report = self.sync(machine)
                self.assertEqual(self.head(), head, "pushed without the hook")
                self.assertIn(words, self.messages(engine))
                self.assertEqual(self.temporary(machine), [])

    def test_a_hook_committed_after_the_checkouts_commit_is_run(self):
        machine, repo = self.setup_mirror()
        self.publish({".githooks/pre-push": "#!/bin/sh\necho 'new hook says no' >&2\nexit 1\n"})
        git(self.dev, "update-index", "--chmod=+x", ".githooks/pre-push")
        git(self.dev, "commit", "-q", "-m", "make the hook runnable")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        git(repo, "config", "core.hooksPath", ".githooks")
        self.assertFalse((repo / ".githooks").exists())
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "the push skipped the hook")
        self.assertIn("new hook says no", self.messages(engine))

    def test_a_hooks_path_outside_the_repository_is_run(self):
        machine, repo = self.setup_mirror()
        self.local_hook(self.tmp / "shared-hooks", "#!/bin/sh\necho 'shared hook says no' >&2\nexit 1\n")
        git(repo, "config", "core.hooksPath", (self.tmp / "shared-hooks").as_posix())
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head)
        self.assertIn("shared hook says no", self.messages(engine))

    def test_a_hook_only_the_checkout_has_stops_the_push(self):
        machine, repo = self.setup_mirror()
        self.local_hook(repo / ".local-hooks", "#!/bin/sh\nexit 0\n")
        git(repo, "config", "core.hooksPath", ".local-hooks")
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "pushed without the hook")
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.assertIn("pre-push hook that the temporary worktree would not run", self.messages(engine))
        self.assertEqual(self.temporary(machine), [])

    MARK = '#!/bin/sh\npwd >> "$(git rev-parse --git-common-dir)/hook-ran"\n'

    def committed_hook(self, repo):
        """A runnable .githooks/pre-push on the primary branch and in the checkout."""
        self.publish({".githooks/pre-push": self.MARK})
        git(self.dev, "update-index", "--chmod=+x", ".githooks/pre-push")
        git(self.dev, "commit", "-q", "-m", "make the hook runnable")
        git(self.dev, "push", "-q", "origin", "HEAD:main")
        git(repo, "pull", "-q")
        return repo / ".githooks"

    def include(self, repo, condition, folder):
        extra = self.tmp / "extra.gitconfig"
        extra.write_bytes(f"[core]\n\thooksPath = {folder}\n".encode("utf-8"))
        git(repo, "config", f"includeIf.{condition}.path", extra.as_posix())

    def assert_the_hook_runs(self, machine, repo, folder):
        found = git(repo, "rev-parse", "--git-path", "hooks/pre-push").strip()
        self.assertTrue(os.path.samefile(os.path.join(repo, found), folder / "pre-push"), "the checkout does not use the hook")
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        ran, = (repo / ".git" / "hook-ran").read_text().splitlines()
        self.assertIn("agent-kit-sync-push-", ran)

    def test_a_hooks_path_included_on_a_branch_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.committed_hook(repo)
        self.include(repo, "onbranch:main", ".githooks")
        self.assert_the_hook_runs(machine, repo, folder)

    def test_a_hooks_path_included_for_the_checkouts_git_folder_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.committed_hook(repo)
        self.include(repo, f"gitdir/i:{repo.as_posix()}/.git", ".githooks")
        self.assert_the_hook_runs(machine, repo, folder)

    def test_an_outside_hooks_path_included_on_a_branch_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.tmp / "shared-hooks"
        self.local_hook(folder, self.MARK)
        self.include(repo, "onbranch:main", folder.as_posix())
        self.assert_the_hook_runs(machine, repo, folder)

    def test_a_plain_hooks_path_setting_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.committed_hook(repo)
        git(repo, "config", "core.hooksPath", ".githooks")
        self.assert_the_hook_runs(machine, repo, folder)

    def test_an_included_absolute_hooks_path_into_the_checkout_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.committed_hook(repo)
        self.include(repo, "onbranch:main", folder.as_posix())
        self.assert_the_hook_runs(machine, repo, folder)

    def test_a_hooks_path_in_the_checkouts_worktree_configuration_is_run(self):
        machine, repo = self.setup_mirror()
        folder = self.committed_hook(repo)
        git(repo, "config", "extensions.worktreeConfig", "true")
        git(repo, "config", "--worktree", "core.hooksPath", ".githooks")
        self.assert_the_hook_runs(machine, repo, folder)

    def test_one_of_two_configured_hooks_missing_from_the_worktree_stops_the_push(self):
        machine, repo = self.setup_mirror()
        git(repo, "config", "hook.everywhere.command", "true")
        git(repo, "config", "hook.everywhere.event", "pre-push")
        extra = self.tmp / "extra.gitconfig"
        extra.write_bytes(b'[hook "on main"]\n\tcommand = true\n\tevent = pre-push\n')
        git(repo, "config", "includeIf.onbranch:main.path", extra.as_posix())
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "pushed without the hook")
        self.assertIn("applies only to the checkout", self.messages(engine))

    def pushed_options(self, machine):
        seen, real = [], mirrors.push

        def push(root, commit, primary, options=()):
            seen.append(list(options))
            return real(root, commit, primary, options)

        with mock.patch.object(mirrors, "push", push):
            engine, _report = self.sync(machine)
        self.clean(engine)
        return seen

    def test_a_relative_hooks_path_the_worktree_reads_itself_is_not_passed_on(self):
        machine, repo = self.setup_mirror()
        self.committed_hook(repo)
        git(repo, "config", "core.hooksPath", ".githooks")
        self.assertEqual(self.pushed_options(machine), [[]])
        self.assertTrue((repo / ".git" / "hook-ran").is_file())

    def test_an_included_hooks_path_the_worktree_does_not_see_is_passed_on(self):
        machine, repo = self.setup_mirror()
        self.committed_hook(repo)
        self.include(repo, "onbranch:main", ".githooks")
        options, = self.pushed_options(machine)
        self.assertEqual(options[0], "-c")
        self.assertTrue(options[1].startswith("core.hooksPath="))
        self.assertTrue((repo / ".git" / "hook-ran").is_file())

    def test_on_windows_a_folder_holding_only_pre_push_exe_is_a_hook(self):
        machine, repo = self.setup_mirror()
        folder = repo / ".local-hooks"
        folder.mkdir()
        (folder / ".gitignore").write_bytes(b"*")
        (folder / "pre-push.exe").write_bytes(b"a stand-in, never launched")
        git(repo, "config", "core.hooksPath", ".local-hooks")
        push = mirrors.mirror_push
        for windows in (True, False):
            with self.subTest(windows=windows), machine.env(), mock.patch.object(push, "_windows", return_value=windows):
                self.assertEqual(push.active_hook(repo), windows)
                with push.pushing_from(machine.layout, KEY, repo, git(repo, "rev-parse", "HEAD").strip()) as where:
                    self.assertEqual(push.map_hooks(machine.layout, repo, where), ([], ""))
                    self.assertEqual((where / ".local-hooks" / "pre-push.exe").is_file(), windows)

    def test_a_hook_reset_for_linked_worktrees_is_left_to_git(self):
        if tuple(map(int, mirrors.mirror_push.gitops.out(self.tmp, "version").split()[2].split(".")[:2])) < (2, 54):
            self.skipTest("Git 2.54 or later reads hook.<name>.command")
        machine, repo = self.setup_mirror()
        git(repo, "config", "hook.check.command", "false")
        git(repo, "config", "hook.check.event", "pre-push")
        extra = self.tmp / "extra.gitconfig"
        extra.write_bytes(b'[hook "check"]\n\tevent =\n')
        git(repo, "config", "includeIf.gitdir:**/worktrees/**.path", extra.as_posix())
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())

    def test_a_hook_disabled_only_for_linked_worktrees_stops_the_push(self):
        if tuple(map(int, mirrors.mirror_push.gitops.out(self.tmp, "version").split()[2].split(".")[:2])) < (2, 54):
            self.skipTest("Git 2.54 or later reads hook.<name>.command")
        machine, repo = self.setup_mirror()
        git(repo, "config", "hook.check.command", "true")
        git(repo, "config", "hook.check.event", "pre-push")
        extra = self.tmp / "extra.gitconfig"
        extra.write_bytes(b'[hook "check"]\n\tenabled = false\n')
        git(repo, "config", "includeIf.gitdir:**/worktrees/**.path", extra.as_posix())
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "pushed without the hook")
        self.assertIn("applies only to the checkout", self.messages(engine))

    def test_a_husky_script_the_new_commit_lacks_stops_the_push(self):
        machine, repo = self.setup_mirror()
        self.publish({".husky/pre-push": self.RECORD})
        git(repo, "pull", "-q")
        self.husky(repo)
        self.publish({".husky/pre-push": None})
        head = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.head(), head, "pushed without the check")
        self.assertIn("the new commit has none", self.messages(engine))
        self.assertEqual(self.temporary(machine), [])


class RefusalAutoRetryTests(HardCase):
    def test_refused_push_records_blocked_base_and_retries_when_primary_advances(self):
        machine, repo = self.setup_mirror()
        hook = self.hook(repo / ".git", "pre-push", "#!/bin/sh\necho 'hook broken' >&2\nexit 1\n")
        base1 = self.head()
        engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        state = self.state(machine)
        self.assertEqual(state["blocked_base"], base1)
        self.assertEqual(state["refusal_retry"]["failures"], 0)
        self.assertEqual(state["refusal_retry"]["after"], 0)
        alert = next(a for a in engine.alerts.open() if a["key"] == f"mirror:{KEY}")
        self.assertEqual(alert["repository"], KEY)
        self.assertEqual(alert["root"], str(repo))
        self.assertIn("when main updates", alert["message"])
        self.assertIn("when the agents or skills there change", alert["message"])
        self.assertIn("agent-kit-sync repair", alert["message"])

        # Same branch commit stays idle even if the hook is fixed.
        hook.unlink()
        with mock.patch.object(mirrors, "push", side_effect=AssertionError("pushed again without branch advance")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])

        # An unrelated commit on origin/main retries right away and clears refusal state.
        self.publish({"README.md": "Updated hook fix.\n"}, "unrelated fix")
        base2 = self.head()
        self.assertNotEqual(base2, base1)
        engine, _report = self.sync(machine)
        self.clean(engine)
        self.assertNotEqual(self.head(), base2)
        self.assertLessEqual(GENERATED, self.files())
        after = self.state(machine)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, after)

    def test_repeat_refusals_on_unrelated_advances_back_off_exponentially(self):
        machine, _repo = self.setup_mirror()
        base1 = self.head()
        with mock.patch.object(mirrors, "push", return_value=("refused", "still broken")) as pushed:
            engine, _report = self.sync(machine)
        self.assertEqual(pushed.call_count, 1)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.assertEqual(self.state(machine)["blocked_base"], base1)
        self.assertEqual(self.state(machine)["refusal_retry"]["failures"], 0)

        # First advance retries immediately; repeat refusal starts backoff at FIRST_DELAY.
        self.publish({"README.md": "Advance 2.\n"}, "advance 2")
        base2 = self.head()
        before = time.time()
        with mock.patch.object(mirrors, "push", return_value=("refused", "still broken")) as pushed:
            engine, _report = self.sync(machine)
        after = time.time()
        self.assertEqual(pushed.call_count, 1)
        state = self.state(machine)
        self.assertEqual(state["blocked_base"], base2)
        self.assertEqual(state["refusal_retry"]["failures"], 1)
        self.assertTrue(before + mirrors.FIRST_DELAY <= state["refusal_retry"]["after"] <= after + mirrors.FIRST_DELAY)

        # Advance during backoff stays idle and preserves blocked_base == base2 so base3 is retried later.
        self.publish({"README.md": "Advance 3.\n"}, "advance 3")
        with mock.patch.object(mirrors, "push", side_effect=AssertionError("retried during backoff")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.state(machine)["blocked_base"], base2)
        self.assertIn("waiting before trying the updated branch again", self.state(machine)["waiting"])

        # After backoff expires, base3 retries and doubles delay (failures=2, then 3).
        for step, expected_failures in ((3, 2), (4, 3)):
            if step == 4:
                self.publish({"README.md": f"Advance {step}.\n"}, f"advance {step}")
            expected_base = self.head()
            mirrors.change_state(machine.layout, lambda s: s[KEY]["refusal_retry"].update(after=0))
            expected_delay = mirrors.FIRST_DELAY * 2 ** (expected_failures - 1)
            before = time.time()
            with mock.patch.object(mirrors, "push", return_value=("refused", "still broken")) as pushed:
                self.sync(machine)
            after = time.time()
            self.assertEqual(pushed.call_count, 1)
            state = self.state(machine)
            self.assertEqual(state["blocked_base"], expected_base)
            self.assertEqual(state["refusal_retry"]["failures"], expected_failures)
            self.assertTrue(before + expected_delay <= state["refusal_retry"]["after"] <= after + expected_delay)

        # High failure counts cap at MAX_DELAY.
        self.publish({"README.md": "Advance cap.\n"}, "advance cap")
        mirrors.change_state(machine.layout, lambda s: s[KEY]["refusal_retry"].update(failures=20, after=0))
        before = time.time()
        with mock.patch.object(mirrors, "push", return_value=("refused", "still broken")):
            self.sync(machine)
        after = time.time()
        self.assertTrue(before + mirrors.MAX_DELAY <= self.state(machine)["refusal_retry"]["after"] <= after + mirrors.MAX_DELAY)

        # Changing watched folders resets refusal backoff and retries immediately.
        self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")}, "agent change")
        engine, _report = self.sync(machine)
        self.clean(engine)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, self.state(machine))

    def test_refusal_state_clears_when_copies_are_no_longer_needed_or_on_unblock_and_start(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.assertIn("blocked_base", self.state(machine))
        self.assertIn("refusal_retry", self.state(machine))

        # Another computer pushes the copies, so this computer sees `not needed`.
        second, _ = self.setup_mirror(name="b", apps=("claude",), start=False)
        self.sync(second)
        engine, _report = self.sync(machine)
        self.clean(engine)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, self.state(machine))

        # unblock() and start() clear blocked_base and refusal_retry.
        self.publish({".claude/agents/reviewer.md": agent(extra="model: haiku\n")})
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        self.assertIn("blocked_base", self.state(machine))
        mirrors.unblock(machine.layout)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, self.state(machine))

        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        self.assertIn("blocked_base", self.state(machine))
        mirrors.start(machine.layout, KEY)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, self.state(machine))

    def test_refusal_retry_clears_fingerprint_when_retry_hits_early_exit(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        self.publish({"README.md": "Advance.\n"}, "advance")
        with mock.patch.object(mirrors, "push", return_value=("behind", "")):
            engine, _report = self.sync(machine)
        state = self.state(machine)
        self.assertNotIn("fingerprint", state)
        self.assertNotIn("blocked_base", state)
        self.assertIn("other pushes kept landing first", state["waiting"])

    def test_unhooked_refusal_without_blocked_base_is_not_auto_retried_on_branch_advance(self):
        machine, repo = self.setup_mirror()
        folder = repo / ".local-hooks"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "pre-push"
        path.write_bytes(b"#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        git(repo, "config", "core.hooksPath", ".local-hooks")
        engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.assertIn("blocked", self.state(machine))
        self.assertNotIn("blocked_base", self.state(machine))
        self.publish({"README.md": "Unrelated.\n"}, "unrelated")
        with mock.patch.object(mirrors, "push", side_effect=AssertionError("should not auto-retry unhooked refusal")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])

    def test_commit_none_closes_open_refusal_alert_and_clears_state(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            engine, _report = self.sync(machine)
        self.assertEqual(self.keys(engine), [f"mirror:{KEY}"])
        self.publish({"README.md": "Advance.\n"}, "advance")
        with mock.patch.object(mirrors, "make_commit", return_value=None):
            engine, _report = self.sync(machine)
        self.clean(engine)
        state = self.state(machine)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, state)

    def test_legacy_refusal_without_blocked_base_retries_once_and_records_blocked_base(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        # Match the record shape written by the previous version before blocked_base existed.
        mirrors.change_state(machine.layout, lambda s: (s[KEY].pop("blocked_base", None), s[KEY].pop("refusal_retry", None)))
        self.assertEqual(self.state(machine)["note"], "the push was refused")
        self.assertNotIn("blocked_base", self.state(machine))
        with mock.patch.object(mirrors, "push", return_value=("refused", "still broken")) as pushed:
            self.sync(machine)
        self.assertEqual(pushed.call_count, 1)
        self.assertEqual(self.state(machine)["blocked_base"], self.head())
        with mock.patch.object(mirrors, "push", side_effect=AssertionError("retried again on the same commit")):
            self.sync(machine)

        # Simulate a legacy refusal whose remote branch now accepts pushes.
        mirrors.change_state(machine.layout, lambda s: (s[KEY].pop("blocked_base", None), s[KEY].pop("refusal_retry", None)))
        engine, _report = self.sync(machine)
        self.clean(engine)
        state = self.state(machine)
        for field in ("blocked", "blocked_base", "refusal_retry"):
            self.assertNotIn(field, state)

    def test_refusal_retry_clears_on_problem_and_not_started_and_records_alert_metadata(self):
        machine, repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        self.assertIn("refusal_retry", self.state(machine))
        self.publish({"README.md": "Advance for problem.\n"}, "advance problem")
        with mock.patch.object(mirrors, "read_branch", return_value=mirrors.Result(problem="broken")):
            engine, _report = self.sync(machine)
        state = self.state(machine)
        self.assertNotIn("refusal_retry", state)
        problem_alert = next(a for a in engine.alerts.open() if a["key"] == f"mirror:{KEY}")
        self.assertEqual(problem_alert["repository"], KEY)
        self.assertEqual(problem_alert["root"], str(repo))

        self.publish({".claude/agents/reviewer.md": agent(extra="model: sonnet\n")}, "source change for refusal")
        with mock.patch.object(mirrors, "push", return_value=("refused", "no")):
            self.sync(machine)
        self.assertIn("refusal_retry", self.state(machine))
        self.publish({"README.md": "Advance for not started.\n"}, "advance not started")
        mirrors.change_state(machine.layout, lambda s: s[KEY].pop("start", None))
        with mock.patch.object(mirrors, "read_branch", return_value=mirrors.Result(changes={"x": ("100644", "", b"data")}, started=False)):
            engine, _report = self.sync(machine)
        state = self.state(machine)
        self.assertNotIn("refusal_retry", state)
        start_alert = next(a for a in engine.alerts.open() if a["key"] == f"mirror-start:{KEY}")
        self.assertEqual(start_alert["repository"], KEY)
        self.assertEqual(start_alert["root"], str(repo))


if __name__ == "__main__":
    unittest.main()
