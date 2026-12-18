"""Tests for OS credential-store passphrase access across Windows, macOS, and Linux."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT  # noqa: F401

from agent_kit_sync import keychain
from agent_kit_sync.paths import Layout


class KeychainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.layout = Layout(self.base / ".agent-kit-sync")
        self.layout.root.mkdir(parents=True)
        self.store_file = self.base / "keychain.json"
        self._saved_env = {
            k: os.environ.get(k)
            for k in (keychain.ENV_PASSPHRASE, keychain.ENV_BACKEND, keychain.ENV_FILE)
        }
        for k in self._saved_env:
            os.environ.pop(k, None)
        os.environ[keychain.ENV_BACKEND] = "file"
        os.environ[keychain.ENV_FILE] = str(self.store_file)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_file_backend_roundtrip_and_named_vaults(self) -> None:
        self.assertIsNone(keychain.get_passphrase(self.layout))
        backend = keychain.set_passphrase(self.layout, "correct horse battery staple")
        self.assertEqual(backend, "file")
        self.assertEqual(keychain.get_passphrase(self.layout), "correct horse battery staple")

        keychain.set_passphrase(self.layout, "second vault secret", vault="work")
        self.assertEqual(keychain.get_passphrase(self.layout, vault="work"), "second vault secret")
        self.assertEqual(keychain.get_passphrase(self.layout), "correct horse battery staple")

        self.assertTrue(keychain.delete_passphrase(self.layout, vault="work"))
        self.assertFalse(keychain.delete_passphrase(self.layout, vault="work"))
        self.assertIsNone(keychain.get_passphrase(self.layout, vault="work"))
        self.assertEqual(keychain.get_passphrase(self.layout), "correct horse battery staple")

        self.assertTrue(keychain.delete_passphrase(self.layout))
        self.assertFalse(self.store_file.exists())

    def test_validation_and_env_override(self) -> None:
        with self.assertRaises(keychain.KeychainError):
            keychain.set_passphrase(self.layout, "short")
        with self.assertRaises(keychain.KeychainError):
            keychain.set_passphrase(self.layout, "valid-passphrase", vault="bad vault")
        os.environ[keychain.ENV_PASSPHRASE] = "from-env-override"
        self.assertEqual(keychain.get_passphrase(self.layout), "from-env-override")

    def test_macos_keychain_b64_encoding_and_commands(self) -> None:
        os.environ[keychain.ENV_BACKEND] = "macos-keychain"
        calls = []
        secret = 'line1\n"quote" $pecial! 🔑'
        encoded = "b64:" + base64.b64encode(secret.encode("utf-8")).decode("ascii")

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("input")))
            if cmd[:2] == ["security", "-i"]:
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            if cmd[:2] == ["security", "find-generic-password"]:
                return subprocess.CompletedProcess(cmd, 0, (encoded + "\n").encode("utf-8"), b"")
            if cmd[:2] == ["security", "delete-generic-password"]:
                return subprocess.CompletedProcess(cmd, 44, b"", b"SecKeychainSearchCopyNext: item could not be found")
            raise AssertionError(f"unexpected command: {cmd}")

        with mock.patch("agent_kit_sync.keychain.processes.run", side_effect=fake_run):
            keychain.set_passphrase(self.layout, secret)
            self.assertEqual(keychain.get_passphrase(self.layout), secret)
            self.assertFalse(keychain.delete_passphrase(self.layout))

        self.assertEqual(calls[0][0], ["security", "-i"])
        self.assertIn(encoded.encode("utf-8"), calls[0][1])

    def test_linux_secret_service_with_fallback(self) -> None:
        os.environ[keychain.ENV_BACKEND] = "linux-secret-service"
        with mock.patch("agent_kit_sync.keychain.shutil.which", return_value=None):
            used = keychain.set_passphrase(self.layout, "fallback-passphrase")
            self.assertEqual(used, "file")
            self.assertEqual(keychain.get_passphrase(self.layout), "fallback-passphrase")
            self.assertTrue(keychain.delete_passphrase(self.layout))

        stored = {}

        def fake_run(cmd, **kwargs):
            if cmd[1] == "store":
                stored[cmd[4]] = kwargs["input"].decode("utf-8")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            if cmd[1] == "lookup":
                val = stored.get(cmd[3])
                return subprocess.CompletedProcess(cmd, 0 if val else 1, (val or "").encode("utf-8"), b"")
            if cmd[1] == "clear":
                had = cmd[3] in stored
                stored.pop(cmd[3], None)
                return subprocess.CompletedProcess(cmd, 0 if had else 1, b"", b"")
            raise AssertionError(f"unexpected command: {cmd}")

        with mock.patch("agent_kit_sync.keychain.shutil.which", return_value="/usr/bin/secret-tool"):
            with mock.patch("agent_kit_sync.keychain.processes.run", side_effect=fake_run):
                used = keychain.set_passphrase(self.layout, "secret-tool-passphrase")
                self.assertEqual(used, "linux-secret-service")
                self.assertEqual(keychain.get_passphrase(self.layout), "secret-tool-passphrase")
                self.assertTrue(keychain.delete_passphrase(self.layout))
                self.assertIsNone(keychain.get_passphrase(self.layout))

    def test_windows_credential_manager_mocked(self) -> None:
        os.environ[keychain.ENV_BACKEND] = "windows-credential-manager"
        with mock.patch("agent_kit_sync.keychain._win32_write") as w_write, \
             mock.patch("agent_kit_sync.keychain._win32_read", return_value="win-passphrase") as w_read, \
             mock.patch("agent_kit_sync.keychain._win32_delete", return_value=True) as w_del:
            used = keychain.set_passphrase(self.layout, "win-passphrase")
            self.assertEqual(used, "windows-credential-manager")
            self.assertEqual(keychain.get_passphrase(self.layout), "win-passphrase")
            self.assertTrue(keychain.delete_passphrase(self.layout))
            w_write.assert_called_once()
            w_read.assert_called_once()
            w_del.assert_called_once()


if __name__ == "__main__":
    unittest.main()
