"""A Git operation left unfinished in the config repo checkout stays with whoever is resolving it.

While the checkout has a conflicted file, or a merge, cherry-pick, revert, rebase, or `git am` that is
neither finished nor canceled, whether it stopped on a conflict or not, or while it has a detached
HEAD, a sync commits, merges, installs, and pushes nothing, and its alert names the state and the
commands that end it. Committing
such a state would push files with conflict markers to every machine. Each case here runs the real
Git operation that leaves the state, and then the real command the alert gives to cancel it.
"""

import os
from unittest import mock

from support import IDENTITY, git
from test_git_read_failures import alert_keys, failing_command
from test_module_fields import ALL_APPLY, NOTES, PLAIN
from test_own_edits import APPS, OwnEditCase

from agent_kit_sync import gitops
from agent_kit_sync.engine import Engine
from agent_kit_sync.state import Held, RunRecord

FILE = "modules/work/sections/plain.md"
MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "SQUASH_MSG", "sequencer", "rebase-merge", "rebase-apply")


class UnfinishedCase(OwnEditCase):
    def checkout(self):
        """A machine whose config repo checkout has a commit of its own and a side branch that conflicts with it."""
        self.start(APPS, PLAIN, NOTES)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.config = a.layout.config
        self.git("checkout", "-q", "-b", "side")
        self.commit({"modules/work/clean.md": "Clean.\n"}, "side clean")
        self.commit({FILE: "Side.\n"}, "side conflict")
        self.commit({"modules/work/last.md": "Last.\n"}, "side last")
        self.git("checkout", "-q", "main")
        self.commit({FILE: "Main.\n"}, "main")
        return a

    def git(self, *args, fails=False):
        env = dict(gitops.identity_env(IDENTITY), GIT_EDITOR="true", GIT_SEQUENCE_EDITOR="true")
        result = gitops.run(self.config, *args, check=False, env=env)
        self.assertEqual(result.returncode != 0, fails, f"git {' '.join(args)}: {gitops.messages(result)}")
        return result.stdout.decode()

    def write(self, rel, text):
        path = self.config / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, files, message):
        for rel, text in files.items():
            self.write(rel, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def snapshot(self):
        """Everything a run could change in the checkout, and the config repo it pushes to."""
        folder = self.config / ".git"
        state = {}
        for name in MARKERS:
            path = folder / name
            found = [path] if path.is_file() else sorted(path.rglob("*")) if path.is_dir() else []
            state.update({p.relative_to(folder).as_posix(): p.read_bytes() for p in found if p.is_file()})
        files = {p.relative_to(self.config).as_posix(): p.read_bytes() for p in self.config.rglob("*")
                 if p.is_file() and ".git" not in p.relative_to(self.config).parts}
        return ((folder / "HEAD").read_bytes(), git(self.config, "rev-parse", "HEAD"), git(self.config, "ls-files", "-s"),
                git(self.config, "for-each-ref"), state, files, git(self.remote, "rev-parse", "main"))

    def message(self, engine):
        return next(alert["message"] for alert in engine.alerts.open() if alert["key"] == "unfinished-merge")

    def assert_left_alone(self, a, named, commands):
        """Two syncs, with an edit waiting in an installed copy, change nothing and say how to end the state."""
        self.edit_notes(a)  # An item no Git operation here touches.
        copy = a.path(".claude", "skills", "notes", "SKILL.md")
        edited, before = copy.read_bytes(), self.snapshot()
        for _sync in range(2):
            engine, report = a.sync()
            message = self.message(engine)
            for part in (named, str(self.config), *commands, "only if"):
                self.assertIn(part, message)
            self.assertIn(message, report.errors)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(copy.read_bytes(), edited)
            self.assertFalse(report.pushed)
            self.assertEqual((report.edits, report.installed, report.removed), ([], [], []))

    def assert_syncs_again(self, a):
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("unfinished-merge", alert_keys(engine))
        self.assertNotIn("<<<<<<<", git(self.remote, "show", "main:" + FILE))
        self.assertIn("Local notes.", git(self.remote, "show", "main:modules/work/skills/notes/SKILL.md"))

    def ends(self, a, named, commands, *cancel):
        """The state is left alone, and after the cancel command the next sync carries on."""
        self.assert_left_alone(a, named, commands)
        self.git(*cancel)
        self.assert_syncs_again(a)


class CherryPickTests(UnfinishedCase):
    COMMANDS = ("git cherry-pick --continue", "git cherry-pick --skip", "git cherry-pick --abort")

    def test_a_cherry_pick_stopped_on_a_conflict_is_not_committed_or_pushed(self):
        a = self.checkout()
        self.git("cherry-pick", "side~1", fails=True)
        self.assertIn("<<<<<<<", (self.config / FILE).read_text(encoding="utf-8"))
        self.ends(a, "A cherry-pick", self.COMMANDS, "cherry-pick", "--abort")

    def test_a_resolved_cherry_pick_not_yet_continued_waits(self):
        a = self.checkout()
        self.git("cherry-pick", "side~1", fails=True)
        self.write(FILE, "Main.\n")
        self.git("add", FILE)
        self.write(FILE, "Resolved.\n")
        self.ends(a, "A cherry-pick", self.COMMANDS, "cherry-pick", "--abort")

    def test_a_cherry_pick_stopped_on_an_empty_commit_waits(self):
        a = self.checkout()
        self.git("cherry-pick", "side~2")
        self.git("cherry-pick", "side~2", fails=True)  # Nothing left to apply: it stops without a conflict.
        self.assertEqual(gitops.unmerged(self.config), {})
        self.ends(a, "A cherry-pick", self.COMMANDS, "cherry-pick", "--skip")

    def test_a_series_committed_by_hand_part_way_waits_for_the_rest(self):
        a = self.checkout()
        self.git("cherry-pick", "side~2", "side~1", "side", fails=True)
        self.write(FILE, "Resolved.\n")
        self.git("add", FILE)
        self.git("commit", "-q", "-m", "by hand")
        self.assertFalse((self.config / ".git" / "CHERRY_PICK_HEAD").exists())
        self.assert_left_alone(a, "A cherry-pick", self.COMMANDS)
        self.git("cherry-pick", "--continue")
        self.assert_syncs_again(a)


class RevertTests(UnfinishedCase):
    COMMANDS = ("git revert --continue", "git revert --skip", "git revert --abort")

    def test_a_revert_stopped_on_a_conflict_waits(self):
        a = self.checkout()
        self.commit({FILE: "Later.\n"}, "later")
        self.git("revert", "--no-edit", "HEAD~1", fails=True)
        self.ends(a, "A revert", self.COMMANDS, "revert", "--abort")

    def test_a_revert_that_was_not_committed_waits(self):
        a = self.checkout()
        self.git("revert", "--no-commit", "HEAD")  # Stops without a conflict.
        self.assertEqual(gitops.unmerged(self.config), {})
        self.ends(a, "A revert", self.COMMANDS, "revert", "--abort")

    def test_a_series_committed_by_hand_part_way_waits_for_the_rest(self):
        a = self.checkout()
        self.commit({FILE: "Later.\n"}, "later")
        self.git("revert", "--no-edit", "HEAD~1", "HEAD", fails=True)
        self.write(FILE, "Main.\n")
        self.git("add", FILE)
        self.git("commit", "-q", "-m", "by hand")
        self.assertFalse((self.config / ".git" / "REVERT_HEAD").exists())
        self.assert_left_alone(a, "A revert", self.COMMANDS)
        self.git("revert", "--continue", fails=True)  # The next revert leaves nothing to commit.
        self.git("revert", "--skip")
        self.assert_syncs_again(a)


class RebaseTests(UnfinishedCase):
    COMMANDS = ("git rebase --continue", "git rebase --skip", "git rebase --abort")

    def test_a_rebase_stopped_on_a_conflict_waits(self):
        a = self.checkout()
        self.git("rebase", "side", fails=True)
        self.ends(a, "A rebase", self.COMMANDS, "rebase", "--abort")

    def test_a_rebase_with_the_apply_backend_waits(self):
        a = self.checkout()
        self.git("rebase", "--apply", "side", fails=True)
        self.assertTrue((self.config / ".git" / "rebase-apply").is_dir())
        self.ends(a, "A rebase", self.COMMANDS, "rebase", "--abort")

    def test_a_rebase_stopped_without_a_conflict_waits(self):
        a = self.checkout()
        self.git("rebase", "--exec", "false", "HEAD~1", fails=True)
        self.assertEqual(gitops.unmerged(self.config), {})
        self.ends(a, "A rebase", self.COMMANDS, "rebase", "--abort")

    def test_a_rebase_stopped_on_an_empty_commit_is_named_a_rebase(self):
        """Git also leaves CHERRY_PICK_HEAD here, and `git cherry-pick --abort` would not end the rebase."""
        a = self.checkout()
        self.git("checkout", "-q", "-b", "same", "HEAD~1")
        self.commit({FILE: "Main.\n"}, "the same change")
        self.git("checkout", "-q", "main")
        self.git("rebase", "--reapply-cherry-picks", "--empty=stop", "same", fails=True)
        self.assertTrue((self.config / ".git" / "CHERRY_PICK_HEAD").exists())
        self.ends(a, "A rebase", self.COMMANDS, "rebase", "--abort")


    def test_a_rebase_of_merges_stopped_on_a_merge_conflict_is_a_rebase_not_a_merge(self):
        """Git leaves MERGE_HEAD too, but `git merge --abort` does not end the rebase."""
        a = self.checkout()
        self.git("checkout", "-q", "-b", "moved", "HEAD~1")
        self.commit({"modules/work/moved.md": "Moved.\n"}, "moved")
        self.git("checkout", "-q", "-b", "other", "HEAD~1")
        self.commit({FILE: "Other.\n"}, "other")
        self.git("checkout", "-q", "-b", "topic", "moved~1")
        self.commit({FILE: "Topic.\n"}, "topic")
        self.git("merge", "--no-edit", "other", fails=True)
        self.write(FILE, "Resolved.\n")
        self.git("add", FILE)
        self.git("commit", "-q", "--no-edit")
        self.git("rebase", "--rebase-merges", "moved", fails=True)  # The merge conflicts again on the new base.
        folder = self.config / ".git"
        self.assertTrue((folder / "MERGE_HEAD").exists() and (folder / "rebase-merge").is_dir())
        self.assertEqual(gitops.unfinished(self.config), "rebase")
        self.assert_left_alone(a, "A rebase", self.COMMANDS)
        self.assertNotIn("git merge --abort", self.message(a.sync()[0]))
        self.git("rebase", "--abort")
        self.assertFalse((folder / "MERGE_HEAD").exists() or (folder / "rebase-merge").exists())
        self.git("checkout", "-q", "main")
        self.assert_syncs_again(a)


class MailTests(UnfinishedCase):
    COMMANDS = ("git am --continue", "git am --skip", "git am --abort")

    def patches(self, count):
        folder = self.tmp / "patches"
        self.git("format-patch", "-q", f"-{count}", "side~1", "-o", str(folder))
        return [str(path) for path in sorted(folder.glob("*.patch"))]

    def test_a_patch_that_does_not_apply_waits_although_nothing_is_conflicted(self):
        a = self.checkout()
        self.git("am", *self.patches(1), fails=True)
        self.assertEqual(gitops.unmerged(self.config), {})
        self.ends(a, "A git am", self.COMMANDS, "am", "--abort")

    def test_a_patch_stopped_on_a_conflict_waits(self):
        a = self.checkout()
        self.git("am", "-3", "--keep-cr", *self.patches(1), fails=True)  # The seed files hold CRLF on Windows.
        self.assertIn(FILE, gitops.unmerged(self.config))
        self.ends(a, "A git am", self.COMMANDS, "am", "--abort")


class ConflictWithoutOperationTests(UnfinishedCase):
    """Conflicts Git records no operation for, so no command cancels them."""

    PARTS = ("git add", "git reset --merge", "No Git command cancels", "git stash list")

    def resolved(self, a):
        self.assert_left_alone(a, "has conflicted files", self.PARTS)
        self.write(FILE, "Resolved.\n")
        self.git("add", FILE)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("unfinished-merge", alert_keys(engine))

    def stash_conflict(self):
        a = self.checkout()
        self.write(FILE, "Stashed.\n")
        self.git("stash", "-q")
        self.commit({FILE: "Moved on.\n"}, "moved on")
        self.git("stash", "pop", fails=True)
        return a

    def test_a_conflicted_stash_pop_waits_and_the_advice_given_for_it_is_true(self):
        a = self.stash_conflict()
        self.git("merge", "--abort", fails=True)
        self.assert_left_alone(a, "has conflicted files", self.PARTS)
        self.git("reset", "-q", "--merge")
        self.assertEqual(len(self.git("stash", "list").splitlines()), 1)  # The stashed change is still there.
        self.assert_syncs_again(a)

    def test_a_conflicted_stash_pop_resolved_by_hand_syncs_again(self):
        self.resolved(self.stash_conflict())

    def test_a_conflicted_squash_merge_waits(self):
        a = self.checkout()
        self.git("merge", "--squash", "side", fails=True)
        self.resolved(a)

    def test_a_cherry_pick_without_commit_that_conflicts_waits(self):
        a = self.checkout()
        self.git("cherry-pick", "--no-commit", "side~1", fails=True)
        self.assertFalse((self.config / ".git" / "CHERRY_PICK_HEAD").exists())
        self.resolved(a)

    def test_conflicts_left_by_a_rebase_that_was_quit_wait(self):
        a = self.checkout()
        self.git("rebase", "side", fails=True)
        self.git("rebase", "--quit")
        self.assert_left_alone(a, "has conflicted files", self.PARTS)
        self.write(FILE, "Resolved.\n")
        self.git("add", FILE)
        self.assertEqual(gitops.unfinished(self.config), "detached")  # Quitting leaves HEAD where the rebase was.


class DetachedHeadTests(UnfinishedCase):
    """With no branch checked out, a sync would commit onto no branch and push HEAD to the main branch."""

    def test_commits_made_with_a_detached_head_wait_and_the_advice_keeps_them(self):
        a = self.checkout()
        self.git("checkout", "-q", "--detach")
        self.commit({"modules/work/detached.md": "Made while detached.\n"}, "made while detached")
        commands = ("git branch kept-commits", "git checkout main", "git merge kept-commits")
        self.assert_left_alone(a, "detached HEAD", commands)
        self.git("branch", "kept-commits")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "kept-commits")
        self.assert_syncs_again(a)
        self.assertEqual(git(self.remote, "show", "main:modules/work/detached.md").strip(), "Made while detached.")

    def test_a_head_detached_at_a_commit_on_a_branch_waits_until_a_switch(self):
        a = self.checkout()
        self.git("checkout", "-q", "HEAD~1")
        self.assert_left_alone(a, "detached HEAD", ("git checkout main", "loses no commit"))
        self.git("checkout", "-q", "main")
        self.assert_syncs_again(a)

    def bisecting(self):
        a = self.checkout()
        for number in range(3):
            self.commit({"modules/work/step.md": f"Step {number}.\n"}, f"step {number}")
        self.git("bisect", "start", "HEAD", "HEAD~3")
        self.assertEqual(gitops.unfinished(self.config), "detached")
        return a

    def test_a_bisect_waits_until_it_is_reset(self):
        a = self.bisecting()
        self.assert_left_alone(a, "git bisect", ("git bisect reset", "loses no commit"))
        self.git("bisect", "reset")
        self.assert_syncs_again(a)

    def test_a_commit_made_during_a_bisect_is_kept_by_the_advice(self):
        a = self.bisecting()
        self.commit({"modules/work/found.md": "Found.\n"}, "made during the bisect")
        self.assert_left_alone(a, "git bisect", ("git branch kept-commits", "git bisect reset", "git merge kept-commits"))
        self.git("branch", "kept-commits")
        self.git("bisect", "reset")
        self.git("merge", "-q", "--no-edit", "kept-commits")
        self.assert_syncs_again(a)
        self.assertEqual(git(self.remote, "show", "main:modules/work/found.md").strip(), "Found.")

    def test_without_a_single_synced_branch_the_advice_names_none(self):
        a = self.checkout()
        self.git("branch", "--unset-upstream", "main")
        self.git("checkout", "-q", "--detach")
        self.assert_left_alone(a, "detached HEAD", ("git checkout BRANCH", "git branch lists"))

    def test_commands_that_write_in_the_checkout_and_uninstall_wait(self):
        a = self.checkout()
        self.git("checkout", "-q", "--detach")
        self.write("modules/shared-memory/entries/old.md", "An old rule.\n")
        source = self.tmp / "extra.txt"
        source.write_text("Extra.\n", encoding="utf-8")
        entry = Held(a.layout).add("merge:" + FILE, "merge-conflict", "A conflict.", ["discard", "use-this"], {"ours": b"Mine.\n"}, path=FILE)
        record = RunRecord(a.layout)
        record.data["commits"].append(git(self.config, "rev-parse", "HEAD").strip())
        record.save()
        before = self.snapshot()
        installed = a.read(".claude", "CLAUDE.md")
        commands = (("remember", "A new rule."), ("forget", "old"), ("add", str(source), "--module", "work"),
                    ("held", "resolve", entry["id"], "use-this"), ("undo", "--yes"), ("uninstall", "--yes"))
        for command in commands:
            with self.subTest(command=command[0]):
                code, out = self.cli(a, *command)
                self.assertEqual(code, 1)
                self.assertIn("detached HEAD", out)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(a.read(".claude", "CLAUDE.md"), installed)

    def test_a_head_detached_just_before_the_push_is_not_pushed(self):
        a = self.checkout()
        real = Engine.push

        def detached(engine):
            self.git("checkout", "-q", "--detach")
            return real(engine)

        remote = git(self.remote, "rev-parse", "main")
        with mock.patch.object(Engine, "push", detached):
            engine, report = a.sync()
        self.assertIn("detached HEAD", self.message(engine))
        self.assertFalse(report.pushed)
        self.assertEqual(git(self.remote, "rev-parse", "main"), remote)

    def test_a_head_detached_with_a_new_commit_between_the_check_and_the_push_is_not_pushed(self):
        """The push names the branch, so a HEAD that moved after the check cannot send its commit."""
        a = self.checkout()
        real = gitops.push

        def late(repo, *args, **kwargs):
            self.git("checkout", "-q", "--detach")
            self.commit({"modules/work/detached.md": "Made while detached.\n"}, "made while detached")
            return real(repo, *args, **kwargs)

        with mock.patch("agent_kit_sync.gitops.push", late):
            _engine, report = a.sync()
        self.assertTrue(report.pushed)  # The branch's own commit, made before HEAD moved.
        detached = git(self.config, "rev-parse", "HEAD").strip()
        self.assertEqual(git(self.remote, "rev-parse", "main").strip(), git(self.config, "rev-parse", "main").strip())
        self.assertNotEqual(git(self.remote, "rev-parse", "main").strip(), detached)
        self.assertNotIn("detached.md", git(self.remote, "ls-tree", "-r", "--name-only", "main"))

    def test_a_head_git_cannot_read_stops_the_sync_with_gits_error(self):
        a = self.checkout()
        self.write(FILE, "Uncommitted.\n")

        def stops(matches):
            before = self.snapshot()
            with failing_command(matches) as fake:
                _engine, report = a.sync()
            self.assertGreater(fake.failed, 0)
            self.assertIn("simulated failure", " ".join(report.errors))
            self.assertEqual(self.snapshot(), before)

        stops(lambda args: args == ["symbolic-ref", "--quiet", "HEAD"])
        self.git("checkout", "-q", "--detach")
        stops(lambda args: args[:2] == ["for-each-ref", "--contains"])


class UnfinishedCommandTests(UnfinishedCase):
    def stopped(self):
        a = self.checkout()
        self.git("cherry-pick", "side~1", fails=True)
        return a

    def test_commands_that_write_in_the_checkout_and_uninstall_wait(self):
        a = self.stopped()
        self.write("modules/shared-memory/entries/old.md", "An old rule.\n")
        source = self.tmp / "extra.txt"
        source.write_text("Extra.\n", encoding="utf-8")
        entry = Held(a.layout).add("merge:" + FILE, "merge-conflict", "A conflict.", ["discard", "use-this"], {"ours": b"Mine.\n"}, path=FILE)
        record = RunRecord(a.layout)
        record.data["commits"].append(git(self.config, "rev-parse", "HEAD").strip())
        record.save()
        before = self.snapshot()
        installed = a.read(".claude", "CLAUDE.md")
        commands = (("remember", "A new rule."), ("forget", "old"), ("add", str(source), "--module", "work"),
                    ("held", "resolve", entry["id"], "use-this"), ("undo", "--yes"), ("uninstall", "--yes"))
        for command in commands:
            with self.subTest(command=command[0]):
                code, out = self.cli(a, *command)
                self.assertEqual(code, 1)
                self.assertIn("git cherry-pick --abort", out)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(a.read(".claude", "CLAUDE.md"), installed)
        self.assertIsNotNone(Held(a.layout).find(entry["id"]))

    def test_committing_leaves_a_cherry_pick_alone(self):
        a = self.stopped()
        before = self.snapshot()
        with a.env():
            Engine(a.layout).commit_local("Sync edits")
        self.assertEqual(self.snapshot(), before)

    def test_a_state_git_cannot_read_stops_the_sync_with_gits_error(self):
        a = self.stopped()
        self.git("cherry-pick", "--abort")
        self.write(FILE, "Uncommitted.\n")
        before = self.snapshot()
        with failing_command(lambda args: args[:2] == ["ls-files", "--unmerged"]):
            engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertIn("nothing was committed, merged, installed, or pushed", " ".join(report.errors))
        self.assertIn("history", alert_keys(engine))
        self.assertEqual(self.snapshot(), before)

    def test_a_marker_that_cannot_be_looked_at_raises(self):
        a = self.checkout()
        real = os.lstat

        def denied(path, *args, **kwargs):
            if str(path).endswith("CHERRY_PICK_HEAD"):
                raise PermissionError(13, "Access is denied", str(path))
            return real(path, *args, **kwargs)

        with a.env(), mock.patch("os.lstat", denied):
            with self.assertRaises(gitops.GitReadError):
                gitops.unfinished(self.config)

    def test_commands_stop_when_the_state_cannot_be_read(self):
        a = self.checkout()
        entry = Held(a.layout).add("merge:" + FILE, "merge-conflict", "A conflict.", ["discard", "use-this"], {"ours": b"Mine.\n"}, path=FILE)
        before = self.snapshot()
        for command in (("remember", "A new rule."), ("held", "resolve", entry["id"], "use-this")):
            with self.subTest(command=command[0]):
                with failing_command(lambda args: args[:2] == ["ls-files", "--unmerged"]):
                    code, out = self.cli(a, *command)
                self.assertEqual(code, 1)
                self.assertIn("simulated failure", out)
                self.assertEqual(self.snapshot(), before)

    def test_a_cherry_pick_started_after_the_merge_step_is_neither_installed_over_nor_pushed(self):
        a = self.checkout()
        real = Engine._merge_remote

        def started(engine):
            result = real(engine)
            self.git("cherry-pick", "side~1", fails=True)
            return result

        remote = git(self.remote, "rev-parse", "main")
        with mock.patch.object(Engine, "_merge_remote", started):
            engine, report = a.sync()
        self.assertIn("git cherry-pick --abort", self.message(engine))
        self.assertFalse(report.pushed)
        self.assertEqual(git(self.remote, "rev-parse", "main"), remote)
        self.assertNotIn("<<<<<<<", a.read(".claude", "CLAUDE.md"))

    def stopped_cherry_pick_work(self):
        """What a person is doing in the checkout: a cherry-pick stopped on a conflict, with markers in a file."""
        self.git("cherry-pick", "side~1", fails=True)
        marked = (self.config / FILE).read_bytes()
        self.assertIn(b"<<<<<<<", marked)
        return marked

    def assert_untouched(self, a, engine, report, marked, remote):
        self.assertTrue((self.config / ".git" / "CHERRY_PICK_HEAD").exists())
        self.assertEqual((self.config / FILE).read_bytes(), marked)
        self.assertNotIn(b"<<<<<<<", a.read(".claude", "CLAUDE.md").encode("utf-8"))
        self.assertIn("git cherry-pick --abort", self.message(engine))
        self.assertFalse(report.merged)
        self.assertFalse(report.pushed)
        self.assertEqual(git(self.remote, "rev-parse", "main"), remote)

    def test_a_cherry_pick_started_before_the_merge_is_not_reset_or_merged_over(self):
        """The guard at the top of the merge protects the reset and clean that set uncommitted files aside."""
        a = self.checkout()
        self.other({"modules/work/other.md": "Another machine.\n"})
        remote = git(self.remote, "rev-parse", "main")
        real, state = gitops.fetch, {}

        def fetched(repo, *args, **kwargs):
            real(repo, *args, **kwargs)
            state["marked"] = self.stopped_cherry_pick_work()

        with mock.patch("agent_kit_sync.gitops.fetch", fetched):
            engine, report = a.sync()
        self.assert_untouched(a, engine, report, state["marked"], remote)
        self.assertEqual(git(self.config, "status", "--porcelain", "--", FILE)[:2], "UU")

    def test_a_cherry_pick_started_before_the_push_retry_merges_is_not_reset_or_merged_over(self):
        a = self.checkout()
        self.edit_notes(a)
        real, calls, state = gitops.fetch, [], {}

        def fetched(repo, *args, **kwargs):
            real(repo, *args, **kwargs)
            calls.append(1)
            if len(calls) == 1:
                self.other({"modules/work/other.md": "Another machine.\n"})  # The push is then rejected.
            else:
                state["marked"] = self.stopped_cherry_pick_work()

        with mock.patch("agent_kit_sync.gitops.fetch", fetched):
            engine, report = a.sync()
        self.assertEqual(len(calls), 2)
        self.assert_untouched(a, engine, report, state["marked"], git(self.remote, "rev-parse", "main"))

    def test_a_cherry_pick_started_while_local_edits_are_committed_is_not_installed(self):
        """The check after the commit stops the first install from writing the files that hold conflict markers."""
        a = self.checkout()
        self.edit_notes(a)
        real, state = Engine.commit_local, {}

        def committing(engine, message):
            state["marked"] = self.stopped_cherry_pick_work()
            return real(engine, message)

        remote = git(self.remote, "rev-parse", "main")
        with mock.patch.object(Engine, "commit_local", committing):
            engine, report = a.sync()
        self.assert_untouched(a, engine, report, state["marked"], remote)
        self.assertEqual((report.installed, report.removed), ([], []))

    def test_a_rebase_started_just_before_the_push_is_not_pushed(self):
        """During a rebase HEAD is detached, and a push would send it to the main branch."""
        a = self.checkout()
        real = Engine.push

        def started(engine):
            self.git("rebase", "--exec", "false", "HEAD~1", fails=True)
            return real(engine)

        remote = git(self.remote, "rev-parse", "main")
        with mock.patch.object(Engine, "push", started):
            engine, report = a.sync()
        self.assertIn("git rebase --abort", self.message(engine))
        self.assertFalse(report.pushed)
        self.assertEqual(git(self.remote, "rev-parse", "main"), remote)


class ReftableTests(UnfinishedCase):
    def test_a_cherry_pick_in_a_repository_that_keeps_refs_in_tables_is_found(self):
        repo = self.tmp / "tables"
        made = gitops.run(None, "init", "-q", "--ref-format=reftable", "-b", "main", str(repo), check=False)
        if made.returncode != 0:
            self.skipTest("this Git cannot make a reftable repository")
        self.config = repo
        self.commit({"f": "base\n"}, "base")
        self.git("checkout", "-q", "-b", "side")
        self.commit({"f": "side\n"}, "side")
        self.git("checkout", "-q", "main")
        self.commit({"f": "main\n"}, "main")
        self.assertIsNone(gitops.unfinished(repo))
        self.git("cherry-pick", "side", fails=True)
        self.assertEqual(gitops.unfinished(repo), "cherry-pick")

    def test_a_detached_head_in_a_repository_that_keeps_refs_in_tables_is_found(self):
        repo = self.tmp / "tables"
        made = gitops.run(None, "init", "-q", "--ref-format=reftable", "-b", "main", str(repo), check=False)
        if made.returncode != 0:
            self.skipTest("this Git cannot make a reftable repository")
        self.config = repo
        self.commit({"f": "base\n"}, "base")
        self.assertIsNone(gitops.unfinished(repo))
        self.git("checkout", "-q", "--detach")
        self.assertEqual(gitops.unfinished(repo), "detached")
        self.assertIn("git checkout BRANCH", gitops.unfinished_advice(repo, "detached"))
        self.git("checkout", "-q", "main")
        self.assertIsNone(gitops.unfinished(repo))
