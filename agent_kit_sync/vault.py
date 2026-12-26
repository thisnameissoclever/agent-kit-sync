"""Encrypted credential vault (`[[vault_files]]`): AES-256-GCM bundles synced through the config repo."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

from . import gitops, keychain, processes, project_scope, project_skills
from .fsutil import WINDOWS, ChangedUnderneath, atomic_write, inside_without_links, private_dir, read_or_none, real, sha256
from .model import Item, Machine, Module
from .paths import Layout

VAULT_VERSION = 1
VAULT_CIPHER = "aes-256-gcm"
VAULT_KDF = "scrypt"
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_KEYLEN = 32
SCRYPT_MAXMEM = 256 * 1024 * 1024
ENVELOPE_KEYS = frozenset({"v", "cipher", "kdf", "N", "r", "p", "salt", "iv", "tag", "data"})
MAX_DOTENV_PARSE = 1024 * 1024
NODE_SECONDS = 300   # The limit on a Node crypto call; only a stalled one reaches it.

_NODE_CRYPTO_SCRIPT = r"""
const { constants, createCipheriv, createDecipheriv, generateKeyPairSync, privateDecrypt, publicEncrypt, randomBytes, scryptSync } = require('node:crypto');
let raw = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => { raw += chunk; });
process.stdin.on('end', () => {
  let req = null;
  try {
    req = JSON.parse(raw);
    const pass = Buffer.from(String(req.passphrase || ''), 'utf8');
    if (req.op === 'encrypt') {
      const plain = Buffer.from(req.data_b64 || '', 'base64');
      const salt = randomBytes(16);
      const iv = randomBytes(12);
      const N = 32768, r = 8, p = 1;
      const key = scryptSync(pass, salt, 32, { N, r, p, maxmem: 256 * 1024 * 1024 });
      const cipher = createCipheriv('aes-256-gcm', key, iv);
      const enc = Buffer.concat([cipher.update(plain), cipher.final()]);
      const tag = cipher.getAuthTag();
      const env = {
        v: 1,
        cipher: 'aes-256-gcm',
        kdf: 'scrypt',
        N, r, p,
        salt: salt.toString('base64'),
        iv: iv.toString('base64'),
        tag: tag.toString('base64'),
        data: enc.toString('base64'),
      };
      process.stdout.write(JSON.stringify({ ok: true, bundle_b64: Buffer.from(JSON.stringify(env, null, 2) + '\n', 'utf8').toString('base64') }));
    } else if (req.op === 'decrypt') {
      const env = JSON.parse(Buffer.from(req.bundle_b64 || '', 'base64').toString('utf8'));
      if (!env || env.v !== 1 || env.cipher !== 'aes-256-gcm' || env.kdf !== 'scrypt') {
        process.stdout.write(JSON.stringify({ ok: false, code: 'format', error: 'Invalid encrypted vault envelope.' }));
        return;
      }
      const N = Number(env.N || 32768), r = Number(env.r || 8), p = Number(env.p || 1);
      const salt = Buffer.from(String(env.salt || ''), 'base64');
      const iv = Buffer.from(String(env.iv || ''), 'base64');
      const tag = Buffer.from(String(env.tag || ''), 'base64');
      const data = Buffer.from(String(env.data || ''), 'base64');
      const key = scryptSync(pass, salt, 32, { N, r, p, maxmem: 256 * 1024 * 1024 });
      const decipher = createDecipheriv('aes-256-gcm', key, iv);
      decipher.setAuthTag(tag);
      const plain = Buffer.concat([decipher.update(data), decipher.final()]);
      process.stdout.write(JSON.stringify({ ok: true, data_b64: plain.toString('base64') }));
    } else if (req.op === 'enroll_keygen') {
      const { publicKey, privateKey } = generateKeyPairSync('rsa', {
        modulusLength: 2048,
        publicKeyEncoding: { type: 'spki', format: 'pem' },
        privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
      });
      process.stdout.write(JSON.stringify({ ok: true, public_pem: publicKey, private_pem: privateKey }));
    } else if (req.op === 'enroll_seal') {
      const pub = String(req.public_pem || '');
      const secret = Buffer.from(String(req.secret || ''), 'utf8');
      const sealed = publicEncrypt(
        { key: pub, padding: constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' },
        secret
      );
      process.stdout.write(JSON.stringify({ ok: true, box_b64: sealed.toString('base64') }));
    } else if (req.op === 'enroll_open') {
      const priv = String(req.private_pem || '');
      const box = Buffer.from(String(req.box_b64 || ''), 'base64');
      const opened = privateDecrypt(
        { key: priv, padding: constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' },
        box
      );
      process.stdout.write(JSON.stringify({ ok: true, secret: opened.toString('utf8') }));
    } else {
      process.stdout.write(JSON.stringify({ ok: false, code: 'op', error: 'Unknown vault operation.' }));
    }
  } catch (err) {
    const msg = err && err.message ? String(err.message) : 'Vault crypto failed.';
    if (req && (req.op === 'enroll_open' || req.op === 'enroll_seal')) {
      process.stdout.write(JSON.stringify({ ok: false, code: 'enroll_error', error: msg }));
      return;
    }
    const code = /unable to authenticate|unsupported state|auth/i.test(msg) ? 'auth' : 'crypto';
    process.stdout.write(JSON.stringify({ ok: false, code, error: msg }));
  }
});
""".strip()

ENROLL_PUB_PREFIX = "aks-enroll-pub-v1:"
ENROLL_BOX_PREFIX = "aks-enroll-box-v1:"
_VAULT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class VaultError(Exception):
    """An encryption, decryption, or destination check failure."""


class VaultAuthError(VaultError):
    """Decryption failed because the passphrase was wrong or the bundle was tampered with."""


@dataclass
class VaultSyncResult:
    encrypted: List[str] = field(default_factory=list)
    decrypted: List[str] = field(default_factory=list)
    skipped: Dict[str, str] = field(default_factory=dict)
    conflicts: List[dict] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    locked: bool = False
    unanswered: Set[str] = field(default_factory=set)   # items left alone because Git did not answer


def _b64_exact(value, expected_len: Optional[int] = None, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    if not value:
        return allow_empty and expected_len is None
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except Exception:
        return False
    return expected_len is None or len(decoded) == expected_len


def is_valid_envelope(data: bytes) -> bool:
    """Whether `data` is a strict AES-256-GCM + scrypt vault envelope with no extra fields."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(obj, dict) or set(obj.keys()) != ENVELOPE_KEYS:
        return False
    if obj.get("v") != VAULT_VERSION or obj.get("cipher") != VAULT_CIPHER or obj.get("kdf") != VAULT_KDF:
        return False
    for param in ("N", "r", "p"):
        val = obj.get(param)
        if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
            return False
    return (
        _b64_exact(obj.get("salt"), 16)
        and _b64_exact(obj.get("iv"), 12)
        and _b64_exact(obj.get("tag"), 16)
        and _b64_exact(obj.get("data"), allow_empty=True)
    )


def _run_node_crypto(payload: dict) -> dict:
    if shutil.which("node") is None:
        raise VaultError("Node.js (node) is required for encrypted vault operations, but was not found on PATH.")
    try:
        result = processes.run(
            ["node", "-e", _NODE_CRYPTO_SCRIPT],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=NODE_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise VaultError("Vault cryptographic helper timed out.") from None
    except OSError as error:
        raise VaultError(f"Could not start Node.js for vault crypto: {error}") from None
    if result.returncode != 0:
        err = result.stderr.decode("utf-8", "replace").strip()
        raise VaultError(f"Vault cryptographic helper failed: {err or f'exit {result.returncode}'}")
    try:
        out = json.loads(result.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise VaultError(f"Vault cryptographic helper returned unreadable output: {error}") from None
    if not out.get("ok"):
        if out.get("code") == "auth":
            raise VaultAuthError("Decryption failed: wrong vault passphrase or corrupted bundle.")
        if out.get("code") == "enroll_error":
            raise VaultError(f"Enrollment failed: {out.get('error') or 'invalid key or corrupted enrollment token.'}")
        raise VaultError(out.get("error") or "Vault cryptographic operation failed.")
    return out


def encrypt_bytes(plaintext: bytes, passphrase: str) -> bytes:
    """Encrypt `plaintext` bytes into an AES-256-GCM + scrypt JSON envelope."""
    if not passphrase:
        raise VaultError("Vault passphrase must not be empty.")
    out = _run_node_crypto({
        "op": "encrypt",
        "passphrase": passphrase,
        "data_b64": base64.b64encode(plaintext).decode("ascii"),
    })
    return base64.b64decode(out["bundle_b64"].encode("ascii"))


def decrypt_bytes(bundle: bytes, passphrase: str) -> bytes:
    """Decrypt an AES-256-GCM + scrypt JSON envelope back to plaintext bytes."""
    if not passphrase:
        raise VaultError("Vault passphrase must not be empty.")
    if not is_valid_envelope(bundle):
        raise VaultError("Encrypted bundle is not a valid vault envelope.")
    out = _run_node_crypto({
        "op": "decrypt",
        "passphrase": passphrase,
        "bundle_b64": base64.b64encode(bundle).decode("ascii"),
    })
    return base64.b64decode(out["data_b64"].encode("ascii"))


# ---------------------------------------------------------------- ephemeral key enrollment


def enroll_key_path(layout: Layout, vault_name: str = "default") -> Path:
    if not vault_name or not _VAULT_NAME_RE.fullmatch(vault_name):
        raise VaultError(f"Invalid vault name {vault_name!r}.")
    return layout.local / f"vault-enroll-{vault_name}.pem"


def enroll_init(layout: Layout, vault_name: str = "default") -> str:
    """Generate an ephemeral RSA-2048 keypair, save the private key locally, and return the public token."""
    key_path = enroll_key_path(layout, vault_name)
    out = _run_node_crypto({"op": "enroll_keygen"})
    public_pem = out.get("public_pem")
    private_pem = out.get("private_pem")
    if not isinstance(public_pem, str) or not isinstance(private_pem, str):
        raise VaultError("Vault crypto helper did not return an enrollment keypair.")
    layout.local.mkdir(parents=True, exist_ok=True)
    private_dir(layout.local)
    atomic_write(key_path, private_pem.encode("utf-8"), mode=0o600)
    return ENROLL_PUB_PREFIX + base64.b64encode(public_pem.encode("utf-8")).decode("ascii")


def enroll_seal(public_token: str, passphrase: str) -> str:
    """Encrypt `passphrase` to another machine's ephemeral enrollment public token using RSA-OAEP-SHA256."""
    if not passphrase:
        raise VaultError("Vault passphrase must not be empty.")
    token = (public_token or "").strip()
    if not token.startswith(ENROLL_PUB_PREFIX):
        raise VaultError(f"Invalid enrollment public token; expected prefix {ENROLL_PUB_PREFIX}.")
    b64_part = token[len(ENROLL_PUB_PREFIX):].strip()
    try:
        public_pem = base64.b64decode(b64_part.encode("ascii"), validate=True).decode("utf-8")
    except Exception:
        raise VaultError("Enrollment public token is not valid base64 UTF-8.") from None
    out = _run_node_crypto({"op": "enroll_seal", "public_pem": public_pem, "secret": passphrase})
    box_b64 = out.get("box_b64")
    if not isinstance(box_b64, str) or not box_b64:
        raise VaultError("Vault crypto helper did not return a sealed enrollment token.")
    return ENROLL_BOX_PREFIX + box_b64


def enroll_open(layout: Layout, box_token: str, vault_name: str = "default") -> str:
    """Decrypt a sealed enrollment token using this machine's pending ephemeral private key."""
    key_path = enroll_key_path(layout, vault_name)
    token = (box_token or "").strip()
    if not token.startswith(ENROLL_BOX_PREFIX):
        raise VaultError(f"Invalid sealed enrollment token; expected prefix {ENROLL_BOX_PREFIX}.")
    box_b64 = token[len(ENROLL_BOX_PREFIX):].strip()
    if not _b64_exact(box_b64):
        raise VaultError("Sealed enrollment token is not valid base64.")
    private_bytes = read_or_none(key_path)
    if private_bytes is None:
        raise VaultError(f"No pending enrollment key for vault '{vault_name}'. Run `agent-kit-sync vault enroll --init` first.")
    try:
        private_pem = private_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise VaultError(f"Pending enrollment key for vault '{vault_name}' is corrupted.") from None
    out = _run_node_crypto({"op": "enroll_open", "private_pem": private_pem, "box_b64": box_b64})
    secret = out.get("secret")
    if not isinstance(secret, str) or not secret:
        raise VaultError("Vault crypto helper returned an empty enrollment secret.")
    return secret


def enroll_clear_key(layout: Layout, vault_name: str = "default") -> None:
    """Remove any pending ephemeral enrollment private key for `vault_name`."""
    enroll_key_path(layout, vault_name).unlink(missing_ok=True)


# ---------------------------------------------------------------- destinations & Git safety


def safe_target_rel(target: str) -> bool:
    """Whether `target` is a safe relative POSIX path inside a checkout or local secrets folder."""
    if not isinstance(target, str) or not target or "\0" in target or "\\" in target:
        return False
    if target.startswith(("/", "~")) or target.endswith("/") or ":" in target:
        return False
    parts = target.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(part.lower() == ".git" for part in parts):
        return False
    return True


def _origin_matches(root: Path, allowed: Set[str]) -> bool:
    """Return True when `root`'s single `origin` remote resolves to a repo in `allowed`, ignoring folder name."""
    try:
        urls = project_skills._git(root, "remote", "get-url", "--all", "origin").decode("utf-8").splitlines()
    except gitops.GitUnanswered:
        raise   # No answer says nothing about where the checkout came from.
    except (gitops.GitError, UnicodeError, OSError):
        return False
    if len(urls) != 1:
        return False
    match = project_skills._ORIGIN.fullmatch(urls[0])
    return bool(match and (match.group(1) + "/" + match.group(2)).casefold() in allowed)


def _verified_primary_checkout(resolved_projects: Path, entry: Path, allowed: Set[str]) -> Optional[Path]:
    if not project_skills._no_links(Path(entry.absolute().anchor), entry.absolute()):
        return None
    try:
        if not entry.is_dir():
            return None
    except OSError:
        return None
    lookup = project_scope.identify_at(entry)
    if (lookup.state != project_scope.FOUND or lookup.checkout.linked
            or not project_skills._no_links(entry, entry / ".git")
            or not (entry / ".git").is_dir()
            or not project_scope.same_path(entry / ".git", lookup.checkout.common_dir)):
        return None
    main = lookup.checkout
    if not project_skills._inside(resolved_projects, main.root):
        return None
    return main.root if _origin_matches(main.root, allowed) else None


def find_primary_checkout(machine: Machine, repository: str) -> Optional[Path]:
    """Return the verified primary checkout root for `repository`, or None when absent on this machine."""
    if machine.projects is None or not project_skills._REPOSITORY.fullmatch(repository):
        return None
    projects_dir = Path(machine.projects)
    try:
        entries = list(projects_dir.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return None
    repo_name = repository.split("/", 1)[1].casefold()
    allowed = {repository.casefold()}
    resolved_projects = project_scope.resolved_path(projects_dir)
    preferred = [e for e in entries if e.name.casefold() == repo_name]
    fallback = [e for e in entries if e.name.casefold() != repo_name and not e.name.startswith(".")]
    unanswered = None
    for entry in preferred + fallback:
        try:
            matched = _verified_primary_checkout(resolved_projects, entry, allowed)
        except gitops.GitUnanswered as error:
            if entry in preferred:
                raise   # It is likely the checkout, so another clone, with its own older files, must not stand in for it.
            unanswered = error   # Another folder may still be the checkout.
            continue
        if matched is not None:
            return matched
    if unanswered is not None:
        raise unanswered   # One of the folders that did not answer may be the checkout.
    return None


def _is_git_tracked(root: Path, rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    paths = [":(literal)" + "/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    try:
        tracked_bytes = project_skills._git(root, "ls-files", "-z", "--", *paths)
        if gitops.head(root) is not None:
            tracked_bytes += project_skills._git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths)
        tracked = tracked_bytes.split(b"\0")
    except gitops.GitUnanswered:
        raise
    except (gitops.GitError, OSError, UnicodeError):
        return True
    target = rel_posix.casefold() if WINDOWS else rel_posix
    for raw in tracked:
        if not raw:
            continue
        item = os.fsdecode(raw).replace("\\", "/")
        if WINDOWS:
            item = item.casefold()
        if item == target or target.startswith(item + "/") or item.startswith(target + "/"):
            return True
    return False


def _ensure_git_ignored(root: Path, rel_posix: str) -> bool:
    """Ensure `rel_posix` is ignored in `root` via existing rules or `.git/info/exclude`."""
    try:
        res = gitops.run(root, "check-ignore", "--no-index", "-q", "--", rel_posix, check=False, strip_config=True)
        if res.returncode == 0:
            return True
    except gitops.GitUnanswered:
        raise
    except (gitops.GitError, OSError):
        return False
    found = project_scope.identify_at(root)
    if found.state != project_scope.FOUND:
        return False
    common = found.checkout.common_dir
    exclude = common / "info" / "exclude"
    if not project_skills._no_links(common, exclude):
        return False
    if "\n" in rel_posix or "\r" in rel_posix:
        return False
    escaped = re.sub(r"([\\*?\[\]#! ])", r"\\\1", rel_posix)
    rule = ("/" + escaped).encode("utf-8")
    try:
        old = read_or_none(exclude)
        if old is None or rule not in old.splitlines():
            content = old or b""
            if content and not content.endswith(b"\n"):
                content += b"\n"
            atomic_write(exclude, content + rule + b"\n", expect=None if old is None else sha256(old))
        check = gitops.run(root, "check-ignore", "--no-index", "-q", "--", rel_posix, check=False, strip_config=True)
        return check.returncode == 0
    except gitops.GitUnanswered:
        raise
    except (OSError, gitops.GitError, ChangedUnderneath):
        return False


def resolve_destination(layout: Layout, machine: Machine, target: str, repository: Optional[str]) -> Tuple[Optional[Path], Optional[Path], str]:
    """Return `(checkout_root_or_none, dest_path_or_none, status)` without creating directories."""
    if not safe_target_rel(target):
        return None, None, "unsafe-target-path"
    rel_parts = PurePosixPath(target).parts
    if not repository:
        base = layout.local / "secrets"
        dest = base.joinpath(*rel_parts)
        if not inside_without_links(base, dest):
            return None, None, "unsafe-link"
        return None, dest, "ok"
    root = find_primary_checkout(machine, repository)
    if root is None:
        return None, None, "repository-not-cloned"
    dest = root.joinpath(*rel_parts)
    if not inside_without_links(root, dest):
        return root, None, "unsafe-link"
    if _is_git_tracked(root, target):
        return root, None, "git-tracked"
    return root, dest, "ok"


# ---------------------------------------------------------------- safe conflict diff


def is_dotenv_target(target: str) -> bool:
    name = PurePosixPath(target).name
    return name == ".env" or name.startswith(".env.")


def parse_dotenv_key_digests(data: bytes) -> Dict[str, str]:
    """Parse `.env` lines into `{KEY: sha256(raw_value)}`, keeping secret values out of memory logs."""
    if len(data) > MAX_DOTENV_PARSE or b"\0" in data[:4096]:
        return {}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    out: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        eq = stripped.find("=")
        if eq <= 0:
            continue
        key = stripped[:eq].strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        val = stripped[eq + 1 :].strip()
        out[key] = hashlib.sha256(val.encode("utf-8")).hexdigest()
    return out


def safe_diff_summary(target: str, local_bytes: bytes, remote_bytes: bytes) -> str:
    """Describe differences between `local_bytes` and `remote_bytes` without ever printing secret values."""
    if is_dotenv_target(target):
        local_keys = parse_dotenv_key_digests(local_bytes)
        remote_keys = parse_dotenv_key_digests(remote_bytes)
        if local_keys or remote_keys:
            only_local = sorted(k for k in local_keys if k not in remote_keys)
            only_remote = sorted(k for k in remote_keys if k not in local_keys)
            differing = sorted(k for k in local_keys if k in remote_keys and local_keys[k] != remote_keys[k])
            parts = []
            if only_local:
                parts.append("only local: " + ", ".join(only_local))
            if only_remote:
                parts.append("only in vault: " + ", ".join(only_remote))
            if differing:
                parts.append("different values for: " + ", ".join(differing))
            if parts:
                return "; ".join(parts)
            return "line formatting or comments differ (all key values match)"
    return (
        f"local {len(local_bytes)} bytes ({sha256(local_bytes)[:12]}) vs "
        f"vault {len(remote_bytes)} bytes ({sha256(remote_bytes)[:12]})"
    )


# ---------------------------------------------------------------- sync state machine


def _passphrase_alert(alerts, message: str) -> None:
    alerts.raise_("vault-passphrase", message, "agent-kit-sync status", waiting=False)


def _clear_vault_conflict(held, alerts, item_key: str) -> None:
    existing = held.by_key(f"vault:{item_key}")
    if existing is not None:
        held.remove(existing["id"])
    alerts.close(f"vault:{item_key}")


def _hold_vault_conflict(held, alerts, item_key: str, target: str, repository: Optional[str], local_bytes: bytes, remote_bytes: bytes) -> dict:
    where = f"{repository}:{target}" if repository else f"local:{target}"
    diff = safe_diff_summary(target, local_bytes, remote_bytes)
    summary = (
        f"Vault conflict for {item_key} ({where}): local file and encrypted vault bundle both differ "
        f"({diff}). Choose use-local to encrypt the local file into the vault, or use-remote to decrypt the vault onto disk."
    )
    entry = held.add(
        f"vault:{item_key}",
        "vault-conflict",
        summary,
        ["use-local", "use-remote"],
        item_key=item_key,
        target=target,
        repository=repository or "",
        local_sha256=sha256(local_bytes),
        remote_sha256=sha256(remote_bytes),
    )
    alerts.raise_(
        f"vault:{item_key}",
        f"Encrypted vault item {item_key} ({where}) has conflicting local and remote versions. Run `agent-kit-sync held` to choose use-local or use-remote.",
        "agent-kit-sync held",
        waiting=True,
    )
    return entry


def _active_vault_items(layout: Layout, machine: Machine, modules: List[Module], plan_vault_files=None) -> List[Tuple[Module, Item]]:
    """Return active (module, item) pairs for `[[vault_files]]`, respecting disabled overrides and `requires`."""
    if plan_vault_files is not None:
        by_key = {item.key: (module, item) for module in modules for item in module.items if item.kind == "vault_file"}
        return [by_key[spec.item_key] for spec in plan_vault_files if spec.item_key in by_key]
    from .model import module_applies
    from .plan import runtimes_available
    runtimes = runtimes_available()
    out: List[Tuple[Module, Item]] = []
    for module in modules:
        if module.local:
            continue
        if module_applies(module, machine, runtimes) is not None:
            continue
        if machine.overrides.get(module.name, {}).get("kind") == "disable":
            continue
        for item in module.items:
            if item.kind != "vault_file":
                continue
            if machine.overrides.get(item.key, {}).get("kind") == "disable":
                continue
            out.append((module, item))
    return out


UNANSWERED = "git-unanswered"   # the detail of an alert about an item Git did not answer about


def _leave_unanswered(alerts, result: VaultSyncResult, item: Item, error: gitops.GitUnanswered) -> None:
    """Skip an item Git did not answer about: nothing is known about it, so it is neither judged nor cleared."""
    result.skipped[item.key] = UNANSWERED
    result.unanswered.add(item.key)
    alerts.raise_(f"vault-unsafe:{item.key}", f"Skipped vault item {item.key}: Git did not answer about it: {error}. The next sync tries again.",
                  "agent-kit-sync status", UNANSWERED)


def carry_back_vault(layout: Layout, machine: Machine, modules: List[Module], index, held, alerts) -> VaultSyncResult:
    """Encrypt locally edited vault target files back into the config repo before `commit_local`."""
    result = VaultSyncResult()
    items = _active_vault_items(layout, machine, modules)
    if not items:
        return result
    passphrases: Dict[str, Optional[str]] = {}
    auth_ok = False
    for module, item in items:
        target = item.data["target"]
        repository = item.data.get("repository")
        vault_name = item.data.get("vault", "default")
        bundle_path = module.root / Path(*PurePosixPath(item.data["bundle"]).parts)
        try:
            _root, dest, status = resolve_destination(layout, machine, target, repository)
        except gitops.GitUnanswered as error:
            _leave_unanswered(alerts, result, item, error)
            continue
        if status != "ok" or dest is None:
            result.skipped[item.key] = status
            continue
        local_bytes = read_or_none(dest)
        bundle_bytes = read_or_none(bundle_path)
        rec = index.vault.get(item.key)
        if local_bytes is None or bundle_bytes is None or rec is None:
            continue
        local_sha = sha256(local_bytes)
        bundle_sha = sha256(bundle_bytes)
        if local_sha == rec.get("plain_sha256"):
            continue
        if bundle_sha != rec.get("bundle_sha256"):
            continue  # Remote bundle also moved in checkout; let apply_vault hold conflict after merge.
        if vault_name not in passphrases:
            passphrases[vault_name] = keychain.get_passphrase(layout, vault=vault_name)
        passphrase = passphrases[vault_name]
        if not passphrase:
            result.locked = True
            _passphrase_alert(alerts, f"Encrypted vault items cannot sync until vault '{vault_name}' is unlocked on this machine. Unlock it via `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui`.")
            continue
        try:
            current_plain = decrypt_bytes(bundle_bytes, passphrase)
            auth_ok = True
            if sha256(current_plain) == local_sha:
                index.vault[item.key] = {
                    "plain_sha256": local_sha,
                    "bundle_sha256": bundle_sha,
                    "target": target,
                    "repository": repository or "",
                }
                continue
            new_bundle = encrypt_bytes(local_bytes, passphrase)
            new_bundle_sha = sha256(new_bundle)
            atomic_write(bundle_path, new_bundle)
            index.vault[item.key] = {
                "plain_sha256": local_sha,
                "bundle_sha256": new_bundle_sha,
                "carried_bundle_sha256": new_bundle_sha,
                "target": target,
                "repository": repository or "",
            }
            result.encrypted.append(item.key)
            _clear_vault_conflict(held, alerts, item.key)
        except VaultAuthError as error:
            result.errors.append(f"{item.key}: {error}")
            _passphrase_alert(alerts, f"Vault '{vault_name}' failed authentication. Re-unlock it via `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui`.")
        except VaultError as error:
            result.errors.append(f"{item.key}: {error}")
    if auth_ok and not result.locked and not result.errors and not result.unanswered:
        alerts.close("vault-passphrase")
    return result


def apply_vault(
    layout: Layout,
    machine: Machine,
    modules: List[Module],
    plan_vault_files,
    index,
    held,
    alerts,
    *,
    trees=None,
    carried_this_run: Optional[Set[str]] = None,
    clear_carried: bool = True,
    unchecked: Optional[Set[str]] = None,
) -> VaultSyncResult:
    """Decrypt updated or missing vault bundles into present primary checkouts and local secrets.

    `unchecked` names the items whose local edit Git did not let this run carry back, which therefore
    are left alone: comparing them now would read the edit as a conflict.
    """
    result = VaultSyncResult()
    items = _active_vault_items(layout, machine, modules, plan_vault_files=plan_vault_files)
    if not items:
        return result
    passphrases: Dict[str, Optional[str]] = {}
    auth_ok = False
    auth_failed = False
    for module, item in items:
        if unchecked and item.key in unchecked:
            result.skipped[item.key] = UNANSWERED
            result.unanswered.add(item.key)   # The carry-back's alert says why.
            continue
        usable = False   # its target can be written, so an earlier alert about it may no longer apply
        try:
            target = item.data["target"]
            repository = item.data.get("repository")
            vault_name = item.data.get("vault", "default")
            bundle_rel = item.data["bundle"]
            tree = trees.get(item.key) if trees else None
            bundle_bytes = tree.read(bundle_rel) if tree is not None else read_or_none(module.root / Path(*PurePosixPath(bundle_rel).parts))
            if bundle_bytes is None:
                result.errors.append(f"{item.key}: missing encrypted bundle {bundle_rel}")
                continue
            root, dest, status = resolve_destination(layout, machine, target, repository)
            if status == "repository-not-cloned":
                result.skipped[item.key] = status
                alerts.close(f"vault-unsafe:{item.key}")
                continue
            if status != "ok" or dest is None:
                result.skipped[item.key] = status
                alerts.raise_(f"vault-unsafe:{item.key}", f"Skipped vault item {item.key}: target {target} is blocked ({status}).", "agent-kit-sync status")
                continue
            usable = True
            if vault_name not in passphrases:
                passphrases[vault_name] = keychain.get_passphrase(layout, vault=vault_name)
            passphrase = passphrases[vault_name]
            if not passphrase:
                result.locked = True
                _passphrase_alert(alerts, f"Encrypted vault items cannot sync until vault '{vault_name}' is unlocked on this machine. Unlock it via `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui`.")
                continue
            try:
                remote_plain = decrypt_bytes(bundle_bytes, passphrase)
                auth_ok = True
            except VaultAuthError as error:
                auth_failed = True
                result.errors.append(f"{item.key}: {error}")
                _passphrase_alert(alerts, f"Vault '{vault_name}' failed authentication. Re-unlock it via `agent-kit-sync vault enroll` from an unlocked machine or `agent-kit-sync vault unlock --gui`.")
                continue
            except VaultError as error:
                result.errors.append(f"{item.key}: {error}")
                continue
            remote_sha = sha256(remote_plain)
            bundle_sha = sha256(bundle_bytes)
            local_bytes = read_or_none(dest)
            rec = index.vault.get(item.key)

            if local_bytes is None:
                if root is None:
                    (layout.local / "secrets").mkdir(parents=True, exist_ok=True)
                    private_dir(layout.local / "secrets")
                elif not _ensure_git_ignored(root, target):
                    result.errors.append(f"{item.key}: could not add {target} to .git/info/exclude in {root}")
                    continue
                try:
                    atomic_write(dest, remote_plain, mode=0o600)
                except (OSError, ChangedUnderneath) as error:
                    result.errors.append(f"{item.key}: {error}")
                    continue
                index.vault[item.key] = {
                    "plain_sha256": remote_sha,
                    "bundle_sha256": bundle_sha,
                    "target": target,
                    "repository": repository or "",
                }
                result.decrypted.append(item.key)
                _clear_vault_conflict(held, alerts, item.key)
                continue

            local_sha = sha256(local_bytes)
            if local_sha == remote_sha:
                if root is not None:
                    _ensure_git_ignored(root, target)
                entry_rec = {
                    "plain_sha256": remote_sha,
                    "bundle_sha256": bundle_sha,
                    "target": target,
                    "repository": repository or "",
                }
                if (tree is not None or not clear_carried) and rec and rec.get("carried_bundle_sha256"):
                    entry_rec["carried_bundle_sha256"] = rec["carried_bundle_sha256"]
                index.vault[item.key] = entry_rec
                _clear_vault_conflict(held, alerts, item.key)
                continue

            if rec is not None and local_sha == rec.get("plain_sha256"):
                local_carried = bool(carried_this_run and item.key in carried_this_run) or (
                    rec.get("carried_bundle_sha256") is not None and rec.get("carried_bundle_sha256") == rec.get("bundle_sha256")
                )
                if local_carried and bundle_sha != rec.get("bundle_sha256"):
                    entry = _hold_vault_conflict(held, alerts, item.key, target, repository, local_bytes, remote_plain)
                    result.conflicts.append(entry)
                    continue
                if root is not None and not _ensure_git_ignored(root, target):
                    result.errors.append(f"{item.key}: could not add {target} to .git/info/exclude in {root}")
                    continue
                try:
                    atomic_write(dest, remote_plain, mode=0o600, expect=local_sha)
                except (OSError, ChangedUnderneath) as error:
                    result.errors.append(f"{item.key}: {error}")
                    continue
                index.vault[item.key] = {
                    "plain_sha256": remote_sha,
                    "bundle_sha256": bundle_sha,
                    "target": target,
                    "repository": repository or "",
                }
                result.decrypted.append(item.key)
                _clear_vault_conflict(held, alerts, item.key)
                continue

            entry = _hold_vault_conflict(held, alerts, item.key, target, repository, local_bytes, remote_plain)
            result.conflicts.append(entry)
        except gitops.GitUnanswered as error:
            usable = False   # The alert stays open, so a check that stalls at every sync does not notify at every sync.
            _leave_unanswered(alerts, result, item, error)
        finally:
            if usable:
                alerts.close(f"vault-unsafe:{item.key}")

    if auth_ok and not auth_failed and not result.locked and not result.unanswered:
        alerts.close("vault-passphrase")
    return result
