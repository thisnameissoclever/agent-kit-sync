"""Time limits leave room for a busy computer, and a run past one is reported as what happened.

Every child process here is mocked, so no test starts one or waits.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import ROOT, as_home  # noqa: F401 -- ROOT puts the package on the path.
from agent_kit_sync import cli, codex_trust, commands, gitops, keychain, placement, project_skills, register, setup, vault
from agent_kit_sync.engine import Engine
from agent_kit_sync.fsutil import sha256
from agent_kit_sync.paths import Layout
from agent_kit_sync.state import Alerts

SLOW = 90        # What a Git call can take on a busy computer.
REPO = Path("some") / "checkout"


def slow_git(cmd, **kwargs):
    """A Git that answers after SLOW seconds, so it runs past any limit that does not leave room for that."""
    if kwargs["timeout"] < SLOW + 30:
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    return subprocess.CompletedProcess(cmd, 0, b"answer\n", b"")


def stalled(word):
    """A Git whose `word` command never answers, while every other command does."""
    def run(cmd, **kwargs):
        if word in cmd:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    return run


class GitTimeLimits(unittest.TestCase):
    def setUp(self):
        # A fetch looks up core.sshCommand only when the environment does not name the command.
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("GIT_SSH_COMMAND", None)

    def test_a_slow_local_call_succeeds(self):
        with mock.patch.object(gitops.processes, "run", side_effect=slow_git):
            self.assertEqual(gitops.out(REPO, "status"), "answer")

    def test_a_slow_network_call_succeeds(self):
        with mock.patch.object(gitops.processes, "run", side_effect=slow_git):
            result = gitops.run(REPO, "fetch", "origin", timeout=gitops.NETWORK_TIMEOUT)
        self.assertEqual(result.returncode, 0)

    def test_a_timeout_names_the_seconds_and_the_folder(self):
        with mock.patch.object(gitops.processes, "run", side_effect=stalled("status")):
            with self.assertRaises(gitops.GitError) as caught:
                gitops.run(REPO, "status")
        self.assertEqual(caught.exception.output, f"timed out after {gitops.LOCAL_TIMEOUT} seconds in {REPO}")

    def test_a_timeout_without_a_folder_names_none(self):
        with mock.patch.object(gitops.processes, "run", side_effect=stalled("clone")):
            with self.assertRaises(gitops.GitError) as caught:
                gitops.run(None, "clone", "source", "target", timeout=gitops.NETWORK_TIMEOUT)
        self.assertEqual(caught.exception.output, f"timed out after {gitops.NETWORK_TIMEOUT} seconds")

    def test_a_timeout_of_the_ssh_command_lookup_is_a_git_error(self):
        with mock.patch.object(gitops.processes, "run", side_effect=stalled("core.sshCommand")):
            with self.assertRaises(gitops.GitError) as caught:
                gitops.run(REPO, "fetch", "origin", timeout=gitops.NETWORK_TIMEOUT)
        self.assertIn("core.sshCommand", str(caught.exception))
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds in {REPO}", str(caught.exception))

    def test_an_origin_read_that_times_out_names_the_folder_and_the_limit(self):
        with mock.patch.object(gitops.processes, "run", side_effect=stalled("get-url")):
            with self.assertRaises(ValueError) as caught:
                project_skills._origin(REPO)
        message = str(caught.exception)
        self.assertTrue(message.startswith(f"cannot read project origin of {REPO}. "), message)
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds in {REPO}", message)
        self.assertTrue(message.endswith("The next sync tries again."), message)
        # Git's own output can quote the remote's address, so no traceback leads back to it.
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)


class GitFailureReasons(unittest.TestCase):
    """What Git failing is recorded as, and that a later answer leaves no reason behind."""

    root = Path(os.path.abspath(REPO))
    path = root / ".agents" / "skills" / "sample" / "SKILL.md"

    def test_an_answer_after_a_failure_leaves_no_reason(self):
        for name, stalled_word, ask in (("tracked", "ls-files", project_skills.tracked),
                                        ("ignored", "check-ignore", project_skills.ignored)):
            with self.subTest(name=name):
                cache = {}
                with mock.patch.object(gitops.processes, "run", side_effect=stalled(stalled_word)):
                    self.assertIsNone(ask(self.root, self.path, cache))
                self.assertIn("timed out after", project_skills.failure(cache, self.root, self.path))
                cache.pop(self.root, None)   # The next question reads the listing again.
                with mock.patch.object(gitops.processes, "run", side_effect=stalled("nothing")):
                    self.assertIsNotNone(ask(self.root, self.path, cache))
                self.assertIsNone(project_skills.failure(cache, self.root, self.path))

    def test_an_unwritable_exclude_file_is_not_blamed_on_an_earlier_git_failure(self):
        cache = {}
        with mock.patch.object(gitops.processes, "run", side_effect=stalled("check-ignore")):
            self.assertIsNone(project_skills.ignored(self.root, self.path, cache))
        with mock.patch.object(project_skills, "safe_path", return_value=True), \
                mock.patch.object(project_skills, "add_exclude_rule", return_value=False):
            self.assertIsNone(project_skills.ensure_excluded(self.root, self.path, cache))
        self.assertIsNone(project_skills.failure(cache, self.root, self.path))


class TimedOutGitIsExplained(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.layout = Layout(self.home / ".agent-kit-sync")

    def sync_that_raises(self, error):
        said, traced = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_one_run", side_effect=error), mock.patch("agent_kit_sync.notify.notify"), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(traced):
            code = cli.cmd_sync(SimpleNamespace(background=False, quiet_wait=False), self.layout)
        self.assertEqual(code, 2)
        self.assertIn("Traceback", traced.getvalue())
        [alert] = Alerts(self.layout).open()
        self.assertEqual(alert["key"], "run")
        return alert["message"], said.getvalue()

    def test_a_sync_stopped_by_a_time_limit_says_it_is_tried_again(self):
        error = gitops.GitError(["fetch"], -1, "timed out after 900 seconds in somewhere")
        message, said = self.sync_that_raises(error)
        self.assertEqual(message, f"An agent-kit-sync sync stopped before finishing: {error}. The next sync tries again.")
        self.assertIn(message, said)

    def test_a_sync_that_fails_another_way_still_names_the_log(self):
        message, _said = self.sync_that_raises(gitops.GitError(["fetch"], 128, "fatal: broken"))
        self.assertIn("An agent-kit-sync sync failed: GitError: ", message)
        self.assertIn("The full error is in ", message)

    def test_a_fetch_alert_says_a_timeout_is_tried_again_and_no_other_failure(self):
        for code, retried in ((-1, True), (128, False)):
            with self.subTest(code=code):
                engine = SimpleNamespace(throttle_fetch=False, checkout=REPO, alerts=mock.Mock(), report=SimpleNamespace(errors=[]))
                error = gitops.GitError(["fetch"], code, "no answer")
                with mock.patch.object(gitops, "fetch", side_effect=error):
                    self.assertFalse(Engine._merge_remote(engine))
                message = engine.alerts.raise_.call_args[0][1]
                self.assertEqual(message.endswith(". The next sync tries again."), retried, message)

    def test_a_history_alert_says_a_timeout_is_tried_again_and_no_other_failure(self):
        for code, retried in ((-1, True), (128, False)):
            error = gitops.GitReadError(["show"], code, "no answer")
            for name, report in (("config repo", lambda engine: Engine._history_unread(engine, error)),
                                 ("module", lambda engine: Engine._keep_unread(engine, "work", error))):
                with self.subTest(name=name, code=code):
                    engine = SimpleNamespace(alerts=mock.Mock(), report=SimpleNamespace(errors=[]), frozen_fields=set(), unread=set())
                    report(engine)
                    message = engine.alerts.raise_.call_args[0][1]
                    self.assertEqual(message.endswith(". The next sync tries again."), retried, message)

    def test_the_checkout_hook_log_says_that_git_could_not_answer(self):
        root = self.home / "worktree"
        root.mkdir()
        checkout = SimpleNamespace(root=root, common_dir=root / ".git", linked=True)
        found = SimpleNamespace(state=placement.project_scope.FOUND, checkout=checkout)
        record = {"files": {".claude/skills/sample/SKILL.md": {"key": "sample", "hash": sha256(b"text")}}}
        index = SimpleNamespace(project_hooks={"main": record}, copies={"sample": {}}, rendered=lambda key: b"text")
        with mock.patch.object(placement.project_scope, "identify", return_value=found), \
                mock.patch.object(placement.project_scope, "identify_at", return_value=found), \
                mock.patch.object(placement, "Index", return_value=index), \
                mock.patch.object(project_skills, "contained", return_value=True), \
                mock.patch.object(gitops.processes, "run", side_effect=stalled("ls-files")):
            placement.place(self.layout, ["0" * 40], str(root))
        logged = (self.layout.logs / "place-project-items.log").read_text(encoding="utf-8")
        self.assertIn(f"Git could not check it: git ls-files", logged)
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds", logged)
        self.assertNotIn("cannot be kept out of Git", logged)

    def test_a_typed_command_stopped_by_a_time_limit_says_to_run_it_again(self):
        # A read, so this also covers the reads that report their own kind of error.
        said, traced = io.StringIO(), io.StringIO()
        with as_home(self.home), mock.patch.object(cli, "cmd_status", side_effect=lambda args, layout: gitops.head(REPO)), \
                mock.patch.object(gitops.processes, "run", side_effect=stalled("rev-parse")), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(traced):
            self.assertEqual(cli.main(["status"]), 2)
        self.assertEqual(said.getvalue(), f"agent-kit-sync: git rev-parse --verify -q HEAD failed (-1): timed out after {gitops.LOCAL_TIMEOUT} seconds in {REPO}. Run the command again.\n")
        self.assertEqual(traced.getvalue(), "")
        with as_home(self.home), mock.patch.object(cli, "cmd_status", side_effect=gitops.GitError(["status"], 128, "fatal: broken")):
            with self.assertRaises(gitops.GitError):
                cli.main(["status"])

    def test_setup_check_reports_a_git_that_does_not_answer(self):
        printed = io.StringIO()
        with as_home(self.home), mock.patch.object(setup.shutil, "which", return_value="git"), \
                mock.patch.object(gitops.processes, "run", side_effect=stalled("--version")), contextlib.redirect_stdout(printed):
            self.assertEqual(setup.check(SimpleNamespace(), self.layout), 0)
        found = json.loads(printed.getvalue())["git"]
        self.assertIsNone(found["version"])
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds", found["error"])


class VaultChecksThatGetNoAnswer(unittest.TestCase):
    """A check Git did not answer is not an answer: not tracked, not missing, not unignorable."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.layout = Layout(self.home / ".agent-kit-sync")
        self.item = SimpleNamespace(key="creds/sample", data={"target": ".env", "repository": "example-org/sample-app", "bundle": "sample.age"})
        self.module = SimpleNamespace(root=self.home)
        (self.home / "sample.age").write_bytes(b"bundle")
        self.error = gitops.GitUnanswered(["ls-files"], -1, "timed out after 600 seconds in somewhere")

    def test_each_check_passes_on_that_git_did_not_answer(self):
        for word, ask in (("get-url", lambda: vault._origin_matches(REPO, set())),
                          ("ls-files", lambda: vault._is_git_tracked(REPO, ".env")),
                          ("check-ignore", lambda: vault._ensure_git_ignored(REPO, ".env"))):
            with self.subTest(word=word), mock.patch.object(gitops.processes, "run", side_effect=stalled(word)):
                with self.assertRaises(gitops.GitUnanswered):
                    ask()

    def test_a_folder_that_does_not_answer_does_not_hide_another_that_matches(self):
        projects = self.home / "projects"
        for name in ("other", "third"):
            (projects / name).mkdir(parents=True)
        machine = SimpleNamespace(projects=str(projects))

        def only_third_matches(resolved_projects, entry, allowed):
            if entry.name == "other":
                raise self.error
            return entry if entry.name == "third" else None

        with mock.patch.object(vault, "_verified_primary_checkout", side_effect=only_third_matches):
            self.assertEqual(vault.find_primary_checkout(machine, "example-org/sample-app"), projects / "third")
        with mock.patch.object(vault, "_verified_primary_checkout", side_effect=lambda _projects, entry, _allowed: only_third_matches(None, entry, None) and None):
            with self.assertRaises(gitops.GitUnanswered):   # It may be the checkout, so it is not "not cloned".
                vault.find_primary_checkout(machine, "example-org/sample-app")

    def test_a_clone_does_not_stand_in_for_the_folder_named_for_the_repository(self):
        projects = self.home / "projects"
        for name in ("sample-app", "older-clone"):
            (projects / name).mkdir(parents=True)

        def named_folder_stalls(resolved_projects, entry, allowed):
            if entry.name == "sample-app":
                raise self.error
            return entry

        with mock.patch.object(vault, "_verified_primary_checkout", side_effect=named_folder_stalls) as asked:
            with self.assertRaises(gitops.GitUnanswered):
                vault.find_primary_checkout(SimpleNamespace(projects=str(projects)), "example-org/sample-app")
        self.assertEqual(asked.call_count, 1)

    def test_a_sync_leaves_the_item_alone_says_why_and_closes_nothing(self):
        items = mock.patch.object(vault, "_active_vault_items", return_value=[(self.module, self.item)])
        unanswered = mock.patch.object(vault, "resolve_destination", side_effect=self.error)
        for name, sync in (("carry back", lambda alerts: vault.carry_back_vault(self.layout, None, [], None, None, alerts)),
                           ("apply", lambda alerts: vault.apply_vault(self.layout, None, [], None, None, None, alerts))):
            with self.subTest(name=name), items, unanswered:
                alerts = mock.Mock()
                result = sync(alerts)
                self.assertEqual(result.unanswered, {"creds/sample"})
                key, message = alerts.raise_.call_args[0][:2]
                self.assertEqual(key, "vault-unsafe:creds/sample")
                self.assertEqual(message, f"Skipped vault item creds/sample: Git did not answer about it: {self.error}. The next sync tries again.")
                alerts.close.assert_not_called()

    def test_a_bundle_git_cannot_read_from_history_is_not_blamed_on_the_target(self):
        alerts = mock.Mock()
        history = mock.Mock()
        history.read.side_effect = gitops.GitReadUnanswered(["show"], -1, "timed out after 600 seconds in somewhere")
        with mock.patch.object(vault, "_active_vault_items", return_value=[(self.module, self.item)]):
            vault.apply_vault(self.layout, None, [], None, None, None, alerts, trees={"creds/sample": history})
        message = alerts.raise_.call_args[0][1]
        self.assertIn("Git did not answer about it: git show failed", message)
        self.assertNotIn(".env", message)

    def test_an_alert_stays_open_until_git_has_answered_everything_about_the_item(self):
        target = self.home / "checkout" / ".env"
        target.parent.mkdir()
        for stalls in (True, False):
            with self.subTest(stalls=stalls):
                alerts = mock.Mock()
                index = SimpleNamespace(vault={})
                ignored = mock.patch.object(vault, "_ensure_git_ignored", side_effect=self.error if stalls else None, return_value=True)
                with mock.patch.object(vault, "_active_vault_items", return_value=[(self.module, self.item)]), \
                        mock.patch.object(vault, "resolve_destination", return_value=(target.parent, target, "ok")), \
                        mock.patch.object(keychain, "get_passphrase", return_value="not-a-real-one"), \
                        mock.patch.object(vault, "decrypt_bytes", return_value=b"A=1\n"), ignored:
                    vault.apply_vault(self.layout, None, [], None, index, mock.Mock(**{"by_key.return_value": None}), alerts)
                closed = [call[0][0] for call in alerts.close.call_args_list]
                self.assertEqual("vault-unsafe:creds/sample" in closed, not stalls, closed)

    def test_an_edit_that_could_not_be_carried_back_is_not_read_as_a_conflict(self):
        alerts, held = mock.Mock(), mock.Mock()
        with mock.patch.object(vault, "_active_vault_items", return_value=[(self.module, self.item)]), \
                mock.patch.object(vault, "resolve_destination") as resolve:
            result = vault.apply_vault(self.layout, None, [], None, None, held, alerts, unchecked={"creds/sample"})
        resolve.assert_not_called()
        self.assertEqual(result.unanswered, {"creds/sample"})
        self.assertEqual(held.mock_calls + alerts.mock_calls, [])

    def test_a_typed_vault_add_says_the_timeout_and_to_run_it_again(self):
        source = self.home / "secret.env"
        source.write_text("A=1\n", encoding="utf-8")
        said = io.StringIO()
        with as_home(self.home), mock.patch.object(commands, "_refused_while_unfinished", return_value=False), \
                mock.patch("agent_kit_sync.model.load_machine"), mock.patch.object(keychain, "get_passphrase", return_value="not-a-real-one"), \
                mock.patch.object(vault, "find_primary_checkout", return_value=self.home), \
                mock.patch.object(gitops.processes, "run", side_effect=stalled("ls-files")), contextlib.redirect_stdout(said):
            code = cli.main(["vault", "add", str(source), "--module", "creds", "--repository", "example-org/sample-app", "--target", ".env"])
        self.assertEqual(code, 2)
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds", said.getvalue())
        self.assertTrue(said.getvalue().endswith(". Run the command again.\n"), said.getvalue())


class OtherCommandsThatStall(unittest.TestCase):
    """A stalled keychain command, dispatcher check, or app server is reported in the tool's own words."""

    def test_a_keychain_command(self):
        with mock.patch.object(keychain.processes, "run", side_effect=stalled("security")):
            with self.assertRaises(keychain.KeychainError) as caught:
                keychain._macos_read("sample-target")
        self.assertEqual(str(caught.exception), f"macOS Keychain could not read sample-target: timed out after {keychain.KEYCHAIN_SECONDS} seconds")

    def test_the_dispatcher_check_of_doctor(self):
        layout = SimpleNamespace(launcher=Path("launcher.py"))
        with mock.patch.object(commands.processes, "run", side_effect=subprocess.TimeoutExpired(["python"], commands.HOOK_CHECK_SECONDS)):
            self.assertEqual(commands._dry_dispatch(layout, "claude", "stop"), (1, f"timed out after {commands.HOOK_CHECK_SECONDS} seconds"))

    def test_an_app_server_that_does_not_stop(self):
        process = mock.Mock()
        process.wait.side_effect = subprocess.TimeoutExpired(["codex"], codex_trust.CLOSE_SECONDS)
        with self.assertRaisesRegex(TimeoutError, f"did not exit within {codex_trust.CLOSE_SECONDS} seconds of being stopped"):
            codex_trust._Server.close(SimpleNamespace(process=process, reader=mock.Mock()))
        process.kill.assert_called_once_with()


class UninstallWithAnEditWaiting(unittest.TestCase):
    def test_uninstall_refuses_while_an_edit_waits_for_git(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = Layout(Path(folder) / ".agent-kit-sync")
            Alerts(layout).raise_("carry:work/notes", "agent-kit-sync left the copy alone because Git could not check it.", "agent-kit-sync status")
            for waiting, code in ((True, 1), (False, 0)):
                said = io.StringIO()
                if not waiting:
                    Alerts(layout).close("carry:work/notes")
                with self.subTest(waiting=waiting), mock.patch.object(cli, "cmd_sync", return_value=0), \
                        mock.patch.object(commands, "_refused_while_unfinished", return_value=False), \
                        mock.patch.object(commands, "_not_pushed", return_value=None), mock.patch("agent_kit_sync.model.load_machine"), \
                        contextlib.redirect_stdout(said):
                    self.assertEqual(commands._sync_before_uninstall(layout), code)
                if waiting:
                    self.assertIn("left the copy alone", said.getvalue())
                    self.assertIn("not in the config repo yet. Nothing was removed. Run agent-kit-sync uninstall --yes again.", said.getvalue())


    def test_uninstall_refuses_after_a_sync_that_could_not_check_a_vault_item(self):
        item = SimpleNamespace(key="creds/sample", data={"target": ".env"})
        error = gitops.GitUnanswered(["ls-files"], -1, "timed out after 600 seconds in somewhere")
        leave = lambda layout: vault._leave_unanswered(Alerts(layout), vault.VaultSyncResult(), item, error)
        blocked = lambda layout: Alerts(layout).raise_("vault-unsafe:creds/sample", "target .env is blocked (git-tracked).", "agent-kit-sync status")
        for name, before, during, code in (("this sync could not check it", None, leave, 1),
                                           ("blocked for another reason", None, blocked, 0),
                                           ("an alert left from an earlier sync", leave, None, 0)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                layout = Layout(Path(folder) / ".agent-kit-sync")
                if before:
                    with mock.patch("time.time", return_value=1.0):
                        before(layout)
                said = io.StringIO()

                def synced(_args, _layout):
                    if during:
                        during(layout)
                    return 0

                with mock.patch.object(cli, "cmd_sync", side_effect=synced), \
                        mock.patch.object(commands, "_refused_while_unfinished", return_value=False), \
                        mock.patch.object(commands, "_not_pushed", return_value=None), mock.patch("agent_kit_sync.model.load_machine"), \
                        contextlib.redirect_stdout(said):
                    self.assertEqual(commands._sync_before_uninstall(layout), code, said.getvalue())
                if code:
                    self.assertIn("Skipped vault item creds/sample: Git did not answer about it", said.getvalue())
                    self.assertIn("so an edit to a vault file on this machine may not be in the config repo yet. Nothing was removed. "
                                  "Run agent-kit-sync uninstall --yes again.", said.getvalue())
                    self.assertIn("--without-sync", said.getvalue())


class LockWaits(unittest.TestCase):
    def test_every_wait_for_the_sync_lock_is_the_shared_one(self):
        waits = [wait for source in Path(cli.__file__).parent.glob("*.py")
                 for wait in re.findall(r"run_lock\(layout, wait=([^)]*)\)", source.read_text(encoding="utf-8"))]
        self.assertGreater(len(waits), 5)
        # A background sync does not wait: it asks the running one to run again.
        self.assertEqual(set(waits), {"LOCK_WAIT_SECONDS", "0 if args.background else LOCK_WAIT_SECONDS"})


class HookTimeLimits(unittest.TestCase):
    def stop_entry_seconds(self, hooks):
        entries = register.desired_entries(SimpleNamespace(launcher=Path("launcher.py")), SimpleNamespace(python=sys.executable), "codex", hooks, False)
        return entries["Stop"]["handler"]["timeout"]

    def test_a_hook_that_declares_no_timeout_gets_five_minutes(self):
        self.assertEqual(self.stop_entry_seconds([{"events": ["stop"]}, {"events": ["stop"]}]), 660)

    def test_an_entry_outlasts_its_hooks_and_allows_at_least_two_minutes(self):
        self.assertEqual(self.stop_entry_seconds([{"events": ["stop"], "timeout": 10}]), 120)
        self.assertEqual(self.stop_entry_seconds([{"events": ["stop"], "timeout": 100}]), 160)

    def test_a_kiro_entry_gets_the_same_limits(self):
        layout, machine = SimpleNamespace(launcher=Path("launcher.py")), SimpleNamespace(python="python3")
        for hooks, seconds in (([{"events": ["stop"]}], 360), ([{"events": ["stop"], "timeout": 10}], 120)):
            with self.subTest(seconds=seconds):
                self.assertEqual(register.kiro_commands(layout, machine, hooks)[0]["stop"]["timeout"], seconds)


if __name__ == "__main__":
    unittest.main()
