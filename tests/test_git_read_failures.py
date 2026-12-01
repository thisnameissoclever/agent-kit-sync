"""A failed Git read is never taken for a missing file.

When Git cannot read a file or a folder listing from a commit, because it could not start or stopped
with an error, the tool shows Git's own error and keeps what this machine installed. Only a path the
commit truly lacks reads as missing. Git is made to fail here by replacing the process it would
start with a result that exits 128, as Git does when it runs out of memory.
"""

import io
import subprocess
from contextlib import redirect_stdout
from unittest import mock

from support import git
from test_module_fields import ALL_APPLY, CODE_ASKS, HOOK, NOTES, PLAIN, FieldsCase
from test_own_edits import APPS, ASK_OUT, CODE_EDIT, FOLDERS, SCRIPT, SKILL, OwnEditCase

from agent_kit_sync import gitops, processes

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
