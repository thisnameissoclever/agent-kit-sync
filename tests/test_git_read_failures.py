"""A failed Git read is never taken for a missing file or commit.

When Git cannot read a commit's name, a file, or a folder listing, because it could not start or
stopped with an error, the tool shows Git's own error and keeps what this machine installed. Only a
path or revision the repository truly lacks reads as missing. Git is made to fail here by replacing
the process it would start with a result that exits 128, as Git does when it runs out of memory.
"""

import io
import subprocess
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

from support import git
from test_module_fields import ALL_APPLY, CODE_ASKS, HOOK, NOTES, PLAIN, TOOLING, FieldsCase
from test_own_edits import APPS, ASK_OUT, CODE_EDIT, EDITED, FOLDERS, SCRIPT, SKILL, OwnEditCase

from agent_kit_sync import gitops, processes, testing, toml
from agent_kit_sync.engine import Engine
from agent_kit_sync.plan import Planner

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

    def conflicting_sections(self, rename=False):
        moved = "Moved by the other machine.\n"
        self.start(APPS, PLAIN, extra=dict({"modules/work/notes.md": "1\n2\n3\n4\n5\n6\n7\n8\n"}, **({"modules/work/old-name.md": moved} if rename else {})))
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        theirs = {"modules/work/sections/plain.md": "Theirs.\n", "modules/work/notes.md": "1\n2\n3\n4\n5\n6\n7\nTheirs.\n", "modules/work/added.md": "Added.\n"}
        if rename:
            theirs["modules/work/new-name.md"] = moved
        self.other(theirs, remove=("modules/work/old-name.md",) if rename else ())
        a.write(a.layout.config / "modules" / "work" / "sections" / "plain.md", "Ours.\n")
        return a

    def test_a_merge_that_cannot_be_committed_is_aborted_and_records_nothing(self):
        a = self.conflicting_sections()
        with failing_command(lambda args: args[:1] == ["commit"] and "--no-edit" in args, times=1):
            with self.assertRaises(gitops.GitError):
                a.sync()
        self.assert_no_merge(a)
        from agent_kit_sync.state import Held
        self.assertEqual([e for e in Held(a.layout).all() if e["kind"] == "merge-conflict"], [])
        engine, _report = a.sync()
        self.assertEqual(len([e for e in engine.held.all() if e["kind"] == "merge-conflict"]), 1)

    def unfinished_merge(self, rename=False):
        """A merge left in the checkout with one file conflicted and others merged."""
        a = self.conflicting_sections(rename)
        config = a.layout.config
        git(config, "commit", "-q", "-a", "-m", "ours")
        git(config, "fetch", "-q", "origin")
        gitops.run(config, "merge", "--no-edit", "-q", "origin/main", check=False, env=gitops.identity_env({}))
        self.assertTrue(merge_left(a))
        return a, config / "modules" / "work"

    def test_an_unfinished_merge_that_renamed_a_file_is_aborted(self):
        """Git lists a rename as two records, the new path and then the earlier one on its own."""
        a, module = self.unfinished_merge(rename=True)
        self.assertTrue(any(entry.startswith("R") for entry in gitops.status_porcelain(a.layout.config)))
        a.write(module / "new-name.md", "Changed after Git renamed it.\n")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_no_merge(a)
        self.assertIn("Changed after Git renamed it.\n", self.saved_from_merge(engine))
        self.assertEqual(self.pushed("modules/work/new-name.md"), "Moved by the other machine.\n")

    def test_committing_never_concludes_an_unfinished_merge(self):
        a, _module = self.unfinished_merge()
        before = git(a.layout.config, "rev-parse", "HEAD")
        with a.env():
            Engine(a.layout).commit_local("Sync edits")
        self.assertEqual(git(a.layout.config, "rev-parse", "HEAD"), before)
        self.assertTrue(merge_left(a))

    def test_a_sync_aborts_an_unfinished_merge_and_saves_what_neither_side_has(self):
        a, module = self.unfinished_merge()
        a.write(module / "sections" / "plain.md", "Resolved by hand.\n")
        a.write(module / "notes.md", "Changed after Git merged it.\n")
        a.write(module / "added.md", "Changed after Git added it.\n")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_no_merge(a)
        saved = self.saved_from_merge(engine)
        for text in ("Resolved by hand.\n", "Changed after Git merged it.\n", "Changed after Git added it.\n"):
            self.assertEqual(saved[text], ["discard", "use-this"])
        # The tool's own merge then runs: both commits survive, and no conflict marker is ever committed.
        self.assertEqual(self.pushed("modules/work/sections/plain.md"), "Theirs.\n")
        self.assertTrue(any(e["kind"] == "merge-conflict" for e in engine.held.all()))

    def test_a_sync_changes_nothing_while_an_unfinished_merge_cannot_be_aborted(self):
        a, _module = self.unfinished_merge()
        before = git(a.layout.config, "rev-parse", "HEAD")
        installed = a.read(".claude", "CLAUDE.md")
        with failing_command(lambda args: args == ["merge", "--abort"]):
            engine, report = a.sync()
        self.assertIn("could not end the unfinished merge", " ".join(report.errors))
        self.assertIn("unfinished-merge", alert_keys(engine))
        self.assertEqual(git(a.layout.config, "rev-parse", "HEAD"), before)
        self.assertEqual(a.read(".claude", "CLAUDE.md"), installed)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("unfinished-merge", alert_keys(engine))
        marked = [choices for text, choices in self.saved_from_merge(engine).items() if "<<<<<<<" in text]
        self.assertEqual(marked, [["discard"]])  # Saved, and never offered back to be committed.

    @staticmethod
    def saved_from_merge(engine) -> dict:
        """Each file saved from an aborted merge, with the choices offered for it."""
        return {Path(e["files"]["ours"]).read_text(encoding="utf-8"): e["choices"] for e in engine.held.all() if e.get("key", "").startswith("unfinished-merge:")}

    def test_nothing_installs_from_a_merge_that_fails_and_cannot_be_aborted(self):
        a = self.conflicting_sections()
        stuck = (["show", ":2:modules/work/sections/plain.md"], ["merge", "--abort"])
        with failing_command(lambda args: args in stuck):
            _engine, report = a.sync()
        self.assertTrue(merge_left(a))
        self.assertIn("is unfinished", " ".join(report.errors))
        installed = a.read(".claude", "CLAUDE.md")
        self.assertIn("Ours.", installed)
        self.assertNotIn("<<<<<<<", installed)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_no_merge(a)
        self.assertIn("Theirs.", a.read(".claude", "CLAUDE.md"))
