"""Hooks that opt in with `fork = true` run in a forked copy of the dispatcher."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, remove_tree  # noqa: F401  (support puts the repository on sys.path)
from agent_kit_sync import dispatch, forkrun, processes

POSIX = hasattr(os, "fork") and not sys.platform.startswith("win")


class ForkTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="aks-fork-"))
        self.addCleanup(remove_tree, self.folder)
        self.env = dict(os.environ)
        self.env.pop("AGENT_KIT_SYNC_NO_FORK", None)

    def hook(self, body: str, name: str = "hook.py") -> str:
        path = self.folder / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return str(path)

    def run_hook(self, body: str, data: bytes = b"", args=(), env=None, cwd=None, timeout=10):
        return forkrun.run(self.hook(body), list(args), data, env or self.env, cwd, timeout)


@unittest.skipUnless(POSIX, "needs os.fork")
class RunTests(ForkTestCase):
    def test_output_exit_code_and_argv_match_a_script_run(self):
        result = self.run_hook("""
            import sys
            print("out", sys.argv[1:], __name__)
            sys.stderr.write("err\\n")
            sys.exit(0)
        """, args=["--app", "claude"])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"out ['--app', 'claude'] __main__\n", b"err\n"))

    def test_stdin_larger_than_a_pipe_reaches_the_hook(self):
        data = json.dumps({"x": "y" * 400_000}).encode()
        result = self.run_hook("""
            import json, sys
            print(len(json.loads(sys.stdin.buffer.read().decode())["x"]))
        """, data=data)
        self.assertEqual(result.stdout.strip(), b"400000")

    def test_a_hook_that_never_reads_its_input_still_finishes(self):
        result = self.run_hook("print('done')", data=b"z" * 300_000)
        self.assertEqual((result.returncode, result.stdout), (0, b"done\n"))

    def test_os_exit_ends_only_the_child_and_keeps_its_code(self):
        result = self.run_hook("""
            import os, sys
            sys.stdout.write("kept")
            sys.stdout.flush()
            os._exit(2)
        """)
        self.assertEqual((result.returncode, result.stdout), (2, b"kept"))

    def test_sys_exit_forms(self):
        self.assertEqual(self.run_hook("import sys; sys.exit(3)").returncode, 3)
        self.assertEqual(self.run_hook("import sys; sys.exit(None)").returncode, 0)
        refused = self.run_hook("import sys; sys.exit('no way')")
        self.assertEqual((refused.returncode, refused.stderr), (1, b"no way\n"))

    def test_uncaught_exception_prints_a_traceback_and_exits_1(self):
        result = self.run_hook("raise ValueError('boom')")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"ValueError: boom", result.stderr)

    def test_hook_killed_by_a_signal_reports_a_negative_code(self):
        result = self.run_hook("import os, signal; os.kill(os.getpid(), signal.SIGTERM)")
        self.assertEqual(result.returncode, -15)

    def test_a_hung_hook_is_killed_at_its_deadline(self):
        pid_file = self.folder / "pid"
        body = f"""
            import os, time
            open({str(pid_file)!r}, "w").write(str(os.getpid()))
            while True:
                time.sleep(0.05)
        """
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_hook(body, timeout=0.5)
        self.assertLess(time.monotonic() - started, 3)
        pid = int(pid_file.read_text())
        time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_environment_and_folder_are_the_ones_given_and_do_not_leak_back(self):
        env = dict(self.env, AKS_FORK_MARK="given")
        os.environ.pop("AKS_FORK_CHANGED", None)
        before = os.getcwd()
        result = self.run_hook("""
            import os
            os.environ["AKS_FORK_CHANGED"] = "yes"
            os.chdir("/")
            print(os.environ.get("AKS_FORK_MARK"), os.getcwd(), "HOME" in os.environ)
        """, env=env, cwd=str(self.folder))
        self.assertEqual(result.stdout.split()[:1], [b"given"])
        self.assertNotIn("AKS_FORK_CHANGED", os.environ)
        self.assertEqual(os.getcwd(), before)
        shown = self.run_hook("import os; print(os.getcwd())", cwd=str(self.folder))
        self.assertEqual(Path(shown.stdout.decode().strip()).resolve(), self.folder.resolve())

    def test_environment_replaces_the_dispatchers(self):
        os.environ["AKS_FORK_ONLY_PARENT"] = "1"
        self.addCleanup(os.environ.pop, "AKS_FORK_ONLY_PARENT", None)
        env = {k: v for k, v in self.env.items() if k != "AKS_FORK_ONLY_PARENT"}
        result = self.run_hook("import os; print(os.environ.get('AKS_FORK_ONLY_PARENT'))", env=env)
        self.assertEqual(result.stdout.strip(), b"None")

    def test_module_state_does_not_carry_from_one_hook_run_to_the_next(self):
        body = """
            import sys
            import json
            counter = getattr(json, "aks_runs", 0) + 1
            json.aks_runs = counter
            sys.modules["aks_leak"] = counter
            print(counter, "aks_leak" in sys.modules and True)
        """
        first = self.run_hook(body)
        second = self.run_hook(body)
        self.assertEqual(first.stdout, second.stdout)
        self.assertNotIn("aks_leak", sys.modules)
        self.assertFalse(hasattr(json, "aks_runs"))

    def test_a_sibling_module_in_the_hook_folder_imports(self):
        (self.folder / "gate_lib.py").write_text("VALUE = 41 + 1\n", encoding="utf-8")
        result = self.run_hook("import gate_lib; print(gate_lib.VALUE)")
        self.assertEqual(result.stdout.strip(), b"42")
        self.assertNotIn("gate_lib", sys.modules)

    def test_standard_streams_are_not_the_dispatchers(self):
        result = self.run_hook("""
            import sys
            sys.stdout.write("a")
            sys.stdout.flush()
            sys.stdout.buffer.write(b"b")
            sys.stdout.flush()
            print(sys.stdin.isatty())
        """)
        self.assertEqual(result.stdout, b"abFalse\n")

    def test_failed_fork_raises_fork_unavailable(self):
        with mock.patch.object(os, "fork", side_effect=OSError("no processes")):
            with self.assertRaises(forkrun.ForkUnavailable):
                self.run_hook("print(1)")

    def test_failed_fork_leaks_no_descriptors(self):
        def open_fds():
            return len(os.listdir("/dev/fd"))
        before = open_fds()
        with mock.patch.object(os, "fork", side_effect=OSError("no processes")):
            with self.assertRaises(forkrun.ForkUnavailable):
                self.run_hook("print(1)")
        self.run_hook("print(1)")
        self.assertEqual(open_fds(), before)

    def test_available_follows_the_kill_switch(self):
        with mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_NO_FORK": "1"}):
            self.assertFalse(forkrun.available())
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENT_KIT_SYNC_NO_FORK", None)
            self.assertTrue(forkrun.available())


DRIVER = """
import json, os, signal, subprocess, sys
sys.path.insert(0, {root!r})
from agent_kit_sync import forkrun
spec = json.loads(sys.stdin.buffer.read().decode())
if spec.get("ignore_sigchld"):
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
data = bytes.fromhex(spec["data"])
env = dict(os.environ, **spec["env"])
try:
    done = forkrun.run(spec["hook"], [], data, env, spec["cwd"], 10)
    forked = [done.returncode, done.stdout.hex(), done.stderr.hex()]
except Exception as error:
    forked = ["exception", repr(error)]
print(json.dumps(forked))
"""


@unittest.skipUnless(POSIX, "needs os.fork")
class UnderTheRealDispatcherTests(ForkTestCase):
    """Run forkrun in `python -I -S`, as the dispatcher does, and compare with a plain `python hook.py`."""

    def both(self, body, data=b"", env=None, cwd=None, ignore_sigchld=False):
        hook = self.hook(body)
        extra = env or {}
        spec = json.dumps({"hook": hook, "data": data.hex(), "env": extra, "cwd": cwd, "ignore_sigchld": ignore_sigchld}).encode()
        driver = self.folder / "driver.py"
        driver.write_text(DRIVER.format(root=str(ROOT)), encoding="utf-8")
        run_env = dict(self.env, **extra)
        outer = processes.run([sys.executable, "-I", "-S", str(driver)], input=spec, capture_output=True, env=run_env, timeout=60)
        self.assertEqual(outer.returncode, 0, outer.stderr)
        forked = json.loads(outer.stdout)
        plain = processes.run([sys.executable, hook], input=data, capture_output=True, env=run_env, cwd=cwd, timeout=60)
        return forked, [plain.returncode, plain.stdout.hex(), plain.stderr.hex()]

    def test_exit_and_quit_work_without_the_site_module(self):
        for call in ("exit(0)", "exit(3)", "quit(4)", "exit('bye')", "exit()"):
            with self.subTest(call=call):
                forked, plain = self.both(call + "\n")
                self.assertEqual(forked, plain)

    def test_stdin_keeps_carriage_returns_and_invalid_bytes_like_python(self):
        body = "import sys\ndata = sys.stdin.read()\nprint(ascii(data), sys.stdin.errors)\n"
        data = b"a\r\nb\rc\xff\xfe\n"
        for env in ({}, {"LC_ALL": "C"}, {"LC_ALL": "en_US.UTF-8"}, {"PYTHONUTF8": "1"}):
            with self.subTest(env=env):
                forked, plain = self.both(body, data=data, env=env)
                # A strict locale makes both runs crash on the bad byte; the traceback text differs by design.
                self.assertEqual(forked[:2], plain[:2])
                if plain[0] == 0:
                    self.assertEqual(forked, plain)

    def test_output_with_invalid_surrogates_and_carriage_returns_matches(self):
        body = "import sys\nsys.stdout.write('a\\r\\nb')\nsys.stdout.flush()\nsys.stdout.write(sys.stdin.read())\n"
        for env in ({}, {"LC_ALL": "C"}):
            with self.subTest(env=env):
                forked, plain = self.both(body, data=b"x\xffy\r\n", env=env)
                self.assertEqual(forked, plain)

    def test_output_through_the_dunder_streams_is_kept(self):
        body = """
            import sys
            sys.__stdout__.write("out")
            sys.__stderr__.write("err")
            sys.stdout.write("+more")
        """
        forked, plain = self.both(body)
        self.assertEqual(forked, plain)
        self.assertEqual(bytes.fromhex(forked[1]), b"out+more")

    def test_ignored_sigchld_still_reports_the_exit_as_subprocess_does(self):
        forked, plain = self.both("print('hi')\n", ignore_sigchld=True)
        self.assertEqual(forked, plain)
        self.assertEqual(forked[0], 0)

    def test_an_errors_handler_in_pythonioencoding_applies_to_stdin_and_stdout(self):
        body = "import sys\ndata = sys.stdin.read()\nsys.stdout.write(data + '\\u20ac')\n"
        for setting in ("ascii:replace", "utf-8:replace", "utf-8:surrogateescape", "ascii:backslashreplace", "ascii:ignore"):
            with self.subTest(setting=setting):
                forked, plain = self.both(body, data=b"a\xffb", env={"PYTHONIOENCODING": setting})
                self.assertEqual(forked, plain)

    def test_an_encoding_without_a_handler_in_pythonioencoding_means_strict(self):
        body = "import sys\ndata = sys.stdin.read()\nsys.stdout.write(ascii(data) + sys.stdin.errors + sys.stdout.errors)\n"
        for setting in ("utf-8", "latin-1", "utf-8:"):
            for extra in ({}, {"PYTHONUTF8": "1"}, {"LC_ALL": "C"}):
                with self.subTest(setting=setting, extra=extra):
                    forked, plain = self.both(body, data=b"a\xffb", env=dict(extra, PYTHONIOENCODING=setting))
                    # utf-8 crashes on the bad byte in both runs; the traceback text differs by design.
                    self.assertEqual(forked[:2], plain[:2])
                    if plain[0] == 0:
                        self.assertEqual(forked, plain)
                        self.assertIn(b"strictstrict", bytes.fromhex(forked[1]))

    def test_a_hook_that_closes_its_outputs_still_receives_all_its_input(self):
        body = """
            import os, sys
            os.close(1)
            os.close(2)
            data = sys.stdin.buffer.read()
            sys.exit(len(data) % 251 + 1)
        """
        size = 1_000_003
        forked, plain = self.both(body, data=b"q" * size)
        self.assertEqual(forked, plain)
        self.assertEqual(forked[0], size % 251 + 1)

    def test_child_setup_failure_names_the_cause_on_stderr(self):
        forked, _plain = self.both("print(1)\n", env={"PYTHONIOENCODING": "no-such-codec"})
        self.assertEqual(forked[0], 70)
        self.assertIn(b"could not start the forked hook", bytes.fromhex(forked[2]))
        self.assertIn(b"no-such-codec", bytes.fromhex(forked[2]))

    def test_denied_working_folder_names_the_cause_on_stderr(self):
        locked = self.folder / "locked"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.access(locked, os.X_OK):
            self.skipTest("folder permissions are not enforced here")
        result = forkrun.run(self.hook("print(1)\n"), [], b"", self.env, str(locked), 10)
        self.assertEqual(result.returncode, 70)
        self.assertIn(b"PermissionError", result.stderr)


class RunOneTests(ForkTestCase):
    def hook_entry(self, body: str, **extra) -> dict:
        entry = {"module": "m", "name": "h", "protocol": "native", "runtime": "python", "path": self.hook(body), "timeout": 5}
        entry.update(extra)
        return entry

    def run_one(self, entry, payload=None, env=None):
        payload = payload if payload is not None else {}
        return dispatch.run_one(entry, "claude", "pre_tool_use", json.dumps(payload).encode(), payload, env or dict(self.env))

    @unittest.skipUnless(POSIX, "needs os.fork")
    def test_an_opted_in_hook_starts_no_subprocess(self):
        entry = self.hook_entry("import sys; print(sys.stdin.read())", fork=True)
        with mock.patch.object(dispatch.processes, "run", side_effect=AssertionError("launched a process")):
            result = self.run_one(entry, {"a": 1})
        self.assertEqual((result["code"], json.loads(result["stdout"])), (0, {"a": 1}))

    @unittest.skipUnless(POSIX, "needs os.fork")
    def test_forked_and_subprocess_runs_give_the_same_result(self):
        body = """
            import sys
            print(sys.stdin.read().upper())
            sys.stderr.write("note")
            sys.exit(2)
        """
        forked = self.run_one(self.hook_entry(body, fork=True), {"k": "v"})
        spawned = self.run_one(self.hook_entry(body), {"k": "v"})
        for key in ("code", "stdout", "stderr"):
            self.assertEqual(forked[key], spawned[key], key)

    @unittest.skipUnless(POSIX, "needs os.fork")
    def test_a_forked_hook_past_its_timeout_is_reported_as_timed_out(self):
        entry = self.hook_entry("import time\nwhile True: time.sleep(0.05)", fork=True, timeout=1)
        result = self.run_one(entry)
        self.assertTrue(result.get("timeout"))
        self.assertTrue(dispatch.failed(result))
        combined = dispatch.combine("claude", "pre_tool_use", [result])
        self.assertIn("timed out", combined.user[0])
        self.assertFalse(combined.blocked)

    @unittest.skipUnless(POSIX, "needs os.fork")
    def test_a_forked_closed_hook_that_crashes_still_blocks(self):
        entry = self.hook_entry("raise RuntimeError('x')", fork=True, on_failure="closed")
        combined = dispatch.combine("claude", "pre_tool_use", [self.run_one(entry)])
        self.assertTrue(combined.blocked)

    def test_a_hook_without_the_opt_in_starts_a_subprocess(self):
        entry = self.hook_entry("print(1)")
        done = subprocess.CompletedProcess([], 0, b"1\n", b"")
        with mock.patch.object(dispatch.processes, "run", return_value=done) as run, mock.patch.object(dispatch.forkrun, "run") as forked:
            result = self.run_one(entry)
        self.assertEqual(run.call_count, 1)
        forked.assert_not_called()
        self.assertEqual(result["stdout"], b"1\n")

    def test_the_opt_in_must_be_exactly_true(self):
        for value in ("true", 1, None):
            entry = self.hook_entry("print(1)", fork=value)
            done = subprocess.CompletedProcess([], 0, b"", b"")
            with mock.patch.object(dispatch.processes, "run", return_value=done) as run, mock.patch.object(dispatch.forkrun, "run") as forked:
                self.run_one(entry)
            self.assertEqual(run.call_count, 1, value)
            forked.assert_not_called()

    def test_other_runtimes_start_a_subprocess_even_when_opted_in(self):
        entry = self.hook_entry("echo 1", fork=True, runtime="bash")
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(dispatch.processes, "run", return_value=done) as run, mock.patch.object(dispatch.forkrun, "run") as forked:
            self.run_one(entry)
        self.assertEqual(run.call_count, 1)
        forked.assert_not_called()

    def test_no_fork_support_starts_a_subprocess(self):
        entry = self.hook_entry("print(1)", fork=True)
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(dispatch.forkrun, "available", return_value=False), \
                mock.patch.object(dispatch.processes, "run", return_value=done) as run, mock.patch.object(dispatch.forkrun, "run") as forked:
            self.run_one(entry)
        self.assertEqual(run.call_count, 1)
        forked.assert_not_called()

    def test_a_failed_fork_falls_back_to_a_subprocess(self):
        entry = self.hook_entry("print(1)", fork=True)
        done = subprocess.CompletedProcess([], 0, b"1\n", b"")
        with mock.patch.object(dispatch.forkrun, "available", return_value=True), \
                mock.patch.object(dispatch.forkrun, "run", side_effect=forkrun.ForkUnavailable("no")), \
                mock.patch.object(dispatch.processes, "run", return_value=done) as run:
            result = self.run_one(entry)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(result["stdout"], b"1\n")

    def test_a_missing_working_folder_takes_the_subprocess_error_path(self):
        entry = self.hook_entry("print(1)", fork=True)
        gone = str(self.folder / "gone")
        with mock.patch.object(dispatch.forkrun, "available", return_value=True), mock.patch.object(dispatch.forkrun, "run") as forked:
            result = self.run_one(entry, {"cwd": gone})
        forked.assert_not_called()
        self.assertIsNone(result["code"])
        self.assertTrue(dispatch.failed(result))

    def test_a_missing_hook_file_is_still_reported_not_forked(self):
        entry = self.hook_entry("print(1)", fork=True)
        os.remove(entry["path"])
        with mock.patch.object(dispatch.forkrun, "run") as forked:
            result = self.run_one(entry)
        forked.assert_not_called()
        self.assertIn(b"is missing", result["stderr"])


class RegistrationTests(unittest.TestCase):
    def test_the_index_records_fork_only_for_an_opted_in_hook(self):
        from agent_kit_sync.plan import HookSpec
        base = dict(module="m", name="h", path=Path("p.py"), events=["pre_tool_use"], tools=[], protocol="native", args=[], runtime="python",
                    timeout=10, on_failure="open", apps=["claude"], order=1)
        self.assertFalse(HookSpec(**base).fork)
        self.assertTrue(HookSpec(**base, fork=True).fork)


if __name__ == "__main__":
    unittest.main()
