"""Project skill copies remain local output and preserve user-owned files."""

import subprocess
from pathlib import Path
from unittest import mock

from support import git
from test_project_sections import Case
from agent_kit_sync import gitops, processes
from agent_kit_sync.engine import Engine
from agent_kit_sync.fsutil import sha256


MANIFEST = ('[[project_skills]]\nname = "example"\ndir = "skills/example"\n'
            'repositories = ["example-owner/sample-app"]\n')
SOURCE = "modules/sample-rules/skills/example/SKILL.md"


class ProjectSkillSyncTests(Case):
    def setup_skill(self):
        self.start(MANIFEST, extra={SOURCE: "source\n"})
        machine = self.machine_with(apps=("codex",))
        repo = self.repo(machine, "sample-app")
        git(repo, "remote", "add", "origin", "https://github.com/example-owner/sample-app.git")
        return machine, repo, repo / ".agents" / "skills" / "example" / "SKILL.md"

    def stalled(self, *words):
        """The project checks Git runs with one of these words never answer; every other command does."""
        real = processes.run

        def run(cmd, *args, **kwargs):
            if cmd[0] == "git" and any(word in cmd for word in words) and (":(literal).agents" in cmd or "check-ignore" in cmd):
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return real(cmd, *args, **kwargs)

        return mock.patch.object(gitops.processes, "run", run)

    def unchecked(self, engine, path):
        """The message of the one open alert, which says Git could not check `path`."""
        messages = [a["message"] for a in engine.alerts.open()]
        self.assertEqual(len(messages), 1, messages)
        self.assertIn(f"agent-kit-sync left {path} alone because Git could not check it: ", messages[0])
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds in ", messages[0])
        self.assertIn("The next sync tries again.", messages[0])
        self.assertNotIn("Fix the destination", messages[0])
        self.assertNotIn("Check the destination", messages[0])

    def test_git_that_cannot_list_tracked_files_is_reported_and_tried_again(self):
        for words in (("ls-files",), ("ls-tree",)):
            with self.subTest(words=words):
                machine, _repo, path = self.setup_skill() if words == ("ls-files",) else (machine, _repo, path)
                if path.exists():
                    path.unlink()
                with self.stalled(*words):
                    engine, _report = machine.sync()
                self.assertFalse(path.exists())
                self.unchecked(engine, path)
                engine, _report = machine.sync()
                self.assertEqual(path.read_text(encoding="utf-8"), "source\n")
                self.assertEqual(engine.alerts.open(), [])

    def test_git_that_cannot_check_ignore_rules_is_reported_and_tried_again(self):
        machine, repo, path = self.setup_skill()
        with self.stalled("check-ignore"):
            engine, _report = machine.sync()
        self.assertFalse(path.exists())
        self.unchecked(engine, path)
        engine, _report = machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "source\n")
        self.assertEqual(engine.alerts.open(), [])
        # An installed copy is checked again when what decides Git's ignore rules changed.
        with (repo / ".git" / "info" / "exclude").open("ab") as exclude:
            exclude.write(b"# changed\n")
        with self.stalled("check-ignore"):
            engine, _report = machine.sync()
        messages = [a["message"] for a in engine.alerts.open()]
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("could not check whether Git still ignores it: ", messages[0])
        self.assertIn(f"timed out after {gitops.LOCAL_TIMEOUT} seconds in ", messages[0])
        engine, _report = machine.sync()
        self.assertEqual(engine.alerts.open(), [])

    def test_git_that_cannot_check_a_retired_copy_keeps_it_until_it_can(self):
        machine, _repo, path = self.setup_skill()
        machine.sync()
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/example": {"kind": "disable"}}
        machine.write_machine(data)
        with self.stalled("ls-files"):
            engine, _report = machine.sync()
        self.assertTrue(path.exists())
        self.unchecked(engine, path)
        engine, _report = machine.sync()
        self.assertFalse(path.exists())
        self.assertEqual(engine.alerts.open(), [])

    def test_sync_succeeds_with_ambient_git_config_env(self):
        import os
        from unittest import mock
        machine, _repo, path = self.setup_skill()
        with mock.patch.dict(os.environ, {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.quotePath",
            "GIT_CONFIG_VALUE_0": "false",
        }):
            engine, _report = machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "source\n")
        self.assertEqual(engine.alerts.open(), [])

    def test_install_edit_missing_and_retirement(self):
        machine, repo, path = self.setup_skill()
        machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "source\n")
        self.assertFalse((machine.home / ".agents" / "skills" / "example").exists())
        self.assertIn(b"/.agents/skills/example/SKILL.md", (repo / ".git" / "info" / "exclude").read_bytes())
        entry = next(e for e in self.index(machine)["copies"].values() if e.get("project_root"))
        self.assertEqual(Path(entry["project_root"]), repo)
        path.write_text("private edit\n", encoding="utf-8")
        engine, report = machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "private edit\n")
        self.assertTrue(any(a["key"].startswith("project-skill:") for a in engine.alerts.open()))
        self.assertEqual(report.edits, [])
        path.unlink()
        machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "source\n")
        git(repo, "remote", "set-url", "origin", "https://github.com/example-owner/other.git")
        machine.sync()
        self.assertFalse(path.exists())

    def test_unmanaged_identical_and_edited_retired_copy_are_preserved(self):
        machine, repo, path = self.setup_skill()
        path.parent.mkdir(parents=True)
        path.write_text("source\n", encoding="utf-8")
        machine.sync()
        self.assertFalse(any(e.get("project_root") for e in self.index(machine)["copies"].values()))
        path.unlink()
        machine.sync()
        path.write_text("private edit\n", encoding="utf-8")
        git(repo, "remote", "set-url", "origin", "https://github.com/example-owner/other.git")
        machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "private edit\n")

    def test_untracked_additions_do_not_enter_the_config(self):
        machine, repo, path = self.setup_skill()
        machine.sync()
        (path.parent / "notes.txt").write_text("private\n", encoding="utf-8")
        machine.sync()
        self.assertFalse((machine.layout.config / "modules" / "sample-rules" / "skills" / "example" / "notes.txt").exists())

    def test_disable_retires_owned_copy_and_undo_does_not_restore_into_checkout(self):
        machine, repo, path = self.setup_skill()
        machine.sync()
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/example": {"kind": "disable"}}
        machine.write_machine(data)
        machine.sync()
        self.assertFalse(path.exists())
        self.assertEqual(self.run_cli(machine, "undo", "--yes"), 0)
        self.assertFalse(path.exists())

    def test_tracked_file_is_never_adopted_or_removed(self):
        machine, repo, path = self.setup_skill()
        path.parent.mkdir(parents=True)
        path.write_text("tracked\n", encoding="utf-8")
        git(repo, "add", ".agents/skills/example/SKILL.md")
        git(repo, "commit", "-q", "-m", "Add skill")
        machine.sync()
        self.assertEqual(path.read_text(encoding="utf-8"), "tracked\n")
        self.assertFalse(any(e.get("project_root") for e in self.index(machine)["copies"].values()))

    def test_recovery_adopts_interrupted_update_only_when_the_old_copy_was_owned(self):
        machine, repo, path = self.setup_skill()
        machine.sync()
        with machine.env():
            engine = Engine(machine.layout)
            key, old = next((k, e) for k, e in engine.index.copies.items() if e.get("project_root"))
            updated = dict(old, hash=sha256(b"updated\n"))
            journal = {"path": str(path), "hash": updated["hash"], "copy_key": key,
                       "index": updated, "rendered": True, "previous_hash": old["hash"]}
            engine.journal.begin([journal])
            path.write_bytes(b"updated\n")
            engine.recover()
            self.assertEqual(engine.index.copies[key]["hash"], updated["hash"])
            self.assertEqual(engine.index.rendered(key), b"updated\n")

            engine.index.drop_copy(key)
            engine.journal.begin([journal])
            engine.recover()
            self.assertNotIn(key, engine.index.copies)
            self.assertEqual(path.read_bytes(), b"updated\n")
            self.assertTrue(any(a["key"] == f"project-skill:{key}" for a in engine.alerts.open()))

    def test_uninstall_removes_unchanged_copy_and_keeps_unmanaged_neighbor(self):
        machine, repo, path = self.setup_skill()
        machine.sync()
        neighbor = path.parent / "notes.txt"
        neighbor.write_text("keep\n", encoding="utf-8")
        self.assertEqual(git(repo, "status", "--porcelain", "-uall").splitlines(), ["?? .agents/skills/example/notes.txt"])
        self.assertEqual(self.run_cli(machine, "uninstall", "--yes", "--without-sync"), 0)
        self.assertFalse(path.exists())
        self.assertEqual(neighbor.read_text(encoding="utf-8"), "keep\n")
        self.assertIn("?? .agents/skills/example/notes.txt", git(repo, "status", "--porcelain", "-uall"))
