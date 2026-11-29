"""A section's block missing from some of this machine's instruction files, but not all of them.

Every test here runs a sync through `support.Machine.sync`, which calls `Engine.run` directly,
and resolves held changes through `agent_kit_sync.resolve.resolve`, the handler behind
`agent-kit-sync held resolve`.
"""

import unittest

from support import TwoMachines, git

BEGIN = "<!-- agent-kit-sync begin {key} -->"
END = "<!-- agent-kit-sync end {key} -->"


def drop_block(machine, path, key="writing/plain"):
    """Rewrite an instruction file without one section's block, as another program might."""
    text = path.read_text(encoding="utf-8")
    begin, end = BEGIN.format(key=key), END.format(key=key)
    machine.write(path, text[:text.index(begin)] + text[text.index(end) + len(end):].lstrip("\n"))


class SectionMachines(TwoMachines):
    def remote_manifest(self):
        return git(self.remote, "show", "main:modules/writing/module.toml")

    def deletion_holds(self, engine, item_key="writing/plain"):
        return [e for e in engine.held.all() if e["kind"] == "deletion" and e.get("item_key") == item_key]

    def resolve(self, machine, entry, choice):
        from agent_kit_sync.resolve import resolve
        with machine.env():
            self.assertEqual(resolve(machine.layout, entry["id"], choice), 0)

    def rule_file(self, machine, app):
        found = list(machine.path(".cursor" if app == "cursor" else ".gemini").rglob("agent-kit-sync--writing--plain.md*"))
        self.assertEqual(len(found), 1, found)
        return found[0]


class PartialSectionDeletionTests(SectionMachines):

    def held_partial(self):
        """Machines a and b in sync, then a's CLAUDE.md loses the block and a syncs."""
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        return a, b, engine, report

    def test_block_missing_from_one_file_is_held_and_not_deleted(self):
        a, b, engine, report = self.held_partial()
        self.assertEqual(report.deletions, [])
        holds = self.deletion_holds(engine)
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0]["choices"], ["restore", "delete-everywhere", "disable-here"])
        self.assertIn("Claude Code", holds[0]["summary"])
        self.assertIn(str(a.path(".claude", "CLAUDE.md")), holds[0]["summary"])
        self.assertIn("Codex", holds[0]["summary"])
        self.assertIn("still", holds[0]["summary"])
        alert = next(x for x in engine.alerts.open() if x["key"] == "deletions")
        self.assertIn("writing/plain", alert["message"])
        self.assertIn("Claude Code", alert["message"])
        self.assertTrue((a.layout.config / "modules/writing/sections/plain.md").exists())
        self.assertIn('name = "plain"', (a.layout.config / "modules/writing/module.toml").read_text(encoding="utf-8"))
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("Write plainly.", a.read(".codex", "AGENTS.md"))
        self.assertNotIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        b.sync()
        self.assertIn("Write plainly.", b.read(".claude", "CLAUDE.md"))
        self.assertIn("Write plainly.", b.read(".codex", "AGENTS.md"))

    def test_second_sync_while_held_adds_no_hold_and_deletes_nothing(self):
        a, _b, engine, _report = self.held_partial()
        first = self.deletion_holds(engine)[0]["id"]
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual([e["id"] for e in self.deletion_holds(engine)], [first])
        self.assertEqual(len(engine.held.all()), 1)
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("Write plainly.", a.read(".codex", "AGENTS.md"))

    def test_restore_puts_the_block_back(self):
        a, b, engine, _report = self.held_partial()
        self.resolve(a, self.deletion_holds(engine)[0], "restore")
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        self.assertEqual(a.read(".codex", "AGENTS.md").count(BEGIN.format(key="writing/plain")), 1)
        self.assertEqual(a.read(".claude", "CLAUDE.md").count(BEGIN.format(key="writing/plain")), 1)
        self.assertEqual(engine.held.all(), [])
        self.assertNotIn("deletions", [x["key"] for x in engine.alerts.open()])
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.edits, report.installed), ([], [], [], []))
        self.assertIn('name = "plain"', self.remote_manifest())
        b.sync()
        self.assertIn("Write plainly.", b.read(".claude", "CLAUDE.md"))

    def test_delete_everywhere_deletes_the_section(self):
        a, b, engine, _report = self.held_partial()
        self.resolve(a, self.deletion_holds(engine)[0], "delete-everywhere")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertTrue(report.pushed)
        self.assertNotIn("Write plainly.", a.read(".codex", "AGENTS.md"))
        self.assertNotIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        self.assertNotIn('name = "plain"', self.remote_manifest())
        self.assertEqual(engine.held.all(), [])
        b.sync()
        self.assertNotIn("Write plainly.", b.read(".claude", "CLAUDE.md"))
        self.assertNotIn("Write plainly.", b.read(".codex", "AGENTS.md"))
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))

    def test_disable_here_removes_it_from_this_machine_only(self):
        a, b, engine, _report = self.held_partial()
        self.resolve(a, self.deletion_holds(engine)[0], "disable-here")
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertNotIn("Write plainly.", a.read(".codex", "AGENTS.md"))
        self.assertNotIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        self.assertEqual(a.machine_data()["overrides"]["writing/plain"], {"kind": "disable"})
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertEqual(engine.held.all(), [])
        self.assertIn('name = "plain"', self.remote_manifest())
        b.sync()
        self.assertIn("Write plainly.", b.read(".claude", "CLAUDE.md"))
        self.assertIn("Write plainly.", b.read(".codex", "AGENTS.md"))

    def test_block_missing_from_every_file_is_deleted_as_before(self):
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        drop_block(a, a.path(".codex", "AGENTS.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertNotIn('name = "plain"', self.remote_manifest())
        b.sync()
        self.assertNotIn("Write plainly.", b.read(".codex", "AGENTS.md"))

    def test_machine_with_one_app_deletes_as_before(self):
        self.standard_config()
        a = self.machine("a", apps=("claude",))
        a.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertNotIn('name = "plain"', self.remote_manifest())

    def test_app_the_module_does_not_list_does_not_count_as_a_copy(self):
        self.standard_config()
        manifest = self.seed / "modules/writing/module.toml"
        text = manifest.read_text(encoding="utf-8")
        self.seed_files({"modules/writing/module.toml": 'apps = ["claude"]\n' + text}, "Only Claude Code")
        a = self.machine("a")
        a.sync()
        self.assertNotIn("Write plainly.", a.read(".codex", "AGENTS.md") if a.path(".codex", "AGENTS.md").exists() else "")
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])

    def check_rule_file_still_has_the_section(self, app, label):
        self.standard_config()
        a = self.machine("a", apps=("claude", app))
        a.sync()
        self.rule_file(a, app)
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        holds = self.deletion_holds(engine)
        self.assertEqual(len(holds), 1)
        self.assertIn(f"the {label} copy", holds[0]["summary"])
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_cursor_rule_file_counts_as_a_copy_that_still_has_the_section(self):
        self.check_rule_file_still_has_the_section("cursor", "Cursor")

    def test_antigravity_rule_file_counts_as_a_copy_that_still_has_the_section(self):
        self.check_rule_file_still_has_the_section("antigravity", "Antigravity")

    def check_lost_rule_file_is_written_again(self, app):
        self.standard_config()
        a = self.machine("a", apps=("claude", app))
        a.sync()
        rule = self.rule_file(a, app)
        rule.unlink()
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
        self.assertTrue(rule.exists())
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_lost_cursor_rule_file_is_written_again(self):
        self.check_lost_rule_file_is_written_again("cursor")

    def test_lost_antigravity_rule_file_is_written_again(self):
        self.check_lost_rule_file_is_written_again("antigravity")

    def check_resolved_hold_stays_resolved(self, choice, apps):
        """A block hold resolved with `choice`, then two syncs: no new hold and the alert closed."""
        self.standard_config()
        a, b = self.machine("a", apps=apps), self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, _report = a.sync()
        self.resolve(a, self.deletion_holds(engine)[0], choice)
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
            self.assertNotIn("deletions", [x["key"] for x in engine.alerts.open()])
        self.assertNotIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        if "cursor" in apps:
            self.assertEqual(list(a.path(".cursor").rglob("agent-kit-sync--writing--plain*")), [])
        if "codex" in apps:
            self.assertNotIn("Write plainly.", a.read(".codex", "AGENTS.md"))
        b.sync()
        everywhere = choice == "delete-everywhere"
        self.assertEqual('name = "plain"' in self.remote_manifest(), not everywhere)
        self.assertEqual("Write plainly." in b.read(".claude", "CLAUDE.md"), not everywhere)

    def test_delete_everywhere_on_a_hold_kept_by_codex_stays_resolved(self):
        self.check_resolved_hold_stays_resolved("delete-everywhere", ("claude", "codex"))

    def test_disable_here_on_a_hold_kept_by_codex_stays_resolved(self):
        self.check_resolved_hold_stays_resolved("disable-here", ("claude", "codex"))

    def test_delete_everywhere_on_a_hold_kept_by_a_rule_file_stays_resolved(self):
        self.check_resolved_hold_stays_resolved("delete-everywhere", ("claude", "cursor"))

    def test_disable_here_on_a_hold_kept_by_a_rule_file_stays_resolved(self):
        self.check_resolved_hold_stays_resolved("disable-here", ("claude", "cursor"))

    def test_restore_writes_the_config_repo_version_over_an_edit_made_while_held(self):
        a, _b, engine, _report = self.held_partial()
        hold = self.deletion_holds(engine)[0]
        codex = a.path(".codex", "AGENTS.md")
        a.write(codex, codex.read_text(encoding="utf-8").replace("Write plainly.", "Write plainly and briefly."))
        a.sync()
        self.resolve(a, hold, "restore")
        engine, report = a.sync()
        self.assertEqual((report.errors, report.edits, report.held, report.deletions), ([], [], [], []))
        for parts in ((".codex", "AGENTS.md"), (".claude", "CLAUDE.md")):
            self.assertIn("Write plainly.", a.read(*parts))
            self.assertNotIn("briefly", a.read(*parts))
        self.assertNotIn("briefly", (a.layout.config / "modules/writing/sections/plain.md").read_text(encoding="utf-8"))
        _engine, report = a.sync()
        self.assertEqual((report.errors, report.edits, report.held, report.deletions), ([], [], [], []))
        self.assertIn('name = "plain"', self.remote_manifest())

    def unpaired_hold(self):
        """CLAUDE.md keeps the section but gains a stray marker; AGENTS.md loses the block."""
        self.standard_config()
        a = self.machine("a")
        a.sync()
        claude = a.path(".claude", "CLAUDE.md")
        a.write(claude, claude.read_text(encoding="utf-8") + "\n<!-- agent-kit-sync begin writing/stray -->\nhalf\n")
        drop_block(a, a.path(".codex", "AGENTS.md"))
        engine, report = a.sync()
        return a, engine, report

    def test_copy_in_a_file_with_unpaired_markers_counts_as_possibly_present(self):
        a, engine, report = self.unpaired_hold()
        self.assertEqual(report.deletions, [])
        holds = self.deletion_holds(engine)
        self.assertEqual(len(holds), 1)
        self.assertIn("Codex", holds[0]["summary"])
        self.assertIn("may still have it", holds[0]["summary"])
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))

    def check_unpaired_hold_stays_resolved(self, choice):
        a, engine, _report = self.unpaired_hold()
        self.resolve(a, self.deletion_holds(engine)[0], choice)
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held), ([], []))
            self.assertEqual(engine.held.all(), [])
            self.assertNotIn("deletions", [x["key"] for x in engine.alerts.open()])
        self.assertEqual("Write plainly." in a.read(".codex", "AGENTS.md"), choice == "restore")
        self.assertEqual('name = "plain"' in self.remote_manifest(), choice != "delete-everywhere")

    def test_restore_on_an_unpaired_markers_hold_stays_resolved(self):
        self.check_unpaired_hold_stays_resolved("restore")

    def test_delete_everywhere_on_an_unpaired_markers_hold_stays_resolved(self):
        self.check_unpaired_hold_stays_resolved("delete-everywhere")

    def test_disable_here_on_an_unpaired_markers_hold_stays_resolved(self):
        self.check_unpaired_hold_stays_resolved("disable-here")

    def test_block_and_rule_file_both_lost_is_deleted_as_before(self):
        self.standard_config()
        a = self.machine("a", apps=("claude", "cursor"))
        a.sync()
        self.rule_file(a, "cursor").unlink()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertNotIn('name = "plain"', self.remote_manifest())

    def test_lost_rule_file_on_a_cursor_only_machine_is_written_again_as_before(self):
        self.standard_config()
        a = self.machine("a", apps=("cursor",))
        a.sync()
        rule = self.rule_file(a, "cursor")
        rule.unlink()
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held), ([], []))
        self.assertTrue(rule.exists())
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_rule_file_not_written_yet_does_not_count_as_lost(self):
        # Cursor joins the machine in the same sync that finds both blocks gone: its rule file was never
        # written, so every copy this machine had is gone and the section is deleted as before.
        self.standard_config()
        a = self.machine("a")
        a.sync()
        a.path(".cursor").mkdir()
        a.write_machine(dict(a.machine_data(), apps=["claude", "codex", "cursor"]))
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        drop_block(a, a.path(".codex", "AGENTS.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])

    def test_block_deleted_from_one_file_during_a_run_is_held_at_the_next_sync(self):
        self.standard_config()
        a = self.machine("a")
        a.sync()
        from agent_kit_sync.engine import Engine
        with a.env():
            engine = Engine(a.layout)
            commit_local = engine.commit_local

            def commit_then_drop(message):
                commit_local(message)
                drop_block(a, a.path(".claude", "CLAUDE.md"))

            engine.commit_local = commit_then_drop
            engine.run()
        self.assertNotIn("Write plainly.", a.read(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(len(self.deletion_holds(engine)), 1)
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_codex_variant_still_counts_as_a_copy(self):
        self.standard_config()
        manifest = self.seed / "modules/writing/module.toml"
        text = manifest.read_text(encoding="utf-8").replace('file = "sections/plain.md"\n', 'file = "sections/plain.md"\nvariants = { codex = "sections/plain.codex.md" }\n', 1)
        self.seed_files({"modules/writing/module.toml": text, "modules/writing/sections/plain.codex.md": "Write plainly for Codex.\n"}, "Codex variant")
        a = self.machine("a")
        a.sync()
        self.assertIn("Write plainly for Codex.", a.read(".codex", "AGENTS.md"))
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(len(self.deletion_holds(engine)), 1)
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_outgoing_ask_holds_a_partial_deletion_as_a_deletion(self):
        self.standard_config()
        a = self.machine("a", policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "ask"})
        a.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(len(self.deletion_holds(engine)), 1)
        self.assertEqual([e for e in engine.held.all() if e["kind"] == "outgoing"], [])
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_outgoing_ask_still_holds_a_full_deletion_before_it_leaves(self):
        self.standard_config()
        a = self.machine("a", policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "ask"})
        a.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        drop_block(a, a.path(".codex", "AGENTS.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertEqual([e["item_key"] for e in engine.held.all() if e["kind"] == "outgoing"], ["writing/plain"])
        self.assertIn('name = "plain"', self.remote_manifest())

    def test_section_from_another_machine_that_one_file_loses_is_held(self):
        # The incident: a new section arrives from another machine, and before the next sync a
        # program writes this machine's CLAUDE.md back without the new block.
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        before = a.read(".claude", "CLAUDE.md")
        manifest = b.layout.config / "modules/writing/module.toml"
        b.write(manifest, manifest.read_text(encoding="utf-8") + '\n[[sections]]\nname = "brief"\nfile = "sections/brief.md"\n')
        b.write(b.layout.config / "modules/writing/sections/brief.md", "Keep it brief.\n")
        _engine, report = b.sync()
        self.assertTrue(report.pushed)
        a.sync()
        self.assertIn("Keep it brief.", a.read(".claude", "CLAUDE.md"))
        self.assertIn("Keep it brief.", a.read(".codex", "AGENTS.md"))
        a.write(a.path(".claude", "CLAUDE.md"), before)
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(len(self.deletion_holds(engine, "writing/brief")), 1)
        self.assertIn('name = "brief"', self.remote_manifest())
        b.sync()
        self.assertIn("Keep it brief.", b.read(".claude", "CLAUDE.md"))
        self.assertIn('name = "brief"', (b.layout.config / "modules/writing/module.toml").read_text(encoding="utf-8"))

    def test_many_blocks_lost_from_one_file_each_name_the_app(self):
        self.standard_config()
        manifest = self.seed / "modules/writing/module.toml"
        extra = {f"modules/writing/sections/extra{n}.md": f"Extra rule {n}.\n" for n in range(4)}
        text = manifest.read_text(encoding="utf-8") + "".join(f'\n[[sections]]\nname = "extra{n}"\nfile = "sections/extra{n}.md"\n' for n in range(4))
        self.seed_files(dict(extra, **{"modules/writing/module.toml": text}), "More sections")
        a = self.machine("a")
        a.sync()
        path = a.path(".claude", "CLAUDE.md")
        for n in range(4):
            drop_block(a, path, f"writing/extra{n}")
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        for n in range(4):
            holds = self.deletion_holds(engine, f"writing/extra{n}")
            self.assertEqual(len(holds), 1)
            self.assertIn("Claude Code", holds[0]["summary"])
        self.assertIn('name = "extra0"', self.remote_manifest())

    def test_block_of_a_builtin_section_is_never_offered_for_deletion_everywhere(self):
        self.standard_config()
        a = self.machine("a")
        a.sync()
        key = "agent-kit-sync/rules"
        self.assertIn(BEGIN.format(key=key), a.read(".claude", "CLAUDE.md"))
        drop_block(a, a.path(".claude", "CLAUDE.md"), key)
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(self.deletion_holds(engine, key), [])


class EditBeatsDeletionTests(SectionMachines):
    """One copy of a section deleted and another edited in the same run: the edit wins."""

    def edit_and_drop(self, deletion_newer):
        import os
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        claude, codex = a.path(".claude", "CLAUDE.md"), a.path(".codex", "AGENTS.md")
        a.write(codex, codex.read_text(encoding="utf-8").replace("Write plainly.", "Write plainly and briefly."))
        drop_block(a, claude)
        edited = codex.stat().st_mtime_ns
        shift = 5_000_000_000 if deletion_newer else -5_000_000_000
        os.utime(claude, ns=(edited, edited + shift))
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(report.edits, ["writing/plain"])
        self.assertEqual(report.deletions, [])
        self.assertEqual([e for e in engine.held.all() if e.get("item_key") == "writing/plain"], [])
        source = a.layout.config / "modules/writing/sections/plain.md"
        self.assertIn("briefly", source.read_text(encoding="utf-8"))
        self.assertIn('name = "plain"', (a.layout.config / "modules/writing/module.toml").read_text(encoding="utf-8"))
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("briefly", git(self.remote, "show", "main:modules/writing/sections/plain.md"))
        self.assertIn("Write plainly and briefly.", a.read(".claude", "CLAUDE.md"))
        _engine, report = a.sync()
        self.assertEqual((report.errors, report.deletions, report.held), ([], [], []))
        b.sync()
        self.assertIn("Write plainly and briefly.", b.read(".claude", "CLAUDE.md"))

    def test_edit_wins_over_a_newer_deletion(self):
        self.edit_and_drop(deletion_newer=True)

    def test_edit_wins_over_an_older_deletion(self):
        self.edit_and_drop(deletion_newer=False)

    def test_edit_wins_over_a_lost_rule_file(self):
        self.standard_config()
        a = self.machine("a", apps=("claude", "cursor"))
        a.sync()
        rule = self.rule_file(a, "cursor")
        rule.unlink()
        claude = a.path(".claude", "CLAUDE.md")
        a.write(claude, claude.read_text(encoding="utf-8").replace("Write plainly.", "Write plainly and briefly."))
        engine, report = a.sync()
        self.assertEqual((report.errors, report.edits, report.deletions), ([], ["writing/plain"], []))
        self.assertEqual(engine.held.all(), [])
        self.assertIn("Write plainly and briefly.", rule.read_text(encoding="utf-8"))


class RestoreTests(SectionMachines):
    """`restore` on a held deletion, when copies changed after the hold was made."""

    def assert_settled(self, machine, item="plain"):
        for _ in range(2):
            engine, report = machine.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
        self.assertIn(f'name = "{item}"', self.remote_manifest())

    def held_plain(self):
        self.standard_config()
        a = self.machine("a")
        a.sync()
        before = a.read(".claude", "CLAUDE.md")
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, _report = a.sync()
        return a, self.deletion_holds(engine)[0], before

    def assert_both_blocks_once(self, machine):
        for parts in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
            self.assertEqual(machine.read(*parts).count(BEGIN.format(key="writing/plain")), 1, parts)
            self.assertIn("Write plainly.", machine.read(*parts))

    def test_restore_after_the_other_block_is_lost_without_a_sync_writes_both_back(self):
        a, hold, _before = self.held_plain()
        drop_block(a, a.path(".codex", "AGENTS.md"))
        self.resolve(a, hold, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assert_both_blocks_once(a)
        self.assert_settled(a)

    def test_restore_after_the_other_block_is_lost_and_synced_writes_both_back(self):
        a, hold, _before = self.held_plain()
        drop_block(a, a.path(".codex", "AGENTS.md"))
        _engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.resolve(a, hold, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assert_both_blocks_once(a)
        self.assert_settled(a)

    def test_restore_after_the_block_was_put_back_by_hand(self):
        a, hold, before = self.held_plain()
        a.write(a.path(".claude", "CLAUDE.md"), before)
        self.resolve(a, hold, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assert_both_blocks_once(a)
        self.assert_settled(a)

    def test_restore_writes_the_config_repo_version_over_an_edit_to_the_kept_copy_and_settles(self):
        a, hold, _before = self.held_plain()
        codex = a.path(".codex", "AGENTS.md")
        a.write(codex, codex.read_text(encoding="utf-8").replace("Write plainly.", "Write plainly and briefly."))
        self.resolve(a, hold, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.errors, report.edits, report.deletions), ([], [], []))
        self.assert_both_blocks_once(a)
        self.assertNotIn("briefly", a.read(".codex", "AGENTS.md"))
        self.assert_settled(a)

    def test_restore_then_the_other_block_lost_before_the_next_sync_is_written_again(self):
        # Probe p1: nothing is recorded after restore, so the loss is not read as a deletion.
        a, hold, _before = self.held_plain()
        self.resolve(a, hold, "restore")
        drop_block(a, a.path(".codex", "AGENTS.md"))
        self.assert_settled(a)
        self.assert_both_blocks_once(a)

    def test_restore_sync_then_the_other_block_lost_is_held_again(self):
        a, hold, _before = self.held_plain()
        self.resolve(a, hold, "restore")
        a.sync()
        drop_block(a, a.path(".codex", "AGENTS.md"))
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual(report.deletions, [])
            self.assertEqual(len(self.deletion_holds(engine)), 1)
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("Write plainly.", a.read(".claude", "CLAUDE.md"))

    def four_held_by_count(self):
        """Four sections vanish from CLAUDE.md, more than the count guard allows, and each is restored."""
        names = ["plain", "s1", "s2", "s3"]
        manifest = 'description = "Writing rules"\n' + "".join(f'\n[[sections]]\nname = "{n}"\nfile = "sections/{n}.md"\n' for n in names)
        files = {"kit.toml": 'format = 1\n\n[[modules]]\nname = "writing"\n', ".gitattributes": "* text=auto eol=lf\n",
                 "modules/writing/module.toml": manifest}
        files.update({f"modules/writing/sections/{n}.md": f"Rule {n}.\n" for n in names})
        self.seed_files(files)
        a = self.machine("a")
        a.sync()
        for n in names:
            drop_block(a, a.path(".claude", "CLAUDE.md"), f"writing/{n}")
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        holds = [e for e in engine.held.all() if e["kind"] == "deletion"]
        self.assertEqual(sorted(e["item_key"] for e in holds), [f"writing/{n}" for n in sorted(names)])
        for entry in holds:
            self.resolve(a, entry, "restore")
        return a, names

    def assert_all_settled(self, machine, names):
        for _ in range(2):
            engine, report = machine.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
        manifest = self.remote_manifest()
        for n in names:
            self.assertIn(f'name = "{n}"', manifest)
            for parts in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
                self.assertEqual(machine.read(*parts).count(BEGIN.format(key=f"writing/{n}")), 1, (n, parts))

    def test_count_guard_restore_then_one_block_lost_is_written_again(self):
        # Probe p3.
        a, names = self.four_held_by_count()
        drop_block(a, a.path(".codex", "AGENTS.md"), "writing/plain")
        self.assert_all_settled(a, names)

    def test_count_guard_restore_then_more_than_three_blocks_lost_are_written_again(self):
        a, names = self.four_held_by_count()
        for n in names:
            drop_block(a, a.path(".codex", "AGENTS.md"), f"writing/{n}")
        self.assert_all_settled(a, names)

    def unpaired_restored_and_synced(self):
        """A hold on unpaired markers in CLAUDE.md, restore, then a sync that writes only AGENTS.md."""
        self.standard_config()
        a = self.machine("a")
        a.sync()
        claude = a.path(".claude", "CLAUDE.md")
        stray = "\n<!-- agent-kit-sync begin writing/stray -->\nhalf\n"
        a.write(claude, claude.read_text(encoding="utf-8") + stray)
        drop_block(a, a.path(".codex", "AGENTS.md"))
        engine, _report = a.sync()
        self.resolve(a, self.deletion_holds(engine)[0], "restore")
        _engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertIn("Write plainly.", a.read(".codex", "AGENTS.md"))
        return a, claude, stray

    def assert_held_not_deleted(self, machine):
        for _ in range(2):
            engine, report = machine.sync()
            self.assertEqual(report.deletions, [])
            self.assertEqual(len(self.deletion_holds(engine)), 1)
        self.assertIn('name = "plain"', self.remote_manifest())
        self.assertIn("Write plainly.", machine.read(".claude", "CLAUDE.md"))

    def test_restore_on_unpaired_markers_then_the_readable_file_loses_its_block_is_held(self):
        a, _claude, _stray = self.unpaired_restored_and_synced()
        drop_block(a, a.path(".codex", "AGENTS.md"))
        self.assert_held_not_deleted(a)

    def test_restore_on_unpaired_markers_repaired_then_the_other_file_loses_its_block_is_held(self):
        a, claude, stray = self.unpaired_restored_and_synced()
        a.write(claude, claude.read_text(encoding="utf-8").replace(stray, ""))
        drop_block(a, a.path(".codex", "AGENTS.md"))
        self.assert_held_not_deleted(a)

    def test_a_hold_with_only_the_fields_of_older_versions_restores(self):
        a, hold, _before = self.held_plain()
        self.assertEqual(set(hold), {"id", "key", "kind", "summary", "choices", "time", "files", "item_key"})
        self.resolve(a, hold, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assert_both_blocks_once(a)
        self.assert_settled(a)

    def test_restore_of_a_skill_whose_other_copy_was_lost_during_the_hold_installs_it_again(self):
        import shutil
        from pathlib import Path
        self.standard_config()
        a = self.machine("a")
        engine, _report = a.sync()
        others = [Path(e["path"]) for k, e in engine.index.copies.items() if e["item_key"] == "writing/review" and not k.startswith("claude|")]
        self.assertTrue(others)
        shutil.rmtree(a.path(".claude"))
        engine, _report = a.sync()
        hold = self.deletion_holds(engine, "writing/review")[0]
        for path in others:
            path.unlink()
        _engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        a.path(".claude").mkdir(exist_ok=True)
        for entry in engine.held.all():
            if "restore" in entry["choices"]:
                self.resolve(a, entry, "restore")
        _engine, report = a.sync()
        self.assertEqual((report.deletions, report.errors), ([], []))
        self.assertTrue(a.path(".claude", "skills", "review", "SKILL.md").is_file())
        self.assertTrue(all(path.is_file() for path in others))
        self.assert_settled(a, "review")


class DisabledItemTests(SectionMachines):
    def test_block_of_a_disabled_section_lost_later_is_not_a_deletion(self):
        # The markers in CLAUDE.md stop pairing up, the section is disabled here, so its record in
        # CLAUDE.md is left behind; the user then fixes the file and removes the block.
        from agent_kit_sync import toml
        self.standard_config()
        a = self.machine("a")
        a.sync()
        claude = a.path(".claude", "CLAUDE.md")
        stray = "\n<!-- agent-kit-sync begin writing/stray -->\nhalf\n"
        a.write(claude, claude.read_text(encoding="utf-8") + stray)
        a.sync()
        data = toml.load_file(a.layout.machine_file)
        data.setdefault("overrides", {})["writing/plain"] = {"kind": "disable"}
        a.write_machine(data)
        a.sync()
        a.write(claude, claude.read_text(encoding="utf-8").replace(stray, ""))
        drop_block(a, claude)
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertIn('name = "plain"', self.remote_manifest())
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held), ([], []))

    def test_missing_copies_of_items_disabled_here_are_not_deletions_and_return_when_enabled(self):
        # Probe p4: the Claude folder vanishes, every held deletion is resolved with disable-here, so
        # the next sync finds recorded copies whose files are gone for items disabled on this machine.
        import shutil
        from agent_kit_sync import toml
        self.standard_config()
        a = self.machine("a")
        a.sync()
        shutil.rmtree(a.path(".claude"))
        engine, _report = a.sync()
        holds = [e for e in engine.held.all() if e["kind"] == "deletion"]
        self.assertIn("writing/review", [e["item_key"] for e in holds])
        for entry in holds:
            self.resolve(a, entry, "disable-here")
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertIn('name = "review"', self.remote_manifest())
        data = toml.load_file(a.layout.machine_file)
        for entry in holds:
            data.get("overrides", {}).pop(entry["item_key"], None)
        a.write_machine(data)
        a.path(".claude").mkdir(exist_ok=True)
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertTrue(a.path(".claude", "skills", "review", "SKILL.md").is_file())
        self.assertIn('name = "review"', self.remote_manifest())


class BuiltinDeletionGuardTests(SectionMachines):
    def test_held_deletion_of_a_builtin_item_does_not_offer_delete_everywhere(self):
        import shutil
        from unittest import mock
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.resolve import resolve
        self.standard_config()
        a = self.machine("a")
        a.sync()
        shutil.rmtree(a.path(".claude"))
        engine, _report = a.sync()
        builtin = [e for e in engine.held.all() if e["kind"] == "deletion" and e["item_key"].startswith("agent-kit-sync/")]
        self.assertTrue(builtin)
        for entry in builtin:
            self.assertEqual(entry["choices"], ["restore", "disable-here"])
        others = [e for e in engine.held.all() if e["kind"] == "deletion" and not e["item_key"].startswith("agent-kit-sync/")]
        self.assertTrue(others)
        self.assertIn("delete-everywhere", others[0]["choices"])
        with a.env(), mock.patch.object(Engine, "_delete_item") as delete_item:
            self.assertEqual(resolve(a.layout, builtin[0]["id"], "delete-everywhere"), 2)
        delete_item.assert_not_called()

    def test_delete_everywhere_on_an_older_hold_of_a_builtin_item_is_refused(self):
        # A hold made by an earlier version, which still listed delete-everywhere for a builtin item.
        import io
        import shutil
        from contextlib import redirect_stdout
        from unittest import mock
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Held
        self.standard_config()
        a = self.machine("a")
        a.sync()
        shutil.rmtree(a.path(".claude"))
        engine, _report = a.sync()
        builtin = next(e for e in engine.held.all() if e["kind"] == "deletion" and e["item_key"].startswith("agent-kit-sync/"))
        held = Held(a.layout)
        older = held.add(builtin["key"], "deletion", builtin["summary"], ["restore", "delete-everywhere", "disable-here"], item_key=builtin["item_key"])
        self.assertEqual(older["id"], builtin["id"])
        out = io.StringIO()
        with a.env(), redirect_stdout(out), mock.patch.object(Engine, "_delete_item") as delete_item:
            self.assertEqual(resolve(a.layout, builtin["id"], "delete-everywhere"), 1)
        delete_item.assert_not_called()
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(builtin["item_key"], lines[0])
        self.assertIn("comes with agent-kit-sync", lines[0])
        self.assertIsNotNone(Held(a.layout).find(builtin["id"]))


class UpstreamDeletionDuringHoldTests(SectionMachines):
    """Another machine deletes an item everywhere while this machine holds its deletion."""

    def test_partial_hold_closes_when_another_machine_deletes_the_section(self):
        # Probe p6.
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, _report = a.sync()
        self.assertEqual(len(self.deletion_holds(engine)), 1)
        drop_block(b, b.path(".claude", "CLAUDE.md"))
        drop_block(b, b.path(".codex", "AGENTS.md"))
        _engine, report = b.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.errors), ([], []))
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertNotIn("deletions", [x["key"] for x in engine.alerts.open()])
        for parts in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
            self.assertNotIn("Write plainly.", a.read(*parts))
            self.assertNotIn(BEGIN.format(key="writing/plain"), a.read(*parts))
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
        self.assertEqual(engine.held.all(), [])
        self.assertNotIn('name = "plain"', self.remote_manifest())

    def test_count_guard_hold_closes_when_another_machine_deletes_the_section(self):
        # Probe p8: four sections vanish from a's CLAUDE.md, as at base, and b deletes one everywhere.
        names = ["plain", "s1", "s2", "s3"]
        manifest = 'description = "Writing rules"\n' + "".join(f'\n[[sections]]\nname = "{n}"\nfile = "sections/{n}.md"\n' for n in names)
        files = {"kit.toml": 'format = 1\n\n[[modules]]\nname = "writing"\n', ".gitattributes": "* text=auto eol=lf\n",
                 "modules/writing/module.toml": manifest}
        files.update({f"modules/writing/sections/{n}.md": f"Rule {n}.\n" for n in names})
        self.seed_files(files)
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        for n in names:
            drop_block(a, a.path(".claude", "CLAUDE.md"), f"writing/{n}")
        engine, _report = a.sync()
        self.assertEqual(len([e for e in engine.held.all() if e["kind"] == "deletion"]), 4)
        for path in (b.path(".claude", "CLAUDE.md"), b.path(".codex", "AGENTS.md")):
            drop_block(b, path, "writing/plain")
        _engine, report = b.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        engine, report = a.sync()
        self.assertEqual(report.deletions, [])
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertEqual(sorted(e["item_key"] for e in engine.held.all() if e["kind"] == "deletion"), ["writing/s1", "writing/s2", "writing/s3"])
        self.assertNotIn(BEGIN.format(key="writing/plain"), a.read(".codex", "AGENTS.md"))
        for entry in engine.held.all():
            if entry["kind"] == "deletion":
                self.resolve(a, entry, "restore")
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
        for parts in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
            self.assertNotIn(BEGIN.format(key="writing/plain"), a.read(*parts))
            for n in names[1:]:
                self.assertEqual(a.read(*parts).count(BEGIN.format(key=f"writing/{n}")), 1, (n, parts))
        self.assertNotIn('name = "plain"', self.remote_manifest())


    def test_partial_hold_with_an_ask_policy_becomes_a_removal_waiting_for_approval(self):
        # Probe p9: the deletion hold closes, and the upstream deletion is held as a removal.
        self.standard_config()
        a = self.machine("a", policy={"new_items": "apply", "code_changes": "apply", "other_changes": "ask"})
        b = self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, _report = a.sync()
        self.assertEqual(len(self.deletion_holds(engine)), 1)
        drop_block(b, b.path(".claude", "CLAUDE.md"))
        drop_block(b, b.path(".codex", "AGENTS.md"))
        _engine, report = b.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.errors), ([], []))
        self.assertEqual(self.deletion_holds(engine), [])
        self.assertEqual([e["kind"] for e in engine.held.all() if e.get("item_key") == "writing/plain"], ["removal"])
        self.assertIn("Write plainly.", a.read(".codex", "AGENTS.md"))

    def test_delete_everywhere_after_another_machine_deleted_the_section(self):
        self.standard_config()
        a, b = self.machine("a"), self.machine("b")
        a.sync()
        b.sync()
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, _report = a.sync()
        hold = self.deletion_holds(engine)[0]
        drop_block(b, b.path(".claude", "CLAUDE.md"))
        drop_block(b, b.path(".codex", "AGENTS.md"))
        _engine, report = b.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        pushed = git(self.remote, "rev-parse", "main").strip()
        self.resolve(a, hold, "delete-everywhere")
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual((report.deletions, report.held, report.errors), ([], [], []))
            self.assertEqual(engine.held.all(), [])
        self.assertNotIn("deletions", [x["key"] for x in engine.alerts.open()])
        log = git(self.remote, "log", "--format=%s", f"{pushed}..main")
        self.assertNotIn("plain", log)
        self.assertNotIn('name = "plain"', self.remote_manifest())
        self.assertNotIn("plain", git(self.remote, "ls-tree", "-r", "--name-only", "main", "modules/writing/sections"))
        for parts in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
            self.assertNotIn(BEGIN.format(key="writing/plain"), a.read(*parts))


class SkillRestoreTests(SectionMachines):
    def test_restore_keeps_an_edited_skill_copy_and_holds_it_as_a_collision(self):
        # Probe p5: restore replaces only a section's blocks; another item's edited copy is held.
        import shutil
        from pathlib import Path
        self.standard_config()
        a = self.machine("a")
        engine, _report = a.sync()
        edited = next(Path(e["path"]) for k, e in engine.index.copies.items()
                      if e["item_key"] == "writing/review" and not k.startswith("claude|") and Path(e["path"]).name == "SKILL.md")
        shutil.rmtree(a.path(".claude"))
        engine, _report = a.sync()
        self.assertEqual(len(self.deletion_holds(engine, "writing/review")), 1)
        a.write(edited, edited.read_text(encoding="utf-8") + "\nAn edit made while held.\n")
        a.path(".claude").mkdir(exist_ok=True)
        for entry in engine.held.all():
            if entry["kind"] == "deletion":
                self.resolve(a, entry, "restore")
        engine, report = a.sync()
        self.assertEqual((report.deletions, report.errors), ([], []))
        self.assertIn("An edit made while held.", edited.read_text(encoding="utf-8"))
        self.assertTrue(a.path(".claude", "skills", "review", "SKILL.md").is_file())
        self.assertIn(("collision", "writing/review"), [(e["kind"], e.get("item_key")) for e in engine.held.all()])
        self.assertIn('name = "review"', self.remote_manifest())


if __name__ == "__main__":
    unittest.main()
