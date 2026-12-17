"""Scoped startup context remains visible when hooks fill the app budget."""
import io
import json
import os
import unittest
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
        stdout, stderr = mock.Mock(buffer=io.BytesIO()), mock.Mock(buffer=io.BytesIO())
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
