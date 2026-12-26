"""Time limits leave room for a busy computer, and a run past one is reported as what happened.

Every child process here is mocked, so no test starts one or waits.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import ROOT, as_home  # noqa: F401 -- ROOT puts the package on the path.
from agent_kit_sync import cli, gitops, project_skills, register, setup
from agent_kit_sync.engine import Engine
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

    def test_setup_check_reports_a_git_that_does_not_answer(self):
        printed = io.StringIO()
        with as_home(self.home), mock.patch.object(setup.shutil, "which", return_value="git"), \
                mock.patch.object(gitops.processes, "run", side_effect=stalled("--version")), contextlib.redirect_stdout(printed):
            self.assertEqual(setup.check(SimpleNamespace(), self.layout), 0)
        found = json.loads(printed.getvalue())["git"]
        self.assertIsNone(found["version"])
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds", found["error"])


class HookTimeLimits(unittest.TestCase):
    def test_a_hook_that_declares_no_timeout_gets_a_minute(self):
        hooks = [{"events": ["stop"]}, {"events": ["stop"]}]
        entries = register.desired_entries(SimpleNamespace(launcher=Path("launcher.py")), SimpleNamespace(python=sys.executable), "codex", hooks, False)
        self.assertEqual(entries["Stop"]["handler"]["timeout"], 125)


if __name__ == "__main__":
    unittest.main()
