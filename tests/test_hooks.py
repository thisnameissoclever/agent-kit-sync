"""The dispatcher, hook registration, and the launcher, run as an agent app would run them."""

import json
import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, TwoMachines, git, remove_tree
from agent_kit_sync import processes
from agent_kit_sync import dispatch


HOOK_MODULE = """
    description = "Guards"

    [[hooks]]
    name = "no-rm"
    file = "hooks/no_rm.py"
    tests = ["tests/test_pass.py"]
    events = ["pre_tool_use"]
    tools = ["shell"]
    exclude_tools = ["read", "search"]
    protocol = "native"
    timeout = 5
    on_failure = "open"

    [[hooks]]
    name = "z-forked"
    file = "hooks/forked.py"
    tests = ["tests/test_pass.py"]
    events = ["session_start"]
    protocol = "native"
    fork = true

    [[hooks]]
    name = "kit-ctx"
    file = "hooks/kit_ctx.py"
    tests = ["tests/test_pass.py"]
    events = ["session_start"]
    protocol = "kit"

    [[hooks]]
    name = "crash"
    file = "hooks/crash.py"
    tests = ["tests/test_pass.py"]
    events = ["user_prompt"]
    protocol = "native"
    on_failure = "closed"
"""

NO_RM = """
    import json, sys
    data = json.load(sys.stdin)
    if "rm -rf" in data.get("tool_input", {}).get("command", ""):
        sys.stderr.write("Refusing rm -rf.")
        sys.exit(2)
"""

KIT_CTX = """
    import json, sys
    data = json.load(sys.stdin)
    print(json.dumps({"decision": "allow", "agent_context": "app=" + data["app"]}))
"""

# Prints sys.flags.isolated: 1 in a forked copy of the dispatcher (which runs with -I), 0 in a fresh interpreter.
FORKED = """
    import sys
    print("isolated=%d" % sys.flags.isolated)
"""

CRASH = """
    raise SystemExit(3)
"""


class RecognizeOwnEntriesTests(unittest.TestCase):
    def test_launcher_path_is_recognized_plain_and_quoted(self):
        import shlex as _shlex
        import subprocess as _subprocess
        from agent_kit_sync.register import ours
        for path in ("/home/o'brien/.agent-kit-sync/launcher.py", "/Users/a b/.agent-kit-sync/launcher.py", r"C:\Users\a b\.agent-kit-sync\launcher.py"):
            launcher = Path(path)
            for command in (
                "python3 -I -S " + _shlex.quote(str(launcher)) + " hook claude stop",
                _subprocess.list2cmdline(["python.exe", "-I", "-S", str(launcher), "hook", "codex", "stop"]),
                "python3 -I -S " + str(launcher) + " hook claude stop",
            ):
                with self.subTest(path=path, command=command):
                    self.assertTrue(ours(command, launcher))
            self.assertFalse(ours("python3 /elsewhere/launcher.py hook claude stop", launcher))

    def test_entry_running_only_the_interpreter_is_detected_plain_and_quoted(self):
        import shlex as _shlex
        import subprocess as _subprocess
        from agent_kit_sync.register import interpreter_only
        for python in ("/opt/homebrew/bin/python3", "/Users/a b/bin/python3", r"C:\Program Files\Python39\python.exe"):
            for command in (python, _shlex.quote(python), _subprocess.list2cmdline([python]), " " + python + " "):
                with self.subTest(python=python, command=command):
                    self.assertTrue(interpreter_only({"type": "command", "command": command}, python))
            self.assertFalse(interpreter_only({"type": "command", "command": python, "args": ["-I", "launcher.py"]}, python))
            self.assertFalse(interpreter_only({"type": "command", "command": python + " -I -S launcher.py hook claude stop"}, python))
            self.assertFalse(interpreter_only({"type": "command", "command": "/usr/bin/other-python"}, python))


class WindowsEntryTests(unittest.TestCase):
    """Windows entries in Claude Code's settings are one command that Git Bash and PowerShell read alike."""

    PYTHON = r"C:\Program Files\Python313\python.exe"
    LAUNCHER = Path(r"C:\Users\o'brien\.agent-kit-sync\launcher.py")

    def entries(self, system, bash=r"C:\Program Files\Git\bin\bash.exe", launcher=None, python=None):
        from types import SimpleNamespace
        from unittest import mock
        from agent_kit_sync import register
        machine = SimpleNamespace(python=python or self.PYTHON)
        layout = SimpleNamespace(launcher=launcher or self.LAUNCHER)
        with mock.patch.object(register, "os_name", return_value=system), mock.patch.object(register, "git_bash", return_value=bash):
            return register.desired_entries(layout, machine, "claude", [], True)

    def test_with_git_bash_the_entry_is_one_quoted_command_without_shell(self):
        from agent_kit_sync.register import interpreter_only, ours
        handler = self.entries("windows")["Stop"]["handler"]
        self.assertEqual(sorted(handler), ["command", "timeout", "type"])
        self.assertEqual(handler["command"], "'C:\\Program Files\\Python313\\python.exe' '-I' '-S' \"C:\\Users\\o'brien\\.agent-kit-sync\\launcher.py\" 'hook' 'claude' 'stop'")
        self.assertTrue(ours(handler["command"], self.LAUNCHER))
        self.assertFalse(interpreter_only(handler, self.PYTHON))

    def test_without_git_bash_the_entry_runs_in_powershell(self):
        handler = self.entries("windows", bash=None)["Stop"]["handler"]
        self.assertEqual(handler["shell"], "powershell")
        self.assertTrue(handler["command"].startswith("& 'C:\\Program Files\\Python313\\python.exe' "), handler["command"])

    def test_a_path_no_quoting_suits_keeps_the_exec_form(self):
        launcher = Path("C:\\Users\\o'brien$x\\.agent-kit-sync\\launcher.py")
        handler = self.entries("windows", launcher=launcher)["Stop"]["handler"]
        self.assertEqual(handler["command"], self.PYTHON)
        self.assertEqual(handler["args"][-4:], [str(launcher), "hook", "claude", "stop"])

    def test_entries_from_the_first_powershell_form_are_recognized(self):
        from agent_kit_sync.register import ours
        command = "& 'C:\\Program Files\\Python313\\python.exe' '-I' '-S' 'C:\\Users\\o''brien\\.agent-kit-sync\\launcher.py' 'hook' 'claude' 'stop'"
        self.assertTrue(ours(command, self.LAUNCHER))

    def test_macos_and_linux_entries_stay_one_shell_string(self):
        for system in ("macos", "linux"):
            handler = self.entries(system)["Stop"]["handler"]
            self.assertEqual(sorted(handler), ["command", "timeout", "type"])

    def test_quoting_for_bash_and_powershell(self):
        from agent_kit_sync.register import windows_hook_quote
        cases = {
            r"C:\Users\a b\$HOME `x`\py.exe": r"'C:\Users\a b\$HOME `x`\py.exe'",
            r"C:\Users\O'Neil\py.exe": "\"C:\\Users\\O'Neil\\py.exe\"",
            "C:\\Users\\O\u2019Neil\\py.exe": "\"C:\\Users\\O\u2019Neil\\py.exe\"",
            r"C:\Users\O'Neil!\py.exe": "\"C:\\Users\\O'Neil!\\py.exe\"",
            r"C:\Users\O'Neil$\py.exe": None,
            r"\\server\O'Neil\py.exe": None,
            "C:\\Users\\O'Neil\\": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(windows_hook_quote(text), expected)


class DispatcherTimeoutTests(unittest.TestCase):
    def test_only_codex_session_end_uses_the_three_second_budget(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_kit_sync import register

        machine = SimpleNamespace(python=sys.executable)
        layout = SimpleNamespace(launcher=Path("launcher.py"))
        hooks = [{"events": ["session_end", "stop"], "timeout": 90}]
        for system in ("windows", "macos", "linux"):
            with mock.patch.object(register, "os_name", return_value=system), mock.patch.object(register, "git_bash", return_value=None):
                for app, event, expected in (
                    ("codex", "SessionEnd", 3),
                    ("codex", "Stop", 150),
                    ("claude", "SessionEnd", 150),
                ):
                    with self.subTest(system=system, app=app, event=event):
                        entries = register.desired_entries(layout, machine, app, hooks, False)
                        self.assertEqual(entries[event]["handler"]["timeout"], expected)


def powershell_programs():
    """Every PowerShell here. Claude Code and Cursor use PowerShell 7 when present, else Windows PowerShell 5.1."""
    found = []
    for name in ("pwsh", "powershell"):
        program = shutil.which(name)
        if program and program not in found:
            found.append(program)
    return found


def powershell_program():
    programs = powershell_programs()
    return programs[0] if programs else None


POWERSHELL_FLAGS = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command"]


def bash_program():
    """The Bash Claude Code runs hooks in: Git Bash on Windows, found as Claude Code finds it; bash elsewhere."""
    if os.name == "nt":
        from agent_kit_sync.register import git_bash
        return git_bash()
    return shutil.which("bash")


def run_like_claude_code(command, payload, env=None):
    """Run a hook command the way Claude Code 2.1.318 does on Windows with Git Bash: bash -c, the payload on standard input."""
    return processes.run([bash_program(), "-c", command], input=payload + b"\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)


def run_like_claude_code_powershell(command, payload, env=None, program=None):
    """Run a "shell": "powershell" hook command the way Claude Code 2.1.318 does: the payload on standard input."""
    script = command + "\n; if (-not $?) { if ($LASTEXITCODE -eq 2) { exit 2 } }"
    return processes.run([program or powershell_program()] + POWERSHELL_FLAGS + [script], input=payload + b"\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)


def run_like_cursor(command, payload, folder, env=None, program=None):
    """Run a hook command the way the Cursor app 3.27.22 does on Windows: the payload in a file piped to the command."""
    payload_file = Path(folder) / "cursor-hook-payload.json"
    payload_file.write_bytes(payload)
    literal = str(payload_file).replace("'", "''")
    # Cursor puts PowerShell's call operator in front of a command that starts with a quote.
    stripped = command.lstrip()
    if stripped[:1] in ("'", '"'):
        command = "& " + command
    script = ("$OutputEncoding = [System.Text.UTF8Encoding]::new($false); try { $global:cursorHookConsoleInputEncoding = [Console]::InputEncoding; "
              "$null = Register-EngineEvent -SourceIdentifier PowerShell.Exiting -Action { try { [Console]::InputEncoding = $global:cursorHookConsoleInputEncoding } catch { } }; "
              "[Console]::InputEncoding = $OutputEncoding } catch { }; "
              f"Get-Content -LiteralPath '{literal}' -Raw -Encoding UTF8 | & {{ $input | {command} }}"
              "; if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE } elseif ($null -eq $LASTEXITCODE -and "
              "@($Error | Where-Object { $_.Exception -is [System.Management.Automation.CommandNotFoundException] }).Count -gt 0) { exit 127 }")
    return processes.run([program or powershell_program()] + POWERSHELL_FLAGS + [script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)


ECHO_HOOK = """
import json, sys
data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
if data.get("block"):
    sys.stderr.write("Refusing: " + data["text"])
    sys.exit(2)
if data.get("exit"):
    sys.exit(data["exit"])
# Raw UTF-8, as a hook that prints text of its own may write it.
sys.stdout.buffer.write(json.dumps({"seen": data["text"], "args": sys.argv[1:]}, ensure_ascii=False).encode("utf-8"))
"""


@unittest.skipUnless(powershell_program() and bash_program(), "PowerShell or Bash is not installed")
class WindowsInvocationTests(unittest.TestCase):
    """The command written for Windows runs one program with its arguments, input, and exit code intact,
    in Git Bash as Claude Code runs it and in PowerShell as Cursor runs it."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="aks-ps-"))
        # One folder with an apostrophe, one with $ and a backtick: each is quoted a different way.
        self.scripts = []
        for name in ("o'brien o\u2019neil dir", "plain $HOME `x` dir"):
            folder = self.tmp / name
            folder.mkdir()
            script = folder / "echo_hook.py"
            script.write_text(ECHO_HOOK, encoding="utf-8")
            self.scripts.append(script)

    def tearDown(self):
        remove_tree(self.tmp)

    def command(self, script, python=None):
        from agent_kit_sync.register import windows_hook_command
        command = windows_hook_command([python or sys.executable, "-I", str(script), "hook", "claude", "$env:HOME", "a b"])
        self.assertIsNotNone(command, script)
        return command

    def check(self, run):
        for program in powershell_programs():
            for script in self.scripts:
                with self.subTest(program=program, script=script.parent.name):
                    payload = json.dumps({"text": "naïve ✓"}, ensure_ascii=False).encode("utf-8")
                    result = run(self.command(script), payload, program)
                    self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                    self.assertEqual(json.loads(result.stdout.decode("utf-8")), {"seen": "naïve ✓", "args": ["hook", "claude", "$env:HOME", "a b"]})
                    blocked = run(self.command(script), json.dumps({"text": "rm", "block": True}).encode("utf-8"), program)
                    self.assertEqual(blocked.returncode, 2, blocked.stderr.decode("utf-8", "replace"))
                    self.assertIn("Refusing: rm", blocked.stderr.decode("utf-8", "replace"))
                    # Any other failure must read as a failure, never as success or as a block.
                    failed = run(self.command(script), json.dumps({"text": "x", "exit": 3}).encode("utf-8"), program)
                    self.assertNotIn(failed.returncode, (0, 2), failed.stderr.decode("utf-8", "replace"))
                    missing = run(self.command(script, str(self.tmp / "no such python.exe")), b"{}", program)
                    self.assertNotIn(missing.returncode, (0, 2), missing.stderr.decode("utf-8", "replace"))

    def test_claude_code_runs_it_in_git_bash(self):
        self.check(lambda command, payload, program: run_like_claude_code(command, payload))

    def test_claude_code_runs_it_in_powershell_without_git_bash(self):
        self.check(lambda command, payload, program: run_like_claude_code_powershell("& " + command, payload, program=program))

    def test_cursor_runs_it(self):
        self.check(lambda command, payload, program: run_like_cursor(command, payload, self.tmp, program=program))


class WindowsHookCommandTests(unittest.TestCase):
    """{{kit.hook}} on Windows: a command that Git Bash, PowerShell, and a subagent header all keep intact."""

    PYTHON = r"C:\Users\Pat Doe\AppData\Local\Programs\Python\Python313\python.exe"
    LAUNCHER = r"C:\Users\Pat Doe\.agent-kit-sync\launcher.py"

    def command(self, python, launcher, bash="bash.exe"):
        from types import SimpleNamespace
        from unittest import mock
        from agent_kit_sync import plan, register
        with mock.patch.object(plan, "os_name", return_value="windows"), mock.patch.object(register, "git_bash", return_value=bash):
            return plan.hook_command(SimpleNamespace(launcher=launcher), SimpleNamespace(python=python), "m", "guard")

    def test_paths_have_no_backslashes(self):
        for python, launcher in ((r"C:\Python313\python.exe", r"C:\kit\launcher.py"), (self.PYTHON, self.LAUNCHER)):
            with self.subTest(python=python):
                command = self.command(python, launcher)
                self.assertNotIn("\\", command)
                self.assertTrue(command.endswith(" run-hook m/guard"), command)

    def test_plain_paths_stay_unquoted(self):
        self.assertEqual(self.command(r"C:\Python313\python.exe", r"C:\kit\launcher.py"), "C:/Python313/python.exe -I -S C:/kit/launcher.py run-hook m/guard")

    def test_paths_with_spaces_are_quoted_for_both_shells(self):
        self.assertEqual(self.command(self.PYTHON, self.LAUNCHER),
                         "'C:/Users/Pat Doe/AppData/Local/Programs/Python/Python313/python.exe' -I -S 'C:/Users/Pat Doe/.agent-kit-sync/launcher.py' run-hook m/guard")
        self.assertEqual(self.command(self.PYTHON, self.LAUNCHER, bash=None),
                         "& 'C:/Users/Pat Doe/AppData/Local/Programs/Python/Python313/python.exe' -I -S 'C:/Users/Pat Doe/.agent-kit-sync/launcher.py' run-hook m/guard")

    def test_command_survives_a_json_string_in_a_subagent_header(self):
        command = self.command(self.PYTHON, self.LAUNCHER)
        header = '{"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "' + command + '"}]}]}'
        self.assertEqual(json.loads(header)["PreToolUse"][0]["hooks"][0]["command"], command)

    def values(self, command):
        from agent_kit_sync import render
        return render.Values(home="C:/Users/Pat", projects="", worktrees="", module="", app="claude", os="windows", cli="", hooks={"m/guard": command})

    def test_command_with_an_apostrophe_survives_a_subagent_header_and_carries_back(self):
        from agent_kit_sync import render
        command = self.command(r"C:\Users\O'Brien\py\python.exe", r"C:\Users\O'Brien\.agent-kit-sync\launcher.py")
        self.assertIn('"', command)
        source = ('---\nname: reviewer\nclaude.hooks: {"PreToolUse": [{"hooks": [{"type": "command", "command": "{{kit.hook m/guard}}"}]}]}\n---\n'
                  'Run "{{kit.hook m/guard}}" by hand.\n')
        values = self.values(command)
        copy = render.render_agent_md(source, "claude", values).text
        header = copy.split("\n")[2]
        self.assertEqual(json.loads(header.split(": ", 1)[1])["PreToolUse"][0]["hooks"][0]["command"], command)
        self.assertIn(f'Run "{command}" by hand.', copy)
        edited = copy.replace("by hand.", "by hand when needed.")
        self.assertEqual(render.carry_back_agent_md(source, "claude", copy, edited, values), source.replace("by hand.", "by hand when needed."))

    def test_check_finds_a_literal_hook_command_with_quoted_paths(self):
        from agent_kit_sync.checks import HOOK_COMMAND
        for python, launcher in ((self.PYTHON, self.LAUNCHER), (r"C:\Users\O'Brien\py\python.exe", r"C:\Users\O'Brien\.agent-kit-sync\launcher.py")):
            command = self.command(python, launcher)
            for line in (command, json.dumps({"command": command})):
                with self.subTest(line=line):
                    self.assertTrue(HOOK_COMMAND.search(" " + line), line)
        self.assertTrue(HOOK_COMMAND.search("x /usr/bin/python3 -I -S '/Users/Pat Doe/.agent-kit-sync/launcher.py' run-hook m/g"))
        self.assertTrue(HOOK_COMMAND.search('x "C:\\Users\\Pat Doe\\py\\python.exe" -I -S "C:\\Users\\Pat Doe\\.agent-kit-sync\\launcher.py" run-hook m/g'))

    @unittest.skipUnless(bash_program(), "Bash is not installed")
    def test_bash_passes_each_part_unchanged(self):
        import tempfile
        folder = Path(tempfile.mkdtemp(prefix="aks-kithook-"))
        try:
            printer = folder / "print_args.py"
            printer.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
            command = self.command(self.PYTHON, self.LAUNCHER)
            program = command.split(" -I ", 1)[0]
            # Run the command with Python standing in for the program, so the launcher path and the arguments are what Bash passes.
            import shlex
            line = shlex.quote(sys.executable) + " " + shlex.quote(str(printer)) + command[len(program):]
            result = processes.run([bash_program(), "-c", line], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(result.stdout), ["-I", "-S", "C:/Users/Pat Doe/.agent-kit-sync/launcher.py", "run-hook", "m/guard"])
        finally:
            remove_tree(folder)


class ExclusionDispatchTests(unittest.TestCase):
    def test_manifest_exclusions_are_canonical_kind_lists(self):
        from agent_kit_sync.model import ConfigError, load_module
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "hook.py").write_text("pass\n", encoding="utf-8")
            prefix = '[[hooks]]\nname = "guard"\nfile = "hook.py"\nevents = ["pre_tool_use"]\n'
            for entry in ('exclude_tools = ["read", "search"]', 'exclude_tools = []', ''):
                (folder / "module.toml").write_text(prefix + entry + "\n", encoding="utf-8")
                load_module(folder, "test", False)
            for entry in ('exclude_tools = "read"', 'exclude_tools = ["Read"]', 'exclude_tools = [42]', 'exclude_tools = ["unknown"]'):
                with self.subTest(entry=entry):
                    (folder / "module.toml").write_text(prefix + entry + "\n", encoding="utf-8")
                    with self.assertRaisesRegex(ConfigError, "exclude_tools must be a list"):
                        load_module(folder, "test", False)

    def selected(self, app, event, payload, *, fail_translation=False, translated_input=None):
        hooks = [
            {"name": "excluded", "events": ["pre_tool_use", "post_tool_use", "stop"], "exclude_tools": ["read", "search"]},
            {"name": "legacy", "events": ["pre_tool_use", "post_tool_use", "stop"]},
            {"name": "positive", "events": ["pre_tool_use", "post_tool_use"], "tools": ["read"]},
        ]
        for hook in hooks:
            hook["module"] = "test"
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "state"
            state.mkdir()
            (state / "index.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
            launched = []

            def run(hook, *args):
                launched.append(hook["name"])
                return {"hook": hook, "code": 0, "stdout": b"", "stderr": b""}

            stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()), encoding="utf-8")
            stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout), \
                    mock.patch.object(dispatch, "run_one", side_effect=run), \
                    mock.patch.object(dispatch, "copies_changed", return_value=False), \
                    mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_NO_BACKGROUND": "1"}):
                if fail_translation:
                    from agent_kit_sync import cursor
                    with mock.patch.object(cursor, "to_claude", side_effect=ValueError("bad input")):
                        dispatch.main(root, "launcher", app, event)
                elif translated_input is not None:
                    from agent_kit_sync import cursor
                    with mock.patch.object(cursor, "claude_tool_input", return_value=translated_input):
                        dispatch.main(root, "launcher", app, event)
                else:
                    dispatch.main(root, "launcher", app, event)
            return launched

    def test_native_selection_and_positive_filter(self):
        for name, expected in (("Read", ["legacy", "positive"]), ("Grep", ["legacy"]),
                               ("Glob", ["legacy"]), ("Bash", ["excluded", "legacy"]),
                               ("Write", ["excluded", "legacy"]), ("read", ["excluded", "legacy", "positive"]),
                               ("mcp__server__read", ["excluded", "legacy"]),
                               ("functions.exec_command", ["excluded", "legacy"])):
            with self.subTest(name=name):
                self.assertEqual(self.selected("claude", "pre_tool_use", {"tool_name": name, "tool_input": {}}), expected)

    def test_translations_and_failure(self):
        for name, expected in (("Read", ["legacy", "positive"]), ("Grep", ["legacy"]),
                               ("Shell", ["excluded", "legacy"]), ("MCP:read", ["excluded", "legacy"])):
            with self.subTest(cursor=name):
                payload = {"cursor_version": "1", "tool_name": name, "tool_input": {}}
                self.assertEqual(self.selected("claude", "pre_tool_use", payload), expected)
        payload = {"cursor_version": "1", "tool_name": "Read", "tool_input": {}}
        self.assertEqual(self.selected("claude", "pre_tool_use", payload, fail_translation=True), ["excluded", "legacy", "positive"])
        for name, expected in (("read_file", ["legacy", "positive"]), ("grep_search", ["legacy"]),
                               ("run_command", ["excluded", "legacy"]), ("call_mcp_tool", ["excluded", "legacy"])):
            with self.subTest(antigravity=name):
                payload = {"toolCall": {"name": name, "args": {}}}
                self.assertEqual(self.selected("antigravity", "pre_tool_use", payload), expected)

    def test_malformed_input_and_other_events_preserve_hooks(self):
        self.assertEqual(self.selected("claude", "pre_tool_use", {"tool_name": "Read", "tool_input": None}),
                         ["excluded", "legacy", "positive"])
        for name in ("Read", "Grep", "Glob"):
            expected = ["excluded", "legacy", "positive"] if name == "Read" else ["excluded", "legacy"]
            for field in ("command", "Commands", "script", "cmd", "input", "patch", "content", "file_text",
                          "new_string", "new_source", "body", "text", "message", "edits"):
                with self.subTest(name=name, field=field):
                    payload = {"tool_name": name, "tool_input": {"extra": [{field: "do work"}]}}
                    self.assertEqual(self.selected("claude", "pre_tool_use", payload), expected)
        for name, field in (("Read", "file_path"), ("Grep", "pattern"), ("Glob", "path")):
            expected = ["legacy", "positive"] if name == "Read" else ["legacy"]
            self.assertEqual(self.selected("claude", "pre_tool_use", {"tool_name": name, "tool_input": {field: "value"}}), expected)
        self.assertEqual(self.selected("claude", "pre_tool_use", {"cursor_version": "1", "tool_name": "Grep", "tool_input": {"pattern": "x"}},
                                       translated_input={"patch": "x"}), ["excluded", "legacy"])
        self.assertEqual(self.selected("claude", "post_tool_use", {"tool_name": "Read", "tool_input": {}}),
                         ["excluded", "legacy", "positive"])
        self.assertEqual(self.selected("claude", "stop", {}), ["excluded", "legacy"])


class RelevantWriteDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.root / "machine.toml").write_text('name = "test"\napps = ["claude", "codex"]\n[app_homes]\nclaude = ' + json.dumps(str(self.root / "claude")) + '\ncodex = ' + json.dumps(str(self.root / "codex")) + '\n', encoding="utf-8")
        self.skill = self.root / "app-skills" / "alpha"
        self.managed = self.skill / "SKILL.md"
        manifest = self.root / "config" / "modules" / "example" / "module.toml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('[[skills]]\nname = "alpha"\ndir = "custom/alpha"\n', encoding="utf-8")
        self.index = {"copies": {"one": {"kind": "skill", "item_key": "example/alpha", "source_rel": "custom/alpha/SKILL.md", "path": str(self.managed)}},
                      "blocks": {"x": {"path": str(self.root / "AGENTS.md")}},
                      "settings": {"x": {"path": str(self.root / "settings.json")}},
                      "mcp": {"x": {"path": str(self.root / "mcp.json")}},
                      "vault": {"x": {"target": ".env", "repository": "owner/repo"}}}
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")

    def run_write(self, app, payload, busy=False):
        from agent_kit_sync import background
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()), encoding="utf-8")
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout), \
                mock.patch.object(background, "start", return_value=not busy) as start, \
                mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_TEST": "0"}, clear=False):
            os.environ.pop("AGENT_KIT_SYNC_NO_BACKGROUND", None)
            dispatch.main(self.root, "launcher", app, "post_tool_use")
        return start.call_count

    def test_idle_and_busy_launch_only_for_relevant_writes(self):
        for busy in (False, True):
            for path, expected in ((self.root / "project" / "app.py", 0), (self.managed, 1),
                                   (self.root / "settings.json", 1), (self.root / "mcp.json", 1),
                                   (self.root / "AGENTS.md", 1), (self.root / "config" / "new", 1),
                                   (self.skill / "scripts" / "new.py", 1), (self.root / "repo" / ".env", 1)):
                with self.subTest(busy=busy, path=path):
                    self.assertEqual(self.run_write("claude", {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}, busy), expected)

    def test_patch_moves_relative_deletions_and_ambiguity(self):
        cwd = str(self.root)
        cases = [("*** Begin Patch\n*** Delete File: project/old\n*** End Patch", 0),
                 ("*** Begin Patch\n*** Update File: project/old\n*** Move to: AGENTS.md\n*** End Patch", 1),
                 ("*** Begin Patch\n*** Add File: project/a\n*** Delete File: AGENTS.md\n*** End Patch", 1),
                 ("unrecognized", 1)]
        for patch, expected in cases:
            with self.subTest(patch=patch):
                self.assertEqual(self.run_write("codex", {"tool_name": "apply_patch", "tool_input": {"input": patch}, "cwd": cwd}), expected)
        self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"path": "file"}}), 1)
        self.assertEqual(self.run_write("kiro", {"tool_name": "smart_relocate", "tool_input": {"sourcePath": str(self.managed), "destinationPath": str(self.root / "elsewhere")}}), 1)
        self.assertEqual(self.run_write("kiro", {"tool_name": "delete_file", "tool_input": {"targetFile": str(self.root / "project" / "x")}}), 0)

    def test_codex_command_patch_requests_only_relevant_syncs(self):
        from agent_kit_sync import background, state
        cases = [
            ("*** Add File: project/new", 0),
            ("*** Update File: AGENTS.md", 1),
            ("*** Update File: project/old\n*** Move to: AGENTS.md", 1),
            ("*** Update File: AGENTS.md\n*** Move to: project/new", 1),
            ("*** Delete File: project/old", 0),
            ("*** Add File: project/new\n*** Delete File: AGENTS.md", 1),
            ("*** Unexpected: project/new", 1),
        ]
        for busy in (False, True):
            for body, expected in cases:
                patch = "*** Begin Patch\n" + body + "\n*** End Patch"
                payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(self.root)}
                stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()), encoding="utf-8")
                stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
                with self.subTest(busy=busy, body=body), mock.patch.object(sys, "stdin", stdin), \
                        mock.patch.object(sys, "stdout", stdout), mock.patch.object(state, "request_rerun") as rerun, \
                        mock.patch.object(background, "reserve", return_value=None if busy else mock.MagicMock()), \
                        mock.patch.object(background.processes, "popen") as popen, \
                        mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_TEST": "0"}, clear=False):
                    os.environ.pop("AGENT_KIT_SYNC_NO_BACKGROUND", None)
                    dispatch.main(self.root, "launcher", "codex", "post_tool_use")
                    self.assertEqual(rerun.call_count, expected)
                    self.assertEqual(popen.call_count, expected if not busy else 0)
        unrelated = "*** Begin Patch\n*** Delete File: project/old\n*** End Patch"
        payload = {"tool_name": "apply_patch", "tool_input": {"command": unrelated, "patch": "unknown"}, "cwd": str(self.root)}
        self.assertEqual(self.run_write("codex", payload), 1)

    def test_cursor_and_antigravity_wrappers(self):
        cursor = {"cursor_version": "1", "tool_name": "Write", "tool_input": {"path": str(self.managed), "content": "x"}}
        self.assertEqual(self.run_write("claude", cursor), 1)
        anti = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": str(self.root / "project" / "x"), "CodeContent": "x"}}}
        self.assertEqual(self.run_write("antigravity", anti), 0)

    def test_builtin_skill_and_missing_definition(self):
        self.index["copies"] = {"builtin": {"kind": "skill", "local": True, "item_key": "agent-kit-sync/agent-kit-sync-add",
                                             "source_rel": "skills/agent-kit-sync-add/SKILL.md", "path": str(self.managed)}}
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "project" / "x")}}), 0)
        self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(self.skill / "new.py")}}), 1)
        self.index["copies"]["builtin"]["item_key"] = "missing/skill"
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "project" / "x")}}), 1)

    def test_local_skill_nested_copy_uses_declared_root(self):
        local_manifest = self.root / "local" / "modules" / "private" / "module.toml"
        local_manifest.parent.mkdir(parents=True)
        local_manifest.write_text('[[skills]]\nname = "alpha"\ndir = "sources/custom"\n', encoding="utf-8")
        self.index["copies"] = {"nested": {"kind": "skill", "local": True, "item_key": "private/alpha",
                                            "source_rel": "sources/custom/scripts/old.py", "path": str(self.skill / "scripts" / "old.py")}}
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        for path, expected in ((self.skill / "new.py", 1), (self.skill.parent / "other" / "new.py", 0)):
            with self.subTest(path=path):
                self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(path)}}), expected)

    def test_one_manifest_read_per_module(self):
        from agent_kit_sync import toml
        self.index["copies"]["two"] = dict(self.index["copies"]["one"], source_rel="custom/alpha/scripts/old.py", path=str(self.skill / "scripts" / "old.py"))
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        with mock.patch.object(toml, "load_file", wraps=toml.load_file) as load:
            self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "project" / "x")}}), 0)
            self.assertEqual(sum(str(call.args[0]).endswith("module.toml") for call in load.call_args_list), 1)

    def test_failed_classification_preserves_sync(self):
        with mock.patch.object(dispatch, "_sync_write_relevant", side_effect=ValueError("bad path")):
            self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": "bad"}}), 1)

    def test_local_module_source_and_incomplete_records(self):
        write = lambda path: {"tool_name": "Write", "tool_input": {"file_path": str(path)}}
        self.assertEqual(self.run_write("claude", write(self.root / "local" / "modules" / "private" / "module.toml")), 1)
        for record in ({"app": "claude"}, {"path": "relative"}, {"path": None}):
            self.index["blocks"]["legacy"] = record
            (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
            self.assertEqual(self.run_write("claude", write(self.root / "project" / "file.py")), 1)
        self.index["blocks"]["legacy"] = {"app": "claude", "consumed": True}
        (self.state / "index.json").write_text(json.dumps(self.index), encoding="utf-8")
        self.assertEqual(self.run_write("claude", write(self.root / "project" / "file.py")), 0)
        from agent_kit_sync import model
        with mock.patch.object(model, "load_machine", return_value=mock.Mock(apps=["claude"], app_homes={"claude": self.root / "app"})):
            self.assertEqual(self.run_write("claude", write(self.root / "app" / "CLAUDE.md")), 1)
            self.assertEqual(self.run_write("claude", write(self.root / "project" / "CLAUDE.md")), 0)

    def test_new_settings_and_instruction_destinations_idle_and_busy(self):
        for busy in (False, True):
            for path, expected in ((self.root / "claude" / "settings.json", 1),
                                   (self.root / "codex" / "AGENTS.md", 1),
                                   (self.root / "codex", 1), (self.root / "project" / "settings.json", 0)):
                with self.subTest(busy=busy, path=path):
                    self.assertEqual(self.run_write("claude", {"tool_name": "Write", "tool_input": {"file_path": str(path)}}, busy), expected)

    def test_journal_publishes_new_copy_before_index_save(self):
        from agent_kit_sync import background, state
        new_copy = self.root / "claude" / "agents" / "new.md"
        journal = {"entries": [{"path": str(new_copy), "index": {"kind": "agent", "path": str(new_copy)}}]}
        (self.state / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
        for busy in (False, True):
            for path, expected in ((new_copy, 1), (self.root / "project" / "file.py", 0)):
                stdin = io.TextIOWrapper(io.BytesIO(json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}}).encode()), encoding="utf-8")
                stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
                with self.subTest(busy=busy, path=path), mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout), \
                        mock.patch.object(state, "request_rerun") as rerun, \
                        mock.patch.object(background, "reserve", return_value=None if busy else mock.MagicMock()), \
                        mock.patch.object(background.processes, "popen") as popen, \
                        mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_TEST": "0"}, clear=False):
                    os.environ.pop("AGENT_KIT_SYNC_NO_BACKGROUND", None)
                    dispatch.main(self.root, "launcher", "claude", "post_tool_use")
                    self.assertEqual(rerun.call_count, expected)
                    self.assertEqual(popen.call_count, expected if not busy else 0)

    def test_index_is_reread_after_journal_removal(self):
        new_copy = self.root / "claude" / "agents" / "new.md"
        latest = dict(self.index, copies={**self.index["copies"], "new": {"kind": "agent", "path": str(new_copy)}})
        (self.state / "index.json").write_text(json.dumps(latest), encoding="utf-8")
        payload = {"tool_name": "Write", "tool_input": {"file_path": str(new_copy)}}
        self.assertTrue(dispatch._sync_write_relevant(str(self.root), self.index, "claude", payload, payload, True))

    def test_journal_recognizes_new_file_inside_new_skill(self):
        root = self.root / "claude" / "skills" / "alpha"
        entry = dict(self.index["copies"]["one"], path=str(root / "SKILL.md"))
        (self.state / "journal.json").write_text(json.dumps({"entries": [{"path": str(root / "SKILL.md"), "index": entry}]}), encoding="utf-8")
        payload = {"tool_name": "Write", "tool_input": {"file_path": str(root / "scripts" / "new.py")}}
        self.assertEqual(self.run_write("claude", payload, busy=True), 1)

    def test_new_copy_edit_between_check_and_journal_requests_rerun(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Copy, Plan
        target = self.root / "claude" / "agents" / "new.md"
        target.parent.mkdir(parents=True)
        copy = Copy(key="claude|m/new|agent", app="claude", module="m", item="new", kind="agent", path=target,
                    source_rel="agents/new.md", data=b"managed", executable=False, render_kind="copy", code=False, local=False)
        engine = mock.MagicMock()
        engine.layout = Layout(self.root)
        engine._tracked = {}
        engine.index.copies = {}
        engine.carried = set()
        engine.carried_text = {}
        engine.frozen.return_value = False
        engine._collisions.return_value = set()
        engine._deleted_since_found.return_value = False
        engine._placed_after_plan.return_value = set()
        engine.journal.begin.side_effect = lambda entries: target.write_bytes(b"user edit")
        with mock.patch("agent_kit_sync.engine.placement.adopt_placed", return_value=None), \
                mock.patch("agent_kit_sync.engine.placement.update_git_hooks"):
            Engine._write_copies(engine, Plan(copies=[copy]))
        self.assertEqual(target.read_bytes(), b"user edit")
        self.assertTrue((self.state / "rerun").is_file())

    def test_copy_group_changed_after_collision_check_is_left_alone(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Copy, Plan
        target = self.root / "claude" / "agents" / "new.md"
        target.parent.mkdir(parents=True)
        copy = Copy(key="one", app="claude", module="m", item="new", kind="agent", path=target,
                    source_rel="agents/new.md", data=b"managed", executable=False, render_kind="copy", code=False, local=False)
        engine = mock.MagicMock()
        engine.layout = Layout(self.root)
        engine._tracked = {}
        engine.index.copies = {}
        engine.frozen.return_value = False
        engine._placed_after_plan.return_value = set()
        def collide(wanted):
            engine._collision_observations["one"] = None
            target.write_bytes(b"user edit")
            return set()
        engine._collisions.side_effect = collide
        with mock.patch("agent_kit_sync.engine.placement.adopt_placed", return_value=None), \
                mock.patch("agent_kit_sync.engine.placement.update_git_hooks"):
            Engine._write_copies(engine, Plan(copies=[copy]))
        self.assertEqual(target.read_bytes(), b"user edit")
        self.assertTrue((self.state / "rerun").is_file())
        engine.index.put_copy.assert_not_called()

    def test_changed_new_skill_member_keeps_indexed_group_from_cleanup(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Copy, Plan
        folder = self.root / "claude" / "skills" / "review"
        folder.mkdir(parents=True)
        existing = folder / "SKILL.md"
        existing.write_bytes(b"existing")
        added = folder / "new.md"
        def copy(key, path, source):
            return Copy(key=key, app="claude", module="m", item="review", kind="skill", path=path,
                        source_rel=source, data=b"managed", executable=False, render_kind="copy", code=False, local=False)
        old_copy = copy("existing", existing, "skills/review/SKILL.md")
        new_copy = copy("new", added, "skills/review/new.md")
        engine = mock.MagicMock()
        engine.layout = Layout(self.root)
        engine._tracked = {}
        engine.index.copies = {"existing": {"app": "claude", "item_key": "m/review", "path": str(existing)}}
        engine.frozen.return_value = False
        engine._placed_after_plan.return_value = set()
        def collide(wanted):
            engine._collision_observations["new"] = None
            added.write_bytes(b"user edit")
            return set()
        engine._collisions.side_effect = collide
        with mock.patch("agent_kit_sync.engine.placement.adopt_placed", return_value=None), \
                mock.patch("agent_kit_sync.engine.placement.update_git_hooks"):
            Engine._write_copies(engine, Plan(copies=[old_copy, new_copy]))
        kept = engine._remove_stale.call_args.args[0]
        self.assertIn("existing", kept)
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(added.read_bytes(), b"user edit")
        self.assertTrue((self.state / "rerun").exists())
        engine.index.approvals = {}
        engine.carried = {}
        engine.replace_existing = set()
        engine.report.held = []
        engine.held.add.return_value = {"id": "collision"}
        self.assertEqual(Engine._collisions(engine, {"existing": old_copy, "new": new_copy}), {"claude|m/review"})

    def test_scoped_new_skill_scan_ignores_other_roots(self):
        from agent_kit_sync.engine import Engine
        root = self.root / "skills" / "new"
        root.mkdir(parents=True)
        (root / "SKILL.md").write_text("skill", encoding="utf-8")
        (root / "added.md").write_text("extra", encoding="utf-8")
        engine = mock.MagicMock()
        engine.index.copies = {"one": {"path": str(root / "SKILL.md")}}
        engine.frozen.return_value = False
        engine._skill_folders.return_value = {("claude", "m/new", "source"): root}
        module = mock.Mock(ignore=[])
        from agent_kit_sync.fsutil import real
        self.assertEqual(len(Engine._new_skill_files(engine, {"m": module}, {("claude", "m/new", real(root))})), 1)
        self.assertEqual(Engine._new_skill_files(engine, {"m": module}, set()), [])

    def test_approved_existing_copy_is_not_a_collision(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.plan import Copy
        target = self.root / "approved.md"
        target.write_bytes(b"local")
        copy = Copy(key="one", app="claude", module="m", item="new", kind="agent", path=target,
                    source_rel="agents/new.md", data=b"managed", executable=False, render_kind="copy", code=False, local=False)
        engine = mock.MagicMock()
        engine.index.copies = {}
        engine.index.approvals = {"replace:claude|m/new": True}
        engine.carried = {}
        engine.replace_existing = set()
        engine._collision_observations = {}
        self.assertEqual(Engine._collisions(engine, {"one": copy}), set())
        self.assertNotIn("one", engine._collision_observations)

    def test_adoption_rechecks_after_index_publication(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Copy, Plan
        from agent_kit_sync.fsutil import sha256
        target = self.root / "agent.md"
        target.write_bytes(b"managed")
        copy = Copy(key="one", app="claude", module="m", item="new", kind="agent", path=target,
                    source_rel="agents/new.md", data=b"managed", executable=False, render_kind="copy", code=False, local=False)
        engine = mock.MagicMock()
        engine.layout = Layout(self.root)
        engine._tracked = {}
        engine.index.copies = {}
        engine.carried = {}
        engine.carried_text = {}
        engine.frozen.return_value = False
        engine.forced.return_value = False
        engine._placed_after_plan.return_value = set()
        def collide(wanted):
            engine._collision_observations["one"] = sha256(b"managed")
            return set()
        engine._collisions.side_effect = collide
        engine.index.save.side_effect = lambda: target.write_bytes(b"user edit")
        with mock.patch("agent_kit_sync.engine.placement.adopt_placed", return_value=None), \
                mock.patch("agent_kit_sync.engine.placement.update_git_hooks"):
            Engine._write_copies(engine, Plan(copies=[copy]))
        self.assertEqual(target.read_bytes(), b"user edit")
        self.assertTrue((self.state / "rerun").is_file())

    def test_new_skill_clean_install_and_stable_reinstall_do_not_rerun(self):
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Plan
        engine = mock.MagicMock()
        engine.layout = Layout(self.root)
        engine._tracked = {}
        engine.index.copies = {}
        engine._collisions.return_value = set()
        engine._placed_after_plan.return_value = set()
        folder = {("claude", "m/new", "source"): self.root / "skill"}
        engine._skill_folders.side_effect = [{}, folder, folder, folder]
        engine._new_skill_files.return_value = []
        with mock.patch("agent_kit_sync.engine.placement.adopt_placed", return_value=None), \
                mock.patch("agent_kit_sync.engine.placement.update_git_hooks"):
            Engine._write_copies(engine, Plan())
            Engine._write_copies(engine, Plan())
        self.assertEqual(engine._new_skill_files.call_count, 1)
        self.assertFalse((self.state / "rerun").exists())

    def test_vault_repository_directory_move_is_conservative(self):
        payload = {"tool_name": "smart_relocate", "tool_input": {"sourcePath": str(self.root / "repo"), "destinationPath": str(self.root / "moved")}}
        self.assertEqual(self.run_write("kiro", payload), 1)

    def test_worker_records_only_relevant_events_when_idle_or_busy(self):
        from agent_kit_sync import background, state
        for busy in (False, True):
            for path, expected in ((self.managed, 1), (self.root / "claude" / "settings.json", 1),
                                   (self.root / "codex" / "AGENTS.md", 1), (self.root / "project" / "file.py", 0)):
                stdin = io.TextIOWrapper(io.BytesIO(json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}}).encode()), encoding="utf-8")
                stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
                lease = None if busy else mock.MagicMock()
                with self.subTest(busy=busy, path=path), \
                        mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout), \
                        mock.patch.object(state, "request_rerun") as rerun, \
                        mock.patch.object(background, "reserve", return_value=lease), \
                        mock.patch.object(background.processes, "popen") as popen, \
                        mock.patch.dict(os.environ, {"AGENT_KIT_SYNC_TEST": "0"}, clear=False):
                    os.environ.pop("AGENT_KIT_SYNC_NO_BACKGROUND", None)
                    dispatch.main(self.root, "launcher", "claude", "post_tool_use")
                    self.assertEqual(rerun.call_count, expected)
                    self.assertEqual(popen.call_count, expected if not busy else 0)


class DispatchUnitTests(unittest.TestCase):
    def test_matcher_and_tool_kinds(self):
        self.assertEqual(dispatch.tool_kind("claude", "Bash"), "shell")
        self.assertEqual(dispatch.tool_kind("codex", "apply_patch"), "write")
        self.assertEqual(dispatch.tool_kind("claude", "mcp__x__y"), "mcp")
        self.assertEqual(dispatch.matcher_for("claude", ["shell"]), "^(?:Bash|PowerShell|Shell)$")
        self.assertEqual(dispatch.matcher_for("claude", []), "*")

    def test_closed_failure_blocks_and_open_failure_warns(self):
        hook = {"module": "m", "name": "h", "protocol": "native", "on_failure": "closed"}
        combined = dispatch.combine("claude", "pre_tool_use", [{"hook": hook, "code": 1, "stdout": b"", "stderr": b"boom"}])
        code, out = dispatch.emit("claude", "pre_tool_use", combined, {}, False)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        hook["on_failure"] = "open"
        combined = dispatch.combine("claude", "pre_tool_use", [{"hook": hook, "code": 1, "stdout": b"", "stderr": b"boom"}])
        code, out = dispatch.emit("claude", "pre_tool_use", combined, {}, False)
        self.assertNotIn("hookSpecificOutput", json.loads(out))
        self.assertIn("failed", json.loads(out)["systemMessage"])

    def test_missing_hook_file_is_a_failure_not_a_block(self):
        import tempfile
        folder = Path(tempfile.mkdtemp(prefix="aks-missing-"))
        try:
            hook = {"module": "m", "name": "h", "protocol": "native", "path": str(folder / "gone.py"), "runtime": "python"}
            result = dispatch.run_one(hook, "claude", "pre_tool_use", b"{}", {}, dict(os.environ))
            self.assertTrue(dispatch.failed(result))
            combined = dispatch.combine("claude", "pre_tool_use", [result])
            self.assertFalse(combined.blocked)
            _code, out = dispatch.emit("claude", "pre_tool_use", combined, {}, False)
            self.assertNotIn("hookSpecificOutput", json.loads(out))
            self.assertIn("is missing", json.loads(out)["systemMessage"])
        finally:
            remove_tree(folder)

    def test_deny_wins_and_reasons_are_kept(self):
        a = {"hook": {"module": "m", "name": "a", "protocol": "kit"}, "code": 0, "stdout": json.dumps({"decision": "ask", "reason": "check"}).encode(), "stderr": b""}
        b = {"hook": {"module": "m", "name": "b", "protocol": "native"}, "code": 2, "stdout": b"", "stderr": b"no"}
        combined = dispatch.combine("claude", "pre_tool_use", [a, b])
        _code, out = dispatch.emit("claude", "pre_tool_use", combined, {}, False)
        specific = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("check", specific["permissionDecisionReason"])
        self.assertIn("no", specific["permissionDecisionReason"])

    def test_ask_becomes_deny_where_it_is_not_enforced(self):
        a = {"hook": {"module": "m", "name": "a", "protocol": "kit"}, "code": 0, "stdout": json.dumps({"decision": "ask", "reason": "check"}).encode(), "stderr": b""}
        combined = dispatch.combine("claude", "pre_tool_use", [a])
        _code, out = dispatch.emit("claude", "pre_tool_use", combined, {}, True)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_stop_continue(self):
        a = {"hook": {"module": "m", "name": "a", "protocol": "kit"}, "code": 0, "stdout": json.dumps({"decision": "continue", "reason": "finish the tests"}).encode(), "stderr": b""}
        _code, out = dispatch.emit("codex", "stop", dispatch.combine("codex", "stop", [a]), {}, False)
        self.assertEqual(json.loads(out), {"decision": "block", "reason": "finish the tests"})

    def native(self, code=0, stdout=b"", stderr=b"", protocol="native"):
        return {"hook": {"module": "m", "name": "h", "protocol": protocol, "on_failure": "open"}, "code": code, "stdout": stdout, "stderr": stderr}

    def test_lone_native_hook_output_passes_through_unchanged(self):
        printed = b'{"systemMessage": "Writing check: x", "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "x"}}\n'
        for result, expected in (
            (self.native(0, printed, b"note"), (0, printed, b"note", [])),
            (self.native(2, b"", b"Refusing."), (2, b"", b"Refusing.", [])),
            (self.native(0, b"plain context\n"), (0, b"plain context\n", b"", [])),
            (self.native(0, b"", b"only a note"), (0, b"", b"only a note", [])),
        ):
            with self.subTest(result=result):
                self.assertEqual(dispatch.pass_through("claude", "pre_tool_use", [result], [], False), expected)

    def test_hooks_the_combining_path_must_handle(self):
        two = [self.native(0, b"{}"), self.native(0, b"{}")]
        for results, app, event in (
            (two, "claude", "pre_tool_use"),
            ([self.native(1, b"", b"boom")], "claude", "pre_tool_use"),
            ([self.native(0, b'{"decision": "allow"}', protocol="kit")], "claude", "pre_tool_use"),
            ([self.native(0, b"")], "codex", "stop"),
            ([], "claude", "pre_tool_use"),
        ):
            with self.subTest(app=app, event=event, n=len(results)):
                self.assertIsNone(dispatch.pass_through(app, event, results, [], False))

    def test_an_alert_that_waits_for_the_user_is_never_delivered(self):
        import tempfile, time
        with tempfile.TemporaryDirectory() as state:
            now = time.time()
            alerts = [
                {"id": "held", "key": "incoming:m/a", "message": "Held.", "command": "agent-kit-sync held", "time": now, "since": now - 600, "waiting": True},
                {"id": "failed", "key": "fetch", "message": "Failed.", "command": "agent-kit-sync status", "time": now, "since": now},
                {"id": "no-flag", "key": "tests:m/b", "message": "Tests fail.", "command": "agent-kit-sync test", "time": now, "since": now},
                {"id": "closed", "key": "push", "message": "Closed.", "command": "agent-kit-sync status", "time": now, "since": now, "closed": now},
            ]
            with open(os.path.join(state, "alerts.json"), "w", encoding="utf-8") as handle:
                json.dump(alerts, handle)
            self.assertEqual(sorted(a["id"] for a in dispatch.unseen_alerts(state, "s1")), ["failed", "no-flag"])
            self.assertTrue(dispatch.waits_for_user(alerts[0]))
            self.assertFalse(any(dispatch.waits_for_user(a) for a in alerts[1:]))

    def test_the_agent_is_never_told_to_run_an_alerts_own_command(self):
        alerts = [{"id": "1", "message": "The push was refused.", "command": "agent-kit-sync repair"},
                  {"id": "2", "message": "Start it.", "command": "agent-kit-sync mirrors --start example-org/sample-app"}]
        _user, [line] = dispatch.alert_lines("session_start", alerts)
        self.assertIn("raised 2 alert(s) for the user. Run `agent-kit-sync status` to see them", line)
        self.assertNotIn("repair", line)
        self.assertNotIn("--start", line)

    def test_alerts_join_a_lone_hooks_json(self):
        alert = {"id": "1", "message": "Something failed.", "command": "agent-kit-sync status"}
        printed = json.dumps({"systemMessage": "Mine.", "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "Context."}}).encode()
        code, out, _err, delivered = dispatch.pass_through("claude", "user_prompt", [self.native(0, printed)], [alert], False)
        data = json.loads(out)
        self.assertEqual(data["systemMessage"], "Mine.\nagent-kit-sync: Something failed.")
        self.assertTrue(data["hookSpecificOutput"]["additionalContext"].startswith("Context.\n\nagent-kit-sync raised 1 alert"))
        self.assertEqual((code, delivered), (0, [alert]))
        # Exit code 2 and plain text cannot carry an alert, so it waits for the next event.
        self.assertEqual(dispatch.pass_through("claude", "pre_tool_use", [self.native(2, b"", b"No.")], [alert], False), (2, b"", b"No.", []))
        # Plain text on session_start is context, so the combining path keeps it and adds the alert.
        self.assertIsNone(dispatch.pass_through("claude", "session_start", [self.native(0, b"Text.\n")], [alert], False))
        combined = dispatch.combine("claude", "session_start", [self.native(0, b"Text.\n")])
        self.assertEqual(combined.context, ["Text."])
        # With no output to keep, the combining path delivers it.
        self.assertIsNone(dispatch.pass_through("claude", "pre_tool_use", [self.native(0, b"")], [alert], False))

    def test_lone_hooks_ask_becomes_deny_where_it_is_not_enforced(self):
        printed = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "Quoted dash."}}).encode()
        for app, ask_is_deny in (("claude", True), ("codex", False)):
            with self.subTest(app=app):
                _code, out, _err, _delivered = dispatch.pass_through(app, "pre_tool_use", [self.native(0, printed)], [], ask_is_deny)
                specific = json.loads(out)["hookSpecificOutput"]
                self.assertEqual(specific["permissionDecision"], "deny")
                # The same wording emit() uses for each app.
                combined = dispatch.combine(app, "pre_tool_use", [self.native(0, printed)])
                expected = json.loads(dispatch.emit(app, "pre_tool_use", combined, {}, ask_is_deny)[1])["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertEqual(specific["permissionDecisionReason"], expected)
        self.assertEqual(dispatch.pass_through("claude", "pre_tool_use", [self.native(0, printed)], [], False)[1], printed)

    def test_empty_stop_in_codex_prints_json(self):
        _code, out = dispatch.emit("codex", "stop", dispatch.combine("codex", "stop", []), {}, False)
        self.assertEqual(out, b"{}")


def dispatch_event(native):
    """The tool's name for one of Claude Code's events."""
    return next(key for key, value in dispatch.APP_EVENTS["claude"].items() if value == native)


class InstalledToolTests(TwoMachines):
    """Install the tool into a fake kit folder and call it through the launcher."""

    def setUp(self):
        super().setUp()
        self.seed_files({
            "kit.toml": 'format = 1\n\n[[modules]]\nname = "guards"\n',
            "modules/guards/module.toml": HOOK_MODULE,
            "modules/guards/hooks/no_rm.py": NO_RM,
            "modules/guards/hooks/kit_ctx.py": KIT_CTX,
            "modules/guards/hooks/crash.py": CRASH,
            "modules/guards/hooks/forked.py": FORKED,
            "modules/guards/tests/test_pass.py": "import sys\nsys.exit(0)\n",
        })
        self.a = self.machine("a")
        tool = self.tmp / "tool"
        git(None, "clone", "-q", str(ROOT), str(tool))
        # The tool repo clone must have this working tree's current code.
        for path in ROOT.rglob("*.py"):
            if ".git" in path.parts:
                continue
            rel = path.relative_to(ROOT)
            target = tool / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        for path in (ROOT / "kit").rglob("*"):
            if path.is_file():
                target = tool / path.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        git(tool, "checkout", "-q", "-B", "main")
        git(tool, "add", "-A")
        git(tool, "commit", "-q", "--allow-empty", "-m", "current")
        self.tool_url = str(tool)

    def cli(self, *args, stdin=b"", extra_env=None):
        env = dict(os.environ)
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENT_KIT_SYNC_HOME", "T3CODE_THREAD_ID", "T3CODE_STATE_DB", "T3CODE_HOME", "CLAUDE_PROJECT_DIR"):
            env.pop(name, None)
        # Keep Git on the path but hide the user's own claude and codex programs.
        git_dir = os.path.dirname(shutil.which("git") or "/usr/bin/git")
        env.update({"HOME": str(self.a.home), "USERPROFILE": str(self.a.home), "T3CODE_HOME": str(self.a.home / ".t3"), "AGENT_KIT_SYNC_NO_BACKGROUND": "1", "PATH": os.pathsep.join([git_dir, os.path.dirname(sys.executable)])})
        env.update(extra_env or {})
        launcher = self.a.layout.launcher
        cmd = [sys.executable, "-I", "-S", str(launcher)] if launcher.exists() else [sys.executable, "-I", "-S", str(ROOT / "bootstrap.py")]
        return processes.run(cmd + list(args), input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=900)   # A sync on a busy computer can take minutes.

    def install(self):
        result = self.cli("setup", "init", "--tool-url", self.tool_url)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        result = self.cli("sync")
        self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())

    def test_registration_and_dispatch_through_launcher(self):
        self.install()
        settings = json.loads(self.a.read(".claude", "settings.json"))
        events = sorted(settings["hooks"])
        self.assertEqual(events, ["PostToolUse", "PreToolUse", "SessionStart", "Stop", "UserPromptSubmit"])
        pre = settings["hooks"]["PreToolUse"][0]
        self.assertEqual(pre["matcher"], "^(?:Bash|PowerShell|Shell)$")
        handler = pre["hooks"][0]
        # One command string, so a program that keeps only type and command keeps a working entry.
        self.assertIn(sorted(handler), (["command", "timeout", "type"], ["command", "shell", "timeout", "type"]))
        self.assertTrue(handler["command"].endswith((" hook claude pre_tool_use", " 'hook' 'claude' 'pre_tool_use'")), handler["command"])
        codex = json.loads(self.a.read(".codex", "hooks.json"))
        self.assertIn("PreToolUse", codex["hooks"])
        # A blocked command: the only hook's exit code 2 and its error text reach the app unchanged.
        payload = json.dumps({"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}, "cwd": str(self.a.home)}).encode()
        result = self.cli("hook", "claude", "pre_tool_use", stdin=payload)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b"", b"Refusing rm -rf."))
        # The open Codex approval alert could not ride on that answer, so the next event shows it, once.
        payload = json.dumps({"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}}).encode()
        self.assertIn("Codex", json.loads(self.cli("hook", "claude", "pre_tool_use", stdin=payload).stdout)["systemMessage"])
        # An allowed command prints nothing
        self.assertEqual(self.cli("hook", "claude", "pre_tool_use", stdin=payload).stdout, b"")
        # A kit hook adds context and names the calling app
        payload = json.dumps({"session_id": "s2", "hook_event_name": "SessionStart"}).encode()
        out = json.loads(self.cli("hook", "codex", "session_start", stdin=payload).stdout)
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("app=codex"), context)
        self.assertIn("Codex", out.get("systemMessage", ""))  # The open Codex approval alert, shown once.
        # A closed hook that crashes blocks the prompt
        payload = json.dumps({"session_id": "s3", "prompt": "hi"}).encode()
        out = json.loads(self.cli("hook", "claude", "user_prompt", stdin=payload).stdout)
        self.assertEqual(out["decision"], "block")

    def test_a_hook_that_opts_in_runs_forked_through_the_launcher(self):
        self.install()
        index = json.loads((self.a.layout.state / "index.json").read_text(encoding="utf-8"))
        by_name = {h["name"]: h for h in index["hooks"]}
        self.assertEqual(by_name["no-rm"]["exclude_tools"], ["read", "search"])
        self.assertEqual(by_name["z-forked"]["exclude_tools"], [])
        self.assertIs(by_name["z-forked"]["fork"], True)
        self.assertNotIn("fork", by_name["no-rm"])
        payload = json.dumps({"session_id": "f1", "hook_event_name": "SessionStart"}).encode()
        for setting, expected in (({}, "isolated=1" if hasattr(os, "fork") and os.name != "nt" else "isolated=0"), ({"AGENT_KIT_SYNC_NO_FORK": "1"}, "isolated=0")):
            with self.subTest(setting=setting):
                out = json.loads(self.cli("hook", "claude", "session_start", stdin=payload, extra_env=setting).stdout)
                self.assertIn(expected, out["hookSpecificOutput"]["additionalContext"].split())

    @unittest.skipUnless(os.name == "nt" and powershell_program() and bash_program(), "Windows with Git Bash and PowerShell only")
    def test_windows_entries_run_in_claude_code_and_cursor(self):
        self.install()
        settings = json.loads(self.a.read(".claude", "settings.json"))
        for event, groups in settings["hooks"].items():
            for group in groups:
                for handler in group["hooks"]:
                    self.assertEqual(sorted(handler), ["command", "timeout", "type"], (event, handler))
                    self.assertTrue(handler["command"].startswith("'"), (event, handler))
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        env = dict(os.environ, HOME=str(self.a.home), USERPROFILE=str(self.a.home), AGENT_KIT_SYNC_NO_BACKGROUND="1")
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENT_KIT_SYNC_HOME"):
            env.pop(name, None)
        blocked = json.dumps({"session_id": "w1", "tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}, "cwd": str(self.a.home)}).encode()
        allowed = json.dumps({"session_id": "w1", "tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(self.a.home)}).encode()
        runs = [("Claude Code in Git Bash", None, lambda c, p, prog: run_like_claude_code(c, p, env))]
        for program in powershell_programs():
            runs.append(("Claude Code in PowerShell", program, lambda c, p, prog: run_like_claude_code_powershell("& " + c, p, env, prog)))
            runs.append(("Cursor", program, lambda c, p, prog: run_like_cursor(c, p, self.tmp, env, prog)))
        for name, program, run in runs:
            with self.subTest(app=name, program=program):
                result = run(command, blocked, program)
                self.assertEqual(result.returncode, 2, result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace"))
                self.assertIn(b"Refusing rm -rf.", result.stderr)
                result = run(command, allowed, program)
                self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace"))

    def test_registration_keeps_other_entries_and_is_idempotent(self):
        other = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "other-tool capture"}]}]}, "theme": "dark"}
        self.a.path(".claude", "settings.json").write_text(json.dumps(other, indent=2))
        self.install()
        first = self.a.read(".claude", "settings.json")
        data = json.loads(first)
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "other-tool capture")
        self.cli("sync")
        self.assertEqual(self.a.read(".claude", "settings.json"), first)

    def test_uninstall_restores(self):
        original = "# Mine\n\nKeep this.\n"
        self.a.path(".claude", "CLAUDE.md").write_text(original)
        other = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}}
        self.a.path(".claude", "settings.json").write_text(json.dumps(other, indent=2) + "\n")
        self.install()
        self.assertIn("agent-kit-sync begin agent-kit-sync/rules", self.a.read(".claude", "CLAUDE.md"))
        result = self.cli("uninstall", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())
        self.assertEqual(self.a.read(".claude", "CLAUDE.md"), original)
        self.assertEqual(json.loads(self.a.read(".claude", "settings.json")), other)
        self.assertFalse(self.a.path(".claude", "skills", "portable-scripts").exists())

    def test_bundled_rules_and_skills_are_installed(self):
        self.install()
        text = self.a.read(".codex", "AGENTS.md")
        self.assertIn("disable MODULE/ITEM", text)
        if sys.platform.startswith("win"):
            wrapper = self.a.layout.bin / "agent-kit-sync.cmd"
            self.assertIn(wrapper.as_posix(), text)
            cmd = ["cmd", "/c", str(wrapper), "--version"]
        else:
            wrapper = self.a.layout.bin / "agent-kit-sync"
            self.assertIn(str(wrapper), text)
            cmd = [str(wrapper), "--version"]
        self.assertTrue(wrapper.is_file())
        result = processes.run(cmd, stdout=subprocess.PIPE, env=dict(os.environ, HOME=str(self.a.home), USERPROFILE=str(self.a.home)), timeout=30)
        self.assertEqual(result.returncode, 0)
        from agent_kit_sync import VERSION
        self.assertIn(VERSION, result.stdout.decode())
        self.assertTrue(self.a.path(".agents", "skills", "agent-kit-sync-setup", "SKILL.md").is_file())

    def test_doctor_and_status(self):
        self.install()
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn("hooks: 4", result.stdout.decode())
        result = self.cli("doctor")
        self.assertIn("Codex has not approved", result.stdout.decode())

    def test_entries_survive_a_rewrite_that_keeps_only_type_and_command(self):
        self.install()
        path = self.a.path(".claude", "settings.json")
        data = json.loads(path.read_text())
        written = {event: [h["timeout"] for g in groups for h in g["hooks"] if "launcher.py" in h["command"]] for event, groups in data["hooks"].items()}
        # Another program rewrites the file and keeps two fields of each handler, as DevBar did.
        for groups in data["hooks"].values():
            for group in groups:
                group["hooks"] = [{"type": h["type"], "command": h["command"]} for h in group["hooks"]]
        path.write_text(json.dumps(data, indent=2))
        if os.name != "nt":
            # Every rewritten entry still runs the launcher for its own event.
            for event, groups in json.loads(path.read_text())["hooks"].items():
                for group in groups:
                    for h in group["hooks"]:
                        self.assertIn("launcher.py", h["command"], (event, h))
                        self.assertTrue(h["command"].endswith(" " + dispatch_event(event)), (event, h))
        result = self.cli("sync")
        self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())
        after = json.loads(path.read_text())
        for event, groups in after["hooks"].items():
            mine = [h for g in groups for h in g["hooks"] if "launcher.py" in h["command"] + " ".join(h.get("args", []))]
            self.assertEqual(len(mine), 1, (event, groups))
            self.assertEqual([mine[0].get("timeout")], written[event], (event, mine[0]))
        result = self.cli("doctor")
        self.assertIn("Claude Code: %d agent-kit-sync hook entries" % len(after["hooks"]), result.stdout.decode())

    def test_exec_form_entries_from_an_earlier_version_are_replaced(self):
        self.install()
        path = self.a.path(".claude", "settings.json")
        data = json.loads(path.read_text())
        # Entries in the form earlier versions wrote: the program, its arguments, and a timeout.
        for groups in data["hooks"].values():
            for group in groups:
                for h in group["hooks"]:
                    if "launcher.py" in h["command"] and "args" not in h:
                        import shlex as _shlex
                        parts = _shlex.split(h["command"])
                        h.clear()
                        h.update({"type": "command", "command": parts[0], "args": parts[1:], "timeout": 60})
        path.write_text(json.dumps(data, indent=2))
        result = self.cli("sync")
        self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())
        after = json.loads(path.read_text())
        for event, groups in after["hooks"].items():
            mine = [h for g in groups for h in g["hooks"] if "launcher.py" in h["command"] + " ".join(h.get("args", []))]
            self.assertEqual(len(mine), 1, (event, groups))
            if os.name != "nt":
                self.assertNotIn("args", mine[0])

    def test_doctor_reports_an_entry_that_runs_only_python(self):
        self.install()
        path = self.a.path(".claude", "settings.json")
        data = json.loads(path.read_text())
        from agent_kit_sync import toml
        python = toml.load_file(self.a.layout.machine_file)["python"]
        data["hooks"]["Stop"].append({"matcher": "", "hooks": [{"type": "command", "command": python}]})
        path.write_text(json.dumps(data, indent=2))
        out = self.cli("doctor").stdout.decode()
        self.assertIn("1 hook entries that run only", out)
        self.assertIn("(Stop)", out)

    def test_doctor_reports_entries_cursor_cannot_run_and_powershell_entries_without_shell(self):
        self.install()
        path = self.a.path(".claude", "settings.json")
        data = json.loads(path.read_text())
        from agent_kit_sync import toml
        from agent_kit_sync.register import windows_hook_command
        python = toml.load_file(self.a.layout.machine_file)["python"]
        launcher = str(self.a.layout.launcher)
        data["hooks"]["Stop"] = [{"matcher": "", "hooks": [{"type": "command", "command": python, "args": ["-I", "-S", launcher, "hook", "claude", "stop"], "timeout": 60}]}]
        data["hooks"]["SessionStart"] = [{"matcher": "", "hooks": [{"type": "command", "command": "& " + windows_hook_command([python, "-I", "-S", launcher, "hook", "claude", "session_start"]), "timeout": 60}]}]
        path.write_text(json.dumps(data, indent=2))
        out = self.cli("doctor").stdout.decode()
        self.assertNotIn("Cursor cannot run", out)
        self.assertIn('no longer set "shell" to "powershell" (SessionStart)', out)
        self.a.path(".cursor").mkdir(exist_ok=True)
        out = self.cli("doctor").stdout.decode()
        self.assertIn("Cursor cannot run 1 agent-kit-sync entries in Claude Code's settings (Stop)", out)

    def test_doctor_reports_git_bash_entries_when_git_bash_is_gone(self):
        from unittest import mock
        from agent_kit_sync import commands, paths, register
        layout = mock.Mock(launcher=Path("launcher.py"))
        data = {"hooks": {
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "'python.exe' '-I' '-S' 'launcher.py' 'hook' 'claude' 'stop'"}]}],
            "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "shell": "powershell", "command": "& 'python.exe' '-I' '-S' 'launcher.py' 'hook' 'claude' 'session_start'"}]}],
        }}
        with mock.patch.object(paths, "os_name", return_value="windows"), mock.patch.object(register, "git_bash", return_value=None):
            self.assertEqual(commands._bash_form_without_git_bash(data, layout), ["Stop"])
        with mock.patch.object(paths, "os_name", return_value="windows"), mock.patch.object(register, "git_bash", return_value="bash.exe"):
            self.assertEqual(commands._bash_form_without_git_bash(data, layout), [])

    def test_missing_version_prints_repair_command(self):
        self.install()
        remove_tree(self.a.layout.tool)
        payload = json.dumps({"session_id": "s1"}).encode()
        result = self.cli("hook", "claude", "session_start", stdin=payload)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"setup again", result.stderr)

    def test_self_update_installs_a_new_commit_and_follows_origin(self):
        self.install()
        from agent_kit_sync import gitops as g
        origin = g.run(self.a.layout.tool_repo, "remote", "get-url", "origin").stdout.decode().strip()
        self.assertEqual(Path(origin).resolve(), Path(self.tool_url).resolve())
        before = (self.a.layout.tool / "current").read_text().strip()
        tool = Path(self.tool_url)
        (tool / "NOTES.md").write_text("new commit\n")
        git(tool, "add", "-A")
        git(tool, "commit", "-q", "-m", "next")
        result = self.cli("update")
        self.assertIn(b"updated", result.stdout, result.stdout + result.stderr)
        after = (self.a.layout.tool / "current").read_text().strip()
        self.assertNotEqual(before, after)

    def test_self_update_keeps_old_version_when_self_test_fails(self):
        self.install()
        before = (self.a.layout.tool / "current").read_text().strip()
        tool = Path(self.tool_url)
        (tool / "agent_kit_sync" / "selftest.py").write_text("import sys\ndef main():\n    return 1\n")
        git(tool, "add", "-A")
        git(tool, "commit", "-q", "-m", "broken")
        result = self.cli("update")
        self.assertIn(b"failed", result.stdout)
        self.assertEqual((self.a.layout.tool / "current").read_text().strip(), before)

    def test_lone_hooks_error_text_survives_when_an_alert_is_added(self):
        self.install()
        note = self.a.layout.config / "modules/guards/hooks/note.py"
        manifest = self.a.layout.config / "modules/guards/module.toml"
        manifest.write_text(manifest.read_text() + '\n[[hooks]]\nname = "note"\nfile = "hooks/note.py"\nevents = ["stop"]\nprotocol = "native"\ntests = ["tests/test_pass.py"]\n')
        note.write_text("import sys\nsys.stdin.read()\nsys.stderr.write('stop note')\n")
        git(self.a.layout.config, "add", "-A")
        git(self.a.layout.config, "commit", "-q", "-m", "note hook")
        self.assertEqual(self.cli("sync", "--offline").returncode, 0)
        payload = json.dumps({"session_id": "s9", "hook_event_name": "Stop"}).encode()
        result = self.cli("hook", "codex", "stop", stdin=payload)
        self.assertEqual(result.stderr, b"stop note")
        self.assertIn("Codex", json.loads(result.stdout)["systemMessage"])  # The open approval alert.
        result = self.cli("hook", "codex", "stop", stdin=payload)
        self.assertEqual((result.stdout, result.stderr), (b"{}", b"stop note"))

    def test_dispatcher_timing(self):
        self.install()
        payload = json.dumps({"session_id": "t", "tool_name": "Read", "tool_input": {}}).encode()
        times = []
        for _ in range(5):
            started = time.perf_counter()
            self.cli("hook", "claude", "pre_tool_use", stdin=payload)
            times.append(time.perf_counter() - started)
        sys.stderr.write(f"\nempty dispatcher path: median {sorted(times)[2] * 1000:.0f} ms\n")


class AlertScopeDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aks-alert-scope-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.layout = self.root / "kit"
        self.state = self.layout / "state"
        self.state.mkdir(parents=True)
        (self.state / "index.json").write_text(json.dumps({"hooks": [], "copies": {}}), encoding="utf-8")

    def _init_repo(self, path: Path, origin: str = "") -> Path:
        path.mkdir(parents=True, exist_ok=True)
        git_dir = path / ".git"
        git_dir.mkdir(exist_ok=True)
        (git_dir / "objects").mkdir(exist_ok=True)
        (git_dir / "refs").mkdir(exist_ok=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        if origin:
            escaped = origin.replace("\\", "\\\\").replace('"', '\\"')
            (git_dir / "config").write_text(f'[remote "origin"]\n\turl = {escaped}\n', encoding="utf-8")
        return path

    def _init_worktree(self, main: Path, wt: Path) -> Path:
        wt_git = main / ".git" / "worktrees" / wt.name
        wt_git.mkdir(parents=True, exist_ok=True)
        (wt_git / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
        (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
        wt.mkdir(parents=True, exist_ok=True)
        (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
        return wt

    def _create_t3_db(self, provider_rows=(), thread_rows=()) -> str:
        import sqlite3
        db = self.root / "t3-state.sqlite"
        if db.exists():
            db.unlink()
        native_expr = "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.nativeThreadRef.nativeId') END"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("CREATE TABLE orchestration_v2_projection_provider_threads (driver TEXT, provider_instance_id TEXT, thread_id TEXT, payload_json TEXT)")
            conn.execute(f"CREATE INDEX idx_native ON orchestration_v2_projection_provider_threads(driver, provider_instance_id, {native_expr}, thread_id) WHERE {native_expr} IS NOT NULL")
            for driver, thread_id, native_id in provider_rows:
                conn.execute(
                    "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, 'inst', ?, ?)",
                    (driver, thread_id, json.dumps({"nativeThreadRef": {"nativeId": native_id}})),
                )
            conn.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT)")
            for thread_id, payload in thread_rows:
                conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)", (thread_id, json.dumps(payload)))
            conn.commit()
        finally:
            conn.close()
        return str(db)

    def _dispatch(self, app: str, event: str, payload: dict, env: dict):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("T3CODE_") and k != "CLAUDE_PROJECT_DIR"}
        clean_env["AGENT_KIT_SYNC_NO_BACKGROUND"] = "1"
        clean_env["T3CODE_HOME"] = str(self.root / ".t3-empty")
        clean_env.update(env)
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")), encoding="utf-8")
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout), \
                mock.patch.dict(os.environ, clean_env, clear=True):
            dispatch.main(self.layout, "launcher", app, event)
        stdout.flush()
        raw = stdout.buffer.getvalue().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def _seen(self, session: str) -> set:
        path = self.state / "seen" / (session.replace("/", "_").replace("\\", "_")[:120] + ".json")
        return set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()

    def test_subagent_and_delegated_sessions_suppress_all_alerts_without_marking_seen(self):
        from agent_kit_sync import alert_scope
        alerts = [
            {"id": "g1", "key": "config", "message": "Config broken.", "command": "agent-kit-sync status"},
            {"id": "m1", "key": "mirror:owner/app", "message": "Mirror refused.", "command": "agent-kit-sync repair"},
        ]
        (self.state / "alerts.json").write_text(json.dumps(alerts), encoding="utf-8")

        # Subagent events suppress all alerts.
        for event in ("subagent_start", "subagent_stop"):
            with self.subTest(event=event):
                self.assertEqual(alert_scope.filter_for_session(alerts, self.layout, {}, event, "claude", {}, {}, {}), [])

        # Native subagent markers suppress alerts.
        for marker in (
            {"agent_id": "a1"},
            {"agent_transcript_path": str(self.root / "sub.jsonl")},
            {"parent_tool_call_id": "call-1"},
            {"subagent_id": "sub-1"},
        ):
            with self.subTest(marker=marker):
                self.assertEqual(alert_scope.filter_for_session(alerts, self.layout, {}, "pre_tool_use", "claude", marker, marker, {}), [])

        # agent_type alone (as in main `claude --agent <name>` sessions) does not suppress alerts.
        kept_agent_type = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {"agent_type": "architect"}, {"agent_type": "architect"}, {})
        self.assertEqual([a["id"] for a in kept_agent_type], ["g1", "m1"])

        # Whitespace-only subagent markers do not suppress alerts.
        kept_blank_marker = alert_scope.filter_for_session(alerts, self.layout, {}, "pre_tool_use", "claude", {"agent_id": "   "}, {"agent_id": "   "}, {})
        self.assertEqual([a["id"] for a in kept_blank_marker], ["g1", "m1"])

        # Codex subagent transcript suppresses alerts; main CLI and unreadable transcripts keep alerts.
        transcript = self.root / "codex-sub.jsonl"
        transcript.write_text(json.dumps({"payload": {"source": {"subagent": {}}}}) + "\n", encoding="utf-8")
        self.assertEqual(alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {}, {"transcript_path": str(transcript)}, {}), [])
        cli_transcript = self.root / "codex-cli.jsonl"
        cli_transcript.write_text(json.dumps({"payload": {"source": "cli"}}) + "\n", encoding="utf-8")
        kept_cli = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {}, {"transcript_path": str(cli_transcript)}, {})
        self.assertEqual([a["id"] for a in kept_cli], ["g1", "m1"])
        bad_transcript = self.root / "codex-bad.jsonl"
        bad_transcript.write_text("not json\n", encoding="utf-8")
        kept_bad = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {}, {"transcript_path": str(bad_transcript)}, {})
        self.assertEqual([a["id"] for a in kept_bad], ["g1", "m1"])

        # Delegated T3 thread prefixes suppress alerts across apps.
        for prefix in ("thread:delegated-task:abc", "thread:subagent:xyz"):
            with self.subTest(prefix=prefix):
                out = self._dispatch("claude", "session_start", {"session_id": "s-del"}, {"T3CODE_THREAD_ID": prefix})
                self.assertEqual(out, {})
                self.assertEqual(self._seen("s-del"), set())

        # Codex and Cursor SQLite lookups win over T3CODE_THREAD_ID.
        for app, sid in (("codex", "codex-s1"), ("cursor", "agent-123")):
            db_del = self._create_t3_db(provider_rows=((app, "thread:delegated-task:1", sid),))
            env_del = {"T3CODE_STATE_DB": db_del}
            payload = {"session_id": sid}
            if app == "cursor":
                payload = {"conversation_id": sid, "cursor_version": "3.27.22"}
            self.assertEqual(alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", app, payload, payload, env_del), [])

            db_main = self._create_t3_db(provider_rows=((app, "plain-main-uuid", sid),))
            env_main = {"T3CODE_STATE_DB": db_main, "T3CODE_THREAD_ID": "thread:delegated-task:stale"}
            kept = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", app, payload, payload, env_main)
            self.assertEqual([a["id"] for a in kept], ["g1", "m1"])

        # Default T3 database path (<T3CODE_HOME>/userdata/statev2.sqlite) is used when T3CODE_STATE_DB is unset.
        t3_home = self.root / "default-t3-home"
        default_db = t3_home / "userdata" / "statev2.sqlite"
        default_db.parent.mkdir(parents=True)
        seeded_db = self._create_t3_db(provider_rows=(("codex", "thread:delegated-task:default", "codex-default"),))
        shutil.copyfile(seeded_db, default_db)
        self.assertEqual(
            alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "codex-default"}, {"session_id": "codex-default"}, {"T3CODE_HOME": str(t3_home)}),
            [],
        )
        # Explicit empty T3CODE_STATE_DB disables the database lookup.
        kept_no_db = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "codex-default"}, {"session_id": "codex-default"}, {"T3CODE_HOME": str(t3_home), "T3CODE_STATE_DB": ""})
        self.assertEqual([a["id"] for a in kept_no_db], ["g1", "m1"])

        # Default home fallback (~/.t3/userdata/statev2.sqlite) is used when neither T3CODE_STATE_DB nor T3CODE_HOME is set.
        fake_home = self.root / "fake-home"
        home_db = fake_home / ".t3" / "userdata" / "statev2.sqlite"
        home_db.parent.mkdir(parents=True)
        shutil.copyfile(seeded_db, home_db)
        with mock.patch.object(alert_scope.Path, "home", return_value=fake_home):
            self.assertEqual(
                alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "codex-default"}, {"session_id": "codex-default"}, {}),
                [],
            )

        # Corrupt SQLite database falls back cleanly without crashing and keeps alerts.
        corrupt_db = self.root / "corrupt.sqlite"
        corrupt_db.write_text("not a sqlite database", encoding="utf-8")
        kept_corrupt_codex = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "codex-s1"}, {"session_id": "codex-s1"}, {"T3CODE_STATE_DB": str(corrupt_db)})
        self.assertEqual([a["id"] for a in kept_corrupt_codex], ["g1", "m1"])
        kept_corrupt_launched = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {}, {"T3CODE_THREAD_ID": "mcp:launch:12345", "T3CODE_STATE_DB": str(corrupt_db)})
        self.assertEqual([a["id"] for a in kept_corrupt_launched], ["g1", "m1"])

        # Ambiguous SQLite match (two threads share the same native session ID) falls back to T3CODE_THREAD_ID.
        db_dup = self._create_t3_db(provider_rows=(
            ("codex", "thread:delegated-task:dup-1", "shared-sid"),
            ("codex", "plain-main-dup-2", "shared-sid"),
        ))
        kept_dup_main = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "shared-sid"}, {"session_id": "shared-sid"}, {"T3CODE_STATE_DB": db_dup, "T3CODE_THREAD_ID": "plain-main-env"})
        self.assertEqual([a["id"] for a in kept_dup_main], ["g1", "m1"])
        kept_dup_del = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "codex", {"session_id": "shared-sid"}, {"session_id": "shared-sid"}, {"T3CODE_STATE_DB": db_dup, "T3CODE_THREAD_ID": "thread:delegated-task:env"})
        self.assertEqual(kept_dup_del, [])

        # Cross-machine mcp:launch: thread with delegatedFrom is suppressed; ordinary launched thread delivers.
        launched = "mcp:launch:12345"
        db_launched_del = self._create_t3_db(thread_rows=((launched, {"delegatedFrom": {"threadId": "parent-1"}}),))
        self.assertEqual(alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {}, {"T3CODE_THREAD_ID": launched, "T3CODE_STATE_DB": db_launched_del}), [])

        db_launched_main = self._create_t3_db(thread_rows=((launched, {"title": "top-level"}),))
        kept = alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {}, {"T3CODE_THREAD_ID": launched, "T3CODE_STATE_DB": db_launched_main})
        self.assertEqual([a["id"] for a in kept], ["g1", "m1"])

        # End-to-end: suppressed alert is not marked seen; next main call sees it.
        out = self._dispatch("claude", "session_start", {"session_id": "s-main", "agent_id": "child"}, {})
        self.assertEqual(out, {})
        self.assertEqual(self._seen("s-main"), set())
        out = self._dispatch("claude", "session_start", {"session_id": "s-main"}, {})
        self.assertIn("Config broken.", out["systemMessage"])
        self.assertIn("Mirror refused.", out["systemMessage"])
        self.assertEqual(self._seen("s-main"), {"g1", "m1"})

    def test_repository_specific_alerts_scope_without_subprocesses(self):
        from agent_kit_sync import alert_scope, gitops
        mobile = self._init_repo(self.root / "projects" / "mobile-app", "https://github.com/org/mobile-app.git")
        mobile_sub = mobile / "src" / "screens"
        mobile_sub.mkdir(parents=True)
        mobile_wt = self._init_worktree(mobile, self.root / "worktrees" / "mobile-wt")
        backend = self._init_repo(self.root / "projects" / "cloud-backend", "https://github.com/org/cloud-backend.git")
        backend_wt = self._init_worktree(backend, self.root / "worktrees" / "backend-wt")
        aks_main = self._init_repo(self.root / "projects" / "agent-kit-sync", "https://github.com/myorg/agent-kit-sync.git")
        (aks_main / "agent_kit_sync").mkdir()
        (aks_main / "agent_kit_sync" / "__init__.py").write_text("", encoding="utf-8")
        (aks_main / "bootstrap.py").write_text("", encoding="utf-8")
        aks_wt = self._init_worktree(aks_main, self.root / "worktrees" / "aks-wt")
        aks_renamed = self._init_repo(self.root / "projects" / "renamed-sync", "https://github.com/org/other-name.git")
        (aks_renamed / "agent_kit_sync").mkdir()
        (aks_renamed / "agent_kit_sync" / "__init__.py").write_text("", encoding="utf-8")
        (aks_renamed / "bootstrap.py").write_text("", encoding="utf-8")
        tool_repo = self.layout / "tool" / "repo.git"
        tool_repo.mkdir(parents=True)
        (tool_repo / "config").write_text('[remote "origin"]\n\turl = https://github.com/myorg/agent-kit-sync.git\n', encoding="utf-8")
        aks_origin_ssh = self._init_repo(self.root / "elsewhere" / "tool-ssh", "git@github.com:myorg/agent-kit-sync.git")
        unrelated_same_name = self._init_repo(self.root / "elsewhere" / "agent-kit-sync", "https://github.com/other-org/agent-kit-sync.git")
        plain = self.root / "plain-dir"
        plain.mkdir()
        origin_only = self._init_repo(self.root / "elsewhere" / "origin-match", "git@github.com:org/mobile-app.git")
        scope_only = self._init_repo(self.root / "projects" / "scope-repo")
        scope_only_wt = self._init_worktree(scope_only, self.root / "worktrees" / "scope-wt")
        mirrors_only = self._init_repo(self.root / "projects" / "mirrors-only")
        mirrors_only_wt = self._init_worktree(mirrors_only, self.root / "worktrees" / "mirrors-only-wt")
        other_scope = self._init_repo(self.root / "projects" / "other-scope", "https://github.com/other-org/dup-repo.git")
        (self.state / "mirrors.json").write_text(
            json.dumps({
                "org/mobile-app": {"root": str(mobile)},
                "org/mirrors-only": {"root": str(mirrors_only)},
            }),
            encoding="utf-8",
        )
        index = {
            "hooks": [],
            "copies": {},
            "scope": {
                "projects": {
                    "scope-repo": {"root": str(scope_only), "common_dir": str(scope_only / ".git")},
                    "dup-repo": {"root": str(other_scope), "common_dir": str(other_scope / ".git")},
                }
            },
        }
        (self.state / "index.json").write_text(json.dumps(index), encoding="utf-8")

        mobile_alerts = [
            {"id": "m0", "key": "mirror:org/mobile-app", "message": "mirror"},
            {"id": "m1", "key": "mirror-start:org/mobile-app", "message": "start"},
            {"id": "m2", "key": "mirror-loop:org/mobile-app", "message": "loop"},
            {"id": "m3", "key": "mirror-cap:org/mobile-app", "message": "cap"},
            {"id": "m4", "key": "mirror-edited:org/mobile-app:.agents/agents/a.md", "message": "edited"},
            {"id": "m5", "key": f"project-skill:m/s|{mobile}", "message": "skill"},
            {"id": "m6", "key": f"project-skill:project:{len(str(mobile))}:{mobile}|.claude|m/s|f.md", "message": "copy"},
            {"id": "m7", "key": f"project-hook:{mobile}", "message": "hook"},
            {"id": "m8", "key": "custom-with-meta", "repository": "org/mobile-app", "root": str(mobile), "message": "meta"},
            {"id": "m9", "key": "mirror:org/scope-repo", "message": "scope"},
            {"id": "m10", "key": "mirror:org/dup-repo", "message": "dup"},
            {"id": "m11", "key": "mirror:org/mirrors-only", "message": "mirrors-only"},
        ]
        # Only m0..m8 match mobile; m9 matches scope_only via scope.projects; m10 belongs to a different owner than other_scope;
        # m11 matches mirrors_only via mirrors.json.
        global_keys = (
            "config", "register", "register-kiro", "tests:m/h", "tool-update", "vault-passphrase",
            "vault-unsafe:m/v", "codex-approval", "new-apps", "history", "unfinished-merge", "kept:x",
            "deletions", "settings:x", "mcp:claude", "run", "project-scope:mobile-app", "custom-alert",
        )
        global_alerts = [{"id": f"g-{k}", "key": k, "message": k} for k in global_keys]
        waiting_alert = [{"id": "w1", "key": "mirror-start:org/mobile-app", "message": "wait", "waiting": True}]
        all_alerts = mobile_alerts + global_alerts
        (self.state / "alerts.json").write_text(json.dumps(all_alerts + waiting_alert), encoding="utf-8")

        mobile_ids = [f"m{i}" for i in range(9)]
        global_ids = [a["id"] for a in global_alerts]
        all_ids = [a["id"] for a in all_alerts]

        with mock.patch.object(processes, "run", side_effect=AssertionError("no subprocess allowed")), \
                mock.patch.object(gitops, "run", side_effect=AssertionError("no git subprocess allowed")):
            self.assertEqual(alert_scope.filter_for_session([], self.layout, index, "session_start", "claude", {}, {"cwd": str(backend)}, {}), [])
            self.assertEqual(alert_scope.filter_for_session(global_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(backend)}, {}), global_alerts)

            # Matching main checkout, subdirectory, and linked worktree see all mobile alerts.
            for folder in (mobile, mobile_sub, mobile_wt):
                with self.subTest(match=folder):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(folder)}, {})]
                    self.assertEqual(kept, mobile_ids + global_ids)

            # A separate clone matching only GitHub origin matches repository-keyed alerts, not another checkout's root-only alerts.
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(origin_only)}, {})]
            self.assertEqual(kept, ["m0", "m1", "m2", "m3", "m4", "m8"] + global_ids)

            # Scope.projects match without origin URL or mirrors.json entry, while a same-named project under another owner is skipped.
            for folder in (scope_only, scope_only_wt):
                with self.subTest(scope_only=folder):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(folder)}, {})]
                    self.assertEqual(kept, ["m9"] + global_ids)
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(other_scope)}, {})]
            self.assertEqual(kept, global_ids)

            # Mirrors.json match without origin URL or scope.projects entry.
            for folder in (mirrors_only, mirrors_only_wt):
                with self.subTest(mirrors_only=folder):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(folder)}, {})]
                    self.assertEqual(kept, ["m11"] + global_ids)

            # CLAUDE_PROJECT_DIR scopes Claude sessions when cwd is absent.
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {}, {"CLAUDE_PROJECT_DIR": str(mobile)})]
            self.assertEqual(kept, mobile_ids + global_ids)
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {}, {"CLAUDE_PROJECT_DIR": str(backend)})]
            self.assertEqual(kept, global_ids)

            # Unrelated repo, its linked worktree, and an unrelated repo named agent-kit-sync keep only global alerts.
            for folder in (backend, backend_wt, unrelated_same_name):
                with self.subTest(unrelated=folder):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(folder)}, {})]
                    self.assertEqual(kept, global_ids)

            # Verified agent-kit-sync checkouts and clones matching the installed tool origin see all alerts.
            for folder in (aks_main, aks_wt, aks_renamed, aks_origin_ssh):
                with self.subTest(aks=folder):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": str(folder)}, {})]
                    self.assertEqual(kept, all_ids)

            # Non-repository directory, missing cwd, and empty cwd see all alerts.
            for payload in ({"cwd": str(plain)}, {"cwd": str(self.root / "missing")}, {}):
                with self.subTest(non_repo=payload):
                    kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "claude", {}, payload, {})]
                    self.assertEqual(kept, all_ids)

            # Multi-root Cursor and Antigravity workspaces.
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "cursor", {"workspace_roots": [str(backend), str(mobile)]}, {}, {})]
            self.assertEqual(kept, mobile_ids + global_ids)
            kept = [a["id"] for a in alert_scope.filter_for_session(all_alerts, self.layout, index, "session_start", "antigravity", {"workspacePaths": [str(backend), str(backend_wt)]}, {}, {})]
            self.assertEqual(kept, global_ids)

            # Windows case-insensitive path matching.
            if os.name == "nt":
                upper_mobile = str(mobile).upper().replace("\\", "/")
                kept = [a["id"] for a in alert_scope.filter_for_session(mobile_alerts, self.layout, index, "session_start", "claude", {}, {"cwd": upper_mobile}, {})]
                self.assertEqual(kept, mobile_ids)

        # End-to-end dispatch in unrelated repo delivers global alerts and leaves repo and waiting alerts unseen.
        out = self._dispatch("claude", "session_start", {"session_id": "s-backend", "cwd": str(backend)}, {})
        self.assertIn("config", out["systemMessage"])
        self.assertNotIn("Mirror", out["systemMessage"])
        self.assertEqual(self._seen("s-backend"), set(global_ids))

        # End-to-end dispatch in unrelated repo named agent-kit-sync also keeps repo alerts unseen.
        out = self._dispatch("claude", "session_start", {"session_id": "s-other-aks", "cwd": str(unrelated_same_name)}, {})
        self.assertIn("config", out["systemMessage"])
        self.assertEqual(self._seen("s-other-aks"), set(global_ids))

        # Desktop notification helper stays unaffected and global alerts remain open for status.
        self.assertEqual(len(dispatch.unseen_alerts(str(self.state), "s-backend")), len(mobile_alerts))

    def test_project_alerts_record_root_metadata(self):
        from types import SimpleNamespace
        from agent_kit_sync import placement
        from agent_kit_sync.engine import Engine
        from agent_kit_sync.paths import Layout
        from agent_kit_sync.plan import Plan
        from agent_kit_sync.state import Alerts

        layout = Layout(self.layout)
        alerts = Alerts(layout)
        repo = self.root / "projects" / "hook-repo"
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "config", "hook.agent-kit-sync.command", "echo foreign")
        fake_engine = SimpleNamespace(
            layout=layout,
            machine=SimpleNamespace(python=sys.executable),
            index=SimpleNamespace(project_hooks={}),
            alerts=alerts,
        )
        placement._set_hook(fake_engine, str(repo), {})
        hook_alert = next(a for a in alerts.open() if a["key"] == f"project-hook:{repo}")
        self.assertEqual(hook_alert["root"], str(repo))

        missing = self.root / "projects" / "missing-repo"
        placement._each(fake_engine, str(missing), mock.Mock(side_effect=OSError("boom")))
        each_alert = next(a for a in alerts.open() if a["key"] == f"project-hook:{missing}")
        self.assertEqual(each_alert["root"], str(missing))

        # Engine._raise_project_alerts records main root on project-skill alert.
        mobile = self.root / "projects" / "mobile-app"
        mobile.mkdir(parents=True)
        eng = mock.MagicMock()
        eng.alerts = alerts
        eng._refusals = {("m/s", str(mobile)): [(str(mobile), str(mobile / ".claude" / "skills" / "s"), "Left alone.", "")]}
        eng._recovered = set()
        eng.frozen.return_value = False
        Engine._raise_project_alerts(eng, Plan())
        skill_alert = next(a for a in alerts.open() if a["key"] == f"project-skill:m/s|{mobile}")
        self.assertEqual(skill_alert["root"], str(mobile))

        # Engine.recover records main_root (falling back to project_root) on unconfirmed project-skill alert.
        from agent_kit_sync.fsutil import sha256
        mobile_main = self._init_repo(self.root / "projects" / "mobile-rec", "https://github.com/org/mobile-rec.git")
        mobile_wt = self._init_worktree(mobile_main, self.root / "worktrees" / "mobile-rec-wt")
        target = mobile_wt / ".claude" / "skills" / "s" / "SKILL.md"
        target.parent.mkdir(parents=True)
        data = b"skill contents\n"
        target.write_bytes(data)
        copy_key = f"project:{len(str(mobile_wt))}:{mobile_wt}|.claude|m/s|SKILL.md"
        rec_eng = mock.MagicMock()
        rec_eng.alerts = alerts
        rec_eng.journal.pending.return_value = {
            "entries": [{
                "copy_key": copy_key,
                "path": str(target),
                "hash": sha256(data),
                "project_root": str(mobile_wt),
                "index": {"path": str(target), "project_root": str(mobile_wt), "main_root": str(mobile_main), "item_key": "m/s"},
            }]
        }
        rec_eng.index.copies = {}
        rec_eng._tracked = {}
        rec_eng._recovered = set()
        with mock.patch("agent_kit_sync.engine.project_skills.safe_path", return_value=True):
            Engine.recover(rec_eng)
        rec_alert = next(a for a in alerts.open() if a["key"] == f"project-skill:{copy_key}")
        self.assertEqual(rec_alert["root"], str(mobile_main))
        # Removing the linked worktree must not hide the alert from the surviving main checkout.
        remove_tree(mobile_wt)
        self.assertFalse(mobile_wt.exists())
        from agent_kit_sync import alert_scope
        self.assertEqual(
            alert_scope.filter_for_session([rec_alert], self.layout, {}, "session_start", "claude", {}, {"cwd": str(mobile_main)}, {}),
            [rec_alert],
        )
        other_repo = self._init_repo(self.root / "projects" / "other-rec", "https://github.com/org/other-rec.git")
        self.assertEqual(
            alert_scope.filter_for_session([rec_alert], self.layout, {}, "session_start", "claude", {}, {"cwd": str(other_repo)}, {}),
            [],
        )

        # Raising an already-open alert refreshes repository and root metadata (and clears them when omitted).
        opened = alerts.raise_("mirror:org/upgraded", "initial")
        self.assertNotIn("repository", opened)
        self.assertNotIn("root", opened)
        refreshed = alerts.raise_("mirror:org/upgraded", "updated", repository="org/upgraded", root=str(mobile_main))
        self.assertEqual(refreshed["id"], opened["id"])
        self.assertEqual(refreshed["repository"], "org/upgraded")
        self.assertEqual(refreshed["root"], str(mobile_main))
        cleared = alerts.raise_("mirror:org/upgraded", "cleared")
        self.assertEqual(cleared["id"], opened["id"])
        self.assertNotIn("repository", cleared)
        self.assertNotIn("root", cleared)

    def test_tool_origin_matching_preserves_path_and_userinfo_case(self):
        from agent_kit_sync import alert_scope

        mobile = self._init_repo(self.root / "projects" / "case-mobile", "https://github.com/org/case-mobile.git")
        (self.state / "mirrors.json").write_text(json.dumps({"org/case-mobile": {"root": str(mobile)}}), encoding="utf-8")
        alerts = [
            {"id": "m0", "key": "mirror:org/case-mobile", "message": "mirror"},
            {"id": "g0", "key": "config", "message": "config"},
        ]
        tool_repo = self.layout / "tool" / "repo.git"
        tool_repo.mkdir(parents=True, exist_ok=True)
        cases = [
            (
                "https",
                "https://git.example.com/Org/Tool.git",
                ["HTTPS://GIT.EXAMPLE.COM/Org/Tool"],
                ["https://git.example.com/org/tool.git"],
            ),
            (
                "scp",
                "git@git.example.com:Org/Tool.git",
                ["git@GIT.EXAMPLE.COM:Org/Tool"],
                ["git@git.example.com:org/tool.git"],
            ),
            (
                "file",
                "file:///srv/Git/Tool.git",
                ["/srv/Git/Tool"],
                ["file:///srv/git/tool.git"],
            ),
            (
                "file-single-decode",
                "file:///srv/Git/Tool%20Name.git",
                ["/srv/Git/Tool Name.git"],
                ["file:///srv/Git/Tool%2520Name.git"],
            ),
            (
                "ssh-userinfo",
                "ssh://Git@git.example.com/Org/Tool.git",
                ["ssh://Git@GIT.EXAMPLE.COM/Org/Tool"],
                ["ssh://git@git.example.com/Org/Tool.git"],
            ),
        ]
        if os.name == "nt":
            cases += [
                (
                    "win-file-single-decode",
                    "file:///C:/Repos/Tool%20Name.git",
                    ["C:/Repos/Tool Name.git"],
                    ["file:///C:/Repos/Tool%2520Name.git"],
                ),
                (
                    "win-unc",
                    "file://server/share/Tool.git",
                    ["\\\\server\\share\\Tool.git", "//server/share/Tool.git"],
                    ["file://server/share/Tool%2520Name.git"],
                ),
                (
                    "win-unc-single-decode",
                    "file://server/share/Tool%20Name.git",
                    ["\\\\server\\share\\Tool Name.git"],
                    ["file://server/share/Tool%2520Name.git"],
                ),
            ]
        for label, tool_url, matching_urls, different_urls in cases:
            escaped_tool = tool_url.replace("\\", "\\\\").replace('"', '\\"')
            (tool_repo / "config").write_text(f'[remote "origin"]\n\turl = {escaped_tool}\n', encoding="utf-8")
            for index_num, url in enumerate(matching_urls):
                repo = self._init_repo(self.root / "case-repos" / f"{label}-match-{index_num}", url)
                with self.subTest(label=label, match=url):
                    kept = [a["id"] for a in alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {"cwd": str(repo)}, {})]
                    self.assertEqual(kept, ["m0", "g0"])
            for index_num, url in enumerate(different_urls):
                repo = self._init_repo(self.root / "case-repos" / f"{label}-diff-{index_num}", url)
                with self.subTest(label=label, diff=url):
                    kept = [a["id"] for a in alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {"cwd": str(repo)}, {})]
                    self.assertEqual(kept, ["g0"])

        if os.name == "nt":
            # Verify against the escaped backslash form that real `git config` writes on Windows.
            (tool_repo / "config").write_text('[remote "origin"]\n\turl = file://server/share/Tool.git\n', encoding="utf-8")
            real_unc = self.root / "case-repos" / "real-git-unc"
            real_unc.mkdir(parents=True, exist_ok=True)
            git(real_unc, "init", "-q")
            git(real_unc, "config", "remote.origin.url", r"\\server\share\Tool.git")
            kept = [a["id"] for a in alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {"cwd": str(real_unc)}, {})]
            self.assertEqual(kept, ["m0", "g0"])

        # Malformed origin URLs must not crash alert filtering or match a valid tool origin.
        (tool_repo / "config").write_text('[remote "origin"]\n\turl = https://git.example.com/Org/Tool.git\n', encoding="utf-8")
        self.assertEqual(alert_scope._normalize_url("https://[abc/x"), "https://[abc/x")
        malformed_repo = self._init_repo(self.root / "case-repos" / "malformed", "https://[abc/x")
        kept = [a["id"] for a in alert_scope.filter_for_session(alerts, self.layout, {}, "session_start", "claude", {}, {"cwd": str(malformed_repo)}, {})]
        self.assertEqual(kept, ["g0"])

    def test_origin_url_parser_handles_quotes_comments_escapes_and_later_sections(self):
        from agent_kit_sync import alert_scope

        git_dir = self.root / "parser-repo" / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "config").write_text(
            '[core]\n'
            '\tbare = false\n'
            '[remote "origin"]\n'
            '\turl = "https://git.example.com/org/repo#frag" # trailing comment\n'
            '\turl = https://git.example.com/org/plain.git ; semicolon comment\n'
            '\turl = \\\\\\\\server\\\\share\\\\Tool.git\n'
            '\turl = "C:\\\\Repos\\\\Quoted \\"Tool\\".git"\n'
            '[submodule "sub"]\n'
            '\turl = https://git.example.com/org/sub.git\n'
            '[remote "upstream"]\n'
            '\turl = https://git.example.com/org/upstream.git\n',
            encoding="utf-8",
        )
        self.assertEqual(
            alert_scope._origin_urls(git_dir),
            [
                "https://git.example.com/org/repo#frag",
                "https://git.example.com/org/plain.git",
                r"\\server\share\Tool.git",
                'C:\\Repos\\Quoted "Tool".git',
            ],
        )


if __name__ == "__main__":
    unittest.main()
