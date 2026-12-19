"""Symmetric encryption (Fernet) for OAuth tokens and BYOK API keys, plus session token helpers."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from cryptography.fernet import Fernet, InvalidToken


def derive_fernet_key(secret: str) -> bytes:
    """Derive a valid 32-byte urlsafe-base64 Fernet key from any secret string."""
    if not secret:
        raise ValueError("Encryption secret cannot be empty")
    raw = secret.encode("utf-8")
    # If caller already supplied a valid Fernet key, use it directly
    try:
        Fernet(raw)
        return raw
    except Exception:
        pass
    digest = hashlib.sha256(raw).digest()
    return base64.urlsafe_b64encode(digest)


class SecretBox:
    """Encrypts and decrypts sensitive strings (OAuth tokens, AI API keys) stored in Neon DB."""

    def __init__(self, secret: str):
        self._fernet = Fernet(derive_fernet_key(secret))

    def encrypt(self, plaintext: str | None) -> str | None:
        if plaintext is None or plaintext == "":
            return None
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str | None) -> str | None:
        if ciphertext is None or ciphertext == "":
            return None
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt stored credential (wrong SAAS_ENCRYPTION_KEY?)") from exc


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str, pepper: str = "") -> str:
    return hmac.new(pepper.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_secret(secret: str | None) -> str:
    s = str(secret or "")
    if not s:
        return ""
    if len(s) <= 10:
        return "…" + s[-2:]
    return f"{s[:7]}…{s[-4:]}"
