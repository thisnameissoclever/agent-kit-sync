"""Project items when a sync and Git work at the same time, and when a worktree moves, leaves, or cannot be read."""

import io
import os
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import git
from test_project_items_sync import AGENT, ENOUGH_GIT, MANIFEST, SOURCE, ZEROS, HookCase
from agent_kit_sync import dispatch, gitops, placement, project_skills
from agent_kit_sync import engine as engine_module
from agent_kit_sync.cli import main
from agent_kit_sync.engine import Engine
from agent_kit_sync.fsutil import ChangedUnderneath
from agent_kit_sync.project_scope import resolved_path


def link(target: Path, at: Path) -> None:
    """A folder link: a junction on Windows, which needs no privilege, and a symbolic link elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(at))
    else:
        os.symlink(target, at, target_is_directory=True)


class ReviewCase(HookCase):
    def installed(self, **kwargs):
        machine, repo = self.setup_agent(**kwargs)
        tree = self.worktree(machine, repo)
        engine, _report = machine.sync()
        self.clean(engine)
        return machine, repo, tree

    def project_alerts(self, engine):
        return [a for a in engine.alerts.open() if a["key"].startswith(("project-skill:", "project-hook:"))]

    def before(self, owner, name, action):
        """Patch `owner.name` to run `action` once, just before the real call."""
        real, done = getattr(owner, name), []

        def run(*args, **kwargs):
            if not done:
                done.append(True)
                action()
            return real(*args, **kwargs)
        return mock.patch.object(owner, name, run)


class PlacedDuringASyncTests(ReviewCase):
    def test_a_file_placed_after_the_plan_was_built_is_kept(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        machine.sync()
        git(repo, "config", "--unset-all", placement.EVENT_KEY)
        trees = []

        def add_and_place():
            trees.append(self.worktree(machine, repo))
            with machine.env():
                placement.place(machine.layout, [ZEROS, "abc", "1"], str(trees[0]))

        with self.before(placement, "adopt_placed", add_and_place):
            engine, report = machine.sync()
        self.assertEqual(report.removed, [])   # A later install of the same run would put a removed file back.
        self.assertTrue(self.agent(trees[0]).is_file())
        self.assertIn(str(self.agent(trees[0])), self.records(machine))
        self.clean(engine)


    def test_a_file_placed_between_two_items_listings_is_kept(self):
        self.start(MANIFEST + MANIFEST.replace('name = "reviewer"', 'name = "second"'), extra={SOURCE: AGENT})
        machine = self.machine_with("a", apps=("claude",))
        repo = resolved_path(self.repo(machine, "sample-app"))
        git(repo, "remote", "add", "origin", "https://github.com/example-owner/sample-app.git")
        self.launcher(machine)
        machine.sync()
        git(repo, "config", "--unset-all", placement.EVENT_KEY)
        trees, listings = [], []
        real = project_skills.linked_worktrees

        def listing(main):
            listings.append(main)
            if len(listings) == 2:   # The first item has its list; the second is about to make its own.
                trees.append(self.worktree(machine, repo))
                with machine.env():
                    placement.place(machine.layout, [ZEROS, "abc", "1"], str(trees[0]))
            return real(main)

        with mock.patch.object(project_skills, "linked_worktrees", listing):
            engine, report = machine.sync()
        self.assertEqual(report.removed, [])
        self.assertTrue(self.agent(trees[0]).is_file())
        self.clean(engine)


class InterruptedWriteTests(ReviewCase):
    def test_the_alert_recovery_raises_stays_open(self):
        machine, repo = self.setup_agent()
        machine.sync()
        key, entry = next((k, e) for k, e in self.index(machine)["copies"].items() if e.get("project_root"))
        with machine.env():
            engine = Engine(machine.layout)
            engine.index.drop_copy(key)
            engine.index.save()
            engine.journal.begin([{"path": entry["path"], "hash": entry["hash"], "copy_key": key, "index": entry, "rendered": True}])
        engine, _report = machine.sync()
        self.assertIn("project-skill:" + key, self.alerts(engine))


class LinkedProjectsFolderTests(ReviewCase):
    def test_worktree_copies_stay_when_the_projects_folder_becomes_a_link(self):
        machine, repo, tree = self.installed()
        projects = machine.path("Projects")
        os.rename(projects, self.tmp / "projects-real")
        link(self.tmp / "projects-real", projects)
        machine.sync()
        self.assertTrue(self.agent(tree).is_file())
        self.assertIn(str(self.agent(tree)), self.records(machine))


class UnignoredTests(ReviewCase):
    def test_a_file_git_will_not_ignore_is_not_asked_about_again(self):
        machine, repo = self.setup_agent()
        (repo / ".gitignore").write_text(".claude/*\n!.claude/agents/\n!.claude/agents/*\n", encoding="utf-8")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-q", "-m", "Share agents")
        trees = [self.worktree(machine, repo, name) for name in ("one", "two")]
        engine, _report = machine.sync()
        self.assertFalse(self.agent(trees[0]).exists())
        self.assertEqual(len(self.project_alerts(engine)), 1)
        with mock.patch.object(gitops, "run", wraps=gitops.run) as run:
            engine, _report = machine.sync()
        self.assertEqual([c.args for c in run.call_args_list if c.args[0] is not None and Path(c.args[0]) in trees], [])
        self.assertEqual(len(self.project_alerts(engine)), 1)
        (trees[0] / ".gitignore").write_text(".claude/*\n", encoding="utf-8")
        machine.sync()
        self.assertTrue(self.agent(trees[0]).is_file())
        self.assertFalse(self.agent(trees[1]).exists())


class LaterUnignoredTests(ReviewCase):
    def test_an_installed_copy_that_git_stops_ignoring_is_reported(self):
        machine, _repo, tree = self.installed()
        (tree / ".gitignore").write_text(".claude/*\n!.claude/agents/\n!.claude/agents/*\n", encoding="utf-8")
        engine, _report = machine.sync()
        alert, = self.project_alerts(engine)
        self.assertIn(str(self.agent(tree)), alert["message"])
        self.assertIn("no longer ignores", alert["message"])
        self.assertTrue(self.agent(tree).is_file())
        with mock.patch.object(gitops, "run", wraps=gitops.run) as run:
            engine, _report = machine.sync()
        self.assertEqual([c.args for c in run.call_args_list if c.args[0] is not None and Path(c.args[0]) == tree], [])
        self.assertEqual(len(self.project_alerts(engine)), 1)
        (tree / ".gitignore").unlink()
        engine, _report = machine.sync()
        self.clean(engine)


class RecoveredWorktreeTests(ReviewCase):
    def test_the_recovery_alert_closes_once_the_run_records_the_copy(self):
        machine, _repo, tree = self.installed()
        key, entry = next((k, e) for k, e in self.index(machine)["copies"].items() if e.get("path") == str(self.agent(tree)))
        with machine.env():
            engine = Engine(machine.layout)
            engine.index.drop_copy(key)
            engine.index.save()
            engine.journal.begin([{"path": entry["path"], "hash": entry["hash"], "copy_key": key, "index": entry, "rendered": True}])
        engine, _report = machine.sync()
        self.assertIn(str(self.agent(tree)), self.records(machine))
        self.clean(engine)


class LinkedMainTests(ReviewCase):
    def linked_main(self):
        machine, repo, tree = self.installed()
        projects = machine.path("Projects")
        os.rename(projects, self.tmp / "projects-real")
        link(self.tmp / "projects-real", projects)
        return machine, repo, tree

    def test_the_alert_counts_the_worktree_copies_it_keeps(self):
        machine, _repo, _tree = self.linked_main()
        engine, _report = machine.sync()
        alert, = self.project_alerts(engine)
        self.assertIn(": 2.", alert["message"])   # The main checkout and the worktree.

    def test_uninstall_names_the_files_it_left(self):
        machine, _repo, tree = self.linked_main()
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            self.assertEqual(main(["uninstall", "--yes", "--without-sync"]), 0)
        self.assertTrue(self.agent(tree).is_file())
        self.assertIn(str(self.agent(tree)), out.getvalue())


    def test_a_missing_copy_under_a_linked_main_checkout_starts_no_further_sync(self):
        machine, _repo, tree = self.linked_main()
        self.agent(tree).unlink()
        machine.sync()
        machine.sync()
        self.assertFalse(dispatch.copies_changed(self.index(machine)))


    def test_a_missing_copy_of_a_linked_main_checkout_itself_starts_no_further_sync(self):
        machine, repo, _tree = self.linked_main()
        self.agent(repo).unlink()
        machine.sync()
        machine.sync()
        self.assertIn(str(self.agent(repo)), self.records(machine))
        self.assertFalse(dispatch.copies_changed(self.index(machine)))


class UninstallListTests(ReviewCase):
    def uninstall(self, machine):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            self.assertEqual(main(["uninstall", "--yes", "--without-sync"]), 0)
        return out.getvalue().splitlines()

    def test_a_file_in_an_away_worktree_is_named(self):
        machine, _repo, tree = self.installed()
        os.rename(tree, self.tmp / "away")
        lines = self.uninstall(machine)
        self.assertIn("  " + str(self.agent(tree)), lines)

    def test_a_file_that_could_not_be_removed_is_named(self):
        machine, _repo, tree = self.installed()
        real = engine_module.remove_file

        def busy(path, **kwargs):
            if Path(path) == self.agent(tree):
                raise ChangedUnderneath(str(path))
            return real(path, **kwargs)

        with mock.patch.object(engine_module, "remove_file", busy):
            lines = self.uninstall(machine)
        self.assertIn("  " + str(self.agent(tree)), lines)

    def test_a_placed_file_not_yet_on_record_is_named(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        machine.sync()
        git(repo, "config", "--unset-all", placement.EVENT_KEY)
        tree = self.worktree(machine, repo)
        with machine.env():
            placement.place(machine.layout, [ZEROS, "abc", "1"], str(tree))
        with mock.patch.object(project_skills, "tracked_paths", side_effect=OSError("no answer")):
            lines = self.uninstall(machine)
        self.assertIn("  " + str(self.agent(tree)), lines)


class UnansweredIgnoreTests(ReviewCase):
    def test_a_check_git_cannot_answer_is_not_reported_as_exposed(self):
        machine, _repo, tree = self.installed()
        (tree / ".gitignore").write_text("*.log\n", encoding="utf-8")
        real = gitops.run

        def fail(root, *args, **kwargs):
            if args and args[0] == "check-ignore":
                raise gitops.GitError(args, -1, "timed out")
            return real(root, *args, **kwargs)

        with mock.patch.object(gitops, "run", fail):
            engine, _report = machine.sync()
        alert, = self.project_alerts(engine)
        self.assertNotIn("no longer ignores", alert["message"])
        self.assertIn("could not check", alert["message"])
        self.assertIn(f'git -C "{tree}" check-ignore -v --no-index "{self.agent(tree)}"', alert["message"])
        engine, _report = machine.sync()
        self.clean(engine)


class AwayWorktreeTests(ReviewCase):
    def test_a_worktree_git_still_lists_keeps_its_records(self):
        machine, _repo, tree = self.installed()
        away = self.tmp / "away"
        os.rename(tree, away)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertIn(str(self.agent(tree)), self.records(machine))
        self.disable(machine)
        machine.sync()
        self.assertIn(str(self.agent(tree)), self.records(machine))
        os.rename(away, tree)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertFalse(self.agent(tree).exists())
        self.assertEqual(self.records(machine), {})

    def test_an_unreadable_worktree_list_removes_nothing(self):
        machine, _repo, tree = self.installed()
        real = os.listdir

        def refuse(path="."):
            if Path(path).name == "worktrees":
                raise PermissionError(13, "denied")
            return real(path)

        with mock.patch.object(os, "listdir", refuse):
            engine, _report = machine.sync()
        self.assertTrue(self.agent(tree).is_file())
        self.assertIn(str(self.agent(tree)), self.records(machine))
        self.clean(engine)

    def test_empty_folders_left_by_a_removed_worktree_are_forgotten_quietly(self):
        machine, repo, tree = self.installed()
        git(repo, "worktree", "remove", "--force", str(tree))
        self.agent(tree).parent.mkdir(parents=True)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(list(self.records(machine)), [str(self.agent(repo))])


class CommittedMeanwhileTests(ReviewCase):
    def commit_during(self, change):
        machine, _repo, tree = self.installed()
        before = self.agent(tree).read_bytes()
        change(machine)
        with self.before_journal(tree):
            machine.sync()
        self.assertEqual(self.agent(tree).read_bytes(), before)

    def before_journal(self, tree):
        from agent_kit_sync.state import Journal
        real, done = Journal.begin, []

        def begin(journal, entries):
            if entries and not done:
                done.append(True)
                git(tree, "add", "-f", ".claude/agents/reviewer.md")
                git(tree, "commit", "-q", "-m", "Keep the agent")
            return real(journal, entries)
        return mock.patch.object(Journal, "begin", begin)

    def test_a_file_committed_before_a_write_is_not_overwritten(self):
        self.commit_during(lambda machine: self.change(extra={SOURCE: AGENT + "More.\n"}))

    def test_a_file_committed_before_a_removal_is_not_removed(self):
        self.commit_during(self.disable)


class TemporaryFailureTests(ReviewCase):
    def test_a_failed_check_ignore_is_tried_again(self):
        machine, repo = self.setup_agent()
        real = gitops.run

        def fail(root, *args, **kwargs):
            if args and args[0] == "check-ignore":
                raise gitops.GitError(args, -1, "timed out")
            return real(root, *args, **kwargs)

        with mock.patch.object(gitops, "run", fail):
            engine, _report = machine.sync()
        self.assertFalse(self.agent(repo).exists())
        self.assertEqual(len(self.project_alerts(engine)), 1)
        engine, _report = machine.sync()
        self.assertTrue(self.agent(repo).is_file())
        self.clean(engine)


class AlertTests(ReviewCase):
    def test_one_alert_for_an_item_and_repository(self):
        machine, repo = self.setup_agent()
        trees = [self.worktree(machine, repo, name) for name in ("one", "two", "three")]
        for tree in trees:
            self.agent(tree).parent.mkdir(parents=True)
            self.agent(tree).write_text("mine\n", encoding="utf-8")
        engine, _report = machine.sync()
        alert, = self.project_alerts(engine)
        self.assertIn(": 3.", alert["message"])
        self.assertTrue(any(str(self.agent(tree)) in alert["message"] for tree in trees))
        self.disable(machine)
        engine, _report = machine.sync()
        self.clean(engine)

    def test_the_hook_alert_closes_when_the_repository_has_no_items(self):
        machine, repo = self.setup_agent()
        self.launcher(machine)
        git(repo, "config", placement.COMMAND_KEY, "echo mine")
        engine, _report = machine.sync()
        self.assertEqual(len(self.project_alerts(engine)), 1)
        self.disable(machine)
        engine, _report = machine.sync()
        self.clean(engine)


class LinkedFolderTests(ReviewCase):
    def test_a_worktree_reached_through_a_link_gets_the_items(self):
        machine, repo = self.setup_agent()
        real = self.tmp / "real-trees"
        real.mkdir()
        with machine.env():
            git(repo, "worktree", "add", "-q", "-b", "feature", str(real / "feature"))
        link(real, self.tmp / "trees-link")
        (repo / ".git" / "worktrees" / "feature" / "gitdir").write_text((self.tmp / "trees-link" / "feature" / ".git").as_posix() + "\n", encoding="utf-8")
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertTrue(self.agent(resolved_path(real / "feature")).is_file())

    def moved(self, change):
        machine, _repo, tree = self.installed()
        parent, moved = tree.parent, tree.parent.parent / "moved-trees"
        os.rename(parent, moved)
        link(moved, parent)
        change()
        engine, _report = machine.sync()
        self.clean(engine)
        new = self.agent(resolved_path(moved / "feature"))
        self.assertTrue(new.is_file())
        self.assertIn(str(new), self.records(machine))
        self.assertNotIn(str(self.agent(tree)), self.records(machine))
        return new

    def test_a_parent_folder_that_becomes_a_link_keeps_the_file(self):
        self.moved(lambda: None)

    def test_and_the_file_still_follows_the_source(self):
        new = self.moved(lambda: self.change(extra={SOURCE: AGENT + "More.\n"}))
        self.assertIn("More.", new.read_text(encoding="utf-8"))


class HookShellTests(ReviewCase):
    def setUp(self):
        super().setUp()
        if not ENOUGH_GIT:
            self.skipTest("Git older than 2.54 ignores hooks defined in configuration")

    def test_an_ordinary_checkout_starts_no_python(self):
        machine, repo = self.setup_agent(name="machine with space")
        self.launcher(machine)
        fake, ran = self.tmp / "fake python", self.tmp / "ran"
        fake.write_text(f"#!/bin/sh\necho ran >> '{ran.as_posix()}'\n", encoding="utf-8", newline="\n")
        fake.chmod(0o755)
        data = machine.machine_data()
        real = data["python"]
        data["python"] = str(fake)
        machine.write_machine(data)
        machine.sync()
        with machine.env():
            git(repo, "checkout", "-q", "-b", "other")
        self.assertFalse(ran.exists())
        self.worktree(machine, repo)
        self.assertTrue(ran.exists(), real)
