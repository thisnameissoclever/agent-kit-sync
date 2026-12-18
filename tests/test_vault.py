"""Tests for the encrypted credential vault (`[[vault_files]]`) and multi-machine sync."""

from __future__ import annotations

import base64
import json
import shutil
import unittest
from pathlib import Path

from support import IDENTITY, Machine, git, remove_tree

from agent_kit_sync import checks, gitops, keychain, toml, vault
from agent_kit_sync.cli import main as cli_main
from agent_kit_sync.state import Alerts, Held

PASSPHRASE = "vault-test-passphrase-123"


def _create_repo_checkout(machine: Machine, remote_base: Path, folder_name: str, owner_repo: str) -> Path:
    bare = remote_base / (folder_name + ".git")
    git(None, "init", "--bare", "-b", "main", str(bare))
    bare_url = f"https://github.com/{owner_repo}.git"
    projects = Path(machine.machine_data()["projects"])
    projects.mkdir(parents=True, exist_ok=True)
    checkout = projects / folder_name
    git(None, "clone", "-q", str(bare), str(checkout))
    (checkout / "README.md").write_text("# Sample App\n", encoding="utf-8")
    git(checkout, "add", "README.md")
    git(checkout, "commit", "-q", "-m", "initial commit")
    git(checkout, "push", "-q", "origin", "HEAD:main")
    git(checkout, "remote", "set-url", "origin", bare_url)
    return checkout


@unittest.skipUnless(shutil.which("node"), "vault encryption requires Node.js")
class VaultTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self.base = Path(tempfile.mkdtemp(prefix="aks-vault-test-"))
        self.remote = self.base / "remote.git"
        git(None, "init", "--bare", "-b", "main", str(self.remote))
        seed = self.base / "seed"
        git(None, "clone", "-q", str(self.remote), str(seed))
        (seed / "kit.toml").write_text('modules = [{ name = "creds" }]\n', encoding="utf-8")
        mod = seed / "modules" / "creds"
        (mod / "vault").mkdir(parents=True)
        (mod / "module.toml").write_text('description = "Shared vault secrets"\n', encoding="utf-8")
        git(seed, "add", "kit.toml", "modules")
        git(seed, "commit", "-q", "-m", "seed vault module")
        git(seed, "push", "-q", "origin", "HEAD:main")

    def tearDown(self) -> None:
        remove_tree(self.base)

    def _machine(self, name: str) -> Machine:
        return Machine(
            self.base,
            name,
            self.remote,
            apps=("claude", "codex"),
            policy={"new_items": "apply", "code_changes": "apply", "other_changes": "apply", "outgoing": "push"},
        )

    def test_encrypt_decrypt_roundtrip_and_envelope_validation(self) -> None:
        plaintext = b"SUPABASE_ACCESS_TOKEN=sbp_abcdefghijklmnopqrstuvwxyz123456\nSECOND=hello\n"
        bundle = vault.encrypt_bytes(plaintext, PASSPHRASE)
        self.assertTrue(vault.is_valid_envelope(bundle))
        obj = json.loads(bundle.decode("utf-8"))
        self.assertEqual(obj["v"], 1)
        self.assertEqual(obj["cipher"], "aes-256-gcm")
        self.assertEqual(obj["kdf"], "scrypt")
        self.assertEqual(obj["N"], 32768)
        self.assertNotIn(b"sbp_", bundle)
        self.assertEqual(vault.decrypt_bytes(bundle, PASSPHRASE), plaintext)

        binary = bytes(range(256)) * 4
        bin_bundle = vault.encrypt_bytes(binary, PASSPHRASE)
        self.assertEqual(vault.decrypt_bytes(bin_bundle, PASSPHRASE), binary)

        with self.assertRaises(vault.VaultAuthError):
            vault.decrypt_bytes(bundle, "wrong-passphrase-999")

        tag_raw = bytearray(base64.b64decode(obj["tag"]))
        tag_raw[0] ^= 0xFF
        obj["tag"] = base64.b64encode(bytes(tag_raw)).decode("ascii")
        with self.assertRaises(vault.VaultAuthError):
            vault.decrypt_bytes(json.dumps(obj).encode("utf-8"), PASSPHRASE)

        self.assertFalse(vault.is_valid_envelope(b'{"v": 1, "plaintext": "sneaky"}'))

    def test_checker_rejects_supabase_token_and_allows_valid_vault_bundle(self) -> None:
        secret = "SUPABASE_ACCESS_TOKEN=sbp_abcdefghijklmnopqrstuvwxyz123456\n"
        checker = checks.Checker([])
        findings = checker.text_findings("notes.md", secret, own=True)
        self.assertTrue(any("Supabase token" in str(f) for f in findings), findings)

        bundle = vault.encrypt_bytes(secret.encode("utf-8"), PASSPHRASE)
        self.assertEqual(checker.file("modules/creds/vault/app.enc", bundle, own=True, systems=("linux", "macos", "windows")), [])

        fake_enc = b"sbp_abcdefghijklmnopqrstuvwxyz123456"
        fake_findings = checker.file("modules/creds/vault/fake.enc", fake_enc, own=True, systems=("linux", "macos", "windows"))
        self.assertTrue(any("Supabase token" in str(f) for f in fake_findings), fake_findings)

    def test_cross_machine_sync_skips_uncloned_repo_and_syncs_cloned_and_local(self) -> None:
        a = self._machine("a")
        b = self._machine("b")  # Does not clone example-org/sample-app
        c = self._machine("c")

        checkout_a = _create_repo_checkout(a, self.base / "repos", "sample-app", "example-org/sample-app")
        checkout_c = Path(c.machine_data()["projects"]) / "sample-app"
        (checkout_c.parent).mkdir(parents=True, exist_ok=True)
        git(None, "clone", "-q", str(self.base / "repos" / "sample-app.git"), str(checkout_c))
        git(checkout_c, "remote", "set-url", "origin", "https://github.com/example-org/sample-app.git")

        env_file_a = checkout_a / ".env.local"
        env_file_a.write_text("API_KEY=initial-alpha\n", encoding="utf-8")
        local_secret_a = a.home / "supabase.env"
        local_secret_a.write_text("SUPABASE_ACCESS_TOKEN=sbp_abcdefghijklmnopqrstuvwxyz123456\n", encoding="utf-8")

        with a.env():
            keychain.set_passphrase(a.layout, PASSPHRASE)
            code = cli_main(["vault", "add", str(env_file_a), "--module", "creds", "--repository", "example-org/sample-app", "--target", ".env.local", "--name", "sample-env"], launcher=a.layout.launcher)
            self.assertEqual(code, 0)
            code = cli_main(["vault", "add", str(local_secret_a), "--module", "creds", "--target", "supabase.env", "--name", "supabase"], launcher=a.layout.launcher)
            self.assertEqual(code, 0)
        # Adding marked .env.local ignored in .git/info/exclude
        self.assertEqual(gitops.run(checkout_a, "check-ignore", "--no-index", "-q", "--", ".env.local", check=False).returncode, 0)

        _, rep_a = a.sync()
        self.assertEqual(rep_a.errors, [])

        # Machine B does not have sample-app cloned: it must still receive local/secrets/supabase.env and never create Projects/sample-app
        with b.env():
            keychain.set_passphrase(b.layout, PASSPHRASE)
        _, rep_b = b.sync()
        self.assertEqual(rep_b.errors, [])
        self.assertFalse((Path(b.machine_data()["projects"]) / "sample-app").exists())
        self.assertEqual((b.layout.local / "secrets" / "supabase.env").read_text(encoding="utf-8"), "SUPABASE_ACCESS_TOKEN=sbp_abcdefghijklmnopqrstuvwxyz123456\n")

        # Machine C has sample-app cloned: it gets both .env.local and local/secrets/supabase.env
        with c.env():
            keychain.set_passphrase(c.layout, PASSPHRASE)
        _, rep_c = c.sync()
        self.assertEqual(rep_c.errors, [])
        env_file_c = checkout_c / ".env.local"
        self.assertEqual(env_file_c.read_text(encoding="utf-8"), "API_KEY=initial-alpha\n")
        self.assertEqual(gitops.run(checkout_c, "check-ignore", "--no-index", "-q", "--", ".env.local", check=False).returncode, 0)

        # Machine C edits .env.local -> sync carries back -> Machine A receives update
        env_file_c.write_text("API_KEY=rotated-beta\n", encoding="utf-8")
        _, rep_c2 = c.sync()
        self.assertEqual(rep_c2.errors, [])
        self.assertIn("creds/sample-env", rep_c2.edits)

        _, rep_a2 = a.sync()
        self.assertEqual(rep_a2.errors, [])
        self.assertEqual(env_file_a.read_text(encoding="utf-8"), "API_KEY=rotated-beta\n")

    def test_conflict_hold_redacts_secrets_and_resolves_both_ways(self) -> None:
        a = self._machine("a")
        c = self._machine("c")
        checkout_a = _create_repo_checkout(a, self.base / "repos", "sample-app", "example-org/sample-app")
        checkout_c = Path(c.machine_data()["projects"]) / "sample-app"
        checkout_c.parent.mkdir(parents=True, exist_ok=True)
        git(None, "clone", "-q", str(self.base / "repos" / "sample-app.git"), str(checkout_c))
        git(checkout_c, "remote", "set-url", "origin", "https://github.com/example-org/sample-app.git")

        env_a = checkout_a / ".env"
        env_a.write_text("SECRET_TOKEN=alpha-value-111\n", encoding="utf-8")
        env_c = checkout_c / ".env"
        env_c.write_text("SECRET_TOKEN=charlie-local-999\n", encoding="utf-8")

        with a.env():
            keychain.set_passphrase(a.layout, PASSPHRASE)
            self.assertEqual(
                cli_main(["vault", "add", str(env_a), "--module", "creds", "--repository", "example-org/sample-app", "--target", ".env", "--name", "app-env"], launcher=a.layout.launcher),
                0,
            )
        a.sync()

        with c.env():
            keychain.set_passphrase(c.layout, PASSPHRASE)
        # Machine C already has an untracked local .env that differs from the remote bundle -> held conflict, local preserved
        c.sync()
        with c.env():
            held_entries = Held(c.layout).all()
            alerts = Alerts(c.layout).open()
        self.assertEqual(len(held_entries), 1)
        entry = held_entries[0]
        self.assertEqual(entry["kind"], "vault-conflict")
        self.assertIn("different values for: SECRET_TOKEN", entry["summary"])
        self.assertNotIn("alpha-value-111", entry["summary"])
        self.assertNotIn("charlie-local-999", entry["summary"])
        self.assertTrue(any(al["key"] == "vault:creds/app-env" for al in alerts))
        self.assertEqual(env_c.read_text(encoding="utf-8"), "SECRET_TOKEN=charlie-local-999\n")

        # Resolve with use-remote: decrypts Machine A's version onto disk and closes alert
        with c.env():
            code = cli_main(["held", "resolve", entry["id"], "use-remote"], launcher=c.layout.launcher)
            self.assertEqual(code, 0)
            self.assertEqual(Held(c.layout).all(), [])
        self.assertEqual(env_c.read_text(encoding="utf-8"), "SECRET_TOKEN=alpha-value-111\n")

    def test_locked_machine_raises_alert_without_overwriting_and_unlock_recovers(self) -> None:
        a = self._machine("a")
        local_secret = a.home / "token.env"
        local_secret.write_text("TOKEN=supersecret\n", encoding="utf-8")
        with a.env():
            keychain.set_passphrase(a.layout, PASSPHRASE)
            self.assertEqual(cli_main(["vault", "add", str(local_secret), "--module", "creds", "--target", "token.env", "--name", "tok"], launcher=a.layout.launcher), 0)
        a.sync()

        b = self._machine("b")
        # Machine B does not unlock first
        b.sync()
        with b.env():
            open_keys = {al["key"] for al in Alerts(b.layout).open()}
        self.assertIn("vault-passphrase", open_keys)
        self.assertFalse((b.layout.local / "secrets" / "token.env").exists())

        # Now unlock on B and sync -> decrypts and clears alert
        with b.env():
            keychain.set_passphrase(b.layout, PASSPHRASE)
        _, rep_b = b.sync()
        self.assertEqual(rep_b.errors, [])
        self.assertEqual((b.layout.local / "secrets" / "token.env").read_text(encoding="utf-8"), "TOKEN=supersecret\n")
        with b.env():
            open_keys = {al["key"] for al in Alerts(b.layout).open()}
        self.assertNotIn("vault-passphrase", open_keys)

    def test_empty_file_roundtrip_and_validation(self) -> None:
        bundle = vault.encrypt_bytes(b"", PASSPHRASE)
        self.assertTrue(vault.is_valid_envelope(bundle))
        self.assertEqual(vault.decrypt_bytes(bundle, PASSPHRASE), b"")
        self.assertEqual(checks.Checker([]).file("modules/creds/vault/empty.enc", bundle, own=True, systems=("linux", "macos", "windows")), [])

    def test_concurrent_edits_avoid_duplicate_merge_conflict_and_preserve_ask_policy(self) -> None:
        a = self._machine("a")
        b = self._machine("b")
        local_a = a.home / "shared.env"
        local_a.write_text("KEY=v1\n", encoding="utf-8")
        with a.env():
            keychain.set_passphrase(a.layout, PASSPHRASE)
            self.assertEqual(cli_main(["vault", "add", str(local_a), "--module", "creds", "--target", "shared.env", "--name", "shared"], launcher=a.layout.launcher), 0)
        a.sync()
        secret_a = a.layout.local / "secrets" / "shared.env"

        with b.env():
            keychain.set_passphrase(b.layout, PASSPHRASE)
        b.sync()
        local_b = b.layout.local / "secrets" / "shared.env"
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v1\n")

        # Concurrent edit under code_changes="apply": A pushes v2, then B edits to v3 and syncs.
        secret_a.write_text("KEY=v2\n", encoding="utf-8")
        a.sync()
        local_b.write_text("KEY=v3\n", encoding="utf-8")
        b.sync()
        with b.env():
            held_b = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_b], [("vault-conflict", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v3\n")
        with b.env():
            self.assertEqual(cli_main(["held", "resolve", held_b[0]["id"], "use-local"], launcher=b.layout.launcher), 0)
        b.sync()
        a.sync()
        self.assertEqual(secret_a.read_text(encoding="utf-8"), "KEY=v3\n")

        # Concurrent edit under code_changes="ask": B edits local to v4, A pushes v5, B syncs, applies incoming, then gets vault-conflict.
        data_b = b.machine_data()
        data_b["policy"]["code_changes"] = "ask"
        b.write_machine(data_b)
        secret_a.write_text("KEY=v5\n", encoding="utf-8")
        a.sync()
        local_b.write_text("KEY=v4\n", encoding="utf-8")
        b.sync()
        with b.env():
            held_ask = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_ask], [("incoming", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v4\n")
        with b.env():
            self.assertEqual(cli_main(["held", "resolve", held_ask[0]["id"], "apply"], launcher=b.layout.launcher), 0)
        b.sync()
        with b.env():
            held_after = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_after], [("vault-conflict", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v4\n")

        # Resolving with use-local and having A push v6 before B syncs must still raise vault-conflict (never overwrite v4).
        with b.env():
            self.assertEqual(cli_main(["held", "resolve", held_after[0]["id"], "use-local"], launcher=b.layout.launcher), 0)
        secret_a.write_text("KEY=v6\n", encoding="utf-8")
        a.sync()
        b.sync()
        with b.env():
            held_final = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_final], [("incoming", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v4\n")
        with b.env():
            self.assertEqual(cli_main(["held", "resolve", held_final[0]["id"], "apply"], launcher=b.layout.launcher), 0)
        b.sync()
        with b.env():
            held_final2 = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_final2], [("vault-conflict", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v4\n")

        # Switch back to apply, resolve use-local, edit offline, have A push v7, then B syncs online -> still vault-conflict.
        data_b["policy"]["code_changes"] = "apply"
        b.write_machine(data_b)
        with b.env():
            self.assertEqual(cli_main(["held", "resolve", held_final2[0]["id"], "use-local"], launcher=b.layout.launcher), 0)
        b.sync()
        a.sync()
        local_b.write_text("KEY=v8-offline\n", encoding="utf-8")
        b.sync(network=False)
        secret_a.write_text("KEY=v7-remote\n", encoding="utf-8")
        a.sync()
        b.sync(network=True)
        with b.env():
            held_offline = Held(b.layout).all()
        self.assertEqual([(e["kind"], e.get("item_key")) for e in held_offline], [("vault-conflict", "creds/shared")])
        self.assertEqual(local_b.read_text(encoding="utf-8"), "KEY=v8-offline\n")

    def test_custom_folder_name_checkout_discovery(self) -> None:
        a = self._machine("a")
        b = self._machine("b")
        checkout_a = _create_repo_checkout(a, self.base / "repos", "custom-folder-a", "example-org/sample-app")
        checkout_b = Path(b.machine_data()["projects"]) / "different-local-name"
        checkout_b.parent.mkdir(parents=True, exist_ok=True)
        git(None, "clone", "-q", str(self.base / "repos" / "custom-folder-a.git"), str(checkout_b))
        git(checkout_b, "remote", "set-url", "origin", "https://github.com/example-org/sample-app.git")

        env_a = checkout_a / ".env.local"
        env_a.write_text("CUSTOM_DIR=ok\n", encoding="utf-8")
        with a.env():
            keychain.set_passphrase(a.layout, PASSPHRASE)
            code = cli_main(
                ["vault", "add", str(env_a), "--module", "creds", "--repository", "example-org/sample-app", "--target", ".env.local", "--name", "custom-env"],
                launcher=a.layout.launcher,
            )
            self.assertEqual(code, 0)
        _, rep_a = a.sync()
        self.assertEqual(rep_a.errors, [])

        with b.env():
            keychain.set_passphrase(b.layout, PASSPHRASE)
        _, rep_b = b.sync()
        self.assertEqual(rep_b.errors, [])
        self.assertEqual((checkout_b / ".env.local").read_text(encoding="utf-8"), "CUSTOM_DIR=ok\n")
        self.assertFalse((Path(b.machine_data()["projects"]) / "sample-app").exists())


if __name__ == "__main__":
    unittest.main()
