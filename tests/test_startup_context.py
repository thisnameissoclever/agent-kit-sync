"""Scoped startup context remains visible when hooks fill the app budget."""
import io
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import ROOT

from agent_kit_sync import dispatch, startup_sections


class StartupContextTests(unittest.TestCase):
    def run_dispatch(self, results):
        hooks = [dict(result["hook"], events=["session_start"]) for result in results]
        index = {"hooks": hooks, "copies": {"x": {"scoped": True}}}
        selection = startup_sections.Selection([startup_sections.Section("sample", "/project/rules.md", "rules", False)])
        stdin = mock.Mock(buffer=io.BytesIO(b"{}"))
        stdin.isatty.return_value = False
        stdout = mock.Mock(buffer=io.BytesIO())
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        with mock.patch("builtins.open", mock.mock_open(read_data=json.dumps(index))), \
                mock.patch.object(dispatch.sys, "stdin", stdin), mock.patch.object(dispatch.sys, "stdout", stdout), \
                mock.patch.object(dispatch.sys, "stderr", stderr), \
                mock.patch.object(startup_sections, "selection_for", return_value=selection), \
                mock.patch.object(startup_sections, "clear_failure"), \
                mock.patch.object(dispatch, "run_one", side_effect=results), \
                mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_TEST": "1"}):
            code = dispatch.main("/fake", "/launcher", "claude", "session_start")
        return code, stdout.buffer.getvalue(), stderr.buffer.getvalue()

    @staticmethod
    def native(text, json_output=False, code=0):
        output = json.dumps({"hookSpecificOutput": {"additionalContext": text}}).encode() if json_output else text.encode()
        return {"hook": {"protocol": "native", "module": "sample", "name": "hook"}, "code": code, "stdout": output, "stderr": b""}

    def test_oversized_json_and_multiple_plain_hooks_keep_pointer_first_and_context(self):
        text = "x" * 50000 + "😀end"
        for results in ([self.native(text, True)], [self.native(text), self.native("second😀")]):
            with self.subTest(hooks=len(results)):
                code, output, _ = self.run_dispatch(results)
                self.assertEqual(code, 0)
                context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
                self.assertTrue(context.startswith(startup_sections.POINTER))
                self.assertIn("/project/rules.md", context[:startup_sections.INLINE_LIMIT])
                for result in results:
                    raw = json.loads(result["stdout"])["hookSpecificOutput"]["additionalContext"] if result["stdout"].startswith(b"{") else result["stdout"].decode()
                    self.assertIn(raw, context)

    def test_normal_order_and_exit_two(self):
        code, output, _ = self.run_dispatch([self.native("hook")])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["hookSpecificOutput"]["additionalContext"].startswith("hook"))
        result = self.native("blocked", code=2)
        code, output, _ = self.run_dispatch([result])
        self.assertEqual((code, output), (2, result["stdout"]))

    def test_missing_startup_module_preserves_hook_context_and_reports_error(self):
        original_import = __import__

        def fail_startup(name, globals=None, locals=None, fromlist=(), level=0):
            if fromlist and "startup_sections" in fromlist:
                raise ImportError("module unavailable")
            return original_import(name, globals, locals, fromlist, level)

        with mock.patch("builtins.__import__", side_effect=fail_startup):
            code, output, error = self.run_dispatch([self.native("ordinary hook context")])
        self.assertEqual(code, 0)
        self.assertEqual(output, b"ordinary hook context")
        self.assertIn(b"module unavailable", error)

    def test_scoped_report_does_not_read_nonregular_copy(self):
        from agent_kit_sync import commands

        layout = SimpleNamespace(state=Path("state"), project_sections=Path("sections"))
        machine = SimpleNamespace(apps=[], app_homes={})
        index = SimpleNamespace(copies={"sample": {"scoped": True, "path": "sections/special"}})
        with mock.patch.object(commands, "inside_without_links", return_value=True), \
                mock.patch.object(Path, "exists", return_value=True), \
                mock.patch.object(Path, "is_file", return_value=False), \
                mock.patch.object(commands, "read_or_none") as read:
            _, problems = commands.scoped_report(layout, machine, index)
        read.assert_not_called()
        self.assertTrue(any("regular file" in problem for problem in problems), problems)
