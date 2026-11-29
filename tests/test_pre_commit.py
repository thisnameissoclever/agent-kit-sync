"""The repository's own pre-commit check, scripts/pre-commit, run as Git runs it: as a program in a
repository with staged changes, launched here through agent_kit_sync.processes."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

from support import ROOT, git, remove_tree
from agent_kit_sync import processes

HOOK = ROOT / "scripts" / "pre-commit"


class PreCommitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aks-pre-commit-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        git(None, "init", "-q", str(self.repo))
        self.list = self.home / ".agent-kit-sync" / "contributor-blocklist.txt"

    def tearDown(self):
        remove_tree(self.tmp)

    def stage(self, text):
        (self.repo / "notes.md").write_text(text, encoding="utf-8")
        git(self.repo, "add", "notes.md")

    def write_list(self, text):
        self.list.parent.mkdir(parents=True, exist_ok=True)
        self.list.write_text(text, encoding="utf-8")

    def run_hook(self):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        result = processes.run([sys.executable, str(HOOK)], cwd=str(self.repo), env=env, stdout=-1, stderr=-1, timeout=60)
        return result.returncode, result.stderr.decode("utf-8", "replace")

    def test_without_the_list_it_says_nothing_was_checked_and_lets_the_commit_through(self):
        self.stage("Plain text.\n")
        code, error = self.run_hook()
        self.assertEqual(code, 0)
        self.assertIn(str(self.list), error)
        self.assertIn("not checked", error)
        self.assertIn("CONTRIBUTING.md", error)

    def test_without_the_list_python_cache_files_are_still_refused(self):
        (self.repo / "__pycache__").mkdir()
        (self.repo / "__pycache__" / "notes.cpython-313.pyc").write_bytes(b"\x00cache")
        git(self.repo, "add", "-f", "__pycache__/notes.cpython-313.pyc")
        code, error = self.run_hook()
        self.assertEqual(code, 1)
        self.assertIn("Python cache files", error)
        self.assertIn("not checked for terms", error)

    def test_without_the_list_binary_files_are_still_refused(self):
        (self.repo / "picture.bin").write_bytes(b"\x00\x01\x02binary\x00")
        git(self.repo, "add", "picture.bin")
        code, error = self.run_hook()
        self.assertEqual(code, 1)
        self.assertIn("binary files", error)
        self.assertIn("picture.bin", error)

    def test_a_list_with_no_terms_says_no_terms_were_checked(self):
        self.write_list("# only a comment\n\n")
        self.stage("Plain text.\n")
        code, error = self.run_hook()
        self.assertEqual(code, 0)
        self.assertIn(str(self.list), error)
        self.assertIn("no terms", error)

    def test_a_listed_term_still_refuses_the_commit(self):
        self.write_list("Example Corp\n")
        self.stage("Ask Example Corp first.\n")
        code, error = self.run_hook()
        self.assertEqual(code, 1)
        self.assertIn("Example Corp", error)

    def test_a_clean_commit_with_a_list_passes_without_a_warning(self):
        self.write_list("Example Corp\n")
        self.stage("Plain text.\n")
        self.assertEqual(self.run_hook(), (0, ""))


if __name__ == "__main__":
    unittest.main()
