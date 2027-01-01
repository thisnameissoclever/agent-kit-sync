"""A config repo change to a module's `apps` or `requires` follows this machine's policy.

The fields a machine accepted are compared with the config repo's by planning the module with each on
the machine as it is now. What would install follows the rows for incoming changes; what would go
follows the rule for removals. A held change leaves the whole module as installed until it is applied
or declined; a declined change installs the module with the accepted fields.
"""

import io
import json
from contextlib import redirect_stdout
from unittest import mock

from support import TwoMachines, git

KIT = 'format = 2\n[[modules]]\nname = "work"\n'
TOOLING = '[[skills]]\nname = "tooling"\ndir = "skills/tooling"\n'
NOTES = '[[skills]]\nname = "notes"\ndir = "skills/notes"\n'
PLAIN = '[[sections]]\nname = "plain"\nfile = "sections/plain.md"\n'
HOOK = '[[hooks]]\nname = "guard"\nfile = "hooks/guard.py"\nevents = ["pre_tool_use"]\ntests = ["hooks/test_guard.py"]\n'
FILES = {
    "modules/work/skills/tooling/SKILL.md": "---\nname: tooling\ndescription: Tool\n---\nRun the tool.\n",
    "modules/work/skills/tooling/run.py": "print('run')\n",
    "modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTake notes.\n",
    "modules/work/sections/plain.md": "Write plainly.\n",
    "modules/work/hooks/guard.py": "import sys\nsys.exit(0)\n",
    "modules/work/hooks/test_guard.py": "import sys\nsys.exit(0)\n",
}
CODE_ASKS = {"new_items": "apply", "code_changes": "ask", "other_changes": "apply", "outgoing": "push"}
TEXT_ASKS = {"new_items": "apply", "code_changes": "apply", "other_changes": "ask", "outgoing": "push"}
ALL_APPLY = {"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push"}


def manifest(fields: str, *items: str) -> str:
    return fields + "".join(items)


class FieldsCase(TwoMachines):
    def start(self, fields: str, *items: str, extra=None):
        self.seed_files(dict(FILES, **(extra or {}), **{"kit.toml": KIT, "modules/work/module.toml": manifest(fields, *items)}))

    def change(self, fields: str, *items: str, extra=None, message="change the module's fields"):
        self.seed_files(dict(extra or {}, **{"modules/work/module.toml": manifest(fields, *items)}), message)

    def where(self, machine, name="run.py"):
        return sorted(p.relative_to(machine.home).as_posix() for p in machine.home.rglob(name) if ".agent-kit-sync" not in p.parts)

    def held(self, engine):
        return sorted((entry["kind"], entry["item_key"]) for entry in engine.held.all())

    def field_entry(self, engine):
        return next(entry for entry in engine.held.all() if entry.get("item_key") == "work")

    def resolve(self, machine, engine, choice):
        from agent_kit_sync.resolve import resolve
        with machine.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(machine.layout, self.field_entry(engine)["id"], choice), 0)

    def record(self, machine):
        return json.loads((machine.layout.state / "index.json").read_text(encoding="utf-8"))["modules"]["work"]

    def forget_records(self, machine):
        """Make the index look as an earlier version of the tool left it: no module records."""
        path = machine.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("modules", None)
        path.write_text(json.dumps(data), encoding="utf-8")

    def cli(self, machine, *args):
        from agent_kit_sync.cli import main
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            code = main(list(args))
        return code, out.getvalue()

    def hooks(self, engine):
        return [hook["name"] for hook in engine.index.hooks]

    def this_os(self, machine):
        from agent_kit_sync.model import load_machine
        return load_machine(machine.layout).os


class GainTests(FieldsCase):
    def test_t1_widening_apps_for_code_waits_and_apply_installs_it(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("now installs to Codex", self.field_entry(engine)["summary"])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
        self.resolve(a, engine, "apply")
        engine, report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.where(a), [".agents/skills/tooling/run.py", ".claude/skills/tooling/run.py"])
        self.assertEqual(self.record(a)["apps"], ["claude", "codex"])

    def test_t2_widening_apps_for_text_installs_when_text_applies(self):
        self.start('apps = ["claude"]\n', NOTES, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', NOTES, PLAIN)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertTrue(a.path(".agents", "skills", "notes", "SKILL.md").is_file())

    def test_t3_widening_apps_for_text_waits_when_text_asks(self):
        self.start('apps = ["claude"]\n', NOTES, PLAIN)
        a = self.machine("a", policy=TEXT_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', NOTES, PLAIN)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertFalse(a.path(".agents", "skills", "notes").exists())

    def test_t7_a_module_that_newly_applies_waits_for_code(self):
        self.start('requires = { os = ["no-such-os"] }\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertEqual(self.where(a), [])
        self.change("", TOOLING)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("now applies to this machine", self.field_entry(engine)["summary"])
        self.assertEqual(self.where(a), [])

    def test_t8a_the_skills_row_applies_a_widened_skill(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=dict(CODE_ASKS, skills="apply"))
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn(".agents/skills/tooling/run.py", self.where(a))

    def test_t8b_the_skills_row_ask_code_holds_a_widened_skill_with_a_script(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        a.write_machine(dict(a.machine_data(), policy=dict(ALL_APPLY, skills="ask-code")))
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("installing skills", self.field_entry(engine)["summary"])


class LossTests(FieldsCase):
    def narrow(self, policy):
        self.start("", HOOK)
        a = self.machine("a", policy=policy)
        engine, _report = a.sync()
        self.assertEqual(self.hooks(engine), ["guard"])
        self.change('requires = { os = ["no-such-os"] }\n', HOOK)
        return a, a.sync()

    def test_t4_narrowing_requires_keeps_a_hook_when_code_asks(self):
        a, (engine, report) = self.narrow(CODE_ASKS)
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("no longer applies to this machine", self.field_entry(engine)["summary"])
        self.assertEqual(self.hooks(engine), ["guard"])
        self.assertTrue((a.layout.installed_module("work") / "hooks" / "guard.py").is_file())

    def test_t5_narrowing_requires_keeps_a_hook_when_only_text_asks(self):
        _a, (engine, _report) = self.narrow(TEXT_ASKS)
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("removes its text too", self.field_entry(engine)["summary"])
        self.assertEqual(self.hooks(engine), ["guard"])

    def test_t6_narrowing_requires_removes_a_hook_when_both_rows_apply(self):
        _a, (engine, _report) = self.narrow(ALL_APPLY)
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.hooks(engine), [])


class MachineTests(FieldsCase):
    def test_t9a_a_machine_that_drops_an_app_removes_its_copies_without_asking(self):
        self.start("", TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertIn(".agents/skills/tooling/run.py", self.where(a))
        a.write_machine(dict(a.machine_data(), apps=["claude"]))
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_t9b_a_machine_that_gains_a_tag_installs_without_asking(self):
        self.start('requires = { tags = ["lab"] }\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertEqual(self.where(a), [])
        a.write_machine(dict(a.machine_data(), tags=["lab"]))
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn(".claude/skills/tooling/run.py", self.where(a))

    def test_t10_a_repo_gain_in_the_same_sync_as_a_machine_change_is_held(self):
        self.start('apps = ["claude", "cursor"]\n', TOOLING, PLAIN)
        a = self.machine("a", apps=("claude", "codex", "cursor"), policy=CODE_ASKS)
        a.sync()
        rules = sorted(p.name for p in a.path(".cursor", "rules").glob("*.mdc"))
        self.assertTrue(rules)
        self.change('apps = ["claude", "codex", "cursor"]\n', TOOLING, PLAIN)
        a.write_machine(dict(a.machine_data(), apps=["claude", "codex"]))
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
        # Leaving Cursor removes every rule file agent-kit-sync wrote there, the held module's included.
        self.assertIn("agent-kit-sync--work--plain.mdc", rules)
        self.assertEqual(sorted(p.name for p in a.path(".cursor", "rules").glob("*.mdc")), [])

    def test_t29_a_local_module_never_asks(self):
        self.seed_files({"kit.toml": 'format = 2\n'})
        a = self.machine("a", policy=CODE_ASKS)
        local = a.layout.local_modules / "mine"
        (local / "skills" / "tooling").mkdir(parents=True)
        (local / "skills" / "tooling" / "SKILL.md").write_text(FILES["modules/work/skills/tooling/SKILL.md"], encoding="utf-8")
        (local / "skills" / "tooling" / "run.py").write_text("print('run')\n", encoding="utf-8")
        (local / "module.toml").write_text('apps = ["claude"]\n' + TOOLING, encoding="utf-8")
        a.sync()
        (local / "module.toml").write_text('apps = ["claude", "codex"]\n' + TOOLING, encoding="utf-8")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn(".agents/skills/tooling/run.py", self.where(a))


class SeedingTests(FieldsCase):
    def test_t11a_the_first_sync_after_the_update_holds_nothing_when_nothing_changed(self):
        self.start('apps = ["claude"]\n', TOOLING, HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        before = self.where(a), self.hooks(engine)
        self.forget_records(a)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertEqual((self.where(a), self.hooks(engine)), before)

    def test_t11b_a_change_merged_in_the_first_sync_after_the_update_is_held(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.forget_records(a)
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_t12_a_change_merged_but_never_installed_by_the_earlier_version_is_held(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.forget_records(a)
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")  # A run that stopped after its merge.
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_t13_a_change_the_earlier_version_could_not_install_is_held(self):
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        broken = {"modules/work/sections/plain.md": "Write {{kit.nonsense}}.\n"}
        self.change('apps = ["claude", "codex"]\n', TOOLING, PLAIN, extra=broken)
        a.sync()
        self.forget_records(a)  # As the earlier version left it: the module kept as installed, with no record.
        self.change('apps = ["claude", "codex"]\n', TOOLING, PLAIN, extra={"modules/work/sections/plain.md": "Write plainly again.\n"})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])


class PinnedSeedTests(FieldsCase):
    def pinned_module_after_update(self, pull_by_hand):
        """Module work with every item pinned, after a change to its apps, on an index an earlier version wrote."""
        self.start('apps = ["claude", "codex"]\n', TOOLING)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        commit = git(a.layout.config, "rev-parse", "HEAD").strip()
        a.write_machine(dict(a.machine_data(), overrides={"work/tooling": {"kind": "pin", "commit": commit}}))
        a.sync()
        self.change('apps = ["claude"]\n', TOOLING)
        if pull_by_hand:
            git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")  # Merged, never installed.
        else:
            a.sync()  # Installed, as an earlier version would have: it took the fields at the head.
            self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
        self.forget_records(a)
        a.write_machine(dict(a.machine_data(), policy=CODE_ASKS))
        return a, a.sync()

    def test_t31_a_change_an_earlier_version_installed_in_an_all_pinned_module_is_not_held(self):
        a, (engine, _report) = self.pinned_module_after_update(pull_by_hand=False)
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.record(a)["apps"], ["claude"])

    def test_t32_known_miss_a_hand_pulled_change_in_an_all_pinned_module_applies_unasked(self):
        # With every item pinned, the seed falls back to the run's starting commit, which already holds a
        # change that was pulled by hand and never installed; that change then applies without asking.
        a, (engine, _report) = self.pinned_module_after_update(pull_by_hand=True)
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])


class LifecycleTests(FieldsCase):
    def test_git_bash_off_path_keeps_skill_installed_across_syncs(self):
        from agent_kit_sync import runtimes
        self.start('apps = ["claude"]\nrequires = { runtimes = ["bash"] }\n', TOOLING)
        a = self.machine("a", policy=ALL_APPLY)
        original_which = runtimes.shutil.which
        skill = a.path(".claude", "skills", "tooling", "SKILL.md")
        first_stat = None
        with mock.patch.object(runtimes, "os_name", return_value="windows"), \
                mock.patch.object(runtimes, "git_bash", return_value="C:/Git/bin/bash.exe"):
            for bash_on_path in (True, False, True):
                def which(name, *args, **kwargs):
                    if name == "bash":
                        return "C:/other/bash.exe" if bash_on_path else None
                    return original_which(name, *args, **kwargs)
                with mock.patch.object(runtimes.shutil, "which", side_effect=which):
                    _engine, report = a.sync()
                self.assertEqual(report.errors, [])
                self.assertTrue(skill.is_file())
                if first_stat is None:
                    first_stat = skill.stat().st_mtime_ns
                self.assertEqual(skill.stat().st_mtime_ns, first_stat)

    def widen_and_hold(self, policy=CODE_ASKS):
        self.start('apps = ["claude"]\n', TOOLING, NOTES)
        a = self.machine("a", policy=policy)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        return a, engine

    def test_t14_a_difference_only_a_missing_runtime_hides_is_judged_when_the_runtime_appears(self):
        self.start('apps = ["claude"]\nrequires = { runtimes = ["node"] }\n', TOOLING)
        missing = {"python": True, "node": False, "bash": False, "powershell": False}
        a = self.machine("a", policy=CODE_ASKS)
        with mock.patch("agent_kit_sync.plan.runtimes_available", return_value=missing):
            a.sync()
            self.change('apps = ["claude", "codex"]\nrequires = { runtimes = ["node"] }\n', TOOLING)
            engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.record(a)["apps"], ["claude"])
        with mock.patch("agent_kit_sync.plan.runtimes_available", return_value=dict(missing, node=True)):
            engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])

    def test_t15_a_change_to_a_disabled_module_is_judged_when_it_is_enabled(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        a.write_machine(dict(a.machine_data(), overrides={"work": {"kind": "disable"}}))
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.record(a)["apps"], ["claude"])
        data = a.machine_data()
        data.pop("overrides")
        a.write_machine(data)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])

    def test_t16a_decline_keeps_the_accepted_apps_while_text_keeps_flowing(self):
        a, engine = self.widen_and_hold()
        self.resolve(a, engine, "decline")
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES,
                    extra={"modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTake better notes.\n"})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
        self.assertIn("better notes", a.read(".claude", "skills", "notes", "SKILL.md"))
        code, out = self.cli(a, "status")
        self.assertIn("Module work: this machine declined", out)
        self.change(f'apps = ["claude", "codex"]\nrequires = {{ os = ["{self.this_os(a)}"] }}\n', TOOLING, NOTES)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])

    def test_t16b_override_remove_asks_again_after_a_decline(self):
        a, engine = self.widen_and_hold()
        self.resolve(a, engine, "decline")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.cli(a, "override", "work", "remove")[0], 0)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])

    def test_t17_apply_approves_the_change_as_held_not_a_later_one(self):
        a, engine = self.widen_and_hold()
        first = self.field_entry(engine)
        # A later change reaches the checkout before the next sync, as a pull made by hand would bring it.
        self.change(f'apps = ["claude", "codex"]\nrequires = {{ os = ["{self.this_os(a)}"] }}\n', TOOLING, NOTES)
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        self.resolve(a, engine, "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertNotEqual(self.field_entry(engine)["digest"], first["digest"])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_t18_the_record_waits_for_a_module_that_could_not_be_planned(self):
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=ALL_APPLY)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING, PLAIN, extra={"modules/work/sections/plain.md": "Write {{kit.nonsense}}.\n"})
        _engine, report = a.sync()
        self.assertTrue(report.errors)
        self.assertEqual(self.record(a)["apps"], ["claude"])

    def test_t19_a_hold_closes_when_its_module_leaves_the_config_repo(self):
        a, engine = self.widen_and_hold()
        self.seed_files({"kit.toml": 'format = 2\n'}, "remove module work")
        engine, _report = a.sync()
        self.assertNotIn(("incoming", "work"), self.held(engine))
        self.assertNotIn("work", json.loads((a.layout.state / "index.json").read_text(encoding="utf-8"))["modules"])

    def test_t24_a_hold_closes_when_the_repo_reverts_the_change(self):
        a, engine = self.widen_and_hold()
        self.change('apps = ["claude"]\n', TOOLING, NOTES, message="revert")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_t25_a_hold_closes_when_the_policy_flips_to_apply(self):
        a, engine = self.widen_and_hold()
        a.write_machine(dict(a.machine_data(), policy=ALL_APPLY))
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn(".agents/skills/tooling/run.py", self.where(a))

    def test_t28_other_changes_to_a_held_module_wait_until_it_is_resolved(self):
        a, engine = self.widen_and_hold()
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES,
                    extra={"modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTake better notes.\n"})
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertNotIn("better notes", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.resolve(a, engine, "apply")
        a.sync()
        self.assertIn("better notes", a.read(".claude", "skills", "notes", "SKILL.md"))


class OtherTests(FieldsCase):
    def test_t20_a_hook_is_tested_before_it_runs_again_where_its_module_applies_again(self):
        flag = '[[files]]\nname = "flag"\npath = "hooks/flag.txt"\n'
        test = ("import os, sys\n"
                "flag = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'flag.txt')).read().strip()\n"
                "sys.exit(0 if flag == 'ok' else 1)\n")
        self.start("", HOOK, flag, extra={"modules/work/hooks/test_guard.py": test, "modules/work/hooks/flag.txt": "ok\n"})
        a = self.machine("a", policy=ALL_APPLY)
        engine, _report = a.sync()
        self.assertEqual(self.hooks(engine), ["guard"])
        self.change('requires = { os = ["no-such-os"] }\n', HOOK, flag)
        a.sync()
        self.change('requires = { os = ["no-such-os"] }\n', HOOK, flag, extra={"modules/work/hooks/flag.txt": "bad\n"})
        a.sync()
        self.change("", HOOK, flag)
        engine, _report = a.sync()
        self.assertEqual(self.hooks(engine), [])
        self.assertIn("tests:work/guard", [alert["key"] for alert in engine.alerts.open()])

    def test_t21_a_module_without_apps_records_the_default(self):
        self.start("", TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.assertEqual(self.record(a)["apps"], "default")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])

    def test_t22_a_held_removal_of_a_whole_module_installs_where_that_module_did(self):
        for label, kit in (("removed", 'format = 2\n'), ("source", 'format = 2\n[[modules]]\nname = "work"\nsource = "elsewhere"\n')):
            with self.subTest(label):
                self.setUp()
                try:
                    self.start('apps = ["claude"]\n', TOOLING)
                    a = self.machine("a", policy=CODE_ASKS)
                    a.sync()
                    self.seed_files({"kit.toml": kit}, "remove module work")
                    engine, _report = a.sync()
                    self.assertEqual(self.held(engine), [("removal", "work/tooling")])
                    self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
                finally:
                    self.tearDown()

    def test_t23_item_fingerprints_ignore_module_apps_and_requires(self):
        from pathlib import Path
        from agent_kit_sync.engine import item_fingerprint
        from agent_kit_sync.model import Item, Module
        from agent_kit_sync.tree import Tree
        item = Item("work", "section", "plain", {"file": "plain.md"})
        root = Path(self.tmp)
        (root / "plain.md").write_text("Text.\n", encoding="utf-8")
        one = Module("work", root, False, apps=["claude"], items=[item])
        two = Module("work", root, False, apps=["claude", "codex"], requires={"os": ["linux"]}, items=[item])
        self.assertEqual(item_fingerprint(one, item, Tree(root)), item_fingerprint(two, item, Tree(root)))

    def test_t26_undo_of_a_run_that_added_a_hook_holds_its_removal(self):
        self.start("", PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        module = a.layout.config / "modules" / "work"
        (module / "hooks").mkdir(exist_ok=True)
        (module / "hooks" / "guard.py").write_text(FILES["modules/work/hooks/guard.py"], encoding="utf-8")
        (module / "hooks" / "test_guard.py").write_text(FILES["modules/work/hooks/test_guard.py"], encoding="utf-8")
        (module / "module.toml").write_text(PLAIN + HOOK, encoding="utf-8")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("guard", self.hooks(engine))
        self.assertEqual(self.cli(a, "undo", "--yes")[0], 0)
        engine, _report = a.sync()
        self.assertIn(("removal", "work/guard"), self.held(engine))

    def test_t27a_a_change_that_installs_nothing_new_here_applies(self):
        setting = '[[settings]]\nname = "theme"\napp = "claude"\nkey = "theme"\nvalue = "dark"\n'
        doc = '[[files]]\nname = "doc"\npath = "docs/doc.md"\n'
        self.start('apps = ["claude"]\n', setting, doc, extra={"modules/work/docs/doc.md": "Doc.\n"})
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', setting, doc)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])

    def test_t27b_a_change_that_registers_a_hook_for_another_app_waits(self):
        self.start('apps = ["claude"]\n', HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', HOOK)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual([hook["apps"] for hook in engine.index.hooks], [["claude"]])


class FailureTests(FieldsCase):
    def test_t30_a_failure_while_judging_fields_keeps_the_module_as_installed(self):
        self.start('apps = ["claude"]\n', TOOLING, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        before = self.record(a)
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES,
                    extra={"modules/work/skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTake better notes.\n"})
        with mock.patch("agent_kit_sync.engine.Engine._module_fields_verdict", side_effect=RuntimeError("judging failed")):
            engine, report = a.sync()
        self.assertIn("module-fields:work", [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])
        self.assertNotIn("better notes", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.assertEqual(self.record(a), before)
        engine, _report = a.sync()
        self.assertNotIn("module-fields:work", [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(self.held(engine), [("incoming", "work")])


def set_item_commit(machine, item_key, commit):
    """Make the index look as an earlier version left it: no module records, and `commit` recorded for one item."""
    path = machine.layout.state / "index.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["items"][item_key]["commit"] = commit
    data.pop("modules", None)
    path.write_text(json.dumps(data), encoding="utf-8")


class ReviewFixTests(FieldsCase):
    def test_r1_a_recorded_commit_where_the_module_does_not_load_never_decides_the_seed(self):
        self.start('apps = ["claude"]\n', TOOLING, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        readable = git(a.layout.config, "rev-parse", "HEAD").strip()
        self.seed_files({"modules/work/module.toml": 'apps = [\n'}, "break module.toml")
        broken = git(self.seed, "rev-parse", "HEAD").strip()
        self.change('apps = ["claude"]\n', TOOLING, NOTES, message="repair module.toml")
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        # The broken commit is newer than the readable one, so it would win the newest choice.
        set_item_commit(a, "work/tooling", broken)
        set_item_commit(a, "work/notes", readable)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertEqual(self.record(a)["apps"], ["claude"])

    def test_r2_a_removal_whose_installed_version_cannot_be_read_counts_as_code(self):
        self.start("", HOOK, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        engine, _report = a.sync()
        self.assertEqual(self.hooks(engine), ["guard"])
        path = a.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["items"]["work/guard"]["commit"] = "0" * 40
        path.write_text(json.dumps(data), encoding="utf-8")
        self.change("", NOTES, message="remove the hook")
        # Pulled by hand, so the sync judges the removal before it records any newer commit for the hook.
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [("removal", "work/guard")])
        self.assertIn("The version installed here cannot be read", engine.held.all()[0]["summary"])
        self.assertEqual(self.hooks(engine), ["guard"])
        self.assertTrue((a.layout.installed_module("work") / "hooks" / "guard.py").is_file())

    def test_r3_a_repo_that_goes_back_forgets_an_apply(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.resolve(a, engine, "apply")
        self.change('apps = ["claude"]\n', TOOLING, message="revert")
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")  # The revert arrives before the approval is used.
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.change('apps = ["claude", "codex"]\n', TOOLING, message="again")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertEqual(self.where(a), [".claude/skills/tooling/run.py"])

    def test_r3_a_repo_that_goes_back_forgets_a_decline(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        self.resolve(a, engine, "decline")
        self.change('apps = ["claude"]\n', TOOLING, message="revert")
        a.sync()
        self.assertNotIn("declined", self.record(a))
        self.change('apps = ["claude", "codex"]\n', TOOLING, message="again")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])

    def held_module_with_notes(self):
        self.start('apps = ["claude"]\n', TOOLING, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        return a

    def test_r4_a_local_text_edit_in_a_held_module_is_not_held_as_an_edit(self):
        a = self.held_module_with_notes()
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        edited = "---\nname: notes\ndescription: Notes\n---\nLocal edit.\n"
        a.write(a.path(".claude", "skills", "notes", "SKILL.md"), edited)
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assertEqual(self.held(engine), [("incoming", "work")])
        self.assertIn("Local edit.", (a.layout.config / "modules/work/skills/notes/SKILL.md").read_text(encoding="utf-8"))
        self.assertIn("Local edit.", a.read(".claude", "skills", "notes", "SKILL.md"))
        self.resolve(a, engine, "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("Local edit.", a.read(".agents", "skills", "notes", "SKILL.md"))

    def test_r4_a_local_section_edit_in_a_held_module_is_not_held_as_an_edit(self):
        self.start('apps = ["claude"]\n', TOOLING, PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING, PLAIN)
        a.sync()
        a.write(a.path(".claude", "CLAUDE.md"), a.read(".claude", "CLAUDE.md").replace("Write plainly.", "Write plainly and briefly."))
        for _ in range(2):
            engine, _report = a.sync()
            self.assertEqual(self.held(engine), [("incoming", "work")])
        self.resolve(a, engine, "apply")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("Write plainly and briefly.", a.read(".codex", "AGENTS.md"))

    def test_r4_a_local_edit_against_a_change_made_elsewhere_is_still_held(self):
        a = self.held_module_with_notes()
        b = self.machine("b", policy=CODE_ASKS)
        b.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING, NOTES)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        b.sync()
        b.write(b.path(".claude", "skills", "notes", "SKILL.md"), "---\nname: notes\ndescription: Notes\n---\nEdited on b.\n")
        b.sync()
        a.sync()  # Merges b's edit, which waits with the held module.
        a.write(a.path(".claude", "skills", "notes", "SKILL.md"), "---\nname: notes\ndescription: Notes\n---\nEdited on a.\n")
        engine, _report = a.sync()
        self.assertIn(("edit", "work/notes"), self.held(engine))

    def test_r5_status_and_decline_describe_the_declined_state(self):
        self.start('apps = ["claude"]\n', TOOLING)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\n', TOOLING)
        engine, _report = a.sync()
        path = a.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["modules"]["work"] = {}  # As if this machine had no earlier fields for the module.
        path.write_text(json.dumps(data), encoding="utf-8")
        from agent_kit_sync.resolve import resolve
        out = io.StringIO()
        with a.env(), redirect_stdout(out):
            self.assertEqual(resolve(a.layout, self.field_entry(engine)["id"], "decline"), 0)
        self.assertIn("stays exactly as installed", out.getvalue())
        self.assertIn("stays exactly as installed", self.cli(a, "status")[1])
        self.change('apps = ["claude", "codex", "cursor"]\n', TOOLING, message="replace the declined change")
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        status = self.cli(a, "status")[1]
        self.assertIn("the config repo has changed it since", status)
        self.assertNotIn("stays exactly as installed", status)


class SecondReviewFixTests(FieldsCase):
    def record_commit(self, machine, item_key, commit):
        path = machine.layout.state / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["items"][item_key]["commit"] = commit
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_g1_a_local_edit_while_a_narrowing_is_held_reaches_every_app_after_the_revert(self):
        self.start('apps = ["claude", "codex"]\n', NOTES, HOOK)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.change('apps = ["claude", "codex"]\nrequires = { os = ["no-such-os"] }\n', NOTES, HOOK)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("incoming", "work")])
        a.write(a.path(".claude", "skills", "notes", "SKILL.md"), "---\nname: notes\ndescription: Notes\n---\nLocal notes.\n")
        for _ in range(2):
            engine, report = a.sync()
            self.assertEqual(report.errors, [])
            self.assertEqual(self.held(engine), [("incoming", "work")])
        git(self.seed, "pull", "-q", "--ff-only", "origin", "main")  # The edit this machine pushed.
        self.change('apps = ["claude", "codex"]\n', NOTES, HOOK, message="revert")
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertIn("Local notes.", a.read(".agents", "skills", "notes", "SKILL.md"))
        self.assertIn("Local notes.", a.read(".claude", "skills", "notes", "SKILL.md"))

    def removal_from(self, item, recorded):
        """Install `item` beside a section, record `recorded` as its installed commit, then remove it by a hand pull."""
        self.start("", PLAIN)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        without_item = git(self.seed, "rev-parse", "HEAD").strip()
        self.change("", PLAIN, item, message="add the item")
        engine, _report = a.sync()
        key = "work/" + ("guard" if item == HOOK else "notes")
        self.record_commit(a, key, without_item if recorded == "without the item" else recorded)
        self.change("", PLAIN, message="remove the item")
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        return a, key

    def test_g3_a_text_item_whose_recorded_version_lacks_it_is_removed_as_before(self):
        a, key = self.removal_from(NOTES, "without the item")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.held(engine), [])
        self.assertFalse(a.path(".claude", "skills", "notes").exists())

    def test_g3_a_text_item_with_no_recorded_version_is_removed_as_before(self):
        a, key = self.removal_from(NOTES, None)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [])
        self.assertFalse(a.path(".claude", "skills", "notes").exists())

    def hook_removal_is_held(self, recorded):
        a, key = self.removal_from(HOOK, recorded)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("removal", "work/guard")])
        self.assertEqual(self.hooks(engine), ["guard"])

    def test_g3_a_hook_whose_recorded_version_lacks_it_is_held_and_stays(self):
        self.hook_removal_is_held("without the item")

    def test_g3_a_hook_with_no_recorded_version_is_held_and_stays(self):
        self.hook_removal_is_held(None)

    def test_g3_a_recorded_version_whose_module_does_not_load_counts_as_code(self):
        self.start("", PLAIN, NOTES)
        a = self.machine("a", policy=CODE_ASKS)
        a.sync()
        self.seed_files({"modules/work/module.toml": "[[skills]\n"}, "break module.toml")
        broken = git(self.seed, "rev-parse", "HEAD").strip()
        self.change("", PLAIN, message="remove notes")
        git(a.layout.config, "pull", "-q", "--ff-only", "origin", "main")
        self.record_commit(a, "work/notes", broken)
        engine, _report = a.sync()
        self.assertEqual(self.held(engine), [("removal", "work/notes")])
        self.assertTrue(a.path(".claude", "skills", "notes", "SKILL.md").is_file())
