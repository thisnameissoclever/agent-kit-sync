"""new_apps: a sync adds an app installed on this computer to machine.toml's apps.

Every test mocks the app detection, so nothing reads the apps of the computer running them.
"""

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import TwoMachines, git
from agent_kit_sync import cli, commands, toml
from agent_kit_sync.model import ConfigError, load_inventory, load_machine
from agent_kit_sync.paths import APPS
from agent_kit_sync.state import Alerts, Held

FOLDERS = {"claude": ".claude", "codex": ".codex", "cursor": ".cursor", "antigravity": ".gemini", "kiro": ".kiro"}
# A file each app gets from the standard config, and the file its hooks are registered in.
INSTALLED = {
    "claude": (".claude", "skills", "review", "SKILL.md"),
    "codex": (".codex", "agents", "helper.toml"),
    "kiro": (".kiro", "agents", "helper.json"),
    "antigravity": (".gemini", "config", "plugins", "agent-kit-sync", "agents", "helper.md"),
}
REGISTERED = {
    "claude": (".claude", "settings.json"),
    "codex": (".codex", "hooks.json"),
    "kiro": (".kiro", "hooks", "agent-kit-sync.json"),
    "antigravity": (".gemini", "config", "plugins", "agent-kit-sync", "hooks.json"),
}
ASK_POLICY = {"new_items": "ask", "code_changes": "ask", "other_changes": "ask", "outgoing": "push"}


class NewAppsTestCase(TwoMachines):
    def setUp(self):
        super().setUp()
        self.standard_config()

    def share(self, value: str) -> None:
        """Set defaults.new_apps in the shared kit.toml, before the machine that reads it is cloned."""
        self.seed_files({"kit.toml": f'format = 1\n[defaults]\nnew_apps = "{value}"\n\n[[modules]]\nname = "writing"\n'})

    def set_machine(self, machine, **rows) -> None:
        data = machine.machine_data()
        for key, value in rows.items():
            if key == "new_apps":
                data.setdefault("policy", {})["new_apps"] = value
            else:
                data[key] = value
        machine.write_machine(data)

    def run_once(self, machine, detected=APPS, background=False):
        """One `agent-kit-sync sync` through cli._one_run, with `detected` as the installed apps."""
        found = {app: machine.path(FOLDERS[app]) for app in detected}
        for home in found.values():
            home.mkdir(exist_ok=True)
        out = io.StringIO()
        with machine.env(), contextlib.redirect_stdout(out), \
                mock.patch.object(commands, "detect_apps", return_value=found) as detect, \
                mock.patch("agent_kit_sync.selfupdate.update", return_value=("current", "x")), \
                mock.patch("agent_kit_sync.register.claude_version", return_value=(2, 1, 300)), \
                mock.patch("agent_kit_sync.codex_trust.settle") as settle, \
                mock.patch("agent_kit_sync.notify.notify"):
            code = cli._one_run(SimpleNamespace(offline=True, quiet_wait=False, background=background), machine.layout)
        return SimpleNamespace(code=code, out=out.getvalue(), detect=detect, settle=settle)

    def apps(self, machine):
        return machine.machine_data()["apps"]

    def config_state(self, machine):
        """The checkout's commit and uncommitted changes. These syncs are offline, so adoption would show here and not in the remote."""
        return git(machine.layout.config, "rev-parse", "HEAD").strip(), git(machine.layout.config, "status", "--porcelain")


class AddingTests(NewAppsTestCase):
    def test_without_the_setting_nothing_is_added_and_nothing_is_detected(self):
        a = self.machine("a", apps=("claude",))
        before = a.layout.machine_file.read_bytes()
        result = self.run_once(a)
        self.assertEqual(a.layout.machine_file.read_bytes(), before)
        self.assertFalse(a.path(*INSTALLED["kiro"]).exists())
        self.assertNotIn("Added ", result.out)
        result.detect.assert_not_called()

    def test_a_sync_with_nothing_to_add_leaves_no_record(self):
        a = self.machine("a", apps=("claude",))
        self.run_once(a)
        self.share("apply")
        b = self.machine("b", apps=("claude",))
        self.run_once(b, detected=("claude",))
        for machine in (a, b):
            self.assertFalse((machine.layout.state / "added-apps.json").exists(), machine.name)

    def test_the_shared_setting_adds_installs_and_registers_every_app_in_one_run(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",), policy=ASK_POLICY)
        self.set_machine(a, tags=["sample"])
        with a.env():
            from agent_kit_sync.engine import Engine
            engine = Engine(a.layout)
            engine.approve_new = {"writing/plain", "writing/review", "writing/helper", "writing/env-max-tokens"}
            engine.run()
        result = self.run_once(a)
        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(self.apps(a), ["claude"] + sorted(app for app in APPS if app != "claude"))
        self.assertEqual(a.machine_data()["tags"], ["sample"])
        self.assertEqual(a.machine_data()["policy"], ASK_POLICY)
        for app, parts in INSTALLED.items():
            self.assertTrue(a.path(*parts).is_file(), f"{app}: {parts} was not installed\n{result.out}")
        for app, parts in REGISTERED.items():
            self.assertIn("launcher.py", a.path(*parts).read_text(encoding="utf-8"), app)
        self.assertTrue(a.path(".cursor", "rules").is_dir())
        self.assertTrue(result.settle.call_args[0][4], "Codex's new entries were not offered for approval")
        for app in APPS:
            if app != "claude":
                self.assertIn(f"Added {app} to apps in {a.layout.machine_file}", result.out)
                self.assertIn(f'put "{app}" in skip_apps and remove it from apps', result.out)
        again = self.run_once(a)
        self.assertEqual(len(self.apps(a)), len(APPS))
        self.assertNotIn("Added ", again.out)

    def test_a_background_run_logs_the_note_and_status_keeps_naming_the_app(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        result = self.run_once(a, detected=("claude", "kiro"), background=True)
        self.assertIn("Added kiro to apps", result.out)
        with a.env():
            lines = commands.added_app_lines(a.layout, load_machine(a.layout))
        self.assertEqual(len(lines), 1)
        self.assertIn("A sync added kiro", lines[0])
        self.assertIn("skip_apps", lines[0])
        self.assertFalse([alert for alert in Alerts(a.layout).open() if alert["key"] == "new-apps"])

    def test_the_machine_row_replaces_the_shared_value_both_ways(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        self.set_machine(a, new_apps="ask")
        self.run_once(a).detect.assert_not_called()
        self.assertEqual(self.apps(a), ["claude"])
        self.share("ask")
        b = self.machine("b", apps=("claude",))
        self.set_machine(b, new_apps="apply")
        self.run_once(b, detected=("claude", "kiro"))
        self.assertEqual(self.apps(b), ["claude", "kiro"])

    def test_a_cloud_machine_is_left_as_it_is(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        self.set_machine(a, cloud=True)
        self.run_once(a).detect.assert_not_called()
        self.assertEqual(self.apps(a), ["claude"])


class SkipTests(NewAppsTestCase):
    def test_a_skipped_app_is_not_added_or_advised_about(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        self.set_machine(a, skip_apps=["kiro"])
        self.run_once(a, detected=("claude", "codex", "kiro"))
        self.assertEqual(self.apps(a), ["claude", "codex"])
        self.assertEqual(a.machine_data()["skip_apps"], ["kiro"])
        with a.env(), mock.patch.object(commands, "detect_apps", return_value={"kiro": Path("k"), "cursor": Path("c")}):
            lines = commands.unlisted_apps(load_machine(a.layout))
        self.assertEqual(len(lines), 1)
        self.assertIn('leaves out "cursor"', lines[0])
        self.assertIn("skip_apps", lines[0])

    def test_an_app_in_both_lists_is_synced_and_reported_and_an_unknown_name_is_refused(self):
        a = self.machine("a", apps=("claude",))
        self.set_machine(a, skip_apps=["claude"])
        with a.env():
            machine = load_machine(a.layout)
            self.assertEqual(machine.apps, ["claude"])
            self.assertIn("claude in both apps and skip_apps", " ".join(machine.policy_problems))
            self.set_machine(a, skip_apps=["sample-app"])
            with self.assertRaisesRegex(ConfigError, "unknown app 'sample-app' in skip_apps"):
                load_machine(a.layout)

    def test_a_removed_and_skipped_app_loses_its_copies_and_stays_removed(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        self.run_once(a, detected=("claude", "kiro"))
        self.assertTrue(a.path(*INSTALLED["kiro"]).is_file())
        self.set_machine(a, apps=["claude"], skip_apps=["kiro"])
        result = self.run_once(a, detected=("claude", "kiro"))
        self.assertEqual(self.apps(a), ["claude"])
        self.assertFalse(a.path(*INSTALLED["kiro"]).exists(), result.out)
        self.assertFalse(a.path(".kiro", "skills", "review", "SKILL.md").exists())
        self.assertFalse(list(a.path(".kiro", "steering").glob("agent-kit-sync--*.md")))
        with a.env():
            self.assertEqual(commands.added_app_lines(a.layout, load_machine(a.layout)), [])

    def test_setup_apply_keeps_skip_apps(self):
        from agent_kit_sync import setup
        a = self.machine("a", apps=("claude",))
        answers = a.path("answers.toml")
        answers.write_text(toml.dumps(dict(a.machine_data(), skip_apps=["kiro"])), encoding="utf-8")
        found = {app: a.path(FOLDERS[app]) for app in ("claude", "kiro")}
        with a.env(), contextlib.redirect_stdout(io.StringIO()), mock.patch.object(setup, "detect_apps", return_value=found), \
                mock.patch("agent_kit_sync.register.claude_version", return_value=None):
            setup.apply(SimpleNamespace(answers=str(answers)), a.layout)
            self.assertEqual(a.machine_data()["skip_apps"], ["kiro"])
            # Answers that name no apps take the installed ones, without the skipped one.
            data = dict(a.machine_data(), skip_apps=["kiro"])
            del data["apps"]
            answers.write_text(toml.dumps(data), encoding="utf-8")
            setup.apply(SimpleNamespace(answers=str(answers)), a.layout)
        self.assertEqual(self.apps(a), ["claude"])


class ValueTests(NewAppsTestCase):
    def test_an_invalid_shared_value_is_refused_reported_and_read_as_ask(self):
        self.share("always")
        a = self.machine("a", apps=("claude",))
        with a.env():
            with self.assertRaisesRegex(ConfigError, "defaults.new_apps must be one of apply, ask"):
                load_inventory(a.layout.config)
            machine = load_machine(a.layout)
        self.assertNotIn("new_apps", machine.policy)
        self.assertIn("defaults.new_apps to 'always'", " ".join(machine.policy_problems))
        self.run_once(a).detect.assert_not_called()
        self.assertEqual(self.apps(a), ["claude"])

    def test_the_policy_table_cannot_set_it(self):
        self.seed_files({"kit.toml": 'format = 1\n[policy]\nnew_apps = "apply"\n[[modules]]\nname = "writing"\n'})
        a = self.machine("a", apps=("claude",))
        with a.env():
            with self.assertRaisesRegex(ConfigError, r"new_apps under \[defaults\]"):
                load_inventory(a.layout.config)
        self.run_once(a).detect.assert_not_called()
        self.assertEqual(self.apps(a), ["claude"])


class WriteTests(NewAppsTestCase):
    def test_an_edit_made_meanwhile_is_kept_and_obeyed(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        real_write = commands.atomic_write
        edited = []

        def write(path, data, **kwargs):
            if Path(path) == a.layout.machine_file and not edited:
                edited.append(True)
                self.set_machine(a, skip_apps=["kiro"], tags=["edited"])
            return real_write(path, data, **kwargs)

        with mock.patch.object(commands, "atomic_write", side_effect=write):
            self.run_once(a, detected=("claude", "codex", "kiro"))
        self.assertTrue(edited)
        data = a.machine_data()
        self.assertEqual((data["apps"], data["skip_apps"], data["tags"]), (["claude", "codex"], ["kiro"], ["edited"]))

    def test_a_write_that_fails_is_alerted_and_the_sync_goes_on(self):
        self.share("apply")
        a = self.machine("a", apps=("claude",))
        real_write = commands.atomic_write

        def write(path, data, **kwargs):
            if Path(path) == a.layout.machine_file:
                raise PermissionError("sample refusal")
            return real_write(path, data, **kwargs)

        with mock.patch.object(commands, "atomic_write", side_effect=write):
            result = self.run_once(a, detected=("claude", "kiro"))
        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(self.apps(a), ["claude"])
        self.assertTrue(a.path(*INSTALLED["claude"]).is_file())
        self.assertIn("could not add newly installed apps", result.out)
        self.run_once(a, detected=("claude", "kiro"))
        self.assertFalse([alert for alert in Alerts(a.layout).open() if alert["key"] == "new-apps"])


class UnmanagedFileTests(NewAppsTestCase):
    """Personal files already in the folder of an app a sync adds. Carry-back happens at the next run, so each syncs twice."""

    def setUp(self):
        super().setUp()
        self.share("apply")

    def test_a_different_file_at_an_install_path_is_held_and_left_alone(self):
        a = self.machine("a", apps=("claude",))
        mine = a.path(".kiro", "skills", "review", "SKILL.md")
        a.write(mine, "My own review skill.\n")
        before = self.config_state(a)
        for _ in range(2):
            self.assertNotIn("Carried back", self.run_once(a, detected=("claude", "kiro")).out)
            self.assertEqual(mine.read_text(encoding="utf-8"), "My own review skill.\n")
        self.assertIn(("collision", "kiro"), [(entry["kind"], entry.get("app")) for entry in Held(a.layout).all()])
        self.assertEqual(self.config_state(a), before)

    def test_other_files_in_the_app_folder_are_neither_adopted_nor_changed(self):
        a = self.machine("a", apps=("claude",))
        files = [a.path(".kiro", "skills", "mine", "SKILL.md"), a.path(".kiro", "steering", "mine.md"), a.path(".kiro", "agents", "mine.json")]
        for path in files:
            a.write(path, "Personal.\n")
        before = self.config_state(a)
        for _ in range(2):
            self.assertNotIn("Carried back", self.run_once(a, detected=("claude", "kiro")).out)
        for path in files:
            self.assertEqual(path.read_text(encoding="utf-8"), "Personal.\n")
        self.assertEqual(self.config_state(a), before)


if __name__ == "__main__":
    unittest.main()
