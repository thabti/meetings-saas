"""End-to-end multi-tenant FastAPI + Neon PostgreSQL integration tests."""
from __future__ import annotations

import os
import uuid
import pytest
from fastapi.testclient import TestClient

from saas.app import create_app
from saas.config import Settings
from saas.db import Database


NEON_URL = os.environ.get("DATABASE_URL", "").strip()


@pytest.mark.skipif(not NEON_URL, reason="DATABASE_URL not set")
def test_full_multitenant_lifecycle_on_neon():
    db = Database(NEON_URL)
    cfg = Settings(
        database_url=NEON_URL,
        app_base_url="http://localhost:8080",
        session_secret="e2e-test-session-secret",
        encryption_key="e2e-test-encryption-secret",
        allow_dev_login=True,
        platform_claude_oauth_token="sk-ant-oat01-platform-demo-token",
    )
    app = create_app(settings=cfg, db=db)

    suffix = uuid.uuid4().hex[:8]
    email_a = f"alice-{suffix}@test.local"
    email_b = f"bob-{suffix}@test.local"

    try:
        with TestClient(app) as client_a, TestClient(app) as client_b:
            # 1. Health check against live Neon DB
            r = client_a.get("/healthz")
            assert r.status_code == 200 and r.json()["ok"] is True

            # 2. Unauthenticated dashboard redirects to /login; API returns 401
            assert client_a.get("/", follow_redirects=False).status_code == 302
            assert client_a.get("/api/dashboard").status_code == 401

            # 3. Sign in User A and User B
            r_a = client_a.post("/auth/dev-login", json={"email": email_a, "name": "Alice Test"})
            assert r_a.status_code == 200
            r_b = client_b.post("/auth/dev-login", json={"email": email_b, "name": "Bob Test"})
            assert r_b.status_code == 200

            # 4. User A saves encrypted Claude Token (BYOK) & sees platform fallback status
            r_key = client_a.post("/api/ai/credentials", json={
                "provider": "claude_token",
                "secret": "sk-ant-oat01-alice-secret-token-9999",
                "model": "claude-sonnet-4-6",
            })
            assert r_key.status_code == 200
            providers_a = {p["provider"]: p for p in r_key.json()["providers"]}
            assert providers_a["claude_token"]["user_configured"] is True
            assert providers_a["claude_token"]["masked"].endswith("9999")
            # Raw secret must NEVER appear in response
            assert "alice-secret-token" not in r_key.text

            # 5. User A seeds demo data, creates note, creates action, searches via PostgreSQL FTS
            assert client_a.post("/api/demo/seed").status_code == 200
            r_note = client_a.post("/api/meetings/note", json={
                "title": "Neon Cutover War Room",
                "meeting_date": "2026-12-19",
                "content": "We decided to deploy Meetings Cloud on Cloud Run with Neon DB.",
                "auto_analyze": False,
            })
            assert r_note.status_code == 200
            mid = r_note.json()["meeting"]["id"]

            r_search = client_a.get("/api/search", params={"q": "Neon Cutover"})
            assert r_search.status_code == 200
            assert any(x["id"] == mid for x in r_search.json()["results"])

            r_act = client_a.post("/api/actions", json={"text": "Verify Cloud Run secrets", "owner": "Alice"})
            assert r_act.status_code == 200
            aid = r_act.json()["action"]["id"]
            r_patch = client_a.patch(f"/api/actions/{aid}", json={"done": True, "pinned": True})
            assert r_patch.status_code == 200 and r_patch.json()["action"]["done"] is True

            # 6. Multi-tenant isolation: User B MUST NOT see User A's meetings, actions, or keys!
            dash_b = client_b.get("/api/dashboard").json()
            assert dash_b["stats"]["meetings"] == 0
            assert dash_b["stats"]["open_actions"] == 0
            assert client_b.get(f"/api/meetings/{mid}").status_code == 404
            assert client_b.patch(f"/api/actions/{aid}", json={"done": False}).status_code == 404
            providers_b = {p["provider"]: p for p in dash_b["ai_providers"]}
            assert providers_b["claude_token"]["user_configured"] is False
            assert providers_b["claude_token"]["platform_available"] is True

            # 7. Logout revokes session
            assert client_a.post("/auth/logout").status_code == 200
            assert client_a.get("/api/me").status_code == 401
    finally:
        with db.connection() as conn:
            conn.execute("DELETE FROM users WHERE email IN (%s, %s)", (email_a, email_b))
        db.close()
