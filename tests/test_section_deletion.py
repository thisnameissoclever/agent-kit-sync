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


class PartialSectionDeletionTests(TwoMachines):
    def remote_manifest(self):
        return git(self.remote, "show", "main:modules/writing/module.toml")

    def deletion_holds(self, engine, item_key="writing/plain"):
        return [e for e in engine.held.all() if e["kind"] == "deletion" and e.get("item_key") == item_key]

    def resolve(self, machine, entry, choice):
        from agent_kit_sync.resolve import resolve
        with machine.env():
            self.assertEqual(resolve(machine.layout, entry["id"], choice), 0)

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

    def test_cursor_rule_file_does_not_count_as_a_copy(self):
        self.standard_config()
        a = self.machine("a", apps=("claude", "cursor"))
        a.sync()
        rules = list(a.path(".cursor", "rules").glob("agent-kit-sync--writing--plain*.mdc"))
        self.assertTrue(rules)
        drop_block(a, a.path(".claude", "CLAUDE.md"))
        engine, report = a.sync()
        self.assertEqual(report.deletions, ["writing/plain"])
        self.assertEqual(self.deletion_holds(engine), [])

    def test_antigravity_rule_file_does_not_count_as_a_copy(self):
        self.standard_config()
        a = self.machine("a", apps=("claude", "antigravity"))
        a.sync()
        rules = list(a.path(".gemini").rglob("agent-kit-sync--writing--plain*.md"))
        self.assertTrue(rules)
        drop_block(a, a.path(".claude", "CLAUDE.md"))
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


if __name__ == "__main__":
    unittest.main()
