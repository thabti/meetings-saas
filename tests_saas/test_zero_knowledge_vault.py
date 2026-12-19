"""Cryptographic unit tests and live Neon DB ciphertext proof for the Zero-Knowledge Vault."""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from saas.app import create_app
from saas.config import Settings
from saas.db import Database
from saas.vault import (
    UserVault,
    VaultError,
    generate_dek,
    is_encrypted_json,
    is_encrypted_str,
    seal_dek_cookie,
    unseal_dek_cookie,
)


def test_aes256_gcm_roundtrip_and_aad_tamper_resistance():
    dek_a = generate_dek()
    dek_b = generate_dek()
    va = UserVault(dek_a, "user-alice")
    vb = UserVault(dek_b, "user-bob")
    va_wrong_user = UserVault(dek_a, "user-bob")

    ct = va.encrypt_str("meetings", "title", "Top Secret Board Meeting")
    assert is_encrypted_str(ct)
    assert "Top Secret" not in ct
    assert va.decrypt_str("meetings", "title", ct) == "Top Secret Board Meeting"

    # Fresh random nonce produces different ciphertext every time
    ct2 = va.encrypt_str("meetings", "title", "Top Secret Board Meeting")
    assert ct != ct2

    # Wrong DEK fails
    with pytest.raises(VaultError):
        vb.decrypt_str("meetings", "title", ct)

    # Same DEK but swapped user_id (AAD mismatch) fails
    with pytest.raises(VaultError):
        va_wrong_user.decrypt_str("meetings", "title", ct)

    # Swapped column/table (AAD mismatch) fails
    with pytest.raises(VaultError):
        va.decrypt_str("meetings", "summary_md", ct)

    # JSON roundtrip
    jct = va.encrypt_json("meetings", "decisions", ["Ship Zero-Knowledge Vault"])
    assert is_encrypted_json(jct)
    assert va.decrypt_json("meetings", "decisions", jct, []) == ["Ship Zero-Knowledge Vault"]


def test_stateless_vault_cookie_binding():
    dek = generate_dek()
    sealed = seal_dek_cookie(dek, "google_drive_appdata", "server-secret", "sess-hash-1")
    out = unseal_dek_cookie(sealed, "server-secret", "sess-hash-1")
    assert out == (dek, "google_drive_appdata")
    # Different session hash cannot unseal
    assert unseal_dek_cookie(sealed, "server-secret", "sess-hash-2") is None


NEON_URL = os.environ.get("DATABASE_URL", "").strip()


@pytest.mark.skipif(not NEON_URL, reason="DATABASE_URL not set")
def test_live_neon_zero_plaintext_ciphertext_proof():
    db = Database(NEON_URL)
    cfg = Settings(
        database_url=NEON_URL,
        app_base_url="http://localhost:8080",
        session_secret="zk-e2e-session-secret",
        encryption_key="zk-e2e-encryption-secret",
        allow_dev_login=True,
    )
    app = create_app(settings=cfg, db=db)
    email = f"zk-{uuid.uuid4().hex[:8]}@test.local"
    secret_phrase = "CONFIDENTIAL_MERGER_PROJECT_ORION_9941"

    try:
        with TestClient(app) as client:
            r_login = client.post("/auth/dev-login", json={"email": email, "name": "ZK Alice"})
            assert r_login.status_code == 200
            assert "meetings_vault" in client.cookies

            # Vault status reports active AES-256-GCM
            vs = client.get("/api/vault/status").json()
            assert vs["active"] is True
            assert vs["algorithm"] == "AES-256-GCM"
            assert len(vs["fingerprint"]) == 12

            # Create meeting + action through authenticated API
            r_m = client.post("/api/meetings/note", json={
                "title": f"Board Review {secret_phrase}",
                "meeting_date": "2026-12-19",
                "content": f"Transcript discussing {secret_phrase} in detail.",
                "auto_analyze": False,
            })
            assert r_m.status_code == 200
            mid = r_m.json()["meeting"]["id"]
            assert secret_phrase in r_m.json()["meeting"]["title"]

            r_a = client.post("/api/actions", json={"text": f"Finalize {secret_phrase} term sheet", "owner": "ZK Alice"})
            assert r_a.status_code == 200
            aid = r_a.json()["action"]["id"]

            # In-RAM zero-knowledge search finds the encrypted meeting
            r_s = client.get("/api/search", params={"q": secret_phrase})
            assert r_s.status_code == 200
            assert any(hit["id"] == mid for hit in r_s.json()["results"])

            # RAW SQL PROOF: Operator / Neon DB sees ZERO plaintext!
            with db.connection() as conn:
                raw_m = conn.execute(
                    "SELECT title, transcript_text, raw_md FROM meetings WHERE id = %s", (mid,)
                ).fetchone()
                raw_a = conn.execute(
                    "SELECT text, owner FROM actions WHERE id = %s", (aid,)
                ).fetchone()

            assert raw_m is not None and raw_a is not None
            assert is_encrypted_str(raw_m["title"])
            assert is_encrypted_str(raw_m["transcript_text"])
            assert is_encrypted_str(raw_a["text"])
            assert is_encrypted_str(raw_a["owner"])
            assert secret_phrase not in raw_m["title"]
            assert secret_phrase not in raw_m["transcript_text"]
            assert secret_phrase not in raw_a["text"]

            # Logout wipes meetings_vault cookie
            client.post("/auth/logout")
            assert "meetings_vault" not in client.cookies
    finally:
        with db.connection() as conn:
            conn.execute("DELETE FROM users WHERE email = %s", (email,))
        db.close()


@pytest.mark.skipif(not NEON_URL, reason="DATABASE_URL not set")
def test_live_neon_strict_zero_trust_423_and_ai_key_encryption():
    """Proves Strict Zero-Trust:
    - Enabling client-wrapped PBKDF2 envelope deletes the vault cookie.
    - Valid session cookie WITHOUT X-Vault-Key returns 423 Locked (stolen cookie is useless!).
    - Wrong X-Vault-Key returns 423 Locked.
    - Valid X-Vault-Key unlocks data and encrypts BYOK Claude tokens with the user's DEK (not server key!).
    - Strict security headers are present on responses.
    """
    import base64
    db = Database(NEON_URL)
    cfg = Settings(
        database_url=NEON_URL,
        app_base_url="http://localhost:8080",
        session_secret="zt-strict-session-secret",
        encryption_key="zt-strict-server-key",
        allow_dev_login=True,
    )
    app = create_app(settings=cfg, db=db)
    email = f"zt-strict-{uuid.uuid4().hex[:8]}@test.local"

    try:
        with TestClient(app) as client:
            assert client.post("/auth/dev-login", json={"email": email, "name": "Zero Trust User"}).status_code == 200

            # Client generates 256-bit DEK locally and sends ONLY wrapped envelope + X-Vault-Key
            dek = generate_dek()
            dek_b64 = base64.urlsafe_b64encode(dek).decode("ascii").rstrip("=")
            fp = UserVault(dek, "dummy").fingerprint

            r_env = client.post(
                "/api/vault/envelope",
                headers={"X-Vault-Key": dek_b64},
                json={
                    "wrapped_dek": "client-wrapped-ciphertext-b64",
                    "salt_b64": "client-salt-b64",
                    "iv_b64": "client-iv-b64",
                    "iterations": 600000,
                    "fingerprint": fp,
                },
            )
            assert r_env.status_code == 200
            assert r_env.json()["strict_zero_trust"] is True
            assert "meetings_vault" not in client.cookies
            assert r_env.headers.get("x-frame-options") == "DENY"
            assert r_env.headers.get("x-content-type-options") == "nosniff"
            assert r_env.headers.get("referrer-policy") == "no-referrer"

            # Without X-Vault-Key: HARD BLOCKED with 423 Locked!
            r_locked = client.get("/api/dashboard")
            assert r_locked.status_code == 423
            assert r_locked.json()["vault_locked"] is True

            # With WRONG X-Vault-Key: HARD BLOCKED with 423 Locked!
            wrong_b64 = base64.urlsafe_b64encode(generate_dek()).decode("ascii").rstrip("=")
            assert client.get("/api/dashboard", headers={"X-Vault-Key": wrong_b64}).status_code == 423

            # With VALID X-Vault-Key: unlocked! Save a Claude token and verify it is encrypted under user DEK (zk:v1:)
            r_ok = client.get("/api/dashboard", headers={"X-Vault-Key": dek_b64})
            assert r_ok.status_code == 200
            r_cred = client.post(
                "/api/ai/credentials",
                headers={"X-Vault-Key": dek_b64},
                json={"provider": "claude_token", "secret": "sk-ant-oat01-zero-trust-secret-8888", "model": "claude-opus-5-5"},
            )
            assert r_cred.status_code == 200
            uid = r_ok.json()["user"]["id"]

            with db.connection() as conn:
                row = conn.execute("SELECT secret_enc FROM ai_credentials WHERE user_id = %s AND provider = 'claude_token'", (uid,)).fetchone()
            assert row is not None
            assert is_encrypted_str(row["secret_enc"])
            assert "zero-trust-secret" not in row["secret_enc"]
    finally:
        with db.connection() as conn:
            conn.execute("DELETE FROM users WHERE email = %s", (email,))
        db.close()
