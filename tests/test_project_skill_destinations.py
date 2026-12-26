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

    def worktree(self, name='feature', folder=None):
        tree = (folder or self.machine.worktrees) / name
        tree.parent.mkdir(exist_ok=True)
        git(self.root, 'worktree', 'add', '-q', '-b', name, str(tree))
        return skills.project_scope.resolved_path(tree)

    def test_linked_worktrees_are_included_without_extra_processes(self):
        trees = {self.worktree('one'), self.worktree('two')}
        with mock.patch.object(skills.gitops, 'run', wraps=skills.gitops.run) as run:
            found = self.discover()
        self.assertEqual({root for _, root, _ in found}, trees | {skills.project_scope.resolved_path(self.root)})
        self.assertEqual(run.call_count, 1)   # The main checkout's origin; worktrees are read from files.
        for tree in trees:
            self.assertTrue(skills.safe_path(tree, tree / '.agents' / 'skills' / 'sample'))
            self.assertEqual(skills.main_root(tree), skills.project_scope.resolved_path(self.root))

    def test_worktree_that_is_gone_or_points_elsewhere_is_left_out(self):
        gone, moved = self.worktree('gone'), self.worktree('moved')
        other = self.base / 'other'
        git(None, 'init', '-q', '-b', 'main', str(other))
        git(other, 'commit', '-q', '--allow-empty', '-m', 'initial')
        (moved / '.git').unlink()
        (moved / '.git').write_text('gitdir: ' + (other / '.git').as_posix() + '\n', encoding='utf-8')
        gone.rename(self.base / 'elsewhere')
        self.assertEqual({root for _, root, _ in self.discover()}, {skills.project_scope.resolved_path(self.root)})
        self.assertFalse(skills.safe_path(moved, moved / '.agents' / 'skills' / 'sample'))

    def test_worktree_behind_a_link_is_found_at_its_real_folder(self):
        real = self.base / 'real-trees'
        real.mkdir()
        self.worktree('linked', real)
        link = self.base / 'trees-link'
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(real), str(link))
        else:
            link.symlink_to(real, target_is_directory=True)
        record = self.root / '.git' / 'worktrees' / 'linked' / 'gitdir'
        record.write_text((link / 'linked' / '.git').as_posix() + '\n', encoding='utf-8')
        folder = skills.project_scope.resolved_path(real / 'linked')
        self.assertIn(folder, {root for _, root, _ in self.discover()})
        self.assertTrue(skills.safe_path(folder, folder / '.agents' / 'skills' / 'sample'))

    def test_tracked_destination_is_refused_in_each_checkout(self):
        path = self.root / '.claude' / 'agents' / 'sample.md'
        path.parent.mkdir(parents=True)
        path.write_text('committed', encoding='utf-8')
        git(self.root, 'add', '-f', '.claude/agents/sample.md')
        git(self.root, 'commit', '-q', '-m', 'agent')
        tree = self.worktree()
        self.assertFalse(skills.safe_path(self.root, path))
        self.assertFalse(skills.safe_path(tree, tree / '.claude' / 'agents' / 'sample.md'))
        self.assertTrue(skills.safe_path(tree, tree / '.claude' / 'agents' / 'other.md'))

    def test_agent_destinations_and_the_cursor_rule(self):
        def found(apps):
            return {app: dest.relative_to(root).as_posix() for app, root, dest
                    in skills.agent_destinations(self.machine, apps, ['owner/example'], 'sample')}
        self.assertEqual(found(['claude', 'codex', 'antigravity', 'cursor']), {
            'claude': '.claude/agents/sample.md', 'codex': '.codex/agents/sample.toml', 'antigravity': '.agents/agents/sample.md'})
        self.assertEqual(found(['antigravity', 'cursor']), {
            'antigravity': '.agents/agents/sample.md', 'cursor': '.cursor/agents/sample.md'})
        self.assertEqual(found(['codex', 'cursor']), {'codex': '.codex/agents/sample.toml'})
        self.assertEqual(found(['claude', 'cursor', 'kiro']), {
            'claude': '.claude/agents/sample.md', 'kiro': '.kiro/agents/sample.json'})

    def test_only_agent_and_skill_destinations_are_contained(self):
        root = skills.project_scope.resolved_path(self.root)
        for rel in ('.claude/agents/sample.md', '.codex/agents/sample.toml', '.cursor/agents/sample.md', '.kiro/agents/sample.json', '.claude/skills/sample/SKILL.md'):
            self.assertTrue(skills.contained(root, root / rel), rel)
        for rel in ('.codex/agents/sample.md', '.kiro/agents/sample.md', '.kiro/skills/sample/SKILL.md', '.claude/agents/sample.txt', '.claude/agents/deep/sample.md', '.claude/settings.json', '.codex/skills/sample/SKILL.md'):
            self.assertFalse(skills.contained(root, root / rel), rel)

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

    def test_ambient_git_config_env_does_not_block_discovery(self):
        separate = self.base / 'separate-git'
        separate.mkdir()
        env = {
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'core.quotePath',
            'GIT_CONFIG_VALUE_0': 'false',
            'GIT_CONFIG_PARAMETERS': "'core.quotePath=false'",
            'GIT_COMMON_DIR': str(separate),
            'GIT_LITERAL_PATHSPECS': '1',
            'GIT_ICASE_PATHSPECS': '1',
            'GIT_GLOB_PATHSPECS': '1',
            'GIT_NOGLOB_PATHSPECS': '1',
            'GIT_REDIRECT_STDOUT': os.devnull,
            'GIT_REDIRECT_STDERR': os.devnull,
            'GIT_REDIRECT_STDIN': os.devnull,
            'GIT_REFERENCE_BACKEND': 'reftable',
        }
        with mock.patch.dict(os.environ, env):
            found = self.discover()
            self.assertTrue(skills.safe_path(self.root, self.dest / 'SKILL.md'))
            self.assertTrue(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))
        self.assertEqual([v[0] for v in found], ['codex', 'claude'])

    def test_git_environment_overrides_cannot_spoof_origin(self):
        git(self.root, 'remote', 'set-url', 'origin', 'https://github.com/Other/Example.git')
        decoy = self.base / 'spoof-origin'
        git(None, 'init', '-q', '-b', 'main', str(decoy))
        git(decoy, 'commit', '-q', '--allow-empty', '-m', 'decoy')
        git(decoy, 'remote', 'add', 'origin', 'https://github.com/Owner/Example.git')
        gitconfig = self.base / 'spoof.gitconfig'
        gitconfig.write_text(
            '[url "https://github.com/Owner/Example.git"]\n\tinsteadOf = https://github.com/Other/Example.git\n',
            encoding='utf-8',
        )
        cases = (
            {
                'GIT_CONFIG_COUNT': '1',
                'GIT_CONFIG_KEY_0': 'url.https://github.com/Owner/Example.git.insteadOf',
                'GIT_CONFIG_VALUE_0': 'https://github.com/Other/Example.git',
            },
            {
                'GIT_CONFIG_PARAMETERS': (
                    "'url.https://github.com/Owner/Example.git.insteadOf=https://github.com/Other/Example.git'"
                )
            },
            {'GIT_CONFIG_GLOBAL': str(gitconfig)},
            {'GIT_CONFIG': str(gitconfig)},
            {'GIT_COMMON_DIR': str(decoy / '.git')},
        )
        for env in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(self.discover(), [])

    def test_git_environment_overrides_cannot_bypass_tracked_or_exclude_checks(self):
        decoy = self.base / 'clean-decoy'
        git(None, 'init', '-q', '-b', 'main', str(decoy))
        git(decoy, 'commit', '-q', '--allow-empty', '-m', 'clean')
        self.dest.mkdir(parents=True)
        (self.dest / 'SKILL.md').write_text('tracked\n', encoding='utf-8')
        git(self.root, 'add', '-f', '.agents/skills/sample/SKILL.md')
        tracked_envs = (
            {
                'GIT_INDEX_FILE': str(decoy / '.git' / 'index'),
                'GIT_COMMON_DIR': str(decoy / '.git'),
            },
            {'GIT_LITERAL_PATHSPECS': '1'},
            {'GIT_REDIRECT_STDOUT': os.devnull},
        )
        for env in tracked_envs:
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertFalse(skills.safe_path(self.root, self.dest))

        git(self.root, 'reset', '-q', '--', '.agents/skills/sample/SKILL.md')
        (self.dest / 'SKILL.md').unlink()
        (self.root / '.gitignore').write_text(
            '!.agents/\n!.agents/skills/\n!.agents/skills/sample/\n!.agents/skills/sample/SKILL.md\n',
            encoding='utf-8',
        )
        excludes = self.base / 'global-excludes'
        excludes.write_text('.agents/skills/sample/SKILL.md\n', encoding='utf-8')
        gitconfig = self.base / 'excludes.gitconfig'
        gitconfig.write_text(f'[core]\n\texcludesFile = {excludes.as_posix()}\n', encoding='utf-8')
        cases = (
            {
                'GIT_CONFIG_COUNT': '1',
                'GIT_CONFIG_KEY_0': 'core.excludesFile',
                'GIT_CONFIG_VALUE_0': excludes.as_posix(),
            },
            {'GIT_CONFIG_GLOBAL': str(gitconfig)},
        )
        for env in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertFalse(skills.ensure_excluded(self.root, self.dest / 'SKILL.md'))

    def test_git_env_stripping_rules(self):
        env_patch = {
            'GIT_DIR': 'spoof-dir',
            'GIT_WORK_TREE': 'spoof-tree',
            'GIT_INDEX_FILE': 'spoof-index',
            'GIT_COMMON_DIR': 'spoof-common',
            'GIT_OBJECT_DIRECTORY': 'spoof-objects',
            'GIT_LITERAL_PATHSPECS': '1',
            'GIT_ICASE_PATHSPECS': '1',
            'GIT_GLOB_PATHSPECS': '1',
            'GIT_NOGLOB_PATHSPECS': '1',
            'GIT_REDIRECT_STDOUT': os.devnull,
            'GIT_REDIRECT_STDERR': os.devnull,
            'GIT_REDIRECT_STDIN': os.devnull,
            'GIT_REFERENCE_BACKEND': 'reftable',
            'GIT_CONFIG': 'spoof-config',
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'core.quotePath',
            'GIT_CONFIG_VALUE_0': 'false',
        }
        with mock.patch.dict(os.environ, env_patch):
            default_env = skills.gitops.git_env()
            for name in (
                'GIT_DIR',
                'GIT_WORK_TREE',
                'GIT_INDEX_FILE',
                'GIT_COMMON_DIR',
                'GIT_OBJECT_DIRECTORY',
                'GIT_LITERAL_PATHSPECS',
                'GIT_ICASE_PATHSPECS',
                'GIT_GLOB_PATHSPECS',
                'GIT_NOGLOB_PATHSPECS',
                'GIT_REDIRECT_STDOUT',
                'GIT_REDIRECT_STDERR',
                'GIT_REDIRECT_STDIN',
                'GIT_REFERENCE_BACKEND',
            ):
                self.assertNotIn(name, default_env)
            self.assertEqual(default_env['GIT_CONFIG_COUNT'], '1')
            self.assertEqual(default_env['GIT_CONFIG'], 'spoof-config')

            stripped_env = skills.gitops.git_env(strip_config=True)
            for name in env_patch:
                self.assertNotIn(name, stripped_env)

            override_env = skills.gitops.git_env({'GIT_INDEX_FILE': 'explicit-index'}, strip_config=True)
            self.assertEqual(override_env['GIT_INDEX_FILE'], 'explicit-index')
            self.assertNotIn('GIT_COMMON_DIR', override_env)
            self.assertNotIn('GIT_CONFIG_COUNT', override_env)

        mixed_nt = {'git_dir': 'a', 'Git_Config_Count': '1', 'KEEP': 'yes'}
        with mock.patch.object(skills.gitops.os, 'name', 'nt'):
            skills.gitops._strip_vars(mixed_nt, ('GIT_DIR',), ('GIT_CONFIG_',))
        self.assertEqual(mixed_nt, {'KEEP': 'yes'})

        mixed_posix = {'git_dir': 'a', 'GIT_DIR': 'b', 'git_config_count': '1', 'GIT_CONFIG_COUNT': '2', 'KEEP': 'yes'}
        with mock.patch.object(skills.gitops.os, 'name', 'posix'):
            skills.gitops._strip_vars(mixed_posix, ('GIT_DIR',), ('GIT_CONFIG_',))
        self.assertEqual(mixed_posix, {'git_dir': 'a', 'git_config_count': '1', 'KEEP': 'yes'})

    def test_git_run_strips_ssh_command_lookup_env_and_respects_windows_case(self):
        from types import SimpleNamespace
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get('env', {})))
            if 'config' in cmd:
                return SimpleNamespace(returncode=0, stdout=b'ssh -i /key\n', stderr=b'')
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

        with mock.patch.dict(os.environ, {'GIT_DIR': 'bad', 'GIT_CONFIG_COUNT': '1', 'GIT_REDIRECT_STDOUT': 'bad'}), \
             mock.patch.object(skills.gitops.processes, 'run', side_effect=fake_run):
            skills.gitops.run(self.root, 'fetch', 'origin', strip_config=True)
        self.assertEqual(len(calls), 2)
        for _cmd, seen_env in calls:
            self.assertNotIn('GIT_DIR', seen_env)
            self.assertNotIn('GIT_CONFIG_COUNT', seen_env)
            self.assertNotIn('GIT_REDIRECT_STDOUT', seen_env)
        self.assertEqual(calls[1][1]['GIT_SSH_COMMAND'], 'ssh -i /key -o BatchMode=yes')

        calls.clear()
        with mock.patch.object(skills.gitops.os, 'name', 'nt'), \
             mock.patch.object(skills.gitops.processes, 'run', side_effect=fake_run):
            skills.gitops.run(self.root, 'fetch', 'origin', env={'git_ssh_command': 'custom'})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]['git_ssh_command'], 'custom')
        self.assertNotIn('GIT_SSH_COMMAND', calls[0][1])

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
            with self.assertRaisesRegex(ValueError, '^cannot read project origin of .*The next sync tries again\\.$') as caught:
                self.discover()
        self.assertNotIn('private-token', str(caught.exception))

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
