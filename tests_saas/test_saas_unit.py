"""Unit tests for SaaS crypto, Google OAuth URLs/scopes, AI credential validation & fallback."""
from __future__ import annotations

import pytest

from saas.ai_engine import AIEngine, parse_json_output, strict_schema, validate_credential
from saas.config import Settings
from saas.crypto import SecretBox, generate_token, hash_token, mask_secret
from saas.google_oauth import build_auth_url, scope_status
from saas.sync_service import _clean_vtt_or_srt


def test_secret_box_roundtrip_and_wrong_key():
    box1 = SecretBox("super-secret-passphrase")
    ct = box1.encrypt("sk-ant-oat01-team-token-123456")
    assert ct and ct != "sk-ant-oat01-team-token-123456"
    assert box1.decrypt(ct) == "sk-ant-oat01-team-token-123456"

    box2 = SecretBox("different-secret")
    with pytest.raises(ValueError):
        box2.decrypt(ct)


def test_mask_and_hash():
    assert mask_secret("sk-ant-oat01-abcdef1234") == "sk-ant-…1234"
    assert mask_secret("") == ""
    t = generate_token(24)
    assert hash_token(t, "pep") == hash_token(t, "pep")
    assert hash_token(t, "pep") != hash_token(t, "other")


def test_google_auth_url_contains_elevated_scopes():
    cfg = Settings(
        google_client_id="cid-123",
        google_client_secret="csec-456",
        app_base_url="https://meetings.example.com",
    )
    url = build_auth_url(cfg, state="st-xyz")
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert "gmail.readonly" in url
    assert "calendar.readonly" in url
    assert "drive.readonly" in url
    assert "documents.readonly" in url
    assert "https%3A%2F%2Fmeetings.example.com%2Fauth%2Fgoogle%2Fcallback" in url


def test_scope_status_mapping():
    st = scope_status([
        "openid",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/drive.readonly",
    ])
    assert st["gmail"] is True
    assert st["calendar"] is True
    assert st["drive"] is True
    assert st["chat"] is False


def test_validate_credentials():
    assert validate_credential("claude_token", "sk-ant-oat01-validtoken") is None
    assert validate_credential("anthropic", "sk-ant-api03-validkey") is None
    assert validate_credential("openai", "sk-proj-validkey") is None
    assert validate_credential("openrouter", "sk-or-v1-validkey") is None
    assert validate_credential("gemini", "AIzaSyValidKey") is None
    assert validate_credential("openai", "bad-prefix") is not None
    assert validate_credential("unknown", "sk-123") is not None
    assert validate_credential("openai", "sk-has space") is not None


def test_strict_schema_and_json_parser():
    s = strict_schema({"type": "object", "properties": {"a": {"type": "string"}}})
    assert s["additionalProperties"] is False
    assert s["required"] == ["a"]
    assert parse_json_output('```json\n{"ok": true}\n```') == {"ok": True}
    assert parse_json_output('Here is JSON: {"x": 1} done') == {"x": 1}


def test_clean_vtt():
    vtt = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.000\nAlice: Hello team.\n\n2\n00:00:05.000 --> 00:00:08.000\nBob: Ready for launch."
    cleaned = _clean_vtt_or_srt(vtt)
    assert "00:00:01" not in cleaned
    assert "Alice: Hello team." in cleaned
    assert "Bob: Ready for launch." in cleaned


def test_ai_candidate_resolution_user_then_platform():
    class FakeDB:
        def list_ai_credentials(self, _uid):
            return [{"provider": "openai", "secret_enc": box.encrypt("sk-user-openai-key"), "model": "gpt-4.1"}]

    box = SecretBox("unit-test-secret")
    cfg = Settings(platform_claude_oauth_token="sk-ant-oat01-platform-token")
    engine = AIEngine(FakeDB(), box, cfg)  # type: ignore[arg-type]

    user = {"id": "u1", "settings": {"llm_order": ["claude_token", "openai"], "use_platform_ai": True}}
    cands = engine._resolve_candidates(user)
    # User's own key comes first, then platform fallback
    assert cands[0][0] == "openai" and cands[0][3] == "user"
    assert cands[1][0] == "claude_token" and cands[1][3] == "platform"

    user_no_plat = {"id": "u1", "settings": {"use_platform_ai": False}}
    cands2 = engine._resolve_candidates(user_no_plat)
    assert len(cands2) == 1 and cands2[0][0] == "openai"


def test_data_adapter_md_and_api_data_contract():
    from saas.data_adapter import build_api_data, md_to_html

    rendered = md_to_html("## Summary\n- Shipped **v2**\n- Linked [Docs](https://example.com)")
    assert "<h4>Summary</h4>" in rendered
    assert "<strong>v2</strong>" in rendered
    assert '<a href="https://example.com"' in rendered

    class StubDB:
        def list_meetings(self, _uid, limit=250):
            return [{
                "id": "m1", "title": "Weekly Sync", "meeting_date": "2026-12-19",
                "start_time": "2026-12-19T10:00:00+00:00", "end_time": "2026-12-19T10:30:00+00:00",
                "attendees": ["Alice", "Bob"], "summary_md": "We decided to launch.",
                "decisions": ["Launch Monday"], "transcript_text": "Alice: hi", "raw_md": "notes",
                "source": "manual", "reviewed": False, "meta": {}, "updated_at": "2026-12-19T11:00:00+00:00",
            }]
        def list_actions(self, _uid, include_done=True):
            return [
                {"id": "a1", "meeting_id": "m1", "action_key": "m1::Send deck", "text": "Send deck", "owner": "Alice", "due_date": "2026-12-20", "done": False, "pinned": True, "priority": "normal", "source": "ai", "updated_at": "2026-12-19T11:00:00+00:00"},
                {"id": "a2", "meeting_id": None, "action_key": "custom::x1", "text": "Follow up", "owner": "Alice", "due_date": "", "done": False, "pinned": False, "priority": "topic:Ops", "source": "manual", "created_at": "2026-12-19T11:00:00+00:00"},
            ]
        def list_all_calendar_events(self, _uid):
            return [{"id": "e1", "title": "Weekly Sync", "start_time": "2026-12-19T10:00:00+00:00", "end_time": "2026-12-19T10:30:00+00:00", "attendees": ["Alice"], "hangout_link": "https://meet.google.com/abc", "html_link": "", "description": "Agenda", "prep_brief": {}}]
        def list_all_latest_digests(self, _uid): return {}
        def list_meeting_links(self, _uid): return []
        def list_annotations(self, _uid): return [{"id": "an1", "meeting_id": "m1", "quote": "launch", "note": "key", "tag": "decision", "where_loc": "summary", "created_at": "2026-12-19T11:00:00+00:00"}]
        def list_jobs(self, _uid, limit=10): return []
        def list_projects(self, _uid): return [{"id": "p1", "slug": "core", "name": "Core", "description": "Core app", "color": "#b4593c", "status": "active", "summary": {"category": "Product", "pinned": True}, "open_actions": 1, "updated_at": "2026-12-19T11:00:00+00:00"}]
        def list_meeting_projects(self, _uid): return [{"meeting_id": "m1", "project_id": "p1"}]

    user = {"id": "u1", "email": "alice@example.com", "name": "Alice", "avatar_url": "", "settings": {}}
    d = build_api_data(StubDB(), user, google_info={"connected": False, "services": {}, "scopes": []}, ai_providers=[])  # type: ignore[arg-type]
    assert d["me"] == "Alice"
    assert len(d["meetings"]) == 1 and d["meetings"][0]["title"] == "Weekly Sync"
    assert d["pins"] == ["m1::Send deck"]
    assert len(d["custom_actions"]) == 1 and d["custom_actions"][0]["topic"] == "Ops"
    assert len(d["annotations"]) == 1
    assert d["projects"]["projects"][0]["meetings"] == ["m1"]
    assert d["decisions"]["decisions"][0]["title"] == "Launch Monday"
    assert isinstance(d["people"], list) and d["people"][0]["name"] == "Alice"
    assert "2026-12-19" in d["days"]
    assert d["weekly"] is not None and d["weekly"]["headline"]


def test_ui_assets_and_styled_pages():
    from fastapi.testclient import TestClient
    from saas.app import create_app

    user = {"id": "u1", "email": "alice@example.com", "name": "Alice", "avatar_url": "", "settings": {}}

    class MiniDB:
        def init_schema(self): pass
        def ping(self): return True
        def get_user_by_session_hash(self, h): return user if h else None
        def list_ai_usage(self, _uid, days=30): return []
        def list_jobs(self, _uid, limit=20): return []
        def list_ai_credentials(self, _uid): return []
        def get_oauth_token(self, _uid, _prov): return None
        def inventory_user_data(self, _uid):
            return {"word": "DELETE", "notes": 2, "files": 5, "bytes": 10240, "parts": [{"label": "Meetings", "files": 2, "bytes": 8192}], "items": [{"label": "Meetings", "count": 2}]}
        def update_user_settings(self, _uid, patch):
            user["settings"] = {**user["settings"], **patch}
            return user

    app = create_app(Settings(session_secret="test-secret"), db=MiniDB())  # type: ignore[arg-type]
    client = TestClient(app)

    assert client.get("/logo.svg").status_code == 200
    assert client.get("/favicon.svg").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/fonts/fonts.css").status_code == 200
    assert client.get("/fonts/geist-latin.woff2").status_code == 200
    assert client.get("/icons/192.png").status_code == 200
    assert client.get("/sw.js").status_code == 200

    # Unauthenticated checks
    login = client.get("/login")
    assert login.status_code == 200
    assert "#fffefa" in login.text and "#b4593c" in login.text and "/logo.svg" in login.text
    assert client.get("/install").status_code == 200
    assert "Install Meetings" in client.get("/install").text
    assert client.get("/setup", follow_redirects=False).status_code == 302
    assert client.get("/api/data").status_code == 401

    # Authenticated checks for /setup, /api/usage, /api/queue, /mcp, /api/project-category-suggest
    client.cookies.set("meetings_session", "valid-token")
    setup_resp = client.get("/setup")
    assert setup_resp.status_code == 200
    assert "Welcome to Meetings" in setup_resp.text and "Connect an AI (BYOK)" in setup_resp.text

    usage = client.get("/api/usage?days=7").json()
    assert "totals" in usage and "by_provider" in usage and "by_day" in usage and "tools" in usage

    queue = client.get("/api/queue").json()
    assert "budget" in queue and "limit_claude_usd" in queue["budget"] and "today" in queue and "rules" in queue

    mcp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()
    assert len(mcp["result"]["tools"]) >= 4

    cat = client.post("/api/project-category-suggest", json={"name": "Cloud API Platform"}).json()
    assert cat["category"] == "Engineering"

    bk = client.get("/api/backups").json()
    assert bk["available"] is True and isinstance(bk["dir"], str) and isinstance(bk["backups"], list)
    assert client.post("/api/backup").json()["ok"] is True

    inv = client.get("/api/reset").json()
    assert inv["word"] == "DELETE" and "parts" in inv and "bytes" in inv

    st = client.get("/api/setup/status").json()
    assert "claude_token" in st["api_keys"] and "providers" in st
    assert client.post("/api/setup/config", json={"atlassian": {"site": "https://x.atlassian.net", "cloud_id": "cid"}}).json()["ok"] is True

    gs = client.get("/api/google-status").json()
    assert gs["gwscli"]["installed"] is True and isinstance(gs["summary"], list)

    assert client.get("/api/chat-spaces").json() == {"spaces": []}
    assert client.post("/api/open-url", json={"url": "https://example.com"}).status_code == 501

    assert client.get("/cli/meetings_sync.py").status_code == 200
    assert "collect_granola" in client.get("/cli/meetings_sync.py").text
    assert client.get("/cli/install.sh").status_code == 200
    assert "meetings-sync" in client.get("/cli/install.sh").text
    dl = client.get("/download/mac-tray", follow_redirects=False)
    assert dl.status_code in (200, 302)


def test_semantic_embeddings_hybrid_search_and_knowledge_graph():
    from saas.intelligence import build_knowledge_graph, cosine_similarity, hybrid_search, local_embed
    from saas.crypto import SecretBox

    v1 = local_embed("Enterprise pricing discount pushback and annual billing contract")
    v2 = local_embed("Annual enterprise billing and pricing discount negotiation")
    v3 = local_embed("Kubernetes cluster pod autoscaling and memory limits")
    assert cosine_similarity(v1, v2) > cosine_similarity(v1, v3)
    assert cosine_similarity(v1, v2) > 0.35

    embs_store = {}
    meetings = [
        {"id": "m1", "title": "Enterprise Pricing Review", "meeting_date": "2026-12-18", "attendees": ["Alice", "Bob"], "summary_md": "Discussed enterprise pricing tiers and annual discount.", "decisions": ["Offer 15% annual discount"], "transcript_text": ""},
        {"id": "m2", "title": "Acme Corp Renewal", "meeting_date": "2026-12-19", "attendees": ["Alice", "Carol"], "summary_md": "Acme requested enterprise pricing discount for annual contract.", "decisions": ["Send revised quote"], "transcript_text": ""},
        {"id": "m3", "title": "Infra Scaling", "meeting_date": "2026-12-19", "attendees": ["Dave"], "summary_md": "Cloud Run autoscaling and Neon connection pool.", "decisions": [], "transcript_text": ""},
    ]

    class GraphDB:
        def list_meetings(self, _uid, limit=200): return meetings
        def search_meetings(self, _uid, _q, limit=20): return []  # force pure semantic match!
        def list_projects(self, _uid): return [{"id": "p1", "name": "Revenue", "description": "Pricing & renewals", "color": "#b4593c", "summary": {}, "meeting_count": 2}]
        def list_meeting_projects(self, _uid): return [{"meeting_id": "m1", "project_id": "p1"}, {"meeting_id": "m2", "project_id": "p1"}]
        def list_meeting_links(self, _uid): return []
        def list_actions(self, _uid, include_done=False): return []
        def list_ai_credentials(self, _uid): return []
        def list_meeting_embeddings(self, _uid): return dict(embs_store)
        def upsert_meeting_embedding(self, _uid, mid, vec, **kw): embs_store[mid] = {"meeting_id": mid, "vector": vec, **kw}

    user = {"id": "u1", "email": "alice@example.com", "name": "Alice", "settings": {}}
    cfg = Settings(session_secret="s")
    box = SecretBox("s")

    # Hybrid search finds pricing meetings purely semantically even when FTS returns empty
    hits = hybrid_search(GraphDB(), box, cfg, user, "annual discount negotiation", limit=5)  # type: ignore[arg-type]
    assert hits and hits[0]["id"] in ("m1", "m2")
    assert hits[0]["match_mode"] == "semantic"

    # Knowledge graph connects projects, meetings, people, decisions, and auto semantic links
    g = build_knowledge_graph(GraphDB(), box, cfg, user)  # type: ignore[arg-type]
    assert g["stats"]["meetings"] == 3
    assert g["stats"]["semantic_links"] >= 1
    assert any(e["kind"] == "semantic" for e in g["edges"])


def test_desktop_oauth_loopback_and_bearer_auth():
    from urllib.parse import parse_qs, urlparse
    from fastapi.testclient import TestClient
    from saas.app import create_app

    user = {"id": "u1", "email": "alice@example.com", "name": "Alice", "avatar_url": "", "settings": {}}
    saved_tokens = {}

    class TokenDB:
        def init_schema(self): pass
        def get_user_by_session_hash(self, h): return user if h else None
        def create_api_token(self, uid, name, token_prefix, token_hash):
            saved_tokens[token_hash] = user
            return {"id": "t1", "name": name, "token_prefix": token_prefix}
        def get_user_by_api_token_hash(self, th, source=""): return saved_tokens.get(th)
        def get_oauth_token(self, _uid, _p): return None
        def list_ai_credentials(self, _uid): return []

    app = create_app(Settings(session_secret="test-secret", google_client_id="cid", google_client_secret="csec"), db=TokenDB())  # type: ignore[arg-type]
    client = TestClient(app)

    # 1. Unauthenticated desktop start redirects to Google OAuth with next=/auth/desktop/complete...
    r1 = client.get("/auth/desktop/start?port=54321&nonce=abc1234567", follow_redirects=False)
    assert r1.status_code == 302
    assert r1.headers["location"].startswith("/auth/google/login?next=")

    # 2. Authenticated desktop complete mints mtg_... token & redirects to 127.0.0.1 callback
    client.cookies.set("meetings_session", "sess")
    r2 = client.get("/auth/desktop/complete?port=54321&nonce=abc1234567", follow_redirects=False)
    assert r2.status_code == 302
    loc = urlparse(r2.headers["location"])
    assert loc.hostname == "127.0.0.1" and loc.port == 54321 and loc.path == "/callback"
    qs = parse_qs(loc.query)
    minted = qs["token"][0]
    assert minted.startswith("mtg_") and qs["nonce"][0] == "abc1234567" and qs["email"][0] == "alice@example.com"

    # 3. Minted Bearer token authenticates /api/me without any session cookie!
    client.cookies.clear()
    r3 = client.get("/api/me", headers={"Authorization": f"Bearer {minted}"})
    assert r3.status_code == 200 and r3.json()["user"]["email"] == "alice@example.com"




