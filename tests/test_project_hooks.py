"""Hooks from [[project_hooks]] run only for sessions in the repositories they name."""

import json
import os
import unittest
from unittest import mock

from support import git
from test_project_items_sync import HookCase
from agent_kit_sync import processes
from agent_kit_sync.model import ConfigError, load_module
from agent_kit_sync.project_scope import resolved_path

import subprocess
import sys


MANIFEST = ('[[project_hooks]]\nname = "guard"\nfile = "hooks/guard.py"\ntests = ["tests/test_pass.py"]\n'
            'events = ["pre_tool_use"]\ntools = ["shell"]\nrepositories = ["example-owner/sample-app"]\n')
GUARD = 'import sys\nsys.stderr.write("guard ran")\nsys.exit(2)\n'
EXTRA = {"modules/sample-rules/hooks/guard.py": GUARD, "modules/sample-rules/tests/test_pass.py": "print('ok')\n"}


class ProjectHookCase(HookCase):
    def setup_hook(self, manifest=MANIFEST, name="a"):
        self.start(manifest, extra=EXTRA)
        machine = self.machine_with(name, apps=("claude", "codex", "cursor", "antigravity"))
        repo = resolved_path(self.repo(machine, "sample-app"))
        git(repo, "remote", "add", "origin", "https://github.com/example-owner/sample-app.git")
        self.launcher(machine)
        return machine, repo

    def hook(self, machine, cwd, payload=None, app="claude", project_dir=None):
        data = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": "s1", "cwd": str(cwd), **(payload or {})}
        if cwd is None:
            del data["cwd"]
        # Set here, never inherited: the tests may themselves run inside Claude Code.
        with machine.env(), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(project_dir or "")}):
            return processes.run([sys.executable, "-I", "-S", str(machine.layout.launcher), "hook", app, "pre_tool_use"],
                                 input=json.dumps(data).encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def ran(self, machine, cwd, **kwargs):
        result = self.hook(machine, cwd, **kwargs)
        self.assertIn(result.returncode, (0, 2), result.stderr)
        return b"guard ran" in result.stderr + result.stdout

    def hooks(self, machine):
        return self.index(machine)["hooks"]

    def log(self, machine):
        path = machine.layout.logs / "project-hooks.log"
        return path.read_text(encoding="utf-8") if path.is_file() else ""


class ParsingTests(ProjectHookCase):
    def load(self, text):
        folder = self.tmp / "module"
        (folder / "hooks").mkdir(parents=True, exist_ok=True)
        (folder / "tests").mkdir(exist_ok=True)
        (folder / "hooks" / "guard.py").write_text(GUARD, encoding="utf-8")
        (folder / "tests" / "test_pass.py").write_text("", encoding="utf-8")
        (folder / "module.toml").write_text(text, encoding="utf-8")
        return load_module(folder, "sample-rules", local=True)

    def test_table(self):
        item, = self.load(MANIFEST).items
        self.assertEqual((item.kind, item.name, item.table, item.project), ("hook", "guard", "project_hooks", True))

    def test_refusals(self):
        for text, words in (
            (MANIFEST.replace("project_hooks", "hooks"), "outside"),
            (MANIFEST.replace('repositories = ["example-owner/sample-app"]\n', ""), "repositories"),
            (MANIFEST + MANIFEST.replace("project_hooks", "hooks").replace('repositories = ["example-owner/sample-app"]\n', ""), "two hooks"),
        ):
            with self.assertRaisesRegex(ConfigError, words):
                self.load(text)


class DispatchTests(ProjectHookCase):
    def test_runs_in_the_checkout_and_its_linked_worktree_and_nowhere_else(self):
        machine, repo = self.setup_hook()
        tree = self.worktree(machine, repo)
        other = resolved_path(self.repo(machine, "other-app"))
        engine, _report = machine.sync()
        self.clean(engine)
        entry, = self.hooks(machine)
        self.assertTrue(entry["project"])
        self.assertEqual([c["name"] for c in entry["checkouts"]], ["example-owner/sample-app"])
        (repo / "sub").mkdir()
        for folder in (repo, repo / "sub", tree):
            self.assertTrue(self.ran(machine, folder), folder)
        for folder in (other, machine.home):
            self.assertFalse(self.ran(machine, folder), folder)
        self.assertEqual(self.log(machine), "")

    def test_a_cursor_workspace_folder_counts(self):
        machine, repo = self.setup_hook()
        machine.sync()
        other = resolved_path(self.repo(machine, "other-app"))
        payload = {"cursor_version": "1.0", "workspace_roots": [str(other), str(repo)], "tool_name": "Shell", "hook_event_name": "preToolUse"}
        self.assertTrue(self.ran(machine, other, payload=payload))
        payload["workspace_roots"] = [str(other)]
        self.assertFalse(self.ran(machine, other, payload=payload))

    def test_a_folder_that_cannot_be_read_runs_nothing_and_is_logged_once(self):
        machine, repo = self.setup_hook()
        machine.sync()
        broken = machine.path("broken")
        broken.mkdir()
        (broken / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
        for _ in range(2):
            self.assertFalse(self.ran(machine, broken))
            self.assertFalse(self.ran(machine, machine.path("missing")))
        lines = self.log(machine).splitlines()
        self.assertEqual(len(lines), 2, lines)

    def test_a_hook_that_fails_closed_runs_when_the_folder_is_unknown(self):
        machine, repo = self.setup_hook(MANIFEST + 'on_failure = "closed"\n')
        machine.sync()
        broken = machine.path("broken")
        broken.mkdir()
        (broken / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
        other = resolved_path(self.repo(machine, "other-app"))
        for folder in (broken, machine.path("missing"), None):
            self.assertTrue(self.ran(machine, folder), folder)
        self.assertFalse(self.ran(machine, other))
        self.assertFalse(self.ran(machine, machine.home))

    def test_claude_project_dir_counts(self):
        machine, repo = self.setup_hook()
        machine.sync()
        other = resolved_path(self.repo(machine, "other-app"))
        self.assertTrue(self.ran(machine, other, project_dir=repo))
        self.assertFalse(self.ran(machine, other, project_dir=other))

    def test_status_shows_what_was_skipped_because_the_folder_was_unknown(self):
        machine, _repo = self.setup_hook()
        machine.sync()
        self.assertFalse(self.ran(machine, machine.path("missing")))
        status = self.status(machine)
        self.assertIn("skipped sample-rules/guard, because the session's folder is unknown", status)

    def test_an_antigravity_workspace_folder_counts(self):
        machine, repo = self.setup_hook()
        machine.sync()
        other = resolved_path(self.repo(machine, "other-app"))
        call = {"conversationId": "c1", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
        self.assertTrue(self.ran(machine, None, payload=dict(call, workspacePaths=[str(other), str(repo)]), app="antigravity"))
        self.assertFalse(self.ran(machine, None, payload=dict(call, workspacePaths=[str(other)]), app="antigravity"))

    def test_a_hook_moves_between_the_two_tables(self):
        everywhere = MANIFEST.replace("project_hooks", "hooks").replace('repositories = ["example-owner/sample-app"]\n', "")
        machine, repo = self.setup_hook(everywhere)
        other = resolved_path(self.repo(machine, "other-app"))
        machine.sync()
        self.assertTrue(self.ran(machine, other))
        for number, (manifest, elsewhere) in enumerate(((MANIFEST, False), (everywhere, True))):
            self.seed_files({"modules/sample-rules/module.toml": manifest}, f"move the hook {number}")
            engine, _report = machine.sync()
            self.clean(engine)
            self.assertEqual(self.ran(machine, other), elsewhere)
            self.assertTrue(self.ran(machine, repo))

    def test_a_pin_that_leaves_the_hook_unregistered_is_reported(self):
        everywhere = MANIFEST.replace("project_hooks", "hooks").replace('repositories = ["example-owner/sample-app"]\n', "")
        machine, _repo = self.setup_hook(everywhere)
        machine.sync()
        old = git(machine.layout.config, "rev-parse", "HEAD").strip()
        self.seed_files({"modules/sample-rules/module.toml": MANIFEST}, "scope the hook")
        machine.sync()
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/guard": {"kind": "pin", "commit": old}}
        machine.write_machine(data)
        machine.sync()
        self.assertEqual(self.hooks(machine), [])
        self.assertIn("Project hook sample-rules/guard is not registered on this machine", self.status(machine))

    def test_no_checkout_on_this_machine_runs_nowhere(self):
        machine, repo = self.setup_hook(MANIFEST.replace("sample-app", "absent-app"))
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(self.hooks(machine)[0]["checkouts"], [])
        self.assertFalse(self.ran(machine, repo))
        self.assertIn("runs nowhere", self.status(machine))

    def test_status_and_doctor_say_where(self):
        machine, repo = self.setup_hook()
        machine.sync()
        self.assertIn(f"Project hook sample-rules/guard runs only for sessions in: example-owner/sample-app ({repo}", self.status(machine))
        self.assertNotIn("Project skill", self.status(machine))

    def test_a_global_version_does_not_return_after_the_scope_is_accepted(self):
        machine, repo = self.setup_hook()
        machine.sync()
        self.assertEqual(self.index(machine)["scoped_items"], ["sample-rules/guard"])
        from agent_kit_sync.plan import Planner
        from agent_kit_sync.tree import Tree
        from agent_kit_sync.model import load_machine
        from agent_kit_sync.state import Index
        folder = self.tmp / "old"
        (folder / "hooks").mkdir(parents=True)
        (folder / "tests").mkdir()
        (folder / "hooks" / "guard.py").write_text(GUARD, encoding="utf-8")
        (folder / "tests" / "test_pass.py").write_text("", encoding="utf-8")
        (folder / "module.toml").write_text(MANIFEST.replace("project_hooks", "hooks").replace('repositories = ["example-owner/sample-app"]\n', ""), encoding="utf-8")
        with machine.env():
            old = load_module(folder, "sample-rules", local=False)
            index = Index(machine.layout)
            plan = Planner(machine.layout, load_machine(machine.layout), [old], lambda m, i: Tree(m.root), scoped_keys=set(index.scoped_items)).build()
        self.assertEqual(plan.hooks, [])


if __name__ == "__main__":
    unittest.main()
