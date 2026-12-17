"""Sync creates the projects folder's `_status` folders, and a files item can keep one file there."""

import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace

from support import TwoMachines, remove_tree
from agent_kit_sync import status_folder
from agent_kit_sync.model import ConfigError, load_module
from agent_kit_sync.engine import Engine
from agent_kit_sync.plan import Planner
from agent_kit_sync.tree import Tree

EXCLUSIONS_MODULE = """
    [[files]]
    name = "exclusions"
    path = "exclusions.md"
    projects_path = "_status/exclusions.md"
"""


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aks-status-"))
        self.addCleanup(remove_tree, self.tmp)
        self.projects = self.tmp / "Projects"
        self.projects.mkdir()

    def test_creates_both_folders_and_a_starter_commitments_file(self):
        result = status_folder.provision(self.projects)
        self.assertEqual(result.errors, [])
        self.assertTrue((self.projects / "_status/state").is_dir())
        text = (self.projects / "_status/state/commitments.md").read_text(encoding="utf-8")
        self.assertIn("this machine's company-commitments list", text)
        self.assertIn("not been gathered yet", text)
        self.assertIn("open-loops sweep", text)
        self.assertEqual(len(result.created), 3)
        self.assertEqual(status_folder.provision(self.projects).created, [])

    def test_never_overwrites_commitments_or_other_files(self):
        state = self.projects / "_status/state"
        state.mkdir(parents=True)
        (state / "commitments.md").write_bytes(b"real list\r\n")
        (self.projects / "_status/exclusions.md").write_bytes(b"mine")
        result = status_folder.provision(self.projects)
        self.assertEqual(result.created, [])
        self.assertEqual((state / "commitments.md").read_bytes(), b"real list\r\n")
        self.assertEqual((self.projects / "_status/exclusions.md").read_bytes(), b"mine")

    def test_creates_a_missing_projects_folder_only_inside_an_existing_parent(self):
        fresh = self.tmp / "New"
        result = status_folder.provision(fresh)
        self.assertEqual(result.errors, [])
        self.assertTrue((fresh / "_status/state/commitments.md").is_file())
        missing = self.tmp / "NotMounted" / "Projects"
        result = status_folder.provision(missing)
        self.assertEqual(result.created, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn(str(missing), result.errors[0])
        self.assertFalse(missing.parent.exists())
        self.assertEqual(status_folder.provision(None).created, [])

    def test_leaves_the_retired_status_folder_alone_and_reports_it(self):
        old = self.projects / "status"
        (old / "state").mkdir(parents=True)
        (old / "state/commitments.md").write_bytes(b"old data")
        before = sorted(str(path.relative_to(old)) for path in old.rglob("*"))
        result = status_folder.provision(self.projects)
        self.assertEqual(result.retired_name_found, [old])
        self.assertEqual(sorted(str(path.relative_to(old)) for path in old.rglob("*")), before)
        self.assertEqual((old / "state/commitments.md").read_bytes(), b"old data")
        self.assertTrue((self.projects / "_status/state/commitments.md").is_file())

    def test_a_failed_starter_write_is_reported_and_leaves_no_partial_file(self):
        real_fdopen = os.fdopen

        class FullDisk:
            def __init__(self, handle):
                self.handle = handle
            def __enter__(self):
                return self
            def __exit__(self, *details):
                self.handle.close()
            def write(self, text):
                raise OSError("No space left on device")

        with mock.patch("agent_kit_sync.status_folder.os.fdopen", lambda *args, **kwargs: FullDisk(real_fdopen(*args, **kwargs))):
            result = status_folder.provision(self.projects)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("commitments.md", result.errors[0])
        self.assertFalse((self.projects / "_status/state/commitments.md").exists())
        self.assertEqual(status_folder.provision(self.projects).errors, [])
        self.assertTrue((self.projects / "_status/state/commitments.md").is_file())

    def test_reports_a_commitments_path_that_is_not_a_file(self):
        (self.projects / "_status/state/commitments.md").mkdir(parents=True)
        result = status_folder.provision(self.projects)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("commitments.md", result.errors[0])
        self.assertTrue((self.projects / "_status/state/commitments.md").is_dir())

    def test_reports_a_file_where_a_folder_belongs(self):
        (self.projects / "_status").write_bytes(b"not a folder")
        result = status_folder.provision(self.projects)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("_status", result.errors[0])
        self.assertEqual((self.projects / "_status").read_bytes(), b"not a folder")


class IndexTests(unittest.TestCase):
    def test_dropping_a_fixed_place_copy_ends_its_replacement_approval(self):
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.state import Index
        with tempfile.TemporaryDirectory() as folder:
            layout = Layout(Path(folder) / "kit")
            layout.state.mkdir(parents=True)
            index = Index(layout)
            index.copies["fixed"] = {"app": "kit", "item_key": "status/exclusions", "fixed_place": True}
            index.copies["plain"] = {"app": "kit", "item_key": "status/other"}
            index.approvals["replace:kit|status/exclusions"] = "/p/_status/exclusions.md"
            index.approvals["replace:kit|status/other"] = "1"
            index.drop_copy("fixed")
            index.drop_copy("plain")
            self.assertNotIn("replace:kit|status/exclusions", index.approvals)
            self.assertIn("replace:kit|status/other", index.approvals)


class ResolveTests(unittest.TestCase):
    def test_approving_a_collision_records_the_place_for_a_fixed_place_file_only(self):
        from agent_kit_sync import resolve
        index = SimpleNamespace(approvals={})
        resolve._collision(None, None, index, {"app": "kit", "item_key": "status/exclusions", "place": "/p/_status/exclusions.md"}, "config-replaces-local")
        self.assertEqual(index.approvals["replace:kit|status/exclusions"], "/p/_status/exclusions.md")
        resolve._collision(None, None, index, {"app": "claude", "item_key": "writing/helper"}, "config-replaces-local")
        self.assertEqual(index.approvals["replace:claude|writing/helper"], "1")


class SyncTests(TwoMachines):
    def config(self, exclusions="Excluded: example\n"):
        self.seed_files({
            "kit.toml": 'format = 1\n\n[[modules]]\nname = "status"\n',
            ".gitattributes": "* text=auto eol=lf\n",
            "modules/status/module.toml": EXCLUSIONS_MODULE,
            "modules/status/exclusions.md": exclusions,
        })

    def test_sync_creates_the_folders_and_installs_the_exclusions_file(self):
        self.config()
        a = self.machine("a")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        projects = a.home / "Projects"
        self.assertEqual((projects / "_status/exclusions.md").read_text(), "Excluded: example\n")
        self.assertTrue((projects / "_status/state/commitments.md").is_file())
        self.assertFalse((a.layout.installed / "status").exists())

    def test_sync_without_a_projects_folder_on_disk_creates_nothing(self):
        self.seed_files({"kit.toml": 'format = 1\n', })
        a = self.machine("a")
        data = a.machine_data()
        data["projects"] = str(a.home / "Missing" / "Projects")
        data["worktrees"] = str(a.home / "Missing" / "Projects" / "_worktrees")
        a.write_machine(data)
        a.sync()
        self.assertFalse((a.home / "Missing").exists())

    def test_retired_status_folder_raises_an_alert_naming_both_paths_and_is_untouched(self):
        self.config()
        a = self.machine("a")
        old = a.home / "Projects" / "status"
        old.mkdir(parents=True)
        (old / "keep.md").write_text("data")
        engine, _report = a.sync()
        alerts = [alert for alert in engine.alerts.open() if alert["key"] == "status-folder-retired"]
        self.assertEqual(len(alerts), 1)
        self.assertIn(str(old), alerts[0]["message"])
        self.assertIn(str(a.home / "Projects" / "_status"), alerts[0]["message"])
        self.assertEqual((old / "keep.md").read_text(), "data")
        self.assertEqual(sorted(path.name for path in old.iterdir()), ["keep.md"])
        old_copy = old.with_name("moved")
        (old / "keep.md").unlink()
        old.rename(old_copy)
        engine, _report = a.sync()
        self.assertNotIn("status-folder-retired", [alert["key"] for alert in engine.alerts.open()])

    def test_existing_exclusions_file_that_differs_is_not_silently_replaced(self):
        self.config()
        a = self.machine("a")
        target = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(target, "My own list\n")
        a.sync()
        self.assertEqual(target.read_text(), "My own list\n")

    def test_adding_projects_path_to_an_installed_item_checks_the_new_place_for_a_collision(self):
        self.seed_files({
            "kit.toml": 'format = 1\n\n[[modules]]\nname = "status"\n',
            "modules/status/module.toml": '[[files]]\nname = "exclusions"\npath = "exclusions.md"\n',
            "modules/status/exclusions.md": "Excluded: example\n",
        })
        a = self.machine("a")
        a.sync()
        installed = a.layout.installed / "status" / "exclusions.md"
        self.assertTrue(installed.is_file())
        own = a.home / "Projects/_status/exclusions.md"
        a.write(own, "My own list\n")
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE}, message="Keep the file in the projects folder")
        engine, _report = a.sync()
        self.assertEqual(own.read_text(), "My own list\n")
        self.assertIn("collision", [entry["kind"] for entry in engine.held.all()])
        self.assertFalse(installed.exists())

    def test_a_moved_projects_folder_is_not_taken_for_a_deleted_file(self):
        self.config()
        a = self.machine("a")
        a.sync()
        projects = a.home / "Projects"
        projects.rename(a.home / "ProjectsMoved")
        engine, _report = a.sync()
        self.assertEqual((a.layout.config / "modules/status/exclusions.md").read_text(), "Excluded: example\n")
        self.assertTrue((a.layout.config / "modules/status/module.toml").is_file())
        self.assertEqual([entry for entry in engine.held.all() if entry["kind"] == "deletion"], [])
        self.assertEqual((projects / "_status/exclusions.md").read_text(), "Excluded: example\n")
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\n")

    def remote_text(self, path):
        from support import git
        return git(self.remote, "show", "main:" + path)

    def test_local_edit_is_carried_back_and_reaches_the_other_machine(self):
        self.config()
        a = self.machine("a")
        a.sync()
        target = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(target, "Excluded: example\nExcluded: another\n")
        a.sync()
        self.assertEqual((a.layout.config / "modules/status/exclusions.md").read_text(), "Excluded: example\nExcluded: another\n")
        b = self.machine("b")
        b.sync()
        self.assertEqual((b.home / "Projects/_status/exclusions.md").read_text(), "Excluded: example\nExcluded: another\n")
        self.assertFalse((b.layout.installed / "status").exists())

    def test_conflicting_edits_on_two_machines_hold_this_machines_version(self):
        self.config()
        a = self.machine("a")
        b = self.machine("b")
        a.sync()
        b.sync()
        a.write(a.home / "Projects/_status/exclusions.md", "Excluded: from a\n")
        a.sync()
        b.write(b.home / "Projects/_status/exclusions.md", "Excluded: from b\n")
        engine, _report = b.sync()
        entries = [entry for entry in engine.held.all() if entry["kind"] == "merge-conflict"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(engine.held.blob(entries[0], "ours").replace(b"\r\n", b"\n"), b"Excluded: from b\n")  # This machine's edit is kept, with a choice to restore it.

    def test_projects_path_must_stay_inside_the_projects_folder_and_name_a_file(self):
        for where in ("../escape.md", "/abs.md", "C:/abs.md", "folder/", "_status\\\\exclusions.md"):
            with self.subTest(where=where):
                root = self.tmp / ("module-" + where.replace("/", "_").replace(":", "_").replace("\\", "_"))
                root.mkdir()
                (root / "module.toml").write_text(f'[[files]]\nname = "x"\npath = "x.md"\nprojects_path = "{where}"\n', encoding="utf-8")
                (root / "x.md").write_text("x\n", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_module(root, "status", False)
        root = self.tmp / "module-folder"
        (root / "docs").mkdir(parents=True)
        (root / "docs/a.md").write_text("a\n", encoding="utf-8")
        (root / "module.toml").write_text('[[files]]\nname = "x"\npath = "docs"\nprojects_path = "_status/docs"\n', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "is a folder"):
            load_module(root, "status", False)

    def test_projects_path_refuses_the_retired_folder_the_commitments_list_and_empty_paths(self):
        bad = ("status/x.md", "Status/x.md", "STATUS/a/b.md", "_status/state/commitments.md", "_STATUS/State/Commitments.md", "", ".", "a/./b.md", "a//b.md")
        for index, where in enumerate(bad):
            with self.subTest(where=where):
                root = self.tmp / f"bad-{index}"
                root.mkdir()
                (root / "module.toml").write_text(f'[[files]]\nname = "x"\npath = "x.md"\nprojects_path = "{where}"\n', encoding="utf-8")
                (root / "x.md").write_text("x\n", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_module(root, "status", False)
        for index, where in enumerate(("_status/exclusions.md", "statuses/x.md", "_status/state/other.md")):
            root = self.tmp / f"good-{index}"
            root.mkdir()
            (root / "module.toml").write_text(f'[[files]]\nname = "x"\npath = "x.md"\nprojects_path = "{where}"\n', encoding="utf-8")
            (root / "x.md").write_text("x\n", encoding="utf-8")
            load_module(root, "status", False)

    def test_a_removed_item_or_a_changed_projects_path_removes_the_unmodified_file_and_stops_tracking_it(self):
        from agent_kit_sync.state import Index
        self.config()
        a = self.machine("a")
        a.sync()
        old = a.home / "Projects" / "_status" / "exclusions.md"
        commitments = a.home / "Projects" / "_status" / "state" / "commitments.md"
        self.assertTrue(old.is_file())
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE.replace('projects_path = "_status/exclusions.md"', 'projects_path = "_status/moved.md"')}, message="Change the place")
        engine, _report = a.sync()
        self.assertFalse(old.exists())
        self.assertTrue((a.home / "Projects" / "_status").is_dir())
        self.assertTrue(commitments.is_file())
        moved = a.home / "Projects" / "_status" / "moved.md"
        self.assertTrue(moved.is_file())
        self.assertEqual(moved.read_text(encoding="utf-8"), "Excluded: example\n")
        self.assertFalse(any(entry["path"] == str(old) for entry in engine.index.copies.values()))
        self.seed_files({"kit.toml": "format = 1\n"}, message="Remove the module")
        engine, _report = a.sync()
        self.assertFalse(moved.exists())
        self.assertTrue((a.home / "Projects" / "_status").is_dir())
        self.assertTrue(commitments.is_file())
        self.assertFalse(any("_status" in entry["path"] for entry in engine.index.copies.values()))
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))

    def test_excluding_a_module_via_tags_removes_unmodified_fixed_place_file_and_keeps_repo_copy(self):
        from agent_kit_sync.state import Index
        self.config()
        a = self.machine("a", tags=("group-b",))
        b = self.machine("b", tags=("group-a",))
        a.sync()
        b.sync()
        target_a = a.home / "Projects" / "_status" / "exclusions.md"
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        self.assertTrue(target_a.is_file())
        self.assertTrue(target_b.is_file())
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertFalse(target_a.exists())
        self.assertTrue((a.home / "Projects" / "_status" / "state" / "commitments.md").is_file())
        self.assertFalse(any("_status" in entry["path"] for entry in engine.index.copies.values()))
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))
        self.assertTrue((a.layout.config / "modules" / "status" / "exclusions.md").is_file())
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\n")
        b.sync()
        self.assertEqual(target_b.read_text(encoding="utf-8"), "Excluded: example\n")

    def test_local_edit_carried_back_while_remote_excludes_module_removes_local_file(self):
        self.config()
        a = self.machine("a", tags=("group-b",))
        b = self.machine("b", tags=("group-a",))
        a.sync()
        b.sync()
        target_a = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(target_a, "Excluded: example\nExcluded: carried\n")
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("status/exclusions", report.edits)
        self.assertTrue(report.pushed)
        self.assertFalse(target_a.exists())
        self.assertTrue((a.home / "Projects" / "_status").is_dir())
        self.assertFalse(any("_status" in entry["path"] for entry in engine.index.copies.values()))
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\nExcluded: carried\n")
        b.sync()
        self.assertEqual((b.home / "Projects" / "_status" / "exclusions.md").read_text(encoding="utf-8"), "Excluded: example\nExcluded: carried\n")

    def test_unmanaged_file_outside_home_is_backed_up_and_restored_when_retired(self):
        from agent_kit_sync.resolve import resolve
        self.config()
        a = self.machine("a", tags=("group-b",))
        external_projects = self.tmp / "external-projects"
        external_projects.mkdir()
        data = a.machine_data()
        data["projects"] = str(external_projects)
        data["worktrees"] = str(external_projects / "_worktrees")
        a.write_machine(data)
        own = external_projects / "_status" / "exclusions.md"
        a.write(own, "My own list\n")
        engine, _report = a.sync()
        collision = next(e for e in engine.held.all() if e["kind"] == "collision")
        with a.env():
            resolve(a.layout, collision["id"], "config-replaces-local")
        a.sync()
        self.assertEqual(own.read_text(encoding="utf-8"), "Excluded: example\n")
        with a.env():
            backup = Engine(a.layout)._backup_path(own)
        self.assertIsNotNone(backup)
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), "My own list\n")
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(own.read_text(encoding="utf-8"), "My own list\n")
        self.assertFalse(backup.exists())
        self.assertFalse(any("_status" in entry["path"] for entry in engine.index.copies.values()))

    def test_edited_retired_fixed_place_file_is_kept_with_alert_and_tracking_dropped(self):
        from agent_kit_sync.commands import cmd_uninstall
        from agent_kit_sync.state import Alerts, Index
        self.config()
        a = self.machine("a", tags=("group-b",))
        a.sync()
        target = a.home / "Projects" / "_status" / "exclusions.md"
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        with a.env():
            engine = Engine(a.layout)
            commit_local = engine.commit_local

            def commit_then_edit(message):
                commit_local(message)
                a.write(target, "Excluded: local edit\n")

            engine.commit_local = commit_then_edit
            report = engine.run()
        self.assertEqual(report.errors, [])
        self.assertEqual(target.read_text(encoding="utf-8"), "Excluded: local edit\n")
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))
        alerts = [alert for alert in engine.alerts.open() if alert["key"].startswith("fixed-place:")]
        self.assertEqual(len(alerts), 1)
        self.assertIn(str(target), alerts[0]["message"])
        # Matching again cleanly clears the fixed-place alert.
        data = a.machine_data()
        data["tags"] = ["group-a"]
        a.write_machine(data)
        target.write_bytes(b"Excluded: example\n")
        engine, _report = a.sync()
        self.assertEqual([alert for alert in engine.alerts.open() if alert["key"].startswith("fixed-place:")], [])

        # Uninstall without a final sync also keeps uncarried local edits and drops tracking.
        self.config()
        b = self.machine("b")
        b.sync()
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        b.write(target_b, "Excluded: kept on uninstall\n")
        with b.env():
            with mock.patch("agent_kit_sync.setup.restore_registrations"):
                self.assertEqual(cmd_uninstall(SimpleNamespace(yes=True, without_sync=True), b.layout), 0)
            self.assertFalse(any("_status" in entry["path"] for entry in Index(b.layout).copies.values()))
            alerts_b = [alert for alert in Alerts(b.layout).open() if alert["key"].startswith("fixed-place:")]
        self.assertEqual(target_b.read_text(encoding="utf-8"), "Excluded: kept on uninstall\n")
        self.assertEqual(len(alerts_b), 1)
        self.assertIn(str(target_b), alerts_b[0]["message"])

    def test_non_regular_retired_fixed_place_path_is_kept_with_alert_and_tracking_dropped(self):
        from agent_kit_sync.state import Index
        self.config()
        a = self.machine("a", tags=("group-b",))
        a.sync()
        target = a.home / "Projects" / "_status" / "exclusions.md"
        target.unlink()
        target.mkdir()
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertTrue(target.is_dir())
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\n")
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))
        alerts = [alert for alert in engine.alerts.open() if alert["key"].startswith("fixed-place:")]
        self.assertEqual(len(alerts), 1)
        self.assertIn(str(target), alerts[0]["message"])

    def test_symlink_retired_fixed_place_path_is_kept_with_alert_and_tracking_dropped(self):
        from agent_kit_sync.state import Index
        self.config()
        b = self.machine("b")
        b.sync()
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        decoy = b.home / "decoy.md"
        decoy.write_text("decoy\n", encoding="utf-8")
        data_b = b.machine_data()
        data_b.setdefault("overrides", {})["status"] = {"kind": "disable"}
        b.write_machine(data_b)
        target_b.unlink()
        try:
            os.symlink(decoy, target_b)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks are unavailable on this host: {error}")
        engine_b, _report_b = b.sync()
        self.assertTrue(target_b.is_symlink())
        self.assertEqual(decoy.read_text(encoding="utf-8"), "decoy\n")
        with b.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(b.layout).copies.values()))
        self.assertTrue(any(alert["key"].startswith("fixed-place:") for alert in engine_b.alerts.open()))

    def test_undo_reverses_retired_fixed_place_removal(self):
        from agent_kit_sync.commands import cmd_undo
        from agent_kit_sync.resolve import resolve
        self.config()
        a = self.machine("a")
        a.sync()
        target = a.home / "Projects" / "_status" / "exclusions.md"
        self.seed_files({"kit.toml": "format = 1\n"}, message="Remove the module")
        a.sync()
        self.assertFalse(target.exists())
        with a.env():
            self.assertEqual(cmd_undo(SimpleNamespace(yes=True), a.layout), 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "Excluded: example\n")

        self.config()
        b = self.machine("b")
        own = b.home / "Projects" / "_status" / "exclusions.md"
        b.write(own, "My own list\n")
        engine_b, _report_b = b.sync()
        collision = next(e for e in engine_b.held.all() if e["kind"] == "collision")
        with b.env():
            resolve(b.layout, collision["id"], "config-replaces-local")
        b.sync()
        self.assertEqual(own.read_text(encoding="utf-8"), "Excluded: example\n")
        self.seed_files({"kit.toml": "format = 1\n"}, message="Remove module after replacement")
        b.sync()
        self.assertEqual(own.read_text(encoding="utf-8"), "My own list\n")
        b.write(own, "My own list, edited\n")
        with b.env():
            self.assertEqual(cmd_undo(SimpleNamespace(yes=True), b.layout), 0)
        self.assertEqual(own.read_text(encoding="utf-8"), "Excluded: example\n")
        with b.env():
            backup = Engine(b.layout)._backup_path(own)
        self.assertEqual(backup.read_text(encoding="utf-8"), "My own list, edited\n")

    def test_uninstall_removes_unmodified_fixed_place_file_and_keeps_folder(self):
        from agent_kit_sync.commands import cmd_uninstall
        self.config()
        a = self.machine("a")
        a.sync()
        target = a.home / "Projects" / "_status" / "exclusions.md"
        commitments = a.home / "Projects" / "_status" / "state" / "commitments.md"
        self.assertTrue(target.is_file())
        with a.env():
            with mock.patch("agent_kit_sync.setup.restore_registrations"):
                self.assertEqual(cmd_uninstall(SimpleNamespace(yes=True, without_sync=True), a.layout), 0)
        self.assertFalse(target.exists())
        self.assertTrue((a.home / "Projects" / "_status").is_dir())
        self.assertTrue(commitments.is_file())

    def test_pre_sync_edit_with_local_disable_or_tag_change_preserves_edit(self):
        from agent_kit_sync.state import Index
        self.config()
        a = self.machine("a")
        a.sync()
        target_a = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(target_a, "Excluded: edited locally\n")
        data_a = a.machine_data()
        data_a.setdefault("overrides", {})["status"] = {"kind": "disable"}
        a.write_machine(data_a)
        engine_a, report_a = a.sync()
        self.assertEqual(report_a.errors, [])
        self.assertEqual(target_a.read_text(encoding="utf-8"), "Excluded: edited locally\n")
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\n")
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))
        self.assertEqual(len([alert for alert in engine_a.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)

        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\n'}, message="Require group-a")
        b = self.machine("b", tags=("group-a",))
        b.sync()
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        b.write(target_b, "Excluded: edited on b\n")
        data_b = b.machine_data()
        data_b["tags"] = ["group-b"]
        b.write_machine(data_b)
        engine_b, report_b = b.sync()
        self.assertEqual(report_b.errors, [])
        self.assertEqual(target_b.read_text(encoding="utf-8"), "Excluded: edited on b\n")
        self.assertEqual(self.remote_text("modules/status/exclusions.md"), "Excluded: example\n")
        with b.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(b.layout).copies.values()))
        self.assertEqual(len([alert for alert in engine_b.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)

    def test_pre_sync_edit_when_remote_removes_module_preserves_edit(self):
        from agent_kit_sync.state import Index
        self.config()
        a = self.machine("a")
        a.sync()
        target_a = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(target_a, "Excluded: from a\n")
        self.seed_files({"kit.toml": "format = 1\n"}, message="Remove status module from manifest")
        engine_a, report_a = a.sync()
        self.assertEqual(report_a.errors, [])
        self.assertEqual(target_a.read_text(encoding="utf-8"), "Excluded: from a\n")
        with a.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(a.layout).copies.values()))
        self.assertEqual(len([alert for alert in engine_a.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)

    def test_pre_sync_edit_when_remote_conflicts_and_excludes_tag_preserves_edit(self):
        from agent_kit_sync.state import Index
        self.config()
        b = self.machine("b", tags=("group-b",))
        b.sync()
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        b.write(target_b, "Excluded: from b\n")
        self.seed_files({
            "modules/status/exclusions.md": "Excluded: from remote\n",
            "modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n',
        }, message="Update exclusions and exclude group-b")
        engine_b, report_b = b.sync()
        self.assertEqual(report_b.errors, [])
        self.assertEqual(target_b.read_text(encoding="utf-8"), "Excluded: from b\n")
        with b.env():
            self.assertFalse(any("_status" in entry["path"] for entry in Index(b.layout).copies.values()))
        self.assertEqual(len([alert for alert in engine_b.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)
        conflicts = [entry for entry in engine_b.held.all() if entry["kind"] == "merge-conflict"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(engine_b.held.blob(conflicts[0], "ours").replace(b"\r\n", b"\n"), b"Excluded: from b\n")

    def test_retired_fixed_place_alert_closes_when_path_is_removed(self):
        self.config()
        a = self.machine("a", tags=("group-b",))
        a.sync()
        target_a = a.home / "Projects" / "_status" / "exclusions.md"
        target_a.unlink()
        target_a.mkdir()
        self.seed_files({"modules/status/module.toml": EXCLUSIONS_MODULE + '\n[requires]\ntags = ["group-a"]\nexclude_tags = ["group-b"]\n'}, message="Limit module tags")
        engine_a, _report_a = a.sync()
        self.assertEqual(len([alert for alert in engine_a.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)
        target_a.rmdir()
        engine_a, _report_a = a.sync()
        self.assertEqual([alert for alert in engine_a.alerts.open() if alert["key"].startswith("fixed-place:")], [])

    def test_retired_fixed_place_alert_closes_on_collision_or_age(self):
        self.config()
        b = self.machine("b")
        b.sync()
        target_b = b.home / "Projects" / "_status" / "exclusions.md"
        b.write(target_b, "Excluded: mine\n")
        data_b = b.machine_data()
        data_b.setdefault("overrides", {})["status"] = {"kind": "disable"}
        b.write_machine(data_b)
        engine_b, _report_b = b.sync()
        self.assertEqual(len([alert for alert in engine_b.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)
        data_b = b.machine_data()
        data_b.get("overrides", {}).pop("status", None)
        b.write_machine(data_b)
        engine_b, _report_b = b.sync()
        self.assertTrue(any(entry["kind"] == "collision" for entry in engine_b.held.all()))
        self.assertEqual(target_b.read_text(encoding="utf-8"), "Excluded: mine\n")
        self.assertEqual([alert for alert in engine_b.alerts.open() if alert["key"].startswith("fixed-place:")], [])

        c = self.machine("c")
        c.sync()
        target_c = c.home / "Projects" / "_status" / "exclusions.md"
        c.write(target_c, "Excluded: keep\n")
        data_c = c.machine_data()
        data_c.setdefault("overrides", {})["status"] = {"kind": "disable"}
        c.write_machine(data_c)
        engine_c, _report_c = c.sync()
        self.assertEqual(len([alert for alert in engine_c.alerts.open() if alert["key"].startswith("fixed-place:")]), 1)
        alerts_file = c.layout.state / "alerts.json"
        saved_alerts = json.loads(alerts_file.read_text(encoding="utf-8"))
        for item in saved_alerts:
            if item.get("key", "").startswith("fixed-place:"):
                item["time"] = float(item.get("time", 0)) - 90000
        alerts_file.write_text(json.dumps(saved_alerts), encoding="utf-8")
        engine_c, _report_c = c.sync()
        self.assertEqual(target_c.read_text(encoding="utf-8"), "Excluded: keep\n")
        self.assertEqual([alert for alert in engine_c.alerts.open() if alert["key"].startswith("fixed-place:")], [])

    def test_pre_existing_backup_is_set_aside_when_retired_with_edit(self):
        from agent_kit_sync.resolve import resolve
        self.config()
        a = self.machine("a")
        own = a.home / "Projects" / "_status" / "exclusions.md"
        a.write(own, "Original list\n")
        engine, _report = a.sync()
        collision = next(e for e in engine.held.all() if e["kind"] == "collision")
        with a.env():
            resolve(a.layout, collision["id"], "config-replaces-local")
        a.sync()
        with a.env():
            backup = Engine(a.layout)._backup_path(own)
        self.assertEqual(backup.read_text(encoding="utf-8"), "Original list\n")
        a.write(own, "Edited list\n")
        data = a.machine_data()
        data.setdefault("overrides", {})["status"] = {"kind": "disable"}
        a.write_machine(data)
        a.sync()
        self.assertEqual(own.read_text(encoding="utf-8"), "Edited list\n")
        self.assertFalse(backup.exists())
        kept = sorted(backup.parent.glob("exclusions.md.deleted-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(encoding="utf-8"), "Original list\n")
        data = a.machine_data()
        data.get("overrides", {}).pop("status", None)
        a.write_machine(data)
        engine, _report = a.sync()
        collision = next(e for e in engine.held.all() if e["kind"] == "collision")
        with a.env():
            resolve(a.layout, collision["id"], "config-replaces-local")
        a.sync()
        self.assertEqual(own.read_text(encoding="utf-8"), "Excluded: example\n")
        self.assertEqual(backup.read_text(encoding="utf-8"), "Edited list\n")

    def test_item_without_a_projects_folder_fails_its_module_only(self):
        self.config()
        a = self.machine("a")
        with a.env():
            engine = Engine(a.layout)
            modules = [module for module in engine.load_modules()[1] if module.name == "status"]
        for projects in (None, a.home / "NoSuchFolder"):
            machine = replace(engine.machine, projects=projects)
            plan = Planner(a.layout, machine, modules, lambda module, item: Tree(module.root)).build()
            self.assertEqual(plan.failed, ["status"])
            self.assertIn("projects folder", plan.errors[0])
        keys = []
        for name in ("One", "Two"):
            (a.home / name).mkdir()
            plan = Planner(a.layout, replace(engine.machine, projects=a.home / name), modules, lambda module, item: Tree(module.root)).build()
            self.assertEqual((plan.failed, [copy.path for copy in plan.copies]), ([], [a.home / name / "_status/exclusions.md"]))
            keys.append(plan.copies[0].key)
        self.assertNotEqual(keys[0], keys[1])  # A moved projects folder is a new copy, checked for a collision.

    def test_a_folder_in_the_files_place_is_held_as_a_collision_and_left_alone(self):
        self.config()
        a = self.machine("a")
        with a.env():
            engine = Engine(a.layout)
            modules = [module for module in engine.load_modules()[1] if module.name == "status"]
        folder = a.home / "Projects"
        (folder / "_status/exclusions.md").mkdir(parents=True)
        plan = Planner(a.layout, engine.machine, modules, lambda module, item: Tree(module.root)).build()
        with mock.patch.object(engine.held, "add", return_value={"id": "held-1"}), mock.patch.object(engine.alerts, "raise_"):
            found = engine._collisions({copy.key: copy for copy in plan.copies})
        self.assertEqual(found, {"kit|status/exclusions"})
        self.assertTrue((folder / "_status/exclusions.md").is_dir())

    def test_a_replacement_approval_covers_only_the_place_it_was_given_for(self):
        self.config()
        a = self.machine("a")
        with a.env():
            engine = Engine(a.layout)
            modules = [module for module in engine.load_modules()[1] if module.name == "status"]
        folder = a.home / "Projects"
        folder.mkdir()
        (folder / "_status").mkdir()
        (folder / "_status/exclusions.md").write_text("My own list\n", encoding="utf-8")
        plan = Planner(a.layout, engine.machine, modules, lambda module, item: Tree(module.root)).build()
        wanted = {copy.key: copy for copy in plan.copies}
        group = "kit|status/exclusions"
        for approved, expect_held in ((str(folder / "_status/exclusions.md"), False), (str(a.home / "Elsewhere/_status/exclusions.md"), True), ("1", True)):
            with self.subTest(approved=approved):
                engine.index.approvals["replace:" + group] = approved
                with mock.patch.object(engine.held, "add", return_value={"id": "held-1"}) as add, mock.patch.object(engine.alerts, "raise_"):
                    found = engine._collisions(wanted)
                self.assertEqual(found, {group} if expect_held else set())
                if expect_held:
                    self.assertEqual(add.call_args.kwargs["place"], str(folder / "_status/exclusions.md"))


if __name__ == "__main__":
    unittest.main()
