"""[[project_mirrors]]: generated copies of a repository's own subagents and skills, pushed to its primary branch.

Every repository here is a local bare repository in a temporary folder. The one thing faked is what `origin` names, since a
local path names no GitHub repository.
"""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import IDENTITY, git
from test_project_sections import Case
from agent_kit_sync import gitops, kiro_agents, mirrors, project_skills, toml
from agent_kit_sync.cli import main
from agent_kit_sync.model import ConfigError, load_module
from agent_kit_sync.project_scope import resolved_path


MANIFEST = ('[[project_mirrors]]\nname = "copies"\nrepositories = ["example-owner/sample-app"]\nkinds = ["agents", "skills"]\n')
AGENT = "---\nname: reviewer\ndescription: Review a change\ntools: Read, Grep, Bash\nmodel: opus\n---\nLook at the change.\n"
EDITOR = "---\nname: fixer\ndescription: >\n  Fix a change\n  and test it\ntools: [Read, Edit, Bash]\n---\nFix it.\n"
SKILL = "---\nname: deploy\ndescription: Deploy the app\n---\nRun the script.\n"
PROJECT = {".claude/agents/reviewer.md": AGENT, ".claude/skills/deploy/SKILL.md": SKILL, ".claude/skills/deploy/run.sh": "#!/bin/sh\necho ok\n",
           "README.md": "Sample.\n"}


def fake_origin(root):
    return "example-owner/" + Path(root).name


class MirrorCase(Case):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(project_skills, "_origin", fake_origin)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bare = self.tmp / "project.git"
        git(None, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.dev = self.tmp / "dev"
        git(None, "clone", "-q", str(self.bare), str(self.dev))
        self.publish(PROJECT)
        git(self.dev, "update-index", "--chmod=+x", ".claude/skills/deploy/run.sh")
        git(self.dev, "commit", "-q", "-m", "mark the script executable")
        git(self.dev, "push", "-q", "origin", "HEAD:main")

    def publish(self, files, message="change the project"):
        """Commit `files` (None deletes) on the project's primary branch, as another developer would."""
        if gitops.run(self.dev, "ls-remote", "--heads", "origin", "main").stdout:
            git(self.dev, "pull", "-q", "--rebase", "origin", "main")
        for rel, text in files.items():
            path = self.dev / rel
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text.encode("utf-8"))
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", message)
        git(self.dev, "push", "-q", "origin", "HEAD:main")

    def setup_mirror(self, manifest=MANIFEST, name="a", apps=("claude",), start=True, approve=True, **kwargs):
        """A computer with a clone of the project. `start` seeds the config repo; `approve` does what `mirrors --start` records."""
        if start:
            self.start(manifest)
        machine = self.machine_with(name, apps=apps, **kwargs)
        repo = machine.path("Projects", "sample-app")
        git(None, "clone", "-q", str(self.bare), str(repo))
        if approve:
            machine.layout.state.mkdir(parents=True, exist_ok=True)
            (machine.layout.state / "mirrors.json").write_text('{"example-owner/sample-app": {"start": true}}', encoding="utf-8")
        return machine, resolved_path(repo)

    def files(self):
        out = git(self.bare, "ls-tree", "-r", "--name-only", "main")
        return set(out.split())

    def show(self, path):
        return git(self.bare, "show", "main:" + path)

    def head(self):
        return git(self.bare, "rev-parse", "main").strip()

    def manifest(self):
        return json.loads(self.show(mirrors.MANIFEST))["files"]

    def clean(self, engine):
        self.assertEqual([a["message"] for a in engine.alerts.open()], [])

    def status(self, machine):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            main(["status"])
        return out.getvalue()

    def state(self, machine):
        return mirrors.load_state(machine.layout)["example-owner/sample-app"]


GENERATED = {".codex/agents/reviewer.toml", ".agents/agents/reviewer.md", ".kiro/agents/reviewer.json", ".agents/skills/deploy/SKILL.md",
             ".agents/skills/deploy/run.sh"}


class ParsingTests(MirrorCase):
    def load(self, text):
        folder = self.tmp / "module"
        folder.mkdir(exist_ok=True)
        (folder / "module.toml").write_text(text, encoding="utf-8")
        return load_module(folder, "sample-rules", local=True)

    def test_table(self):
        item, = self.load(MANIFEST).items
        self.assertEqual((item.kind, item.name, item.table), ("mirror", "copies", "project_mirrors"))
        spec = mirrors.spec_for(self.load(MANIFEST), item)
        self.assertEqual((spec.skip_marker, spec.trailers), ("[skip ci]", ()))

    def test_refusals(self):
        for text, words in (
            (MANIFEST.replace('kinds = ["agents", "skills"]', 'kinds = ["hooks"]'), "kinds"),
            (MANIFEST.replace('repositories = ["example-owner/sample-app"]\n', ""), "repositories"),
            (MANIFEST + 'exclude = ["vim:agents/x"]\n', "exclude"),
            (MANIFEST + 'exclude = ["reviewer"]\n', "exclude"),
            (MANIFEST + 'commit_trailers = ["Co-Authored-By: A <a@example.com>"]\n', "Co-Authored-By"),
            (MANIFEST + 'commit_trailers = ["one\\ntwo"]\n', "single lines"),
            (MANIFEST + 'apps = ["claude"]\n', "apps"),
        ):
            with self.assertRaisesRegex(ConfigError, words):
                self.load(text)


class KiroTargetTests(MirrorCase):
    APPS = 'apps = ["claude", "codex", "antigravity", "kiro"]\n'
    COPY = ".kiro/agents/reviewer.json"

    def blob(self, path):
        return gitops.run(self.bare, "cat-file", "blob", "main:" + path).stdout

    def test_the_copy_is_the_converters_output_and_the_manifest_matches(self):
        source = ("---\nname: reviewer\ndescription: Review a change\ntools: Read, Grep, Bash, Edit\ndisallowedTools: Write\n"
                  "permissionMode: plan\n---\nLook at the change.\n")
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        self.publish({".claude/agents/reviewer.md": source})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(self.blob(self.COPY), kiro_agents.render_plain_agent_kiro(source).encode("utf-8"))
        entry = self.manifest()[self.COPY]
        self.assertEqual(entry["source"], ".claude/agents/reviewer.md")
        self.assertEqual(entry["source_hash"], mirrors.sha256(self.blob(".claude/agents/reviewer.md")))
        self.assertEqual(entry["copy_hash"], mirrors.sha256(self.blob(self.COPY)))

    def dry_run(self, machine):
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            self.assertEqual(main(["mirrors", "--dry-run"]), 0)
        return out.getvalue()

    def test_a_definition_kiro_refuses_loses_only_its_kiro_copy(self):
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        machine.sync()
        self.assertIn(self.COPY, self.files())
        antigravity = self.blob(".agents/agents/reviewer.md")
        refused = AGENT.replace("model: opus\n", "disallowedTools: Frobnicate\n")
        self.publish({".claude/agents/reviewer.md": refused, ".claude/agents/fixer.md": EDITOR})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertNotIn(self.COPY, self.files())
        self.assertNotIn(self.COPY, self.manifest())
        self.assertIn(".kiro/agents/fixer.json", self.files())
        self.assertEqual(self.blob(".agents/agents/reviewer.md"), antigravity)
        self.assertIn("agents/reviewer: no copy for kiro: disallowedTools holds 'Frobnicate', which is not a tool name",
                      self.dry_run(machine))

    def test_a_definition_with_hooks_gets_no_copy_for_any_app(self):
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        machine.sync()
        self.publish({".claude/agents/reviewer.md": AGENT.replace("model: opus\n", "hooks:\n  PreToolUse: []\n")})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertFalse([path for path in self.files() if "/agents/reviewer." in path and not path.startswith(".claude/")])
        self.assertIn("agents/reviewer: no copy for kiro: its header sets hooks", self.dry_run(machine))

    def test_a_markdown_agent_written_by_hand_for_kiro_keeps_the_copy_away(self):
        self.publish({".kiro/agents/reviewer.md": "by hand\n", ".claude/agents/fixer.md": EDITOR})
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertNotIn(self.COPY, self.files())
        self.assertNotIn(self.COPY, self.manifest())
        self.assertIn(".kiro/agents/fixer.json", self.files())
        self.assertEqual(self.show(".kiro/agents/reviewer.md"), "by hand\n")

    def test_a_copy_is_removed_when_a_hand_written_markdown_agent_appears(self):
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        machine.sync()
        self.assertIn(self.COPY, self.files())
        self.publish({".kiro/agents/reviewer.md": "by hand\n"})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertNotIn(self.COPY, self.files())
        self.assertNotIn(self.COPY, self.manifest())
        self.assertIn(".kiro/agents/reviewer.md", self.files())

    def test_removing_kiro_from_the_apps_removes_its_copies(self):
        machine, _repo = self.setup_mirror(self.APPS + MANIFEST)
        machine.sync()
        self.assertIn(self.COPY, self.files())
        self.change(self.APPS.replace(', "kiro"', "") + MANIFEST)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertFalse([path for path in self.files() if path.startswith(".kiro/")])
        self.assertFalse([path for path in self.manifest() if path.startswith(".kiro/")])
        self.assertIn(".codex/agents/reviewer.toml", self.files())


class SyncTests(MirrorCase):
    def test_copies_are_generated_committed_and_pushed(self):
        machine, _repo = self.setup_mirror(MANIFEST + 'commit_trailers = ["Changelog: none"]\n')
        before = self.head()
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        self.assertNotIn(".cursor/agents/reviewer.md", self.files())   # Cursor reads Claude Code's folder.
        codex = toml.loads(self.show(".codex/agents/reviewer.toml"))
        self.assertEqual(codex, {"name": "reviewer", "description": "Review a change", "sandbox_mode": "read-only", "developer_instructions": "Look at the change.\n"})
        antigravity = self.show(".agents/agents/reviewer.md")
        self.assertIn("subagent: true\nmainAgent: false\ntools: [view_file, read_file, grep_search, run_command]\n", antigravity)
        self.assertNotIn("model", antigravity)
        self.assertEqual(self.show(".agents/skills/deploy/SKILL.md"), SKILL)
        self.assertIn("100755", git(self.bare, "ls-tree", "main", ".agents/skills/deploy/run.sh"))
        entry = self.manifest()[".agents/skills/deploy/SKILL.md"]
        self.assertEqual(entry["source"], ".claude/skills/deploy/SKILL.md")
        self.assertEqual(entry["source_hash"], entry["copy_hash"])
        raw = self.show(mirrors.MANIFEST)
        self.assertTrue(raw.endswith("}\n"))
        self.assertEqual(list(json.loads(raw)["files"]), sorted(json.loads(raw)["files"]))
        message = git(self.bare, "log", "-1", "--format=%an <%ae>%n%B", "main")
        self.assertTrue(message.startswith(f"{IDENTITY['name']} <{IDENTITY['email']}>\nUpdate app copies of agents/reviewer, skills/deploy\n"), message)
        self.assertTrue(message.rstrip().endswith("[skip ci]\n\nChangelog: none"), message)
        self.assertNotIn("Co-Authored", message)
        self.assertEqual(git(self.bare, "rev-list", "--count", f"{before}..main").strip(), "1")
        status = self.status(machine)
        self.assertIn("5 generated file(s) on main", status)
        self.assertIn("copy: .codex/agents/reviewer.toml", status)

    def test_an_editing_agent_gets_a_writing_sandbox_and_a_folded_description(self):
        machine, _repo = self.setup_mirror()
        self.publish({".claude/agents/fixer.md": EDITOR})
        machine.sync()
        codex = toml.loads(self.show(".codex/agents/fixer.toml"))
        self.assertEqual((codex["sandbox_mode"], codex["description"]), ("workspace-write", "Fix a change and test it"))

    def test_the_users_checkout_is_left_byte_for_byte_alone(self):
        machine, repo = self.setup_mirror()
        git(repo, "checkout", "-q", "-b", "feature")
        (repo / "README.md").write_bytes(b"Changed.\n")
        (repo / "staged.txt").write_bytes(b"staged\n")
        git(repo, "add", "staged.txt")
        (repo / "untracked.txt").write_bytes(b"new\n")

        def snapshot():
            found = {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file() and p.relative_to(repo).parts[0] != ".git"}
            found["index"] = (repo / ".git" / "index").read_bytes()
            found["head"] = (repo / ".git" / "HEAD").read_bytes()
            found["branches"] = git(repo, "for-each-ref", "refs/heads").encode()
            return found

        before = snapshot()
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        self.assertEqual(snapshot(), before)
        self.assertEqual(list(machine.layout.state.glob("mirror-index-*")), [])

    def test_an_unchanged_repository_starts_no_fetch_and_no_commit(self):
        machine, _repo = self.setup_mirror()
        machine.sync()
        head = self.head()
        real = gitops.run
        seen = []

        def watch(repo, *args, **kwargs):
            if repo is not None and Path(repo).name == "sample-app":
                seen.append(args)
            return real(repo, *args, **kwargs)

        with mock.patch.object(gitops, "run", watch), machine.env():
            from agent_kit_sync.engine import Engine
            engine = Engine(machine.layout)
            engine.throttle_fetch = True   # Within a minute of the last fetch.
            engine.run()
        words = [word for args in seen for word in args]
        for command in ("fetch", "push", "commit-tree", "read-tree", "hash-object", "cat-file"):
            self.assertNotIn(command, words)
        seen.clear()
        with mock.patch.object(gitops, "run", watch):
            machine.sync()
        words = [word for args in seen for word in args]
        self.assertIn("fetch", words)
        for command in ("push", "commit-tree", "read-tree", "hash-object", "cat-file"):
            self.assertNotIn(command, words)
        self.assertEqual(self.head(), head)

    def test_an_edited_copy_is_left_alone_and_leaves_the_manifest(self):
        machine, _repo = self.setup_mirror()
        machine.sync()
        self.publish({".agents/agents/reviewer.md": "mine\n", ".claude/agents/reviewer.md": AGENT.replace("Look at", "Read all of")})
        engine, _report = machine.sync()
        self.assertEqual(self.show(".agents/agents/reviewer.md"), "mine\n")
        self.assertNotIn(".agents/agents/reviewer.md", self.manifest())
        self.assertIn("Read all of", self.show(".codex/agents/reviewer.toml"))
        key = "mirror-edited:example-owner/sample-app:.agents/agents/reviewer.md"
        self.assertEqual(self.alerts(engine), [key])
        self.publish({".claude/agents/reviewer.md": None})
        engine, _report = machine.sync()
        self.assertEqual(self.alerts(engine), [key])
        self.assertEqual(self.show(".agents/agents/reviewer.md"), "mine\n")

    def test_editing_a_generated_skill_releases_the_folder_without_deleting_it(self):
        machine, _repo = self.setup_mirror()
        machine.sync()
        self.publish({".agents/skills/deploy/SKILL.md": SKILL + "Mine.\n"})
        machine.sync()
        self.assertIn(".agents/skills/deploy/run.sh", self.files())
        self.assertIn("Mine.", self.show(".agents/skills/deploy/SKILL.md"))
        self.assertFalse([path for path in self.manifest() if path.startswith(".agents/skills/")])

    def test_a_deleted_source_takes_its_unedited_copies_only(self):
        machine, _repo = self.setup_mirror()
        machine.sync()
        self.publish({".agents/skills/deploy/notes.txt": "mine\n"})
        self.publish({".claude/agents/reviewer.md": None, ".claude/skills/deploy/SKILL.md": None, ".claude/skills/deploy/run.sh": None})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(self.files(), {"README.md", ".agents/skills/deploy/notes.txt", mirrors.MANIFEST})   # The manifest stays: it says the mirror is started.

    def test_files_it_did_not_write_and_excluded_items_are_left_out(self):
        manifest = MANIFEST + 'exclude = ["codex:agents/reviewer", "kiro:agents/reviewer", "skills/deploy"]\n'
        machine, _repo = self.setup_mirror(manifest)
        self.publish({".agents/agents/reviewer.md": "by hand\n", ".codex/agents/only-toml.toml": 'name = "only-toml"\n'})
        head = self.head()
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(self.head(), head)   # Claude has it, Antigravity has a hand-made one, Codex and Kiro are excluded.
        self.assertIn("skipped agents/only-toml: it is written only as a Codex TOML file", self.status(machine))

    def test_cursor_gets_a_copy_only_when_neither_claude_nor_codex_has_one(self):
        machine, _repo = self.setup_mirror('apps = ["cursor", "antigravity"]\n' + MANIFEST, apps=("cursor",))
        self.publish({".agents/agents/helper.md": "---\nname: helper\ndescription: Help\nsubagent: true\ntools: [view_file, run_command]\n---\nHelp.\n",
                      ".claude/agents/reviewer.md": AGENT})
        machine.sync()
        self.assertIn("readonly: true", self.show(".cursor/agents/helper.md"))
        self.assertNotIn(".cursor/agents/reviewer.md", self.files())

    def test_a_tool_without_a_claude_name_gives_no_claude_copy(self):
        machine, _repo = self.setup_mirror()
        self.publish({".agents/agents/helper.md": "---\nname: helper\ndescription: Help\ntools: [view_file, generate_image]\n---\nHelp.\n"})
        machine.sync()
        self.assertNotIn(".claude/agents/helper.md", self.files())
        self.assertIn("no copy for claude", self.status(machine))

    def test_two_computers_at_once_converge_on_one_commit(self):
        first, _ = self.setup_mirror()
        second, _ = self.setup_mirror(name="b", apps=("codex",), start=False)
        before = self.head()
        real = mirrors.push

        def lose(root, commit, primary, options=()):
            with mock.patch.object(mirrors, "push", real):
                engine, _report = first.sync()     # The other computer lands first.
                self.clean(engine)
            with second.env():
                outcome = real(root, commit, primary)
            self.assertEqual(outcome[0], "behind")
            return outcome

        with mock.patch.object(mirrors, "push", lose):
            engine, _report = second.sync()
        self.clean(engine)
        self.assertEqual(git(self.bare, "rev-list", "--count", f"{before}..main").strip(), "1")
        self.assertEqual(sorted(self.manifest()), self.state(second)["copies"])
        head = self.head()
        first.sync()
        second.sync()
        self.assertEqual(self.head(), head)

    def test_three_lost_races_stop_without_an_alert(self):
        machine, _repo = self.setup_mirror()
        with mock.patch.object(mirrors, "push", return_value=("behind", "")) as pushed:
            engine, _report = machine.sync()
        self.assertEqual(pushed.call_count, 3)
        self.clean(engine)
        self.assertIn("other pushes kept landing first", self.status(machine))
        self.assertIn("0 generated file(s)", self.status(machine))

    def refusal(self, machine):
        head = self.head()
        engine, _report = machine.sync()
        self.assertEqual(self.alerts(engine), ["mirror:example-owner/sample-app"])
        self.assertEqual(self.head(), head)
        with mock.patch.object(mirrors, "push", side_effect=AssertionError("pushed again")):
            engine, _report = machine.sync()
        self.assertEqual(self.alerts(engine), ["mirror:example-owner/sample-app"])
        self.assertIn("refused:", self.status(machine))
        return head

    def hook(self, git_dir, name, text):
        path = git_dir / "hooks" / name
        path.write_bytes(text.encode("utf-8"))
        path.chmod(0o755)
        return path

    def test_a_refusing_pre_push_hook_is_obeyed_until_repair(self):
        machine, repo = self.setup_mirror()
        hook = self.hook(repo / ".git", "pre-push", "#!/bin/sh\necho 'checks failed for https://someone:secret@example.com/x' >&2\nexit 1\n")
        head = self.refusal(machine)
        self.assertNotIn("secret", self.status(machine) + (machine.layout.state / "alerts.json").read_text(encoding="utf-8"))
        hook.unlink()
        machine.sync()
        self.assertEqual(self.head(), head)   # Still waiting for a change or for repair.
        mirrors.unblock(machine.layout)
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertNotEqual(self.head(), head)

    def test_a_refusing_server_is_tried_again_when_the_sources_change(self):
        machine, _repo = self.setup_mirror()
        hook = self.hook(self.bare, "pre-receive", "#!/bin/sh\necho 'protected branch' >&2\nexit 1\n")
        head = self.refusal(machine)
        hook.unlink()
        self.publish({".claude/agents/reviewer.md": AGENT.replace("Look", "Read")})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertIn(".codex/agents/reviewer.toml", self.files())
        self.assertNotEqual(self.head(), head)

    def test_offline_is_quiet_and_changes_nothing(self):
        machine, repo = self.setup_mirror()
        git(repo, "remote", "set-url", "origin", "http://127.0.0.1:1/sample-app.git")
        engine, report = machine.sync()
        self.clean(engine)
        self.assertFalse(report.errors)
        self.assertIn("could not fetch, as when offline", self.status(machine))

    def test_the_repository_identity_wins_and_none_is_never_invented(self):
        machine, repo = self.setup_mirror()
        data = machine.machine_data()
        data["git_identity"] = {}
        machine.write_machine(data)
        head = self.head()
        engine, _report = machine.sync()
        self.assertEqual(self.alerts(engine), ["mirror:example-owner/sample-app"])
        self.assertEqual(self.head(), head)
        git(repo, "config", "user.name", "Repo Author")
        git(repo, "config", "user.email", "repo@example.com")
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertEqual(git(self.bare, "log", "-1", "--format=%an %ce", "main").strip(), "Repo Author repo@example.com")

    def test_a_new_mirror_waits_for_approval_and_disable_keeps_the_files(self):
        machine, _repo = self.setup_mirror(policy={"new_items": "ask-code", "code_changes": "ask", "other_changes": "apply", "outgoing": "push"})
        head = self.head()
        engine, report = machine.sync()
        self.assertEqual(self.head(), head)
        self.assertEqual(len(report.held), 1)
        self.assertIn("no sync pushes its copies", self.status(machine))
        with machine.env(), redirect_stdout(io.StringIO()):
            main(["held", "resolve", report.held[0], "apply"])
        machine.sync()
        self.assertLessEqual(GENERATED, self.files())
        data = machine.machine_data()
        data["overrides"] = {"sample-rules/copies": {"kind": "disable"}}
        machine.write_machine(data)
        head = self.head()
        self.publish({".claude/agents/reviewer.md": None})
        engine, _report = machine.sync()
        self.clean(engine)
        self.assertLessEqual(GENERATED, self.files())
        self.assertEqual(mirrors.load_state(machine.layout), {})

    def test_dry_run_prints_the_commit_and_writes_nothing(self):
        machine, repo = self.setup_mirror()
        with mock.patch.object(mirrors, "run"):
            machine.sync()
        objects = sorted(p.name for p in (repo / ".git" / "objects").rglob("*"))
        head = self.head()
        out = io.StringIO()
        with machine.env(), redirect_stdout(out):
            self.assertEqual(main(["mirrors", "--dry-run"]), 0)
        text = out.getvalue()
        self.assertIn("Update app copies of agents/reviewer, skills/deploy", text)
        self.assertIn("--- .codex/agents/reviewer.toml: add (mode 100644)", text)
        self.assertIn('+sandbox_mode = "read-only"', text)
        self.assertEqual(self.head(), head)
        self.assertEqual(sorted(p.name for p in (repo / ".git" / "objects").rglob("*")), objects)


class ComputeTests(unittest.TestCase):
    SPEC = mirrors.Spec("m/c", ("example-owner/sample-app",), ("agents", "skills"), (), (), "[skip ci]", ("claude", "codex"))

    def compute(self, contents, spec=None):
        files = {path: ("100644", path) for path in contents}
        return mirrors.compute([spec or self.SPEC], files, lambda ident: contents[ident])

    def test_a_manifest_cannot_reach_outside_the_app_folders(self):
        data = b"code\n"
        entry = {"mirror": "m/c", "source": "x", "source_hash": "", "copy_hash": mirrors.sha256(data)}
        for path in ("src/main.py", ".claude/settings.json", ".claude/skills/../x/y", ".github/workflows/a.yml"):
            result = self.compute({mirrors.MANIFEST: mirrors.manifest_bytes({path: entry}), path: data})
            self.assertEqual(result.changes, {}, path)

    def test_a_newer_manifest_is_left_alone(self):
        result = self.compute({mirrors.MANIFEST: json.dumps({"version": 99, "files": {}}).encode(), ".claude/agents/a.md": AGENT.encode()})
        self.assertIn("newer", result.problem)
        self.assertEqual(result.changes, {})

    def test_a_name_that_differs_only_in_case_is_not_written(self):
        result = self.compute({".claude/skills/Deploy/SKILL.md": SKILL.encode(), ".agents/skills/deploy/notes": b"x"})
        self.assertEqual(result.added, [])

    def test_the_same_input_gives_the_same_bytes_and_then_nothing(self):
        contents = {".claude/agents/reviewer.md": AGENT.replace("\n", "\r\n").encode()}
        first, second = self.compute(contents), self.compute(dict(contents))
        self.assertEqual((first.changes, first.manifest), (second.changes, second.manifest))
        after = dict(contents, **{path: change[2] for path, change in first.changes.items()})
        after[mirrors.MANIFEST] = first.manifest
        again = self.compute(after)
        self.assertEqual((again.changes, again.manifest), ({}, None))

    def test_credentials_are_removed_from_messages(self):
        text = mirrors.redact("fatal: https://user:pa55@example.com/r.git and ghp_" + "a" * 36)
        self.assertNotIn("pa55", text)
        self.assertNotIn("ghp_a", text)


if __name__ == "__main__":
    unittest.main()
