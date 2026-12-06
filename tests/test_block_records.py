"""The record of what the tool wrote into a section block belongs to one instruction file.

One machine can see two folders for an app, such as a second CODEX_HOME, from one run to the next.
A file is compared only with what was written into that file, so a run in the other folder reads no
edit in it and commits nothing, while a real edit in either folder is still carried back.
"""

import json
import os
from pathlib import Path

from support import TwoMachines, git
from agent_kit_sync.fsutil import real, sha256
from test_module_fields import CODE_ASKS, PLAIN, TOOLING, FieldsCase
from test_section_deletion import drop_block

FILES = {
    "kit.toml": 'format = 1\n[[modules]]\nname = "writing"\n',
    ".gitattributes": "* text=auto eol=lf\n",
    "modules/writing/module.toml": '[[sections]]\nname = "plain"\nfile = "sections/plain.md"\n\n[[sections]]\nname = "brief"\nfile = "sections/brief.md"\n',
    "modules/writing/sections/plain.md": "Write plainly.\n",
    "modules/writing/sections/brief.md": "Keep it brief.\n",
}
PLAIN_KEY = "writing/plain"


class FolderCase(TwoMachines):
    """Machine a, with a second Codex folder that a sync sees when CODEX_HOME names it."""

    def setUp(self):
        super().setUp()
        self.seed_files(FILES)
        self.a = self.machine("a")
        self.other = self.a.home / "codex-other"
        self.other.mkdir()

    def sync_in(self, folder=None, machine=None):
        """One sync of machine a, seeing the second Codex folder when `folder` is given."""
        machine = machine or self.a
        with machine.env():
            if folder is not None:
                os.environ["CODEX_HOME"] = str(folder)
            from agent_kit_sync.engine import Engine
            engine = Engine(machine.layout)
            return engine, engine.run()

    def first(self) -> Path:
        return self.a.path(".codex", "AGENTS.md")

    def second(self) -> Path:
        return self.other / "AGENTS.md"

    def commits(self) -> int:
        return int(git(self.remote, "rev-list", "--count", "main"))

    def remote_text(self, name="plain") -> str:
        return git(self.remote, "show", f"main:modules/writing/sections/{name}.md")

    def another_machine_changes(self, files, message="another machine's change"):
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.seed_files(files, message)

    def edit(self, path: Path, old: str, new: str) -> None:
        self.a.write(path, path.read_text(encoding="utf-8").replace(old, new))

    def nothing_happened(self, report):
        self.assertEqual((report.edits, report.deletions, report.held, report.errors), ([], [], [], []))

    def both_folders(self):
        """Machine a synced in both folders, then another machine changes the plain section."""
        self.sync_in()
        self.sync_in(self.other)
        self.another_machine_changes({"modules/writing/sections/plain.md": "Write plainly, always.\n"})
        self.sync_in()  # The first folder receives it; the second still holds the older text.
        self.assertIn("Write plainly, always.", self.first().read_text(encoding="utf-8"))
        self.assertNotIn("always", self.second().read_text(encoding="utf-8"))


class FolderSwitchTests(FolderCase):
    def test_alternating_folders_commit_nothing_and_both_end_with_current_text(self):
        self.both_folders()
        commits = self.commits()
        for folder in (self.other, None, self.other, None, self.other):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
            self.assertEqual(self.commits(), commits)
        self.assertEqual(self.remote_text(), "Write plainly, always.\n")
        for path in (self.first(), self.second()):
            self.assertIn("Write plainly, always.", path.read_text(encoding="utf-8"))
            self.assertIn("Keep it brief.", path.read_text(encoding="utf-8"))

    def test_a_real_edit_in_the_second_folder_is_carried_back_once(self):
        self.both_folders()
        _engine, report = self.sync_in(self.other)
        self.nothing_happened(report)
        commits = self.commits()
        self.edit(self.second(), "Write plainly, always.", "Write plainly, always, and briefly.")
        _engine, report = self.sync_in(self.other)
        self.assertEqual((report.edits, report.held, report.errors), ([PLAIN_KEY], [], []))
        self.assertEqual(self.commits(), commits + 1)
        self.assertEqual(self.remote_text(), "Write plainly, always, and briefly.\n")
        for folder in (None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        self.assertEqual(self.commits(), commits + 1)
        for path in (self.first(), self.second()):
            self.assertIn("Write plainly, always, and briefly.", path.read_text(encoding="utf-8"))

    def test_an_edit_in_each_folder_is_carried_back(self):
        self.both_folders()
        self.sync_in(self.other)
        commits = self.commits()
        self.edit(self.first(), "Write plainly, always.", "Write plainly, always, and briefly.")
        _engine, report = self.sync_in()
        self.assertEqual((report.edits, report.held, report.errors), ([PLAIN_KEY], [], []))
        self.edit(self.second(), "Keep it brief.", "Keep it very brief.")
        _engine, report = self.sync_in(self.other)
        self.assertEqual((report.edits, report.held, report.errors), (["writing/brief"], [], []))
        self.assertEqual(self.commits(), commits + 2)
        self.assertEqual((self.remote_text(), self.remote_text("brief")), ("Write plainly, always, and briefly.\n", "Keep it very brief.\n"))
        for folder in (None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        self.assertEqual(self.commits(), commits + 2)
        for path in (self.first(), self.second()):
            text = path.read_text(encoding="utf-8")
            self.assertIn("Write plainly, always, and briefly.", text)
            self.assertIn("Keep it very brief.", text)

    def test_each_file_has_its_own_record_that_keeps_the_fields_earlier_versions_read(self):
        from agent_kit_sync.state import Index
        self.both_folders()
        engine, _report = self.sync_in(self.other)
        by_file = {(entry["app"], entry["path"], entry["key"]): key for key, entry in engine.index.blocks.items()}
        for path in (self.first(), self.second()):
            key = by_file[("codex", str(real(path)), PLAIN_KEY)]
            self.assertEqual(key, Index.block_key("codex", path, PLAIN_KEY))
            entry = engine.index.blocks[key]
            self.assertEqual(entry["content"], "Write plainly, always.\n")
            self.assertLessEqual({"app", "key", "item_key", "source_rel", "hash", "content", "local"}, set(entry))
        saved = json.loads((self.a.layout.state / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["blocks"].keys(), engine.index.blocks.keys())

    def test_a_section_the_second_folder_never_had_is_written_there_and_its_block_loss_is_held(self):
        self.sync_in()
        self.sync_in(self.other)
        self.another_machine_changes({
            "modules/writing/module.toml": FILES["modules/writing/module.toml"] + '\n[[sections]]\nname = "extra"\nfile = "sections/extra.md"\n',
            "modules/writing/sections/extra.md": "Keep extras short.\n",
        })
        self.sync_in()
        commits = self.commits()
        _engine, report = self.sync_in(self.other)
        self.nothing_happened(report)
        self.assertIn("Keep extras short.", self.second().read_text(encoding="utf-8"))
        self.assertEqual(self.commits(), commits)
        # A block the tool wrote into this file and another program removed is held, as before.
        drop_block(self.a, self.second(), "writing/extra")
        engine, report = self.sync_in(self.other)
        self.assertEqual(report.deletions, [])
        self.assertEqual([e["item_key"] for e in engine.held.all() if e["kind"] == "deletion"], ["writing/extra"])
        self.assertEqual(self.commits(), commits)


class HeldChangeTests(FolderCase):
    def test_a_change_held_with_the_key_of_an_earlier_version_still_resolves(self):
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Index
        self.sync_in()
        claude = self.a.path(".claude", "CLAUDE.md")
        self.edit(claude, "Write plainly.", "Write plainly, in Claude Code.")
        self.edit(self.first(), "Write plainly.", "Write plainly, in Codex.")  # Saved last, so it is the one carried back.
        engine, report = self.sync_in()
        self.assertEqual((report.edits, report.errors), ([PLAIN_KEY], []))
        entries = engine.held.all()
        held = next(e for e in entries if e["kind"] == "edit-conflict")
        record = held["copies"][0]
        self.assertEqual(record["key"], Index.block_key(record["app"], record["path"], PLAIN_KEY))
        record["key"] = f"{record['app']}|{PLAIN_KEY}"  # As an earlier version held it.
        self.a.layout.state.joinpath("held.json").write_text(json.dumps(entries), encoding="utf-8")
        with self.a.env():
            self.assertEqual(resolve(self.a.layout, held["id"], "use-this"), 0)
        self.assertIn("Write plainly, in Claude Code.", claude.read_text(encoding="utf-8"))


class MigrationTests(FolderCase):
    """An index an earlier version wrote has one record per app, with no path."""

    def old_format(self, survivor=None):
        """Rewrite the index as an earlier version left it: one record per app and section. When two files
        have a record, the one of the file at `survivor` is the one that was written last."""
        path = self.a.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["version"] = 1
        legacy = {}
        for entry in data["blocks"].values():
            key = f"{entry['app']}|{entry['key']}"
            if key not in legacy or (survivor is not None and entry["path"] == str(real(survivor))):
                legacy[key] = {k: v for k, v in entry.items() if k != "path"}
        data["blocks"] = legacy
        path.write_text(json.dumps(data), encoding="utf-8")

    def recorded(self, engine, path):
        return [e for e in engine.index.blocks.values() if e["path"] == str(real(path)) and e["key"] == PLAIN_KEY]

    def test_a_block_as_recorded_takes_the_record_and_a_later_edit_is_carried_back(self):
        self.sync_in()
        self.old_format()
        self.another_machine_changes({"modules/writing/sections/plain.md": "Write plainly, always.\n"})
        commits = self.commits()
        engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertIn("Write plainly, always.", self.first().read_text(encoding="utf-8"))
        self.assertEqual([e["content"] for e in self.recorded(engine, self.first())], ["Write plainly, always.\n"])
        self.assertTrue(all(e["consumed"] for e in engine.index.legacy_blocks.values()))
        self.edit(self.first(), "always.", "always, and briefly.")
        _engine, report = self.sync_in()
        self.assertEqual((report.edits, report.held, report.errors), ([PLAIN_KEY], [], []))
        self.assertEqual(self.commits(), commits + 1)

    def two_folders_with_one_record(self, survivor, runs):
        """The state of the incident: an index with one record per app, a first folder with the current text, and
        a second folder with the older text. `survivor` is the file whose record the old index kept."""
        self.both_folders()
        self.old_format(survivor)
        commits = self.commits()
        holds = 0
        for folder in runs:
            engine, report = self.sync_in(folder)
            self.assertEqual((report.edits, report.deletions, report.errors), ([], [], []), folder)
            holds += len(report.held)
        for folder in (self.other, None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        self.assertEqual(self.commits(), commits)
        for path in (self.first(), self.second()):
            self.assertIn("Write plainly, always.", path.read_text(encoding="utf-8"))
        return engine, holds

    def test_older_text_in_the_second_folder_is_saved_when_the_first_folder_ran_first(self):
        engine, holds = self.two_folders_with_one_record(self.first(), [None, self.other])
        self.assertEqual(holds, 1)
        held = engine.held.all()[0]
        self.assertEqual(engine.held.blob(held, held["copies"][0]["name"]), b"Write plainly.\n")

    def test_older_text_in_the_second_folder_is_saved_when_it_runs_before_the_record_is_adopted(self):
        engine, holds = self.two_folders_with_one_record(self.first(), [self.other, None])
        self.assertEqual(holds, 1)
        held = engine.held.all()[0]
        self.assertEqual(engine.held.blob(held, held["copies"][0]["name"]), b"Write plainly.\n")

    def test_the_record_of_the_second_folder_is_adopted_by_it_and_the_first_folder_needs_none(self):
        _engine, holds = self.two_folders_with_one_record(self.second(), [self.other, None])
        self.assertEqual(holds, 0)

    def test_the_first_folder_meets_the_record_of_the_second_folder_and_the_second_holds_its_text(self):
        # The second folder holds what the record says, so it is overwritten with nothing to save.
        _engine, holds = self.two_folders_with_one_record(self.second(), [None, self.other])
        self.assertEqual(holds, 0)

    def remove_brief_upstream(self):
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        (self.seed / "modules/writing/sections/brief.md").unlink()
        self.seed_files({"modules/writing/module.toml": '[[sections]]\nname = "plain"\nfile = "sections/plain.md"\n'}, "remove brief")
        git(self.a.layout.config, "pull", "-q", "--ff-only", "origin", "main")  # Another run fetched it already.

    def edited_second_folder(self, runs, survivor=None):
        """Both folders synced, the old index with one record, a hand edit of `brief` in the second folder."""
        self.sync_in()
        self.sync_in(self.other)
        self.old_format(survivor or self.first())
        self.edit(self.second(), "Keep it brief.", "Keep it my way.")
        commits = self.commits()
        holds = []
        for folder in runs:
            engine, report = self.sync_in(folder)
            self.assertEqual((report.edits, report.errors), ([], []), folder)
            holds += report.held
        self.assertEqual(self.commits(), commits)
        return engine, holds

    def saved_text(self, engine, held_id):
        held = engine.held.find(held_id)
        return held, engine.held.blob(held, held["copies"][0]["name"])

    def assert_hand_edit_saved(self, runs):
        engine, holds = self.edited_second_folder(runs)
        self.assertEqual(len(holds), 1)
        self.assertEqual(self.saved_text(engine, holds[0])[1], b"Keep it my way.\n")
        self.assertIn("Keep it brief.", self.second().read_text(encoding="utf-8"))
        self.assertNotIn("my way", self.second().read_text(encoding="utf-8"))

    def test_a_hand_edit_in_the_second_folder_is_saved_when_the_first_folder_runs_first(self):
        self.assert_hand_edit_saved([None, self.other])

    def test_a_hand_edit_in_the_second_folder_is_saved_when_it_runs_first(self):
        self.assert_hand_edit_saved([self.other, None])

    def test_discarding_the_saved_edit_keeps_the_config_text(self):
        from agent_kit_sync.resolve import resolve
        engine, holds = self.edited_second_folder([None, self.other])
        commits = self.commits()
        code, out = self.cli(None, "held", "resolve", holds[0], "discard")
        self.assertEqual(code, 0, out)
        self.assertIn("Dropped the saved text of writing/brief; the config repo's text stays.", out)
        self.assertNotIn("Kept the other edit", out)
        _engine, report = self.sync_in(self.other)
        self.nothing_happened(report)
        self.assertEqual((self.commits(), self.remote_text("brief")), (commits, "Keep it brief.\n"))
        self.assertIn("Keep it brief.", self.second().read_text(encoding="utf-8"))

    def test_using_the_saved_edit_carries_it_back(self):
        from agent_kit_sync.resolve import resolve
        _engine, holds = self.edited_second_folder([self.other, None])
        with self.a.env():
            self.assertEqual(resolve(self.a.layout, holds[0], "use-this"), 0)
        self.assertIn("my way", self.second().read_text(encoding="utf-8"))
        _engine, report = self.sync_in(self.other)
        self.assertEqual((report.edits, report.errors), (["writing/brief"], []))
        self.assertEqual(self.remote_text("brief"), "Keep it my way.\n")

    def test_the_old_record_stays_as_a_marker_that_is_saved_and_never_counted(self):
        from agent_kit_sync.state import Index
        engine, _holds = self.edited_second_folder([None, self.other])
        markers = Index(self.a.layout).legacy_blocks
        self.assertEqual(sorted(e["key"] for e in markers.values() if e["app"] == "codex"), ["agent-kit-sync/rules", "writing/brief", PLAIN_KEY])
        self.assertTrue(all(e["consumed"] and e["hash"] and "path" not in e for e in markers.values()))
        self.assertFalse([e for e in engine.index.blocks.values() if "consumed" in e])

    def test_restore_drops_the_markers_of_its_item(self):
        from agent_kit_sync.resolve import _deletion
        from agent_kit_sync.state import Index
        self.edited_second_folder([None, self.other])
        index = Index(self.a.layout)
        with self.a.env():
            _deletion(self.a.layout, None, index, {"item_key": "writing/brief"}, "restore")
        self.assertEqual(sorted({e["item_key"] for e in index.legacy_blocks.values()}), ["agent-kit-sync/rules", "writing/plain"])

    def test_a_section_removed_upstream_is_removed_from_a_folder_that_did_not_hold_the_record(self):
        self.sync_in()
        self.sync_in(self.other)
        self.old_format(self.first())
        self.edit(self.second(), "Keep it brief.", "Keep it my way.")
        self.remove_brief_upstream()
        commits = self.commits()
        engine, report = self.sync_in(self.other)
        self.assertEqual((report.edits, report.errors, len(report.held)), ([], [], 1))
        held, saved = self.saved_text(engine, report.held[0])
        self.assertEqual((saved, held["choices"]), (b"Keep it my way.\n", ["discard"]))
        self.assertNotIn("nor empty", held["summary"])
        code, out = self.cli(None, "held", "resolve", held["id"], "discard")
        self.assertEqual(code, 0, out)
        self.assertIn("Dropped the saved text of writing/brief; the block stays removed.", out)
        for folder in (None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        for path in (self.first(), self.second()):
            self.assertNotIn("brief", path.read_text(encoding="utf-8"))
            self.assertIn("Write plainly.", path.read_text(encoding="utf-8"))
        self.assertEqual(self.commits(), commits)

    def test_a_removed_section_in_a_folder_that_holds_the_recorded_text_is_removed_without_a_hold(self):
        self.sync_in()
        self.sync_in(self.other)
        self.old_format(self.first())
        self.remove_brief_upstream()
        for folder in (self.other, None, self.other):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        self.assertNotIn("brief", self.second().read_text(encoding="utf-8"))
        self.assertNotIn("brief", self.first().read_text(encoding="utf-8"))

    def discarded_in_the_first_folder_edited_in_the_second(self, runs):
        """An earlier version's held edit of the first folder, discarded by a session that sees only that folder, then a
        different hand edit in the second folder; `runs` are the next syncs, as folders."""
        held = self.held_by_policy()
        self.old_format(self.first())
        code, out = self.resolve(held["id"])
        self.assertEqual(code, 0, out)
        self.edit(self.second(), "Keep it brief.", "Keep it in my way.")
        holds, saved = [], []
        for folder in runs:
            engine, report = self.sync_in(folder)
            self.assertEqual((report.edits, report.errors), ([], []))
            holds.append(len(report.held))
            saved += [self.saved_text(engine, held_id)[1] for held_id in report.held]
        self.assertEqual(saved, [b"Keep it in my way.\n"])  # The hand edit of the second folder, not the discarded text.
        for folder in (self.other, None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        return holds

    def test_a_later_edit_saved_with_windows_line_breaks_stays_discarded(self):
        held = self.held_by_policy()
        self.crlf(self.first())
        path = self.first()
        path.write_bytes(path.read_bytes().replace(b"Keep it my way.", b"Keep it my way, twice."))
        self.old_format(self.first())
        code, out = self.resolve(held["id"])
        self.assertEqual(code, 1, out)  # The later edit is saved first, as designed.
        self.assertEqual(self.resolve(held["id"])[0], 0)
        _engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertIn("Keep it brief.", self.first().read_text(encoding="utf-8"))

    def test_a_hand_edit_in_the_second_folder_is_saved_after_a_discard_in_the_first_folder_ran_first(self):
        self.assertEqual(self.discarded_in_the_first_folder_edited_in_the_second([self.other, None]), [1, 0])
        self.assertIn("Keep it brief.", self.first().read_text(encoding="utf-8"))

    def test_a_hand_edit_in_the_second_folder_is_saved_after_a_discard_in_the_first_folder_ran_last(self):
        self.assertEqual(self.discarded_in_the_first_folder_edited_in_the_second([None, self.other]), [0, 1])
        self.assertNotIn("my way", self.second().read_text(encoding="utf-8"))

    def test_discarding_the_same_text_twice_remembers_it_once(self):
        from agent_kit_sync.resolve import _remember_discard
        from agent_kit_sync.state import Index

        class Saved:
            def blob(self, _entry, _name):
                return b"Keep it my way.\n"

        held = self.held_by_policy()
        self.old_format(self.first())
        self.assertEqual(self.resolve(held["id"])[0], 0)
        index = Index(self.a.layout)
        marker = next(e for e in index.legacy_blocks.values() if e["key"] == "writing/brief" and e["app"] == "codex")
        self.assertEqual(marker["discarded"], [sha256(b"Keep it my way.\n")])
        again = {"item_key": "writing/brief", "copies": [{"app": "codex", "key": "codex|writing/brief", "block": True, "name": "saved"}]}
        _remember_discard(Saved(), index, again)
        self.assertEqual(marker["discarded"], [sha256(b"Keep it my way.\n")])

    def cli(self, folder, *args):
        """Run a command of the tool for machine a, seeing the second Codex folder when `folder` is given."""
        import io
        from contextlib import redirect_stdout
        from agent_kit_sync.cli import main
        out = io.StringIO()
        with self.a.env(), redirect_stdout(out):
            if folder is not None:
                os.environ["CODEX_HOME"] = str(folder)
            code = main(list(args))
        return code, out.getvalue()

    def resolve(self, held_id, choice="discard"):
        return self.cli(None, "held", "resolve", held_id, choice)

    def held_by_policy(self, edit="Keep it my way."):
        """Both folders synced; the policy asks before an edit leaves; an edit of `brief` in the first folder is held."""
        self.sync_in()
        self.sync_in(self.other)
        data = self.a.machine_data()
        data["policy"]["outgoing"] = "ask"
        self.a.write_machine(data)
        self.edit(self.first(), "Keep it brief.", edit)
        engine, report = self.sync_in()
        self.assertEqual([e["kind"] for e in engine.held.all()], ["outgoing"])
        return engine.held.all()[0]

    def test_the_unrecorded_text_is_saved_before_it_is_written_over(self):
        from unittest import mock
        self.sync_in()
        self.old_format()
        self.edit(self.first(), "Write plainly.", "Write plainly, my way.")
        with mock.patch("agent_kit_sync.state.Held.add", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.sync_in()
        self.assertIn("my way", self.first().read_text(encoding="utf-8"))
        engine, report = self.sync_in()
        self.assertEqual(len(report.held), 1)
        self.assertEqual(self.saved_text(engine, report.held[0])[1], b"Write plainly, my way.\n")
        self.assertNotIn("my way", self.first().read_text(encoding="utf-8"))

    def test_a_discarded_edit_of_an_earlier_version_stays_discarded_in_every_folder(self):
        held = self.held_by_policy()
        self.old_format(self.second())
        code, out = self.resolve(held["id"])
        self.assertEqual(code, 0, out)
        for folder in (self.other, None, self.other, None):
            _engine, report = self.sync_in(folder)
            self.nothing_happened(report)
        self.assertIn("Keep it brief.", self.first().read_text(encoding="utf-8"))
        self.assertNotIn("my way", self.first().read_text(encoding="utf-8"))

    def test_a_different_edit_after_a_discard_is_still_saved(self):
        held = self.held_by_policy()
        self.old_format(self.second())
        self.assertEqual(self.resolve(held["id"])[0], 0)
        self.sync_in(self.other)
        self.edit(self.first(), "Keep it my way.", "Keep it another way.")
        engine, report = self.sync_in()
        self.assertEqual(self.saved_text(engine, report.held[0])[1], b"Keep it another way.\n")

    def test_the_discarded_text_is_dropped_with_the_marker_by_restore(self):
        from agent_kit_sync.resolve import _deletion
        from agent_kit_sync.state import Index
        held = self.held_by_policy()
        self.old_format(self.second())
        self.assertEqual(self.resolve(held["id"])[0], 0)
        index = Index(self.a.layout)
        marker = next(e for e in index.legacy_blocks.values() if e["key"] == "writing/brief" and e["app"] == "codex")
        self.assertEqual(marker["discarded"], [sha256(b"Keep it my way.\n")])
        with self.a.env():
            _deletion(self.a.layout, None, index, {"item_key": "writing/brief"}, "restore")
        self.assertFalse([e for e in index.legacy_blocks.values() if e["key"] == "writing/brief"])

    def test_an_edit_made_while_an_earlier_versions_change_was_held_is_saved_before_a_discard(self):
        held = self.held_by_policy()
        self.old_format(self.second())
        self.edit(self.first(), "Keep it my way.", "Keep it my way, again.")
        code, out = self.resolve(held["id"])
        self.assertEqual(code, 1, out)
        saved = next(e for e in json.loads((self.a.layout.state / "held.json").read_text(encoding="utf-8")) if e["id"] == held["id"])
        self.assertEqual(len(saved["copies"]), 2)
        self.assertEqual(self.resolve(held["id"])[0], 0)

    def test_uninstall_without_a_sync_leaves_a_hand_edited_block_when_the_record_is_an_earlier_versions(self):
        from agent_kit_sync.state import Held
        self.sync_in()
        self.old_format()
        self.edit(self.first(), "Keep it brief.", "Keep it my way.")
        code, out = self.cli(None, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 0, out)
        text = self.first().read_text(encoding="utf-8")
        self.assertIn("Keep it my way.", text)
        self.assertNotIn("Write plainly.", text)
        self.assertNotIn("agent-kit-sync begin writing/plain", text)
        self.assertEqual(Held(self.a.layout).all(), [])

    def test_uninstall_without_a_sync_removes_the_blocks_of_a_folder_that_never_adopted_the_record(self):
        self.sync_in()
        self.sync_in(self.other)
        self.old_format(self.first())
        self.sync_in()  # The first folder adopts the record, which stays as a marker.
        self.edit(self.second(), "Keep it brief.", "Keep it my way.")
        code, out = self.cli(self.other, "uninstall", "--yes", "--without-sync")
        self.assertEqual(code, 0, out)
        text = self.second().read_text(encoding="utf-8")
        self.assertIn("Keep it my way.", text)
        self.assertNotIn("Write plainly.", text)
        self.assertNotIn("agent-kit-sync begin writing/plain", text)
        self.assertNotIn("agent-kit-sync begin agent-kit-sync/rules", text)

    def crlf(self, path: Path) -> None:
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))

    def test_a_file_saved_with_windows_line_breaks_adopts_a_record_of_the_same_text(self):
        self.sync_in()
        self.old_format()
        self.crlf(self.first())
        commits = self.commits()
        engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertEqual(self.commits(), commits)
        self.assertEqual([e["content"] for e in self.recorded(engine, self.first())], ["Write plainly.\n"])

    def test_a_file_saved_with_windows_line_breaks_saves_a_differing_block_with_unix_ones(self):
        self.sync_in()
        self.old_format()
        self.edit(self.first(), "Write plainly.", "Write plainly, my way.")
        self.crlf(self.first())
        engine, report = self.sync_in()
        self.assertEqual((report.edits, report.errors, len(report.held)), ([], [], 1))
        self.assertEqual(self.saved_text(engine, report.held[0])[1], b"Write plainly, my way.\n")
        self.assertNotIn("my way", self.first().read_text(encoding="utf-8"))

    def test_a_block_that_is_the_current_text_but_not_the_record_is_no_edit(self):
        self.sync_in()
        self.old_format()
        self.another_machine_changes({"modules/writing/sections/plain.md": "Write plainly, always.\n"})
        git(self.a.layout.config, "pull", "-q", "--ff-only", "origin", "main")  # Another folder's run fetched it already.
        self.edit(self.first(), "Write plainly.", "Write plainly, always.")  # And left that text here.
        commits = self.commits()
        engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertEqual(self.commits(), commits)
        self.assertEqual([e["content"] for e in self.recorded(engine, self.first())], ["Write plainly, always.\n"])

    def test_a_block_that_is_neither_is_saved_not_carried_back_and_use_this_carries_it_later(self):
        from agent_kit_sync.resolve import resolve
        self.sync_in()
        self.old_format()
        commits = self.commits()
        self.edit(self.first(), "Write plainly.", "Write plainly, my way.")
        engine, report = self.sync_in()
        self.assertEqual((report.edits, report.errors, self.commits()), ([], [], commits))
        self.assertEqual(len(report.held), 1)
        self.assertIn("Write plainly.\n", self.first().read_text(encoding="utf-8"))
        self.assertNotIn("my way", self.first().read_text(encoding="utf-8"))
        held = engine.held.all()[0]
        self.assertEqual((held["kind"], held["choices"]), ("edit-conflict", ["discard", "use-this"]))
        self.assertEqual(engine.held.blob(held, held["copies"][0]["name"]), b"Write plainly, my way.\n")
        _engine, report = self.sync_in()
        self.assertEqual((report.edits, report.held), ([], []))  # Nothing reads the held text again.
        with self.a.env():
            self.assertEqual(resolve(self.a.layout, held["id"], "use-this"), 0)
        self.assertIn("my way", self.first().read_text(encoding="utf-8"))
        _engine, report = self.sync_in()
        self.assertEqual((report.edits, report.errors), ([PLAIN_KEY], []))
        self.assertEqual(self.remote_text(), "Write plainly, my way.\n")

    def test_a_block_missing_from_the_file_is_written_not_taken_for_a_deletion(self):
        self.sync_in()
        self.old_format()
        drop_block(self.a, self.first(), "writing/brief")
        commits = self.commits()
        _engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertEqual(self.commits(), commits)
        self.assertIn("Keep it brief.", self.first().read_text(encoding="utf-8"))

    def test_a_section_an_unmigrated_file_holds_stays_for_the_next_run(self):
        # The file's markers do not pair up, so the run cannot compare it; the record waits.
        self.sync_in()
        self.old_format()
        text = self.first().read_text(encoding="utf-8")
        self.a.write(self.first(), text + "<!-- agent-kit-sync begin writing/lost -->\n")
        engine, _report = self.sync_in()
        waiting = [e["key"] for e in engine.index.legacy_blocks.values() if e["app"] == "codex" and not e.get("consumed")]
        self.assertEqual(sorted(waiting), ["agent-kit-sync/rules", "writing/brief", PLAIN_KEY])
        self.a.write(self.first(), text)
        engine, report = self.sync_in()
        self.nothing_happened(report)
        self.assertTrue(all(e["consumed"] for e in engine.index.legacy_blocks.values()))


class OwnEditRecordTests(FieldsCase):
    def test_the_edit_a_run_carried_back_in_a_module_kept_as_installed_is_recorded_for_its_file(self):
        from agent_kit_sync.state import Index
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING, PLAIN)
        a.sync()  # The change waits, so the module stays as installed.
        path = a.path(".claude", "CLAUDE.md")
        a.write(path, a.read(".claude", "CLAUDE.md").replace("Write plainly.", "Write plainly and briefly."))
        engine, report = a.sync()
        self.assertEqual(report.edits, ["work/plain"])
        entry = engine.index.blocks[Index.block_key("claude", path, "work/plain")]
        self.assertEqual((entry["path"], entry["hash"]), (str(real(path)), sha256(entry["content"].encode("utf-8"))))
        self.assertIn("Write plainly and briefly.", entry["content"])
        for key, other in engine.index.blocks.items():
            self.assertEqual(key, Index.block_key(other["app"], other["path"], other["key"]))
        engine, report = a.sync()
        self.assertEqual(report.edits, [])
