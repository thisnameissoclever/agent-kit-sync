"""Sections meant for named repositories are read from `[[project_sections]]` and installed as private copies.

A scoped section installs nothing into any instruction file, rule file, or checkout. It installs one copy per registering
profile and rendering app under the kit folder, and only while a repository it names is on the machine. A name whose checkout
looks lost keeps its copy until the loss is confirmed against what the last sync accepted.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, TwoMachines, git, remove_tree

from agent_kit_sync import model, processes, project_scope, toml
from agent_kit_sync.engine import Engine, fields_digest, item_fingerprint, module_fields
from agent_kit_sync.model import ConfigError, load_module
from agent_kit_sync.plan import Planner, scoped_routes
from agent_kit_sync.tree import Tree

KIT = 'format = 2\n[[modules]]\nname = "sample-rules"\n'
DEFAULT = 'projects = ["sample-app", "sample-backend"]\n'
EMULATOR = '[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n'
RELEASE = '[[project_sections]]\nname = "release"\nfile = "sections/release.md"\nprojects = ["sample-backend"]\n'
PLAIN = '[[sections]]\nname = "plain"\nfile = "sections/plain.md"\n'
FILES = {
    "modules/sample-rules/sections/emulator.md": "Shut the emulator down before you finish.\n",
    "modules/sample-rules/sections/release.md": "Tag the release from the backend repository.\n",
    "modules/sample-rules/sections/plain.md": "Write plainly.\n",
}
ALL_APPLY = {"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push"}
APPS = ("claude", "codex")


def make_repo(path, *args) -> Path:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    git(None, "init", "-q", "-b", "main", *args, str(path))
    git(path, "commit", "-q", "--allow-empty", "-m", "first")
    return Path(path)


def module_text(root: Path, body: str) -> model.Module:
    folder = root / "module"
    (folder / "sections").mkdir(parents=True, exist_ok=True)
    # The fingerprint assertions use the same literal bytes on every platform.
    (folder / "sections" / "one.md").write_bytes(b"one\n")
    (folder / "sections" / "two.md").write_bytes(b"two\n")
    (folder / "module.toml").write_text(body, encoding="utf-8")
    return load_module(folder, "sample-rules", local=True)



class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aks-schema-"))
        self.addCleanup(remove_tree, self.tmp)

    def load(self, body):
        return module_text(self.tmp, body)

    def rejected(self, body, *words):
        with self.assertRaises(ConfigError) as caught:
            self.load(body)
        for word in words:
            self.assertIn(word, str(caught.exception))

    def test_a_section_takes_the_module_list_or_narrows_it(self):
        module = self.load(DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n'
                           '[[project_sections]]\nname = "two"\nfile = "sections/two.md"\nprojects = ["sample-backend"]\n')
        one, two = module.items
        self.assertEqual((one.kind, one.scoped, one.projects, one.table), ("section", True, None, "project_sections"))
        self.assertEqual((two.scoped, two.projects), (True, ["sample-backend"]))
        self.assertEqual(module.projects, ["sample-app", "sample-backend"])
        planner = Planner.__new__(Planner)
        self.assertEqual(Planner.projects_of(planner, module, one), ["sample-app", "sample-backend"])
        self.assertEqual(Planner.projects_of(planner, module, two), ["sample-backend"])

    def test_a_module_without_a_default_gives_each_scoped_section_its_own_list(self):
        module = self.load('[[sections]]\nname = "one"\nfile = "sections/one.md"\n'
                           '[[project_sections]]\nname = "two"\nfile = "sections/two.md"\nprojects = ["sample-app"]\n')
        one, two = module.items
        self.assertEqual((one.scoped, one.projects, one.table, module.projects), (False, None, "sections", None))
        self.assertEqual((two.scoped, two.projects), (True, ["sample-app"]))
        self.rejected('[[project_sections]]\nname = "two"\nfile = "sections/two.md"\n', "names no repositories")

    def test_a_scoped_section_cannot_widen_the_module_list(self):
        self.rejected(DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/one.md"\nprojects = ["sample-app", "other-app"]\n', "other-app", "subset")

    def test_ordinary_sections_refuse_a_project_list(self):
        self.rejected('[[sections]]\nname = "one"\nfile = "sections/one.md"\nprojects = ["sample-app"]\n', "[[project_sections]]", "every project")

    def test_no_other_kind_of_item_takes_a_project_list(self):
        self.rejected('[[skills]]\nname = "one"\ndir = "sections"\nprojects = ["sample-app"]\n', "only a section", "skill one")

    def test_a_module_default_allows_only_scoped_sections(self):
        self.rejected(DEFAULT + '[[sections]]\nname = "one"\nfile = "sections/one.md"\n', "every item in it must be a [[project_sections]] entry")
        self.rejected(DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n[[settings]]\napp = "claude"\nkey = "model"\nvalue = "x"\n', "must be a [[project_sections]] entry")

    def test_item_names_stay_unique_across_both_section_tables_and_every_kind(self):
        self.rejected('[[sections]]\nname = "one"\nfile = "sections/one.md"\n[[project_sections]]\nname = "one"\nfile = "sections/two.md"\nprojects = ["sample-app"]\n', "two sections named one")
        self.rejected('[[project_sections]]\nname = "one"\nfile = "sections/one.md"\nprojects = ["sample-app"]\n[[skills]]\nname = "one"\ndir = "sections"\n', "both named one")

    def test_project_names_are_literal_distinct_folder_names(self):
        bad = ('[]', '"sample-app"', '[""]', '["a/b"]', '["a\\\\b"]', '[".."]', '["."]', '["C:"]', '["/abs"]', '["con"]', '["a*"]', '["a?"]', '["a[1]"]',
               '["trailing "]', '["dot."]', '["sample-app", "sample-app"]', '[1]', '["tab\\there"]', '["nul"]', '["com1"]')
        for value in bad:
            with self.subTest(value=value):
                self.rejected(f'projects = {value}\n[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n', "projects")
        for value in ('["sample app"]', '["café-backend"]', '["Sample-App", "sample-app"]'):
            with self.subTest(value=value):
                module = self.load(f'projects = {value}\n[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n')
                self.assertEqual(module.projects, toml.loads(f"projects = {value}")["projects"])

    def test_a_scoped_section_cannot_take_a_name_windows_reserves_for_a_device(self):
        self.rejected(DEFAULT + '[[project_sections]]\nname = "con"\nfile = "sections/one.md"\n', "Windows reserves")

    def test_a_scoped_section_cannot_be_judged_the_same_version_as_a_global_one(self):
        from agent_kit_sync.engine import Engine
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plain = module_text(root / "a", '[[sections]]\nname = "one"\nfile = "sections/one.md"\n')
            scoped = module_text(root / "b", DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n')
            narrow = module_text(root / "c", 'projects = ["sample-app"]\n[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n')
            here = next(i for i in plain.items if i.name == "one")
            there = next(i for i in scoped.items if i.name == "one")
            third = next(i for i in narrow.items if i.name == "one")
            self.assertFalse(Engine._same_content(plain, here, Tree(plain.root), (there, Tree(scoped.root), scoped)))
            self.assertFalse(Engine._same_content(scoped, there, Tree(scoped.root), (third, Tree(narrow.root), narrow)))
            self.assertTrue(Engine._same_content(scoped, there, Tree(scoped.root), (there, Tree(scoped.root), scoped)))

    def test_a_scoped_section_needs_its_file(self):
        self.rejected(DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/missing.md"\n', "missing.md")
        self.rejected(DEFAULT + '[[project_sections]]\nname = "one"\n', "has no file")

    def test_a_module_with_only_global_items_loads_as_before(self):
        module = self.load('[[sections]]\nname = "one"\nfile = "sections/one.md"\n[[sections]]\nname = "two"\nfile = "sections/two.md"\n')
        self.assertEqual([(item.scoped, item.projects, item.table) for item in module.items], [(False, None, "sections")] * 2)
        self.assertIsNone(module.projects)

    def test_module_fields_and_fingerprints_of_global_items_keep_their_old_values(self):
        module = self.load('[[sections]]\nname = "one"\nfile = "sections/one.md"\n')
        self.assertEqual(module_fields(module), {"apps": "default", "requires": {}})
        old = hashlib.sha256(json.dumps({"apps": "default", "requires": {}}, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(fields_digest(module_fields(module)), old)
        item = module.items[0]
        tree = Tree(module.root)
        expected = hashlib.sha256(json.dumps(item.data, sort_keys=True, default=str).encode("utf-8"))
        for rel in ("sections/one.md",):
            expected.update(rel.encode("utf-8") + b"\0" + b"one\n" + (b"\1" if tree.executable(rel) else b"\0"))
        self.assertEqual(item_fingerprint(module, item, tree), expected.hexdigest())

    def test_the_table_and_the_repositories_are_part_of_a_scoped_fingerprint(self):
        scoped = self.load(DEFAULT + '[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n')
        narrower = self.load('projects = ["sample-app"]\n[[project_sections]]\nname = "one"\nfile = "sections/one.md"\n')
        own = self.load('[[project_sections]]\nname = "one"\nfile = "sections/one.md"\nprojects = ["sample-app", "sample-backend"]\n')
        global_ = self.load('[[sections]]\nname = "one"\nfile = "sections/one.md"\n')
        tree = Tree(scoped.root)
        prints = {name: item_fingerprint(m, m.items[0], tree) for name, m in (("scoped", scoped), ("narrower", narrower), ("own", own), ("global", global_))}
        self.assertEqual(len(set(prints.values())), 4)
        self.assertNotEqual(prints["scoped"], prints["global"])
        self.assertNotEqual(prints["scoped"], prints["narrower"])
        self.assertNotEqual(fields_digest(module_fields(scoped)), fields_digest(module_fields(narrower)))
        self.assertEqual(module_fields(scoped)["projects"], ["sample-app", "sample-backend"])


class OldReaderTests(TwoMachines):
    """A tool from before the table existed reads the converted configuration and skips the scoped sections."""

    OLD = "d483204"

    def old_tool(self):
        listed = processes.run(["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", self.OLD, "agent_kit_sync"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if listed.returncode != 0:
            self.skipTest(f"commit {self.OLD} is not in this clone, so the earlier tool cannot be read")
        target = self.tmp / "old-tool"
        for rel in listed.stdout.decode().split():
            shown = processes.run(["git", "-C", str(ROOT), "show", f"{self.OLD}:{rel}"], stdout=subprocess.PIPE, check=True)
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            (target / rel).write_bytes(shown.stdout)
        return target

    def test_the_earlier_tool_loads_the_configuration_and_skips_scoped_sections(self):
        old = self.old_tool()
        config = self.tmp / "config"
        (config / "modules" / "mixed" / "sections").mkdir(parents=True)
        (config / "modules" / "scoped" / "sections").mkdir(parents=True)
        (config / "modules" / "mixed" / "sections" / "plain.md").write_text("plain\n", encoding="utf-8")
        (config / "modules" / "mixed" / "sections" / "only.md").write_text("only\n", encoding="utf-8")
        (config / "modules" / "scoped" / "sections" / "only.md").write_text("only\n", encoding="utf-8")
        (config / "kit.toml").write_text('format = 2\n[[modules]]\nname = "mixed"\n[[modules]]\nname = "scoped"\n', encoding="utf-8")
        (config / "modules" / "mixed" / "module.toml").write_text(PLAIN + '[[project_sections]]\nname = "only"\nfile = "sections/only.md"\nprojects = ["sample-app"]\n', encoding="utf-8")
        (config / "modules" / "scoped" / "module.toml").write_text('projects = ["sample-app"]\n[[project_sections]]\nname = "only"\nfile = "sections/only.md"\n', encoding="utf-8")
        script = ("import sys, json\nfrom pathlib import Path\nfrom agent_kit_sync.model import load_inventory\n"
                  "inventory = load_inventory(Path(sys.argv[1]))\n"
                  "print(json.dumps({m.name: [(i.kind, i.name) for i in m.items] for m in inventory.modules}))\n")
        found = processes.run([sys.executable, "-c", script, str(config)], cwd=str(old), env={**os.environ, "PYTHONPATH": str(old)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(found.returncode, 0, found.stderr.decode())
        self.assertEqual(json.loads(found.stdout.decode()), {"mixed": [["section", "plain"]], "scoped": []})


class Case(TwoMachines):
    def start(self, module_toml, extra=None, kit=KIT):
        self.seed_files({**FILES, **(extra or {}), "kit.toml": kit, "modules/sample-rules/module.toml": module_toml})

    def change(self, module_toml=None, extra=None, message="change the config"):
        files = dict(extra or {})
        if module_toml is not None:
            files["modules/sample-rules/module.toml"] = module_toml
        self.seed_files(files, message)

    def machine_with(self, name="a", apps=APPS, **kwargs):
        kwargs.setdefault("policy", ALL_APPLY)
        machine = self.machine(name, apps=apps, **kwargs)
        machine.path("Projects").mkdir()
        return machine

    def repo(self, machine, name):
        return make_repo(machine.path("Projects", name))

    def installed(self, machine):
        base = machine.layout.project_sections
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*.md")) if base.is_dir() else []

    def profile(self, machine, app):
        from agent_kit_sync.model import load_machine
        with machine.env():
            loaded = load_machine(machine.layout)
        return project_scope.profile_id(app, loaded.app_homes[app])

    def copy_path(self, machine, app, section, profile_app=None):
        return machine.layout.project_sections / self.profile(machine, profile_app or app) / app / "sample-rules" / f"{section}.md"

    def run_cli(self, machine, *args):
        import io
        from contextlib import redirect_stdout
        from agent_kit_sync.cli import main
        with machine.env(), redirect_stdout(io.StringIO()):
            return main(list(args))

    def index(self, machine):
        return json.loads((machine.layout.state / "index.json").read_text(encoding="utf-8"))

    def alerts(self, engine):
        return sorted(alert["key"] for alert in engine.alerts.open())

    def assert_nowhere_else(self, machine):
        """No instruction file, Cursor rule file, or Antigravity rule names a scoped section's text."""
        for path in machine.home.rglob("*"):
            if path.is_file() and ".agent-kit-sync" not in path.relative_to(machine.home).parts and "Projects" not in path.relative_to(machine.home).parts:
                self.assertNotIn("emulator down", path.read_text(encoding="utf-8", errors="replace"), str(path))
                self.assertNotIn("sample-rules/", path.read_text(encoding="utf-8", errors="replace"), str(path))

    def snapshot(self, repo):
        """What a checkout holds that a tool could disturb: status, HEAD, the index, and the exclude file."""
        out = {"status": git(repo, "status", "--porcelain", "--ignored"), "head": git(repo, "rev-parse", "HEAD")}
        for rel in (".git/index", ".git/info/exclude", ".git/HEAD"):
            path = Path(repo) / rel
            out[rel] = path.read_bytes() if path.exists() else None
        out["entries"] = sorted(p.name for p in Path(repo).iterdir())
        return out


class InstallTests(Case):
    def test_nothing_installs_while_no_named_repository_is_present(self):
        self.start(DEFAULT + EMULATOR + RELEASE.replace('projects = ["sample-backend"]\n', ""))
        a = self.machine_with()
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.installed(a), [])
        self.assertFalse(a.layout.project_sections.exists())
        self.assert_nowhere_else(a)
        self.assertNotIn("scope", self.index(a))

    def test_a_named_repository_installs_one_copy_per_profile_and_app(self):
        self.start(DEFAULT + EMULATOR + RELEASE)
        a = self.machine_with()
        self.repo(a, "sample-app")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        claude, codex = self.profile(a, "claude"), self.profile(a, "codex")
        self.assertNotEqual(claude, codex)
        self.assertEqual(self.installed(a), [f"{claude}/claude/sample-rules/emulator.md", f"{codex}/codex/sample-rules/emulator.md"])
        self.assertEqual(self.copy_path(a, "claude", "emulator").read_text(encoding="utf-8"), "Shut the emulator down before you finish.\n")
        self.assert_nowhere_else(a)   # No instruction file or rule file gains a block.
        entries = [e for e in self.index(a)["copies"].values() if e["kind"] == "project-section"]
        self.assertEqual({e["app"] for e in entries}, {"claude", "codex"})
        self.assertTrue(all(e["scoped"] and e["item_key"] == "sample-rules/emulator" for e in entries))
        self.assertEqual(self.index(a)["scope"]["projects"].keys(), {"sample-app"})
        engine, report = a.sync()
        self.assertEqual((report.installed, report.removed, report.errors), ([], [], []))

    def test_every_eligible_repository_shares_the_copy_and_the_narrower_section_waits_for_its_own(self):
        self.start(DEFAULT + EMULATOR + RELEASE)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        before = self.copy_path(a, "claude", "emulator").stat().st_mtime_ns
        self.repo(a, "sample-backend")
        a.sync()
        self.assertEqual(self.copy_path(a, "claude", "emulator").stat().st_mtime_ns, before)
        self.assertEqual(len(self.installed(a)), 4)
        self.assertTrue(self.copy_path(a, "claude", "release").is_file())
        self.assertEqual(set(self.index(a)["scope"]["projects"]), {"sample-app", "sample-backend"})

    def test_a_confirmed_loss_retires_the_copy_and_a_returning_checkout_installs_it_again(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        (a.path("Projects") / "notes").mkdir()
        (a.path("Projects") / "notes" / "keep.txt").write_text("keep\n", encoding="utf-8")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)
        remove_tree(a.path("Projects", "sample-app"))
        engine, report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertFalse(a.layout.project_sections.exists() and any(a.layout.project_sections.iterdir()), "the emptied folders are pruned")
        self.assertEqual(self.alerts(engine), [])
        self.assertNotIn("scope", self.index(a))
        self.repo(a, "sample-app")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)

    def test_a_worktree_alone_does_not_qualify_and_a_clone_elsewhere_is_ignored(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        main = make_repo(a.path("elsewhere", "sample-app"))
        git(main, "worktree", "add", "-q", str(a.path("Projects", "sample-app")), "-b", "wt")
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        decision = {d.key: d for d in Planner(a.layout, engine.machine, engine.load_modules()[1], lambda m, i: Tree(m.root)).build().scoped}["sample-rules/emulator"]
        self.assertFalse(decision.installed)
        self.assertIn("linked worktree", decision.reason)

    def test_the_second_machine_without_the_repository_installs_nothing_and_raises_nothing(self):
        self.start(DEFAULT + EMULATOR)
        a, b = self.machine_with("a"), self.machine_with("b")
        self.repo(a, "sample-app")
        a.sync()
        engine, report = b.sync()
        self.assertEqual((self.installed(b), report.held, report.errors, self.alerts(engine)), ([], [], [], []))
        self.assertEqual(len(self.installed(a)), 2)

    def test_a_source_edit_reaches_every_copy_and_a_disabled_section_retires_them(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.change(extra={"modules/sample-rules/sections/emulator.md": "Stop the emulator first.\n"})
        a.sync()
        for app in APPS:
            self.assertEqual(self.copy_path(a, app, "emulator").read_text(encoding="utf-8"), "Stop the emulator first.\n")
        data = a.machine_data()
        data["overrides"] = {"sample-rules/emulator": {"kind": "disable"}}
        a.write_machine(data)
        engine, report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(report.errors, [])

    def test_a_placeholder_and_an_app_variant_render_for_the_app_that_reads_the_copy(self):
        self.start(DEFAULT + '[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n[project_sections.variants]\ncodex = "sections/emulator-codex.md"\n',
                   {"modules/sample-rules/sections/emulator.md": "Use {{kit.app}} with {{kit.projects}}.\n",
                    "modules/sample-rules/sections/emulator-codex.md": "Codex only: {{kit.app}}.\n"})
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.assertEqual(self.copy_path(a, "claude", "emulator").read_text(encoding="utf-8"), f"Use claude with {a.path('Projects')}.\n")
        self.assertEqual(self.copy_path(a, "codex", "emulator").read_text(encoding="utf-8"), "Codex only: codex.\n")

    def test_a_local_override_reaches_each_installed_copy(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        extra = a.path("extra.md")
        extra.write_text("Local line.\n", encoding="utf-8")
        for kind in ("prepend", "append", "replace"):
            with self.subTest(kind=kind):
                data = a.machine_data()
                data["overrides"] = {"sample-rules/emulator": {"kind": kind, "file": str(extra)}}
                a.write_machine(data)
                a.sync()
                for app in APPS:
                    text = self.copy_path(a, app, "emulator").read_text(encoding="utf-8")
                    self.assertIn("Local line.", text)
                    self.assertEqual("Shut the emulator down" in text, kind != "replace", (app, kind, text))

    def test_cursor_reads_the_claude_profile_when_claude_is_present_and_its_own_otherwise(self):
        self.start(DEFAULT + EMULATOR)
        both = self.machine_with("both", apps=("claude", "cursor"))
        only = self.machine_with("only", apps=("cursor",))
        for machine in (both, only):
            self.repo(machine, "sample-app")
            machine.sync()
        self.assertEqual(self.installed(both), [f"{self.profile(both, 'claude')}/claude/sample-rules/emulator.md", f"{self.profile(both, 'claude')}/cursor/sample-rules/emulator.md"])
        self.assertEqual(self.installed(only), [f"{self.profile(only, 'cursor')}/cursor/sample-rules/emulator.md"])
        self.assert_nowhere_else(both)

    def test_the_checkout_and_its_guard_files_stay_as_they_were(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        main = self.repo(a, "sample-app")
        (main / "notes.txt").write_text("user file\n", encoding="utf-8")
        (main / "AGENTS.md").write_text("project rules\n", encoding="utf-8")
        before = self.snapshot(main)
        a.sync()
        self.copy_path(a, "claude", "emulator").write_text("edited\n", encoding="utf-8")
        a.sync()
        os.remove(self.copy_path(a, "codex", "emulator"))
        a.sync()
        remove_tree(a.path("Projects", "other")) if a.path("Projects", "other").exists() else None
        self.assertEqual(self.snapshot(main), before)
        self.assertEqual((main / "AGENTS.md").read_text(encoding="utf-8"), "project rules\n")


class EditTests(Case):
    def installed_a(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        return a

    def backups(self, machine):
        base = machine.layout.state / "backups"
        return sorted(p for p in base.rglob("*.edited-*")) if base.is_dir() else []

    def test_an_edited_copy_is_saved_and_rebuilt_and_the_config_source_is_untouched(self):
        a = self.installed_a()
        path = self.copy_path(a, "claude", "emulator")
        path.write_text("My own rule.\n", encoding="utf-8")
        engine, report = a.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "Shut the emulator down before you finish.\n")
        saved = self.backups(a)
        self.assertEqual([p.read_text(encoding="utf-8") for p in saved], ["My own rule.\n"])
        self.assertIn("project-section-edited", self.alerts(engine))
        self.assertEqual(report.edits, [])
        self.assertEqual((a.layout.config / "modules" / "sample-rules" / "sections" / "emulator.md").read_text(encoding="utf-8"), FILES["modules/sample-rules/sections/emulator.md"])
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        engine, _report = a.sync()
        self.assertEqual(len(self.backups(a)), 1)

    def test_the_notice_of_an_edited_copy_closes_after_a_day(self):
        a = self.installed_a()
        self.copy_path(a, "claude", "emulator").write_text("My own rule.\n", encoding="utf-8")
        engine, _report = a.sync()
        self.assertIn("project-section-edited", self.alerts(engine))
        engine, _report = a.sync()
        self.assertIn("project-section-edited", self.alerts(engine))
        path = a.layout.state / "alerts.json"
        alerts = json.loads(path.read_text(encoding="utf-8"))
        for alert in alerts:
            if alert.get("key") == "project-section-edited":
                alert["time"] -= 2 * 86400
        path.write_text(json.dumps(alerts), encoding="utf-8")
        engine, _report = a.sync()
        self.assertNotIn("project-section-edited", self.alerts(engine))

    def test_another_profiles_copy_stays_while_the_section_installs(self):
        a = self.installed_a()
        first = self.copy_path(a, "codex", "emulator")
        self.assertTrue(first.is_file())
        elsewhere = a.path("codex-elsewhere")
        elsewhere.mkdir()
        from agent_kit_sync.model import load_machine
        with a.env():
            os.environ["CODEX_HOME"] = str(elsewhere)
            Engine(a.layout).run(network=False)
            other = project_scope.profile_id("codex", load_machine(a.layout).app_homes["codex"])
        self.assertNotEqual(other, first.parent.parent.name)
        self.assertTrue((a.layout.project_sections / other / "codex" / "sample-rules" / "emulator.md").is_file())
        self.assertTrue(first.is_file(), "a sync with other settings does not take away the first profile's copy")
        self.assertTrue(self.copy_path(a, "claude", "emulator").is_file())

    def test_resolving_a_held_change_does_not_save_an_edited_scoped_copy_as_a_later_edit(self):
        from agent_kit_sync import resolve
        from agent_kit_sync.model import load_machine
        from agent_kit_sync.state import Index
        a = self.installed_a()
        self.copy_path(a, "claude", "emulator").write_text("My own rule.\n", encoding="utf-8")
        with a.env():
            machine = load_machine(a.layout)
            resolve._save_later_edits(a.layout, machine, Index(a.layout), {"item_key": "sample-rules/emulator", "copies": [], "id": "none"}, "use-this")
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")

    def test_a_section_that_fails_to_render_keeps_the_copies_it_had(self):
        a = self.installed_a()
        before = self.copy_path(a, "claude", "emulator").read_text(encoding="utf-8")
        self.change(extra={"modules/sample-rules/sections/emulator.md": "Bad {{kit.nope}} placeholder.\n"}, message="break the section")
        engine, report = a.sync()
        self.assertTrue(any("nope" in error for error in report.errors), report.errors)
        self.assertEqual(self.copy_path(a, "claude", "emulator").read_text(encoding="utf-8"), before)
        self.assertEqual(len(self.installed(a)), 2)
        self.assertIn("module:sample-rules", self.alerts(engine))

    def test_an_app_the_section_no_longer_reaches_loses_its_copy(self):
        a = self.installed_a()
        codex = self.copy_path(a, "codex", "emulator")
        self.assertTrue(codex.is_file())
        data = a.machine_data()
        data["apps"] = ["claude"]
        a.write_machine(data)
        a.sync()
        self.assertTrue(self.copy_path(a, "claude", "emulator").is_file())
        self.assertFalse(codex.exists())

    def test_add_refuses_an_item_for_a_module_that_sets_projects_and_changes_nothing(self):
        a = self.installed_a()
        manifest = a.layout.config / "modules" / "sample-rules" / "module.toml"
        before = manifest.read_bytes()
        item = a.path("note.txt")
        item.write_text("note\n", encoding="utf-8")
        self.assertEqual(self.run_cli(a, "add", str(item), "--module", "sample-rules", "--kind", "file"), 1)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertFalse((a.layout.config / "modules" / "sample-rules" / "files").exists())

    def test_undo_of_a_retirement_leaves_no_orphan_copies(self):
        a = self.installed_a()
        (a.path("Projects") / "other").mkdir()
        remove_tree(a.path("Projects", "sample-app"))
        a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.run_cli(a, "undo", "--yes"), 0)
        self.assertEqual(len(self.installed(a)), 2)
        a.sync()
        self.assertEqual(self.installed(a), [], "the repository is still gone, so the restored files go again")
        self.assertTrue(any(".orphan-" in p.name for p in (a.layout.state / "backups").rglob("*")))

    @unittest.skipIf(os.name == "nt", "creating a link needs a privilege on Windows")
    def test_the_sweep_leaves_a_link_and_a_file_that_is_not_markdown_alone(self):
        a = self.installed_a()
        outside = a.path("outside.md")
        outside.write_text("mine\n", encoding="utf-8")
        folder = self.copy_path(a, "claude", "emulator").parent
        (folder / "linked.md").symlink_to(outside)
        (folder / "notes.txt").write_text("notes\n", encoding="utf-8")
        a.sync()
        self.assertEqual(outside.read_text(encoding="utf-8"), "mine\n")
        self.assertTrue((folder / "linked.md").is_symlink())
        self.assertEqual((folder / "notes.txt").read_text(encoding="utf-8"), "notes\n")
        self.assertTrue(self.copy_path(a, "claude", "emulator").is_file())

    @unittest.skipIf(os.name == "nt", "creating a link needs a privilege on Windows")
    def test_a_link_at_a_copys_place_is_not_written_through(self):
        a = self.installed_a()
        path = self.copy_path(a, "claude", "emulator")
        target = a.path("Projects", "sample-app", "tracked.md")
        target.write_text("tracked\n", encoding="utf-8")
        path.unlink()
        path.symlink_to(target)
        self.change(extra={"modules/sample-rules/sections/emulator.md": "Changed text.\n"}, message="change the text")
        engine, _report = a.sync()
        self.assertEqual(target.read_text(encoding="utf-8"), "tracked\n")
        self.assertIn("project-section-link", self.alerts(engine))
        path.unlink()
        engine, _report = a.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "Changed text.\n")
        self.assertNotIn("project-section-link", self.alerts(engine))

    @unittest.skipIf(os.name == "nt", "creating a link needs a privilege on Windows")
    def test_the_folder_of_copies_as_a_link_is_never_written_into_or_swept(self):
        a = self.installed_a()
        elsewhere = a.path("elsewhere")
        shutil.move(str(a.layout.project_sections), str(elsewhere))
        (elsewhere / "stray.md").write_text("stray\n", encoding="utf-8")
        a.layout.project_sections.symlink_to(elsewhere)
        before = sorted(p.relative_to(elsewhere).as_posix() for p in elsewhere.rglob("*") if p.is_file())
        self.change(extra={"modules/sample-rules/sections/emulator.md": "Changed text.\n"}, message="change the text")
        engine, _report = a.sync()
        after = sorted(p.relative_to(elsewhere).as_posix() for p in elsewhere.rglob("*") if p.is_file())
        self.assertEqual(after, before)
        self.assertEqual((elsewhere / "stray.md").read_text(encoding="utf-8"), "stray\n")
        self.assertIn("project-section-link", self.alerts(engine))

    def retire_then_undo(self, a, plant):
        """Retire the copies, let `plant` put a link where undo would restore one, and run undo. Returns what undo said."""
        (a.path("Projects") / "other").mkdir()
        remove_tree(a.path("Projects", "sample-app"))
        a.sync()
        self.assertEqual(self.installed(a), [])
        plant()
        said = []
        with mock.patch("agent_kit_sync.commands.say", said.append):
            self.assertEqual(self.run_cli(a, "undo", "--yes"), 0)
        return said

    @unittest.skipIf(os.name == "nt", "creating a link needs a privilege on Windows")
    def test_undo_does_not_restore_through_a_link_at_a_copys_place(self):
        a = self.installed_a()
        path = self.copy_path(a, "claude", "emulator")
        outside = a.path("Projects", "sample-backend", "tracked.md")
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("tracked\n", encoding="utf-8")

        def plant():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(outside)

        said = self.retire_then_undo(a, plant)
        self.assertEqual(outside.read_text(encoding="utf-8"), "tracked\n")
        self.assertTrue(path.is_symlink())
        self.assertTrue(any(str(path) in line and "Remove the link" in line for line in said), said)

    @unittest.skipIf(os.name == "nt", "creating a link needs a privilege on Windows")
    def test_undo_does_not_restore_through_a_link_in_a_copys_parent_folder(self):
        a = self.installed_a()
        path = self.copy_path(a, "claude", "emulator")
        parent = a.layout.project_sections / path.relative_to(a.layout.project_sections).parts[0]
        outside = a.path("elsewhere")

        def plant():
            outside.mkdir()
            (outside / "stray.md").write_text("stray\n", encoding="utf-8")
            if parent.exists():
                shutil.rmtree(parent)
            parent.symlink_to(outside)

        said = self.retire_then_undo(a, plant)
        self.assertEqual(sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")), ["stray.md"])
        self.assertEqual((outside / "stray.md").read_text(encoding="utf-8"), "stray\n")
        self.assertTrue(any(str(path) in line and "Remove the link" in line for line in said), said)

    def test_add_refuses_a_name_another_kind_of_item_already_has_and_changes_nothing(self):
        self.start('[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\nprojects = ["sample-app"]\n')
        a = self.machine_with()
        manifest = a.layout.config / "modules" / "sample-rules" / "module.toml"
        before = manifest.read_bytes()
        skill = a.path("skill-source")
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: emulator\ndescription: x\n---\nbody\n", encoding="utf-8")
        self.assertEqual(self.run_cli(a, "add", str(skill), "--module", "sample-rules", "--kind", "skill", "--name", "emulator"), 2)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertFalse((a.layout.config / "modules" / "sample-rules" / "skills").exists())

    def test_add_refuses_a_taken_name_for_an_agent_a_hook_and_a_file(self):
        self.start('[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\nprojects = ["sample-app"]\n')
        a = self.machine_with()
        manifest = a.layout.config / "modules" / "sample-rules" / "module.toml"
        before = manifest.read_bytes()
        sources = {"agent": a.path("helper.md"), "hook": a.path("guard.py"), "file": a.path("notes.txt")}
        for path in sources.values():
            path.write_text("content\n", encoding="utf-8")
        for kind, path in sources.items():
            with self.subTest(kind=kind):
                said = []
                with mock.patch("agent_kit_sync.commands.say", said.append):
                    code = self.run_cli(a, "add", str(path), "--module", "sample-rules", "--kind", kind, "--name", "emulator")
                self.assertEqual(code, 2)
                self.assertTrue(any("already has an item named emulator" in line for line in said), said)
                self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in (a.layout.config / "modules" / "sample-rules").iterdir() if p.name != ".git"), ["module.toml", "sections"])

    def test_add_refuses_a_section_name_a_scoped_section_already_has_and_changes_nothing(self):
        self.start('[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\nprojects = ["sample-app"]\n')
        a = self.machine_with()
        manifest = a.layout.config / "modules" / "sample-rules" / "module.toml"
        before = (manifest.read_bytes(), (a.layout.config / "modules" / "sample-rules" / "sections" / "emulator.md").read_bytes())
        source = a.path("notes.md")
        source.write_text("## Emulator\nSomething else.\n", encoding="utf-8")
        self.assertEqual(self.run_cli(a, "add", str(source), "--module", "sample-rules", "--kind", "section", "--heading", "Emulator"), 2)
        self.assertEqual((manifest.read_bytes(), (a.layout.config / "modules" / "sample-rules" / "sections" / "emulator.md").read_bytes()), before)
        self.assertEqual(source.read_text(encoding="utf-8"), "## Emulator\nSomething else.\n")

    def test_a_deleted_copy_is_recreated_and_nothing_is_carried_to_the_config(self):
        a = self.installed_a()
        os.remove(self.copy_path(a, "claude", "emulator"))
        engine, report = a.sync()
        self.assertTrue(self.copy_path(a, "claude", "emulator").is_file())
        self.assertEqual((report.deletions, report.edits, report.held), ([], [], []))
        self.assertEqual(git(a.layout.config, "status", "--porcelain"), "")
        self.assertEqual(git(a.layout.config, "log", "--oneline").count("\n"), git(self.seed, "log", "--oneline").count("\n"))

    def test_an_unmanaged_file_at_the_destination_is_saved_before_the_copy_replaces_it(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        path = self.copy_path(a, "claude", "emulator")
        path.parent.mkdir(parents=True)
        path.write_text("someone else's file\n", encoding="utf-8")
        engine, report = a.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "Shut the emulator down before you finish.\n")
        kept = [p for p in (a.layout.state / "backups").rglob("emulator.md")]
        self.assertEqual([p.read_text(encoding="utf-8") for p in kept], ["someone else's file\n"])
        self.assertEqual(report.held, [])

    def test_an_edited_copy_is_saved_when_the_last_repository_goes_away(self):
        a = self.installed_a()
        path = self.copy_path(a, "claude", "emulator")
        path.write_text("Edited before the loss.\n", encoding="utf-8")
        (a.path("Projects") / "notes").mkdir()   # A projects folder left empty reads as an unmounted volume, which confirms nothing.
        remove_tree(a.path("Projects", "sample-app"))
        engine, _report = a.sync()
        self.assertFalse(path.exists())
        self.assertEqual([p.read_text(encoding="utf-8") for p in self.backups(a)], ["Edited before the loss.\n"])


class LossTests(Case):
    """A loss counts only when it is confirmed against the checkout the last sync accepted."""

    def installed_a(self, *extra):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        for name in extra:
            self.repo(a, name)
        self.repo(a, "sample-app")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)
        return a

    def assert_kept(self, machine, why):
        engine, report = machine.sync()
        self.assertEqual(len(self.installed(machine)), 2, why)
        self.assertIn("project-scope:sample-app", self.alerts(engine), why)
        self.assertEqual(report.errors, [])
        return engine

    def test_an_empty_mount_point_reads_as_unconfirmed_and_a_second_entry_confirms_the_loss(self):
        a = self.installed_a()
        remove_tree(a.path("Projects", "sample-app"))
        engine = self.assert_kept(a, "the projects folder is empty, as an unmounted volume's is")
        alert = next(x for x in engine.alerts.open() if x["key"] == "project-scope:sample-app")
        self.assertIn("empty", alert["message"])
        self.assertEqual(self.index(a)["scope"]["projects"].keys(), {"sample-app"})
        (a.path("Projects") / "other").mkdir()
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])

    def test_an_empty_folder_where_the_checkout_was_reads_as_unconfirmed(self):
        a = self.installed_a("neighbor")
        remove_tree(a.path("Projects", "sample-app"))
        a.path("Projects", "sample-app").mkdir()
        self.assert_kept(a, "an empty folder is the mount point of an unmounted volume")

    def test_a_removed_git_entry_with_the_git_folder_still_there_reads_as_unconfirmed(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        separate = a.path("metadata", "app.git")
        separate.parent.mkdir()
        make_repo(a.path("Projects", "sample-app"), "--separate-git-dir", str(separate))
        (a.path("Projects", "sample-app") / "file.txt").write_text("content\n", encoding="utf-8")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)
        os.remove(a.path("Projects", "sample-app", ".git"))
        self.assert_kept(a, "the repository data is still where the checkout recorded it")
        shutil.rmtree(separate)
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])

    def test_a_git_folder_that_cannot_be_inspected_keeps_the_copy(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        separate = a.path("metadata", "app.git")
        separate.parent.mkdir()
        make_repo(a.path("Projects", "sample-app"), "--separate-git-dir", str(separate))
        (a.path("Projects", "sample-app") / "file.txt").write_text("content\n", encoding="utf-8")
        a.sync()
        os.remove(a.path("Projects", "sample-app", ".git"))
        real_stat = os.stat
        blocked = os.path.join(os.path.realpath(separate), "objects")

        def refuse(path, *args, **kwargs):
            if os.fspath(path) == blocked:
                raise PermissionError(13, "Permission denied", blocked)
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(os, "stat", refuse):
            engine = self.assert_kept(a, "a denied read of the Git folder proves nothing about the repository")
        alert = next(x for x in engine.alerts.open() if x["key"] == "project-scope:sample-app")
        self.assertIn("cannot be read", alert["message"])

    def test_a_removed_git_folder_in_a_folder_that_has_other_files_is_a_confirmed_loss(self):
        a = self.installed_a("neighbor")
        (a.path("Projects", "sample-app") / "file.txt").write_text("content\n", encoding="utf-8")
        remove_tree(a.path("Projects", "sample-app", ".git"))
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])

    def test_a_projects_folder_that_cannot_be_read_keeps_the_copy(self):
        a = self.installed_a("neighbor")
        real_scandir = os.scandir
        folder = str(a.path("Projects"))

        def refuse(path, *args, **kwargs):
            if str(path) == folder:
                raise PermissionError(13, "Permission denied", folder)
            return real_scandir(path, *args, **kwargs)
        remove_tree(a.path("Projects", "sample-app"))
        with mock.patch.object(os, "scandir", refuse):
            engine = self.assert_kept(a, "a denied read proves nothing about the checkout")
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])

    def test_a_projects_folder_that_stopped_being_a_mount_point_keeps_the_copy(self):
        a = self.installed_a("neighbor")
        with mock.patch.object(os.path, "ismount", lambda path: str(path) == str(a.path("Projects"))):
            a.sync()   # The folder is recorded as a mount point.
        self.assertTrue(self.index(a)["scope"]["mount"])
        remove_tree(a.path("Projects", "sample-app"))
        self.assert_kept(a, "a mount point that turned into an ordinary folder is a volume that left")
        with mock.patch.object(os.path, "ismount", lambda path: str(path) == str(a.path("Projects"))):
            engine, _report = a.sync()   # The volume is mounted again and the checkout is not on it: the loss is confirmed.
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])

    def test_a_folder_that_is_ordinary_again_with_its_checkouts_confirms_a_later_loss(self):
        a = self.installed_a("neighbor")
        with mock.patch.object(os.path, "ismount", lambda path: str(path) == str(a.path("Projects"))):
            a.sync()
        self.assertTrue(self.index(a)["scope"]["mount"])
        a.sync()   # Every checkout is there and the folder is ordinary now, so nothing is in doubt.
        self.assertFalse(self.index(a)["scope"]["mount"])
        remove_tree(a.path("Projects", "sample-app"))
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])

    def test_a_module_that_fails_keeps_the_record_of_the_repositories_it_needed(self):
        section = '[[project_sections]]\nname = "emulator"\nfile = "sections/emulator.md"\nprojects = ["%s"]\n'
        self.start(section % "sample-app")
        a = self.machine_with()
        self.repo(a, "sample-app")
        self.repo(a, "sample-backend")
        a.sync()
        self.assertEqual(set(self.index(a)["scope"]["projects"]), {"sample-app"})
        self.change(module_toml=section % "sample-backend", extra={"modules/sample-rules/sections/emulator.md": "Bad {{kit.nope}} placeholder.\n"},
                    message="name another repository and break the text")
        engine, report = a.sync()
        self.assertTrue(any("nope" in error for error in report.errors), report.errors)
        self.assertIn("sample-app", self.index(a)["scope"]["projects"], "the failed module still needs the repository it was installed for")

    def test_the_record_kept_for_a_failed_module_leaves_out_a_name_judged_lost(self):
        from agent_kit_sync.plan import Plan
        a = self.machine_with()
        with a.env():
            engine = Engine(a.layout)
        folder = str(a.path("Projects"))
        checkout = {"root": "/x", "common_dir": "/x/.git"}
        engine.index.scope = {"folder": folder, "mount": False, "projects": {"lost": checkout, "needed": checkout}}
        plan = Plan()
        plan.failed = ["other-module"]
        plan.scope = project_scope.Assessment(folder, (project_scope.Verdict("lost", project_scope.ABSENT, "no folder"),), (), {})
        engine._record_scope(plan)
        self.assertEqual(set(engine.index.scope["projects"]), {"needed"})

    def test_a_scoped_decision_of_a_module_that_fails_later_is_rolled_back(self):
        self.start('[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n')
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"))
        self.change(module_toml=DEFAULT + EMULATOR + RELEASE.replace("sample-backend", "sample-app"),
                    extra={"modules/sample-rules/sections/release.md": "Bad {{kit.nope}} placeholder.\n"}, message="scope one section and break another")
        engine, report = a.sync()
        self.assertTrue(any("nope" in error for error in report.errors), report.errors)
        self.assertEqual(self.index(a).get("scoped_items", []), [], "the first section was not accepted, because its module failed")
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"), "the global block stays while the module fails")
        self.assertEqual(self.installed(a), [])

    def test_a_missing_projects_folder_keeps_the_copy(self):
        a = self.installed_a()
        remove_tree(a.path("Projects"))
        self.assert_kept(a, "an unreadable projects folder says nothing about the checkout")
        a.path("Projects", "other").mkdir(parents=True)   # Sync recreated the folder, with only its own status folder in it.
        a.sync()
        self.assertEqual(self.installed(a), [])

    def test_a_name_never_accepted_before_is_plainly_absent(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        engine, report = a.sync()
        self.assertEqual((self.installed(a), self.alerts(engine)), ([], []))

    def test_the_record_follows_a_new_projects_folder(self):
        a = self.installed_a()
        data = a.machine_data()
        data["projects"] = str(a.path("Elsewhere"))
        a.write_machine(data)
        a.path("Elsewhere").mkdir()
        engine, _report = a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.alerts(engine), [])


class MoveTests(Case):
    """A section that moves from the global table to the scoped one leaves the instruction files and keeps edits."""

    def test_moving_a_section_removes_its_block_and_keeps_an_edit_made_before_the_move(self):
        self.start('[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n')
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"))
        self.assertIn("Shut the emulator down", a.read(".codex", "AGENTS.md"))
        text = a.read(".claude", "CLAUDE.md").replace("Shut the emulator down before you finish.", "Shut the emulator down, then say so.")
        a.write(a.path(".claude", "CLAUDE.md"), text)
        self.change(DEFAULT + EMULATOR)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertNotIn("emulator", a.read(".claude", "CLAUDE.md").lower().replace("sample-rules/emulator", "x") if a.path(".claude", "CLAUDE.md").exists() else "")
        self.assertEqual(self.copy_path(a, "claude", "emulator").read_text(encoding="utf-8"), "Shut the emulator down, then say so.\n")
        self.assertNotIn("emulator down", a.read(".codex", "AGENTS.md") if a.path(".codex", "AGENTS.md").exists() else "")
        self.assert_nowhere_else(a)
        self.assertEqual(self.index(a)["items"]["sample-rules/emulator"].get("fp") is not None, True)

    def test_a_held_move_keeps_the_global_block_until_the_machine_accepts_it(self):
        self.start('[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n')
        a = self.machine_with(policy=dict(ALL_APPLY, other_changes="ask"))
        self.repo(a, "sample-app")
        a.sync()
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"))
        self.change(DEFAULT + EMULATOR)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"), "the held move leaves the global version in place")
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.index(a).get("scoped_items", []), [])

    def test_undo_of_the_run_that_scoped_a_section_puts_it_back_in_the_instruction_files(self):
        self.start('[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n')
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.change(DEFAULT + EMULATOR)
        a.sync()
        self.assertEqual(self.index(a).get("scoped_items"), ["sample-rules/emulator"])
        self.assertEqual(len(self.installed(a)), 2)
        self.assertEqual(self.run_cli(a, "undo", "--yes"), 0)
        self.assertEqual(self.index(a).get("scoped_items", []), [])
        a.sync()
        self.assertIn("Shut the emulator down", a.read(".claude", "CLAUDE.md"))
        self.assertEqual(self.installed(a), [])

    def test_a_pin_to_the_global_version_does_not_publish_the_section_globally_again(self):
        self.start('[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n')
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        old = git(a.layout.config, "rev-parse", "HEAD").strip()
        self.change(DEFAULT + EMULATOR)
        a.sync()
        data = a.machine_data()
        data["overrides"] = {"sample-rules/emulator": {"kind": "pin", "commit": old}}
        a.write_machine(data)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(engine._scoped_keys, {"sample-rules/emulator"})
        claude = a.path(".claude", "CLAUDE.md")
        self.assertFalse(claude.exists() and "Shut the emulator" in claude.read_text(encoding="utf-8"))
        self.assertEqual(self.installed(a), [], "a pin to the global version installs the section nowhere while the scope is accepted")
        plan = Planner(a.layout, engine.machine, engine._effective_modules(engine.load_modules()[1], False, engine._current_head())[0], lambda m, i: Tree(m.root), None, {"sample-rules/emulator"}).build()
        self.assertEqual([b for b in plan.sections if b.item == "emulator"], [])
        self.assertIn("accepted the scope", next(d for d in plan.scoped if d.key == "sample-rules/emulator").reason)

    def test_removing_a_scoped_section_from_the_config_retires_its_copies(self):
        self.start(DEFAULT + EMULATOR + RELEASE)
        a = self.machine_with()
        self.repo(a, "sample-app")
        self.repo(a, "sample-backend")
        a.sync()
        self.assertEqual(len(self.installed(a)), 4)
        self.change(DEFAULT + EMULATOR, message="drop the release section")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)
        manifest = (a.layout.config / "modules" / "sample-rules" / "module.toml").read_text(encoding="utf-8")
        self.assertNotIn("release", manifest)

    def test_deleting_the_manifest_entry_of_a_scoped_section_keeps_the_scoped_table(self):
        self.start(DEFAULT + EMULATOR + RELEASE)
        a = self.machine_with()
        engine = Engine(a.layout)
        with a.env():
            _inventory, modules = engine.load_modules()
        module = modules[0]
        item = next(i for i in module.items if i.name == "release")
        with a.env():
            engine._delete_item(module, item)
        manifest = (a.layout.config / "modules" / "sample-rules" / "module.toml").read_text(encoding="utf-8")
        self.assertIn("[[project_sections]]", manifest)
        self.assertNotIn('"release"', manifest)
        self.assertFalse((a.layout.config / "modules" / "sample-rules" / "sections" / "release.md").exists())


class ManifestMergeTests(Case):
    def test_a_section_moved_between_tables_is_not_added_back_to_the_old_one(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        old = '[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n'
        engine = Engine(a.layout)
        merged = engine._union_manifest(old.encode("utf-8"), (DEFAULT + EMULATOR).encode("utf-8")).decode("utf-8")
        self.assertEqual(merged, DEFAULT + EMULATOR)
        merged = engine._union_manifest((DEFAULT + EMULATOR).encode("utf-8"), old.encode("utf-8")).decode("utf-8")
        self.assertEqual(merged.count('name = "emulator"'), 1)
        self.assertNotIn("[[project_sections]]", merged)


    def test_restoring_manifest_entries_matches_a_section_across_both_tables(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        with a.env():
            engine = Engine(a.layout)
        manifest = engine.checkout / "modules" / "sample-rules" / "module.toml"
        head = git(engine.checkout, "rev-parse", "HEAD").strip()
        manifest.write_text(DEFAULT, encoding="utf-8")
        self.assertTrue(engine._restore_manifest_entries("sample-rules", head, head, {}))
        restored = manifest.read_text(encoding="utf-8")
        self.assertIn("[[project_sections]]", restored)
        self.assertEqual(restored.count('name = "emulator"'), 1)
        moved = '[[sections]]\nname = "emulator"\nfile = "sections/emulator.md"\n'
        manifest.write_text(moved, encoding="utf-8")
        engine._restore_manifest_entries("sample-rules", head, head, {})
        self.assertEqual(manifest.read_text(encoding="utf-8"), moved)


class MigratedReferenceTests(unittest.TestCase):
    def test_a_scoped_copy_that_names_a_migrated_source_folder_fails_its_module(self):
        from types import SimpleNamespace
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Copy, Plan
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / "OtherVolume" / "Old_status"
            projects = root / "Projects"
            (projects / "status").mkdir(parents=True)
            layout = Layout(root / "kit")
            layout.state.mkdir(parents=True)
            receipt = {"version": 2, "state": "complete", "staged": {}, "retired": [], "explicit_sources": [str(source)], "canonical": str(projects / "status")}
            (layout.state / "status-directory-migration.json").write_text(json.dumps(receipt), encoding="utf-8")
            engine = Engine.__new__(Engine)
            engine.layout = layout
            engine.machine = SimpleNamespace(projects=projects, os="linux")
            copy = Copy(key="scoped|profile|claude|rules/rule", app="claude", module="rules", item="rule", kind="project-section",
                        path=layout.project_sections / "profile" / "claude" / "rules" / "rule.md", source_rel="sections/rule.md",
                        data=f"Read {source / 'data'} first.\n".encode("utf-8"), executable=False, render_kind="text", code=False, local=False, scoped=True)
            plan = Plan(copies=[copy])
            engine._preserve_migrated_references(plan)
            self.assertEqual(plan.failed, ["rules"])
            self.assertEqual(plan.copies, [])
            self.assertTrue(any("rules/rule (claude)" in error and "Old_status" in error for error in plan.errors), plan.errors)


class RemovalTests(Case):
    def test_uninstall_removes_the_copies_with_and_without_a_last_sync(self):
        for flag in ([], ["--without-sync"]):
            with self.subTest(flag=flag):
                self.tearDown()
                self.setUp()
                self.start(DEFAULT + EMULATOR)
                a = self.machine_with()
                self.repo(a, "sample-app")
                a.sync()
                self.assertEqual(len(self.installed(a)), 2)
                self.copy_path(a, "codex", "emulator").write_text("edited\n", encoding="utf-8")
                said = []
                with mock.patch("agent_kit_sync.commands.say", said.append):
                    code = self.run_cli(a, "uninstall", "--yes", *flag)
                self.assertEqual(code, 0)
                if flag:
                    self.assertTrue(any("installed copy of a section for named repositories" in line for line in said), said)
                self.assertEqual(self.installed(a), [])
                saved = [p.read_text(encoding="utf-8") for p in (a.layout.state / "backups").rglob("*.edited-*")]
                if flag:
                    self.assertEqual(saved, ["edited\n"])

    def test_undo_restores_the_copies_a_run_removed(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        remove_tree(a.path("Projects", "sample-app"))
        (a.path("Projects") / "other").mkdir()
        a.sync()
        self.assertEqual(self.installed(a), [])
        self.assertEqual(self.run_cli(a, "undo", "--yes"), 0)
        self.assertEqual(len(self.installed(a)), 2)


class ModuleFieldTests(Case):
    def test_a_change_to_the_module_list_is_judged_like_any_change_to_where_a_module_installs(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        self.assertEqual(self.index(a)["modules"]["sample-rules"]["projects"], ["sample-app", "sample-backend"])
        self.change('projects = ["sample-backend"]\n' + EMULATOR)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.index(a)["modules"]["sample-rules"]["projects"], ["sample-backend"])
        self.assertEqual(self.installed(a), [])   # sample-app is no longer named.
        self.repo(a, "sample-backend")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)


    def test_a_held_change_to_the_module_list_keeps_what_was_installed(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with(policy=dict(ALL_APPLY, other_changes="ask", code_changes="ask"))
        self.repo(a, "sample-app")
        a.sync()
        self.assertEqual(len(self.installed(a)), 2)
        self.change('projects = ["sample-backend"]\n' + EMULATOR)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertTrue(report.held, "narrowing the list is a change to where the module installs, so the policy holds it")
        self.assertEqual(len(self.installed(a)), 2, "the copies stay while the change is held")

    def test_a_pin_to_an_older_scoped_version_keeps_that_versions_own_repositories(self):
        self.start(DEFAULT + EMULATOR)
        a = self.machine_with()
        self.repo(a, "sample-app")
        a.sync()
        old = git(a.layout.config, "rev-parse", "HEAD").strip()
        self.change('projects = ["sample-backend"]\n' + EMULATOR)
        a.sync()
        self.assertEqual(self.installed(a), [], "the current list names only sample-backend")
        data = a.machine_data()
        data["overrides"] = {"sample-rules/emulator": {"kind": "pin", "commit": old}}
        a.write_machine(data)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(len(self.installed(a)), 2, "the pinned version names sample-app, which is present")


class RouteTests(unittest.TestCase):
    def test_routes_follow_the_registering_profile(self):
        from agent_kit_sync.model import Machine
        homes = {app: Path(f"/home/{app}-home") for app in ("claude", "codex", "cursor", "antigravity")}

        def machine(apps):
            return Machine("m", list(apps), homes, [], sys.executable, None, None, {}, {}, {})
        routes = scoped_routes(machine(("claude", "codex", "cursor", "antigravity")), ["claude", "codex", "cursor", "antigravity"])
        self.assertEqual([app for _p, app in routes], ["claude", "codex", "cursor", "antigravity"])
        self.assertEqual(routes[2][0], routes[0][0], "Cursor reads the Claude profile's hook registration")
        self.assertEqual(scoped_routes(machine(("cursor",)), ["cursor"])[0][0], project_scope.profile_id("cursor", homes["cursor"]))
        self.assertNotEqual(project_scope.profile_id("claude", "/a"), project_scope.profile_id("claude", "/b"))
        self.assertEqual(project_scope.profile_id("claude", "/a"), project_scope.profile_id("claude", "/a/"))


if __name__ == "__main__":
    unittest.main()
