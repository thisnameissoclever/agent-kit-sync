"""The Cursor plugin copy of global subagents: written from the same render as ~/.cursor/agents, never read back."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import TwoMachines
from agent_kit_sync import cursor_plugin
from agent_kit_sync.fsutil import ChangedUnderneath
from agent_kit_sync.paths import cursor_plugin_dir
from agent_kit_sync.state import Alerts

HELPER = """
    ---
    name: helper
    description: Helps
    cursor.model: fast
    claude.tools: Read, Grep
    ---
    Help with the task.
    {{kit.only cursor}}
    Only Cursor reads this.
    {{kit.end}}
"""

CONFIG = {
    "kit.toml": """
        format = 1

        [[modules]]
        name = "writing"
    """,
    ".gitattributes": "* text=auto eol=lf\n",
    "modules/writing/module.toml": """
        description = "Writing"

        [[agents]]
        name = "helper"
        file = "agents/helper.md"
    """,
    "modules/writing/agents/helper.md": HELPER,
}


class CursorPluginTests(TwoMachines):
    def setUp(self):
        super().setUp()
        self.seed_files(CONFIG)
        self.a = self.machine("a", apps=("claude", "cursor"))
        self.plugin = self.a.path(".cursor", "plugins", "local", "agent-kit-sync")
        self.copy = self.plugin / "agents" / "helper.md"
        self.real = self.a.path(".cursor", "agents", "helper.md")
        self.manifest = self.plugin / ".cursor-plugin" / "plugin.json"

    def sync(self):
        engine, report = self.a.sync()
        return engine, report

    def alerts(self):
        return {alert["key"]: alert["message"] for alert in Alerts(self.a.layout).open()}

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.plugin.rglob("*") if p.is_file()}

    def test_the_plugin_folder_is_under_the_fake_home(self):
        with self.a.env():
            self.assertEqual(cursor_plugin_dir(), self.plugin)

    def test_copy_equals_the_cursor_render_with_a_manifest_and_a_second_sync_writes_nothing(self):
        self.sync()
        self.assertEqual(self.copy.read_bytes(), self.real.read_bytes())
        self.assertTrue(self.copy.read_bytes().startswith(b"---"))
        self.assertIn(b"Only Cursor reads this.", self.copy.read_bytes())
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        self.assertEqual((manifest["name"], manifest["agents"]), ("agent-kit-sync", "./agents/"))
        before = self.snapshot()
        engine, report = self.sync()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((report.edits, report.deletions, report.held), ([], [], []))
        self.assertFalse([key for key in self.alerts() if key.startswith("cursor-plugin")])

    def test_added_changed_and_removed_agents(self):
        self.sync()
        self.seed_files({
            "modules/writing/module.toml": CONFIG["modules/writing/module.toml"] + """
        [[agents]]
        name = "second"
        file = "agents/second.md"
    """,
            "modules/writing/agents/second.md": "---\nname: second\ndescription: Two\n---\nSecond.\n",
            "modules/writing/agents/helper.md": HELPER.replace("Help with the task.", "Help more."),
        }, "add and change")
        self.sync()
        self.assertIn("Help more.", self.copy.read_text(encoding="utf-8"))
        self.assertTrue((self.plugin / "agents" / "second.md").is_file())
        self.seed_files({"modules/writing/module.toml": CONFIG["modules/writing/module.toml"]}, "remove second")
        self.sync()
        self.assertFalse((self.plugin / "agents" / "second.md").exists())
        self.assertTrue(self.copy.is_file())
        self.seed_files({"modules/writing/module.toml": 'description = "Writing"\n'}, "remove all")
        self.sync()
        self.assertFalse(self.plugin.exists())
        self.assertTrue(self.plugin.parent.is_dir())

    def test_a_module_that_fails_keeps_its_plugin_copy(self):
        self.sync()
        before = self.copy.read_bytes()
        self.seed_files({"modules/writing/agents/helper.md": "---\nname: helper\n{{kit.only cursor}}\nx: 1\n{{kit.end}}\n---\nBroken.\n"}, "break")
        self.sync()
        self.assertEqual(self.copy.read_bytes(), before)
        self.assertTrue(self.manifest.is_file())

    def test_a_held_edit_keeps_the_plugin_copy(self):
        self.sync()
        before = self.copy.read_bytes()
        data = self.a.machine_data()
        data["policy"]["outgoing"] = "ask"
        self.a.write_machine(data)
        self.a.write(self.real, self.real.read_text(encoding="utf-8").replace("Help with the task.", "Mine."))
        engine, report = self.sync()
        self.assertTrue(engine.frozen("writing/helper"))
        self.seed_files({"modules/writing/agents/helper.md": HELPER.replace("Helps", "Changed upstream")}, "change")
        self.sync()
        self.assertEqual(self.copy.read_bytes(), before)

    def test_a_users_own_agent_at_the_cursor_place_gets_no_plugin_copy(self):
        self.a.write(self.real, "---\nname: helper\n---\nMy own.\n")
        self.sync()
        self.assertEqual(self.real.read_text(encoding="utf-8"), "---\nname: helper\n---\nMy own.\n")
        self.assertFalse(self.plugin.exists())

    def test_an_edited_plugin_copy_is_backed_up_replaced_and_never_carried_back(self):
        self.sync()
        original = self.copy.read_bytes()
        self.a.write(self.copy, "edited by hand\n")
        engine, report = self.sync()
        self.assertEqual((report.edits, report.deletions, report.held), ([], [], []))
        self.assertEqual(self.copy.read_bytes(), original)
        self.assertEqual(self.real.read_bytes(), original)
        backups = list((self.a.layout.state / "backups" / "cursor-plugin").iterdir())
        self.assertEqual([b.read_text(encoding="utf-8").strip() for b in backups], ["edited by hand"])
        self.assertIn(str(self.real), self.alerts()["cursor-plugin-edited"])

    def test_a_deleted_plugin_copy_is_written_again_and_deletes_nothing(self):
        self.sync()
        original = self.copy.read_bytes()
        self.copy.unlink()
        engine, report = self.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(self.copy.read_bytes(), original)

    def test_another_plugins_folder_is_left_alone_with_an_alert(self):
        self.a.write(self.manifest, '{"name": "someone-else"}\n')
        engine, report = self.sync()
        self.assertEqual(self.manifest.read_text(encoding="utf-8"), '{"name": "someone-else"}\n')
        self.assertFalse(self.copy.exists())
        self.assertTrue(self.real.is_file())
        self.assertIn("another plugin", self.alerts()["cursor-plugin"])
        self.manifest.unlink()
        self.sync()
        self.assertTrue(self.copy.is_file())
        self.assertNotIn("cursor-plugin", self.alerts())

    def test_a_file_agent_kit_sync_did_not_write_is_left_alone(self):
        self.a.write(self.copy, "someone's own\n")
        self.sync()
        self.assertEqual(self.copy.read_text(encoding="utf-8"), "someone's own\n")
        self.assertIn("helper.md", self.alerts()["cursor-plugin-foreign"])
        self.assertFalse(self.manifest.exists())
        self.copy.unlink()
        self.sync()
        self.assertTrue(self.copy.is_file() and self.manifest.is_file())
        self.assertNotIn("cursor-plugin-foreign", self.alerts())

    def test_cursor_removed_from_the_machine_removes_the_plugin(self):
        self.sync()
        self.assertTrue(self.copy.is_file())
        other = self.plugin.parent / "other-plugin"
        self.a.write(other / "keep.txt", "x\n")
        data = self.a.machine_data()
        data["apps"] = ["claude"]
        self.a.write_machine(data)
        self.sync()
        self.assertFalse(self.plugin.exists())
        self.assertTrue((other / "keep.txt").is_file())

    def test_a_disabled_item_leaves_the_plugin(self):
        self.sync()
        self.assertTrue(self.copy.is_file())
        data = self.a.machine_data()
        data["overrides"] = {"writing/helper": {"kind": "disable"}}
        self.a.write_machine(data)
        self.sync()
        self.assertFalse(self.plugin.exists())

    def test_uninstall_removes_the_plugin(self):
        self.sync()
        self.assertTrue(self.copy.is_file())
        from agent_kit_sync.commands import cmd_uninstall
        with self.a.env():
            self.assertEqual(cmd_uninstall(SimpleNamespace(yes=True), self.a.layout), 0)
        self.assertFalse(self.plugin.exists())

    def test_a_write_failure_raises_an_alert_and_the_sync_still_completes(self):
        with mock.patch.object(cursor_plugin, "atomic_write", side_effect=OSError("disk says no")):
            engine, report = self.sync()
        self.assertTrue(self.real.is_file())
        self.assertIn("disk says no", self.alerts()["cursor-plugin"])
        self.sync()
        self.assertTrue(self.copy.is_file() and self.manifest.is_file())
        self.assertNotIn("cursor-plugin", self.alerts())

    def test_a_copy_that_cannot_be_replaced_raises_an_alert_until_it_can(self):
        self.sync()
        original = self.copy.read_bytes()
        self.a.write(self.real, original.decode("utf-8").replace("Help with the task.", "Help more."))
        blocked = ChangedUnderneath("open in another program")
        real_write = cursor_plugin.atomic_write

        def write(path, data, **options):
            if Path(path) == self.copy:
                raise blocked
            return real_write(path, data, **options)

        with mock.patch.object(cursor_plugin, "atomic_write", side_effect=write):
            self.sync()
        self.assertEqual(self.copy.read_bytes(), original)
        self.assertIn("helper.md is read-only, open in another program", self.alerts()["cursor-plugin"])
        self.sync()
        self.assertIn(b"Help more.", self.copy.read_bytes())
        self.assertNotIn("cursor-plugin", self.alerts())

    def test_add_names_the_file_in_a_cursor_folder_that_was_moved(self):
        self.sync()
        moved = self.a.path("elsewhere", ".cursor")
        data = self.a.machine_data()
        data["app_homes"] = {**data.get("app_homes", {}), "cursor": str(moved)}
        self.a.write_machine(data)
        self.assertIn(str(moved / "agents" / "helper.md"), self.add_message())

    def test_add_on_a_plugin_copy_names_the_file_to_use(self):
        self.sync()
        self.assertIn(str(self.real), self.add_message())

    def add_message(self):
        from agent_kit_sync import commands
        said = []
        with self.a.env(), mock.patch.object(commands, "say", said.append):
            code = commands.cmd_add(SimpleNamespace(path=str(self.copy), local=False, module="writing", kind=None, name=None), self.a.layout)
        self.assertEqual(code, 2)
        return " ".join(said)


if __name__ == "__main__":
    unittest.main()
