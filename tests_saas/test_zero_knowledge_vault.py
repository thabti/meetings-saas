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
