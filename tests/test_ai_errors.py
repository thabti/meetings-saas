"""AI tool errors in plain language (failures.explain / reset_after) and pausing until the stated reset (llm).

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import failures  # noqa: E402
from meetings.core import llm  # noqa: E402

GEMINI_429 = ('all providers failed: antigravity: exit 3 status ERROR: s. AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED '
              '(code 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in '
              '41h1m2s.","status":"RESOURCE_EXHAUSTED","error_code":429,"retryable":true}')


class ExplainTests(unittest.TestCase):
    def test_quota_with_reset_time(self):
        p = failures.explain(GEMINI_429, "antigravity")
        self.assertEqual((p["kind"], p["title"]), ("limit", "Usage limit reached"))
        self.assertIn("Gemini (Antigravity)", p["detail"])
        self.assertIn("in 1 d 17 h", p["detail"])
        self.assertIn("next AI tool", p["detail"])
        reset = dt.datetime.fromisoformat(p["reset_at"])
        self.assertAlmostEqual((reset - dt.datetime.now().astimezone()).total_seconds() / 3600, 41, delta=0.1)
        self.assertEqual(p["raw"], GEMINI_429)

    def test_reset_phrases(self):
        self.assertEqual(failures.reset_after("Resets in 41h1m2s"), dt.timedelta(hours=41, minutes=1, seconds=2))
        self.assertEqual(failures.reset_after("please try again in 5m"), dt.timedelta(minutes=5))
        self.assertEqual(failures.reset_after("usage limit; resets in 2 hours 30 minutes"), dt.timedelta(hours=2, minutes=30))
        self.assertIsNone(failures.reset_after("usage limit reached"))

    def test_other_kinds(self):
        self.assertEqual(failures.explain("Error: Not logged in. Run claude auth login", "claude")["kind"], "auth")
        self.assertEqual(failures.explain("getaddrinfo ENOTFOUND api.openai.com", "codex")["kind"], "network")
        self.assertEqual(failures.explain("timed out after 60s", "codex")["kind"], "timeout")
        self.assertEqual(failures.explain("something odd", "codex")["kind"], "other")


class PauseTests(unittest.TestCase):
    def test_a_limit_pauses_until_its_reset_not_one_hour(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(llm, "LIMITS", os.path.join(d, "limits.jsonl")):
            llm._mark_limited("antigravity", GEMINI_429)
            until = llm.limited_until()["antigravity"]
            self.assertGreater(until - dt.datetime.now().astimezone(), dt.timedelta(hours=40))
            llm._mark_limited("codex", "usage limit reached")          # no reset given: the default pause
            self.assertLess(llm.limited_until()["codex"] - dt.datetime.now().astimezone(), dt.timedelta(hours=2))


if __name__ == "__main__":
    unittest.main()
