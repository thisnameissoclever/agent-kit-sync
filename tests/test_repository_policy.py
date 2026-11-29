"""A policy table in the config repo's kit.toml decides rows for every machine that follows it."""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import TwoMachines, as_home, git
from agent_kit_sync import toml
from agent_kit_sync.engine import Report
from agent_kit_sync.model import ConfigError, describe_policy_change, load_inventory, load_machine
from agent_kit_sync.paths import Layout

ALL_APPLY = {"skills": "apply", "new_items": "apply", "code_changes": "apply", "other_changes": "apply", "tool_updates": "apply"}
ASK = {"new_items": "ask", "code_changes": "ask", "other_changes": "ask", "outgoing": "push", "tool_updates": "ask", "skills": "ask"}


def kit(policy=None, defaults=None) -> str:
    data = {"format": 2, "modules": [{"name": "work"}]}
    if policy is not None:
        data["policy"] = policy
    if defaults is not None:
        data["defaults"] = defaults
    return toml.dumps(data)


def sections(*names) -> str:
    return "".join(f'[[sections]]\nname = "{name}"\nfile = "sections/{name}.md"\n' for name in names)


class RepositoryPolicyModelTests(unittest.TestCase):
    """How load_machine and load_inventory read the repository rows."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.home = Path(self.folder.name)
        self.layout = Layout(self.home / "kit")
        (self.layout.config / "modules" / "work" / "sections").mkdir(parents=True)
        (self.layout.config / "modules" / "work" / "module.toml").write_text(sections("one"), encoding="utf-8")
        (self.layout.config / "modules" / "work" / "sections" / "one.md").write_text("One.\n", encoding="utf-8")

    def tearDown(self):
        self.folder.cleanup()

    def write(self, policy=None, machine_policy=None, defaults=None):
        (self.layout.config / "kit.toml").write_text(kit(policy, defaults), encoding="utf-8")
        data = {"name": "fixture", "apps": [], "python": sys.executable, "policy": dict(machine_policy or {})}
        self.layout.machine_file.write_text(toml.dumps(data), encoding="utf-8")

    def load(self):
        with as_home(self.home):
            return load_machine(self.layout)

    def test_repository_rows_override_explicit_machine_ask(self):
        self.write(ALL_APPLY, dict(ASK, outgoing="ask", approval="terminal"))
        machine = self.load()
        for key in ALL_APPLY:
            self.assertEqual(machine.policy[key], "apply", key)
            self.assertIn("config repo", machine.policy_sources[key])
            self.assertIn("ask", machine.policy_sources[key])  # Names the machine row it replaced.
        self.assertEqual(machine.policy["outgoing"], "ask")
        self.assertEqual(machine.policy["approval"], "terminal")
        self.assertIn("machine.toml", machine.policy_sources["outgoing"])

    def test_machine_opt_out_keeps_machine_rows(self):
        self.write(ALL_APPLY, dict(ASK, repository_policy="ignore"))
        machine = self.load()
        for key in ALL_APPLY:
            self.assertEqual(machine.policy[key], "ask", key)
        self.assertTrue(any("ignores" in line for line in machine.policy_notes))

    def test_repository_cannot_set_outgoing_approval_or_the_opt_out(self):
        for key, value in (("outgoing", "push"), ("approval", "terminal"), ("repository_policy", "ignore")):
            with self.subTest(key=key):
                self.write({key: value, "code_changes": "apply"}, dict(ASK, approval="agent"))
                with self.assertRaisesRegex(ConfigError, rf"kit\.toml.*policy\.{key}"):
                    load_inventory(self.layout.config)
                machine = self.load()
                self.assertEqual(machine.policy.get(key), {"outgoing": "push", "approval": "agent", "repository_policy": None}[key])
                self.assertEqual(machine.policy["code_changes"], "ask")  # The whole refused table is ignored.
                self.assertTrue(any(f"policy.{key}" in problem for problem in machine.policy_problems))

    def test_any_bad_repository_row_makes_the_machine_ignore_the_whole_table(self):
        self.write({"code_changes": "always", "new_item": "apply", "other_changes": "apply"}, ASK)
        with self.assertRaisesRegex(ConfigError, r"kit\.toml.*policy\.code_changes"):
            load_inventory(self.layout.config)
        machine = self.load()
        self.assertEqual(machine.policy["code_changes"], "ask")
        self.assertEqual(machine.policy["other_changes"], "ask")
        self.assertNotIn("new_item", machine.policy)
        self.assertIn("machine.toml", machine.policy_sources["other_changes"])
        problems = " ".join(machine.policy_problems)
        self.assertIn("policy.code_changes", problems)
        self.assertIn("policy.new_item", problems)
        self.assertIn("ignores the whole [policy] table", problems)

    def test_tool_updates_from_a_refused_table_is_not_used(self):
        from agent_kit_sync import cli
        self.write({"tool_updates": "apply", "outgoing": "push"}, ASK)
        self.assertEqual(self.load().policy["tool_updates"], "ask")
        engine = mock.Mock()
        engine.run.return_value = Report()
        engine.machine = self.load()
        with as_home(self.home), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")) as update, \
                mock.patch("agent_kit_sync.engine.Engine", return_value=engine), mock.patch("agent_kit_sync.register.register", return_value={}), \
                mock.patch("agent_kit_sync.codex_trust.settle"), mock.patch("agent_kit_sync.notify.notify"):
            cli._one_run(SimpleNamespace(offline=True, quiet_wait=False, background=True), self.layout)
        self.assertEqual(update.call_args[0][1], "ask")

    def test_invalid_opt_out_value_names_the_file_and_key(self):
        self.write(ALL_APPLY, dict(ASK, repository_policy="maybe"))
        with self.assertRaisesRegex(ConfigError, r"machine\.toml.*repository_policy"):
            self.load()

    def test_unknown_machine_policy_key_is_accepted_and_named(self):
        self.write(ALL_APPLY, dict(ASK, repository_polcy="ignore"))
        machine = self.load()
        self.assertEqual(machine.policy["code_changes"], "apply")
        self.assertTrue(any("repository_polcy" in problem for problem in machine.policy_problems))

    def test_policy_skills_row_beats_defaults_skills(self):
        self.write({"skills": "apply"}, dict(ASK), defaults={"skills": "ask"})
        self.assertEqual(self.load().policy["skills"], "apply")

    def test_without_a_repository_table_machine_rows_and_defaults_skills_behave_as_before(self):
        self.write(None, {"code_changes": "ask"}, defaults={"skills": "apply"})
        machine = self.load()
        self.assertEqual(machine.policy["skills"], "apply")
        self.assertIn("defaults.skills", machine.policy_sources["skills"])
        self.assertEqual(machine.policy["other_changes"], "apply")
        self.assertEqual(machine.policy_sources["other_changes"], "default")

    def test_policy_change_description_says_what_it_does(self):
        text = describe_policy_change({}, {"code_changes": "apply", "tool_updates": "pin"})
        self.assertIn("every machine that follows the repository policy", text)
        self.assertIn("apply code changes, such as hooks and scripts, without asking", text)
        self.assertIn("never update agent-kit-sync", text)
        self.assertIn("each machine's own new_items row applies again", describe_policy_change({"new_items": "apply"}, {}))

    def test_tool_update_uses_the_repository_row(self):
        from agent_kit_sync import cli
        for machine_row, repository, expected in (("ask", ALL_APPLY, "apply"), ("pin", ALL_APPLY, "apply"), ("ask", {"tool_updates": "pin"}, "pin")):
            with self.subTest(machine_row=machine_row, repository=repository):
                self.write(repository, dict(ASK, tool_updates=machine_row))
                engine = mock.Mock()
                engine.run.return_value = Report()
                engine.machine = self.load()
                with as_home(self.home), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")) as update, \
                        mock.patch("agent_kit_sync.engine.Engine", return_value=engine), mock.patch("agent_kit_sync.register.register", return_value={}), \
                        mock.patch("agent_kit_sync.codex_trust.settle"), mock.patch("agent_kit_sync.notify.notify"):
                    cli._one_run(SimpleNamespace(offline=True, quiet_wait=False, background=True), self.layout)
                self.assertEqual(update.call_args[0][1], expected)


class RepositoryPolicySyncTests(TwoMachines):
    """What a sync does when the repository rows change."""

    def seed_work(self, names, policy=None, message="seed"):
        files = {"kit.toml": kit(policy), "modules/work/module.toml": sections(*names)}
        files.update({f"modules/work/sections/{name}.md": f"Rule {name}.\n" for name in names})
        self.seed_files(files, message)

    def incoming(self, engine):
        return [h for h in engine.held.all() if h["kind"] in ("new-item", "incoming", "removal")]

    def test_held_items_install_on_flip(self):
        self.seed_work(["one"])
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        a.sync()
        a.write_machine(dict(a.machine_data(), policy=ASK))
        self.seed_files({"modules/work/sections/one.md": "Rule one, changed.\n", "modules/work/module.toml": sections("one", "two"), "modules/work/sections/two.md": "Rule two.\n"}, "change and add")
        engine, _report = a.sync()
        self.assertEqual(sorted(h["kind"] for h in self.incoming(engine)), ["incoming", "new-item"])
        self.assertNotIn("Rule two.", a.read(".claude", "CLAUDE.md"))
        self.seed_files({"kit.toml": kit(ALL_APPLY)}, "repository policy")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.incoming(engine), [])
        self.assertEqual(report.held, [])
        self.assertFalse([alert for alert in engine.alerts.open() if alert["key"].startswith("incoming:")])
        text = a.read(".claude", "CLAUDE.md")
        self.assertIn("Rule one, changed.", text)
        self.assertIn("Rule two.", text)

    def test_held_removal_clears_on_flip(self):
        self.seed_work(["one", "two"])
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        a.sync()
        self.seed_files({"modules/work/module.toml": sections("one")}, "remove two")
        engine, _report = a.sync()
        self.assertEqual([h["kind"] for h in self.incoming(engine)], ["removal"])
        self.assertIn("Rule two.", a.read(".claude", "CLAUDE.md"))
        self.seed_files({"kit.toml": kit({"other_changes": "apply"})}, "repository policy")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(self.incoming(engine), [])
        self.assertFalse([alert for alert in engine.alerts.open() if alert["key"].startswith("incoming:")])
        self.assertNotIn("Rule two.", a.read(".claude", "CLAUDE.md"))

    def test_disabled_and_pinned_items_stay_under_repository_apply(self):
        self.seed_work(["one", "two"])
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        a.sync()
        head = git(a.layout.config, "rev-parse", "HEAD").strip()
        a.write_machine(dict(a.machine_data(), overrides={"work/one": {"kind": "disable"}, "work/two": {"kind": "pin", "commit": head}}))
        self.seed_files({"kit.toml": kit(ALL_APPLY), "modules/work/sections/two.md": "Rule two, changed.\n"}, "change two and apply all")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        text = a.read(".claude", "CLAUDE.md")
        self.assertNotIn("Rule one.", text)
        self.assertIn("Rule two.", text)
        self.assertNotIn("Rule two, changed.", text)

    def test_hook_without_tests_is_still_refused_under_repository_apply(self):
        self.seed_files({
            "kit.toml": kit(ALL_APPLY),
            "modules/work/module.toml": '[[hooks]]\nname = "guard"\nfile = "guard.py"\nevents = ["pre_tool_use"]\n',
            "modules/work/guard.py": "pass\n",
        })
        a = self.machine("a", policy=ASK)
        engine, _report = a.sync()
        self.assertFalse(any(hook["name"] == "guard" for hook in engine.index.hooks))
        self.assertIn("tests:work/guard", [alert["key"] for alert in engine.alerts.open()])

    def test_invalid_repository_policy_does_not_prevent_fetching_its_correction(self):
        self.seed_work(["one"], {"code_changes": "apply"})
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        a.sync()
        before = a.read(".claude", "CLAUDE.md")
        self.seed_files({"kit.toml": kit({"outgoing": "push"}), "modules/work/sections/one.md": "Rule one, changed.\n"}, "invalid policy")
        _engine, report = a.sync()
        self.assertTrue(any("policy.outgoing" in error for error in report.errors))
        self.assertEqual(a.read(".claude", "CLAUDE.md"), before)
        self.seed_files({"kit.toml": kit({"other_changes": "apply"})}, "corrected policy")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Rule one, changed.", a.read(".claude", "CLAUDE.md"))

    def test_status_and_doctor_show_each_row_and_its_source(self):
        from agent_kit_sync import cli, commands
        self.seed_work(["one"], ALL_APPLY)
        a = self.machine("a", policy=dict(ASK, repository_polcy="ignore"))
        a.sync()
        with a.env():
            out = io.StringIO()
            with redirect_stdout(out):
                cli.cmd_status(SimpleNamespace(), a.layout)
            status = out.getvalue()
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(commands, "_dry_dispatch", return_value=(0, "")), mock.patch("agent_kit_sync.register.claude_version", return_value=None):
                commands.cmd_doctor(SimpleNamespace(), a.layout)
            doctor = out.getvalue()
        self.assertIn("code_changes = apply (config repo kit.toml [policy]; this machine's own row says ask)", status)
        self.assertIn("outgoing = push (this machine's machine.toml)", status)
        self.assertIn("repository_polcy", status)
        self.assertIn("Problem:", doctor)
        self.assertIn("repository_polcy", doctor)
        self.assertIn("code_changes = apply (config repo kit.toml [policy]", doctor)


class PolicyEditGateTests(TwoMachines):
    """An edit to kit.toml's policy rows passes the editing machine's outgoing policy."""

    def setUp(self):
        super().setUp()
        self.seed_files({"kit.toml": kit(), "modules/work/module.toml": sections("one"), "modules/work/sections/one.md": "Rule one.\n"})

    def remote_kit(self) -> str:
        return git(self.remote, "show", "main:kit.toml")

    def edit_policy(self, machine, policy):
        path = machine.layout.config / "kit.toml"
        data = toml.load_file(path)
        data["policy"] = policy
        path.write_text(toml.dumps(data), encoding="utf-8")

    def test_policy_edit_is_held_when_outgoing_asks_and_pushed_after_approval(self):
        from agent_kit_sync.resolve import resolve
        # The second machine starts from what the first pushed, so it changes another row.
        cases = (
            ("ask", {"code_changes": "apply"}, 'code_changes = "apply"', "every machine that follows the repository policy apply code changes, such as hooks and scripts, without asking"),
            ("ask-code", {"code_changes": "apply", "tool_updates": "apply"}, 'tool_updates = "apply"', "update agent-kit-sync itself from its main branch without asking"),
        )
        for outgoing, policy, marker, phrase in cases:
            with self.subTest(outgoing=outgoing):
                a = self.machine(f"a-{outgoing}", policy=dict(ASK, outgoing=outgoing))
                a.sync()
                self.edit_policy(a, policy)
                engine, report = a.sync()
                held = [h for h in engine.held.all() if h["kind"] == "policy-change"]
                self.assertEqual(len(held), 1)
                self.assertIn(phrase, held[0]["summary"])
                self.assertIn(held[0]["id"], report.held)
                self.assertIn("policy:kit.toml", [alert["key"] for alert in engine.alerts.open()])
                self.assertNotIn(marker, self.remote_kit())
                self.assertNotIn(marker, (a.layout.config / "kit.toml").read_text(encoding="utf-8"))
                with a.env(), redirect_stdout(io.StringIO()):
                    self.assertEqual(resolve(a.layout, held[0]["id"], "approve"), 0)
                engine, report = a.sync()
                self.assertEqual(report.errors, [])
                self.assertIn(marker, self.remote_kit())
                self.assertFalse([h for h in engine.held.all() if h["kind"] == "policy-change"])
                self.assertNotIn("policy:kit.toml", [alert["key"] for alert in engine.alerts.open()])
                self.assertNotIn("policy:kit.toml", engine.index.approvals)

    def test_discarded_policy_edit_is_never_pushed(self):
        from agent_kit_sync.resolve import resolve
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        self.edit_policy(a, ALL_APPLY)
        engine, _report = a.sync()
        held = next(h for h in engine.held.all() if h["kind"] == "policy-change")
        out = io.StringIO()
        with a.env(), redirect_stdout(out):
            self.assertEqual(resolve(a.layout, held["id"], "discard"), 0)
        self.assertNotIn("other edits", out.getvalue())
        a.sync()
        self.assertNotIn("[policy]", self.remote_kit())

    def held_policy(self, engine):
        return [h for h in engine.held.all() if h["kind"] == "policy-change"]

    def test_approving_after_kit_toml_changed_is_refused(self):
        from agent_kit_sync.resolve import resolve
        a = self.machine("a", policy=dict(ASK, new_items="apply", outgoing="ask-code"))
        a.sync()
        self.edit_policy(a, {"code_changes": "apply"})
        engine, _report = a.sync()
        held = self.held_policy(engine)[0]
        self.seed_files({"kit.toml": toml.dumps({"format": 2, "modules": [{"name": "work"}, {"name": "extra"}]}),
                         "modules/extra/module.toml": sections("two"), "modules/extra/sections/two.md": "Rule two.\n"}, "add extra")
        a.sync()
        self.assertIn("Rule two.", a.read(".claude", "CLAUDE.md"))
        out = io.StringIO()
        with a.env(), redirect_stdout(out):
            self.assertEqual(resolve(a.layout, held["id"], "approve"), 1)
        self.assertIn("discard", out.getvalue())
        self.assertIn("make the [policy] edit again", out.getvalue())
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(len(self.held_policy(engine)), 1)
        self.assertIn('name = "extra"', self.remote_kit())
        self.assertNotIn("[policy]", self.remote_kit())
        self.assertIn("Rule two.", a.read(".claude", "CLAUDE.md"))

    def test_held_policy_edit_does_not_take_effect_on_the_editing_machine(self):
        a = self.machine("a", policy=dict(ASK, new_items="apply", outgoing="ask-code"))
        a.sync()
        self.seed_files({"modules/work/sections/one.md": "Rule one, changed.\n"}, "change one")
        engine, _report = a.sync()
        self.assertEqual([h["kind"] for h in engine.held.all()], ["incoming"])
        self.edit_policy(a, {"other_changes": "apply"})
        engine, _report = a.sync()
        self.assertEqual(sorted(h["kind"] for h in engine.held.all()), ["incoming", "policy-change"])
        self.assertEqual(engine.machine.policy["other_changes"], "ask")
        self.assertNotIn("Rule one, changed.", a.read(".claude", "CLAUDE.md"))

    def test_one_run_reads_tool_updates_after_the_gate(self):
        from agent_kit_sync import cli
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        self.edit_policy(a, {"tool_updates": "apply"})
        with a.env(), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")) as update, \
                mock.patch("agent_kit_sync.register.register", return_value={}), mock.patch("agent_kit_sync.codex_trust.settle"), mock.patch("agent_kit_sync.notify.notify"):
            cli._one_run(SimpleNamespace(offline=True, quiet_wait=False, background=True), a.layout)
        self.assertEqual(update.call_args[0][1], "ask")
        self.assertNotIn("[policy]", (a.layout.config / "kit.toml").read_text(encoding="utf-8"))

    def test_discard_keeps_other_kit_edits_on_disk(self):
        from agent_kit_sync.resolve import resolve
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        path = a.layout.config / "kit.toml"
        path.write_text(path.read_text(encoding="utf-8") + '\n[migrations]\nexample = 0\n\n[policy]\nnew_items = "apply"\n', encoding="utf-8")
        engine, _report = a.sync()
        held = self.held_policy(engine)[0]
        out = io.StringIO()
        with a.env(), redirect_stdout(out):
            self.assertEqual(resolve(a.layout, held["id"], "discard"), 0)
        message = out.getvalue()
        self.assertIn("other edits", message)
        kept = Path(message.split("kept at ", 1)[1].split(" ", 1)[0].rstrip("."))
        self.assertTrue(kept.is_file())
        self.assertTrue(str(kept).startswith(str(a.layout.state)))
        self.assertIn("example = 0", kept.read_text(encoding="utf-8"))

    def test_second_policy_edit_replaces_the_held_one_and_says_so(self):
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        self.edit_policy(a, {"new_items": "apply"})
        engine, _report = a.sync()
        first = self.held_policy(engine)[0]
        self.assertNotIn("replaces an earlier held edit", first["summary"])
        self.edit_policy(a, {"code_changes": "apply"})
        engine, _report = a.sync()
        held = self.held_policy(engine)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["id"], first["id"])
        self.assertIn("replaces an earlier held edit", held[0]["summary"])
        self.assertIn("code_changes", engine.held.blob(held[0], "ours").decode("utf-8"))

    def test_policy_edit_when_kit_toml_is_missing_at_head(self):
        from agent_kit_sync.resolve import resolve
        git(self.seed, "rm", "-q", "kit.toml")
        git(self.seed, "commit", "-q", "-m", "no kit.toml")
        git(self.seed, "push", "-q", "origin", "HEAD:main")
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        path = a.layout.config / "kit.toml"
        path.write_text(kit({"code_changes": "apply"}), encoding="utf-8")
        engine, _report = a.sync()
        held = self.held_policy(engine)
        self.assertEqual(len(held), 1)
        self.assertFalse(path.exists())
        self.assertNotIn("kit.toml", git(self.remote, "ls-tree", "--name-only", "main"))
        with a.env(), redirect_stdout(io.StringIO()):
            self.assertEqual(resolve(a.layout, held[0]["id"], "approve"), 0)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("[policy]", self.remote_kit())
        self.assertFalse(self.held_policy(engine))

    def test_policy_edit_is_pushed_when_outgoing_pushes(self):
        a = self.machine("a", policy=dict(ASK, outgoing="push"))
        a.sync()
        self.edit_policy(a, ALL_APPLY)
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("[policy]", self.remote_kit())
        self.assertFalse([h for h in engine.held.all() if h["kind"] == "policy-change"])

    def test_other_kit_edits_are_not_held(self):
        a = self.machine("a", policy=dict(ASK, outgoing="ask"))
        a.sync()
        path = a.layout.config / "kit.toml"
        path.write_text(path.read_text(encoding="utf-8") + "\n[migrations]\nexample = 0\n", encoding="utf-8")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("example = 0", self.remote_kit())
        self.assertFalse([h for h in engine.held.all() if h["kind"] == "policy-change"])


if __name__ == "__main__":
    unittest.main()
