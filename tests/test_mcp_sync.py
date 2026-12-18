"""Tests for cross-app MCP server synchronization and runtime secret injection (`run-mcp`)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from support import IDENTITY, Machine, git, remove_tree

from agent_kit_sync import mcp_sync, toml
from agent_kit_sync.cli import main as cli_main


class McpSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="aks-mcp-test-"))
        self.remote = self.base / "remote.git"
        git(None, "init", "--bare", str(self.remote))
        self.seed = self.base / "seed"
        git(None, "clone", "-q", str(self.remote), str(self.seed))
        (self.seed / "kit.toml").write_text('modules = [{ name = "tools" }]\n', encoding="utf-8")
        mod = self.seed / "modules" / "tools"
        mod.mkdir(parents=True)
        (mod / "module.toml").write_text(
            'description = "Shared MCP servers"\n'
            '[[mcp_servers]]\n'
            'name = "supabase"\n'
            'transport = "stdio"\n'
            'command = "npx"\n'
            'args = ["-y", "@supabase/mcp-server-supabase@latest"]\n'
            'env = { NODE_ENV = "production" }\n'
            'secret_env = { SUPABASE_ACCESS_TOKEN = "supabase.env:SUPABASE_ACCESS_TOKEN" }\n'
            '[[mcp_servers]]\n'
            'name = "vercel"\n'
            'transport = "http"\n'
            'url = "https://mcp.vercel.com"\n'
            'headers = { X-Client = "agent" }\n',
            encoding="utf-8",
        )
        git(self.seed, "add", "kit.toml", "modules")
        git(self.seed, "commit", "-q", "-m", "add mcp servers")
        git(self.seed, "push", "-q", "origin", "HEAD")

    def tearDown(self) -> None:
        remove_tree(self.base)

    def _machine(self, name: str = "m1") -> Machine:
        return Machine(
            self.base,
            name,
            self.remote,
            apps=("antigravity", "claude", "codex", "cursor"),
            policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push"},
        )

    def test_parse_secret_ref_validation(self) -> None:
        self.assertEqual(mcp_sync.parse_secret_ref("supabase.env:SUPABASE_ACCESS_TOKEN"), ("supabase.env", "SUPABASE_ACCESS_TOKEN"))
        self.assertEqual(mcp_sync.parse_secret_ref("nested/prod.env:API_KEY_1"), ("nested/prod.env", "API_KEY_1"))
        self.assertIsNone(mcp_sync.parse_secret_ref("../escape.env:KEY"))
        self.assertIsNone(mcp_sync.parse_secret_ref("file.env:BAD KEY"))
        self.assertIsNone(mcp_sync.parse_secret_ref("no-colon"))

    def test_sync_writes_all_apps_preserves_unmanaged_and_cleans_up_on_remove(self) -> None:
        m = self._machine()
        # Seed unmanaged entries in each app config to verify they stay untouched.
        agy_cfg = m.home / ".gemini" / "config" / "mcp_config.json"
        agy_cfg.parent.mkdir(parents=True, exist_ok=True)
        agy_cfg.write_text(json.dumps({"mcpServers": {"custom": {"command": "echo", "args": ["ok"]}}, "extra": True}), encoding="utf-8")

        t3_cfg = m.home / ".t3" / "userdata" / "settings.json"
        t3_cfg.parent.mkdir(parents=True, exist_ok=True)
        t3_cfg.write_text(json.dumps({"theme": "dark", "mcpServers": {"localOnly": {"command": "echo"}}}), encoding="utf-8")

        claude_cfg = m.home / ".claude.json"
        claude_cfg.write_text(json.dumps({"numStartups": 3, "mcpServers": {"custom": {"command": "echo"}}}), encoding="utf-8")

        codex_cfg = m.home / ".codex" / "config.toml"
        codex_cfg.write_text('model = "gpt-5"\n\n[mcp_servers.custom]\ncommand = "echo"\n', encoding="utf-8")

        cursor_cfg = m.home / ".cursor" / "mcp.json"
        cursor_cfg.write_text(json.dumps({"mcpServers": {"custom": {"command": "echo"}}}), encoding="utf-8")

        _, rep = m.sync()
        self.assertEqual(rep.errors, [])

        # Antigravity, Claude, Cursor: stdio routes through run-mcp wrapper and never exposes plaintext secrets
        for cfg_path in (agy_cfg, claude_cfg, cursor_cfg):
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("custom", loaded["mcpServers"])
            sb = loaded["mcpServers"]["supabase"]
            self.assertIn("run-mcp", sb["args"])
            self.assertIn("tools/supabase", sb["args"])
            self.assertNotIn("sbp_", cfg_path.read_text(encoding="utf-8"))
            vc = loaded["mcpServers"]["vercel"]
            self.assertEqual(vc["url"], "https://mcp.vercel.com")

        # T3 Code settings.json uses `{enabled, transport: {...}}` schema
        t3_loaded = json.loads(t3_cfg.read_text(encoding="utf-8"))
        self.assertIn("localOnly", t3_loaded["mcpServers"])
        t3_sb = t3_loaded["mcpServers"]["supabase"]
        self.assertTrue(t3_sb["enabled"])
        self.assertIn("run-mcp", t3_sb["transport"]["args"])
        self.assertIn("tools/supabase", t3_sb["transport"]["args"])
        t3_vc = t3_loaded["mcpServers"]["vercel"]
        self.assertEqual(t3_vc["transport"]["url"], "https://mcp.vercel.com")
        self.assertEqual(t3_vc["transport"]["headers"], [{"key": "X-Client", "value": "agent"}])

        # Codex config.toml keeps user settings & unmanaged servers while writing managed entries
        codex_text = codex_cfg.read_text(encoding="utf-8")
        codex_parsed = toml.loads(codex_text)
        self.assertEqual(codex_parsed["model"], "gpt-5")
        self.assertEqual(codex_parsed["mcp_servers"]["custom"]["command"], "echo")
        self.assertIn("tools/supabase", codex_parsed["mcp_servers"]["supabase"]["args"])
        self.assertEqual(codex_parsed["mcp_servers"]["vercel"]["url"], "https://mcp.vercel.com")
        self.assertEqual(codex_parsed["mcp_servers"]["vercel"]["http_headers"]["X-Client"], "agent")

        # Uninstall --without-sync removes managed MCP servers cleanly while leaving unmanaged entries intact
        with m.env():
            code = cli_main(["uninstall", "--yes", "--without-sync"], launcher=m.layout.launcher)
            self.assertEqual(code, 0)
        self.assertNotIn("supabase", json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"])
        self.assertIn("custom", json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"])
        codex_after = toml.loads(codex_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("supabase", codex_after.get("mcp_servers", {}))
        self.assertEqual(codex_after["mcp_servers"]["custom"]["command"], "echo")

    def test_run_mcp_injects_secret_env_at_runtime(self) -> None:
        m = self._machine()
        # Replace supabase server command with a Python snippet checking injected env vars.
        out_marker = self.base / "captured-env.json"
        probe_script = self.base / "mcp_probe.py"
        probe_script.write_text(
            "import json, os, sys\n"
            f"open({str(out_marker)!r}, 'w', encoding='utf-8').write(json.dumps({{'tok': os.environ.get('SUPABASE_ACCESS_TOKEN'), 'env': os.environ.get('NODE_ENV')}}))\n",
            encoding="utf-8",
        )
        # Missing secret file -> returns exit code 2 before launching child
        secrets_dir = m.layout.local / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True)
        spec_manifest = {
            "version": 1,
            "servers": {
                "tools/probe": {
                    "name": "probe",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(probe_script)],
                    "env": {"NODE_ENV": "test-mode"},
                    "secret_env": {"SUPABASE_ACCESS_TOKEN": "supabase.env:SUPABASE_ACCESS_TOKEN"},
                }
            },
        }
        mcp_sync.manifest_path(m.layout).parent.mkdir(parents=True, exist_ok=True)
        mcp_sync.manifest_path(m.layout).write_text(json.dumps(spec_manifest), encoding="utf-8")

        self.assertEqual(mcp_sync.run_mcp(m.layout, "tools/probe"), 2)
        self.assertFalse(out_marker.exists())

        (secrets_dir / "supabase.env").write_text("SUPABASE_ACCESS_TOKEN=runtime-secret-token\n", encoding="utf-8")
        with m.env():
            self.assertEqual(mcp_sync.run_mcp(m.layout, "tools/probe"), 0)
        captured = json.loads(out_marker.read_text(encoding="utf-8"))
        self.assertEqual(captured["tok"], "runtime-secret-token")
        self.assertEqual(captured["env"], "test-mode")

    def test_codex_multiline_args_raises_alert_instead_of_crashing(self) -> None:
        m = self._machine()
        codex_cfg = m.home / ".codex" / "config.toml"
        codex_cfg.write_text('[mcp_servers.supabase]\ncommand = "echo"\nargs = [\n  "one",\n  "two"\n]\n', encoding="utf-8")
        _, rep = m.sync()
        self.assertTrue(any("spans several lines" in e for e in rep.errors), rep.errors)
        from agent_kit_sync.state import Alerts
        with m.env():
            open_keys = {al["key"] for al in Alerts(m.layout).open()}
        self.assertIn("mcp:codex", open_keys)

    def test_run_mcp_forwards_stdio_pipes_through_cli(self) -> None:
        import os
        import subprocess
        from agent_kit_sync import processes
        from support import ROOT

        m = self._machine()
        probe_script = self.base / "mcp_stdio_probe.py"
        probe_script.write_text(
            "import json, os, sys\n"
            "req = json.loads(sys.stdin.readline())\n"
            "sys.stdout.write(json.dumps({'echo': req, 'tok': os.environ.get('SUPABASE_ACCESS_TOKEN')}) + '\\n')\n"
            "sys.stdout.flush()\n",
            encoding="utf-8",
        )
        secrets_dir = m.layout.local / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True)
        (secrets_dir / "supabase.env").write_text("SUPABASE_ACCESS_TOKEN=stdio-secret-token\n", encoding="utf-8")
        spec_manifest = {
            "version": 1,
            "servers": {
                "tools/probe": {
                    "name": "probe",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(probe_script)],
                    "env": {},
                    "secret_env": {"SUPABASE_ACCESS_TOKEN": "supabase.env:SUPABASE_ACCESS_TOKEN"},
                }
            },
        }
        mcp_sync.manifest_path(m.layout).parent.mkdir(parents=True, exist_ok=True)
        mcp_sync.manifest_path(m.layout).write_text(json.dumps(spec_manifest), encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if k.upper() != "SUPABASE_ACCESS_TOKEN"}
        env["AGENT_KIT_SYNC_HOME"] = str(m.layout.root)
        env["PYTHONPATH"] = str(ROOT)
        result = processes.run(
            [sys.executable, "-m", "agent_kit_sync", "run-mcp", "tools/probe"],
            input=b'{"ping":1}\n',
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        payload = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(payload, {"echo": {"ping": 1}, "tok": "stdio-secret-token"})


if __name__ == "__main__":
    unittest.main()
