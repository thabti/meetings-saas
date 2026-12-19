"""Bring-your-own API keys: private append-only storage, masking, validation, the three HTTP runners (no network),
and setup's rule that a key is only saved after a successful test."""
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.core import keys, llm  # noqa: E402
from meetings.web import setup_api  # noqa: E402

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}, "items": {"type": "array", "items": {
    "type": "object", "properties": {"t": {"type": "string"}}}}}, "required": ["ok"]}


class KeyStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(keys, "PATH", os.path.join(self.tmp.name, "keys.jsonl"))
        self.p.start()
        self.env = mock.patch.dict(os.environ, {v["env"]: "" for v in keys.API.values()})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.p.stop()
        self.tmp.cleanup()

    def test_save_mask_clear_append_only(self):
        self.assertFalse(keys.has("openrouter"))
        keys.save("openrouter", key="sk-or-v1-abcdefghijklmnop1234", model="anthropic/claude-sonnet-5.5")
        k, model, src = keys.get("openrouter")
        self.assertEqual((k, model, src), ("sk-or-v1-abcdefghijklmnop1234", "anthropic/claude-sonnet-5.5", "saved"))
        m = keys.masked("openrouter")
        self.assertTrue(m["configured"])
        self.assertNotIn("abcdefghijklmnop", json.dumps(m))          # the page never sees the key
        if os.name != "nt":   # Windows has no Unix modes; the file is in the user's own profile folder
            self.assertEqual(stat.S_IMODE(os.stat(keys.PATH).st_mode), 0o600)
        keys.save("openrouter", model="openrouter/auto")             # change only the model: key kept
        self.assertEqual(keys.get("openrouter")[:2], ("sk-or-v1-abcdefghijklmnop1234", "openrouter/auto"))
        keys.save("openrouter", clear=True)
        self.assertFalse(keys.has("openrouter"))
        with open(keys.PATH) as f:
            self.assertEqual(len(f.readlines()), 3)                   # every change is a new line

    def test_env_wins_and_default_model(self):
        keys.save("openai", key="sk-saved-0123456789abcdef")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-0123456789abcdef"}):
            self.assertEqual(keys.get("openai"), ("sk-env-0123456789abcdef", keys.API["openai"]["model"], "env"))

    def test_check(self):
        self.assertIsNone(keys.check("anthropic", "sk-ant-api03-xyz", "claude-opus-5-5"))
        self.assertIn("start with", keys.check("anthropic", "sk-or-v1-xyz"))
        self.assertIn("spaces", keys.check("openai", "sk-abc def"))
        self.assertIn("unknown provider", keys.check("mistral", "x"))
        self.assertIn("spaces", keys.check("openrouter", None, "two words"))


class Runners(unittest.TestCase):
    def test_anthropic_request_and_parse(self):
        seen = {}

        def post(url, headers, body, timeout):
            seen.update(url=url, headers=headers, body=body)
            return {"model": "claude-opus-5-5", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": '{"ok": true, "items": []}'}]}
        with mock.patch.object(llm, "_post", post), mock.patch.object(llm, "_key", return_value=("sk-ant-x", "claude-opus-5-5")):
            self.assertEqual(llm._anthropic("hi", SCHEMA, 30), {"ok": True, "items": []})
        self.assertEqual(seen["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen["headers"]["x-api-key"], "sk-ant-x")
        fmt = seen["body"]["output_config"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertFalse(fmt["schema"]["additionalProperties"])      # strict schema
        self.assertFalse(fmt["schema"]["properties"]["items"]["items"]["additionalProperties"])

    def test_anthropic_refusal(self):
        with mock.patch.object(llm, "_post", return_value={"stop_reason": "refusal", "content": []}), \
                mock.patch.object(llm, "_key", return_value=("k", "m")):
            with self.assertRaises(RuntimeError):
                llm._anthropic("hi", SCHEMA, 30)

    def test_openrouter_and_openai(self):
        seen = []

        def post(url, headers, body, timeout):
            seen.append((url, headers, body))
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}
        with mock.patch.object(llm, "_post", post), mock.patch.object(llm, "_key", return_value=("sk-1", "m1")):
            self.assertEqual(llm._openrouter("hi", SCHEMA, 30), {"ok": True})
            self.assertEqual(llm._openai("hi", SCHEMA, 30), {"ok": True})
        (u1, h1, b1), (u2, _, b2) = seen
        self.assertEqual(u1, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(h1["Authorization"], "Bearer sk-1")
        self.assertTrue(b1["provider"]["require_parameters"])
        self.assertEqual(u2, "https://api.openai.com/v1/chat/completions")
        self.assertNotIn("provider", b2)
        self.assertTrue(b2["response_format"]["json_schema"]["strict"])

    def test_upstream_error_in_200(self):
        with mock.patch.object(llm, "_post", return_value={"error": {"code": 429, "message": "Rate limit exceeded"}}), \
                mock.patch.object(llm, "_key", return_value=("k", "m")):
            with self.assertRaises(RuntimeError) as cm:
                llm._openrouter("hi", SCHEMA, 30)
        from meetings.core import failures
        self.assertTrue(failures.is_limit(str(cm.exception)))   # a usage limit benches the provider

    def test_available_follows_keys(self):
        with mock.patch.object(keys, "has", return_value=False):
            self.assertFalse(llm.available("openai"))
            llm.KEY_OVERRIDE["openai"] = {"key": "sk-temp"}
            try:
                self.assertTrue(llm.available("openai"))
            finally:
                llm.KEY_OVERRIDE.pop("openai")


class SetupSavesOnlyWorkingKeys(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(keys, "PATH", os.path.join(self.tmp.name, "keys.jsonl"))
        self.p.start()
        self.env = mock.patch.dict(os.environ, {v["env"]: "" for v in keys.API.values()})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.p.stop()
        self.tmp.cleanup()

    def test_failed_test_is_not_saved(self):
        with mock.patch.object(setup_api, "_real_test", return_value={"provider": "openai", "ok": False, "error": "Not signed in"}):
            code, res = setup_api.ai_key({"provider": "openai", "key": "sk-bad-0123456789abcdef"})
        self.assertEqual(code, 200)
        self.assertFalse(res["saved"])
        self.assertFalse(keys.has("openai"))
        self.assertNotIn("openai", llm.KEY_OVERRIDE)                  # the temporary key is gone again

    def test_good_key_saved_and_added_to_order(self):
        written = {}
        with mock.patch.object(setup_api, "_real_test", return_value={"provider": "openai", "ok": True, "seconds": 1.2}), \
                mock.patch.object(setup_api, "read_config", side_effect=lambda: ({"llm_order": written.get("llm_order", "codex,claude")}, None)), \
                mock.patch.object(setup_api, "write_config", side_effect=lambda u: written.update(u)), \
                mock.patch.object(setup_api, "_apply_live"):
            code, res = setup_api.ai_key({"provider": "openai", "key": "sk-good-0123456789abcdef", "model": "gpt-5"})
        self.assertTrue(res["saved"])
        self.assertTrue(keys.has("openai"))
        self.assertEqual(written["llm_order"], "codex,claude,openai")
        self.assertNotIn("good-0123456789", json.dumps(res))           # the answer carries only the masked key

    def test_bad_input_rejected(self):
        code, res = setup_api.ai_key({"provider": "anthropic", "key": "sk-or-wrong"})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
