"""Live model lists per API key (provider APIs mocked): chat models only, newest first, fallback on errors."""
import pytest

from saas import ai_engine


@pytest.fixture(autouse=True)
def fresh_cache():
    ai_engine._MODEL_CACHE.clear()


def fake(responses):
    def _get(url, headers=None, params=None):
        for k, v in responses.items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return v
        raise AssertionError(url)
    return _get


def test_openai_keeps_chat_models_newest_first(monkeypatch):
    monkeypatch.setattr(ai_engine, "_get_json", fake({"api.openai.com": {"data": [
        {"id": "gpt-5", "created": 1}, {"id": "gpt-6.3", "created": 9}, {"id": "o5-mini", "created": 5},
        {"id": "text-embedding-3-large", "created": 8}, {"id": "gpt-4o-realtime-preview", "created": 7},
        {"id": "gpt-image-2", "created": 8}, {"id": "whisper-1", "created": 2}, {"id": "gpt-5-2025-08-07", "created": 3},
        {"id": "gpt-4o-mini-tts", "created": 6}]}}))
    assert ai_engine.list_provider_models("openai", "sk-x") == ["gpt-6.3", "o5-mini", "gpt-5"]


def test_anthropic_pages_and_claude_token_adds_aliases(monkeypatch):
    pages = iter([{"data": [{"id": "claude-opus-5-5"}], "has_more": True, "last_id": "claude-opus-5-5"},
                  {"data": [{"id": "claude-sonnet-5-5"}], "has_more": False}])
    monkeypatch.setattr(ai_engine, "_get_json", lambda url, headers=None, params=None: next(pages))
    assert ai_engine.list_provider_models("claude_token", "sk-ant-oat01-x") == ["claude-opus-5-5", "claude-sonnet-5-5", "opus", "sonnet", "haiku"]


def test_gemini_generate_models_newest_version_first(monkeypatch):
    monkeypatch.setattr(ai_engine, "_get_json", fake({"generativelanguage": {"models": [
        {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-3.1-pro", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-3.1-pro-preview", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemini-embedding-001", "supportedGenerationMethods": ["generateContent"]}]}}))
    assert ai_engine.list_provider_models("gemini", "k") == ["gemini-3.1-pro", "gemini-3.1-pro-preview", "gemini-2.5-flash"]


def test_openrouter_checks_key_and_keeps_structured_output_models(monkeypatch):
    monkeypatch.setattr(ai_engine, "_get_json", fake({"/key": {"data": {}}, "/models": {"data": [
        {"id": "a/old", "created": 1, "supported_parameters": ["response_format"]},
        {"id": "b/new", "created": 5, "supported_parameters": ["structured_outputs"]},
        {"id": "c/plain", "created": 9, "supported_parameters": ["temperature"]}]}}))
    assert ai_engine.list_provider_models("openrouter", "k") == ["openrouter/auto", "b/new", "a/old"]


class FakeDB:
    def list_ai_credentials(self, uid):
        return []


def test_models_for_falls_back_without_key_or_on_refused_key(monkeypatch):
    from saas.config import Settings
    eng = ai_engine.AIEngine(FakeDB(), None, Settings())
    r = eng.models_for({"id": "u"}, "openai")
    assert r["source"] == "fallback" and r["models"] and "Add a key" in r["error"]
    monkeypatch.setattr(ai_engine, "_get_json", fake({"api.openai.com": ai_engine.AIError("The key was refused")}))
    r = eng.models_for({"id": "u"}, "openai", "sk-bad")
    assert r["source"] == "fallback" and "refused" in r["error"]
    monkeypatch.setattr(ai_engine, "_get_json", fake({"api.openai.com": {"data": [{"id": "gpt-6.3", "created": 1}]}}))
    assert eng.models_for({"id": "u"}, "openai", "sk-good") == {"models": ["gpt-6.3"], "source": "live", "error": ""}


def test_gemini_accepts_standard_and_new_auth_keys():
    from saas.ai_engine import validate_credential
    assert validate_credential("gemini", "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE0") is None
    assert validate_credential("gemini", "AQ.FAKEfakeFAKEfakeFAKEfakeFAKEfakeFAKE") is None
    assert "AQ." in validate_credential("gemini", "sk-not-a-gemini-key")
    assert validate_credential("openai", "sk-proj-FAKE") is None          # single-prefix providers unchanged


def test_gemini_key_sent_in_header_not_url(monkeypatch):
    from saas.config import Settings
    seen = {}

    class R:
        status_code = 200
        text = ""
        def json(self): return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

    def post(url, params=None, headers=None, json=None, timeout=None):
        seen.update(url=url, params=params, headers=headers)
        return R()
    monkeypatch.setattr(ai_engine.httpx, "post", post)
    eng = ai_engine.AIEngine(FakeDB(), None, Settings())
    assert eng._call_gemini("AQ.FAKEKEY", "gemini-x", "hi", {"type": "object"}, 5) == {"ok": True}
    assert seen["headers"]["x-goog-api-key"] == "AQ.FAKEKEY" and not seen["params"] and "AQ." not in seen["url"]


class ChainDB:
    def __init__(self, rows):
        self.rows, self.usage = rows, []

    def list_ai_credentials(self, uid):
        return self.rows

    def record_ai_usage(self, **kw):
        self.usage.append(kw)


def _engine(rows):
    from saas.config import Settings
    from saas.crypto import SecretBox
    box = SecretBox("test-key")
    db = ChainDB([{**r, "secret_enc": box.encrypt(r["secret"])} for r in rows])
    return ai_engine.AIEngine(db, box, Settings()), db


def test_model_chain_parsing_and_limits():
    assert ai_engine.model_chain(" a, b ,a,,c", "d") == ["a", "b", "c"]
    assert ai_engine.model_chain("", "d") == ["d"]
    assert ai_engine.validate_models("a,b,c,d,e,f") and ai_engine.validate_models("a,b c")
    assert ai_engine.validate_models("a,b") is None


def test_models_tried_in_order_next_one_when_one_fails(monkeypatch):
    eng, db = _engine([{"provider": "openai", "secret": "sk-x", "model": "gpt-a,gpt-b,gpt-c"}])
    tried = []

    def run(provider, secret, model, prompt, schema, timeout=0):
        tried.append(model)
        if model == "gpt-a":
            raise ai_engine.AIError("rate limit reached for gpt-a (429)")
        return {"ok": True}
    monkeypatch.setattr(eng, "run_json_with_secret", run)
    data, provider, model = eng.run_json({"id": "u", "settings": {"use_platform_ai": False}}, "p", {})
    assert (provider, model) == ("openai", "gpt-b") and tried == ["gpt-a", "gpt-b"]


def test_refused_key_skips_that_providers_other_models(monkeypatch):
    eng, _ = _engine([{"provider": "openai", "secret": "sk-bad", "model": "gpt-a,gpt-b"},
                      {"provider": "gemini", "secret": "AIzaX", "model": "gemini-x"}])
    tried = []

    def run(provider, secret, model, prompt, schema, timeout=0):
        tried.append(model)
        if provider == "openai":
            raise ai_engine.AIError("OpenAI HTTP 401: Incorrect API key provided")
        return {"ok": True}
    monkeypatch.setattr(eng, "run_json_with_secret", run)
    _, provider, _ = eng.run_json({"id": "u", "settings": {"use_platform_ai": False, "llm_order": ["openai", "gemini"]}}, "p", {})
    assert provider == "gemini" and tried == ["gpt-a", "gemini-x"]      # gpt-b skipped: same refused key


def test_provider_status_exposes_chain():
    eng, _ = _engine([{"provider": "openai", "secret": "sk-x", "model": "gpt-a,gpt-b"}])
    st = {p["provider"]: p for p in eng.provider_status({"id": "u", "settings": {}})}
    assert st["openai"]["model_chain"] == ["gpt-a", "gpt-b"] and st["openai"]["model"] == "gpt-a"
    assert st["gemini"]["model_chain"] == [ai_engine.PROVIDERS["gemini"]["default_model"]]


def test_test_credential_reports_each_model(monkeypatch):
    eng, _ = _engine([])

    def run(provider, secret, model, prompt, schema, timeout=0):
        if model == "gone":
            raise ai_engine.AIError("model not found (404)")
        return {"ok": True}
    monkeypatch.setattr(eng, "run_json_with_secret", run)
    r = eng.test_credential("openai", "sk-x", "gone,gpt-ok")
    assert r["model"] == "gpt-ok" and [x["ok"] for x in r["results"]] == [False, True]


def test_saving_only_the_model_order_keeps_the_stored_key():
    from fastapi.testclient import TestClient
    from saas.app import create_app
    from saas.config import Settings
    from saas.crypto import SecretBox
    user = {"id": "u1", "email": "a@example.com", "settings": {}}
    old = SecretBox(Settings().session_secret).encrypt("sk-old-key")

    class DB:
        saved = []
        def init_schema(self): pass
        def get_user_by_session_hash(self, h): return user
        def list_ai_credentials(self, uid): return [{"provider": "openai", "secret_enc": old, "model": "gpt-a"}]
        def upsert_ai_credential(self, **kw): self.saved.append(kw)
        def record_ai_usage(self, **kw): pass

    c = TestClient(create_app(settings=Settings(), db=DB()))
    c.cookies.set("meetings_session", "x")
    r = c.post("/api/ai/credentials", json={"provider": "openai", "secret": "", "model": "gpt-b, gpt-a"})
    assert r.status_code == 200, r.text
    assert DB.saved[-1]["secret_enc"] == old and DB.saved[-1]["model"] == "gpt-b,gpt-a"
    assert c.post("/api/ai/credentials", json={"provider": "gemini", "secret": "", "model": "x"}).status_code == 400   # no saved key
