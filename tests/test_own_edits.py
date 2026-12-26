"""Another machine's change to an item this machine edited follows this machine's policy.

This machine's own edit installs here at once. The version it judges another machine's change
against is the version it installed with only its own edit laid over it, so code that arrives
together with the edit, in the same sync, in a push retry, or while the item waits, is asked about
like any other incoming change, and the edit stays installed while it waits.
"""

import io
import json
import subprocess
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

from support import git
from test_module_fields import CODE_ASKS, HOOK, NOTES, PLAIN, TEXT_ASKS, TOOLING, FieldsCase

EDITED = "---\nname: notes\ndescription: Notes\n---\nLocal notes.\n"
SCRIPT = {"modules/work/skills/notes/run.py": "print('another machine')\n"}
APPS = 'apps = ["claude", "codex"]\n'
FOLDERS = (".claude", ".agents")  # Where Claude Code and Codex read skills.


class OwnEditCase(FieldsCase):
    def held(self, engine):
        """Held changes of items, as kind and item."""
        return sorted((entry["kind"], entry["item_key"]) for entry in engine.held.all() if entry.get("item_key"))

    def other(self, files=None, message="another machine's change", remove=()):
        """Commit a change from another machine to the config repo."""
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        for rel in remove:
            git(self.seed, "rm", "-q", rel)
        if files:
            self.seed_files(files, message)
        else:
            git(self.seed, "commit", "-q", "-m", message)
            git(self.seed, "push", "-q", "origin", "HEAD:main")

    def script_here(self, machine, skill="notes"):
        return any(machine.path(folder, "skills", skill, "run.py").exists() for folder in FOLDERS)

    def assert_edit_installed(self, machine, text="Local notes."):
        for folder in FOLDERS:
            self.assertIn(text, machine.read(folder, "skills", "notes", "SKILL.md"))

    def edit_notes(self, machine, text=EDITED):
        machine.write(machine.path(".claude", "skills", "notes", "SKILL.md"), text)

    def answer(self, machine, engine, item_key, choice):
        from agent_kit_sync.resolve import resolve
        entry = next(e for e in engine.held.all() if e.get("item_key") == item_key)
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(machine.layout, entry["id"], choice), 0)

    def hook_copy(self, engine, rel="hooks/guard.py"):
        return Path(next(e["path"] for e in engine.index.copies.values() if e["item_key"] == "work/guard" and e["source_rel"] == rel))

    def held_code(self, machine):
        """A held change from another machine to work/notes, with nothing edited here."""
        self.start(APPS, NOTES)
        a = self.machine(machine, policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        return a, engine

    def held_code_with_edit(self, machine):
        """The same, after an own text edit made while the change waits."""
        a, _engine = self.held_code(machine)
        self.edit_notes(a)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertFalse(self.script_here(a))
        self.assert_edit_installed(a)
        return a, engine


class MixedChangeTests(OwnEditCase):
    def test_code_merged_in_the_same_sync_waits_and_the_edit_stays(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        self.edit_notes(a)
        for _sync in range(3):  # The sync that merges it, then two more while it waits.
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)
        self.answer(a, engine, "work/notes", "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        for folder in FOLDERS:
            self.assertTrue(a.path(folder, "skills", "notes", "run.py").exists())
        self.assert_edit_installed(a)

    def test_declining_keeps_the_edit_and_leaves_the_code_out(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other(SCRIPT)
        self.edit_notes(a)
        engine, _report = a.sync()
        self.answer(a, engine, "work/notes", "decline")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)
        code, _out = self.cli(a, "override", "work/notes", "remove")
        self.assertEqual(code, 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertFalse(self.script_here(a))
        self.assert_edit_installed(a)

    def test_code_already_waiting_stays_waiting_after_an_own_text_edit(self):
        a, _engine = self.held_code_with_edit("a")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)
        self.answer(a, engine, "work/notes", "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertTrue(self.script_here(a))
        self.assert_edit_installed(a)

    def test_code_merged_by_the_push_retry_waits(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.edit_notes(a)
        from agent_kit_sync import gitops
        real_push = gitops.push
        calls = []

        def push(repo, branch="main", remote="origin"):
            if not calls:
                self.other(SCRIPT, "another machine pushes first")  # The push below is then rejected.
            calls.append(branch)
            return real_push(repo, branch, remote)
        with mock.patch("agent_kit_sync.gitops.push", side_effect=push):
            engine, _report = a.sync()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertFalse(self.script_here(a))
        self.assert_edit_installed(a)

    def test_code_merged_after_an_approved_outgoing_edit_waits(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=dict(CODE_ASKS, outgoing="ask"))
        a.sync()
        self.edit_notes(a)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        self.other(SCRIPT)
        self.answer(a, engine, "work/notes", "approve")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)

    def test_code_merged_into_a_held_module_waits_after_the_module_is_applied(self):
        self.start('apps = ["claude"]\n', NOTES, HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', NOTES, HOOK)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.other(SCRIPT)
        a.sync()  # Merged while the module waits.
        self.edit_notes(a)
        engine, _report = a.sync()
        self.assertIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.resolve(a, engine, "apply")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)

    def test_a_text_change_merged_with_an_own_section_edit_follows_other_changes(self):
        lines = {"modules/work/sections/plain.md": "Line one.\n\nLine two.\n\nLine three.\n"}
        self.start(APPS, PLAIN, extra=lines)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        self.other({"modules/work/sections/plain.md": "Line one.\n\nLine two.\n\nLine three, changed.\n"})
        path = a.path(".claude", "CLAUDE.md")
        a.write(path, path.read_text(encoding="utf-8").replace("Line one.", "Line one, edited."))
        for _sync in range(3):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/plain")])
            for app_file in (a.path(".claude", "CLAUDE.md"), a.path(".codex", "AGENTS.md")):
                text = app_file.read_text(encoding="utf-8")
                self.assertIn("Line one, edited.", text)
                self.assertNotIn("Line three, changed.", text)

    def test_declining_while_the_edit_waits_keeps_it(self):
        a, engine = self.held_code_with_edit("a")
        self.answer(a, engine, "work/notes", "decline")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)

    def test_undo_of_a_sync_that_carried_an_edit_and_applied_a_change_reverses_both(self):
        self.start(APPS, NOTES)
        a = self.machine("a")
        a.sync()
        self.other(SCRIPT)
        self.edit_notes(a)
        a.sync()
        self.assertTrue(self.script_here(a))
        code, _out = self.cli(a, "undo", "--yes")
        self.assertEqual(code, 0)
        a.sync()
        self.assertFalse(self.script_here(a))
        for folder in FOLDERS:
            self.assertIn("Take notes.", a.read(folder, "skills", "notes", "SKILL.md"))

    def test_undo_after_applying_reverses_only_the_other_machines_part(self):
        a, engine = self.held_code_with_edit("a")
        self.answer(a, engine, "work/notes", "apply")
        a.sync()
        self.assertTrue(self.script_here(a))
        code, _out = self.cli(a, "undo", "--yes")
        self.assertEqual(code, 0)
        a.sync()
        self.assertFalse(self.script_here(a))
        self.assert_edit_installed(a)


class EditWhileWaitingTests(OwnEditCase):
    def test_another_edit_to_a_file_the_other_machine_left_alone_is_carried(self):
        a, _engine = self.held_code_with_edit("a")
        self.edit_notes(a, EDITED.replace("Local notes.", "Local notes, again."))
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work/notes")])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a, "Local notes, again.")
        self.assertIn("Local notes, again.", (a.layout.config / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))

    def test_an_edit_to_a_file_the_other_machine_changed_is_held(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        changed = "---\nname: notes\ndescription: Notes, shared\n---\nTake notes.\n"
        self.other(dict(SCRIPT, **{"modules/work/skills/notes/SKILL.md": changed}))
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.edit_notes(a)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("edit", "work/notes"), ("incoming", "work/notes")])
        self.assertFalse(self.script_here(a))
        self.assertIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))

    def test_an_edit_to_a_section_whose_waiting_change_touched_other_lines_is_held(self):
        lines = {"modules/work/sections/plain.md": "Line one.\n\nLine two.\n\nLine three.\n"}
        self.start(APPS, PLAIN, extra=lines)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        self.other({"modules/work/sections/plain.md": "Line one.\n\nLine two.\n\nLine three, changed.\n"})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/plain")])
        path = a.path(".claude", "CLAUDE.md")
        a.write(path, path.read_text(encoding="utf-8").replace("Line one.", "Line one, edited."))
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("edit", "work/plain"), ("incoming", "work/plain")])
            text = a.read(".claude", "CLAUDE.md")
            self.assertIn("Line one, edited.", text)
            self.assertNotIn("Line three, changed.", text)
            self.assertNotIn("Line three, changed.", a.read(".codex", "AGENTS.md"))

    def test_an_edit_cannot_carry_a_waiting_change_hidden_from_its_app(self):
        source = "Line one.\n\n{{kit.only codex}}\nCodex line.\n{{kit.end}}\n\nLine three.\n"
        self.start(APPS, PLAIN, extra={"modules/work/sections/plain.md": source})
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        self.other({"modules/work/sections/plain.md": source.replace("Codex line.", "Codex line, changed.")})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/plain")])
        path = a.path(".claude", "CLAUDE.md")
        self.assertNotIn("Codex line", path.read_text(encoding="utf-8"))  # Claude Code's copy does not show it.
        a.write(path, path.read_text(encoding="utf-8").replace("Line one.", "Line one, edited."))
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("edit", "work/plain"), ("incoming", "work/plain")])
            self.assertNotIn("Codex line, changed.", a.read(".codex", "AGENTS.md"))

    def test_the_other_machine_taking_its_code_back_closes_the_question(self):
        a, _engine = self.held_code_with_edit("a")
        self.other(remove=["modules/work/skills/notes/run.py"])
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)

    def test_an_own_edit_after_a_decline_stays_and_the_decline_holds(self):
        a, engine = self.held_code("a")
        self.answer(a, engine, "work/notes", "decline")
        pinned = a.machine_data()["overrides"]["work/notes"]["commit"]
        self.edit_notes(a)
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)
        self.assertNotEqual(a.machine_data()["overrides"]["work/notes"]["commit"], pinned)
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assert_edit_installed(a)

    def test_an_own_hook_edit_is_tested_against_the_version_that_installs(self):
        guard_test = ("import os, sys\n"
                      "here = os.path.dirname(os.path.abspath(__file__))\n"
                      "sys.exit(0 if 'VERSION2' in open(os.path.join(here, 'guard.py')).read() else 1)\n")
        self.start(APPS, HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        self.other({"modules/work/hooks/test_guard.py": guard_test})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/guard")])
        copy = self.hook_copy(engine)
        a.write(copy, copy.read_text(encoding="utf-8") + "# checked here\n")
        for _sync in range(3):
            engine, _report = a.sync()
            # Carried back and installed here on top of the version this machine has. The config repo's
            # version with the edit fails the new test, so the commit step keeps it from leaving.
            self.assertEqual(self.held(engine), [("incoming", "work/guard")])
            self.assertEqual([(e["kind"], e["path"]) for e in engine.held.all() if not e.get("item_key")],
                             [("checkout-edit", "modules/work/hooks/guard.py")])
            self.assertIn("# checked here", self.hook_copy(engine).read_text(encoding="utf-8"))
            self.assertIn("guard", self.hooks(engine))


class PinMoveTests(OwnEditCase):
    def declined_then_edited(self, before_sync=None):
        a, engine = self.held_code("a")
        self.answer(a, engine, "work/notes", "decline")
        data = a.machine_data()
        data["overrides"]["other/thing"] = {"kind": "disable"}
        data["policy"]["approval"] = "agent"
        a.write_machine(data)
        self.edit_notes(a)
        if before_sync:
            before_sync(a)
        engine, _report = a.sync()
        return a, engine, data

    def test_moving_a_pin_keeps_every_other_setting(self):
        a, engine, before = self.declined_then_edited()
        after = a.machine_data()
        moved = after["overrides"]["work/notes"]["commit"]
        self.assertNotEqual(moved, before["overrides"]["work/notes"]["commit"])
        before["overrides"]["work/notes"]["commit"] = moved
        self.assertEqual(after, before)
        self.assertEqual([key for key in after], [key for key in before])
        self.assertEqual(self.held(engine), [])
        self.assert_edit_installed(a)

    def test_moving_a_pin_never_overwrites_a_change_made_meanwhile(self):
        from agent_kit_sync import engine as engine_module
        real_write = engine_module.atomic_write
        edits = []

        def write(path, data, **kwargs):
            if Path(path) == machine.layout.machine_file and not edits:
                # Another program saves the machine file between the read and the write.
                text = path.read_text(encoding="utf-8")
                path.write_text(text + '\n[overrides."late/item"]\nkind = "disable"\n', encoding="utf-8")
                edits.append(path)
            return real_write(path, data, **kwargs)

        machine = None

        def patch(a):
            nonlocal machine
            machine = a
            patcher = mock.patch.object(engine_module, "atomic_write", side_effect=write)
            patcher.start()
            self.addCleanup(patcher.stop)
        a, _engine, before = self.declined_then_edited(patch)
        mock.patch.stopall()
        after = a.machine_data()
        self.assertEqual(edits, [a.layout.machine_file])
        self.assertEqual(after["overrides"]["late/item"], {"kind": "disable"})
        self.assertNotEqual(after["overrides"]["work/notes"]["commit"], before["overrides"]["work/notes"]["commit"])

    def test_a_pin_changed_meanwhile_is_left_as_the_user_set_it(self):
        from agent_kit_sync import engine as engine_module
        real_write = engine_module.atomic_write
        state = {}

        def write(path, data, **kwargs):
            if Path(path) == state["machine"].layout.machine_file and "done" not in state:
                doc = state["machine"].machine_data()
                doc["overrides"]["work/notes"] = {"kind": "disable"}
                state["machine"].write_machine(doc)
                state["done"] = True
            return real_write(path, data, **kwargs)

        def patch(a):
            state["machine"] = a
            patcher = mock.patch.object(engine_module, "atomic_write", side_effect=write)
            patcher.start()
            self.addCleanup(patcher.stop)
        a, _engine, _before = self.declined_then_edited(patch)
        mock.patch.stopall()
        self.assertTrue(state.get("done"))
        self.assertEqual(a.machine_data()["overrides"]["work/notes"], {"kind": "disable"})


class OwnWorkTests(OwnEditCase):
    def test_an_own_code_edit_installs_without_asking(self):
        self.start(APPS, TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        a.write(a.path(".claude", "skills", "tooling", "run.py"), "print('edited here')\n")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            for folder in FOLDERS:
                self.assertEqual(a.read(folder, "skills", "tooling", "run.py"), "print('edited here')\n")

    def test_an_own_code_edit_with_another_machines_text_edit_installs(self):
        self.start(APPS, TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other({"modules/work/skills/tooling/SKILL.md": "---\nname: tooling\ndescription: Tool\n---\nRun the tool twice.\n"})
        a.write(a.path(".claude", "skills", "tooling", "run.py"), "print('edited here')\n")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        for folder in FOLDERS:
            self.assertEqual(a.read(folder, "skills", "tooling", "run.py"), "print('edited here')\n")
            self.assertIn("Run the tool twice.", a.read(folder, "skills", "tooling", "SKILL.md"))

    def test_a_text_edit_to_a_skill_with_an_executable_script_installs(self):
        self.start(APPS, TOOLING)
        git(self.seed, "update-index", "--chmod=+x", "modules/work/skills/tooling/run.py")
        git(self.seed, "commit", "-q", "-m", "make the script executable")
        git(self.seed, "push", "-q", "origin", "HEAD:main")
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        a.write(a.path(".claude", "skills", "tooling", "SKILL.md"), "---\nname: tooling\ndescription: Tool\n---\nRun the tool here.\n")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            for folder in FOLDERS:
                self.assertIn("Run the tool here.", a.read(folder, "skills", "tooling", "SKILL.md"))
        mode = git(a.layout.config, "ls-tree", "HEAD", "modules/work/skills/tooling/run.py")
        self.assertIn("100755", str(mode))

    def test_an_own_hook_edit_installs_and_stays_registered(self):
        self.start(APPS, HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        copy = self.hook_copy(engine)
        a.write(copy, copy.read_text(encoding="utf-8") + "# checked here\n")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertIn("guard", self.hooks(engine))
            self.assertIn("# checked here", self.hook_copy(engine).read_text(encoding="utf-8"))

    def test_an_own_file_deletion_installs_without_asking(self):
        self.start(APPS, TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        a.path(".claude", "skills", "tooling", "run.py").unlink()
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a, "tooling"))

    def test_an_own_hook_added_with_add_follows_the_new_items_row(self):
        self.start("", NOTES)
        a = self.machine("a", policy=dict(CODE_ASKS, new_items="ask-code"))
        a.sync()
        source = self.tmp / "guard.py"
        source.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        test = self.tmp / "test_guard.py"
        test.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        code, _out = self.cli(a, "add", str(source), "--module", "work", "--kind", "hook", "--events", "pre_tool_use", "--tests", str(test))
        self.assertEqual(code, 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("new-item", "work/guard")])

    def test_a_merge_conflict_keeps_the_other_machines_text(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.other({"modules/work/skills/notes/SKILL.md": EDITED.replace("Local notes.", "Other notes.")})
        self.edit_notes(a)
        engine, _report = a.sync()
        self.assertIn("merge-conflict", [entry["kind"] for entry in engine.held.all()])
        self.assertNotIn(("incoming", "work/notes"), self.held(engine))
        for folder in FOLDERS:
            self.assertIn("Other notes.", a.read(folder, "skills", "notes", "SKILL.md"))


class UnreadableVersionTests(OwnEditCase):
    def test_a_pin_that_cannot_be_read_keeps_the_module_as_installed(self):
        self.start(APPS, NOTES, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        data = a.machine_data()
        data.setdefault("overrides", {})["work/notes"] = {"kind": "pin", "commit": "0" * 40}
        a.write_machine(data)
        self.other({"modules/work/sections/plain.md": "Write plainly, please.\n"})
        engine, _report = a.sync()
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertNotIn("Write plainly, please.", a.read(".claude", "CLAUDE.md"))
        self.assertTrue(any(alert["key"] == "pin:work/notes" for alert in engine.alerts.open()))

    def test_a_held_change_whose_installed_version_cannot_be_read_keeps_the_module(self):
        a, _engine = self.held_code("a")
        path = a.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["items"]["work/notes"]["commit"] = "0" * 40
        path.write_text(json.dumps(data), encoding="utf-8")
        engine, _report = a.sync()
        entry = next(e for e in engine.held.all() if e.get("item_key") == "work/notes")
        self.assertIn("cannot be read", entry["summary"])
        self.assertIn("Take notes.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertFalse(self.script_here(a))


SKILL = "---\nname: notes\ndescription: Notes\n---\nTake notes.\n\nSecond paragraph.\n"
CODE_EDIT = "---\nname: notes\ndescription: Notes\nallowed-tools: Bash\n---\nTake notes.\n\nSecond paragraph.\n"
TOOL_EDIT = "---\nname: tooling\ndescription: Tool\nallowed-tools: Bash\n---\nRun the tool.\n"
ASK_OUT = dict(CODE_ASKS, outgoing="ask-code")


class ApproveTests(OwnEditCase):
    def held_outgoing(self):
        """An own code edit held before it leaves this machine."""
        self.start(APPS, NOTES, extra={"modules/work/skills/notes/SKILL.md": SKILL})
        a = self.machine("a", policy=ASK_OUT)
        a.sync()
        self.edit_notes(a, CODE_EDIT)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        return a, engine

    def approve(self, machine, engine):
        from agent_kit_sync.resolve import resolve
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            code = resolve(machine.layout, entry["id"], "approve")
        return code, out.getvalue()

    def remote_skill(self):
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        return (self.seed / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8")

    def test_approving_over_a_change_merged_since_is_refused(self):
        a, _engine = self.held_outgoing()
        self.other({"modules/work/skills/notes/SKILL.md": SKILL.replace("Second paragraph.", "Second paragraph, from B.")})
        engine, _report = a.sync()
        code, out = self.approve(a, engine)
        self.assertEqual(code, 1)
        self.assertIn("since this edit was held", out)
        self.assertNotIn("every machine", out)  # The newer change may be one not yet pushed from this checkout.
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        remote = self.remote_skill()
        self.assertIn("Second paragraph, from B.", remote)
        self.assertNotIn("allowed-tools", remote)
        self.assertIn("allowed-tools", a.read(".claude", "skills", "notes", "SKILL.md"))

    def forget_sources(self, machine):
        """Make the held entries look as an earlier version of the tool left them: no recorded sources."""
        held_file = machine.layout.state / "held.json"
        entries = json.loads(held_file.read_text(encoding="utf-8"))
        for entry in entries:
            entry.pop("before", None)
        held_file.write_text(json.dumps(entries), encoding="utf-8")

    def test_an_edit_held_by_an_earlier_version_is_not_approved(self):
        a, engine = self.held_outgoing()
        self.forget_sources(a)
        code, out = self.approve(a, engine)
        self.assertEqual(code, 1)
        self.assertIn("earlier version of agent-kit-sync", out)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        self.assertNotIn("allowed-tools", self.remote_skill())
        self.assertIn("allowed-tools", a.read(".claude", "skills", "notes", "SKILL.md"))

    def test_an_edit_held_by_an_earlier_version_can_still_be_discarded(self):
        from agent_kit_sync.resolve import resolve
        a, engine = self.held_outgoing()
        self.forget_sources(a)
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        with a.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(a.layout, entry["id"], "discard"), 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        for folder in FOLDERS:
            self.assertNotIn("allowed-tools", a.read(folder, "skills", "notes", "SKILL.md"))
        self.assertNotIn("allowed-tools", self.remote_skill())

    def test_approving_over_an_unchanged_source_pushes_the_edit(self):
        a, engine = self.held_outgoing()
        code, _out = self.approve(a, engine)
        self.assertEqual(code, 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("allowed-tools", self.remote_skill())

    def test_approving_an_edit_of_several_files_writes_each_one(self):
        self.start(APPS, TOOLING)
        a = self.machine("a", policy=ASK_OUT)
        a.sync()
        a.write(a.path(".claude", "skills", "tooling", "SKILL.md"), TOOL_EDIT)
        a.path(".claude", "skills", "tooling", "run.py").unlink()
        a.write(a.path(".claude", "skills", "tooling", "usage.md"), "Use it daily.\n")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/tooling")])
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        self.assertEqual(sorted(entry["sources"].values()), [f"skills/tooling/{name}" for name in ("SKILL.md", "run.py", "usage.md")])
        self.assertEqual(entry["deleted"], ["skills/tooling/run.py"])
        code, _out = self.approve(a, engine)
        self.assertEqual(code, 0)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        remote = self.seed / "modules/work/skills/tooling"
        self.assertIn("allowed-tools", (remote / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((remote / "run.py").exists())
        self.assertEqual((remote / "usage.md").read_text(encoding="utf-8"), "Use it daily.\n")
        for folder in FOLDERS:
            self.assertIn("allowed-tools", a.read(folder, "skills", "tooling", "SKILL.md"))
            self.assertFalse(a.path(folder, "skills", "tooling", "run.py").exists())
            self.assertEqual(a.read(folder, "skills", "tooling", "usage.md"), "Use it daily.\n")

    def test_a_time_limit_while_recording_an_approved_version_asks_for_no_repair(self):
        from agent_kit_sync import gitops
        a, engine = self.held_outgoing()
        with mock.patch("agent_kit_sync.gitops.commit_with_files", side_effect=gitops.GitUnanswered(["commit-tree"], -1, "timed out after 600 seconds")):
            code, out = self.approve(a, engine)
        self.assertEqual(code, 0)
        self.assertIn("Nothing needs repair: the next sync tries again", out)

    def test_a_held_file_whose_saved_copy_is_missing_is_not_approved(self):
        a, engine = self.held_outgoing()
        entry = next(e for e in engine.held.all() if e["kind"] == "outgoing")
        for saved in entry["files"].values():
            Path(saved).unlink()
        source = a.layout.config / "modules/work/skills/notes/SKILL.md"
        code, out = self.approve(a, engine)
        self.assertEqual(code, 1)
        self.assertIn("missing", out)
        self.assertIn("discard", out)
        self.assertTrue(source.exists())
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        self.assertIn("Take notes.", self.remote_skill())

    def test_a_source_that_differs_only_in_line_breaks_still_approves(self):
        a, engine = self.held_outgoing()
        source = a.layout.config / "modules/work/skills/notes/SKILL.md"
        data = source.read_bytes()
        unix = data.replace(b"\r\n", b"\n")
        source.write_bytes(unix if data != unix else unix.replace(b"\n", b"\r\n"))  # Only the line breaks change.
        code, _out = self.approve(a, engine)
        self.assertEqual(code, 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("allowed-tools", self.remote_skill())


@contextmanager
def show_that_stalls_while_carrying_back():
    """Git never answers `show` while edits are carried back, and answers everything else."""
    from agent_kit_sync import processes
    from agent_kit_sync.engine import Engine
    real_run, real_carry = processes.run, Engine.carry_back

    def run(cmd, *args, **kwargs):
        if cmd[0] == "git" and "show" in cmd:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return real_run(cmd, *args, **kwargs)

    def carry_back(engine, *args):
        with mock.patch.object(processes, "run", run):
            return real_carry(engine, *args)

    with mock.patch.object(Engine, "carry_back", carry_back):
        yield


class UnansweredCarryBackTests(OwnEditCase):
    """A Git read that gets no answer says nothing about an edit, so the edit waits, without a question."""

    def sync_with_no_answer(self):
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        self.installed = engine.index.items["work/notes"]["commit"]
        self.edit_notes(a)
        return a

    def carry_alerts(self, engine):
        return [alert["message"] for alert in engine.alerts.open() if alert["key"] == "carry:work/notes"]

    def test_the_edit_stays_as_it_is_and_the_next_sync_carries_it_back(self):
        a = self.sync_with_no_answer()
        copy = a.path(".claude", "skills", "notes", "SKILL.md")
        edited = copy.read_bytes()
        with show_that_stalls_while_carrying_back():
            engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(copy.read_bytes(), edited)
        message, = self.carry_alerts(engine)
        self.assertIn(f"left {copy} alone because Git could not check it: git show", message)
        self.assertIn("timed out after", message)
        self.assertTrue(message.endswith("The next sync tries again."), message)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.carry_alerts(engine), [])
        self.assert_edit_installed(a)
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertIn("Local notes.", (self.seed / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))

    def test_a_change_merged_in_that_run_is_not_written_over_afterwards(self):
        a = self.sync_with_no_answer()
        copy = a.path(".claude", "skills", "notes", "SKILL.md")
        edited = copy.read_bytes()
        self.other({"modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTheir notes.\n"})
        with show_that_stalls_while_carrying_back():
            engine, _report = a.sync()
        self.assertEqual(copy.read_bytes(), edited)
        # The merged version is not on record as installed, because none of it installed.
        self.assertEqual(engine.index.items["work/notes"]["commit"], self.installed)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("edit", "work/notes")])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertIn("Their notes.", (self.seed / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))


class OwnVersionFailureTests(OwnEditCase):
    def test_a_failure_to_record_the_own_version_is_reported_and_the_edit_still_leaves(self):
        from agent_kit_sync import gitops
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.edit_notes(a)
        with mock.patch("agent_kit_sync.gitops.commit_with_files", side_effect=gitops.GitError(["commit-tree"], 1, "simulated failure")):
            engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        alert = next(alert for alert in engine.alerts.open() if alert["key"] == "own-version:work/notes")
        self.assertIn("simulated failure", alert["message"])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertIn("Local notes.", (self.seed / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))
        self.assert_edit_installed(a)


    def test_a_time_limit_while_recording_the_own_version_asks_for_no_repair(self):
        from agent_kit_sync import gitops
        self.start(APPS, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.edit_notes(a)
        with mock.patch("agent_kit_sync.gitops.commit_with_files", side_effect=gitops.GitUnanswered(["commit-tree"], -1, "timed out after 600 seconds")):
            engine, report = a.sync()
        self.assertEqual(report.errors, [])
        alert = next(alert for alert in engine.alerts.open() if alert["key"] == "own-version:work/notes")
        self.assertIn("Nothing needs repair: the next sync tries again", alert["message"])
        self.assert_edit_installed(a)


class PinnedOwnVersionFailureTests(OwnEditCase):
    """An own edit to a pinned item, when the version with the edit or the pin to it cannot be recorded."""

    def declined_then_failed(self, target, effect):
        a, engine = self.held_code("a")
        self.answer(a, engine, "work/notes", "decline")
        self.edit_notes(a)
        with mock.patch(target, side_effect=effect):
            engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.assertIn("Local notes.", (self.seed / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))
        self.assert_edit_left_out(a)
        return a, engine

    def assert_edit_left_out(self, machine):
        for folder in FOLDERS:
            self.assertNotIn("Local notes.", machine.read(folder, "skills", "notes", "SKILL.md"))

    def own_alert(self, engine):
        return next((alert for alert in engine.alerts.open() if alert["key"] == "own-version:work/notes"), None)

    def test_a_pin_that_cannot_be_moved_is_reported_and_removing_it_keeps_the_edit(self):
        from agent_kit_sync.engine import PinNotMoved
        a, engine = self.declined_then_failed("agent_kit_sync.engine._move_pin", PinNotMoved("work/notes", "simulated failure"))
        alert = self.own_alert(engine)
        self.assertIn("simulated failure", alert["message"])
        self.assertIn("without the edit", alert["message"])
        self.assertIn("declining them keeps the edit", alert["message"])
        engine, _report = a.sync()
        self.assertIsNotNone(self.own_alert(engine))  # The stale pin is still there.
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertIsNone(self.own_alert(engine))
        self.assert_edit_installed(a)
        self.answer(a, engine, "work/notes", "decline")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assertFalse(self.script_here(a))
            self.assert_edit_installed(a)
            self.assertIsNone(self.own_alert(engine))

    def test_a_failure_to_record_a_pinned_items_version_is_reported_until_the_edit_installs(self):
        from agent_kit_sync import gitops
        a, engine = self.declined_then_failed("agent_kit_sync.gitops.commit_with_files", gitops.GitError(["commit-tree"], 1, "simulated failure"))
        alert = self.own_alert(engine)
        self.assertIn("simulated failure", alert["message"])
        self.assertIn("without the edit", alert["message"])
        self.assertIn("declining it leaves the edit out again", alert["message"])
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.assertIsNotNone(self.own_alert(engine))  # The change asked about holds the edit.
        self.answer(a, engine, "work/notes", "decline")
        engine, _report = a.sync()
        self.assert_edit_left_out(a)
        self.assertIsNotNone(self.own_alert(engine))
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.answer(a, engine, "work/notes", "apply")
        for _sync in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [])
            self.assert_edit_installed(a)
            self.assertTrue(self.script_here(a))
            self.assertIsNone(self.own_alert(engine))

    def test_moving_a_pin_gives_up_when_the_machine_file_keeps_changing(self):
        from agent_kit_sync import engine as engine_module
        from agent_kit_sync.fsutil import ChangedUnderneath
        a, engine = self.held_code("a")
        self.answer(a, engine, "work/notes", "decline")
        before = a.layout.machine_file.read_bytes()
        pinned = a.machine_data()["overrides"]["work/notes"]["commit"]
        with mock.patch.object(engine_module, "atomic_write", side_effect=ChangedUnderneath()) as write:
            with self.assertRaises(engine_module.PinNotMoved) as raised:
                engine_module._move_pin(a.layout, "work/notes", pinned, "f" * 40)
        self.assertEqual(write.call_count, 3)
        self.assertEqual(raised.exception.key, "work/notes")
        self.assertEqual(a.layout.machine_file.read_bytes(), before)

    def test_moving_a_pin_reports_a_machine_file_that_cannot_be_written(self):
        from agent_kit_sync import engine as engine_module
        a, engine = self.held_code("a")
        self.answer(a, engine, "work/notes", "decline")
        before = a.layout.machine_file.read_bytes()
        pinned = a.machine_data()["overrides"]["work/notes"]["commit"]
        with mock.patch.object(engine_module, "atomic_write", side_effect=PermissionError("simulated: file is read-only")):
            with self.assertRaises(engine_module.PinNotMoved) as raised:
                engine_module._move_pin(a.layout, "work/notes", pinned, "f" * 40)
        self.assertEqual(raised.exception.key, "work/notes")
        self.assertIn("PermissionError", str(raised.exception))
        self.assertEqual(a.layout.machine_file.read_bytes(), before)

    def test_the_alert_closes_when_the_item_is_deleted_from_the_config_repo(self):
        from agent_kit_sync import gitops
        a, engine = self.declined_then_failed("agent_kit_sync.gitops.commit_with_files", gitops.GitError(["commit-tree"], 1, "simulated failure"))
        self.assertIsNotNone(self.own_alert(engine))
        self.cli(a, "override", "work/notes", "remove")
        self.change(APPS)  # Another machine deletes work/notes; the seed was pulled by declined_then_failed.
        engine, _report = a.sync()
        self.assertNotIn("work/notes", engine.index.items)
        for folder in FOLDERS:
            self.assertFalse(a.path(folder, "skills", "notes", "SKILL.md").exists())
        engine, _report = a.sync()
        self.assertIsNone(self.own_alert(engine))


class PinnedApproveFailureTests(OwnEditCase):
    """Approving an own edit to a pinned item, when the version with the edit or the pin to it cannot be recorded."""

    approve = ApproveTests.approve
    remote_skill = ApproveTests.remote_skill

    def pinned_outgoing(self):
        self.start(APPS, NOTES, extra={"modules/work/skills/notes/SKILL.md": SKILL})
        a = self.machine("a", policy=ASK_OUT)
        a.sync()
        self.other(SCRIPT)
        engine, _report = a.sync()
        self.answer(a, engine, "work/notes", "decline")
        self.edit_notes(a, CODE_EDIT)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("outgoing", "work/notes")])
        return a, engine

    def approve_failing(self, target, effect):
        a, engine = self.pinned_outgoing()
        with mock.patch(target, side_effect=effect):
            code, out = self.approve(a, engine)
        self.assertEqual(code, 0)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertIn("allowed-tools", self.remote_skill())
        for folder in FOLDERS:
            self.assertNotIn("allowed-tools", a.read(folder, "skills", "notes", "SKILL.md"))
        return a, out

    def test_approving_when_the_pin_cannot_be_moved_warns_and_removing_it_keeps_the_edit(self):
        from agent_kit_sync.engine import PinNotMoved
        a, out = self.approve_failing("agent_kit_sync.engine._move_pin", PinNotMoved("work/notes", "simulated failure"))
        self.assertIn("simulated failure", out)
        self.assertIn("without the edit", out)
        self.assertIn("declining them keeps the edit", out)
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work/notes")])
        self.answer(a, engine, "work/notes", "decline")
        engine, _report = a.sync()
        self.assertFalse(self.script_here(a))
        for folder in FOLDERS:
            self.assertIn("allowed-tools", a.read(folder, "skills", "notes", "SKILL.md"))

    def test_approving_when_the_version_cannot_be_recorded_warns_how_to_get_the_edit_back(self):
        from agent_kit_sync import gitops
        a, out = self.approve_failing("agent_kit_sync.gitops.commit_with_files", gitops.GitError(["commit-tree"], 1, "simulated failure"))
        self.assertIn("simulated failure", out)
        self.assertIn("without the edit", out)
        self.assertIn("declining it leaves the edit out again", out)
        self.cli(a, "override", "work/notes", "remove")
        engine, _report = a.sync()
        self.answer(a, engine, "work/notes", "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertTrue(self.script_here(a))
        for folder in FOLDERS:
            self.assertIn("allowed-tools", a.read(folder, "skills", "notes", "SKILL.md"))
