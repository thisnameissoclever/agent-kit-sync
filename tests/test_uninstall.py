"""Uninstall removes nothing when its last sync did not carry this machine's edits to the config repo.

`--without-sync` removes agent-kit-sync anyway, as from an installation too broken to sync, and says
that unsynced edits were not carried back.
"""

from unittest import mock

from support import git
from test_git_read_failures import during, failing_command
from test_module_fields import ALL_APPLY, NOTES, PLAIN
from test_own_edits import APPS, OwnEditCase

from agent_kit_sync import commands
from agent_kit_sync.engine import Engine
from agent_kit_sync.state import Held, LockBusy

SOURCE = "modules/work/skills/notes/SKILL.md"


class UninstallCase(OwnEditCase):
    def installed(self, policy=ALL_APPLY):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=policy)
        code, out = self.cli(a, "sync")
        self.assertEqual(code, 0, out)
        self.copy = a.path(".claude", "skills", "notes", "SKILL.md")
        self.instructions = a.path(".claude", "CLAUDE.md")
        return a

    def on_disk(self, machine):
        """Every file under the machine's home outside the kit folder, and the kit's index of copies."""
        files = {p.relative_to(machine.home).as_posix(): p.read_bytes() for p in machine.home.rglob("*")
                 if p.is_file() and ".agent-kit-sync" not in p.relative_to(machine.home).parts}
        self.assertIn(".claude/skills/notes/SKILL.md", files)
        return files

    def go_offline(self):
        self.remote.rename(self.tmp / "away.git")

    def assert_stopped(self, machine, *shown):
        before = self.on_disk(machine)
        code, out = self.cli(machine, "uninstall", "--yes")
        self.assertNotEqual(code, 0, out)
        for part in ("Nothing was removed", "--without-sync", *shown):
            self.assertIn(part, out)
        self.assertNotIn("Removed agent-kit-sync", out)
        after = self.on_disk(machine)
        for name in before:
            self.assertIn(name, after)
        return out, before, after

    def without_sync(self, machine):
        code, out = self.cli(machine, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 0, out)
        for part in ("Removed agent-kit-sync", "not carried back"):
            self.assertIn(part, out)
        return out


class FailedSyncTests(UninstallCase):
    def test_offline_stops_and_the_edit_stays(self):
        a = self.installed()
        self.edit_notes(a)
        self.go_offline()
        out, _before, after = self.assert_stopped(a, "offline", "could not fetch")
        self.assertIn(b"Local notes.", after[".claude/skills/notes/SKILL.md"])
        (self.tmp / "away.git").rename(self.remote)
        code, out = self.cli(a, "uninstall", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("Local notes.", git(self.remote, "show", "main:" + SOURCE))
        self.assertFalse(self.copy.exists())

    def test_a_push_that_fails_stops_although_the_sync_reports_success(self):
        a = self.installed()
        self.edit_notes(a)
        with failing_command(lambda args: args[:1] == ["push"]):
            code, out = self.cli(a, "sync")
            self.assertEqual(code, 0, out)
            self.assert_stopped(a, "not pushed", "could not push", "simulated failure")
        self.assertNotIn("Local notes.", git(self.remote, "show", "main:" + SOURCE))

    def test_a_sync_that_crashes_stops(self):
        a = self.installed()
        self.edit_notes(a)
        with mock.patch.object(Engine, "run", side_effect=RuntimeError("the sync broke")):
            self.assert_stopped(a, "the sync broke")

    def test_a_sync_that_could_not_start_stops(self):
        a = self.installed()
        self.edit_notes(a)
        with mock.patch("agent_kit_sync.state.run_lock", side_effect=LockBusy("lock")):
            self.assert_stopped(a, "Another agent-kit-sync run is in progress")

    def test_a_config_repo_that_cannot_be_loaded_stops(self):
        a = self.installed()
        a.write(a.layout.config / "kit.toml", "this is not toml [\n")
        self.go_offline()
        self.assert_stopped(a, "kit.toml")

    def test_a_push_that_cannot_be_confirmed_stops(self):
        a = self.installed()
        self.edit_notes(a)
        with failing_command(lambda args: args[:1] == ["push"]):
            self.cli(a, "sync")  # The edit is now committed and not pushed.
            with during(commands, "_not_pushed", lambda args: args[:1] == ["merge-base"]):
                self.assert_stopped(a, "could not tell whether", "simulated failure")


class WithoutSyncTests(UninstallCase):
    def test_it_asks_for_yes_too(self):
        a = self.installed()
        before = self.on_disk(a)
        code, out = self.cli(a, "uninstall", "--without-sync")
        self.assertEqual(code, 0)
        self.assertIn("--yes --without-sync", out)
        self.assertIn("not carried back", out)
        self.assertEqual(self.on_disk(a), before)

    def test_it_removes_offline_and_leaves_edited_copies(self):
        a = self.installed()
        self.edit_notes(a)
        text = self.instructions.read_text(encoding="utf-8")
        a.write(self.instructions, text.replace("Write plainly.", "Write very plainly."))
        remote = git(self.remote, "rev-parse", "main")
        self.go_offline()
        out = self.without_sync(a)
        self.assertIn(str(a.layout.root), out)
        self.assertIn("Local notes.", self.copy.read_text(encoding="utf-8"))
        self.assertIn("Write very plainly.", self.instructions.read_text(encoding="utf-8"))
        self.assertFalse(a.path(".agents", "skills", "notes", "SKILL.md").exists())  # Unedited, so removed.
        self.assertEqual(git(self.tmp / "away.git", "rev-parse", "main"), remote)

    def test_it_removes_past_held_changes_and_an_unfinished_cherry_pick(self):
        a = self.installed()
        entry = Held(a.layout).add("merge:" + SOURCE, "merge-conflict", "A conflict.", ["discard", "use-this"], {"ours": b"Mine.\n"}, path=SOURCE)
        config = a.layout.config
        (config / ".git" / "CHERRY_PICK_HEAD").write_text(git(config, "rev-parse", "HEAD"), encoding="utf-8")
        self.assertNotEqual(self.cli(a, "uninstall", "--yes")[0], 0)
        head = git(config, "rev-parse", "HEAD")
        self.without_sync(a)
        self.assertFalse(self.copy.exists())
        self.assertEqual(git(config, "rev-parse", "HEAD"), head)
        self.assertTrue((config / ".git" / "CHERRY_PICK_HEAD").exists())
        self.assertEqual(Held(a.layout).blob(entry, "ours"), b"Mine.\n")

    def test_it_removes_when_the_config_repo_cannot_be_read(self):
        a = self.installed()
        a.write(a.layout.config / "kit.toml", "this is not toml [\n")
        with failing_command(lambda args: True):
            self.without_sync(a)
        self.assertFalse(self.copy.exists())

    def test_an_unreadable_machine_file_is_named_and_nothing_is_removed(self):
        a = self.installed()
        before = self.on_disk(a)
        a.layout.machine_file.write_text("not toml [\n", encoding="utf-8")
        code, out = self.cli(a, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 1)
        self.assertIn(str(a.layout.machine_file), out)
        self.assertIn("Nothing was removed", out)
        self.assertEqual(self.on_disk(a), before)

    def test_the_command_help_describes_the_option(self):
        from agent_kit_sync.cli import build_parser
        parser = build_parser()
        subparsers = next(action for action in parser._actions if hasattr(action, "choices") and action.choices and "uninstall" in action.choices)
        text = " ".join(subparsers.choices["uninstall"].format_help().split())
        self.assertIn("--without-sync", text)
        self.assertIn("not carried back", text)
