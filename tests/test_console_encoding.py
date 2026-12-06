"""Commands must not fail when they print a character the console encoding lacks."""

import io
import unittest
from unittest import mock

import support  # noqa: F401  (puts the package on the path)
from agent_kit_sync import cli


def cp1252_stream():
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="\n")


class ConsoleEncodingTests(unittest.TestCase):
    def test_a_character_the_code_page_lacks_is_escaped(self):
        raw, stream = cp1252_stream()
        cli.tolerate_console_encoding(stream)
        stream.write("passed \u2714 caf\u00e9\n")
        stream.flush()
        self.assertEqual(raw.getvalue(), b"passed \\u2714 caf\xe9\n")

    def test_without_it_the_same_write_fails(self):
        _, stream = cp1252_stream()
        with self.assertRaises(UnicodeEncodeError):
            stream.write("\u2714")

    def test_a_stream_that_cannot_be_reconfigured_is_left_alone(self):
        stream = io.StringIO()
        cli.tolerate_console_encoding(stream)
        stream.write("\u2714")
        self.assertEqual(stream.getvalue(), "\u2714")

    def test_with_no_arguments_it_applies_to_standard_output(self):
        raw, stream = cp1252_stream()
        with mock.patch.object(cli.sys, "stdout", stream), mock.patch.object(cli.sys, "stderr", io.StringIO()):
            cli.tolerate_console_encoding()
        stream.write("\u2714")
        stream.flush()
        self.assertEqual(raw.getvalue(), b"\\u2714")

    def test_a_closed_stream_does_not_stop_the_command(self):
        _, stream = cp1252_stream()
        stream.close()
        cli.tolerate_console_encoding(stream)

    def test_commands_other_than_hooks_tolerate_the_console(self):
        with mock.patch.object(cli, "tolerate_console_encoding") as tolerate, \
                mock.patch.object(cli, "cmd_test", return_value=0) as cmd_test:
            self.assertEqual(cli.main(["test", "some-module"]), 0)
        tolerate.assert_called_once_with()
        cmd_test.assert_called_once()

    def test_hook_commands_leave_the_protocol_stream_unchanged(self):
        for argv, handler in ((["hook", "claude", "stop"], "cmd_hook"), (["run-hook", "x"], "cmd_run_hook")):
            with mock.patch.object(cli, "tolerate_console_encoding") as tolerate, \
                    mock.patch.object(cli, handler, return_value=0):
                try:
                    cli.main(argv)
                except SystemExit:
                    self.fail(f"could not parse {argv}")
            tolerate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
