"""Copies of one item edited differently on one machine before a sync: no edit is lost.

The last edit written is carried back, and each other one is saved in a held change of kind
`edit-conflict`. When the item's edit is held instead, the held change saves every edited copy.
Nothing a person can choose on such a held change overwrites an edit it has not saved, and what it
saved stays on disk after the choice.
"""

import io
import os
import re
import time
from contextlib import redirect_stdout
from pathlib import Path

from support import git
from test_module_fields import ALL_APPLY, NOTES, PLAIN
from test_own_edits import APPS, OwnEditCase

from agent_kit_sync.state import Held

THREE = 'apps = ["claude", "codex", "antigravity"]\n'
SOURCE = "modules/work/skills/notes/SKILL.md"
ASK_OUT = dict(ALL_APPLY, outgoing="ask")
AGENT = '[[agents]]\nname = "helper"\nfile = "agents/helper.md"\n'
AGENT_FILE = {"modules/work/agents/helper.md": "---\nname: helper\ndescription: Helps\n---\nHelp.\n"}


def notes(body: str) -> str:
    return f"---\nname: notes\ndescription: Notes\n---\n{body}\n"


class ConflictCase(OwnEditCase):
    def start_on(self, apps=APPS, items=(NOTES,), policy=ALL_APPLY, extra=None, names=("claude", "codex")):
        self.start(apps, *items, extra=extra)
        a = self.machine("a", policy=policy, apps=names)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        return a, engine

    def copy(self, engine, app, rel="skills/notes/SKILL.md"):
        return Path(next(e["path"] for e in engine.index.copies.values() if e["app"] == app and e["source_rel"] == rel))

    def edit_in_turn(self, machine, *edits):
        """Write each (path, old text, new text) so that each file is newer than the one before it."""
        start = time.time_ns() - 100_000_000_000
        for number, (path, old, new) in enumerate(edits):
            text = path.read_text(encoding="utf-8")
            self.assertIn(old, text)
            path.write_text(text.replace(old, new), encoding="utf-8", newline="")
            os.utime(path, ns=(start + number * 1_000_000_000,) * 2)

    def entries(self, machine, kind="edit-conflict"):
        return [entry for entry in Held(machine.layout).all() if entry["kind"] == kind]

    def saved(self, machine, entry):
        """The texts a held change saved, by the app each came from."""
        held = Held(machine.layout)
        return {record["app"]: held.blob(entry, record["name"]).decode("utf-8").replace("\r\n", "\n")  # Machine.write uses the OS's line breaks.
                for record in entry["copies"] if record.get("name")}

    def run_resolve(self, machine, entry, choice, code=0):
        result, out = self.cli(machine, "held", "resolve", entry["id"], choice)
        self.assertEqual(result, code, out)
        return out

    def kept_on_disk(self, machine, text):
        """Whether `text` is still in a file under the kit folder's resolved changes."""
        folder = machine.layout.state / "resolved"
        return any(text in path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file())

    def remote_text(self, rel=SOURCE):
        return git(self.remote, "show", "main:" + rel)

    def synced(self, machine):
        engine, report = machine.sync()
        self.assertEqual(report.errors, [])
        return engine


class TwoEditTests(ConflictCase):
    def conflict(self):
        a, engine = self.start_on()
        claude, codex = self.copy(engine, "claude"), self.copy(engine, "codex")
        self.edit_in_turn(a, (claude, "Take notes.", "Claude's notes."), (codex, "Take notes.", "Codex's notes."))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("edit-conflict", "work/notes")])
        return a, engine, claude, codex

    def test_the_later_edit_is_carried_and_the_other_is_saved(self):
        a, engine, claude, codex = self.conflict()
        entry, = self.entries(a)
        self.assertEqual(entry["choices"], ["discard", "use-this"])
        self.assertEqual(self.saved(a, entry), {"claude": notes("Claude's notes.")})
        self.assertIn("The Codex edit was kept", entry["summary"])
        self.assertIn(str(claude), entry["summary"])
        self.assertIn(entry["id"], engine.report.held)
        self.assertIn("edit-conflict:work/notes", [alert["key"] for alert in engine.alerts.open()])
        self.assertIn("Codex's notes.", self.remote_text())
        for path in (claude, codex):
            self.assertEqual(path.read_text(encoding="utf-8"), notes("Codex's notes."))
        engine = self.synced(a)  # It stays held, and nothing is carried or held again.
        self.assertEqual(self.held(engine), [("edit-conflict", "work/notes")])

    def test_held_show_prints_what_is_saved(self):
        a, _engine, claude, _codex = self.conflict()
        entry, = self.entries(a)
        code, out = self.cli(a, "held")
        self.assertIn(f"held show {entry['id']}", out)
        code, out = self.cli(a, "held", "show", entry["id"])
        self.assertEqual(code, 0)
        for part in ("Claude's notes.", str(claude), entry["files"][entry["copies"][0]["name"]], "use-this"):
            self.assertIn(part, out)
        code, out = self.cli(a, "held", "show", "nothing")
        self.assertEqual(code, 2)

    def test_discard_keeps_the_carried_edit_and_the_saved_one_stays_on_disk(self):
        a, _engine, claude, _codex = self.conflict()
        entry, = self.entries(a)
        out = self.run_resolve(a, entry, "discard")
        self.assertIn(str(a.layout.state / "resolved" / entry["id"]), out)
        self.assertTrue(self.kept_on_disk(a, "Claude's notes."))
        engine = self.synced(a)
        self.assertEqual(self.held(engine), [])
        self.assertNotIn("edit-conflict:work/notes", [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(claude.read_text(encoding="utf-8"), notes("Codex's notes."))

    def test_use_this_carries_the_saved_edit_instead(self):
        a, _engine, claude, codex = self.conflict()
        entry, = self.entries(a)
        out = self.run_resolve(a, entry, "use-this")
        self.assertIn(str(claude), out)
        self.assertEqual(claude.read_text(encoding="utf-8"), notes("Claude's notes."))
        self.assertTrue(self.kept_on_disk(a, "Codex's notes."))  # What the copy held before.
        engine = self.synced(a)
        self.assertEqual(self.held(engine), [])
        self.assertIn("Claude's notes.", self.remote_text())
        self.assertEqual(codex.read_text(encoding="utf-8"), notes("Claude's notes."))

    def test_use_this_never_writes_over_an_edit_that_is_not_synced(self):
        a, _engine, claude, _codex = self.conflict()
        entry, = self.entries(a)
        a.write(claude, notes("A newer edit."))
        out = self.run_resolve(a, entry, "use-this", code=1)
        self.assertIn("sync", out)
        self.assertEqual(claude.read_text(encoding="utf-8"), notes("A newer edit."))
        self.assertEqual(self.saved(a, self.entries(a)[0]), {"claude": notes("Claude's notes.")})

    def test_a_second_conflict_in_the_same_copy_keeps_the_first_saved_edit(self):
        a, _engine, claude, codex = self.conflict()
        self.edit_in_turn(a, (claude, "Codex's notes.", "Second Claude."), (codex, "Codex's notes.", "Second Codex."))
        self.synced(a)
        self.assertEqual(sorted(self.saved(a, entry)["claude"] for entry in self.entries(a)),
                         sorted([notes("Claude's notes."), notes("Second Claude.")]))

    def test_the_same_edit_in_both_copies_is_no_conflict(self):
        a, engine = self.start_on()
        self.edit_in_turn(a, *((self.copy(engine, app), "Take notes.", "Same notes.") for app in ("claude", "codex")))
        engine = self.synced(a)
        self.assertEqual(self.held(engine), [])
        self.assertIn("Same notes.", self.remote_text())

    def test_two_different_new_files_of_one_name(self):
        a, engine = self.start_on()
        paths = [self.copy(engine, app).parent / "extra.md" for app in ("claude", "codex")]
        for number, path in enumerate(paths):
            a.write(path, f"Extra {number}.\n")
            os.utime(path, ns=(time.time_ns() - (10 - number) * 1_000_000_000,) * 2)
        engine = self.synced(a)
        entry, = self.entries(a)
        self.assertEqual(self.saved(a, entry), {"claude": "Extra 0.\n"})
        self.assertIn("Extra 1.", self.remote_text("modules/work/skills/notes/extra.md"))
        self.run_resolve(a, entry, "use-this")
        self.synced(a)
        self.assertIn("Extra 0.", self.remote_text("modules/work/skills/notes/extra.md"))


class OtherKindTests(ConflictCase):
    def test_three_copies_save_both_of_the_edits_not_carried(self):
        a, engine = self.start_on(THREE, names=("claude", "codex", "antigravity"))
        apps = ("claude", "codex", "antigravity")
        self.edit_in_turn(a, *((self.copy(engine, app), "Take notes.", f"Notes of {app}.") for app in apps))
        engine = self.synced(a)
        saved = {}
        for entry in self.entries(a):
            saved.update(self.saved(a, entry))
        self.assertEqual(saved, {app: notes(f"Notes of {app}.") for app in ("claude", "codex")})
        self.assertIn("Notes of antigravity.", self.remote_text())
        first = next(entry for entry in self.entries(a) if "claude" in self.saved(a, entry))
        self.run_resolve(a, first, "use-this")
        self.synced(a)
        self.assertIn("Notes of claude.", self.remote_text())
        self.assertEqual([self.saved(a, entry) for entry in self.entries(a)], [{"codex": notes("Notes of codex.")}])

    def test_two_sections_edited_differently(self):
        a, _engine = self.start_on(items=(PLAIN,))
        claude, codex = a.path(".claude", "CLAUDE.md"), a.path(".codex", "AGENTS.md")
        self.edit_in_turn(a, (claude, "Write plainly.", "Write for Claude."), (codex, "Write plainly.", "Write for Codex."))
        self.synced(a)
        entry, = self.entries(a)
        self.assertEqual(self.saved(a, entry), {"claude": "Write for Claude.\n"})
        self.assertNotIn("Write for Claude.", claude.read_text(encoding="utf-8"))
        self.run_resolve(a, entry, "use-this")
        self.synced(a)
        self.assertIn("Write for Claude.", self.remote_text("modules/work/sections/plain.md"))
        self.assertIn("Write for Claude.", codex.read_text(encoding="utf-8"))

    def test_two_subagent_definitions_in_different_formats(self):
        a, engine = self.start_on(items=(AGENT,), extra=AGENT_FILE)
        claude = self.copy(engine, "claude", "agents/helper.md")
        codex = self.copy(engine, "codex", "agents/helper.md")
        self.edit_in_turn(a, (claude, "Help.", "Help Claude."), (codex, "Help.", "Help Codex."))
        self.synced(a)
        entry, = self.entries(a)
        self.assertIn("Help Claude.", self.saved(a, entry)["claude"])
        self.assertIn("Help Codex.", self.remote_text("modules/work/agents/helper.md"))

    def test_local_text_edited_differently_in_two_copies(self):
        a, engine = self.start_on()
        local = a.layout.root / "local-notes.md"
        local.write_text("Local line.\n", encoding="utf-8", newline="")
        data = a.machine_data()
        data["overrides"] = {"work/notes": {"kind": "append", "file": str(local)}}
        a.write_machine(data)
        engine = self.synced(a)
        claude, codex = self.copy(engine, "claude"), self.copy(engine, "codex")
        self.edit_in_turn(a, (claude, "Local line.", "Claude local."), (codex, "Local line.", "Codex local."))
        self.synced(a)
        entry, = self.entries(a)
        self.assertIn("Claude local.", self.saved(a, entry)["claude"])
        self.assertIn("Codex local.", local.read_text(encoding="utf-8"))


class DeletionAgainstEditTests(ConflictCase):
    EXTRA = {"modules/work/skills/notes/usage.md": "Use it.\n"}

    def test_the_edit_stays_and_the_held_change_says_a_copy_was_deleted(self):
        a, engine = self.start_on(extra=self.EXTRA)
        rel = "skills/notes/usage.md"
        claude, codex = self.copy(engine, "claude", rel), self.copy(engine, "codex", rel)
        claude.unlink()
        a.write(codex, "Use it daily.\n")
        engine = self.synced(a)
        entry, = self.entries(a)
        self.assertEqual(entry["choices"], ["discard"])  # There is no saved edit to use.
        self.assertEqual(entry["files"], {})
        self.assertIn("deleted", entry["summary"])
        self.assertNotIn("saved here", entry["summary"])
        self.assertEqual(claude.read_text(encoding="utf-8"), "Use it daily.\n")
        self.assertIn("Use it daily.", self.remote_text("modules/work/" + rel))
        code, out = self.cli(a, "held", "show", entry["id"])
        self.assertEqual(code, 0)
        self.assertIn("deleted", out)
        out = self.run_resolve(a, entry, "discard")
        self.assertNotIn("other edit", out)
        self.assertEqual(self.held(self.synced(a)), [])

    def test_a_subagent_deleted_in_one_app_and_edited_in_another(self):
        a, engine = self.start_on(items=(AGENT,), extra=AGENT_FILE)
        claude = self.copy(engine, "claude", "agents/helper.md")
        codex = self.copy(engine, "codex", "agents/helper.md")
        codex.unlink()
        self.edit_in_turn(a, (claude, "Help.", "Help more."))
        self.synced(a)
        entry, = self.entries(a)
        self.assertEqual(entry["choices"], ["discard"])
        self.assertIn("Help more.", codex.read_text(encoding="utf-8"))


class HeldEditTests(ConflictCase):
    """When the edit of an item is held, no copy of it is carried, so the held change saves each one."""

    def two_edits(self, a, engine, old="Take notes."):
        claude, codex = self.copy(engine, "claude"), self.copy(engine, "codex")
        self.edit_in_turn(a, (claude, old, "Claude's notes."), (codex, old, "Codex's notes."))
        engine = self.synced(a)
        return claude, codex, engine

    def both(self):
        return {"claude": notes("Claude's notes."), "codex": notes("Codex's notes.")}

    def test_an_outgoing_hold_saves_every_edited_copy(self):
        a, engine = self.start_on(policy=ASK_OUT)
        claude, codex, engine = self.two_edits(a, engine)
        entry, = self.entries(a, "outgoing")
        self.assertEqual(self.saved(a, entry), self.both())
        self.assertIn("Codex", entry["summary"])
        out = self.run_resolve(a, entry, "approve")
        self.assertIn(str(a.layout.state / "resolved" / entry["id"]), out)
        self.synced(a)
        self.assertEqual(claude.read_text(encoding="utf-8"), notes("Codex's notes."))
        self.assertTrue(self.kept_on_disk(a, "Claude's notes."))

    def test_discarding_a_held_edit_keeps_every_edit_on_disk(self):
        a, engine = self.start_on()
        source = a.layout.config / SOURCE
        self.other({SOURCE: notes("Another machine's notes.")})
        git(a.layout.config, "pull", "-q", "--ff-only")  # The source moved on, so neither edit can be carried.
        claude, codex, engine = self.two_edits(a, engine)
        entry, = self.entries(a, "edit")
        self.assertEqual(self.saved(a, entry), self.both())
        code, out = self.cli(a, "held", "show", entry["id"])
        self.assertIn("Claude's notes.", out)
        self.assertIn("Codex's notes.", out)
        self.run_resolve(a, entry, "discard")
        self.synced(a)
        self.assertEqual(claude.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))
        for text in ("Claude's notes.", "Codex's notes."):
            self.assertTrue(self.kept_on_disk(a, text))

    def edited_while_held(self, choice):
        a, engine = self.start_on(policy=ASK_OUT)
        claude, codex = self.copy(engine, "claude"), self.copy(engine, "codex")
        self.edit_in_turn(a, (claude, "Take notes.", "First edit."))
        self.synced(a)
        entry, = self.entries(a, "outgoing")
        a.write(codex, notes("Made while it was held."))
        out = self.run_resolve(a, entry, choice, code=1)
        self.assertIn(str(codex), out)
        entry, = self.entries(a, "outgoing")
        self.assertEqual(self.saved(a, entry), {"claude": notes("First edit."), "codex": notes("Made while it was held.")})
        self.assertEqual(codex.read_text(encoding="utf-8"), notes("Made while it was held."))
        self.run_resolve(a, entry, choice)
        self.synced(a)
        self.assertTrue(self.kept_on_disk(a, "Made while it was held."))

    def test_discard_saves_an_edit_made_after_the_hold_before_it_may_overwrite_it(self):
        self.edited_while_held("discard")

    def test_approve_saves_an_edit_made_after_the_hold_before_it_may_overwrite_it(self):
        self.edited_while_held("approve")

    def test_discard_of_a_held_section_saves_a_block_edited_after_the_hold(self):
        a, _engine = self.start_on(items=(PLAIN,), policy=ASK_OUT)
        claude, codex = a.path(".claude", "CLAUDE.md"), a.path(".codex", "AGENTS.md")
        self.edit_in_turn(a, (claude, "Write plainly.", "First edit."))
        self.synced(a)
        entry, = self.entries(a, "outgoing")
        self.edit_in_turn(a, (codex, "Write plainly.", "Later edit."))
        self.run_resolve(a, entry, "discard", code=1)
        entry, = self.entries(a, "outgoing")
        self.assertEqual(self.saved(a, entry), {"claude": "First edit.\n", "codex": "Later edit.\n"})
        self.run_resolve(a, entry, "discard")
        self.synced(a)
        self.assertIn("Write plainly.", codex.read_text(encoding="utf-8"))
        self.assertTrue(self.kept_on_disk(a, "Later edit."))
