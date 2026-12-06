"""A failed Git read is never taken for a missing file or commit.

When Git cannot read a commit's name, a file, or a folder listing, because it could not start or
stopped with an error, the tool shows Git's own error and keeps what this machine installed. Only a
path or revision the repository truly lacks reads as missing. Git is made to fail here by replacing
the process it would start with a result that exits 128, as Git does when it runs out of memory.

The config repo checkout in other states a run must read correctly is covered here too: a damaged
branch, a merge left unfinished, and changes staged by hand. So is a Git that writes warnings or trace
lines to stderr, which must never become part of an answer.
"""

import io
import json
import os
import subprocess
import time
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import IDENTITY, git, remove_tree
from test_module_fields import ALL_APPLY, CODE_ASKS, HOOK, NOTES, PLAIN, TEXT_ASKS, TOOLING, FieldsCase
from test_own_edits import APPS, ASK_OUT, CODE_EDIT, EDITED, FOLDERS, SCRIPT, SKILL, OwnEditCase

from agent_kit_sync import commands, gitops, processes, selfupdate, testing, toml
from agent_kit_sync.engine import Engine
from agent_kit_sync.plan import Planner
from agent_kit_sync.resolve import resolve
from agent_kit_sync.state import Alerts, Held, RunRecord

REAL_RUN = processes.run
FAILURE = b"fatal: simulated failure: Out of memory, malloc failed\n"
AGENT = '[[agents]]\nname = "helper"\nfile = "agents/helper.md"\n'
AGENT_FILE = {"modules/work/agents/helper.md": "---\nname: helper\ndescription: Helps\n---\nHelp.\n"}


def _subcommand(cmd) -> list:
    """A Git command line after `git` and its -C and -c options."""
    args = list(cmd[1:])
    while args and args[0] in ("-C", "-c"):
        args = args[2:]
    return args


class FailingGit:
    """Stands in for processes.run: Git fails each read of `path` from a commit after `after` reads succeed.

    `how` is "exit" for Git stopping with an error, or "start" for Git that cannot start. Once it
    fails, the check that tells a missing path from a failure, a listing of that one path, fails
    too, as it would for real, unless `checks` is False.
    """

    def __init__(self, path: str, after: int = 0, how: str = "exit", checks: bool = True):
        self.path, self.after, self.how, self.checks = path, after, how, checks
        self.reads = 0
        self.failed = 0

    @staticmethod
    def _target(args) -> str:
        if args[:1] == ["show"]:
            return args[-1].split(":", 1)[-1]
        if args[:1] == ["ls-tree"]:
            return args[-1]
        return ""

    def __call__(self, cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git":
            sub = _subcommand(cmd)
            if self._target(sub) == self.path:
                check = sub[0] == "ls-tree" and "-r" not in sub
                if not check:
                    self.reads += 1
                if self.reads > self.after and (self.checks or not check):
                    self.failed += 1
                    if self.how == "start":
                        raise OSError(22, "The paging file is too small for this operation to complete")
                    split = kwargs.get("stderr") == subprocess.PIPE
                    return subprocess.CompletedProcess(cmd, 128, stdout=b"" if split else FAILURE, stderr=FAILURE if split else None)
        return REAL_RUN(cmd, *args, **kwargs)


def failing(path: str, after: int = 0, how: str = "exit", checks: bool = True):
    return mock.patch("agent_kit_sync.processes.run", FailingGit(path, after, how, checks))


class FailingCommand:
    """Stands in for processes.run: Git fails the commands `matches` accepts, `times` of them at most,
    and works again after that."""

    def __init__(self, matches, times=None, how: str = "exit"):
        self.matches, self.times, self.how = matches, times, how
        self.failed = 0

    def __call__(self, cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "git" and (self.times is None or self.failed < self.times) and self.matches(_subcommand(cmd)):
            self.failed += 1
            if self.how == "start":
                raise OSError(22, "The paging file is too small for this operation to complete")
            split = kwargs.get("stderr") == subprocess.PIPE
            return subprocess.CompletedProcess(cmd, 128, stdout=b"" if split else FAILURE, stderr=FAILURE if split else None)
        return REAL_RUN(cmd, *args, **kwargs)


def failing_command(matches, times=None, how: str = "exit"):
    return mock.patch("agent_kit_sync.processes.run", FailingCommand(matches, times, how))


@contextmanager
def during(owner, name: str, matches, times=None):
    """Git fails as a FailingCommand does, only while `owner.name` runs."""
    real, fake = getattr(owner, name), FailingCommand(matches, times)

    def wrapped(*args, **kwargs):
        with mock.patch("agent_kit_sync.processes.run", fake):
            return real(*args, **kwargs)

    with mock.patch.object(owner, name, wrapped):
        yield fake


def reads_head(args) -> bool:
    return args == ["rev-parse", "--verify", "-q", "HEAD"]


def names_commit(args) -> bool:
    return args[:3] == ["rev-parse", "--verify", "-q"] and args[-1].endswith("^{commit}")


def names_upstream(args) -> bool:
    return names_commit(args) and args[-1] == "origin/main^{commit}"


def shows(path: str):
    return lambda args: args[:1] == ["show"] and args[-1].endswith(":" + path)


def after_a_merge(matches):
    """`matches`, only once Git has been asked to merge."""
    merged = []

    def check(args):
        if args[:1] == ["merge"]:
            merged.append(True)
        return bool(merged) and matches(args)

    return check


def merge_left(machine) -> bool:
    return (machine.layout.config / ".git" / "MERGE_HEAD").exists()


def tracing():
    """Git writes trace lines to stderr for every command, as it does for its warnings."""
    return mock.patch.dict(os.environ, {"GIT_TRACE": "1"})


class Killed(BaseException):
    """The sync's process ends at this point."""


def alert_keys(engine) -> list:
    return [alert["key"] for alert in engine.alerts.open()]


class ReadTests(FieldsCase):
    def setUp(self):
        super().setUp()
        self.start(APPS, NOTES)
        self.head = git(self.seed, "rev-parse", "HEAD").strip()

    def test_a_path_the_commit_lacks_reads_as_missing_as_before(self):
        self.assertIsNone(gitops.show(self.seed, self.head, "modules/work/nothing.md"))
        self.assertIsNone(gitops.show(self.seed, "0" * 40, "kit.toml"))
        self.assertEqual(gitops.ls_tree(self.seed, self.head, "modules/nothing"), [])
        self.assertIn(b"Take notes.", gitops.show(self.seed, self.head, "modules/work/skills/notes/SKILL.md"))

    def test_git_stopping_with_an_error_raises_with_its_message(self):
        with failing("kit.toml") as fake:
            with self.assertRaises(gitops.GitReadError) as caught:
                gitops.show(self.seed, self.head, "kit.toml")
        self.assertIn("simulated failure", str(caught.exception))
        self.assertEqual(fake.failed, 2)  # The read, and the check that would have found it missing.

    def test_a_failed_read_of_a_path_git_still_lists_raises(self):
        with failing("kit.toml", checks=False):
            with self.assertRaises(gitops.GitReadError):
                gitops.show(self.seed, self.head, "kit.toml")

    def test_a_failed_read_of_a_path_the_commit_lacks_reads_as_missing(self):
        with failing("modules/work/nothing.md", checks=False) as fake:
            self.assertIsNone(gitops.show(self.seed, self.head, "modules/work/nothing.md"))
        self.assertEqual(fake.failed, 1)

    def test_a_listed_path_whose_object_is_gone_raises(self):
        """A path the commit lists but the repository has no contents for, as in a damaged or partial clone."""
        blob = git(self.seed, "rev-parse", f"{self.head}:kit.toml").strip()
        packed = list((self.seed / ".git" / "objects" / "pack").glob("*.pack"))
        loose = self.seed / ".git" / "objects" / blob[:2] / blob[2:]
        if packed or not loose.is_file():
            self.skipTest("the object is not stored loose here")
        loose.chmod(0o644)
        loose.unlink()
        with self.assertRaises(gitops.GitReadError):
            gitops.show(self.seed, self.head, "kit.toml")

    def test_git_that_cannot_start_raises(self):
        with failing("kit.toml", how="start"):
            with self.assertRaises(gitops.GitReadError) as caught:
                gitops.show(self.seed, self.head, "kit.toml")
        self.assertIn("could not start", str(caught.exception))

    def test_a_failed_listing_raises_instead_of_listing_nothing(self):
        with failing("modules/work/skills/notes/"):
            with self.assertRaises(gitops.GitReadError) as caught:
                gitops.ls_tree(self.seed, self.head, "modules/work/skills/notes")
        self.assertIn("simulated failure", str(caught.exception))

    def test_a_listing_that_cannot_be_parsed_raises(self):
        broken = subprocess.CompletedProcess(["git"], 0, stdout=b"warning: not a listing\0", stderr=None)
        with mock.patch("agent_kit_sync.gitops.run", return_value=broken):
            with self.assertRaises(gitops.GitReadError):
                gitops.ls_tree(self.seed, self.head, "modules/work/skills/notes")

    def test_a_planned_file_git_cannot_read_fails_its_module_with_gits_error(self):
        """Each kind of item read from a commit, as a pinned or held version is."""
        from agent_kit_sync.model import Module, load_machine, load_module
        from agent_kit_sync.plan import Planner
        from agent_kit_sync.tree import CommitTree
        self.change(APPS, NOTES, PLAIN, HOOK, AGENT, extra=AGENT_FILE)
        head = git(self.seed, "rev-parse", "HEAD").strip()
        a = self.machine("a")
        a.sync()
        checkout = a.layout.config
        loaded = load_module(checkout / "modules" / "work", "work", local=False)
        reads = {"section": "sections/plain.md", "skill": "skills/notes/", "hook": "hooks/guard.py", "agent": "agents/helper.md"}
        for item in loaded.items:
            with self.subTest(kind=item.kind), a.env():
                module = Module("work", loaded.root, False, "", list(loaded.apps), {}, [], [item])
                planner = Planner(a.layout, load_machine(a.layout), [module], lambda m, i: CommitTree(checkout, head, "modules/work"))
                with failing("modules/work/" + reads[item.kind]):
                    plan = planner.build()
                self.assertEqual(plan.failed, ["work"])
                self.assertIn("simulated failure", " ".join(plan.errors))
                self.assertNotIn("missing", " ".join(plan.errors))
                self.assertEqual(plan.copies, [])


class PinnedReadTests(FieldsCase):
    def pinned(self, item_key, *items, policy=None):
        """A machine that installed the module and pins `item_key` to the version it installed."""
        self.start(APPS, *items)
        a = self.machine("a", policy=policy)
        engine, _report = a.sync()
        data = a.machine_data()
        data.setdefault("overrides", {})[item_key] = {"kind": "pin", "commit": engine.index.items[item_key]["commit"]}
        a.write_machine(data)
        return a

    def assert_reported(self, report, absent=("missing",)):
        text = " ".join(report.errors)
        self.assertIn("simulated failure", text)
        for phrase in absent:
            self.assertNotIn(phrase, text)

    def test_a_pinned_section_git_fails_to_read_reports_gits_error_and_stays(self):
        a = self.pinned("work/plain", NOTES, PLAIN)
        self.seed_files({"modules/work/sections/plain.md": "Write in a new way.\n"}, "another machine's change")
        # The first read, which loads the pinned version, succeeds; Git fails from the next read on.
        with failing("modules/work/sections/plain.md", after=1):
            engine, report = a.sync()
        self.assert_reported(report)
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        self.assertNotIn("Write in a new way.", a.read(".claude", "CLAUDE.md"))
        self.assertTrue(any(alert["key"] == "module:work" and "simulated failure" in alert["message"] for alert in engine.alerts.open()))

    def test_a_pinned_module_toml_git_fails_to_read_reports_gits_error_and_stays(self):
        a = self.pinned("work/notes", NOTES, PLAIN)
        self.seed_files({"modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nOther notes.\n",
                         "modules/work/sections/plain.md": "Write in a new way.\n"}, "another machine's change")
        with failing("modules/work/module.toml"):
            _engine, report = a.sync()
        self.assert_reported(report, absent=("missing", "has no module.toml"))
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertNotIn("Write in a new way.", a.read(".claude", "CLAUDE.md"))  # The whole module stays as installed.

    def test_a_pinned_skill_git_fails_to_list_keeps_its_files(self):
        a = self.pinned("work/notes", NOTES, PLAIN)
        with failing("modules/work/skills/notes/"):
            _engine, report = a.sync()
        for folder in FOLDERS:
            self.assertTrue(a.path(folder, "skills", "notes", "SKILL.md").exists())  # Not planned as a skill with no files.
            self.assertIn("Take notes.", a.read(folder, "skills", "notes", "SKILL.md"))
        self.assert_reported(report)


class JudgingReadTests(OwnEditCase):
    def test_a_removal_judged_on_a_version_git_fails_to_read_does_not_go_ahead(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.change(APPS, PLAIN, message="remove the notes skill")
        with failing("modules/work/module.toml"):
            engine, report = a.sync()
        for folder in FOLDERS:
            self.assertTrue(a.path(folder, "skills", "notes", "SKILL.md").exists())  # The removal did not go ahead.
        self.assertIn("work/notes", engine.index.items)
        self.assertIn("simulated failure", " ".join(report.errors))
        engine, report = a.sync()  # Git works again: the removal goes ahead, and the alert closes.
        self.assertEqual(report.errors, [])
        self.assertFalse(a.path(".claude", "skills", "notes", "SKILL.md").exists())
        self.assertFalse(any(alert["key"] == "module:work" for alert in engine.alerts.open()))

    def test_a_module_kept_while_it_left_the_config_repo_loses_its_alert_once_removed(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.seed_files({"kit.toml": "format = 2\n"}, "drop the module")
        with failing("modules/work/module.toml"):
            engine, _report = a.sync()
        self.assertTrue(a.path(".claude", "skills", "notes", "SKILL.md").exists())
        self.assertTrue(any(alert["key"] == "module:work" for alert in engine.alerts.open()))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertFalse(a.path(".claude", "skills", "notes", "SKILL.md").exists())
        self.assertFalse(any(alert["key"] == "module:work" for alert in engine.alerts.open()))

    def test_a_change_judged_on_a_version_git_fails_to_read_waits_without_a_question(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        with failing("modules/work/module.toml"):
            engine, report = a.sync()
        self.assertFalse(self.script_here(a))
        self.assertEqual(self.held(engine), [])  # Nothing is known about the change, so nothing is asked.
        self.assertIn("simulated failure", " ".join(report.errors))
        engine, report = a.sync()  # Git works again: the change is judged as usual.
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])

    def test_an_edit_judged_on_a_version_git_fails_to_read_is_held_with_gits_error(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        self.edit_notes(a)
        with failing("modules/work/skills/notes/SKILL.md"):
            engine, _report = a.sync()
        entry = next(e for e in engine.held.all() if e.get("item_key") == "work/notes")
        self.assertIn("simulated failure", entry["summary"])
        self.assertNotIn("the config repo changed", entry["summary"])
        self.assertIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertNotIn("Local notes.", (a.layout.config / "modules" / "work" / "skills" / "notes" / "SKILL.md").read_text(encoding="utf-8"))

    def test_approving_a_held_edit_while_git_fails_to_read_the_installed_version_is_refused(self):
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Held
        self.start(APPS, NOTES, extra={"modules/work/skills/notes/SKILL.md": SKILL})
        a = self.machine("a", policy=ASK_OUT)
        a.sync()
        self.edit_notes(a, CODE_EDIT)
        engine, _report = a.sync()
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        out = io.StringIO()
        with failing("modules/work/skills/notes/SKILL.md"), a.env(), redirect_stdout(out):
            code = resolve(a.layout, entry["id"], "approve")
        self.assertEqual(code, 1)
        self.assertIn("simulated failure", out.getvalue())
        self.assertNotIn("allowed-tools", (a.layout.config / "modules" / "work" / "skills" / "notes" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(Held(a.layout).find(entry["id"]))


class OwnWorkReadTests(FieldsCase):
    def test_a_committed_file_whose_earlier_version_git_fails_to_read_is_not_counted_as_own(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        rel = "modules/work/sections/later.md"
        a.write(a.layout.config / "modules" / "work" / "sections" / "later.md", "Listed later.\n")
        # Read before the commit, for the checks; then at the new commit; then at the commit before it, which fails.
        with failing(rel, after=2):
            engine, report = a.sync()
        self.assertNotIn(rel, engine.index.own_files)
        self.assertIn("own work", " ".join(report.errors))
        self.assertIn("simulated failure", " ".join(report.errors))

    def test_items_whose_earlier_version_git_fails_to_read_are_not_approved_as_own(self):
        from agent_kit_sync.engine import Engine
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        head = git(a.layout.config, "rev-parse", "HEAD").strip()
        with a.env():
            engine = Engine(a.layout)
            with failing("modules/work/module.toml"):
                engine._approve_own_items(["modules/work/skills/notes/SKILL.md"], head, head)
        self.assertNotIn("work/notes", engine.index.approvals)
        self.assertIn("own work", " ".join(engine.report.errors))
        self.assertIn("simulated failure", " ".join(engine.report.errors))


class RevisionReadTests(FieldsCase):
    def setUp(self):
        super().setUp()
        self.start(APPS, NOTES)
        self.head = git(self.seed, "rev-parse", "HEAD").strip()

    def test_head_and_rev_are_none_when_git_says_there_is_no_such_revision(self):
        empty = self.tmp / "empty"
        git(None, "init", "-q", str(empty))
        self.assertIsNone(gitops.head(empty))
        (empty / "staged.txt").write_text("Staged.\n", encoding="utf-8")
        git(empty, "add", "staged.txt")
        self.assertIsNone(gitops.head(empty))
        bare, clone = self.tmp / "bare.git", self.tmp / "clone-of-bare"
        git(None, "init", "-q", "--bare", str(bare))
        git(None, "clone", "-q", str(bare), str(clone))
        self.assertIsNone(gitops.head(bare))
        self.assertIsNone(gitops.head(clone))
        self.assertIsNone(gitops.rev(self.seed, "0" * 40))
        self.assertIsNone(gitops.rev(self.seed, "origin/nothing"))
        self.assertEqual(gitops.head(self.seed), self.head)
        self.assertEqual(gitops.rev(self.seed, "HEAD"), self.head)

    def test_head_and_rev_raise_when_git_fails(self):
        for how, said in (("exit", "simulated failure"), ("start", "could not start")):
            for read in (lambda: gitops.head(self.seed), lambda: gitops.rev(self.seed, self.head)):
                with self.subTest(how=how), failing_command(lambda args: args[:1] == ["rev-parse"], how=how):
                    with self.assertRaises(gitops.GitReadError) as caught:
                        read()
                    self.assertIn(said, str(caught.exception))

    def test_a_head_whose_branch_is_damaged_raises(self):
        """A branch file left empty or garbled, as after a crash, or lost while its log stays."""
        ref = self.seed / ".git" / "refs" / "heads" / "main"
        self.assertTrue(ref.is_file())
        for damage in (b"", b"garbage\n", b"\0" * 41, None):
            with self.subTest(damage=damage):
                if damage is None:
                    ref.unlink()
                else:
                    ref.write_bytes(damage)
                with self.assertRaises(gitops.GitReadError) as caught:
                    gitops.head(self.seed)
                self.assertIn("damaged", str(caught.exception))

    def test_remote_branch_and_ancestry_questions_raise_when_git_fails(self):
        self.assertTrue(gitops.has_remote(self.seed))
        self.assertFalse(gitops.has_remote(self.seed, "nothing"))
        self.assertFalse(gitops.has_remote(self.tmp / "no-checkout"))
        self.assertEqual(gitops.branch(self.seed), "main")
        self.assertEqual(gitops.upstream(self.seed), "origin/main")
        self.assertTrue(gitops.is_ancestor(self.seed, self.head, self.head))
        for command, read in (("remote", lambda: gitops.has_remote(self.seed)),
                              ("symbolic-ref", lambda: gitops.branch(self.seed)),
                              ("symbolic-ref", lambda: gitops.upstream(self.seed)),
                              ("for-each-ref", lambda: gitops.upstream(self.seed)),
                              ("merge-base", lambda: gitops.is_ancestor(self.seed, self.head, self.head))):
            for how in ("exit", "start"):
                with self.subTest(command=command, how=how), failing_command(lambda args: args[:1] == [command], how=how):
                    with self.assertRaises(gitops.GitReadError):
                        read()
        git(self.seed, "checkout", "-q", "--detach")
        self.assertEqual(gitops.branch(self.seed), "main")

    def test_a_folder_named_with_a_trailing_slash_is_not_absent(self):
        self.assertFalse(gitops._absent(self.seed, self.head, "modules/work/skills/notes/"))
        self.assertTrue(gitops._absent(self.seed, self.head, "modules/work/skills/nothing/"))

    def test_a_submodule_entry_is_not_listed_as_a_file(self):
        from agent_kit_sync.tree import CommitTree
        git(self.seed, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},modules/work/skills/notes/sub")
        git(self.seed, "commit", "-q", "-m", "a submodule entry")
        tree = CommitTree(self.seed, gitops.head(self.seed), "modules/work")
        self.assertEqual(tree.files("skills/notes"), [("SKILL.md", False)])


class HeadReadTests(OwnEditCase):
    def test_a_head_read_that_fails_once_while_committing_approves_nothing(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        a.sync()
        a.write(a.layout.config / "modules" / "work" / "sections" / "plain.md", "Edited in the checkout.\n")
        with during(Engine, "commit_local", reads_head, times=1):
            engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        for _sync in range(2):
            self.assertFalse(self.script_here(a))
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertNotIn("work/notes", engine.index.approvals)
            engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Edited in the checkout.", a.read(".claude", "CLAUDE.md"))
        self.assertNotIn("history", alert_keys(engine))

    def test_code_does_not_install_when_head_cannot_be_read_once_after_the_merge(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        with failing_command(after_a_merge(reads_head), times=1):
            engine, report = a.sync()
        self.assertFalse(self.script_here(a))
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertIn("history", alert_keys(engine))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertFalse(self.script_here(a))
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertNotIn("history", alert_keys(engine))

    def test_a_committed_file_that_fails_the_checks_is_not_removed_when_head_cannot_be_read(self):
        self.start(APPS, NOTES, extra={"modules/work/skills/notes/extra.md": "Extra.\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        target = a.layout.config / "modules" / "work" / "skills" / "notes" / "extra.md"
        token = "ghp_" + "a1B2c3D4" * 5
        a.write(target, f"token {token}\n")
        with during(Engine, "commit_local", reads_head, times=1):
            _engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertIn(token, target.read_text(encoding="utf-8"))  # Left as it was, for the next sync to check.
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(target.read_text(encoding="utf-8"), "Extra.\n")
        self.assertTrue(any(entry["kind"] == "checkout-edit" for entry in engine.held.all()))
        self.assertEqual(a.read(".claude", "skills", "notes", "extra.md"), "Extra.\n")

    def test_a_head_read_that_fails_just_after_the_commit_is_reported(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        before = git(a.layout.config, "rev-parse", "HEAD")
        a.write(a.layout.config / "modules" / "work" / "sections" / "plain.md", "Edited in the checkout.\n")
        with during(gitops, "commit_all", reads_head):
            _engine, report = a.sync()
        self.assertIn("not recorded as its own work", " ".join(report.errors))
        self.assertNotEqual(git(a.layout.config, "rev-parse", "HEAD"), before)

    def test_a_run_that_cannot_read_head_at_its_start_changes_nothing(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        self.edit_notes(a)
        source = a.layout.config / "modules" / "work" / "skills" / "notes" / "SKILL.md"
        with failing_command(reads_head, times=1):
            engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertNotIn("Local notes.", source.read_text(encoding="utf-8"))
        self.assertIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_edit_installed(a)
        self.assertNotIn("history", alert_keys(engine))


class CommitNameReadTests(OwnEditCase):
    SOURCE = "Shared line.\n\n{{kit.only codex}}\nCodex old.\n{{kit.end}}\n"

    def test_an_edit_is_held_when_the_installed_version_cannot_be_named(self):
        """A change only Codex shows is held; an edit of the Claude copy must not carry it along."""
        self.start(APPS, PLAIN, extra={"modules/work/sections/plain.md": self.SOURCE})
        a = self.machine("a", policy={"new_items": "apply", "code_changes": "ask", "other_changes": "ask", "outgoing": "push"})
        a.sync()
        self.other({"modules/work/sections/plain.md": self.SOURCE.replace("Codex old.", "Codex new.")})
        engine, _report = a.sync()
        base = engine.index.items["work/plain"]["commit"]
        text = a.read(".claude", "CLAUDE.md")
        a.write(a.path(".claude", "CLAUDE.md"), text.replace("Shared line.", "Shared line, edited here."))
        with failing_command(lambda args: names_commit(args) and args[-1] == base + "^{commit}", times=1):
            engine, _report = a.sync()
        entry = next(e for e in engine.held.all() if e["kind"] == "edit")
        self.assertIn("simulated failure", entry["summary"])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        pushed = (self.seed / "modules" / "work" / "sections" / "plain.md").read_text(encoding="utf-8")
        self.assertNotIn("edited here", pushed)
        self.assertIn("Codex new.", pushed)

    def test_nothing_merges_when_the_upstream_commit_cannot_be_named(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.other(SCRIPT)
        with failing_command(names_upstream):
            _engine, report = a.sync()
        self.assertIn("nothing from the config repo was merged", " ".join(report.errors))
        self.assertFalse(self.script_here(a))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertTrue(self.script_here(a))
        self.assertNotIn("history", alert_keys(engine))

    def test_nothing_is_pushed_when_the_upstream_commit_cannot_be_named(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        before = git(self.remote, "rev-parse", "main")
        self.edit_notes(a)
        with during(Engine, "push", names_upstream, times=1):
            _engine, report = a.sync()
        self.assertIn("nothing was pushed", " ".join(report.errors))
        self.assertEqual(git(self.remote, "rev-parse", "main"), before)
        _engine, report = a.sync()
        self.assertTrue(report.pushed)

    def test_approving_a_held_edit_is_refused_when_the_installed_version_cannot_be_named(self):
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Held
        self.start(APPS, NOTES, extra={"modules/work/skills/notes/SKILL.md": SKILL})
        a = self.machine("a", policy=ASK_OUT)
        a.sync()
        self.edit_notes(a, CODE_EDIT)
        engine, _report = a.sync()
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        out = io.StringIO()
        with failing_command(names_commit), a.env(), redirect_stdout(out):
            code = resolve(a.layout, entry["id"], "approve")
        self.assertEqual(code, 1)
        self.assertIn("simulated failure", out.getvalue())
        self.assertNotIn("allowed-tools", (a.layout.config / "modules" / "work" / "skills" / "notes" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(Held(a.layout).find(entry["id"]))

    def test_declining_pins_nothing_when_head_cannot_be_read(self):
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Index
        a, engine = self.held_code("a")
        entry = next(e for e in engine.held.all() if e.get("item_key") == "work/notes")
        index = Index(a.layout)
        del index.items["work/notes"]["commit"]  # Declining then pins the current commit.
        index.save()
        out = io.StringIO()
        with failing_command(reads_head), a.env(), redirect_stdout(out):
            code = resolve(a.layout, entry["id"], "decline")
        self.assertEqual(code, 1)
        self.assertIn("simulated failure", out.getvalue())
        self.assertNotIn("work/notes", a.machine_data().get("overrides", {}))

    def test_override_pin_and_status_say_head_cannot_be_read(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        with failing_command(reads_head):
            code, out = self.cli(a, "override", "work/notes", "pin")
            status_code, status = self.cli(a, "status")
        self.assertEqual(code, 1)
        self.assertIn("simulated failure", out)
        self.assertNotIn("work/notes", a.machine_data().get("overrides", {}))
        self.assertEqual(status_code, 1)
        self.assertIn("could not be read", status)
        self.assertIn("simulated failure", status)

    def test_a_tool_update_stays_when_its_main_branch_cannot_be_named(self):
        from agent_kit_sync.selfupdate import update
        a = self.machine_for_update()
        with failing_command(names_commit), a.env():
            outcome, detail = update(a.layout, "apply", network=False)
        self.assertEqual(outcome, "offline")
        self.assertIn("simulated failure", detail)

    def machine_for_update(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        git(None, "init", "-q", "--bare", "-b", "main", str(a.layout.tool_repo))
        return a


class HookStagingReadTests(OwnEditCase):
    """A read that fails while a hook's tests are staged: the hook never installs untested."""
    BROKEN = {"modules/work/hooks/guard.py": "import sys\nsys.exit(7)\n", "modules/work/hooks/test_guard.py": "import sys\nsys.exit(1)\n"}

    def pinned_plain(self, *items):
        """A machine that installed the module and pins its section, which staging then reads from a commit."""
        self.start(APPS, *items)
        a = self.machine("a", policy=ALL_APPLY)
        engine, _report = a.sync()
        data = a.machine_data()
        data["overrides"] = {"work/plain": {"kind": "pin", "commit": engine.index.items["work/plain"]["commit"]}}
        a.write_machine(data)
        return a, engine

    def test_a_changed_hook_does_not_install_when_staging_its_tests_fails_to_read(self):
        a, engine = self.pinned_plain(HOOK, PLAIN)
        hook = self.hook_copy(engine)
        self.other(self.BROKEN)
        with during(testing, "stage_module", shows("modules/work/sections/plain.md"), times=1) as fake:
            engine, report = a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertNotIn("exit(7)", hook.read_text(encoding="utf-8"))
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertIn("module:work", alert_keys(engine))
        engine, _report = a.sync()  # Git works again: the tests run, and fail.
        self.assertNotIn("exit(7)", hook.read_text(encoding="utf-8"))
        self.assertIn("tests:work/guard", alert_keys(engine))
        self.assertNotIn("module:work", alert_keys(engine))

    def test_a_module_waits_when_staging_an_unchanged_hooks_tests_fails_to_read(self):
        a, _engine = self.pinned_plain(HOOK, PLAIN, NOTES)
        self.other({"modules/work/skills/notes/SKILL.md": EDITED})
        with during(testing, "stage_module", shows("modules/work/sections/plain.md"), times=1) as fake:
            engine, report = a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertNotIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertIn("simulated failure", " ".join(report.errors))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_edit_installed(a)

    def test_a_module_waits_when_a_failing_hooks_earlier_version_cannot_be_read(self):
        self.start(APPS, HOOK, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        engine, _report = a.sync()
        hook = self.hook_copy(engine)
        self.other(dict(self.BROKEN, **{"modules/work/sections/plain.md": "Write in a new way.\n"}))
        with during(Engine, "_item_at", shows("modules/work/module.toml"), times=1) as fake:
            engine, report = a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertNotIn("exit(7)", hook.read_text(encoding="utf-8"))
        self.assertNotIn("Write in a new way.", a.read(".claude", "CLAUDE.md"))
        self.assertIn("simulated failure", " ".join(report.errors))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("exit(7)", hook.read_text(encoding="utf-8"))
        self.assertIn("Write in a new way.", a.read(".claude", "CLAUDE.md"))

    def test_a_held_module_whose_installed_plan_cannot_be_read_stays_as_installed(self):
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        data = a.machine_data()
        data["overrides"] = {"work/plain": {"kind": "pin", "commit": engine.index.items["work/plain"]["commit"]}}
        a.write_machine(data)
        self.change(APPS, TOOLING, PLAIN)
        with during(Engine, "_installed_plan", shows("modules/work/sections/plain.md"), times=1) as fake:
            engine, report = a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertTrue(a.path(".claude", "skills", "tooling", "run.py").exists())
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("incoming", "work")])


class UnreadModuleTests(OwnEditCase):
    def test_no_further_item_of_an_unread_module_is_judged(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other({"modules/work/skills/notes/SKILL.md": EDITED, "modules/work/sections/plain.md": "Write in a new way.\n"})
        with failing("modules/work/module.toml") as fake:
            engine, _report = a.sync()
        self.assertEqual(fake.reads, 1)
        self.assertIn("work/notes", engine.index.items)
        self.assertIn("work/plain", engine.index.items)
        self.assertEqual(self.held(engine), [])
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))

    def test_the_read_alert_closes_when_the_module_is_next_kept_for_another_reason(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        with failing("modules/work/module.toml"):
            engine, _report = a.sync()
        self.assertIn("module:work", alert_keys(engine))
        data = a.machine_data()
        data["overrides"] = {"work/notes": {"kind": "pin", "commit": "1" * 40}}
        a.write_machine(data)
        engine, _report = a.sync()
        self.assertIn("pin:work/notes", alert_keys(engine))
        self.assertNotIn("module:work", alert_keys(engine))


class KeptModuleAlertTests(OwnEditCase):
    def test_the_read_alert_stays_while_a_kept_modules_plan_still_fails_to_read(self):
        from agent_kit_sync.state import Alerts
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        data = a.machine_data()
        data["overrides"] = {"work/plain": {"kind": "pin", "commit": engine.index.items["work/plain"]["commit"]}}
        a.write_machine(data)
        self.change(APPS, TOOLING, PLAIN)  # Held, so the module is kept for that reason.
        Alerts(a.layout).raise_("module:work", "An earlier read failed.")
        with during(Planner, "build", shows("modules/work/sections/plain.md")):
            engine, _report = a.sync()
        self.assertIn("module:work", alert_keys(engine))
        engine, _report = a.sync()
        self.assertNotIn("module:work", alert_keys(engine))


class MergeReadTests(OwnEditCase):
    OURS = '[[sections]]\nname = "ours"\nfile = "sections/plain.md"\n'
    THEIRS = '[[sections]]\nname = "theirs"\nfile = "sections/plain.md"\n'

    def conflicting_manifests(self):
        """This machine and another each add an entry at the end of module.toml."""
        self.start(APPS, NOTES)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.change(APPS, NOTES, self.THEIRS, message="another machine adds an entry")
        path = a.layout.config / "modules" / "work" / "module.toml"
        a.write(path, path.read_text(encoding="utf-8") + self.OURS)
        return a, path

    def pushed(self, rel):
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        return (self.seed / rel).read_text(encoding="utf-8")

    def assert_both_entries(self, text):
        names = {entry["name"] for entry in toml.loads(text)["sections"]}
        self.assertEqual(names, {"ours", "theirs"})

    def assert_no_merge(self, machine):
        self.assertFalse(merge_left(machine))

    def failed_side_once(self, stage):
        a, path = self.conflicting_manifests()
        with failing_command(lambda args: args == ["show", f":{stage}:modules/work/module.toml"], times=1):
            _engine, report = a.sync()  # The push is refused, so the same sync merges again, and Git works.
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assert_no_merge(a)
        self.assert_both_entries(path.read_text(encoding="utf-8"))
        self.assert_both_entries(self.pushed("modules/work/module.toml"))

    def test_a_failed_read_of_the_other_machines_manifest_never_becomes_the_manifest(self):
        self.failed_side_once(3)

    def test_a_failed_read_of_this_machines_manifest_does_not_drop_its_entry(self):
        self.failed_side_once(2)

    def test_a_merge_whose_reads_keep_failing_is_aborted(self):
        a, path = self.conflicting_manifests()
        with failing_command(lambda args: args == ["show", ":3:modules/work/module.toml"]):
            _engine, report = a.sync()
        self.assertIn("nothing from the config repo was merged", " ".join(report.errors))
        self.assert_no_merge(a)
        self.assertEqual({e["name"] for e in toml.loads(path.read_text(encoding="utf-8"))["sections"]}, {"ours"})
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_both_entries(self.pushed("modules/work/module.toml"))

    def test_a_failed_read_while_restoring_entries_aborts_the_merge_and_keeps_the_item(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        git(self.seed, "rm", "-q", "-r", "modules/work/skills/notes")
        self.change(APPS, PLAIN, message="another machine removes the skill")
        self.edit_notes(a)
        with during(Engine, "_restore_manifest_entries", shows("modules/work/module.toml")):
            engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assert_no_merge(a)
        self.assertFalse(any(key.startswith("kept:") for key in alert_keys(engine)))  # Nothing was kept by a merge yet.
        self.assert_edit_installed(a)
        for _sync in range(2):
            _engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assert_edit_installed(a)
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))
        self.assertIn("Local notes.", self.pushed("modules/work/skills/notes/SKILL.md"))

    def conflicting_sections(self):
        """This machine and another changed one section; the other also changed, added, and removed files."""
        self.start(APPS, PLAIN, extra={"modules/work/notes.md": "1\n2\n3\n4\n5\n6\n7\n8\n", "modules/work/gone.md": "Gone.\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        theirs = {"modules/work/sections/plain.md": "Theirs.\n", "modules/work/notes.md": "1\n2\n3\n4\n5\n6\n7\nTheirs.\n", "modules/work/added.md": "Added.\n"}
        self.other(theirs, remove=("modules/work/gone.md",))
        a.write(a.layout.config / "modules" / "work" / "sections" / "plain.md", "Ours.\n")
        return a

    def test_a_merge_that_cannot_be_committed_is_aborted_and_records_nothing(self):
        a = self.conflicting_sections()
        key = "merge:modules/work/sections/plain.md"
        earlier = Held(a.layout).add(key, "merge-conflict", "An earlier conflict.", ["discard", "use-this"], {"ours": b"Earlier.\n"},
                                     path="modules/work/sections/plain.md")
        with failing_command(lambda args: args[:1] == ["commit"] and "--no-edit" in args, times=1):
            with self.assertRaises(gitops.GitError):
                a.sync()
        self.assert_no_merge(a)
        self.assertEqual([e for e in Held(a.layout).all() if e["kind"] == "merge-conflict"], [earlier])
        self.assertEqual(Held(a.layout).blob(earlier, "ours"), b"Earlier.\n")
        engine, _report = a.sync()
        self.assertEqual(len([e for e in engine.held.all() if e["kind"] == "merge-conflict"]), 1)

    def test_a_run_killed_just_after_the_merge_commit_keeps_what_the_merge_recorded(self):
        a = self.conflicting_sections()
        a.write(a.layout.config / "modules" / "work" / "gone.md", "Edited here.\n")  # Removed by the other machine.

        def killed(cmd, *args, **kwargs):
            result = REAL_RUN(cmd, *args, **kwargs)
            if isinstance(cmd, list) and cmd[:1] == ["git"] and _subcommand(cmd)[:1] == ["commit"] and "--no-edit" in cmd:
                raise Killed()
            return result

        with mock.patch("agent_kit_sync.processes.run", killed):
            with self.assertRaises(Killed):
                a.sync()
        self.assert_no_merge(a)
        entry = next(e for e in Held(a.layout).all() if e["kind"] == "merge-conflict")
        self.assertEqual(Held(a.layout).blob(entry, "ours").strip(), b"Ours.")
        self.assertIn("kept:modules/work/gone.md", [alert["key"] for alert in Alerts(a.layout).open()])

    GONE, FIRST, SECOND = "modules/work/odd/gone.md", "modules/work/odd/x.md", "modules/work/odd/y.md"

    def three_conflicts(self):
        """This machine edited three files; another machine removed the first and changed the others."""
        self.start(APPS, NOTES, extra={self.GONE: "Base.\n", self.FIRST: "Base.\n", self.SECOND: "Base.\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.other({self.FIRST: "Theirs x.\n", self.SECOND: "Theirs y.\n"}, remove=(self.GONE,))
        for rel, text in ((self.GONE, "Edited here.\n"), (self.FIRST, "Ours x.\n"), (self.SECOND, "Ours y.\n")):
            a.write(a.layout.config / rel, text)
        return a

    def held_sides(self, machine):
        held = Held(machine.layout)
        return sorted((e["path"], held.blob(e, "ours").strip()) for e in held.all() if e["kind"] == "merge-conflict")

    def open_keys(self, machine):
        return [alert["key"] for alert in Alerts(machine.layout).open()]

    def killed_part_way(self):
        """A sync killed after it resolved the first two conflicts, as it comes to the third, with no abort."""
        a = self.three_conflicts()

        def killed(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[:1] == ["git"] and _subcommand(cmd) == ["checkout", "--theirs", "--", self.SECOND]:
                raise Killed()
            return REAL_RUN(cmd, *args, **kwargs)

        with mock.patch("agent_kit_sync.processes.run", killed), mock.patch.object(Engine, "_abort_own_merge", lambda engine: False):
            with self.assertRaises(Killed):
                a.sync()
        self.assertTrue(merge_left(a))
        self.assertIn((self.FIRST, b"Ours x."), self.held_sides(a))
        self.assertIn("kept:" + self.GONE, self.open_keys(a))
        return a

    def assert_both_sides_held_once(self, machine):
        self.assertEqual(self.held_sides(machine), [(self.FIRST, b"Ours x."), (self.SECOND, b"Ours y.")])
        self.assertEqual(self.open_keys(machine).count("kept:" + self.GONE), 1)

    def test_a_merge_killed_part_way_and_then_committed_by_hand_keeps_this_machines_side(self):
        a = self.killed_part_way()
        config = a.layout.config
        engine, _report = a.sync()
        self.assert_asks_to_end_the_merge(a, engine)
        git(config, "checkout", "--theirs", "--", self.SECOND)  # The person resolves what was still conflicted.
        git(config, "add", "-A")
        git(config, "commit", "-q", "--no-edit")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.pushed(self.FIRST).strip(), "Theirs x.")
        self.assert_both_sides_held_once(a)

    def test_a_merge_killed_part_way_and_then_canceled_holds_each_side_once(self):
        a = self.killed_part_way()
        git(a.layout.config, "merge", "--abort")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.pushed(self.FIRST).strip(), "Theirs x.")
        self.assert_both_sides_held_once(a)

    def test_a_merge_that_fails_part_way_through_its_conflicts_takes_back_what_it_recorded(self):
        a = self.three_conflicts()
        earlier = Held(a.layout).add("merge:" + self.FIRST, "merge-conflict", "An earlier conflict.", ["discard", "use-this"],
                                     {"ours": b"Earlier.\n"}, path=self.FIRST)
        with failing_command(lambda args: args == ["checkout", "--theirs", "--", self.SECOND], times=1):
            with self.assertRaises(gitops.GitError):
                a.sync()
        self.assert_no_merge(a)
        self.assertEqual(Held(a.layout).all(), [earlier])
        self.assertEqual(Held(a.layout).blob(earlier, "ours"), b"Earlier.\n")
        self.assertNotIn("kept:" + self.GONE, self.open_keys(a))

    def test_uninstall_waits_for_an_unfinished_merge(self):
        """The sync before an uninstall cannot carry an edit into the checkout, so no copy is removed."""
        a, _module = self.unfinished_merge()
        copy = a.path(".claude", "CLAUDE.md")
        a.write(copy, copy.read_text(encoding="utf-8").replace("Write plainly.", "Write plainly.\nA local line."))
        edited = copy.read_bytes()
        self.assertIn(b"A local line.", edited)
        code, out = self.cli(a, "uninstall", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("git merge --abort", out)
        self.assertIn("Nothing was removed", out)
        self.assertEqual(copy.read_bytes(), edited)

    def test_a_merge_that_fails_again_in_the_push_retry_does_not_blame_another_machine(self):
        a, _path = self.conflicting_manifests()
        with failing_command(lambda args: args == ["show", ":3:modules/work/module.toml"]):
            engine, report = a.sync()
        self.assertIn("history", alert_keys(engine))
        self.assertNotIn("push", alert_keys(engine))
        self.assertNotIn("keeps pushing", " ".join(report.errors))

    def unfinished_merge(self):
        """A merge left in the checkout with one file conflicted and others merged."""
        a = self.conflicting_sections()
        config = a.layout.config
        git(config, "commit", "-q", "-a", "-m", "ours")
        git(config, "fetch", "-q", "origin")
        gitops.run(config, "merge", "--no-edit", "-q", "origin/main", check=False, env=gitops.identity_env({}))
        self.assertTrue(merge_left(a))
        return a, config / "modules" / "work"

    def checkout_state(self, machine):
        """What a run could change in the checkout, and the config repo it pushes to."""
        config = machine.layout.config
        files = {p.relative_to(config).as_posix(): p.read_bytes() for p in (config / "modules").rglob("*") if p.is_file()}
        head = (config / ".git" / "MERGE_HEAD").read_bytes()
        return (git(config, "rev-parse", "HEAD"), git(config, "ls-files", "-s"), git(config, "for-each-ref"), files, head,
                git(self.remote, "rev-parse", "main"))

    def assert_asks_to_end_the_merge(self, machine, engine):
        message = next(alert["message"] for alert in engine.alerts.open() if alert["key"] == "unfinished-merge")
        for part in (str(machine.layout.config), "git commit", "git merge --abort", "If you did not start it, cancel it only if"):
            self.assertIn(part, message)

    def assert_left_alone(self, a):
        before, installed = self.checkout_state(a), a.read(".claude", "CLAUDE.md")
        for _sync in range(2):
            engine, report = a.sync()
            self.assert_asks_to_end_the_merge(a, engine)
            self.assertEqual(self.checkout_state(a), before)
            self.assertEqual(a.read(".claude", "CLAUDE.md"), installed)
            self.assertFalse(report.pushed)

    def test_a_sync_leaves_an_unfinished_merge_to_whoever_is_resolving_it(self):
        a, module = self.unfinished_merge()
        a.write(module / "sections" / "plain.md", "Resolved by hand.\n")
        git(a.layout.config, "add", "modules/work/sections/plain.md")
        git(a.layout.config, "rm", "-q", "-f", "modules/work/notes.md")
        a.write(module / "added.md", "Changed by hand.\n")
        git(a.layout.config, "add", "modules/work/added.md")
        self.assert_left_alone(a)
        git(a.layout.config, "merge", "--abort")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("unfinished-merge", alert_keys(engine))

    def test_a_merge_head_with_nothing_in_it_still_stops_the_sync(self):
        a, _module = self.unfinished_merge()
        (a.layout.config / ".git" / "MERGE_HEAD").write_bytes(b"")
        self.assert_left_alone(a)

    def test_commands_that_write_in_the_checkout_wait_for_an_unfinished_merge(self):
        a, module = self.unfinished_merge()
        a.write(a.layout.config / "modules" / "shared-memory" / "entries" / "old.md", "An old rule.\n")
        source = self.tmp / "extra.txt"
        source.write_text("Extra.\n", encoding="utf-8")
        entry = Held(a.layout).add("merge:modules/work/notes.md", "merge-conflict", "A conflict.", ["discard", "use-this"],
                                   {"ours": b"Mine.\n"}, path="modules/work/notes.md")
        record = RunRecord(a.layout)
        record.data["commits"].append(git(a.layout.config, "rev-parse", "HEAD").strip())
        record.save()
        before = self.checkout_state(a)
        commands = (("remember", "A new rule."), ("forget", "old"), ("add", str(source), "--module", "work"),
                    ("held", "resolve", entry["id"], "use-this"), ("undo", "--yes"))
        for command in commands:
            with self.subTest(command=command[0]):
                code, out = self.cli(a, *command)
                self.assertEqual(code, 1)
                self.assertIn("git merge --abort", out)
                self.assertEqual(self.checkout_state(a), before)
        self.assertIsNotNone(Held(a.layout).find(entry["id"]))

    def test_committing_never_concludes_an_unfinished_merge(self):
        a, _module = self.unfinished_merge()
        before = git(a.layout.config, "rev-parse", "HEAD")
        with a.env():
            Engine(a.layout).commit_local("Sync edits")
        self.assertEqual(git(a.layout.config, "rev-parse", "HEAD"), before)
        self.assertTrue(merge_left(a))

    def test_nothing_installs_or_pushes_while_its_own_merge_cannot_be_aborted(self):
        a = self.conflicting_sections()
        stuck = (["show", ":2:modules/work/sections/plain.md"], ["merge", "--abort"])
        with failing_command(lambda args: args in stuck):
            engine, report = a.sync()
        self.assertTrue(merge_left(a))
        self.assert_asks_to_end_the_merge(a, engine)
        self.assertFalse(report.pushed)
        installed = a.read(".claude", "CLAUDE.md")
        self.assertIn("Ours.", installed)
        self.assertNotIn("<<<<<<<", installed)
        self.assert_left_alone(a)  # Git works again, and the merge is now for a person to end.
        git(a.layout.config, "merge", "--abort")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_no_merge(a)
        self.assertNotIn("unfinished-merge", alert_keys(engine))
        self.assertIn("Theirs.", a.read(".claude", "CLAUDE.md"))

    def test_its_own_merge_is_aborted_when_git_cannot_list_the_conflicts(self):
        a = self.conflicting_sections()
        with during(Engine, "_merge_fetched", after_a_merge(lambda args: args[:1] == ["status"]), times=1) as fake:
            engine, report = a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assert_no_merge(a)
        self.assertNotIn("unfinished-merge", alert_keys(engine))


class CarriedEditReadTests(OwnEditCase):
    """A sync that wrote an edit to its source and then failed before it wrote the copies."""

    def fail_after_carrying(self, a):
        with during(Engine, "commit_local", reads_head, times=1):
            _engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))

    def assert_carried(self, a, source, text, *copies):
        for _sync in range(2):
            engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assertEqual(self.held(engine), [])
            for copy in copies:
                self.assertIn(text, a.read(*copy))
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertIn(text, (self.seed / source).read_text(encoding="utf-8"))

    def test_a_skill_edit_carried_before_a_failed_commit_is_not_held(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        self.edit_notes(a)
        self.fail_after_carrying(a)
        self.assert_carried(a, "modules/work/skills/notes/SKILL.md", "Local notes.",
                            (".claude", "skills", "notes", "SKILL.md"), (".agents", "skills", "notes", "SKILL.md"))

    def test_a_templated_skill_edit_carried_before_a_failed_commit_is_not_held(self):
        templated = NOTES + 'templates = ["SKILL.md"]\n'
        self.start(APPS, templated, extra={"modules/work/skills/notes/SKILL.md": SKILL + "Keep work in {{kit.projects}}.\n"})
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        path = a.path(".claude", "skills", "notes", "SKILL.md")
        a.write(path, path.read_text(encoding="utf-8") + "Edited here.\n")
        self.fail_after_carrying(a)
        self.assert_carried(a, "modules/work/skills/notes/SKILL.md", "Edited here.",
                            (".claude", "skills", "notes", "SKILL.md"), (".agents", "skills", "notes", "SKILL.md"))

    def test_a_subagent_edit_carried_before_a_failed_commit_is_not_held(self):
        self.start(APPS, AGENT, extra=AGENT_FILE)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        path = a.path(".claude", "agents", "helper.md")
        a.write(path, path.read_text(encoding="utf-8").replace("Help.", "Help a lot."))
        self.fail_after_carrying(a)
        self.assert_carried(a, "modules/work/agents/helper.md", "Help a lot.",
                            (".claude", "agents", "helper.md"), (".codex", "agents", "helper.toml"))

    def section(self):
        self.start(APPS, PLAIN)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        a.write(a.path(".claude", "CLAUDE.md"), a.read(".claude", "CLAUDE.md").replace("Write plainly.", "Write very plainly."))
        return a

    def test_a_section_edit_carried_before_a_failed_commit_is_not_held(self):
        a = self.section()
        self.fail_after_carrying(a)
        self.assert_carried(a, "modules/work/sections/plain.md", "Write very plainly.", (".claude", "CLAUDE.md"), (".codex", "AGENTS.md"))

    def test_an_edit_whose_own_version_was_not_recorded_either_is_not_held(self):
        a = self.section()
        with during(gitops, "commit_with_files", lambda args: args[:1] == ["write-tree"]):
            self.fail_after_carrying(a)
        for _sync in range(2):
            engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assertEqual(self.held(engine), [])
            self.assertIn("Write very plainly.", a.read(".codex", "AGENTS.md"))

    def test_only_a_source_holding_this_machines_edit_alone_counts_as_carried(self):
        """First an edit that was carried. Then a change that waits here and renders to the same Claude Code
        copy as a later edit, but also differs in lines only Codex shows, so that edit is held."""
        source = "Shared line.\n\n{{kit.only codex}}\nCodex old.\n{{kit.end}}\n"
        self.start(APPS, PLAIN, extra={"modules/work/sections/plain.md": source})
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        path = a.path(".claude", "CLAUDE.md")
        a.write(path, a.read(".claude", "CLAUDE.md").replace("Shared line.", "Shared line, edited."))
        self.fail_after_carrying(a)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.other({"modules/work/sections/plain.md": source.replace("Shared line.", "Shared line, again.").replace("Codex old.", "Codex new.")})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/plain")])
        a.write(path, a.read(".claude", "CLAUDE.md").replace("Shared line, edited.", "Shared line, again."))
        engine, _report = a.sync()
        self.assertIn(("edit", "work/plain"), self.held(engine))
        self.assertNotIn("Codex new.", a.read(".codex", "AGENTS.md"))

    def test_a_deletion_followed_by_a_failed_commit_is_not_asked_about_as_incoming(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        remove_tree(a.path(".claude", "skills", "notes"))
        self.fail_after_carrying(a)
        for _sync in range(2):
            engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assertEqual(self.held(engine), [])
            for folder in FOLDERS:
                self.assertFalse(a.path(folder, "skills", "notes", "SKILL.md").exists())
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertFalse((self.seed / "modules" / "work" / "skills" / "notes" / "SKILL.md").exists())


class StoppedRunTests(OwnEditCase):
    def test_nothing_later_installs_when_head_cannot_be_read_in_the_first_install(self):
        self.start(APPS, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.other({"modules/work/sections/plain.md": "Newer text.\n"})
        with during(Engine, "install", reads_head, times=1):
            engine, report = a.sync()
        self.assertIn("keeps everything as installed", " ".join(report.errors))
        self.assertIn("history", alert_keys(engine))
        self.assertNotIn("Newer text.", a.read(".claude", "CLAUDE.md"))
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Newer text.", a.read(".claude", "CLAUDE.md"))

    def test_a_run_that_cannot_list_the_remotes_says_so(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        self.edit_notes(a)
        before = git(self.remote, "rev-parse", "main")
        with failing_command(lambda args: args[:1] == ["remote"]):
            engine, report = a.sync()
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertIn("history", alert_keys(engine))
        self.assertEqual(git(self.remote, "rev-parse", "main"), before)
        _engine, report = a.sync()
        self.assertTrue(report.pushed)

    def test_nothing_is_pushed_when_git_cannot_compare_the_commits_or_name_the_branch(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        self.edit_notes(a)
        before = git(self.remote, "rev-parse", "main")
        for command in ("merge-base", "symbolic-ref"):
            with self.subTest(command=command), during(Engine, "push", lambda args: args[:1] == [command]):
                engine, report = a.sync()
                self.assertIn("nothing was pushed", " ".join(report.errors))
                self.assertNotIn("push", alert_keys(engine))
                self.assertEqual(git(self.remote, "rev-parse", "main"), before)
        _engine, report = a.sync()
        self.assertTrue(report.pushed)

    def test_a_damaged_branch_stops_the_sync_and_removes_nothing(self):
        self.start(APPS, NOTES, extra={"modules/work/odd/old.md": "mentions zebrafruit\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        (a.layout.root / "blocklist.txt").write_text("zebrafruit\n", encoding="utf-8")  # A term added since.
        ref = a.layout.config / ".git" / "refs" / "heads" / "main"
        committed = ref.read_bytes()
        ref.write_bytes(b"")
        engine, report = a.sync()
        self.assertIn("damaged", " ".join(report.errors))
        self.assertIn("history", alert_keys(engine))
        self.assertTrue((a.layout.config / "modules" / "work" / "odd" / "old.md").is_file())
        self.assertEqual(ref.read_bytes(), b"")
        ref.write_bytes(committed)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("history", alert_keys(engine))


class StagedByHandTests(OwnEditCase):
    """Changes staged in the checkout with git, such as `git mv` and `git rm`."""
    TEXT = "".join(f"line {number}\n" for number in range(20))
    OLD, NEW = "modules/work/odd/old.md", "modules/work/odd/new.md"

    def staged(self):
        self.start(APPS, NOTES, extra={self.OLD: self.TEXT})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        return a, a.layout.config

    def pushed_files(self):
        return git(self.remote, "ls-tree", "-r", "--name-only", "main").splitlines()

    def assert_clean(self, a):
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        return engine

    def test_a_rename_staged_by_hand_is_committed_and_pushed(self):
        a, config = self.staged()
        git(config, "mv", self.OLD, self.NEW)
        a.write(config / self.NEW, self.TEXT + "changed since\n")  # Staged as a rename, with a later change.
        self.assert_clean(a)
        self.assertIn(self.NEW, self.pushed_files())
        self.assertNotIn(self.OLD, self.pushed_files())
        self.assertIn("changed since", git(self.remote, "show", "main:" + self.NEW))

    def test_a_deletion_staged_by_hand_is_committed_and_pushed(self):
        a, config = self.staged()
        git(config, "rm", "-q", self.OLD)
        self.assert_clean(a)
        self.assertNotIn(self.OLD, self.pushed_files())

    def test_a_staged_rename_that_fails_the_checks_is_undone_whole(self):
        a, config = self.staged()
        git(config, "mv", self.OLD, self.NEW)
        token = "ghp_" + "a1B2c3D4" * 5
        a.write(config / self.NEW, self.TEXT + f"token {token}\n")
        git(config, "add", self.NEW)
        engine = self.assert_clean_after_holding(a)
        self.assertEqual((config / self.OLD).read_text(encoding="utf-8"), self.TEXT)
        self.assertFalse((config / self.NEW).exists())
        self.assertIn(self.OLD, self.pushed_files())
        self.assertNotIn(self.NEW, self.pushed_files())
        entry = next(e for e in engine.held.all() if e.get("path") == self.NEW)
        self.assertIn(token.encode("utf-8"), engine.held.blob(entry, "ours"))
        self.assertRegex(entry["summary"], r"[^.]\. Its rename from " + self.OLD + r" was undone\.$")

    def assert_clean_after_holding(self, a):
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        return self.assert_clean(a)

    def test_setting_aside_reads_both_paths_of_a_staged_rename(self):
        a, config = self.staged()
        git(config, "mv", self.OLD, self.NEW)
        with a.env():
            engine = Engine(a.layout)
            engine._set_aside_uncommitted()
        self.assertEqual(sorted(e["path"] for e in engine.held.all()), [self.NEW, self.OLD])


class StderrTests(OwnEditCase):
    """Git writes to stderr, here its trace, while the tool reads its answers."""
    SECTION, ODD = "modules/work/sections/plain.md", "modules/work/odd/x.md"
    SKILL_FILE = "modules/work/skills/notes/SKILL.md"

    def answers(self, head):
        return (gitops.head(self.seed), gitops.rev(self.seed, "HEAD"), gitops.rev(self.seed, "origin/nothing"),
                gitops.branch(self.seed), gitops.upstream(self.seed), gitops.has_remote(self.seed),
                gitops.is_ancestor(self.seed, head, head), gitops.show(self.seed, head, "kit.toml"),
                gitops.show(self.seed, head, "modules/work/nothing.md"), gitops.ls_tree(self.seed, head, "modules/work/skills/notes"),
                gitops.status_entries(self.seed), gitops.merge_file(b"a\nb\nc\n", b"a\nb\nc\n", b"a\nb\nC\n"))

    def test_trace_lines_stay_out_of_every_answer(self):
        self.start(APPS, NOTES)
        head = git(self.seed, "rev-parse", "HEAD").strip()
        (self.seed / "untracked.txt").write_bytes(b"New.\n")
        quiet = self.answers(head)
        self.assertEqual(quiet[0], head)
        self.assertEqual(quiet[-1], b"a\nb\nC\n")
        with tracing():
            self.assertEqual(self.answers(head), quiet)
            made = gitops.commit_with_files(self.seed, head, {"modules/work/new.md": (b"New.\n", "100644")}, "a version", IDENTITY)
            self.assertRegex(made, r"^[0-9a-f]{40}$")
            self.assertEqual(gitops.show(self.seed, made, "modules/work/new.md"), b"New.\n")

    def test_a_tool_version_unpacks_while_git_traces(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        git(None, "clone", "-q", "--bare", str(self.remote), str(a.layout.tool_repo))
        head = git(self.seed, "rev-parse", "HEAD").strip()
        expected = gitops.show(self.seed, head, "kit.toml")
        a.layout.tool.mkdir(parents=True, exist_ok=True)
        with tracing():
            version = selfupdate.install_version(a.layout, head)
        self.assertEqual((version / "kit.toml").read_bytes(), expected)

    def test_a_refused_push_and_a_failed_command_still_show_gits_messages(self):
        self.start(APPS, NOTES)
        late = self.tmp / "late"
        git(None, "clone", "-q", str(self.remote), str(late))
        self.other({self.ODD: "First.\n"})
        (late / "late.txt").write_bytes(b"Late.\n")
        git(late, "add", "-A")
        git(late, "commit", "-q", "-m", "late")
        with tracing():
            self.assertFalse(gitops.push(late))  # Git says why it refused on stderr only.
            with self.assertRaises(gitops.GitError) as caught:
                gitops.run(late, "checkout", "-q", "no-such-branch")
            self.assertIn("no-such-branch", caught.exception.output)
            self.assertIn("did not match", caught.exception.output)
            self.assertEqual(gitops.head(late), git(late, "rev-parse", "HEAD").splitlines()[-1].strip())

    def test_a_sync_while_git_traces_installs_and_holds_exact_bytes(self):
        """A pinned skill is installed from the config repo's history, and a conflict's held side is read from Git."""
        self.start(APPS, NOTES, PLAIN, extra={self.ODD: "Base.\n"})
        pinned = git(self.seed, "rev-parse", "HEAD").strip()
        skill = gitops.show(self.seed, pinned, self.SKILL_FILE)
        self.other({self.SKILL_FILE: EDITED, self.SECTION: "Write in a new way.\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.write_machine(dict(a.machine_data(), overrides={"work/notes": {"kind": "pin", "commit": pinned}}))
        self.other({self.ODD: "Theirs.\n"})
        (a.layout.config / self.ODD).write_bytes(b"Ours.\n")
        with tracing():
            engine, report = a.sync()
        self.assertEqual(report.errors, [])
        for folder in FOLDERS:
            self.assertEqual(a.path(folder, "skills", "notes", "SKILL.md").read_bytes(), skill)
        installed = a.read(".claude", "CLAUDE.md")
        self.assertIn("Write in a new way.", installed)
        self.assertNotIn("trace:", installed)
        entry = next(e for e in engine.held.all() if e["kind"] == "merge-conflict")
        self.assertEqual(engine.held.blob(entry, "ours"), b"Ours.\n")
        self.assertEqual(git(self.remote, "show", "main:" + self.ODD), git(self.seed, "show", "HEAD:" + self.ODD))
        self.assertTrue(report.pushed)

    def test_doctor_judges_a_dispatcher_by_its_answer_alone(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.layout.launcher.write_text("import sys\nsys.stderr.write('a warning\\n')\nsys.stdout.write('{}')\nsys.exit(int(sys.argv[-1] == 'stop'))\n", encoding="utf-8")
        with a.env():
            self.assertEqual(commands._dry_dispatch(a.layout, "antigravity", "session_start"), (0, "{}"))
            code, said = commands._dry_dispatch(a.layout, "antigravity", "stop")
        self.assertEqual(code, 1)
        self.assertIn("a warning", said)


class ToolReadTests(FieldsCase):
    def setUp(self):
        super().setUp()
        self.start(APPS, NOTES)
        self.a = self.machine("a", apps=("claude",))
        git(None, "init", "-q", "--bare", "-b", "main", str(self.a.layout.tool_repo))

    def test_install_and_setup_show_gits_error_when_the_tool_version_cannot_be_named(self):
        for command in (("install",), ("setup", "init")):
            with self.subTest(command=command), failing_command(names_commit):
                code, out = self.cli(self.a, *command)
                self.assertEqual(code, 1)
                self.assertIn("simulated failure", out)

    def test_the_long_offline_alert_does_not_claim_the_repository_was_not_reached(self):
        from agent_kit_sync.cli import _one_run
        state = self.a.layout.state
        state.mkdir(parents=True, exist_ok=True)
        (state / "tool-offline").write_text("19")
        args = SimpleNamespace(offline=False, quiet_wait=False, background=True)
        with self.a.env(), mock.patch("agent_kit_sync.selfupdate.update", return_value=("offline", "simulated failure")), \
                mock.patch("agent_kit_sync.register.register", return_value={}), mock.patch("agent_kit_sync.codex_trust.settle"), \
                mock.patch("agent_kit_sync.notify.notify"):
            _one_run(args, self.a.layout)
        message = next(alert["message"] for alert in Alerts(self.a.layout).open() if alert["key"] == "tool-update")
        self.assertIn("could not check its own repository", message)


class ResolvedAsItGoesTests(OwnEditCase):
    """A sync killed while it resolves conflicts leaves a merge a person can finish by hand, either way."""

    SKILL, LAST = "modules/work/skills/notes/SKILL.md", "modules/work/z.md"
    GONE, FIRST, SECOND = MergeReadTests.GONE, MergeReadTests.FIRST, MergeReadTests.SECOND
    three_conflicts, held_sides, open_keys, pushed = (MergeReadTests.three_conflicts, MergeReadTests.held_sides,
                                                      MergeReadTests.open_keys, MergeReadTests.pushed)

    def removed_skill_then_a_conflict(self):
        """This machine edited a skill another machine removed, and a file that sorts after the skill."""
        self.start(APPS, NOTES, PLAIN, extra={self.LAST: "Base.\n"})
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        git(self.seed, "rm", "-q", "-r", "modules/work/skills/notes")
        self.change(APPS, PLAIN, extra={self.LAST: "Theirs.\n"}, message="another machine removes the skill")
        a.write(a.layout.config / self.LAST, "Ours.\n")
        self.edit_notes(a)
        return a

    @contextmanager
    def killed_at(self, command):
        def killed(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[:1] == ["git"] and _subcommand(cmd) == command:
                raise Killed()
            return REAL_RUN(cmd, *args, **kwargs)

        with mock.patch("agent_kit_sync.processes.run", killed), mock.patch.object(Engine, "_abort_own_merge", lambda engine: False):
            with self.assertRaises(Killed):
                yield

    def entries_of(self, machine):
        manifest = (machine.layout.config / "modules" / "work" / "module.toml").read_text(encoding="utf-8")
        return {entry["name"] for array in ("sections", "skills", "agents") for entry in toml.loads(manifest).get(array, [])}

    def finish_by_hand(self, machine, side="--theirs", path=None):
        config = machine.layout.config
        git(config, "checkout", side, "--", path or self.LAST)
        git(config, "add", "-A")
        git(config, "commit", "-q", "--no-edit")

    def test_a_kept_files_entry_is_there_when_a_killed_merge_is_finished_by_hand(self):
        a = self.removed_skill_then_a_conflict()
        with self.killed_at(["checkout", "--theirs", "--", self.LAST]):
            a.sync()
        self.assertIn("kept:" + self.SKILL, self.open_keys(a))
        self.finish_by_hand(a)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("notes", self.entries_of(a))
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))
        self.assert_edit_installed(a)

    def test_canceling_such_a_merge_or_a_failed_one_undoes_the_entry_too(self):
        a = self.removed_skill_then_a_conflict()
        with self.killed_at(["checkout", "--theirs", "--", self.LAST]):
            a.sync()
        git(a.layout.config, "merge", "--abort")
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        with failing_command(lambda args: args == ["checkout", "--theirs", "--", self.LAST], times=1):
            with self.assertRaises(gitops.GitError):
                a.sync()
        self.assertFalse(merge_left(a))
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))

    def test_a_failure_to_stage_a_restored_entry_leaves_nothing_that_stops_the_abort(self):
        a = self.removed_skill_then_a_conflict()

        def stages_it(args):
            if args[:2] != ["add", "--"] or "modules/work/module.toml" not in args:
                return False
            time.sleep(1.1)  # So an earlier content written back has a later timestamp than the merge's.
            return True

        with failing_command(stages_it, times=1) as fake:
            with self.assertRaises(gitops.GitError):
                a.sync()
        self.assertEqual(fake.failed, 1)
        self.assertFalse(merge_left(a))
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))

    def test_a_kept_file_that_sorts_before_a_conflicted_manifest_never_commits_its_markers(self):
        helper = {"modules/work/agents/helper.md": "---\nname: helper\ndescription: Helps\n---\nHelp.\n"}
        ours = '[[sections]]\nname = "ours"\nfile = "sections/plain.md"\n'
        theirs = '[[sections]]\nname = "theirs"\nfile = "sections/plain.md"\n'
        self.start(APPS, NOTES, AGENT, extra=helper)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        git(self.seed, "rm", "-q", "modules/work/agents/helper.md")
        self.change(APPS, NOTES, theirs, message="another machine replaces the subagent")
        config = a.layout.config
        a.write(config / "modules" / "work" / "agents" / "helper.md", "---\nname: helper\ndescription: Helps\n---\nHelp more.\n")
        manifest = config / "modules" / "work" / "module.toml"
        a.write(manifest, manifest.read_text(encoding="utf-8") + ours)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entries_of(a), {"notes", "helper", "ours", "theirs"})
        self.assertNotIn("<<<<<<<", self.pushed("modules/work/module.toml"))

    def test_the_held_entry_of_the_file_being_resolved_is_true_whichever_side_is_kept(self):
        for side, kept in (("--ours", "Ours y."), ("--theirs", "Theirs y.")):
            with self.subTest(side=side):
                if side == "--theirs":
                    self.tearDown()
                    self.setUp()
                a = self.three_conflicts()
                with self.killed_at(["checkout", "--theirs", "--", self.SECOND]):
                    a.sync()
                self.finish_by_hand(a, side, self.SECOND)
                _engine, report = a.sync()
                self.assertEqual(report.errors, [])
                self.assertEqual(self.pushed(self.SECOND).strip(), kept)
                entry = next(e for e in Held(a.layout).all() if e.get("path") == self.SECOND)
                self.assertNotIn("version was kept", entry["summary"])
                self.assertIn("is saved here", entry["summary"])
                self.assertEqual(Held(a.layout).blob(entry, "ours").strip(), b"Ours y.")
                out = io.StringIO()
                with a.env(), redirect_stdout(out):
                    self.assertEqual(resolve(a.layout, entry["id"], "discard"), 0)
                self.assertNotIn("other machine's version", out.getvalue())
                self.assertEqual((a.layout.config / self.SECOND).read_text(encoding="utf-8").strip(), kept)

    def test_the_alert_for_a_kept_file_being_resolved_is_true_if_a_person_deletes_it(self):
        a = self.three_conflicts()
        with self.killed_at(["checkout", "--ours", "--", self.GONE]):
            a.sync()
        message = next(alert["message"] for alert in Alerts(a.layout).open() if alert["key"] == "kept:" + self.GONE)
        self.assertNotIn("was kept", message)


class ToolOriginReadTests(FieldsCase):
    def install_tool(self):
        a = self.machine("a", apps=("claude",))
        with a.env():
            return a, commands.ensure_tool(a.layout, None)

    def test_a_failed_read_of_the_tools_origin_stops_with_gits_error(self):
        for matches in (lambda args: args[:1] == ["remote"] and "get-url" in args, lambda args: args == ["remote"]):
            with self.subTest():
                a = self.machine("a%d" % len(list(self.tmp.iterdir())), apps=("claude",))
                with a.env(), failing_command(matches) as fake:
                    with self.assertRaises(gitops.GitReadError) as caught:
                        commands.ensure_tool(a.layout, None)
                self.assertEqual(fake.failed, 1)
                self.assertIn("simulated failure", str(caught.exception))
                self.assertFalse(a.layout.tool_repo.exists())  # Nothing is left to follow the wrong place.

    def test_a_source_with_no_origin_is_followed_itself(self):
        real = gitops.has_remote
        source = Path(commands.__file__).resolve().parents[1]
        with mock.patch("agent_kit_sync.gitops.has_remote", lambda repo, name="origin": False if repo == source else real(repo, name)):
            a, name = self.install_tool()
        self.assertEqual(git(a.layout.tool_repo, "remote", "get-url", "origin").strip().replace("\\", "/"), source.as_posix())


class HandFinishedMergeTests(OwnEditCase):
    """A sync killed during its merge, wherever it was, and a person who finishes that merge keeping a
    file one side deleted: the next sync gives the file its module.toml entry back, so the item stays."""

    SKILL, LAST = ResolvedAsItGoesTests.SKILL, ResolvedAsItGoesTests.LAST
    removed_skill_then_a_conflict, killed_at, entries_of, finish_by_hand, pushed = (
        ResolvedAsItGoesTests.removed_skill_then_a_conflict, ResolvedAsItGoesTests.killed_at,
        ResolvedAsItGoesTests.entries_of, ResolvedAsItGoesTests.finish_by_hand, MergeReadTests.pushed)

    @contextmanager
    def killed_once_merged(self):
        """The process ends right after Git stops its merge on conflicts, before any of them is resolved."""
        with mock.patch.object(Engine, "_resolve_conflicts", side_effect=Killed()), mock.patch.object(Engine, "_abort_own_merge", lambda engine: False):
            with self.assertRaises(Killed):
                yield

    def record(self, machine):
        return machine.layout.state / "merge.json"

    def killed_then_kept(self, kill):
        a = self.removed_skill_then_a_conflict()
        with kill:
            a.sync()
        self.assertTrue(merge_left(a))
        self.finish_by_hand(a)
        self.assertEqual(self.entries_of(a), {"plain"})  # Git's merge took the entry out with the other side.
        return a

    def assert_kept(self, a):
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.removed, [])
        self.assertIn("notes", self.entries_of(a))
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))
        self.assert_edit_installed(a)
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        self.assertFalse(self.record(a).exists())
        head = git(self.remote, "rev-parse", "main")
        _engine, report = a.sync()
        self.assertEqual((report.errors, report.removed), ([], []))
        self.assertEqual(git(self.remote, "rev-parse", "main"), head)

    def test_a_sync_killed_before_the_kept_files_checkout(self):
        a = self.killed_then_kept(self.killed_at(["checkout", "--ours", "--", self.SKILL]))
        self.assert_kept(a)
        message = next(alert["message"] for alert in Alerts(a.layout).open() if alert["key"] == "kept:" + self.SKILL)
        self.assertIn("added back", message)

    def test_a_sync_killed_before_it_resolved_anything(self):
        a = self.killed_then_kept(self.killed_once_merged())
        self.assertNotIn("kept:" + self.SKILL, [alert["key"] for alert in Alerts(a.layout).open()])
        self.assert_kept(a)
        self.assertIn("kept:" + self.SKILL, [alert["key"] for alert in Alerts(a.layout).open()])

    def test_a_file_this_machine_deleted_and_the_person_keeps(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        theirs = (self.seed / self.SKILL).read_text(encoding="utf-8").replace("Take notes.", "Another machine's notes.")
        self.other({self.SKILL: theirs})
        config = a.layout.config
        git(config, "rm", "-q", "-r", "modules/work/skills/notes")
        a.write(config / "modules" / "work" / "module.toml", APPS + PLAIN)
        with self.killed_once_merged():
            a.sync()
        git(config, "add", "--", self.SKILL)
        git(config, "commit", "-q", "--no-edit")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("notes", self.entries_of(a))
        self.assertIn('name = "notes"', self.pushed("modules/work/module.toml"))
        self.assert_edit_installed(a, "Another machine's notes.")

    def test_a_file_the_person_deletes_instead_gets_no_entry(self):
        a = self.removed_skill_then_a_conflict()
        with self.killed_once_merged():
            a.sync()
        git(a.layout.config, "rm", "-q", "-f", "--", self.SKILL)
        self.finish_by_hand(a)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("notes", self.entries_of(a))
        self.assertFalse(a.path(".claude", "skills", "notes", "SKILL.md").exists())
        self.assertFalse(self.record(a).exists())

    def test_a_merge_the_person_cancels_is_forgotten(self):
        a = self.removed_skill_then_a_conflict()
        with self.killed_once_merged():
            a.sync()
        git(a.layout.config, "merge", "--abort")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("notes", self.entries_of(a))
        self.assertFalse(self.record(a).exists())

    def test_a_removal_made_after_the_hand_finished_merge_was_checked_stays(self):
        a = self.killed_then_kept(self.killed_once_merged())
        a.sync()
        config = a.layout.config
        a.write(config / "modules" / "work" / "module.toml", APPS + PLAIN)
        for _sync in range(2):
            _engine, report = a.sync()
            self.assertEqual(report.errors, [])
        self.assertNotIn("notes", self.entries_of(a))

    def test_a_check_git_cannot_read_removes_nothing_and_is_made_again(self):
        a = self.killed_then_kept(self.killed_once_merged())
        copy = a.path(".claude", "skills", "notes", "SKILL.md")
        before, head = copy.read_bytes(), git(a.layout.config, "rev-parse", "HEAD")
        with failing_command(lambda args: args[:1] == ["diff"] and "--name-status" in args) as fake:
            _engine, report = a.sync()
        self.assertGreater(fake.failed, 0)
        self.assertIn("simulated failure", " ".join(report.errors))
        self.assertEqual((copy.read_bytes(), git(a.layout.config, "rev-parse", "HEAD")), (before, head))
        self.assertTrue(self.record(a).exists())
        self.assert_kept(a)

    def test_a_manifest_committed_unreadable_is_checked_once_it_is_corrected(self):
        a = self.removed_skill_then_a_conflict()
        with self.killed_once_merged():
            a.sync()
        manifest = a.layout.config / "modules" / "work" / "module.toml"
        good = manifest.read_bytes()
        manifest.write_bytes(b"not toml [\n")
        self.finish_by_hand(a)
        a.sync()
        self.assertTrue(self.record(a).exists())
        manifest.write_bytes(good)
        self.assert_kept(a)
