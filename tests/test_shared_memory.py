"""Shared memory: rules kept one per file, and the section every app installs, built from them.

Every test here runs a sync through `support.Machine.sync`, which calls `Engine.run` directly,
and adds or removes rules through `cmd_remember` and `cmd_forget`, the handlers behind
`agent-kit-sync remember` and `agent-kit-sync forget`.
"""

import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from support import TwoMachines, git
from agent_kit_sync import memory, sections

KEY = "shared-memory/entries"
SECTION = "modules/shared-memory/sections/entries.md"


class MemoryMachines(TwoMachines):
    APPS = ("claude", "codex", "cursor")

    def setUp(self):
        super().setUp()
        self.seed_files({"kit.toml": "format = 1\n", ".gitattributes": "* text=auto eol=lf\n"})

    def remember(self, machine, text):
        from agent_kit_sync.commands import cmd_remember
        before = set(self.entry_files(machine))
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_remember(SimpleNamespace(text=text), machine.layout), 0)
        (added,) = set(self.entry_files(machine)) - before
        return added

    def forget(self, machine, entry_id):
        from agent_kit_sync.commands import cmd_forget
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_forget(SimpleNamespace(id=entry_id), machine.layout), 0)

    def entries_dir(self, machine):
        return machine.layout.config / "modules" / "shared-memory" / "entries"

    def entry_files(self, machine):
        folder = self.entries_dir(machine)
        return sorted(path.stem for path in folder.glob("*.md")) if folder.is_dir() else []

    def entry_text(self, machine, entry_id):
        return (self.entries_dir(machine) / f"{entry_id}.md").read_text(encoding="utf-8")

    def edit_entry(self, machine, entry_id, text):
        machine.write(self.entries_dir(machine) / f"{entry_id}.md", text + "\n")

    def block(self, machine, *parts):
        return sections.extract(machine.read(*parts))[KEY]

    def cursor_rule(self, machine):
        found = list(machine.path(".cursor", "rules").glob("agent-kit-sync--shared-memory--entries*.mdc"))
        self.assertEqual(len(found), 1, found)
        return found[0].read_text(encoding="utf-8")

    def installed_texts(self, machine):
        return {
            "claude": self.block(machine, ".claude", "CLAUDE.md"),
            "codex": self.block(machine, ".codex", "AGENTS.md"),
            "cursor": self.cursor_rule(machine),
        }

    def edit_block(self, machine, old, new):
        path = machine.path(".claude", "CLAUDE.md")
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        machine.write(path, text.replace(old, new))

    def two_rules(self):
        a = self.machine("a", apps=self.APPS)
        first = self.remember(a, "Keep replies short.")
        second = self.remember(a, "Check the drawer size before printing.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        return a, first, second


class EditedEntryTests(MemoryMachines):
    def test_an_edited_entry_reaches_every_installed_copy_and_machine(self):
        a, first, second = self.two_rules()
        b = self.machine("b", apps=self.APPS)
        b.sync()
        self.edit_entry(a, first, "Keep replies brief.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertTrue(report.pushed)
        for machine in (a, b):
            if machine is b:
                b.sync()
            for app, text in self.installed_texts(machine).items():
                with self.subTest(machine=machine.name, app=app):
                    self.assertIn(f"- Keep replies brief. ({first})", text)
                    self.assertNotIn("Keep replies short.", text)
                    self.assertIn(f"- Check the drawer size before printing. ({second})", text)
        self.assertIn("Keep replies brief.", git(self.remote, "show", f"main:{SECTION}"))

    def test_a_sync_that_changes_an_installed_section_says_so(self):
        a, first, _second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        _engine, report = a.sync()
        self.assertEqual(report.sections, [KEY])
        from agent_kit_sync.cli import _print_report
        out = io.StringIO()
        with redirect_stdout(out):
            _print_report(report)
        self.assertIn(f"Updated sections: {KEY}", out.getvalue())
        self.assertNotIn("Everything is in sync.", out.getvalue())

    def test_an_unchanged_entry_is_not_rewritten(self):
        a, first, second = self.two_rules()
        untouched = self.entries_dir(a) / f"{second}.md"
        before = (untouched.read_bytes(), untouched.stat().st_mtime_ns)
        self.edit_entry(a, first, "Keep replies brief.")
        a.sync()
        self.assertEqual((untouched.read_bytes(), untouched.stat().st_mtime_ns), before)
        # Nothing changed since: the next sync writes no section, entry, or instruction file.
        files = [a.path(".claude", "CLAUDE.md"), a.path(".codex", "AGENTS.md"), a.layout.config / SECTION,
                 self.entries_dir(a) / f"{first}.md", untouched]
        stamps = [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]
        head = git(self.remote, "rev-parse", "main")
        _engine, report = a.sync()
        self.assertEqual((report.sections, report.installed, report.edits, report.pushed), ([], [], [], False))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in files], stamps)
        self.assertEqual(git(self.remote, "rev-parse", "main"), head)

    def test_a_forgotten_entry_is_removed_from_every_installed_copy(self):
        a, first, second = self.two_rules()
        self.forget(a, first)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.sections, [KEY])
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertNotIn(first, text)
                self.assertIn(second, text)

    def test_a_deleted_entry_file_is_removed_from_every_installed_copy(self):
        a, first, second = self.two_rules()
        os.remove(self.entries_dir(a) / f"{first}.md")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertNotIn(first, text)
                self.assertNotIn("Keep replies short.", text)
                self.assertIn(second, text)
        self.assertNotIn(first, git(self.remote, "show", f"main:{SECTION}"))

    def test_an_entry_file_added_by_hand_reaches_every_installed_copy(self):
        a, _first, _second = self.two_rules()
        self.edit_entry(a, "20261201-abc123", "Name every file you mention.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertIn("- Name every file you mention. (20261201-abc123)", text)


class InstalledSectionEditTests(MemoryMachines):
    def test_an_edit_to_the_installed_section_is_kept_in_its_entry_file(self):
        a, first, second = self.two_rules()
        self.edit_block(a, "Keep replies short.", "Keep replies brief.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entry_text(a, first), "Keep replies brief.\n")
        self.assertEqual(self.entry_text(a, second), "Check the drawer size before printing.\n")
        self.assertIn("Keep replies brief.", self.block(a, ".codex", "AGENTS.md"))
        # The next rule added does not lose the edit, because the section is built from the entry files.
        self.remember(a, "Name every file you mention.")
        a.sync()
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertIn(f"- Keep replies brief. ({first})", text)
                self.assertIn("Name every file you mention.", text)

    def test_a_rule_deleted_from_the_installed_section_is_forgotten(self):
        a, first, second = self.two_rules()
        self.edit_block(a, f"\n- Keep replies short. ({first})\n", "")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entry_files(a), [second])
        self.assertNotIn(first, self.block(a, ".codex", "AGENTS.md"))

    def test_an_entry_edit_and_a_section_edit_in_one_sync_both_apply(self):
        a, first, second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        self.edit_block(a, "Check the drawer size", "Check the paper size")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entry_text(a, second), "Check the paper size before printing.\n")
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertIn(f"- Keep replies brief. ({first})", text)
                self.assertIn(f"- Check the paper size before printing. ({second})", text)

    def test_a_section_edit_that_names_no_entry_is_saved_and_set_back(self):
        a, first, _second = self.two_rules()
        self.edit_block(a, f"- Keep replies short. ({first})", "- Keep replies short.\n\nA paragraph that is no rule.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        held = [entry for entry in engine.held.all() if entry["kind"] == "checkout-edit" and entry.get("path") == SECTION]
        self.assertEqual(len(held), 1)
        self.assertIn("checkout:" + SECTION, [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(self.entry_text(a, first), "Keep replies short.\n")
        for app, text in self.installed_texts(a).items():
            with self.subTest(app=app):
                self.assertIn(f"- Keep replies short. ({first})", text)
                self.assertNotIn("A paragraph that is no rule.", text)

    def test_the_same_change_in_an_entry_file_and_the_section_is_not_held(self):
        a, first, _second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        self.edit_block(a, "Keep replies short.", "Keep replies brief.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual([entry for entry in engine.held.all() if entry["kind"] == "checkout-edit"], [])
        self.assertIn(f"- Keep replies brief. ({first})", self.block(a, ".codex", "AGENTS.md"))


class RenderTests(unittest.TestCase):
    def test_parse_reads_back_what_render_writes(self):
        entries = {"20261104-93853a": "Use direct access.", "20261106-f9a099": "Report when nothing is found."}
        self.assertEqual(memory.parse(memory.render(entries)), entries)
        self.assertEqual(memory.parse(memory.render({})), {})

    def test_parse_refuses_text_it_cannot_map_to_entries(self):
        good = memory.render({"20261104-93853a": "Use direct access."})
        for text in (
            good.replace("## Shared memory", "## Memory"),        # a header edit
            good + "\nA paragraph.\n",                             # text outside any rule
            good + "\n- A rule with no id.\n",                     # a rule with no entry
            good + "\n- Again. (20261104-93853a)\n",               # one entry twice
        ):
            with self.subTest(text=text):
                self.assertIsNone(memory.parse(text))

    def test_parse_accepts_windows_line_breaks(self):
        entries = {"20261104-93853a": "Use direct access."}
        self.assertEqual(memory.parse(memory.render(entries).replace("\n", "\r\n")), entries)


if __name__ == "__main__":
    unittest.main()
