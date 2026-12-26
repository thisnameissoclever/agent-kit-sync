"""OS credential-store access for vault passphrases across Windows, macOS, and Linux."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from . import processes
from .fsutil import atomic_write, private_dir, read_or_none
from .paths import Layout

ENV_PASSPHRASE = "AGENT_KIT_SYNC_VAULT_PASSPHRASE"
ENV_BACKEND = "AGENT_KIT_SYNC_KEYCHAIN_BACKEND"
ENV_FILE = "AGENT_KIT_SYNC_KEYCHAIN_FILE"
SERVICE_PREFIX = "agent-kit-sync:vault:"
ACCOUNT_NAME = "agent-kit-sync"
KEYCHAIN_SECONDS = 120   # The limit on a keychain command; only a stalled one reaches it.


class KeychainError(Exception):
    """The credential store could not read, write, or delete a vault passphrase."""


def _vault_target(vault: str) -> str:
    if not vault or not isinstance(vault, str) or any(ch.isspace() for ch in vault):
        raise KeychainError(f"invalid vault name {vault!r}")
    return f"{SERVICE_PREFIX}{vault}"


def _file_store_path(layout: Layout) -> Path:
    override = os.environ.get(ENV_FILE)
    if override:
        return Path(override)
    return layout.local / "vault-passphrase.json"


def backend_name(layout: Layout) -> str:
    """Which credential backend is active on this machine."""
    forced = os.environ.get(ENV_BACKEND, "").strip().lower()
    if forced:
        return forced
    if os.environ.get(ENV_FILE):
        return "file"
    if sys.platform.startswith("win"):
        return "windows-credential-manager"
    if sys.platform == "darwin":
        return "macos-keychain"
    if shutil.which("secret-tool"):
        return "linux-secret-service"
    return "file"


def _file_read(path: Path, vault: str) -> Optional[str]:
    raw = read_or_none(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(vault)
    return value if isinstance(value, str) and value else None


def _file_write(path: Path, vault: str, passphrase: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    private_dir(path.parent)
    raw = read_or_none(path)
    data = {}
    if raw is not None:
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (ValueError, UnicodeDecodeError):
            data = {}
    data[vault] = passphrase
    atomic_write(path, (json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8"), mode=0o600)


def _file_delete(path: Path, vault: str) -> bool:
    raw = read_or_none(path)
    if raw is None:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict) or vault not in data:
        return False
    del data[vault]
    if data:
        atomic_write(path, (json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8"), mode=0o600)
    else:
        path.unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------- Windows Credential Manager


def _win32_ctypes():
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    return ctypes, advapi32, CREDENTIALW


def _win32_read(target: str) -> Optional[str]:
    ctypes, advapi32, CREDENTIALW = _win32_ctypes()
    pcred = ctypes.POINTER(CREDENTIALW)()
    ok = advapi32.CredReadW(target, 1, 0, ctypes.byref(pcred))
    if not ok:
        err = ctypes.get_last_error()
        if err == 1168:  # ERROR_NOT_FOUND
            return None
        raise KeychainError(f"Windows Credential Manager could not read {target} (error {err})")
    try:
        cred = pcred.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = bytes(ctypes.cast(cred.CredentialBlob, ctypes.POINTER(ctypes.c_ubyte * size)).contents)
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise KeychainError(f"Windows Credential Manager entry {target} is not valid UTF-8") from None
    finally:
        advapi32.CredFree(pcred)


def _win32_write(target: str, passphrase: str) -> None:
    ctypes, advapi32, CREDENTIALW = _win32_ctypes()
    blob = passphrase.encode("utf-8")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIALW()
    cred.Flags = 0
    cred.Type = 1  # CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = "agent-kit-sync encrypted credential vault passphrase"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = buf
    cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = ACCOUNT_NAME
    if not advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise KeychainError(f"Windows Credential Manager could not store {target} (error {err})")


def _win32_delete(target: str) -> bool:
    ctypes, advapi32, _CREDENTIALW = _win32_ctypes()
    if advapi32.CredDeleteW(target, 1, 0):
        return True
    err = ctypes.get_last_error()
    if err == 1168:  # ERROR_NOT_FOUND
        return False
    raise KeychainError(f"Windows Credential Manager could not delete {target} (error {err})")


# ---------------------------------------------------------------- macOS Keychain


def _encode_secret_b64(passphrase: str) -> str:
    return "b64:" + base64.b64encode(passphrase.encode("utf-8")).decode("ascii")


def _decode_secret_b64(raw: str) -> str:
    if raw.startswith("b64:"):
        return base64.b64decode(raw[4:].encode("ascii")).decode("utf-8")
    return raw


def _run(failing: str, cmd: list, **options) -> subprocess.CompletedProcess:
    """Run one keychain command. A stalled one raises KeychainError, which starts with `failing`."""
    try:
        return processes.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=KEYCHAIN_SECONDS, **options)
    except subprocess.TimeoutExpired:
        raise KeychainError(f"{failing}: timed out after {KEYCHAIN_SECONDS} seconds") from None


def _macos_read(target: str) -> Optional[str]:
    result = _run(f"macOS Keychain could not read {target}",
                  ["security", "find-generic-password", "-s", target, "-a", ACCOUNT_NAME, "-w"])
    if result.returncode == 0:
        text = result.stdout.decode("utf-8", "replace").rstrip("\r\n")
        return _decode_secret_b64(text) if text else None
    if result.returncode == 44:  # errSecItemNotFound
        return None
    err = result.stderr.decode("utf-8", "replace").strip()
    if "could not be found" in err.lower():
        return None
    raise KeychainError(f"macOS Keychain could not read {target}: {err or f'exit {result.returncode}'}")


def _macos_write(target: str, passphrase: str) -> None:
    encoded = _encode_secret_b64(passphrase)
    # Pipe through `security -i` so the secret never appears on argv.
    cmd = f"add-generic-password -U -s {target} -a {ACCOUNT_NAME} -w {encoded}\n"
    result = _run(f"macOS Keychain could not store {target}", ["security", "-i"], input=cmd.encode("utf-8"))
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        raise KeychainError(f"macOS Keychain could not store {target}: {err or f'exit {result.returncode}'}")


def _macos_delete(target: str) -> bool:
    result = _run(f"macOS Keychain could not delete {target}", ["security", "delete-generic-password", "-s", target, "-a", ACCOUNT_NAME])
    if result.returncode == 0:
        return True
    err = result.stderr.decode("utf-8", "replace").strip()
    if result.returncode == 44 or "could not be found" in err.lower():
        return False
    raise KeychainError(f"macOS Keychain could not delete {target}: {err or f'exit {result.returncode}'}")


# ---------------------------------------------------------------- Linux Secret Service


def _linux_read(layout: Layout, target: str, vault: str) -> Optional[str]:
    if shutil.which("secret-tool"):
        result = _run(f"secret-tool could not read {target}", ["secret-tool", "lookup", "service", target, "account", ACCOUNT_NAME])
        if result.returncode == 0:
            val = result.stdout.decode("utf-8", "replace").rstrip("\r\n")
            return val or None
    return _file_read(_file_store_path(layout), vault)


def _linux_write(layout: Layout, target: str, vault: str, passphrase: str) -> str:
    if shutil.which("secret-tool"):
        result = _run(f"secret-tool could not store {target}",
                      ["secret-tool", "store", f"--label=agent-kit-sync vault ({vault})", "service", target, "account", ACCOUNT_NAME],
                      input=passphrase.encode("utf-8"))
        if result.returncode == 0:
            return "linux-secret-service"
    _file_write(_file_store_path(layout), vault, passphrase)
    return "file"


def _linux_delete(layout: Layout, target: str, vault: str) -> bool:
    deleted = False
    if shutil.which("secret-tool"):
        result = _run(f"secret-tool could not delete {target}", ["secret-tool", "clear", "service", target, "account", ACCOUNT_NAME])
        if result.returncode == 0:
            deleted = True
    if _file_delete(_file_store_path(layout), vault):
        deleted = True
    return deleted


# ---------------------------------------------------------------- public API


def get_passphrase(layout: Layout, *, vault: str = "default") -> Optional[str]:
    """Return the passphrase for `vault`, or None when not unlocked on this machine."""
    env_val = os.environ.get(ENV_PASSPHRASE)
    if env_val:
        return env_val
    target = _vault_target(vault)
    backend = backend_name(layout)
    if backend == "file":
        return _file_read(_file_store_path(layout), vault)
    if backend == "windows-credential-manager":
        return _win32_read(target)
    if backend == "macos-keychain":
        return _macos_read(target)
    if backend == "linux-secret-service":
        return _linux_read(layout, target, vault)
    raise KeychainError(f"unknown keychain backend {backend!r}")


MIN_PASSPHRASE_LENGTH = 8


def validate_passphrase(passphrase: str) -> None:
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise KeychainError(f"vault passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters")


def set_passphrase(layout: Layout, passphrase: str, *, vault: str = "default") -> str:
    """Store `passphrase` for `vault` in this machine's credential store. Returns the backend used."""
    validate_passphrase(passphrase)
    target = _vault_target(vault)
    backend = backend_name(layout)
    if backend == "file":
        _file_write(_file_store_path(layout), vault, passphrase)
        return "file"
    if backend == "windows-credential-manager":
        _win32_write(target, passphrase)
        return backend
    if backend == "macos-keychain":
        _macos_write(target, passphrase)
        return backend
    if backend == "linux-secret-service":
        return _linux_write(layout, target, vault, passphrase)
    raise KeychainError(f"unknown keychain backend {backend!r}")


def delete_passphrase(layout: Layout, *, vault: str = "default") -> bool:
    """Remove `vault`'s stored passphrase from this machine's credential store."""
    target = _vault_target(vault)
    backend = backend_name(layout)
    if backend == "file":
        return _file_delete(_file_store_path(layout), vault)
    if backend == "windows-credential-manager":
        return _win32_delete(target)
    if backend == "macos-keychain":
        return _macos_delete(target)
    if backend == "linux-secret-service":
        return _linux_delete(layout, target, vault)
    raise KeychainError(f"unknown keychain backend {backend!r}")
