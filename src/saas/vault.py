"""Zero-Knowledge Per-User Encryption Vault (AES-256-GCM) with Google Drive appDataFolder key custody.

Security properties:
- Every user has a unique 256-bit Data Encryption Key (DEK) stored ONLY in their own Google Drive
  `appDataFolder` (`meetings-vault-dek-v1.json`) — NEVER in Neon PostgreSQL and NEVER in GCP Secret Manager.
- During an authenticated session, the DEK travels statelessly inside an HttpOnly, Secure, SameSite=Lax
  cookie (`meetings_vault`) wrapped with a session-bound HKDF key. The server holds zero persistent copy.
- Every sensitive database field is encrypted with AES-256-GCM using a fresh 96-bit random nonce and
  Associated Authenticated Data (AAD) bound to `{user_id}:{table}:{field}`, preventing cross-user,
  cross-table, and cross-column ciphertext swapping.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Iterator

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ZK_PREFIX = "zk:v1:"
JSON_WRAP_KEY = "__zk__"
VAULT_FILENAME = "meetings-vault-dek-v1.json"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"

_CURRENT_VAULT: contextvars.ContextVar["UserVault | None"] = contextvars.ContextVar(
    "meetings_current_vault", default=None
)


class VaultError(RuntimeError):
    """Raised when vault encryption, decryption, or key retrieval fails."""


def get_current_vault() -> "UserVault | None":
    return _CURRENT_VAULT.get()


@contextlib.contextmanager
def use_vault(vault: "UserVault | None") -> Iterator[None]:
    token = _CURRENT_VAULT.set(vault)
    try:
        yield
    finally:
        _CURRENT_VAULT.reset(token)


def generate_dek() -> bytes:
    """Generate a cryptographically secure 256-bit Data Encryption Key."""
    return os.urandom(32)


def is_encrypted_str(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ZK_PREFIX)


def is_encrypted_json(value: Any) -> bool:
    return isinstance(value, dict) and len(value) == 1 and isinstance(value.get(JSON_WRAP_KEY), str) and value[JSON_WRAP_KEY].startswith(ZK_PREFIX)


class UserVault:
    """Per-user AES-256-GCM field & JSON encryptor bound to user_id via AAD."""

    def __init__(self, dek: bytes, user_id: str, custody: str = "google_drive_appdata"):
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != 32:
            raise VaultError("DEK must be exactly 32 bytes (256-bit)")
        self._dek = bytes(dek)
        self._aead = AESGCM(self._dek)
        self.user_id = str(user_id)
        self.custody = custody

    @property
    def fingerprint(self) -> str:
        """Safe non-reversible 12-char hex identifier for UI display."""
        return hashlib.sha256(self._dek).hexdigest()[:12]

    def _aad(self, table: str, field: str) -> bytes:
        return f"meetings-zk-v1|{self.user_id}|{table}|{field}".encode("utf-8")

    def encrypt_str(self, table: str, field: str, plaintext: str | None) -> str:
        if not plaintext:
            return ""
        if is_encrypted_str(plaintext):
            return plaintext
        nonce = os.urandom(12)
        ct = self._aead.encrypt(nonce, plaintext.encode("utf-8"), self._aad(table, field))
        blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"{ZK_PREFIX}{blob}"

    def decrypt_str(self, table: str, field: str, value: str | None) -> str:
        if not value:
            return ""
        if not is_encrypted_str(value):
            return value
        raw = base64.urlsafe_b64decode(value[len(ZK_PREFIX):].encode("ascii"))
        if len(raw) < 28:
            raise VaultError("Corrupted ciphertext")
        nonce, ct = raw[:12], raw[12:]
        try:
            pt = self._aead.decrypt(nonce, ct, self._aad(table, field))
        except InvalidTag as exc:
            raise VaultError(f"Decryption failed for {table}.{field} (wrong key or tampered data)") from exc
        return pt.decode("utf-8")

    def encrypt_json(self, table: str, field: str, obj: Any) -> dict[str, str]:
        if is_encrypted_json(obj):
            return obj
        serialized = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        return {JSON_WRAP_KEY: self.encrypt_str(table, field, serialized)}

    def decrypt_json(self, table: str, field: str, value: Any, default: Any = None) -> Any:
        if value is None:
            return default
        if not is_encrypted_json(value):
            return value
        raw_json = self.decrypt_str(table, field, value[JSON_WRAP_KEY])
        try:
            return json.loads(raw_json)
        except ValueError:
            return default


# ---------- Stateless Cookie Sealing (DEK never stored in DB) ----------

def _cookie_aead(session_secret: str, session_token_hash: str) -> AESGCM:
    key = hmac.new(
        session_secret.encode("utf-8"),
        f"meetings-vault-cookie-v1:{session_token_hash}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return AESGCM(key)


def seal_dek_cookie(dek: bytes, custody: str, session_secret: str, session_token_hash: str) -> str:
    """Wrap the user's 32-byte DEK for stateless storage inside an HttpOnly Secure browser cookie."""
    payload = json.dumps({
        "k": base64.urlsafe_b64encode(dek).decode("ascii"),
        "c": custody,
    }, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(12)
    ct = _cookie_aead(session_secret, session_token_hash).encrypt(nonce, payload, b"meetings-vault-cookie")
    return base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def unseal_dek_cookie(cookie_val: str, session_secret: str, session_token_hash: str) -> tuple[bytes, str] | None:
    """Unwrap the user's DEK from the HttpOnly browser cookie. Returns (dek, custody) or None."""
    if not cookie_val:
        return None
    try:
        raw = base64.urlsafe_b64decode(cookie_val.encode("ascii"))
        if len(raw) < 28:
            return None
        pt = _cookie_aead(session_secret, session_token_hash).decrypt(raw[:12], raw[12:], b"meetings-vault-cookie")
        data = json.loads(pt.decode("utf-8"))
        dek = base64.urlsafe_b64decode(data["k"].encode("ascii"))
        if len(dek) != 32:
            return None
        return dek, str(data.get("c") or "google_drive_appdata")
    except Exception:
        return None


# ---------- Google Drive appDataFolder Key Custody ----------

def get_or_create_drive_dek(access_token: str, timeout: float = 20.0, create: bool = True) -> tuple[bytes, bool]:
    """Fetch or create the user's 256-bit DEK in their private Google Drive `appDataFolder`.

    create=False (background sync): only fetch an existing key; raise VaultError when there is none, so a job never
    encrypts data with a new key the user's other sessions don't have.

    Returns (dek_bytes, created_new). The DEK never touches our database.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = httpx.get(
        DRIVE_FILES_URL,
        headers=headers,
        params={
            "spaces": "appDataFolder",
            "q": f"name = '{VAULT_FILENAME}' and trashed = false",
            "fields": "files(id,name)",
            "pageSize": 5,
        },
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise VaultError(f"Drive appDataFolder lookup failed ({resp.status_code}): {resp.text[:200]}")

    files = resp.json().get("files") or []
    if files:
        fid = files[0]["id"]
        dl = httpx.get(
            f"{DRIVE_FILES_URL}/{fid}",
            headers=headers,
            params={"alt": "media"},
            timeout=timeout,
        )
        if dl.status_code >= 400:
            raise VaultError(f"Drive appDataFolder key download failed ({dl.status_code})")
        payload = dl.json()
        dek = base64.urlsafe_b64decode(str(payload["dek_b64"]).encode("ascii"))
        if len(dek) != 32:
            raise VaultError("Invalid DEK length in Drive appDataFolder")
        return dek, False

    if not create:
        raise VaultError("No vault key in Drive appDataFolder")

    # First login: generate a fresh 256-bit DEK and save ONLY in the user's Drive appDataFolder
    dek = generate_dek()
    boundary = f"meetings_zk_{secrets.token_hex(8)}"
    meta = json.dumps({"name": VAULT_FILENAME, "parents": ["appDataFolder"]})
    body_json = json.dumps({
        "version": 1,
        "alg": "AES-256-GCM",
        "dek_b64": base64.urlsafe_b64encode(dek).decode("ascii"),
    })
    multipart = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{meta}\r\n"
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{body_json}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    up = httpx.post(
        DRIVE_UPLOAD_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        params={"uploadType": "multipart", "fields": "id"},
        content=multipart,
        timeout=timeout,
    )
    if up.status_code >= 400:
        raise VaultError(f"Drive appDataFolder key creation failed ({up.status_code}): {up.text[:200]}")
    return dek, True
