"""Bash discovery and selection for planning, hooks, and module tests."""

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support  # Adds the repository root to the import path.
from agent_kit_sync import cli, dispatch, plan, runtimes, testing


class BashRuntimeTests(unittest.TestCase):
    def test_windows_prefers_explicit_git_bash_even_when_path_has_bash(self):
        with mock.patch.object(runtimes, "os_name", return_value="windows"), \
                mock.patch.dict(runtimes.os.environ, {"CLAUDE_CODE_GIT_BASH_PATH": "D:/chosen/bash.exe"}), \
                mock.patch.object(runtimes.os.path, "exists", side_effect=lambda path: path == "D:/chosen/bash.exe"), \
                mock.patch.object(runtimes.shutil, "which", return_value="C:/path/bash.exe"):
            self.assertEqual(runtimes.bash(), "D:/chosen/bash.exe")
            self.assertTrue(plan.runtimes_available()["bash"])

    def test_windows_finds_standard_git_bash_off_path(self):
        expected = r"C:\Program Files\Git\bin\bash.exe"
        with mock.patch.object(runtimes, "os_name", return_value="windows"), \
                mock.patch.dict(runtimes.os.environ, {"CLAUDE_CODE_GIT_BASH_PATH": ""}), \
                mock.patch.object(runtimes.os.path, "exists", side_effect=lambda path: path == expected), \
                mock.patch.object(runtimes.shutil, "which", return_value=None):
            self.assertEqual(runtimes.bash(), expected)
            self.assertTrue(plan.runtimes_available()["bash"])

    def test_absent_bash_and_non_windows_path_behavior(self):
        with mock.patch.object(runtimes, "git_bash", return_value=None), \
                mock.patch.object(runtimes.shutil, "which", return_value=None):
            for system in ("windows", "linux", "macos"):
                with mock.patch.object(runtimes, "os_name", return_value=system):
                    self.assertIsNone(runtimes.bash())
                    self.assertFalse(plan.runtimes_available()["bash"])
                    self.assertIsNone(testing.runner(Path("check.sh")))
        with mock.patch.object(runtimes, "os_name", return_value="linux"), \
                mock.patch.object(runtimes.shutil, "which", return_value="/usr/bin/bash"):
            self.assertEqual(runtimes.bash(), "/usr/bin/bash")

    def test_windows_falls_back_to_bash_on_path(self):
        with mock.patch.object(runtimes, "os_name", return_value="windows"), \
                mock.patch.object(runtimes, "git_bash", return_value=None), \
                mock.patch.object(runtimes.shutil, "which", return_value="C:/other/bash.exe"):
            self.assertEqual(runtimes.bash(), "C:/other/bash.exe")

    def test_hook_and_test_runners_use_the_selected_executable(self):
        selected = "C:/Program Files/Git/bin/bash.exe"
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = root / "hook.sh"
            script.write_text("exit 0\n", encoding="utf-8")
            hook = {"module": "m", "name": "h", "runtime": "bash", "path": str(script)}
            (root / "index.json").write_text(json.dumps({"hooks": [hook]}), encoding="utf-8")
            with mock.patch.object(runtimes, "bash", return_value=selected), \
                    mock.patch.object(dispatch.processes, "run", return_value=done) as run:
                self.assertEqual(testing.runner(script), [selected, str(script)])
                dispatch.run_one(hook, "claude", "stop", b"", {}, {})
                self.assertEqual(run.call_args.args[0], [selected, str(script)])
                with mock.patch.object(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b""))):
                    self.assertEqual(cli.cmd_run_hook(SimpleNamespace(hook="m/h", rest=[]), SimpleNamespace(state=root)), 0)
                self.assertEqual(run.call_args.args[0], [selected, str(script)])
