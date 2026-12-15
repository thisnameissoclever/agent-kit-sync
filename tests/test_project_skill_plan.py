import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT

from agent_kit_sync.model import ConfigError, Machine, load_module, module_applies
from agent_kit_sync.paths import Layout
from agent_kit_sync.plan import Planner
from agent_kit_sync.tree import Tree

class ProjectSkillPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "module"
        (self.source / "skill").mkdir(parents=True)
        (self.source / "skill" / "SKILL.md").write_text("hello", encoding="utf-8")
        self.machine = Machine("test", ["codex"], {"codex": self.root / "home"}, [], "python", self.root / "projects", self.root / "worktrees", {}, {}, {})

    def load(self, body):
        (self.source / "module.toml").write_text(body, encoding="utf-8")
        return load_module(self.source, "sample", False)

    def entry(self, rows, table="project_skills", name="AB-review"):
        return f'[[{table}]]\nname = "{name}"\ndir = "skill"\n{rows}\n'

    def test_schema_and_invalid_allowlists(self):
        item = self.load(self.entry('repositories = ["Example/Repo"]')).items[0]
        self.assertEqual((item.kind, item.name, item.table, item.scoped, item.project_skill), ("skill", "AB-review", "project_skills", False, True))
        for rows in ('', 'repositories = []', 'repositories = ["x/y", "X/Y"]', 'repositories = ["https://github.com/x/y"]', 'repositories = ["x/../y"]', 'repositories = ["x/*"]'):
            with self.subTest(rows=rows), self.assertRaises(ConfigError):
                self.load(self.entry(rows))
        for name in ("../x", "CON", "bad/name", "bad--name"):
            with self.subTest(name=name), self.assertRaises(ConfigError):
                self.load(self.entry('repositories = ["x/y"]', name=name))
        with self.assertRaises(ConfigError):
            self.load(self.entry('repositories = ["x/y"]', table="skills", name="review"))

    def test_excluded_tag_wins_on_mixed_machine(self):
        module = self.load('requires = { tags = ["personal"], exclude_tags = ["work"] }\n' + self.entry('repositories = ["x/y"]'))
        self.machine.tags = ["personal"]
        self.assertIsNone(module_applies(module, self.machine, {}))
        self.machine.tags.append("work")
        self.assertIn("work", module_applies(module, self.machine, {}))
        with self.assertRaises(ConfigError):
            self.load('requires = { exclude_tags = "work" }\n' + self.entry('repositories = ["x/y"]'))

    def test_checkout_targets_and_stable_keys(self):
        module = self.load(self.entry('repositories = ["Example/Repo"]'))
        one, two = self.root / "projects" / "Repo", self.root / "projects" / "repo-copy"
        targets = [("codex", root, root / ".agents" / "skills" / "AB-review") for root in (one, two)]
        planner = Planner(Layout(self.root / "kit"), self.machine, [module], lambda m, i: Tree(m.root))
        with mock.patch("agent_kit_sync.project_skills.destinations", return_value=targets) as discover:
            first, second = planner.build(), planner.build()
        discover.assert_called_with(self.machine, ["codex"], ["Example/Repo"], "AB-review")
        self.assertEqual([c.project_root for c in first.copies], [one, two])
        self.assertEqual(len({c.key for c in first.copies}), 2)
        self.assertEqual([c.key for c in first.copies], [c.key for c in second.copies])
        self.assertTrue(all(c.project_root in c.path.parents for c in first.copies))
        self.assertFalse(one.exists())

    def test_shared_destination_keeps_identity_when_app_changes(self):
        module = self.load(self.entry('repositories = ["Example/Repo"]'))
        root = self.root / "projects" / "Repo"
        planner = Planner(Layout(self.root / "kit"), self.machine, [module], lambda m, i: Tree(m.root))
        def copy_for(app, folder):
            target = [(app, root, root / folder / "skills" / "AB-review")]
            with mock.patch("agent_kit_sync.project_skills.destinations", return_value=target):
                return planner.build().copies[0]
        codex = copy_for("codex", ".agents")
        cursor = copy_for("cursor", ".agents")
        antigravity = copy_for("antigravity", ".agents")
        claude = copy_for("claude", ".claude")
        self.assertEqual(codex.key, cursor.key)
        self.assertEqual(codex.key, antigravity.key)
        self.assertNotEqual(codex.key, claude.key)
        self.assertEqual([c.app for c in (codex, cursor, antigravity, claude)],
                         ["codex", "cursor", "antigravity", "claude"])

    def test_global_pinned_version_is_suppressed(self):
        module = self.load(self.entry('', table="skills", name="review"))
        planner = Planner(Layout(self.root / "kit"), self.machine, [module], lambda m, i: Tree(m.root), project_skill_keys={"sample/review"})
        self.assertEqual(planner.build().copies, [])
