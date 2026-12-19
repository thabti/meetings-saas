"""Provider fallback: Gemini -> Codex -> Claude, and limited providers are skipped for a while (no AI calls)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import llm  # noqa: E402

SCHEMA = {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(llm, "LIMITS", os.path.join(self.tmp.name, "limits.jsonl")),
                        mock.patch.object(llm, "WORK", self.tmp.name),
                        mock.patch.object(llm.os.path, "exists", return_value=True),
                        mock.patch("sys.stdout")]
        for p in self.patches:
            p.start()
        self.calls = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def runners(self, codex_error):
        def fail_gemini(*a):
            self.calls.append("antigravity")
            raise RuntimeError("RESOURCE_EXHAUSTED (code 429): Individual quota reached")

        def codex(*a):
            self.calls.append("codex")
            raise RuntimeError(codex_error)

        def claude(*a):
            self.calls.append("claude")
            return {"a": "ok"}
        return {"antigravity": fail_gemini, "codex": codex, "claude": claude}

    def test_codex_limit_falls_back_to_claude_and_is_benched(self):
        with mock.patch.dict(llm.RUNNERS, self.runners("You've hit your usage limit. Try again at 6:00 PM."), clear=True):
            data, who = llm.run_json("p", SCHEMA, order=["antigravity", "codex", "claude"])
            self.assertEqual((data, who), ({"a": "ok"}, "claude"))
            self.assertEqual(self.calls, ["antigravity", "codex", "claude"])
            self.calls.clear()
            llm.run_json("p", SCHEMA, order=["antigravity", "codex", "claude"])
            self.assertEqual(self.calls, ["claude"])          # both limited ones skipped next time
        self.assertEqual(set(llm.limited_until()), {"antigravity", "codex"})

    def test_an_empty_answer_moves_on_to_the_next_provider(self):
        def empty(*a):
            self.calls.append("codex")
            return {"a": ""}

        def full(*a):
            self.calls.append("claude")
            return {"a": "content"}
        with mock.patch.dict(llm.RUNNERS, {"codex": empty, "claude": full}, clear=True):
            data, who = llm.run_json("p", SCHEMA, order=["codex", "claude"], check=lambda d: "" if d["a"] else "empty")
        self.assertEqual((data, who, self.calls), ({"a": "content"}, "claude", ["codex", "claude"]))
        self.assertEqual(llm.limited_until(), {})   # an empty answer is not a usage limit

    def test_a_normal_error_does_not_bench(self):
        with mock.patch.dict(llm.RUNNERS, self.runners("exit 1: some parse problem"), clear=True):
            llm.run_json("p", SCHEMA, order=["codex", "claude"])
        self.assertEqual(llm.limited_until(), {})

    def test_all_benched_still_tries_them(self):
        llm._mark_limited("claude", "usage limit")
        with mock.patch.dict(llm.RUNNERS, self.runners("x"), clear=True):
            self.assertEqual(llm.run_json("p", SCHEMA, order=["claude"])[1], "claude")


if __name__ == "__main__":
    unittest.main()
