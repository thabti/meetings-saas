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
