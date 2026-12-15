import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from support import git
from agent_kit_sync import project_skills as skills

class Destinations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.projects = self.base / 'projects'
        self.projects.mkdir()
        self.root = self.projects / 'Example'
        git(None, 'init', '-q', '-b', 'main', str(self.root))
        git(self.root, 'commit', '-q', '--allow-empty', '-m', 'initial')
        git(self.root, 'remote', 'add', 'origin', 'git@github.com:Owner/Example.git')
        self.machine = SimpleNamespace(projects=self.projects, worktrees=self.base / 'trees')
        self.dest = self.root / '.agents' / 'skills' / 'sample'

    def discover(self):
        return list(skills.destinations(self.machine, ['codex', 'cursor', 'claude'], ['owner/example'], 'sample'))

    def test_discovery_read_only_and_deduplicates(self):
        with mock.patch.object(skills.fsutil, 'atomic_write', side_effect=AssertionError('unexpected write')):
            found = self.discover()
        self.assertEqual([v[0] for v in found], ['codex', 'claude'])
        self.assertFalse(self.dest.exists())

    def test_origins_exact_and_unambiguous(self):
        for url in ('https://github.com.evil/Owner/Example', 'https://github.com/Owner/Example-extra', 'https://github.com/Other/Example'):
            git(self.root, 'remote', 'set-url', 'origin', url)
            self.assertEqual(self.discover(), [])
        git(self.root, 'remote', 'set-url', 'origin', 'https://github.com/OWNER/EXAMPLE.git')
        self.assertEqual(len(self.discover()), 2)
        git(self.root, 'config', '--add', 'remote.origin.url', 'https://github.com/Owner/Example')
        self.assertEqual(self.discover(), [])

    def test_linked_worktrees_are_rejected(self):
        tree = self.machine.worktrees / 'feature'
        tree.parent.mkdir()
        git(self.root, 'worktree', 'add', '-q', '-b', 'feature', str(tree))
        self.assertEqual({root for _, root, _ in self.discover()}, {self.root})
        self.assertFalse(skills.safe_path(tree, tree / ".agents" / "skills" / "sample"))

    def test_safe_and_exclude_preserves_content(self):
        self.assertTrue(skills.safe_path(self.root, self.dest / 'SKILL.md'))
        self.assertFalse(skills.safe_path(self.root, self.root / 'other' / 'file'))
        exclude = self.root / '.git' / 'info' / 'exclude'
        exclude.write_bytes(b'existing without newline')
        self.assertTrue(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))
        expected = b'existing without newline\n/.agents/skills/sample/SKILL.md\n'
        self.assertEqual(exclude.read_bytes(), expected)
        self.assertTrue(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))
        self.assertEqual(exclude.read_bytes(), expected)
        self.dest.mkdir(parents=True)
        (self.dest / 'SKILL.md').write_text('hello', encoding='utf-8')
        git(self.root, 'add', '-f', '.agents/skills/sample/SKILL.md')
        self.assertFalse(skills.safe_path(self.root, self.dest))

    def test_refuses_link_and_git_failure(self):
        target = self.base / 'elsewhere'
        target.mkdir()
        try:
            (self.root / '.agents').symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest('symlink creation unavailable')
        self.assertFalse(skills.safe_path(self.root, self.dest))
        with mock.patch.object(skills.gitops, 'run', side_effect=skills.gitops.GitError([], -1, 'failed')):
            with self.assertRaisesRegex(ValueError, 'cannot read project origin'):
                self.discover()

    def test_gitignore_negation_blocks_install(self):
        (self.root / '.gitignore').write_text('!.agents/\n!.agents/skills/\n!.agents/skills/sample/\n!.agents/skills/sample/SKILL.md\n', encoding='utf-8')
        self.assertFalse(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))

    def test_staged_deletion_remains_protected(self):
        self.dest.mkdir(parents=True)
        (self.dest / 'SKILL.md').write_text('content', encoding='utf-8')
        git(self.root, 'add', '.agents/skills/sample/SKILL.md')
        git(self.root, 'commit', '-q', '-m', 'tracked skill')
        git(self.root, 'rm', '-q', '.agents/skills/sample/SKILL.md')
        self.assertFalse(skills.safe_path(self.root, self.dest))

    def test_exclude_link_is_refused(self):
        exclude = self.root / '.git' / 'info' / 'exclude'
        exclude.unlink()
        outside = self.base / 'outside-exclude'
        outside.write_text('preserve', encoding='utf-8')
        try:
            exclude.symlink_to(outside)
        except OSError:
            self.skipTest('symlink creation unavailable')
        self.assertFalse(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))
        self.assertEqual(outside.read_text(encoding='utf-8'), 'preserve')

    def test_allowed_origin_must_match_checkout_basename(self):
        git(self.root, 'remote', 'set-url', 'origin', 'https://github.com/owner/other')
        found = skills.destinations(self.machine, ['codex'], ['owner/example', 'owner/other'], 'sample')
        self.assertEqual(list(found), [])

    def test_git_environment_overrides_are_rejected(self):
        with mock.patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1'}):
            with mock.patch.object(skills.gitops, 'run', side_effect=AssertionError('Git launched')):
                with self.assertRaisesRegex(ValueError, 'cannot read project origin'):
                    self.discover()

    def test_external_git_directory_is_rejected_before_git(self):
        external = self.base / 'external-git'
        repo = self.projects / 'Other'
        git(None, 'init', '-q', '--separate-git-dir', str(external), str(repo))
        with mock.patch.object(skills.gitops, 'run', side_effect=AssertionError('Git launched')):
            result = skills.destinations(self.machine, ['codex'], ['owner/other'], 'sample')
            self.assertEqual(list(result), [])

    def test_git_directory_link_is_rejected_before_git(self):
        git_dir = self.root / '.git'
        moved = self.base / 'saved-git'
        git_dir.rename(moved)
        try:
            git_dir.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest('symlink creation unavailable')
        with mock.patch.object(skills.gitops, 'run', side_effect=AssertionError('Git launched')):
            self.assertEqual(self.discover(), [])

    def test_missing_origin_is_a_confirmed_negative(self):
        git(self.root, 'remote', 'remove', 'origin')
        self.assertEqual(self.discover(), [])

    def test_invalid_origin_encoding_reports_no_remote(self):
        with mock.patch.object(skills, '_git', return_value=b'private-token-\xff'):
            with self.assertRaisesRegex(ValueError, '^cannot read project origin$'):
                self.discover()

    def test_unknown_checkout_identity_fails_closed(self):
        with mock.patch.object(skills.project_scope, 'identify_at', return_value=skills.project_scope.Lookup(skills.project_scope.UNKNOWN)):
            with self.assertRaisesRegex(ValueError, '^cannot identify project checkout$'):
                self.discover()

    def test_planner_records_origin_read_failure(self):
        from agent_kit_sync.model import Machine, load_module
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Planner
        from agent_kit_sync.tree import Tree
        source = self.base / 'module'
        (source / 'skill').mkdir(parents=True)
        (source / 'skill' / 'SKILL.md').write_text('content', encoding='utf-8')
        (source / 'module.toml').write_text('[[project_skills]]\nname = "sample"\ndir = "skill"\nrepositories = ["owner/example"]\n', encoding='utf-8')
        module = load_module(source, 'example', False)
        machine = Machine('test', ['codex'], {'codex': self.base / 'home'}, [], 'python', self.projects, self.machine.worktrees, {}, {}, {})
        planner = Planner(Layout(self.base / 'kit'), machine, [module], lambda m, i: Tree(m.root))
        with mock.patch.object(skills.gitops, 'run', side_effect=skills.gitops.GitError([], -1, 'sensitive remote')):
            plan = planner.build()
        self.assertIn('example', plan.failed)
        self.assertEqual(plan.copies, [])
        self.assertTrue(any('cannot read project origin' in error for error in plan.errors))
        self.assertFalse(any('sensitive remote' in error for error in plan.errors))
