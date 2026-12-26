"""Project subagents, copies in linked worktrees, and placement when Git creates a worktree."""

import io
import json
import os
import shutil
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import ROOT, git
from test_project_sections import Case
from agent_kit_sync import gitops, placement, project_skills
from agent_kit_sync.cli import main
from agent_kit_sync.model import ConfigError, load_module
from agent_kit_sync.project_scope import resolved_path


MANIFEST = ('[[project_agents]]\nname = "reviewer"\nfile = "agents/reviewer.md"\n'
            'repositories = ["example-owner/sample-app"]\n')
SOURCE = "modules/sample-rules/agents/reviewer.md"
AGENT = "---\nname: reviewer\ndescription: Review a change\n---\nLook at the change.\n"
ZEROS = "0" * 40
ALL_APPS = ("claude", "codex", "cursor", "antigravity")
ENOUGH_GIT = placement.git_places()[0]


class ItemCase(Case):
    def setup_agent(self, apps=("claude",), name="a", manifest=MANIFEST):
        self.start(manifest, extra={SOURCE: AGENT})
        machine = self.machine_with(name, apps=apps)
        repo = resolved_path(self.repo(machine, "sample-app"))
        git(repo, "remote", "add", "origin", "https://github.com/example-owner/sample-app.git")
        return machine, repo

    def worktree(self, machine, repo, name="feature"):
        path = machine.path("trees", name)
        path.parent.mkdir(exist_ok=True)
        with machine.env():
            git(repo, "worktree", "add", "-q", "-b", name, str(path))
        return resolved_path(path)

    def agent(self, root):
        return root / ".claude" / "agents" / "reviewer.md"

    def records(self, machine):
        return {e["path"]: e for e in self.index(machine)["copies"].values() if e.get("project_root")}

    def clean(self, engine):
        self.assertEqual([a["message"] for a in engine.alerts.open()], [])

    def disable(self, machine):
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/reviewer": {"kind": "disable"}}
        machine.write_machine(data)

    def status(self, machine):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            main(["status"])
        return out.getvalue()


class ParsingTests(ItemCase):
    def load(self, text):
        folder = self.tmp / "module"
        (folder / "agents").mkdir(parents=True, exist_ok=True)
        (folder / "agents" / "reviewer.md").write_text(AGENT, encoding="utf-8")
        (folder / "module.toml").write_text(text, encoding="utf-8")
        return load_module(folder, "sample-rules", local=True)

    def test_table(self):
        item, = self.load(MANIFEST + 'apps = ["claude", "codex"]\n').items
        self.assertEqual((item.kind, item.name, item.table, item.project), ("agent", "reviewer", "project_agents", True))

    def test_refusals(self):
        for text, words in (
            (MANIFEST.replace("project_agents", "agents"), "outside"),
            (MANIFEST.replace('"reviewer"\n', '"re viewer"\n'), "hyphenated"),
            (MANIFEST.replace('repositories = ["example-owner/sample-app"]\n', ""), "repositories"),
            (MANIFEST + "apps = []\n", "apps"),
            (MANIFEST + 'apps = ["vim"]\n', "apps"),
            (MANIFEST + '[[agents]]\nname = "reviewer"\nfile = "agents/reviewer.md"\n', "two agents"),
        ):
            with self.assertRaisesRegex(ConfigError, words):
                self.load(text)


class InstallTests(ItemCase):
    def test_each_app_gets_its_file_in_the_main_checkout_and_each_worktree(self):
        machine, repo = self.setup_agent(apps=ALL_APPS)
        tree = self.worktree(machine, repo)
        engine, _report = machine.sync()
        self.clean(engine)
        for root in (repo, tree):
            self.assertIn("Look at the change.", self.agent(root).read_text(encoding="utf-8"))
            self.assertIn('developer_instructions', (root / ".codex" / "agents" / "reviewer.toml").read_text(encoding="utf-8"))
            self.assertTrue((root / ".agents" / "agents" / "reviewer.md").is_file())
            self.assertFalse((root / ".cursor").exists())
            self.assertEqual(git(root, "status", "--porcelain", "-uall"), "")
        self.assertFalse(machine.path(".claude", "agents", "reviewer.md").exists())
        self.assertFalse(machine.path(".codex", "agents", "reviewer.toml").exists())

    def test_apps_narrows_the_module(self):
        machine, repo = self.setup_agent(apps=ALL_APPS, manifest=MANIFEST + 'apps = ["cursor"]\n')
        machine.sync()
        self.assertTrue((repo / ".cursor" / "agents" / "reviewer.md").is_file())
        self.assertFalse((repo / ".claude").exists())

    def test_git_is_not_asked_about_worktrees_that_need_nothing(self):
        machine, repo = self.setup_agent(apps=("claude", "codex"))
        trees = [self.worktree(machine, repo, name) for name in ("one", "two", "three")]
        with mock.patch.object(project_skills, "tracked_paths", wraps=project_skills.tracked_paths) as tracked:
            machine.sync()
        asked = [Path(call.args[0]) for call in tracked.call_args_list]
        self.assertEqual(sorted(asked), sorted([repo, *trees] * 2))   # To decide, and again just before writing.
        with mock.patch.object(gitops, "run", wraps=gitops.run) as run:
            engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual([c.args for c in run.call_args_list if c.args[0] is not None and Path(c.args[0]) in trees], [])

    def test_tracked_and_unowned_files_are_left_alone(self):
        machine, repo = self.setup_agent()
        self.agent(repo).parent.mkdir(parents=True)
        self.agent(repo).write_text("committed\n", encoding="utf-8")
        git(repo, "add", "-f", ".claude/agents/reviewer.md")
        git(repo, "commit", "-q", "-m", "Add agent")
        tree = self.worktree(machine, repo)
        other = self.worktree(machine, repo, "other")
        self.agent(other).write_text("mine\n", encoding="utf-8")
        for _ in range(2):
            engine, _report = machine.sync()
        self.assertEqual(self.agent(repo).read_text(encoding="utf-8"), "committed\n")
        self.assertEqual(self.agent(tree).read_text(encoding="utf-8"), "committed\n")
        self.assertEqual(self.agent(other).read_text(encoding="utf-8"), "mine\n")
        self.assertEqual(self.records(machine), {})
        alert, = engine.alerts.open()
        self.assertIn(": 3.", alert["message"])
        with mock.patch.object(project_skills, "tracked_paths", wraps=project_skills.tracked_paths) as tracked:
            machine.sync()
        self.assertEqual(tracked.call_count, 0)   # Nothing changed, so Git is not asked again.

    def test_tracked_file_with_the_planned_bytes_is_not_taken_over(self):
        machine, repo = self.setup_agent()
        machine.sync()
        planned = self.agent(repo).read_bytes()
        self.disable(machine)
        machine.sync()
        self.agent(repo).parent.mkdir(parents=True, exist_ok=True)
        self.agent(repo).write_bytes(planned)
        git(repo, "add", "-f", ".claude/agents/reviewer.md")
        git(repo, "commit", "-q", "-m", "Add agent")
        tree = self.worktree(machine, repo)
        data = machine.machine_data()
        data["overrides"] = {}
        machine.write_machine(data)
        machine.sync()
        self.assertNotIn(str(self.agent(tree)), self.records(machine))

    def test_a_file_with_the_planned_bytes_is_taken_over_in_a_worktree_only(self):
        machine, repo = self.setup_agent()
        machine.sync()
        planned = self.agent(repo).read_bytes()
        tree = self.worktree(machine, repo)
        self.agent(tree).parent.mkdir(parents=True)
        self.agent(tree).write_bytes(planned)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertIn(str(self.agent(tree)), self.records(machine))

    def test_a_removed_worktree_is_forgotten_without_an_alert(self):
        machine, repo = self.setup_agent()
        tree = self.worktree(machine, repo)
        edited = self.worktree(machine, repo, "edited")
        machine.sync()
        self.agent(edited).write_text("mine\n", encoding="utf-8")
        engine, _report = machine.sync()
        self.assertEqual(len(engine.alerts.open()), 1)
        for gone in (tree, edited):
            git(repo, "worktree", "remove", "--force", str(gone))
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(list(self.records(machine)), [str(self.agent(repo))])

    def test_a_reused_worktree_path_is_recorded_again(self):
        machine, repo = self.setup_agent()
        tree = self.worktree(machine, repo)
        machine.sync()
        old = self.records(machine)[str(self.agent(tree))]["hash"]
        git(repo, "worktree", "remove", "--force", str(tree))
        self.change(extra={SOURCE: AGENT + "More.\n"})
        git(repo, "worktree", "add", "-q", str(tree), "feature")
        self.agent(tree).parent.mkdir(parents=True)
        self.agent(tree).write_bytes(self.agent(repo).read_bytes().replace(b"Look at the change.\n", b"Look at the change.\nMore.\n"))
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertNotEqual(self.records(machine)[str(self.agent(tree))]["hash"], old)

    def test_update_disable_and_uninstall_cover_worktrees(self):
        machine, repo = self.setup_agent()
        tree = self.worktree(machine, repo)
        machine.sync()
        self.change(extra={SOURCE: AGENT + "More.\n"})
        machine.sync()
        self.assertIn("More.", self.agent(tree).read_text(encoding="utf-8"))
        self.assertIn("sample-rules/reviewer: installed for", self.status(machine))
        self.assertIn("linked worktrees with a copy: 1", self.status(machine))
        self.assertEqual(self.run_cli(machine, "uninstall", "--yes", "--without-sync"), 0)
        self.assertFalse(self.agent(repo).exists())
        self.assertFalse(self.agent(tree).exists())

    def test_disable_removes_and_undo_does_not_restore(self):
        machine, repo = self.setup_agent()
        tree = self.worktree(machine, repo)
        machine.sync()
        self.disable(machine)
        machine.sync()
        self.assertFalse(self.agent(tree).exists())
        self.assertEqual(self.run_cli(machine, "undo", "--yes"), 0)
        self.assertFalse(self.agent(tree).exists())
        self.assertIn("not installed on this machine", self.status(machine))


class KiroTests(ItemCase):
    def kiro(self, root):
        return root / ".kiro" / "agents" / "reviewer.json"

    def test_a_json_agent_goes_to_the_main_checkout_and_each_worktree(self):
        machine, repo = self.setup_agent(apps=("claude", "kiro"))
        tree = self.worktree(machine, repo)
        engine, _report = machine.sync()
        self.clean(engine)
        for root in (repo, tree):
            data = json.loads(self.kiro(root).read_text(encoding="utf-8"))
            self.assertEqual(data["name"], "reviewer")
            self.assertIn("Look at the change.", data["prompt"])
            self.assertEqual(git(root, "status", "--porcelain", "-uall"), "")
        self.assertFalse(machine.path(".kiro", "agents", "reviewer.json").exists())

    def test_disable_and_uninstall_remove_the_copies(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        tree = self.worktree(machine, repo)
        machine.sync()
        self.assertIn("linked worktrees with a copy: 1", self.status(machine))
        self.disable(machine)
        machine.sync()
        for root in (repo, tree):
            self.assertFalse(self.kiro(root).exists())
        data = machine.machine_data()
        data["overrides"] = {}
        machine.write_machine(data)
        machine.sync()
        self.assertTrue(self.kiro(tree).is_file())
        self.assertEqual(self.run_cli(machine, "uninstall", "--yes", "--without-sync"), 0)
        self.assertFalse(self.kiro(repo).exists())
        self.assertFalse(self.kiro(tree).exists())

    def test_a_tracked_file_is_left_alone(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        self.kiro(repo).parent.mkdir(parents=True)
        self.kiro(repo).write_text("committed\n", encoding="utf-8")
        git(repo, "add", "-f", ".kiro/agents/reviewer.json")
        git(repo, "commit", "-q", "-m", "Add agent")
        tree = self.worktree(machine, repo)
        engine, _report = machine.sync()
        for root in (repo, tree):
            self.assertEqual(self.kiro(root).read_text(encoding="utf-8"), "committed\n")
        self.assertEqual(self.records(machine), {})
        self.assertEqual(len(engine.alerts.open()), 1)

    def test_an_edited_copy_is_kept_and_not_carried_back(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        machine.sync()
        source = machine.layout.config / SOURCE
        before = source.read_bytes()
        edited = self.kiro(repo).read_text(encoding="utf-8").replace("Look at the change.", "Look twice.")
        self.kiro(repo).write_text(edited, encoding="utf-8")
        engine, _report = machine.sync()
        self.assertEqual(self.kiro(repo).read_text(encoding="utf-8"), edited)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(engine.alerts.open()), 1)

    def test_a_dropped_tool_is_noted_once_however_many_copies_there_are(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        self.change(extra={SOURCE: AGENT.replace("description:", "tools: Read, TodoWrite\ndescription:")})
        self.worktree(machine, repo)
        machine.sync()
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            main(["doctor"])
        self.assertEqual(out.getvalue().count("does not get TodoWrite"), 1)

    def test_apps_decides_whether_kiro_gets_the_project_agent(self):
        machine, repo = self.setup_agent(apps=("claude", "kiro"), manifest=MANIFEST + 'apps = ["claude"]\n')
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertTrue(self.agent(repo).is_file())
        self.assertFalse((repo / ".kiro").exists())
        self.change(MANIFEST + 'apps = ["kiro"]\n')
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertTrue(self.kiro(repo).is_file())
        self.assertFalse(self.agent(repo).exists())

    def test_a_copy_git_stops_ignoring_is_reported_and_uninstall_names_a_copy_left_in_place(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        tree = self.worktree(machine, repo)
        machine.sync()
        (tree / ".gitignore").write_text(".kiro/*\n!.kiro/agents/\n!.kiro/agents/*\n", encoding="utf-8")
        engine, _report = machine.sync()
        alert, = engine.alerts.open()
        self.assertIn(str(self.kiro(tree)), alert["message"])
        self.assertIn("no longer ignores", alert["message"])
        os.rename(tree, self.tmp / "away")
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            self.assertEqual(main(["uninstall", "--yes", "--without-sync"]), 0)
        self.assertIn("  " + str(self.kiro(tree)), out.getvalue().splitlines())
        self.assertNotIn("  " + str(self.kiro(repo)), out.getvalue().splitlines())

    def test_a_project_skill_uses_the_agents_folder(self):
        manifest = ('[[project_skills]]\nname = "checks"\ndir = "skills/checks"\n'
                    'repositories = ["example-owner/sample-app"]\n')
        skill = {"modules/sample-rules/skills/checks/SKILL.md": "---\nname: checks\ndescription: Check\n---\nCheck.\n"}
        self.start(manifest, extra=skill)
        for name, apps in (("a", ("kiro",)), ("b", ("kiro", "codex"))):
            machine = self.machine_with(name, apps=apps)
            repo = resolved_path(self.repo(machine, "sample-app"))
            git(repo, "remote", "add", "origin", "https://github.com/example-owner/sample-app.git")
            engine, _report = machine.sync()
            self.clean(engine)
            self.assertTrue((repo / ".agents" / "skills" / "checks" / "SKILL.md").is_file())
            self.assertFalse((repo / ".kiro").exists())
            self.assertEqual(git(repo, "status", "--porcelain", "-uall"), "")


class HookCase(ItemCase):
    def launcher(self, machine):
        """A kit folder a real Git hook can run, as setup lays it out."""
        shutil.copytree(ROOT / "agent_kit_sync", machine.layout.root / "tool" / "v1" / "agent_kit_sync",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (machine.layout.root / "tool" / "current").write_text("v1", encoding="utf-8")
        shutil.copyfile(ROOT / "agent_kit_sync" / "launcher_template.py", machine.layout.launcher)

    def values(self, repo, key):
        result = gitops.run(repo, "config", "--local", "--get-all", key, check=False)
        return result.stdout.decode("utf-8").splitlines()

    def command(self, repo):
        return self.values(repo, placement.COMMAND_KEY)


class HookSettingTests(HookCase):
    def test_written_updated_and_removed(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        engine, _report = machine.sync()
        self.clean(engine)
        command, = self.command(repo)
        self.assertIn("place-project-items", command)
        self.assertNotIn("\\", command)
        self.assertEqual(self.values(repo, placement.EVENT_KEY), ["post-checkout"])
        data = machine.machine_data()
        data["python"] = data["python"] + "-other"
        machine.write_machine(data)
        machine.sync()
        self.assertIn("-other", self.command(repo)[0])
        self.disable(machine)
        machine.sync()
        self.assertEqual((self.command(repo), self.values(repo, placement.EVENT_KEY)), ([], []))
        self.assertNotIn("project_hooks", self.index(machine))

    def test_a_value_it_did_not_write_is_left_alone(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        git(repo, "config", placement.COMMAND_KEY, "echo mine")
        engine, _report = machine.sync()
        self.assertEqual(self.command(repo), ["echo mine"])
        self.assertEqual(self.values(repo, placement.EVENT_KEY), [])
        self.assertIn("project-hook:" + str(repo), self.alerts(engine))
        self.disable(machine)
        machine.sync()
        self.assertEqual(self.command(repo), ["echo mine"])

    def test_uninstall_removes_the_settings(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        machine.sync()
        self.assertEqual(self.run_cli(machine, "uninstall", "--yes", "--without-sync"), 0)
        self.assertEqual((self.command(repo), self.values(repo, placement.EVENT_KEY)), ([], []))

    def test_without_a_launcher_nothing_is_registered(self):
        machine, repo = self.setup_agent()
        machine.sync()
        self.assertEqual(self.command(repo), [])


class PlaceCommandTests(HookCase):
    def place(self, machine, folder, *args):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out), mock.patch.object(placement.os, "getcwd", return_value=str(folder)):
            code = main(["place-project-items", *args])
        self.assertEqual(out.getvalue(), "")
        return code

    def prepared(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        machine.sync()
        git(repo, "config", "--unset-all", placement.EVENT_KEY)   # So that creating a worktree places nothing by itself.
        return machine, repo, self.worktree(machine, repo)

    def test_places_a_kiro_agent(self):
        machine, repo = self.setup_agent(apps=("kiro",))
        self.launcher(machine)
        machine.sync()
        git(repo, "config", "--unset-all", placement.EVENT_KEY)
        tree = self.worktree(machine, repo)
        rel = Path(".kiro", "agents", "reviewer.json")
        self.assertFalse((tree / rel).exists())
        self.assertEqual(self.place(machine, tree, ZEROS, "abc", "1"), 0)
        self.assertEqual((tree / rel).read_bytes(), (repo / rel).read_bytes())
        self.assertEqual(git(tree, "status", "--porcelain", "-uall"), "")

    def test_places_installed_bytes_without_touching_either_index(self):
        machine, repo, tree = self.prepared()
        before = (machine.layout.state / "index.json").read_bytes()
        self.assertEqual(self.place(machine, tree, ZEROS, "abc", "1"), 0)
        self.assertEqual(self.agent(tree).read_bytes(), self.agent(repo).read_bytes())
        self.assertEqual((machine.layout.state / "index.json").read_bytes(), before)
        self.assertEqual(git(tree, "status", "--porcelain", "-uall"), "")

    def test_a_placed_file_follows_a_later_change_and_retirement(self):
        machine, repo, tree = self.prepared()
        self.place(machine, tree, ZEROS, "abc", "1")
        self.change(extra={SOURCE: AGENT + "More.\n"})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertIn("More.", self.agent(tree).read_text(encoding="utf-8"))
        self.assertEqual(list((machine.layout.state / "placed").iterdir()), [])

    def test_does_nothing_on_an_ordinary_checkout_and_never_overwrites(self):
        machine, _repo, tree = self.prepared()
        self.assertEqual(self.place(machine, tree, "1" * 40, "abc", "1"), 0)
        self.assertEqual(self.place(machine, tree), 0)
        self.assertFalse(self.agent(tree).exists())
        self.agent(tree).parent.mkdir(parents=True)
        self.agent(tree).write_text("mine\n", encoding="utf-8")
        self.assertEqual(self.place(machine, tree, "0" * 64, "abc", "1"), 0)
        self.assertEqual(self.agent(tree).read_text(encoding="utf-8"), "mine\n")

    def test_leaves_a_tracked_destination_alone(self):
        machine, repo, tree = self.prepared()
        self.agent(tree).parent.mkdir(parents=True)
        self.agent(tree).write_text("committed\n", encoding="utf-8")
        git(tree, "add", "-f", ".claude/agents/reviewer.md")
        self.agent(tree).unlink()
        self.assertEqual(self.place(machine, tree, ZEROS, "abc", "1"), 0)
        self.assertFalse(self.agent(tree).exists())

    def test_exits_zero_on_every_failure(self):
        machine, _repo, tree = self.prepared()
        self.assertEqual(self.place(machine, machine.home, ZEROS, "abc", "1"), 0)
        for error in (OSError("no"), RuntimeError("no"), SystemExit(2), KeyboardInterrupt()):
            with mock.patch.object(placement, "Index", side_effect=error):
                self.assertEqual(self.place(machine, tree, ZEROS, "abc", "1"), 0)
        (machine.layout.state / "index.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.place(machine, tree, ZEROS, "abc", "1"), 0)
        self.assertFalse(self.agent(tree).exists())
        self.assertIn("stopped", (machine.layout.logs / "place-project-items.log").read_text(encoding="utf-8"))


class RealWorktreeTests(HookCase):
    def setUp(self):
        super().setUp()
        if not ENOUGH_GIT:
            self.skipTest("Git older than 2.54 ignores hooks defined in configuration")

    def add_hooks_path(self, repo):
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        (hooks / "post-checkout").write_text("#!/bin/sh\necho ran > \"$(git rev-parse --git-dir)/core-hook-ran\"\n", encoding="utf-8", newline="\n")
        (hooks / "post-checkout").chmod(0o755)
        git(repo, "config", "core.hooksPath", hooks.as_posix())

    def test_worktree_add_places_the_agent_beside_a_hooks_path_hook(self):
        machine, repo = self.setup_agent(name="machine with space")
        self.launcher(machine)
        self.add_hooks_path(repo)
        machine.sync()
        tree = self.worktree(machine, repo)
        self.assertEqual(self.agent(tree).read_bytes(), self.agent(repo).read_bytes())
        self.assertTrue((repo / ".git" / "worktrees" / "feature" / "core-hook-ran").is_file())
        self.assertEqual(git(tree, "status", "--porcelain", "-uall"), "")
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertIn(str(self.agent(tree)), self.records(machine))

    def test_worktree_add_succeeds_when_the_command_cannot_run(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        machine.sync()
        shutil.rmtree(machine.layout.root / "tool")
        self.assertEqual(self.add_quietly(machine, repo, "feature"), b"")
        data = machine.machine_data()
        data["python"] = str(self.tmp / "no-such-python")
        machine.write_machine(data)
        machine.sync()
        self.assertEqual(self.add_quietly(machine, repo, "second"), b"")
        machine.layout.launcher.unlink()
        self.assertEqual(self.add_quietly(machine, repo, "third"), b"")

    def add_quietly(self, machine, repo, name):
        """Add a worktree and return what Git printed to standard error."""
        path = machine.path("trees", name)
        path.parent.mkdir(exist_ok=True)
        with machine.env():
            result = gitops.run(repo, "worktree", "add", "-q", "-b", name, str(path))
        self.assertFalse(self.agent(path).exists())
        return result.stderr
