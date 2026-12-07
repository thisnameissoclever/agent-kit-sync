"""A hook test that times out is rerun once after the load falls; a real failure is never rerun."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT  # noqa: F401  (puts the package on the path)
from agent_kit_sync import testing

CORES = 8


def done(code=0, text=b""):
    return subprocess.CompletedProcess(["x"], code, stdout=text)


def timeout(output=None):
    return subprocess.TimeoutExpired(["x"], testing.TEST_SECONDS, output=output)


class LoadRetryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        (Path(folder.name) / "test_x.py").write_text("pass\n")
        self.root = Path(folder.name)
        self.sleeps = []
        for patcher in (mock.patch.object(testing.os, "cpu_count", return_value=CORES),
                        mock.patch.object(testing.time, "sleep", side_effect=self.sleeps.append)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_with(self, outcomes, loads, **options):
        """Run test_x.py with `outcomes` for each launch and `loads` for each load-average reading."""
        readings = iter(loads)
        reading = mock.Mock(side_effect=lambda: next(readings))
        with mock.patch.object(testing.processes, "run", side_effect=outcomes) as launch, \
                mock.patch.object(testing, "load_average", reading):
            result = testing.run_test(self.root, "test_x.py", **options)
        return result, launch.call_count

    def test_timeout_then_pass_waits_for_the_load_and_passes(self):
        # Load read at the timeout (40), then while waiting (20, 7); 7 is at or below 8 cores.
        (result, detail), launches = self.run_with([timeout(), done(0, b"ok")], [40.0, 20.0, 7.0])
        self.assertEqual(result, "passed")
        self.assertEqual(launches, 2)
        self.assertEqual(len(self.sleeps), 2)

    def test_second_timeout_under_load_is_reported_as_timed_out_with_the_load(self):
        (result, detail), launches = self.run_with([timeout(), timeout()], [45.0, 8.0, 44.0])
        self.assertEqual(result, testing.TIMED_OUT)
        self.assertEqual(launches, 2)
        self.assertIn("timed out under load", detail)
        self.assertIn("45", detail)
        self.assertIn("44", detail)
        self.assertNotIn("failed", detail)

    def test_second_timeout_with_a_quiet_machine_is_a_failure(self):
        (result, detail), launches = self.run_with([timeout(), timeout()], [3.0, 2.0])
        self.assertEqual(result, "failed")
        self.assertEqual(launches, 2)
        self.assertNotIn("under load", detail)
        self.assertIn(str(testing.TEST_SECONDS), detail)

    def test_second_timeout_after_the_load_cleared_is_a_failure(self):
        # Busy at the first timeout (45), quiet while waiting and at the second timeout (3): the load does not explain the hang.
        (result, detail), launches = self.run_with([timeout(), timeout()], [45.0, 3.0, 3.0])
        self.assertEqual(result, "failed")
        self.assertEqual(launches, 2)
        self.assertNotIn("under load", detail)

    def test_second_timeout_with_no_reading_is_timed_out_with_the_cause_unknown(self):
        # A reading at the first timeout (3.0, quiet) and none at the second must not decide the second.
        (result, detail), _launches = self.run_with([timeout(), timeout()], [3.0, None])
        self.assertEqual(result, testing.TIMED_OUT)
        self.assertIn("cause is unknown", detail)
        (result, detail), _launches = self.run_with([timeout(), timeout()], [45.0, 8.0, None])
        self.assertEqual(result, testing.TIMED_OUT)
        self.assertNotIn("under load", detail)

    def test_nonzero_exit_is_a_failure_and_is_never_rerun(self):
        (result, detail), launches = self.run_with([done(1, b"AssertionError")], [])
        self.assertEqual(result, "failed")
        self.assertEqual(launches, 1)
        self.assertIn("AssertionError", detail)
        self.assertEqual(self.sleeps, [])

    def test_assertion_survives_node_stack_and_summary(self):
        text = ("✖ checks script paths " + "x" * 180 + "\nAssertionError [ERR_ASSERTION]: unexpected result\n"
                + "    at runCheck\n" * 100 + "  code: 'ERR_ASSERTION'\n}\n")
        (result, detail), launches = self.run_with([done(1, text.encode("utf-8"))], [])
        self.assertEqual((result, launches), ("failed", 1))
        self.assertIn("checks script paths", detail)
        self.assertIn("unexpected result", detail)
        self.assertNotIn("at runCheck", detail)
        (_result, verbose), _launches = self.run_with([done(1, text.encode("utf-8"))], [], include_tail=True)
        self.assertIn("unexpected result", verbose)
        self.assertIn("at runCheck", verbose)

    def test_py_assertion_survives_traceback_and_unittest_footer(self):
        text = b"FAIL: test_paths\nTraceback (most recent call last):\nAssertionError: bad path\nFAILED (failures=1)\n"
        (result, detail), _launches = self.run_with([done(1, text)], [])
        self.assertEqual(result, "failed")
        self.assertEqual(detail, "FAIL: test_paths | AssertionError: bad path")

    def test_tap_retains_inline_or_indented_assertion(self):
        for diagnostic in ("error: 'unexpected result'", "error: |-\n      unexpected result"):
            with self.subTest(diagnostic=diagnostic):
                text = f"TAP version 13\nnot ok 1 - checks paths\n  ---\n    {diagnostic}\n  ...\n# fail 1\n"
                (result, detail), _launches = self.run_with([done(1, text.encode("utf-8"))], [])
                self.assertEqual(result, "failed")
                self.assertIn("checks paths", detail)
                self.assertIn("unexpected result", detail)

    def test_empty_output_reports_exit_status(self):
        (result, detail), _launches = self.run_with([done(7)], [])
        self.assertEqual(result, "failed")
        self.assertIn("status 7", detail)

    def test_repeat_timeout_reports_last_available_output_and_keeps_its_status(self):
        (result, detail), launches = self.run_with(
            [timeout(b"first launch\n"), timeout(b"running path check \xff\n")], [3.0, None])
        self.assertEqual((result, launches), (testing.TIMED_OUT, 2))
        self.assertIn("cause is unknown", detail)
        self.assertIn("Last output from launch 2: running path check \ufffd", detail)
        self.assertNotIn("first launch", detail)
        (result, detail), _launches = self.run_with([timeout(b"first launch"), timeout()], [2.0, 1.0])
        self.assertEqual(result, "failed")
        self.assertIn("Last output from launch 1: first launch", detail)

    def test_wait_ends_at_its_bound_when_the_load_stays_high(self):
        clock = iter(range(0, 100000, 100))  # Each reading of the clock is 100 seconds later.
        with mock.patch.object(testing.time, "monotonic", side_effect=lambda: next(clock)):
            (result, _detail), launches = self.run_with([timeout(), done(0)], [50.0] * 100)
        self.assertEqual(result, "passed")
        self.assertEqual(launches, 2)
        self.assertEqual(len(self.sleeps), 2)  # Clock readings 100 and 200 are inside the 300-second bound; 300 ends it.

    def test_no_load_average_skips_the_wait_but_still_reruns_once(self):
        # Windows has no os.getloadavg.
        with mock.patch.object(testing.os, "getloadavg", side_effect=AttributeError, create=True), \
                mock.patch.object(testing.processes, "run", side_effect=[timeout(), done(0)]) as launch:
            self.assertEqual(testing.run_test(self.root, "test_x.py")[0], "passed")
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(self.sleeps, [])
        with mock.patch.object(testing.os, "getloadavg", side_effect=AttributeError, create=True), \
                mock.patch.object(testing.processes, "run", side_effect=[timeout(), timeout()]) as launch:
            result, detail = testing.run_test(self.root, "test_x.py")
        self.assertEqual(result, testing.TIMED_OUT)
        self.assertEqual(launch.call_count, 2)
        self.assertIn("load average", detail)
        self.assertEqual(self.sleeps, [])

    def test_each_launch_gets_its_own_home_folder(self):
        homes = []

        def launch(cmd, **kwargs):
            homes.append(kwargs["env"]["HOME"])
            if len(homes) == 1:
                raise timeout()
            return done(0)

        with mock.patch.object(testing.processes, "run", side_effect=launch), \
                mock.patch.object(testing, "load_average", return_value=1.0):
            testing.run_test(self.root, "test_x.py")
        self.assertEqual(len(set(homes)), 2)

    def test_a_timed_out_test_never_counts_as_passed_when_staged(self):
        with mock.patch.object(testing, "run_test", return_value=(testing.TIMED_OUT, "timed out under load: 45")), \
                mock.patch.object(testing, "missing_tests", return_value=None), \
                mock.patch.object(testing, "stage_module", return_value=testing.Stage()), \
                mock.patch.object(testing, "_stage_own_tests"):
            item = mock.Mock(data={"tests": ["t.py"]})
            item.name = "h"
            module = mock.Mock()
            module.name = "m"
            failure = testing.run_staged_tests(mock.Mock(), mock.Mock(), module, [module], item, mock.Mock())
        self.assertIn("timed out under load", failure)


if __name__ == "__main__":
    unittest.main()
