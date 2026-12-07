"""Every item of a module has its own name, whatever its kind."""

from __future__ import annotations

import unittest

from support import TwoMachines  # noqa: F401  (also puts the repository on sys.path)
from agent_kit_sync.model import ConfigError, load_module

ASK = {"new_items": "ask", "code_changes": "ask", "other_changes": "ask", "outgoing": "push"}
SHARED = (
    '[[sections]]\nname = "x"\nfile = "s.md"\n\n'
    '[[hooks]]\nname = "x"\nfile = "hooks/x.py"\nevents = ["stop"]\ntests = ["hooks/test_x.py"]\n'
)


class ItemNameTests(TwoMachines):
    def seed_shared(self):
        self.seed_files({
            "kit.toml": 'format = 1\n\n[[modules]]\nname = "m"\n',
            "modules/m/module.toml": SHARED,
            "modules/m/s.md": "Hello.\n",
            "modules/m/hooks/x.py": "import sys\nsys.exit(0)\n",
            "modules/m/hooks/test_x.py": "import sys\nsys.exit(0)\n",
        })

    def test_a_section_and_a_hook_cannot_share_a_name(self):
        self.seed_shared()
        with self.assertRaises(ConfigError) as caught:
            load_module(self.seed / "modules" / "m", "m", False)
        self.assertIn("a section and a hook are both named x", str(caught.exception))

    def test_names_that_differ_only_in_case_collide_across_kinds(self):
        self.seed_shared()
        (self.seed / "modules/m/module.toml").write_text(SHARED.replace('name = "x"\nfile = "hooks', 'name = "X"\nfile = "hooks'), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_module(self.seed / "modules" / "m", "m", False)

    def test_a_module_whose_items_are_named_apart_loads(self):
        self.seed_shared()
        (self.seed / "modules/m/module.toml").write_text(SHARED.replace('name = "x"\nfile = "hooks', 'name = "x-guard"\nfile = "hooks'), encoding="utf-8")
        self.assertEqual([item.key for item in load_module(self.seed / "modules" / "m", "m", False).items], ["m/x", "m/x-guard"])

    def test_a_shared_name_is_reported_and_never_held_again_and_again(self):
        """Before, `held resolve ID apply` approved only the first item with the name, so the other was held again under a new ID at every sync."""
        self.seed_shared()
        machine = self.machine("a", policy=ASK)
        for _round in range(3):
            engine, report = machine.sync()
            self.assertEqual(engine.held.all(), [])
            self.assertTrue(any("a section and a hook are both named x" in error for error in report.errors), report.errors)
        self.assertFalse(machine.layout.installed.joinpath("m").exists())


if __name__ == "__main__":
    unittest.main()
