"""Shared memory: rules kept one per file, and the section every app installs, built from them.

Every test here runs a sync through `support.Machine.sync`, which calls `Engine.run` directly,
adds or removes rules through `cmd_remember` and `cmd_forget`, the handlers behind
`agent-kit-sync remember` and `agent-kit-sync forget`, and resolves held changes through
`agent_kit_sync.resolve.resolve`, the handler behind `agent-kit-sync held resolve`.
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
ENTRIES = "modules/shared-memory/entries"
ASK_OUTGOING = {"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "ask"}
ASK_INCOMING = {"new_items": "apply", "code_changes": "ask", "other_changes": "ask", "outgoing": "push"}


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

    def resolve(self, machine, entry, choice):
        from agent_kit_sync.resolve import resolve
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(machine.layout, entry["id"], choice), 0)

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
        return sections.extract(machine.read(*parts).replace("\r\n", "\n"))[KEY]

    def cursor_rule(self, machine):
        found = list(machine.path(".cursor", "rules").glob("agent-kit-sync--shared-memory--entries*.mdc"))
        self.assertEqual(len(found), 1, found)
        return found[0].read_text(encoding="utf-8")

    def installed_texts(self, machine):
        texts = {}
        if "claude" in machine.apps:
            texts["claude"] = self.block(machine, ".claude", "CLAUDE.md")
        if "codex" in machine.apps:
            texts["codex"] = self.block(machine, ".codex", "AGENTS.md")
        if "cursor" in machine.apps:
            texts["cursor"] = self.cursor_rule(machine)
        return texts

    def assert_everywhere(self, machine, present=(), absent=()):
        for app, text in self.installed_texts(machine).items():
            with self.subTest(machine=machine.name, app=app):
                for wanted in present:
                    self.assertIn(wanted, text)
                for unwanted in absent:
                    self.assertNotIn(unwanted, text)

    def assert_section_built(self, machine):
        """The section file in the config repo is the text its entry files build, on the remote too."""
        built = memory.render(memory.read_entries(self.entries_dir(machine)))
        self.assertEqual((machine.layout.config / SECTION).read_text(encoding="utf-8"), built)
        self.assertEqual(git(self.remote, "show", f"main:{SECTION}"), built)

    def edit_block(self, machine, old, new):
        path = machine.path(".claude", "CLAUDE.md")
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        machine.write(path, text.replace(old, new))

    def held_of(self, engine, kind):
        return [entry for entry in engine.held.all() if entry["kind"] == kind]

    def two_rules(self, apps=None, policy=None):
        a = self.machine("a", apps=apps or self.APPS, policy=policy)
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
        b.sync()
        for machine in (a, b):
            self.assert_everywhere(machine, [f"- Keep replies brief. ({first})", f"- Check the drawer size before printing. ({second})"], ["Keep replies short."])
        self.assert_section_built(a)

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
        self.assertEqual((report.sections, report.installed, report.edits, report.pushed, report.held), ([], [], [], False, []))
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in files], stamps)
        self.assertEqual(git(self.remote, "rev-parse", "main"), head)

    def test_a_forgotten_entry_is_removed_from_every_installed_copy(self):
        a, first, second = self.two_rules()
        self.forget(a, first)
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.sections, [KEY])
        self.assert_everywhere(a, [second], [first])

    def test_a_deleted_entry_file_is_removed_from_every_installed_copy(self):
        a, first, second = self.two_rules()
        os.remove(self.entries_dir(a) / f"{first}.md")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_everywhere(a, [second], [first, "Keep replies short."])
        self.assert_section_built(a)

    def test_an_entry_file_added_by_hand_reaches_every_installed_copy(self):
        a, _first, _second = self.two_rules()
        self.edit_entry(a, "20261201-abc123", "Name every file you mention.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assert_everywhere(a, ["- Name every file you mention. (20261201-abc123)"])

    def test_entries_that_hold_a_list_an_unusual_name_or_no_text_install_and_carry_back(self):
        a, first, second = self.two_rules()
        self.edit_entry(a, first, "Keep replies short.\n\n- Except for reports.")
        self.edit_entry(a, "my rule", "Name every file you mention.")
        self.edit_entry(a, "20261201-000000", "")
        a.sync()
        self.assert_everywhere(a, ["- Keep replies short.\n\n- Except for reports. (" + first + ")", "- Name every file you mention. (my rule)", "-  (20261201-000000)"])
        # Another rule edited in an installed copy is carried back, and these entries stay as they are.
        self.edit_block(a, "Check the drawer size", "Check the paper size")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held_of(engine, "memory-edit"), [])
        self.assertEqual(self.entry_text(a, second), "Check the paper size before printing.\n")
        self.assertEqual(self.entry_text(a, first), "Keep replies short.\n\n- Except for reports.\n")
        self.assertEqual(self.entry_text(a, "my rule"), "Name every file you mention.\n")


class CommittedEntryTests(MemoryMachines):
    def commit_entry_by_hand(self, machine, entry_id, text):
        self.edit_entry(machine, entry_id, text)
        git(machine.layout.config, "add", "-A")
        git(machine.layout.config, "commit", "-q", "-m", "Edit a rule by hand")

    def test_an_entry_committed_by_hand_reaches_every_installed_copy(self):
        a, first, _second = self.two_rules()
        self.commit_entry_by_hand(a, first, "Keep replies brief.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.sections, [KEY])
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})"], ["Keep replies short."])
        self.assert_section_built(a)

    def test_an_entry_committed_elsewhere_waits_for_this_machines_policy(self):
        a, first, _second = self.two_rules(policy=ASK_INCOMING)
        engine, _report = a.sync()
        for entry in engine.held.all():
            self.resolve(a, entry, "apply")
        a.sync()
        self.assert_everywhere(a, ["Keep replies short."])
        # Another machine's checkout, or GitHub's editor, commits only the entry file.
        self.edit_entry_on_remote(first, "Keep replies brief.")
        engine, _report = a.sync()
        incoming = [entry for entry in engine.held.all() if entry["kind"] == "incoming" and entry.get("item_key") == KEY]
        self.assertEqual(len(incoming), 1)
        self.assert_everywhere(a, ["Keep replies short."], ["Keep replies brief."])
        # Building the section file again approves nothing: the change still waits.
        engine, _report = a.sync()
        self.assertEqual(len([entry for entry in engine.held.all() if entry["kind"] == "incoming" and entry.get("item_key") == KEY]), 1)
        self.assert_everywhere(a, ["Keep replies short."], ["Keep replies brief."])
        self.resolve(a, incoming[0], "apply")
        a.sync()
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})"], ["Keep replies short."])
        self.assert_section_built(a)

    def edit_entry_on_remote(self, entry_id, text):
        git(self.seed, "pull", "-q", "origin", "main")
        path = self.seed / ENTRIES / f"{entry_id}.md"
        path.write_text(text + "\n", encoding="utf-8")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "Edit a rule elsewhere")
        git(self.seed, "push", "-q", "origin", "HEAD:main")

    def test_an_entry_that_fails_the_checks_is_set_back_with_its_section(self):
        a, first, _second = self.two_rules()
        section_before = git(self.remote, "show", f"main:{SECTION}")
        self.edit_entry(a, first, "Write {{kit.nothing}} in templates.")
        engine, report = a.sync()
        self.assertEqual(git(self.remote, "show", f"main:{ENTRIES}/{first}.md"), "Keep replies short.\n")
        self.assertEqual(git(self.remote, "show", f"main:{SECTION}"), section_before)
        self.assertEqual(self.entry_text(a, first), "Keep replies short.\n")
        held = [entry for entry in engine.held.all() if entry["kind"] == "checkout-edit"]
        self.assertEqual([entry.get("path") for entry in held], [f"{ENTRIES}/{first}.md"])
        self.assert_everywhere(a, ["Keep replies short."], ["kit.nothing"])
        _engine, report = a.sync()
        self.assertEqual((report.sections, report.pushed), ([], False))


class InstalledSectionEditTests(MemoryMachines):
    def test_an_edit_to_the_installed_section_is_kept_in_its_entry_file(self):
        a, first, second = self.two_rules()
        self.edit_block(a, "Keep replies short.", "Keep replies brief.")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.edits, [KEY])
        self.assertEqual(self.entry_text(a, first), "Keep replies brief.\n")
        self.assertEqual(self.entry_text(a, second), "Check the drawer size before printing.\n")
        self.assertIn("Keep replies brief.", self.block(a, ".codex", "AGENTS.md"))
        # The next rule added does not lose the edit, because the section is built from the entry files.
        self.remember(a, "Name every file you mention.")
        a.sync()
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})", "Name every file you mention."])
        self.assert_section_built(a)

    def test_a_rule_deleted_from_every_copy_on_this_machine_is_forgotten(self):
        a, first, second = self.two_rules(apps=("claude",))
        self.edit_block(a, f"\n- Keep replies short. ({first})\n", "")
        _engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entry_files(a), [second])
        self.assert_section_built(a)

    def test_a_rule_missing_from_one_copy_is_kept_while_another_copy_has_it(self):
        a, first, second = self.two_rules()
        self.edit_block(a, f"\n- Keep replies short. ({first})\n", "")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.entry_files(a), sorted([first, second]))
        held = self.held_of(engine, "memory-deletion")
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["choices"], ["discard"])
        self.assertIn(f"agent-kit-sync forget {first}", held[0]["summary"])
        self.assert_everywhere(a, [f"- Keep replies short. ({first})"])
        self.assertIn("memory-deletion", [alert["key"] for alert in engine.alerts.open()])
        # Forgetting the rule removes it everywhere and closes the notice.
        self.forget(a, first)
        engine, _report = a.sync()
        self.assertEqual(self.held_of(engine, "memory-deletion"), [])
        self.assertNotIn("memory-deletion", [alert["key"] for alert in engine.alerts.open()])
        self.assert_everywhere(a, [second], [first])

    def test_an_entry_edit_and_a_section_edit_of_other_rules_both_apply(self):
        a, first, second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        self.edit_block(a, "Check the drawer size", "Check the paper size")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held_of(engine, "memory-edit"), [])
        self.assertEqual(self.entry_text(a, second), "Check the paper size before printing.\n")
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})", f"- Check the paper size before printing. ({second})"])

    def test_differing_edits_of_one_rule_keep_the_entry_file_and_say_why(self):
        a, first, _second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        self.edit_block(a, "Keep replies short.", "Keep replies terse.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        held = self.held_of(engine, "memory-edit")
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["choices"], ["discard"])
        self.assertIn("changed the same rules differently", held[0]["summary"])
        self.assertIn(f"rule {first}, whose entry file was changed", held[0]["summary"])
        self.assertNotIn("did not fit", held[0]["summary"])
        self.assertEqual(self.entry_text(a, first), "Keep replies brief.\n")
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})"], ["terse"])

    def test_the_same_change_in_an_entry_file_and_the_section_is_not_held(self):
        a, first, _second = self.two_rules()
        self.edit_entry(a, first, "Keep replies brief.")
        self.edit_block(a, "Keep replies short.", "Keep replies brief.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual([entry for entry in engine.held.all() if entry["kind"] in ("memory-edit", "checkout-edit")], [])
        self.assertIn(f"- Keep replies brief. ({first})", self.block(a, ".codex", "AGENTS.md"))

    def test_a_section_edit_that_is_not_a_list_of_rules_is_saved_and_set_back(self):
        a, first, _second = self.two_rules()
        self.edit_block(a, f"- Keep replies short. ({first})", "- Keep replies short.\n\nA paragraph that is no rule.")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.edits, [])
        held = self.held_of(engine, "memory-edit")
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["choices"], ["discard"])
        self.assertIn("memory-edit", [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(self.entry_text(a, first), "Keep replies short.\n")
        self.assert_everywhere(a, [f"- Keep replies short. ({first})"], ["A paragraph that is no rule."])
        from agent_kit_sync.cli import _print_report
        out = io.StringIO()
        with redirect_stdout(out):
            _print_report(report)
        self.assertNotIn("Carried back", out.getvalue())
        self.resolve(a, held[0], "discard")
        engine, report = a.sync()
        self.assertEqual((self.held_of(engine, "memory-edit"), report.edits, report.sections), ([], [], []))
        self.assertNotIn("memory-edit", [alert["key"] for alert in engine.alerts.open()])

    def test_an_edit_in_a_file_saved_with_windows_line_breaks_is_carried_back(self):
        a, first, second = self.two_rules()
        path = a.path(".claude", "CLAUDE.md")
        text = path.read_text(encoding="utf-8").replace("Keep replies short.", "Keep replies brief.")
        path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held_of(engine, "memory-edit"), [])
        self.assertEqual(self.entry_text(a, first), "Keep replies brief.\n")
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})", second])
        raw = path.read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        _engine, report = a.sync()
        self.assertEqual((report.edits, report.sections, report.installed, report.held), ([], [], [], []))

    def test_a_sync_interrupted_before_its_commit_converges_on_the_next_sync(self):
        a, first, _second = self.two_rules()
        self.edit_block(a, "Keep replies short.", "Keep replies brief.")
        from agent_kit_sync import engine as engine_module

        class Stop(Exception):
            pass
        original = engine_module.Engine.commit_local

        def stop(self, message):
            raise Stop()
        engine_module.Engine.commit_local = stop
        try:
            with self.assertRaises(Stop):
                a.sync()
        finally:
            engine_module.Engine.commit_local = original
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(engine.held.all(), [])
        self.assert_everywhere(a, [f"- Keep replies brief. ({first})"], ["Keep replies short."])
        self.assertIn("Keep replies brief.", git(self.remote, "show", f"main:{ENTRIES}/{first}.md"))
        self.assert_section_built(a)


class TwoMachineTests(MemoryMachines):
    def two_synced(self, policy_a=None):
        a = self.machine("a", apps=self.APPS, policy=policy_a)
        self.seed_rule = self.remember(a, "A rule that creates the module.")
        self.edit_entry(a, "20260101-aaaaaa", "An older rule.")
        self.edit_entry(a, "20260102-bbbbbb", "Another older rule.")
        self.edit_entry(a, "20260201-cccccc", "A later rule.")
        a.sync()
        b = self.machine("b", apps=self.APPS)
        b.sync()
        return a, b

    def test_rules_added_on_two_machines_in_the_same_place_both_install_everywhere(self):
        a, b = self.two_synced()
        # Both new rules sort between the same two rules, so both machines change the same lines of the section file.
        self.edit_entry(a, "20260103-dddddd", "Rule added on machine a.")
        self.edit_entry(b, "20260104-eeeeee", "Rule added on machine b.")
        a.sync()
        engine_b, report_b = b.sync()
        self.assertEqual(report_b.errors, [])
        self.assertEqual([entry for entry in engine_b.held.all() if entry["kind"] == "merge-conflict"], [])
        a.sync()
        for machine in (a, b):
            self.assert_everywhere(machine, ["Rule added on machine a. (20260103-dddddd)", "Rule added on machine b. (20260104-eeeeee)", "A later rule."])
        self.assert_section_built(a)
        self.assert_section_built(b)

    def test_use_this_on_an_old_section_conflict_keeps_every_rule(self):
        a, b = self.two_synced()
        old_section = (b.layout.config / SECTION).read_bytes()
        self.edit_entry(a, "20260301-ffffff", "A rule added after the conflict.")
        a.sync()
        b.sync()
        self.assert_everywhere(b, ["A rule added after the conflict."])
        # A merge conflict an earlier version held for the section file, resolved with use-this.
        from agent_kit_sync.state import Held
        with b.env():
            entry = Held(b.layout).add(f"merge:{SECTION}", "merge-conflict", "An earlier version held this.", ["discard", "use-this"], {"ours": old_section}, path=SECTION)
        self.resolve(b, entry, "use-this")
        engine_b, report_b = b.sync()
        self.assertEqual(report_b.errors, [])
        self.assertEqual(len(self.held_of(engine_b, "memory-edit")), 1)
        a.sync()
        for machine in (a, b):
            self.assertIn("20260301-ffffff", self.entry_files(machine))
            self.assert_everywhere(machine, ["A rule added after the conflict.", "An older rule.", "A later rule."])
        self.assert_section_built(b)

    def test_approving_a_held_edit_writes_only_the_rules_it_changed(self):
        a, b = self.two_synced(policy_a=ASK_OUTGOING)
        self.edit_block(a, "An older rule.", "An older rule, edited on a.")
        engine_a, _report = a.sync()
        outgoing = [entry for entry in engine_a.held.all() if entry["kind"] == "outgoing" and entry.get("item_key") == KEY]
        self.assertEqual(len(outgoing), 1)
        self.edit_entry(b, "20260301-ffffff", "A rule added on machine b.")
        b.sync()
        a.sync()
        self.resolve(a, outgoing[0], "approve")
        engine_a, report_a = a.sync()
        self.assertEqual(report_a.errors, [])
        b.sync()
        for machine in (a, b):
            self.assertEqual([entry for entry in self.entry_files(machine) if entry != self.seed_rule],
                             ["20260101-aaaaaa", "20260102-bbbbbb", "20260201-cccccc", "20260301-ffffff"])
            self.assert_everywhere(machine, ["An older rule, edited on a. (20260101-aaaaaa)", "A rule added on machine b.", "A later rule."])
        self.assert_section_built(a)


class RenderTests(unittest.TestCase):
    def test_parse_reads_back_what_render_writes(self):
        cases = [
            {"20261104-93853a": "Use direct access.", "20261106-f9a099": "Report when nothing is found."},
            {},
            {"20261104-93853a": "Keep replies short.\n\n- Except for reports.", "20261106-f9a099": "Check the size."},
            {"my rule": "A file named by hand.", "20261104-93853a": ""},
            {"20261104-93853a": "Use the defaults (notes)\n\n- More detail."},
        ]
        for entries in cases:
            with self.subTest(entries=entries):
                self.assertEqual(memory.parse(memory.render(entries), memory.HEADER, entries), entries)

    def test_parse_refuses_text_it_cannot_map_to_rules(self):
        good = memory.render({"20261104-93853a": "Use direct access."})
        known = ["20261104-93853a"]
        for text in (
            good.replace("## Shared memory", "## Memory"),        # a header edit
            good + "\nA paragraph.\n",                             # text outside any rule
            good + "\n- A rule with no id.\n",                     # a rule with no entry
            good + "\n- Again. (20261104-93853a)\n",               # one entry twice
        ):
            with self.subTest(text=text):
                self.assertIsNone(memory.parse(text, memory.HEADER, known))

    def test_parse_accepts_windows_line_breaks(self):
        entries = {"20261104-93853a": "Use direct access."}
        self.assertEqual(memory.parse(memory.render(entries).replace("\n", "\r\n"), memory.HEADER, entries), entries)


if __name__ == "__main__":
    unittest.main()
