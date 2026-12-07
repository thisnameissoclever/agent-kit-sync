"""A change that waits for the user's decision raises no notification, session line, or agent context."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

from support import TwoMachines
from agent_kit_sync import cli, dispatch
from agent_kit_sync.resolve import alert_key
from agent_kit_sync.state import Alerts

ASK = {"new_items": "ask", "code_changes": "ask", "other_changes": "ask", "outgoing": "ask"}


class QuietHeldAlertTests(TwoMachines):
    def assert_held_alerts_wait(self, engine, kinds):
        """Every held change of these kinds has an open alert, and the alert waits for the user."""
        held = [entry for entry in engine.held.all() if entry["kind"] in kinds]
        self.assertTrue(held, f"no held change of kind {kinds}")
        open_alerts = {alert["key"]: alert for alert in engine.alerts.open()}
        for entry in held:
            alert = open_alerts[alert_key(entry)]
            self.assertTrue(alert.get("waiting"), f"{entry['kind']} alert {alert['key']} is not marked as waiting")
            self.assertTrue(dispatch.waits_for_user(alert))

    def test_each_kind_of_held_change_raises_a_waiting_alert(self):
        self.standard_config()
        # A new item and, after the config repo changes it, an incoming change.
        a = self.machine("a", policy=ASK)
        engine, _report = a.sync()
        self.assert_held_alerts_wait(engine, {"new-item"})
        # An edit of this machine's own copy waits on the outgoing policy.
        b = self.machine("b", policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "ask"})
        b.sync()
        skill = b.path(".claude", "skills", "review", "SKILL.md")
        b.write(skill, skill.read_text().replace("report problems", "report them"))
        engine, _report = b.sync()
        self.assert_held_alerts_wait(engine, {"outgoing"})
        # A setting changed by another program.
        path = b.path(".claude", "settings.json")
        data = json.loads(path.read_text())
        data["env"]["MAX_TOKENS"] = "5000"
        b.write(path, json.dumps(data, indent=2))
        engine, _report = b.sync()
        self.assert_held_alerts_wait(engine, {"setting"})

    def test_a_file_that_is_not_ours_raises_a_waiting_collision_alert(self):
        self.standard_config()
        a = self.machine("a")
        mine = a.path(".claude", "skills", "review", "SKILL.md")
        mine.parent.mkdir(parents=True)
        mine.write_text("my own review skill\n")
        engine, _report = a.sync()
        self.assert_held_alerts_wait(engine, {"collision"})

    def test_an_incoming_change_waits_and_a_failed_hook_does_not(self):
        self.standard_config()
        self.seed_files({
            "modules/writing/module.toml": (self.seed / "modules/writing/module.toml").read_text() + '\n[[hooks]]\nname = "check"\nfile = "hooks/check.py"\nevents = ["stop"]\ntests = ["hooks/test_check.py"]\n',
            "modules/writing/hooks/test_check.py": "import sys\nsys.exit(0)\n",
            "modules/writing/hooks/check.py": "print('v1')\n",
        }, "add hook")
        a = self.machine("a")
        b = self.machine("b", policy={"new_items": "apply", "code_changes": "ask", "other_changes": "apply", "outgoing": "push"})
        a.sync()
        b.sync()
        a.write(a.layout.installed / "writing" / "hooks" / "check.py", "print('v2')\n")
        a.sync()
        engine, _report = b.sync()
        self.assert_held_alerts_wait(engine, {"incoming"})
        # An alert about something broken is not marked.
        alert = Alerts(b.layout).raise_("tests:writing/check", "The installed hook writing/check fails its tests.", "agent-kit-sync test")
        self.assertFalse(dispatch.waits_for_user(alert))

    def test_a_waiting_alert_is_refreshed_as_waiting_and_a_failure_with_the_same_key_is_not(self):
        alerts = Alerts(self.machine("a").layout)
        alerts.raise_("tool-update", "A version is available.", "agent-kit-sync update --apply", waiting=True)
        self.assertTrue(alerts.open()[0]["waiting"])
        alerts.raise_("tool-update", "An update failed its self-test.", "agent-kit-sync status")
        self.assertEqual(len(alerts.open()), 1)
        self.assertNotIn("waiting", alerts.open()[0])


class NotificationTests(TwoMachines):
    def run_sync(self, machine, outcome, register=None):
        args = SimpleNamespace(offline=True, quiet_wait=False, background=True)
        with machine.env(), mock.patch("agent_kit_sync.selfupdate.update", return_value=outcome), mock.patch("agent_kit_sync.register.register", **(register or {"return_value": {}})), \
                mock.patch("agent_kit_sync.codex_trust.settle"), mock.patch("agent_kit_sync.notify.notify") as notify:
            cli._one_run(args, machine.layout)
        return notify

    def test_a_held_change_and_an_available_update_raise_no_desktop_notification(self):
        self.standard_config()
        a = self.machine("a", policy=ASK)
        self.assertFalse(self.run_sync(a, ("current", "x")).called)
        self.assertTrue(Alerts(a.layout).open())  # The held changes are still there to see.
        held = self.run_sync(self.machine("b", policy=ASK), ("held", "9.9.9"))
        self.assertFalse(held.called)

    def test_a_broken_thing_still_raises_a_desktop_notification(self):
        self.standard_config()
        a = self.machine("a", policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push"})
        notify = self.run_sync(a, ("current", "x"), register={"side_effect": ValueError("settings.json is not valid")})
        self.assertEqual(notify.call_count, 1)
        self.assertIn("could not register its hooks", notify.call_args[0][1])
        self.assertFalse(next(x for x in Alerts(a.layout).open() if x["key"] == "register").get("waiting"))

    def test_the_update_alert_stays_in_status_while_waiting(self):
        self.standard_config()
        a = self.machine("a", policy=ASK)
        self.run_sync(a, ("held", "9.9.9"))
        alert = next(x for x in Alerts(a.layout).open() if x["key"] == "tool-update")
        self.assertTrue(alert["waiting"])
        self.assertIn("9.9.9", alert["message"])
