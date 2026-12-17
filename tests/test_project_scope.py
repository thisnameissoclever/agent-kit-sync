"""Which repository a folder belongs to is answered from Git's own files, the same way when recording a configured checkout and when matching a session.

The fixtures are real repositories made with Git, so the layouts are Git's own: main checkouts, linked worktrees, a separate Git folder, a submodule, and a separate clone. The resolver must give the answer Git gives for each of them without launching a process, and must report a broken or unreadable layout as unknown, with the nearest entry deciding.
"""

import ast
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

from support import ROOT, git, remove_tree

from agent_kit_sync import processes, project_scope
from agent_kit_sync.fsutil import atomic_write
from agent_kit_sync.project_scope import (
    ABSENT, FOUND, MATCH, NONE, NO_MATCH, PRESENT, REJECTED, UNKNOWN,
    Project, resolved_path, check_project_name, discover, identify, identify_at, match_session, path_key, same_path,
)

MAIN = "sample app"
UNICODE_MAIN = "caf\u00e9-backend"
SEPARATE = "sample-sep"


PROCESS_STARTERS = ("system", "popen", "fork", "forkpty", "posix_spawn", "exec", "spawn", "startfile")


def make_repo(path, *args):
    """A repository at `path` with one commit."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if "--separate-git-dir" in args:
        Path(args[args.index("--separate-git-dir") + 1]).parent.mkdir(parents=True, exist_ok=True)
    git(None, "init", "-q", "-b", "main", *args, str(path))
    git(path, "commit", "-q", "--allow-empty", "-m", "first")
    return Path(path)


@contextmanager
def no_process_launches():
    """Fail the test if anything inside the block starts a process."""
    def refuse(*unused, **unused_too):
        raise AssertionError("a process was launched")
    with ExitStack() as stack:
        targets = [(subprocess.Popen, "__init__"), (processes, "run"), (processes, "popen")]
        targets += [(os, name) for name in dir(os) if name.startswith(PROCESS_STARTERS) and callable(getattr(os, name))]
        for target, name in targets:
            stack.enter_context(mock.patch.object(target, name, refuse))
        yield


def case_insensitive(folder) -> bool:
    probe = Path(folder) / "CaseProbe"
    probe.mkdir()
    try:
        return (Path(folder) / "caseprobe").exists()
    finally:
        probe.rmdir()


class World(unittest.TestCase):
    """Repositories under one temporary folder, built once for the read-only checks."""

    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="project-scope-"))
        try:
            cls._build()
        except BaseException:
            remove_tree(cls.base)
            raise

    @classmethod
    def _build(cls):
        base = cls.base
        cls.projects = base / "projects"
        projects = cls.projects
        projects.mkdir()
        cls.main = make_repo(projects / MAIN)
        cls.unicode_main = make_repo(projects / UNICODE_MAIN)
        git(cls.unicode_main, "checkout", "-q", "--detach")
        cls.separate = make_repo(projects / SEPARATE, "--separate-git-dir", str(base / "metadata" / "sep.git"))
        (projects / "plain" / "inner").mkdir(parents=True)
        git(None, "init", "-q", "--bare", str(projects / "bare-repo"))
        # Linked worktrees: beside the main checkout, detached, and inside it where agents put them.
        cls.feature = base / "worktrees" / "sample" / "feature"
        git(cls.main, "worktree", "add", "-q", str(cls.feature), "-b", "feature")
        cls.detached = base / "worktrees" / "sample" / "detached"
        git(cls.main, "worktree", "add", "-q", "--detach", str(cls.detached))
        cls.claude_tree = cls.main / ".claude" / "worktrees" / "agent one"
        git(cls.main, "worktree", "add", "-q", str(cls.claude_tree), "-b", "agent-one")
        cls.dot_tree = cls.main / ".worktrees" / "w2"
        git(cls.main, "worktree", "add", "-q", str(cls.dot_tree), "-b", "w2")
        cls.separate_tree = base / "worktrees" / "separate" / "tree"
        git(cls.separate, "worktree", "add", "-q", str(cls.separate_tree), "-b", "sep-tree")
        cls.linked_in_projects = projects / "linked-here"
        git(cls.main, "worktree", "add", "-q", str(cls.linked_in_projects), "-b", "here")
        # Folders that look inside the main checkout but belong to other repositories.
        cls.foreign_nested = make_repo(cls.main / "vendor" / "foreign")
        source = make_repo(base / "upstream" / "sub-source")
        git(cls.main, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "deps/sub")
        cls.submodule = cls.main / "deps" / "sub"
        git(None, "clone", "-q", str(cls.main), str(base / "elsewhere" / MAIN))
        cls.clone = base / "elsewhere" / MAIN
        for deeper in (cls.main / "src" / "deep", cls.feature / "src", cls.submodule / "src", cls.foreign_nested / "src"):
            deeper.mkdir(parents=True)
        (base / "empty").mkdir()
        cls.links = base / "links"
        cls.links.mkdir()
        cls.link_available = True
        try:
            os.symlink(cls.main, cls.links / "main-link", target_is_directory=True)
            os.symlink(cls.main / "src" / "deep", cls.links / "deep-link", target_is_directory=True)
        except (OSError, NotImplementedError):
            cls.link_available = False
        cls.recorded = discover(projects, [MAIN, UNICODE_MAIN, SEPARATE]).projects()

    @classmethod
    def tearDownClass(cls):
        remove_tree(cls.base)

    def matched(self, folder):
        return sorted(m.name for m in match_session(folder, self.recorded) if m.state == MATCH)


class MembershipTests(World):
    def expectations(self):
        rows = [
            ("main checkout", self.main, [MAIN]),
            ("nested folder in main", self.main / "src" / "deep", [MAIN]),
            ("linked worktree beside it", self.feature, [MAIN]),
            ("folder in a linked worktree", self.feature / "src", [MAIN]),
            ("detached linked worktree", self.detached, [MAIN]),
            ("worktree under .claude/worktrees", self.claude_tree, [MAIN]),
            ("worktree under .worktrees", self.dot_tree, [MAIN]),
            ("linked worktree in the projects folder", self.linked_in_projects, [MAIN]),
            ("detached main checkout with Unicode name", self.unicode_main, [UNICODE_MAIN]),
            ("main checkout with separate Git metadata", self.separate, [SEPARATE]),
            ("worktree of separate Git metadata", self.separate_tree, [SEPARATE]),
            ("separate clone elsewhere", self.clone, []),
            ("nested foreign repository", self.foreign_nested, []),
            ("folder in nested foreign repository", self.foreign_nested / "src", []),
            ("submodule", self.submodule, []),
            ("folder in a submodule", self.submodule / "src", []),
            ("ordinary folder in projects", self.projects / "plain" / "inner", []),
            ("folder outside any repository", self.base / "empty", []),
        ]
        if self.link_available:
            rows += [("symlink to main checkout", self.links / "main-link", [MAIN]), ("symlink to nested folder", self.links / "deep-link", [MAIN])]
        return rows

    def test_membership_uses_git_metadata_without_subprocess(self):
        # Git's own answers come first, outside the guard, to check the resolver against them.
        git_common = {}
        for label, folder, expected in self.expectations():
            if identify(folder).state == FOUND:
                # Let Git resolve parent components from the target of a directory link.
                answer = Path(git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
                self.assertTrue(answer.is_absolute(), answer)
                git_common[label] = answer
        with no_process_launches():
            for launch in (processes.run, subprocess.run, subprocess.check_output):
                with self.assertRaises(AssertionError):
                    launch([sys.executable, "-c", "pass"])
            records = discover(self.projects, [MAIN, UNICODE_MAIN, SEPARATE]).projects()
            self.assertEqual([p.name for p in records], [MAIN, UNICODE_MAIN, SEPARATE])
            for label, folder, expected in self.expectations():
                with self.subTest(label):
                    session = identify(folder)
                    self.assertNotEqual(session.state, UNKNOWN, session.detail)
                    names = sorted(m.name for m in match_session(folder, records) if m.state == MATCH)
                    self.assertEqual(names, expected)
                    if label in git_common:
                        self.assertTrue(same_path(session.checkout.common_dir, git_common[label]), (session.checkout.common_dir, git_common[label]))
                    if expected:
                        # The recorded checkout and the session's answer name the same shared Git folder.
                        record = next(p for p in records if p.name == expected[0])
                        self.assertEqual(path_key(session.checkout.common_dir), path_key(record.common_dir))

    def test_linked_worktrees_and_main_checkouts_are_told_apart(self):
        self.assertFalse(identify(self.main).checkout.linked)
        self.assertFalse(identify(self.separate).checkout.linked)
        self.assertFalse(identify(self.submodule).checkout.linked)
        for tree in (self.feature, self.detached, self.claude_tree, self.dot_tree, self.separate_tree):
            with self.subTest(tree=tree.name):
                found = identify(tree).checkout
                self.assertTrue(found.linked)
                self.assertEqual(found.root, resolved_path(tree))

    def test_submodule_is_its_own_repository(self):
        sub, parent = identify(self.submodule).checkout, identify(self.main).checkout
        self.assertEqual(sub.root, resolved_path(self.submodule))
        self.assertNotEqual(path_key(sub.common_dir), path_key(parent.common_dir))
        self.assertEqual(self.matched(self.submodule), [])

    def test_the_walk_stops_at_the_nearest_entry(self):
        self.assertEqual(identify(self.foreign_nested / "src").checkout.root, resolved_path(self.foreign_nested))
        self.assertEqual(identify(self.main / "src" / "deep").checkout.root, resolved_path(self.main))

    def test_a_file_path_is_judged_by_its_folder(self):
        target = self.main / "src" / "note.txt"
        target.write_text("x", encoding="utf-8")
        self.assertEqual(identify(target).checkout.root, resolved_path(self.main))

    def test_a_missing_start_folder_is_unknown(self):
        self.assertEqual(identify(self.base / "no-such-folder").state, UNKNOWN)
        self.assertEqual([m.state for m in match_session(self.base / "no-such-folder", self.recorded)], [UNKNOWN] * len(self.recorded))

    def test_no_repository_gives_none(self):
        found = identify(self.base / "empty")
        self.assertEqual(found.state, NONE)
        self.assertIsNone(found.checkout)

    def test_the_module_cannot_start_a_process(self):
        tree = ast.parse((ROOT / "agent_kit_sync" / "project_scope.py").read_bytes())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
                imported.update(alias.name for alias in node.names)
        self.assertEqual(imported & {"subprocess", "processes", "gitops", "multiprocessing", "pty"}, set())
        calls = {f"{n.func.value.id}.{n.func.attr}" for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)}
        self.assertEqual({call for call in calls if call.startswith("os.") and call[3:].startswith(PROCESS_STARTERS)}, set())


class DiscoveryTests(World):
    def test_each_kind_of_folder_gets_its_own_answer(self):
        names = [MAIN, UNICODE_MAIN, SEPARATE, "linked-here", "bare-repo", "plain", "missing", "../escape", "a/b"]
        result = {c.name: c for c in discover(self.projects, names).candidates}
        for name in (MAIN, UNICODE_MAIN, SEPARATE):
            self.assertEqual(result[name].state, PRESENT, result[name].detail)
        self.assertEqual(result[MAIN].project.root, str(resolved_path(self.main)))
        self.assertEqual(result[MAIN].project.common_dir, str(identify(self.main).checkout.common_dir))
        self.assertEqual(result[SEPARATE].project.common_dir, str(resolved_path(self.base / "metadata" / "sep.git")))
        self.assertEqual(result["linked-here"].state, REJECTED)
        self.assertIn("linked worktree", result["linked-here"].detail)
        self.assertEqual(result["bare-repo"].state, REJECTED)
        self.assertIn("bare repository", result["bare-repo"].detail)
        self.assertEqual(result["plain"].state, REJECTED)
        self.assertEqual(result["missing"].state, ABSENT)
        self.assertEqual(result["../escape"].state, REJECTED)
        self.assertEqual(result["a/b"].state, REJECTED)

    def test_a_subfolder_of_another_repository_is_not_a_checkout(self):
        (self.main / "tools").mkdir(exist_ok=True)
        result = discover(self.main, ["tools"]).candidates[0]
        self.assertEqual(result.state, REJECTED)
        self.assertIn("ordinary folder", result.detail)

    def test_names_that_resolve_to_one_checkout_are_reported_as_aliases(self):
        if not self.link_available:
            self.skipTest("symbolic links are not available")
        folder = self.base / "alias-projects"
        folder.mkdir()
        os.symlink(self.main, folder / "second-name", target_is_directory=True)
        os.symlink(self.main, folder / "third-name", target_is_directory=True)
        found = discover(folder, ["third-name", "second-name"])
        self.assertEqual(found.aliases, (("second-name", "third-name"),))
        self.assertEqual([c.state for c in found.candidates], [PRESENT, PRESENT])

    def test_an_unreadable_projects_folder_makes_every_name_unknown(self):
        found = discover(self.base / "no-projects-folder", [MAIN, "other"])
        self.assertEqual([c.state for c in found.candidates], [UNKNOWN, UNKNOWN])
        self.assertIn("projects folder", found.candidates[0].detail)
        plain_file = self.base / "a-file"
        plain_file.write_text("x", encoding="utf-8")
        self.assertEqual(discover(plain_file, [MAIN]).candidates[0].state, UNKNOWN)

    def test_project_names_must_be_one_literal_folder_name(self):
        for fine in ("sample-app", "Sample App", "caf\u00e9-backend", "a.b", "COM", "x" * 100, "{a,b}"):
            with self.subTest(fine=fine):
                self.assertIsNone(check_project_name(fine))
        for bad in ("", ".", "..", "a/b", "a\\b", "/abs", "C:", "C:\\x", "x:y", "a\x00b", "a\nb", "a\x85b", "a*", "a?", "a[1]", "a<b", "a|b",
                    "trail.", "trail ", "CON", "con", "NUL.txt", "Com1", "lpt9.log", "COM\u00b9", "conin$", "CONOUT$", " lead", "con .txt", None, 5):
            with self.subTest(bad=bad):
                self.assertIsNotNone(check_project_name(bad))


class ChangeTests(unittest.TestCase):
    """Layouts that change or break, each built fresh."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="project-scope-change-"))
        self.addCleanup(remove_tree, self.base)
        self.projects = self.base / "projects"
        self.projects.mkdir()

    def test_resolver_follows_a_project_appearing_moving_and_returning(self):
        self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, ABSENT)
        make_repo(self.projects / "sample-app")
        first = discover(self.projects, ["sample-app"]).projects()
        self.assertEqual(len(first), 1)
        os.rename(self.projects / "sample-app", self.projects / "renamed")
        self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, ABSENT)
        self.assertEqual([m.state for m in match_session(self.projects / "renamed", first)], [NO_MATCH])
        os.rename(self.projects / "renamed", self.projects / "sample-app")
        self.assertEqual([m.state for m in match_session(self.projects / "sample-app", first)], [MATCH])
        remove_tree(self.projects / "sample-app")
        make_repo(self.projects / "sample-app")
        again = discover(self.projects, ["sample-app"]).projects()
        # A replacement at the same real paths has the same path identity, so the old record still matches it.
        self.assertEqual(again[0].root, first[0].root)
        self.assertEqual(path_key(again[0].common_dir), path_key(first[0].common_dir))

    def test_a_replaced_clone_does_not_match_the_old_record(self):
        make_repo(self.projects / "sample-app")
        record = discover(self.projects, ["sample-app"]).projects()
        os.rename(self.projects / "sample-app", self.base / "moved-away")
        make_repo(self.projects / "sample-app", "--separate-git-dir", str(self.base / "other.git"))
        result = match_session(self.projects / "sample-app", record)[0]
        self.assertEqual(result.state, NO_MATCH)
        self.assertIn("different Git folder", result.detail)
        self.assertEqual([m.state for m in match_session(self.base / "moved-away", record)], [NO_MATCH])

    def test_a_surviving_worktree_does_not_match_once_the_named_checkout_is_gone(self):
        main = make_repo(self.projects / "sample-app", "--separate-git-dir", str(self.base / "metadata" / "app.git"))
        tree = self.base / "trees" / "one"
        git(main, "worktree", "add", "-q", str(tree), "-b", "one")
        record = discover(self.projects, ["sample-app"]).projects()
        self.assertEqual([m.state for m in match_session(tree, record)], [MATCH])
        remove_tree(main)
        self.assertEqual(identify(tree).state, FOUND)
        gone = match_session(tree, record)[0]
        self.assertEqual(gone.state, NO_MATCH)
        self.assertIn("absent", gone.detail)
        self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, ABSENT)

    def test_a_broken_pointer_after_a_move_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        inside = main / ".claude" / "worktrees" / "agent"
        git(main, "worktree", "add", "-q", str(inside), "-b", "agent")
        record = discover(self.projects, ["sample-app"]).projects()
        os.rename(main, self.projects / "moved")
        moved_tree = self.projects / "moved" / ".claude" / "worktrees" / "agent"
        broken = identify(moved_tree)
        self.assertEqual(broken.state, UNKNOWN)
        self.assertIn("points to", broken.detail)
        self.assertEqual([m.state for m in match_session(moved_tree, record)], [UNKNOWN])
        # The enclosing repository is intact, and the nearest entry still decides.
        self.assertEqual(identify(self.projects / "moved").state, FOUND)

    def test_relative_pointers_with_forward_slashes_resolve_from_their_own_folders(self):
        main = make_repo(self.projects / "sample app")
        tree = self.base / "trees" / "rel tree"
        git(main, "worktree", "add", "-q", str(tree), "-b", "rel")
        git_dir = next((main / ".git" / "worktrees").iterdir())
        self.assertTrue(git_dir.is_dir(), list((main / ".git" / "worktrees").iterdir()))
        relative_dir = os.path.relpath(git_dir, tree).replace(os.sep, "/")
        # Git for Windows hides this file, which prevents truncating it in place.
        atomic_write(tree / ".git", ("gitdir: " + relative_dir + "\r\n").encode())
        (git_dir / "commondir").write_bytes(b"../..\n")
        found = identify(tree)
        self.assertEqual(found.state, FOUND, found.detail)
        self.assertTrue(found.checkout.linked)
        self.assertEqual(found.checkout.git_dir, resolved_path(git_dir))
        self.assertEqual(found.checkout.common_dir, resolved_path(main / ".git"))
        record = discover(self.projects, ["sample app"]).projects()
        self.assertEqual([m.state for m in match_session(tree, record)], [MATCH])

    def test_an_absolute_commondir_is_used_as_given(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "abs"
        git(main, "worktree", "add", "-q", str(tree), "-b", "abs")
        git_dir = next((main / ".git" / "worktrees").iterdir())
        (git_dir / "commondir").write_bytes((str(main / ".git") + "\n").encode())
        self.assertEqual(identify(tree).checkout.common_dir, resolved_path(main / ".git"))

    def test_malformed_git_metadata_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        record = discover(self.projects, ["sample-app"]).projects()
        broken = main / "broken"
        broken.mkdir()
        cases = {
            "gitfile without prefix": lambda: (broken / ".git").write_bytes(b"not a gitfile\n"),
            "empty gitfile": lambda: (broken / ".git").write_bytes(b"gitdir: \n"),
            "gitfile to nowhere": lambda: (broken / ".git").write_bytes(b"gitdir: ../no-such-dir\n"),
            "gitfile with null byte": lambda: (broken / ".git").write_bytes(b"gitdir: a\0b\n"),
            "oversize gitfile": lambda: (broken / ".git").write_bytes(b"gitdir: " + b"x" * 70000),
            "empty git folder": lambda: (broken / ".git").mkdir(),
        }
        for label, build in cases.items():
            with self.subTest(label):
                if (broken / ".git").is_dir():
                    shutil.rmtree(broken / ".git")
                elif (broken / ".git").exists():
                    (broken / ".git").unlink()
                build()
                found = identify(broken)
                self.assertEqual(found.state, UNKNOWN)
                self.assertTrue(found.detail)
                self.assertEqual([m.state for m in match_session(broken, record)], [UNKNOWN])
        for label, change in (("HEAD with garbage", lambda g: (g / "HEAD").write_bytes(b"garbage\n")),
                              ("HEAD with a reference outside refs", lambda g: (g / "HEAD").write_bytes(b"ref: garbage\n")),
                              ("HEAD missing", lambda g: (g / "HEAD").unlink()),
                              ("objects missing", lambda g: remove_tree(g / "objects")),
                              ("refs missing", lambda g: shutil.rmtree(g / "refs"))):
            with self.subTest(label):
                other = make_repo(self.base / ("damaged " + label.split()[0] + label.split()[-1]))
                change(other / ".git")
                self.assertEqual(identify(other).state, UNKNOWN)
                self.assertEqual(discover(self.base, [other.name]).candidates[0].state, UNKNOWN)

    @unittest.skipIf(sys.platform.startswith("win"), "Windows folder names cannot end in a space")
    def test_a_path_ending_in_a_space_is_kept_as_git_keeps_it(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "spaced"
        git(main, "worktree", "add", "-q", str(tree), "-b", "spaced")
        git_dir = next((main / ".git" / "worktrees").iterdir())
        spaced = git_dir.with_name("spaced ")
        git_dir.rename(spaced)
        (tree / ".git").write_bytes(("gitdir: " + str(spaced) + "\r\n").encode())
        self.assertEqual(identify(tree).checkout.git_dir, resolved_path(spaced))
        (tree / ".git").write_bytes(("gitdir: " + str(spaced).rstrip() + "\n").encode())
        self.assertEqual(identify(tree).state, UNKNOWN)

    def test_a_git_folder_with_its_own_commondir_is_a_linked_checkout(self):
        main = make_repo(self.projects / "sample-app")
        folder = self.base / "odd"
        (folder / ".git").mkdir(parents=True)
        (folder / ".git" / "HEAD").write_bytes(b"ref: refs/heads/odd\n")
        (folder / ".git" / "commondir").write_bytes((str(main / ".git") + "\n").encode())
        found = identify(folder)
        self.assertEqual(found.state, FOUND, found.detail)
        self.assertTrue(found.checkout.linked)
        self.assertEqual(found.checkout.common_dir, resolved_path(main / ".git"))

    def test_a_bad_commondir_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "bad"
        git(main, "worktree", "add", "-q", str(tree), "-b", "bad")
        git_dir = next((main / ".git" / "worktrees").iterdir())
        empty = self.base / "empty-shared"
        empty.mkdir()
        for label, content in (("points nowhere", b"../../no-such-folder\n"), ("is empty", b"\n"), ("is not a repository", (str(empty) + "\n").encode())):
            with self.subTest(label):
                (git_dir / "commondir").write_bytes(content)
                self.assertEqual(identify(tree).state, UNKNOWN)

    def test_unreadable_bytes_in_git_files_give_unknown(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "bytes"
        git(main, "worktree", "add", "-q", str(tree), "-b", "bytes")
        with mock.patch.object(os, "fsdecode", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")):
            found = identify(tree)
        self.assertEqual(found.state, UNKNOWN)
        self.assertIn("cannot read the Git files", found.detail)

    def test_a_record_notices_a_main_checkout_that_became_something_else(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "now-linked"
        git(main, "worktree", "add", "-q", str(tree), "-b", "now-linked")
        shared = str(identify(main).checkout.common_dir)
        became_linked = Project("sample-app", str(resolved_path(tree)), shared)
        self.assertEqual(match_session(main, [became_linked])[0].state, NO_MATCH)
        self.assertIn("linked worktree", match_session(main, [became_linked])[0].detail)
        if not hasattr(os, "symlink"):
            return
        link = self.base / "link-to-main"
        try:
            os.symlink(main, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        resolves_elsewhere = Project("sample-app", str(link), shared)
        moved = match_session(main, [resolves_elsewhere])[0]
        self.assertEqual(moved.state, NO_MATCH)
        self.assertIn("now resolves to", moved.detail)

    def test_a_file_named_as_a_project_and_repeated_names(self):
        (self.projects / "just-a-file").write_text("x", encoding="utf-8")
        make_repo(self.projects / "sample-app")
        found = discover(self.projects, ["just-a-file", "sample-app", "sample-app"])
        self.assertEqual([c.name for c in found.candidates], ["just-a-file", "sample-app"])
        self.assertEqual(found.candidates[0].state, REJECTED)
        self.assertEqual(found.aliases, ())

    def test_a_project_name_that_is_a_dangling_link_is_unknown(self):
        try:
            os.symlink(self.base / "nowhere", self.projects / "dangling-name")
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        self.assertEqual(discover(self.projects, ["dangling-name"]).candidates[0].state, UNKNOWN)

    def test_a_path_that_cannot_be_resolved_is_unknown(self):
        self.assertEqual([c.state for c in discover("not\0a-folder", [MAIN]).candidates], [UNKNOWN])
        for call in (identify, identify_at):
            with self.subTest(call=call.__name__):
                self.assertEqual(call("not\0a-path").state, UNKNOWN)
        self.assertEqual([m.state for m in match_session("not\0a-path", [Project("x", str(self.base), str(self.base))])], [UNKNOWN])

    def test_names_that_cannot_be_compared_are_rejected_and_repeats_dropped(self):
        make_repo(self.projects / "sample-app")
        found = discover(self.projects, [["a"], "sample-app", None, "sample-app", "Sample-App"])
        states = [(c.state) for c in found.candidates]
        self.assertEqual(states[:3], [REJECTED, PRESENT, REJECTED])
        self.assertEqual(len(found.candidates), 4)

    @unittest.skipIf(sys.platform.startswith("win") or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions and an ordinary user")
    def test_a_bare_repository_with_an_unreadable_head_is_unknown(self):
        git(None, "init", "-q", "--bare", str(self.projects / "bare-denied"))
        self.assertEqual(discover(self.projects, ["bare-denied"]).candidates[0].state, REJECTED)
        head = self.projects / "bare-denied" / "HEAD"
        os.chmod(head, 0)
        try:
            self.assertEqual(discover(self.projects, ["bare-denied"]).candidates[0].state, UNKNOWN)
        finally:
            os.chmod(head, 0o644)

    def test_a_recorded_checkout_with_broken_git_files_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        record = discover(self.projects, ["sample-app"]).projects()
        other = make_repo(self.base / "other")
        self.assertEqual([m.state for m in match_session(other, record)], [NO_MATCH])
        (main / ".git" / "HEAD").write_bytes(b"garbage\n")
        self.assertEqual([m.state for m in match_session(other, record)], [UNKNOWN])

    def test_a_folder_with_head_files_but_no_repository_is_an_ordinary_folder(self):
        for label, files in (("garbage head", {"HEAD": b"garbage\n"}), ("head without objects", {"HEAD": b"ref: refs/heads/main\n"})):
            with self.subTest(label):
                folder = self.projects / label.replace(" ", "-")
                folder.mkdir()
                for name, data in files.items():
                    (folder / name).write_bytes(data)
                self.assertEqual(discover(self.projects, [folder.name]).candidates[0].state, REJECTED)

    @unittest.skipIf(sys.platform.startswith("win") or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions and an ordinary user")
    def test_a_denied_look_inside_the_projects_folder_gives_unknown_for_each_name(self):
        make_repo(self.projects / "sample-app")
        mode = stat.S_IMODE(os.stat(self.projects).st_mode)
        os.chmod(self.projects, 0o600)
        try:
            self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, UNKNOWN)
        finally:
            os.chmod(self.projects, mode)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_git_entry_that_is_neither_folder_nor_file_is_unknown(self):
        folder = self.base / "odd-entry"
        folder.mkdir()
        os.mkfifo(folder / ".git")
        found = identify(folder)
        self.assertEqual(found.state, UNKNOWN)
        self.assertIn("neither a folder nor a file", found.detail)

    def test_a_commondir_that_cannot_be_inspected_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        tree = self.base / "trees" / "denied"
        git(main, "worktree", "add", "-q", str(tree), "-b", "denied")
        real_lstat = os.lstat
        def lstat(path, *args, **kwargs):
            if os.path.basename(os.fspath(path)) == "commondir":
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real_lstat(path, *args, **kwargs)
        with mock.patch.object(os, "lstat", lstat):
            found = identify(tree)
        self.assertEqual(found.state, UNKNOWN)
        self.assertIn("commondir", found.detail)

    def test_a_lone_surrogate_in_a_name_is_rejected(self):
        self.assertIsNotNone(check_project_name("a\ud800b"))
        self.assertEqual(discover(self.projects, ["a\ud800b"]).candidates[0].state, REJECTED)

    def test_head_forms_git_accepts(self):
        main = make_repo(self.projects / "sample-app")
        oid = git(main, "rev-parse", "HEAD").strip()
        self.assertEqual(len(oid), 40)
        for label, content in (("object name", oid + "\n"), ("symbolic without a space", "ref:refs/heads/main\n"), ("symbolic with a tab", "ref:\trefs/heads/main\n"),
                               ("symbolic with a line ending", "ref:\r\nrefs/heads/main\n")):
            with self.subTest(label):
                (main / ".git" / "HEAD").write_bytes(content.encode())
                self.assertEqual(identify(main).state, FOUND)

    def test_an_object_name_of_the_wrong_length_is_unknown(self):
        main = make_repo(self.projects / "sample-app")
        oid = git(main, "rev-parse", "HEAD").strip()
        for label, content in (("doubled", oid * 2), ("truncated", oid[:30]), ("form feed after ref:", "ref:\x0crefs/heads/main")):
            with self.subTest(label):
                (main / ".git" / "HEAD").write_bytes((content + "\n").encode())
                self.assertEqual(identify(main).state, UNKNOWN)

    def test_a_git_symlink_to_a_real_git_folder_is_followed(self):
        main = make_repo(self.projects / "sample-app")
        folder = self.base / "via-link"
        folder.mkdir()
        try:
            os.symlink(main / ".git", folder / ".git", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        found = identify(folder)
        self.assertEqual(found.state, FOUND, found.detail)
        self.assertEqual(found.checkout.git_dir, resolved_path(main / ".git"))

    def test_an_oversize_head_in_an_ordinary_folder_is_not_a_repository(self):
        folder = self.projects / "big-head"
        folder.mkdir()
        (folder / "HEAD").write_bytes(b"x" * 70000)
        self.assertEqual(discover(self.projects, [folder.name]).candidates[0].state, REJECTED)

    def test_a_name_the_filesystem_encoding_cannot_store_is_rejected(self):
        with mock.patch.object(os, "fsencode", side_effect=UnicodeEncodeError("ascii", "x", 0, 1, "cannot encode")):
            self.assertIsNotNone(check_project_name("sample-app"))
            self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, REJECTED)

    def test_a_folder_named_head_in_a_candidate_is_an_ordinary_folder(self):
        folder = self.projects / "head-is-a-folder"
        (folder / "HEAD").mkdir(parents=True)
        self.assertEqual(discover(self.projects, [folder.name]).candidates[0].state, REJECTED)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_named_pipe_as_a_git_file_is_refused_without_waiting(self):
        import threading
        main = make_repo(self.projects / "sample-app")
        os.remove(main / ".git" / "HEAD")
        os.mkfifo(main / ".git" / "HEAD")
        bare_like = self.projects / "pipe-head"
        bare_like.mkdir()
        os.mkfifo(bare_like / "HEAD")
        answers = {}
        def look():
            answers["identify"] = identify(main).state
            answers["discover"] = discover(self.projects, ["pipe-head"]).candidates[0].state
        worker = threading.Thread(target=look, daemon=True)
        worker.start()
        worker.join(20)
        self.assertFalse(worker.is_alive(), "a read waited on a named pipe")
        self.assertEqual(answers, {"identify": UNKNOWN, "discover": REJECTED})

    def test_a_dangling_git_symlink_is_unknown(self):
        folder = self.base / "dangling"
        folder.mkdir()
        try:
            os.symlink(self.base / "nowhere", folder / ".git")
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        self.assertEqual(identify(folder).state, UNKNOWN)

    @unittest.skipIf(sys.platform.startswith("win") or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions and an ordinary user")
    def test_a_denied_read_gives_unknown(self):
        make_repo(self.projects / "sample-app")
        record = discover(self.projects, ["sample-app"]).projects()
        mode = stat.S_IMODE(os.stat(self.projects / "sample-app").st_mode)
        os.chmod(self.projects / "sample-app", 0)
        try:
            self.assertEqual(discover(self.projects, ["sample-app"]).candidates[0].state, UNKNOWN)
            self.assertEqual([m.state for m in match_session(self.projects / "sample-app", record)], [UNKNOWN])
        finally:
            os.chmod(self.projects / "sample-app", mode)


class PathRuleTests(unittest.TestCase):
    def test_comparison_uses_resolved_paths(self):
        source = (ROOT / "agent_kit_sync" / "project_scope.py").read_text(encoding="utf-8")
        self.assertNotIn("samefile", source)
        self.assertNotIn("st_ino", source)

    def test_true_case_spells_each_component_as_its_folder_lists_it(self):
        if os.sep != "/":
            self.skipTest("the fake listing uses POSIX separators")
        listing = {"/": ["Users", "Other"], "/Users": ["Sample"], "/Users/Sample": ["Caf\u00e9", "cafe", "CAFE"], "/Users/Sample/Caf\u00e9": ["Repo"]}
        spelled = project_scope._true_case("/users/SAMPLE/cafe\u0301/repo", listdir=lambda folder: listing[folder])
        self.assertEqual(spelled, "/Users/Sample/Caf\u00e9/Repo")
        # An exact name wins even when another name matches ignoring case.
        self.assertEqual(project_scope._true_case("/Users/Sample/cafe", listdir=lambda folder: listing[folder]), "/Users/Sample/cafe")
        # Ambiguous or unlisted components keep the spelling they had.
        self.assertEqual(project_scope._true_case("/Users/Sample/Cafe", listdir=lambda folder: listing[folder]), "/Users/Sample/Cafe")
        def unreadable(folder):
            raise PermissionError(folder)
        self.assertEqual(project_scope._true_case("/users/sample", listdir=unreadable), "/users/sample")

    def test_windows_comparison_ignores_drive_and_folder_case(self):
        import ntpath
        with mock.patch.object(os.path, "normcase", ntpath.normcase), mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(project_scope._key("C:\\Users\\Repo"), project_scope._key("c:/users/REPO"))
            self.assertNotEqual(project_scope._key("C:\\Users\\Repo"), project_scope._key("D:\\Users\\Repo"))

    def test_macos_comparison_ignores_case_and_unicode_form(self):
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(os.path, "normcase", lambda text: text):
            self.assertEqual(project_scope._key("/Users/Sample/Caf\u00e9"), project_scope._key("/users/sample/cafe\u0301"))
            self.assertNotEqual(project_scope._key("/Users/Sample/Cafe"), project_scope._key("/Users/Sample/Caf\u00e9"))
            self.assertNotEqual(project_scope._key("/a/Stra\u00dfe"), project_scope._key("/a/STRASSE"))

    def test_a_case_only_rename_of_a_parent_folder_still_matches(self):
        base = Path(tempfile.mkdtemp(prefix="project-scope-rename-"))
        self.addCleanup(remove_tree, base)
        if not case_insensitive(base):
            self.skipTest("this volume distinguishes letter case")
        make_repo(base / "w" / "main")
        record = discover(base / "w", ["main"]).projects()
        os.rename(base / "w", base / "tmp-name")
        os.rename(base / "tmp-name", base / "W")
        self.assertEqual([m.state for m in match_session(base / "W" / "main", record)], [MATCH])
        self.assertEqual([m.state for m in match_session(base / "w" / "main", record)], [MATCH])

    def test_macos_session_opened_from_a_differently_cased_path_still_matches(self):
        base = Path(tempfile.mkdtemp(prefix="project-scope-case-"))
        self.addCleanup(remove_tree, base)
        if not case_insensitive(base):
            self.skipTest("this volume distinguishes letter case")
        main = make_repo(base / "projects" / "Sample App")
        record = discover(base / "projects", ["Sample App"]).projects()
        other_spelling = Path(str(main).upper())
        self.assertNotEqual(str(other_spelling), str(main))
        self.assertTrue(other_spelling.exists())
        self.assertEqual(identify(other_spelling).checkout.root, resolved_path(main))
        self.assertTrue(same_path(other_spelling, main))
        with no_process_launches():
            self.assertEqual([m.state for m in match_session(other_spelling, record)], [MATCH])
            self.assertEqual([m.state for m in match_session(Path(str(main).lower()), record)], [MATCH])

    @unittest.skipUnless(sys.platform.startswith("win"), "native Windows paths")
    def test_windows_drive_case_and_junctions(self):
        import _winapi
        base = Path(tempfile.mkdtemp(prefix="project-scope-win-"))
        self.addCleanup(remove_tree, base)
        main = make_repo(base / "projects" / "sample-app")
        record = discover(base / "projects", ["sample-app"]).projects()
        spelled = str(main)
        flipped = spelled[0].swapcase() + spelled[1:]
        self.assertEqual([m.state for m in match_session(flipped, record)], [MATCH])
        self.assertEqual([m.state for m in match_session(spelled.lower(), record)], [MATCH])
        junction = base / "junction"
        _winapi.CreateJunction(str(main), str(junction))
        self.assertEqual([m.state for m in match_session(junction, record)], [MATCH])


if __name__ == "__main__":
    unittest.main()
