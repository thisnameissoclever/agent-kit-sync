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
from agent_kit_sync.model import ConfigError, load_inventory, load_machine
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

    def test_a_policy_value_that_is_not_one_table_is_refused_and_reported(self):
        for label, text, shape in (
            ("array of tables", 'format = 2\n[[modules]]\nname = "work"\n[[policy]]\noutgoing = "push"\n', "an array of tables ([[policy]])"),
            ("plain value", 'format = 2\npolicy = "apply"\n[[modules]]\nname = "work"\n', "the value 'apply'"),
            ("empty array", 'format = 2\npolicy = []\n[[modules]]\nname = "work"\n', "an array"),
            ("array of values", 'format = 2\npolicy = ["apply"]\n[[modules]]\nname = "work"\n', "an array"),
            ("boolean", 'format = 2\npolicy = false\n[[modules]]\nname = "work"\n', "the value false"),
        ):
            with self.subTest(shape=label):
                self.write(None, ASK)
                (self.layout.config / "kit.toml").write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, r"kit\.toml.*policy must be one table"):
                    load_inventory(self.layout.config)
                machine = self.load()
                self.assertEqual(machine.policy["code_changes"], "ask")
                problems = " ".join(machine.policy_problems)
                self.assertIn("policy must be one table", problems)
                self.assertIn(f"kit.toml has {shape}.", problems)  # The final period tells "an array" from "an array of tables".
                self.assertIn("ignores the whole [policy] table", problems)

    def test_a_bad_table_arriving_in_the_push_retry_merge_is_alerted_not_raised(self):
        from agent_kit_sync.engine import Engine
        self.write({"code_changes": "apply"}, ASK)
        (self.layout.config / ".git").mkdir()
        with as_home(self.home):
            engine = Engine(self.layout)

            def merged(*args, **kwargs):
                (self.layout.config / "kit.toml").write_text(kit({"outgoing": "push"}), encoding="utf-8")
                return type("Result", (), {"returncode": 0, "stdout": b""})()
            with mock.patch("agent_kit_sync.engine.gitops.head", return_value="local"), mock.patch("agent_kit_sync.engine.gitops.rev", side_effect=["old-remote", "new-remote"]), \
                    mock.patch("agent_kit_sync.engine.gitops.upstream", return_value="origin/main"), \
                    mock.patch("agent_kit_sync.engine.gitops.is_ancestor", side_effect=lambda repo, first, second: first == "local" and second == "new-remote"), \
                    mock.patch("agent_kit_sync.engine.gitops.push", side_effect=[False, True]) as push, mock.patch("agent_kit_sync.engine.gitops.branch", return_value="main"), \
                    mock.patch("agent_kit_sync.engine.gitops.fetch"), mock.patch("agent_kit_sync.engine.gitops.run", side_effect=merged), \
                    mock.patch.object(engine, "_set_aside_uncommitted"), mock.patch.object(engine, "install") as install:
                engine.push()
        self.assertEqual(push.call_count, 1)
        install.assert_not_called()
        self.assertTrue(any("policy.outgoing" in error for error in engine.report.errors))
        self.assertIn("config", [alert["key"] for alert in engine.alerts.open()])
        self.assertEqual(engine.machine.policy["code_changes"], "ask")

    def test_held_resolve_and_test_report_a_bad_kit_toml_without_a_traceback(self):
        from agent_kit_sync.resolve import resolve
        from agent_kit_sync.state import Held
        from agent_kit_sync.testing import run_module_tests
        self.write({"outgoing": "push"}, ASK)
        with as_home(self.home):
            entry = Held(self.layout).add("incoming:work/one", "incoming", "A change.", ["apply", "decline"], item_key="work/one")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(resolve(self.layout, entry["id"], "apply"), 1)
            self.assertIn("cannot read the config repo", out.getvalue())
            self.assertIn("policy.outgoing", out.getvalue())
            self.assertIsNotNone(Held(self.layout).find(entry["id"]))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(run_module_tests(self.layout), 1)
            self.assertIn("cannot read the config repo", out.getvalue())
            self.assertIn("policy.outgoing", out.getvalue())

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
        self.seed_work(["one", "two", "three"])
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        a.sync()
        head = git(a.layout.config, "rev-parse", "HEAD").strip()
        a.write_machine(dict(a.machine_data(), overrides={"work/one": {"kind": "disable"}, "work/two": {"kind": "pin", "commit": head}}))
        self.seed_files({"kit.toml": kit(ALL_APPLY), "modules/work/sections/two.md": "Rule two, changed.\n",
                         "modules/work/sections/three.md": "Rule three, changed.\n"}, "change two and three and apply all")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        text = a.read(".claude", "CLAUDE.md")
        self.assertIn("Rule three, changed.", text)  # The repository rows applied in this sync: this machine's own rows ask.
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

    def one_run_update_policy(self, machine, offline=True) -> str:
        """The tool_updates value the real `cli._one_run` passes to the self-update; the update itself is mocked.

        With offline False the run fetches and merges from the test's local bare repository.
        """
        from agent_kit_sync import cli
        with machine.env(), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")) as update, \
                mock.patch("agent_kit_sync.register.register", return_value={}), mock.patch("agent_kit_sync.codex_trust.settle"), \
                mock.patch("agent_kit_sync.notify.notify"):
            code = cli._one_run(SimpleNamespace(offline=offline, quiet_wait=False, background=True), machine.layout)
        self.assertEqual(code, 0)
        return update.call_args[0][1]

    def test_one_run_uses_the_repository_tool_updates_row(self):
        self.seed_work(["one"], {"tool_updates": "apply"})
        a = self.machine("a", policy=dict(ASK, tool_updates="ask"))
        a.sync()
        self.assertEqual(self.one_run_update_policy(a), "apply")

    def test_tool_updates_row_takes_effect_one_sync_after_it_arrives(self):
        self.seed_work(["one"])
        a = self.machine("a", policy=dict(ASK, new_items="apply", tool_updates="ask"))
        a.sync()
        self.seed_files({"kit.toml": kit({"tool_updates": "apply"})}, "tool updates for every machine")
        # This run decides the update before it fetches, so it still uses the machine's own row...
        self.assertEqual(self.one_run_update_policy(a, offline=False), "ask")
        self.assertIn("[policy]", (a.layout.config / "kit.toml").read_text(encoding="utf-8"))
        # ...and the next run, which starts from the fetched kit.toml, uses the repository's row.
        self.assertEqual(self.one_run_update_policy(a, offline=False), "apply")

    def test_a_hook_removal_waits_when_either_row_asks_and_a_section_removal_follows_other_changes(self):
        hook = ('[[hooks]]\nname = "guard"\nfile = "hooks/guard.py"\nevents = ["pre_tool_use"]\ntests = ["hooks/test_guard.py"]\n')
        self.seed_files({"kit.toml": kit(), "modules/work/module.toml": sections("one", "two") + hook,
                         "modules/work/sections/one.md": "Rule one.\n", "modules/work/sections/two.md": "Rule two.\n",
                         "modules/work/hooks/guard.py": "import sys\nsys.exit(0)\n", "modules/work/hooks/test_guard.py": "import sys\nsys.exit(0)\n"})
        code_asks = self.machine("code", policy=dict(ASK, new_items="apply", other_changes="apply", code_changes="ask"))
        text_asks = self.machine("text", policy=dict(ASK, new_items="apply", other_changes="ask", code_changes="apply"))
        both_apply = self.machine("both", policy=dict(ASK, new_items="apply", other_changes="apply", code_changes="apply"))
        for machine in (code_asks, text_asks, both_apply):
            engine, report = machine.sync()
            self.assertEqual(report.errors, [])
            self.assertIn("guard", [h["name"] for h in engine.index.hooks])
        self.seed_files({"modules/work/module.toml": sections("one")}, "remove the hook and a section")

        def held(engine):
            return sorted((h["kind"], h["item_key"]) for h in engine.held.all())

        def summary(engine, item_key):
            return next(h["summary"] for h in engine.held.all() if h["item_key"] == item_key)
        engine, report = code_asks.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(held(engine), [("removal", "work/guard")])
        self.assertIn("asks before removing an item that contains code", summary(engine, "work/guard"))
        self.assertIn("guard", [h["name"] for h in engine.index.hooks])
        self.assertNotIn("Rule two.", code_asks.read(".claude", "CLAUDE.md"))
        engine, report = text_asks.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(held(engine), [("removal", "work/guard"), ("removal", "work/two")])
        self.assertIn("removing an item that contains code removes its text too", summary(engine, "work/guard"))
        self.assertIn("guard", [h["name"] for h in engine.index.hooks])
        self.assertIn("Rule two.", text_asks.read(".claude", "CLAUDE.md"))
        engine, report = both_apply.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(held(engine), [])
        self.assertNotIn("guard", [h["name"] for h in engine.index.hooks])
        self.assertNotIn("Rule two.", both_apply.read(".claude", "CLAUDE.md"))
    def test_one_run_uses_the_machine_row_when_the_machine_ignores_the_repository(self):
        self.seed_work(["one"], {"tool_updates": "apply"})
        a = self.machine("a", policy=dict(ASK, tool_updates="pin", repository_policy="ignore"))
        a.sync()
        self.assertEqual(self.one_run_update_policy(a), "pin")

    def test_policy_edit_in_the_checkout_is_pushed_without_approval(self):
        self.seed_work(["one"])
        a = self.machine("a", policy=dict(ASK, new_items="apply", outgoing="ask"))
        a.sync()
        path = a.layout.config / "kit.toml"
        data = toml.load_file(path)
        data["policy"] = {"code_changes": "apply"}
        path.write_text(toml.dumps(data), encoding="utf-8")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("[policy]", git(self.remote, "show", "main:kit.toml"))
        self.assertEqual(engine.held.all(), [])

    def status_and_doctor(self, machine):
        from agent_kit_sync import cli, commands
        with machine.env():
            out = io.StringIO()
            with redirect_stdout(out):
                status_code = cli.cmd_status(SimpleNamespace(), machine.layout)
            status = out.getvalue()
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(commands, "_dry_dispatch", return_value=(0, "")), mock.patch("agent_kit_sync.register.claude_version", return_value=None):
                doctor_code = commands.cmd_doctor(SimpleNamespace(), machine.layout)
            doctor = out.getvalue()
        return status_code, status, doctor_code, doctor

    def test_every_bad_shape_is_refused_by_sync_and_reported_by_status_and_doctor(self):
        modules = '[[modules]]\nname = "work"\n'
        shapes = {
            "unknown key": ('[policy]\nnew_item = "apply"\n', "policy.new_item"),
            "forbidden key": ('[policy]\noutgoing = "push"\n', "policy.outgoing"),
            "invalid value": ('[policy]\ncode_changes = "always"\n', "policy.code_changes"),
            "table value": ('[policy]\ncode_changes = { mode = "apply" }\n', "policy.code_changes"),
            "list value": ('[policy]\ncode_changes = ["apply"]\n', "policy.code_changes"),
            "array of tables": ('[[policy]]\ncode_changes = "apply"\n', "an array of tables ([[policy]])"),
            "plain value": ('policy = "apply"\n', "the value 'apply'"),
        }
        self.seed_work(["one"])
        # other_changes = "apply", so the section change in each commit would install if the bad table were accepted.
        a = self.machine("a", policy=dict(ASK, new_items="apply", other_changes="apply"))
        a.sync()
        installed = a.read(".claude", "CLAUDE.md")
        for number, (label, (table, problem)) in enumerate(shapes.items()):
            with self.subTest(shape=label):
                self.seed_files({"kit.toml": "format = 2\n" + table + modules, "modules/work/sections/one.md": f"Rule one, version {number}.\n"}, label)
                engine, report = a.sync()
                self.assertTrue(any("kit.toml" in error and problem in error for error in report.errors), report.errors)
                self.assertEqual(a.read(".claude", "CLAUDE.md"), installed)
                self.assertEqual(engine.machine.policy["code_changes"], "ask")
                status_code, status, doctor_code, doctor = self.status_and_doctor(a)
                self.assertEqual(status_code, 1)
                for output in (status, doctor):
                    self.assertIn("code_changes = ask (this machine's machine.toml)", output)
                    self.assertIn(problem, output)
                    self.assertIn("ignores the whole [policy] table", output)
                self.assertIn("Problem: agent-kit-sync cannot read the config repo", status)
                self.assertIn("Installed copies:", status)
                self.assertEqual(doctor_code, 1)

    def test_status_and_doctor_show_unset_skills_and_repository_policy_rows(self):
        self.seed_work(["one"])
        a = self.machine("a", policy={"new_items": "apply", "outgoing": "push"})
        a.sync()
        _code, status, _doctor_code, doctor = self.status_and_doctor(a)
        for output in (status, doctor):
            self.assertIn("repository_policy = follow (default)", output)
            self.assertIn("skills = not set, so new_items, code_changes, and other_changes decide skills (default)", output)

    def test_update_without_apply_uses_the_merged_row_and_honors_the_opt_out(self):
        from agent_kit_sync import commands
        self.seed_work(["one"])
        for machine_name, extra, expected in (("follows", {}, "apply"), ("ignores", {"repository_policy": "ignore"}, "ask")):
            with self.subTest(machine=machine_name):
                a = self.machine(machine_name, policy=dict(ASK, new_items="apply", tool_updates="ask", **extra))
                a.sync()
                self.seed_files({"kit.toml": kit({"tool_updates": "apply"})}, f"tool updates for {machine_name}")
                a.sync()
                with a.env(), redirect_stdout(io.StringIO()), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")) as update:
                    commands.cmd_update(SimpleNamespace(apply=False), a.layout)
                self.assertEqual(update.call_args[0][1], expected)
                self.seed_files({"kit.toml": kit()}, "reset")

    def test_merge_refreshes_where_each_row_comes_from(self):
        self.seed_work(["one"])
        a = self.machine("a", policy=dict(ASK, new_items="apply"))
        engine, _report = a.sync()
        self.assertIn("machine.toml", engine.machine.policy_sources["code_changes"])
        self.seed_files({"kit.toml": kit({"code_changes": "apply"})}, "apply code")
        engine, _report = a.sync()
        self.assertIn("config repo kit.toml [policy]", engine.machine.policy_sources["code_changes"])
        self.assertTrue(any("code_changes" in note for note in engine.machine.policy_notes))
        self.assertEqual(engine.machine.policy_problems, [])
        self.seed_files({"kit.toml": kit({"code_changes": "always"})}, "bad row")
        engine, _report = a.sync()
        self.assertIn("machine.toml", engine.machine.policy_sources["code_changes"])
        self.assertTrue(any("policy.code_changes" in problem for problem in engine.machine.policy_problems))

    def test_first_sync_after_the_table_is_removed_uses_the_machine_rows(self):
        self.seed_work(["one"], ALL_APPLY)
        a = self.machine("a", policy=ASK)
        a.sync()
        self.assertIn("Rule one.", a.read(".claude", "CLAUDE.md"))
        self.seed_files({"kit.toml": kit(), "modules/work/sections/one.md": "Rule one, changed.\n"}, "remove the table")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual(engine.machine.policy["other_changes"], "ask")
        self.assertIn("machine.toml", engine.machine.policy_sources["other_changes"])
        self.assertEqual([h["kind"] for h in engine.held.all()], ["incoming"])
        self.assertNotIn("Rule one, changed.", a.read(".claude", "CLAUDE.md"))

    def test_held_item_stays_held_on_a_machine_that_ignores_the_table(self):
        self.seed_work(["one"])
        a = self.machine("a", policy=dict(ASK, repository_policy="ignore"))
        engine, _report = a.sync()
        self.assertEqual([h["kind"] for h in engine.held.all()], ["new-item"])
        self.seed_files({"kit.toml": kit(ALL_APPLY)}, "apply all")
        engine, report = a.sync()
        self.assertEqual(report.errors, [])
        self.assertEqual([h["kind"] for h in engine.held.all()], ["new-item"])
        self.assertNotIn("Rule one.", a.read(".claude", "CLAUDE.md"))


class UnreadableKitTomlTests(TwoMachines):
    """A kit.toml that exists but cannot be read or parsed. Syncs run through Engine.run, as
    support.Machine.sync does; status and doctor run through cli.cmd_status and commands.cmd_doctor."""

    BAD = {
        "invalid TOML": b'format = 2\n[policy\ncode_changes = "apply"\n',
        "not UTF-8": b'format = 2\n# \xff\xfe\n[policy]\ncode_changes = "apply"\n[[modules]]\nname = "work"\n',
    }

    def setUp(self):
        super().setUp()
        self.seed_files({"kit.toml": kit(), "modules/work/module.toml": sections("one"), "modules/work/sections/one.md": "Rule one.\n"})
        self.a = self.machine("a", policy=dict(ASK, new_items="apply", other_changes="apply"))
        self.a.sync()
        self.installed = self.a.read(".claude", "CLAUDE.md")

    def push_kit(self, data: bytes, message: str) -> None:
        (self.seed / "kit.toml").write_bytes(data)
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", message)
        git(self.seed, "push", "-q", "origin", "HEAD:main")

    def status_and_doctor(self):
        return RepositoryPolicySyncTests.status_and_doctor(self, self.a)

    def assert_reported(self, machine, status, doctor):
        problems = " ".join(machine.policy_problems)
        self.assertIn("kit.toml cannot be read", problems)
        self.assertIn("keeps its own rows", problems)
        self.assertEqual(machine.policy["code_changes"], "ask")
        self.assertEqual(machine.policy_sources["code_changes"], "this machine's machine.toml")
        for output in (status, doctor):
            self.assertIn("kit.toml cannot be read", output)
            self.assertIn("code_changes = ask (this machine's machine.toml)", output)

    def test_kit_toml_that_cannot_be_parsed_or_decoded_is_reported_and_the_machine_keeps_its_rows(self):
        for label, data in self.BAD.items():
            with self.subTest(kit_toml=label):
                self.push_kit(data, label)
                engine, report = self.a.sync()
                self.assertTrue(any("kit.toml" in error for error in report.errors), report.errors)
                self.assertIn("config", [x["key"] for x in engine.alerts.open()])
                self.assertEqual(self.a.read(".claude", "CLAUDE.md"), self.installed)
                status_code, status, _doctor_code, doctor = self.status_and_doctor()
                with self.a.env():
                    machine = load_machine(self.a.layout)
                self.assert_reported(machine, status, doctor)
                self.assertEqual(status_code, 1)  # Doctor reports other problems on this fixture too, so only its text is checked.

    def test_kit_toml_that_cannot_be_opened_is_reported_and_the_machine_keeps_its_rows(self):
        from agent_kit_sync import toml as toml_module
        load_file = toml_module.load_file

        def refuse_kit_toml(path):
            if Path(path).name == "kit.toml":
                raise PermissionError(13, "Permission denied", str(path))
            return load_file(path)

        with mock.patch.object(toml_module, "load_file", refuse_kit_toml):
            engine, report = self.a.sync()
            self.assertTrue(any("kit.toml" in error for error in report.errors), report.errors)
            self.assertEqual(self.a.read(".claude", "CLAUDE.md"), self.installed)
            status_code, status, _doctor_code, doctor = self.status_and_doctor()
            with self.a.env():
                machine = load_machine(self.a.layout)
        self.assert_reported(machine, status, doctor)
        self.assertEqual(status_code, 1)  # Doctor reports other problems on this fixture too, so only its text is checked.

    def test_one_run_alerts_a_kit_toml_that_is_not_utf8_without_failing(self):
        # Through cli._one_run, the path `agent-kit-sync sync` takes, not Engine.run alone.
        from agent_kit_sync import cli
        from agent_kit_sync.state import Alerts
        self.push_kit(self.BAD["not UTF-8"], "not UTF-8")
        with self.a.env(), mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")), \
                mock.patch("agent_kit_sync.register.register", return_value={}), mock.patch("agent_kit_sync.codex_trust.settle"), \
                mock.patch("agent_kit_sync.notify.notify"):
            code = cli._one_run(SimpleNamespace(offline=False, quiet_wait=False, background=True), self.a.layout)
        self.assertEqual(code, 1)
        alerts = Alerts(self.a.layout).open()
        self.assertTrue(any(x["key"] == "config" and "kit.toml" in x["message"] for x in alerts), alerts)
        self.assertEqual(self.a.read(".claude", "CLAUDE.md"), self.installed)

    def test_corrected_kit_toml_is_fetched_after_one_that_is_not_utf8(self):
        self.push_kit(self.BAD["not UTF-8"], "not UTF-8")
        self.a.sync()
        self.seed_files({"kit.toml": kit(), "modules/work/sections/one.md": "Rule one, changed.\n"}, "corrected")
        engine, report = self.a.sync()
        self.assertEqual(report.errors, [])
        self.assertIn("Rule one, changed.", self.a.read(".claude", "CLAUDE.md"))
        self.assertFalse([p for p in engine.machine.policy_problems if "cannot be read" in p])

    def test_add_to_a_new_module_reports_a_kit_toml_that_is_not_utf8(self):
        # Through cli.main, the path `agent-kit-sync add` takes.
        from agent_kit_sync import cli
        (self.a.layout.config / "kit.toml").write_bytes(self.BAD["not UTF-8"])
        skill = self.a.home / "draft"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: draft\ndescription: Drafts\n---\nDraft it.\n", encoding="utf-8")
        out = io.StringIO()
        with self.a.env(), redirect_stdout(out):
            code = cli.main(["add", str(skill), "--module", "fresh"])
        self.assertEqual(code, 1)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(str(self.a.layout.config / "kit.toml"), lines[0])
        self.assertIn("cannot be read", lines[0])
        self.assertIn("can't decode", lines[0])
        self.assertFalse((self.a.layout.config / "modules" / "fresh").exists())

    def test_first_remember_reports_a_kit_toml_that_is_not_utf8(self):
        # Through cli.main, the path `agent-kit-sync remember` takes; the first entry creates the memory module.
        from agent_kit_sync import cli
        from agent_kit_sync.commands import SHARED_MEMORY_MODULE
        (self.a.layout.config / "kit.toml").write_bytes(self.BAD["not UTF-8"])
        out = io.StringIO()
        with self.a.env(), redirect_stdout(out):
            code = cli.main(["remember", "Check the drawer size before printing."])
        self.assertEqual(code, 1)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(str(self.a.layout.config / "kit.toml"), lines[0])
        self.assertIn("cannot be read", lines[0])
        self.assertIn("can't decode", lines[0])
        self.assertFalse((self.a.layout.config / "modules" / SHARED_MEMORY_MODULE).exists())

    def run_with_kit_toml_that_does_not_parse(self, argv):
        # Probe p7: valid UTF-8 that is not valid TOML.
        from agent_kit_sync import cli
        kit_toml = self.a.layout.config / "kit.toml"
        kit_toml.write_bytes(self.BAD["invalid TOML"])
        out = io.StringIO()
        with self.a.env(), redirect_stdout(out):
            code = cli.main(argv)
        self.assertEqual(code, 1)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(str(kit_toml), lines[0])
        self.assertIn("cannot be read", lines[0])
        self.assertEqual(kit_toml.read_bytes(), self.BAD["invalid TOML"])

    def test_add_to_a_new_module_reports_a_kit_toml_that_does_not_parse(self):
        skill = self.a.home / "draft"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: draft\ndescription: Drafts\n---\nDraft it.\n", encoding="utf-8")
        self.run_with_kit_toml_that_does_not_parse(["add", str(skill), "--module", "fresh"])
        self.assertFalse((self.a.layout.config / "modules" / "fresh").exists())

    def test_first_remember_reports_a_kit_toml_that_does_not_parse(self):
        from agent_kit_sync.commands import SHARED_MEMORY_MODULE
        self.run_with_kit_toml_that_does_not_parse(["remember", "Check the drawer size before printing."])
        self.assertFalse((self.a.layout.config / "modules" / SHARED_MEMORY_MODULE).exists())

    def test_merge_that_keeps_an_edited_item_reports_a_kit_toml_that_is_not_utf8(self):
        # Another machine deletes a section and breaks kit.toml while this machine edits the section:
        # the merge keeps the edit and puts back the module.toml entry, which reads kit.toml.
        git(self.seed, "pull", "-q")
        (self.seed / "modules/work/module.toml").write_text("", encoding="utf-8")
        (self.seed / "modules/work/sections/one.md").unlink()
        self.push_kit(self.BAD["not UTF-8"], "delete one and break kit.toml")
        path = self.a.path(".claude", "CLAUDE.md")
        self.a.write(path, path.read_text(encoding="utf-8").replace("Rule one.", "Rule one, edited."))
        engine, report = self.a.sync()
        self.assertTrue(any("kit.toml" in error for error in report.errors), report.errors)
        self.assertIn("config", [x["key"] for x in engine.alerts.open()])

    def test_missing_kit_toml_is_not_a_problem(self):
        (self.a.layout.config / "kit.toml").unlink()
        with self.a.env():
            machine = load_machine(self.a.layout)
        self.assertFalse([p for p in machine.policy_problems if "kit.toml" in p])
        self.assertEqual(machine.policy["code_changes"], "ask")


if __name__ == "__main__":
    unittest.main()
