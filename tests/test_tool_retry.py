"""jobs.claude_json: a connector tool that hadn't connected yet ("no tool for it has been surfaced in this session")
gets one retry; other errors and ordinary meeting text don't.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import jobs  # noqa: E402

SURFACED = ("The Google Drive search_files tool is not available to me; no tool for it has been surfaced in this "
            "session, so I could not run the query. The Google Drive connector may not be connected or enabled.")


def reply(data):
    out = json.dumps({"structured_output": data, "result": ""})
    return subprocess.CompletedProcess([], 0, out, "")


class ToolMissingTest(unittest.TestCase):
    def test_detects_missing_tool_replies(self):
        for text in (SURFACED, "search_files tool is not available", "The connector isn't available right now",
                     "Tool mcp__claude_ai_Google_Drive__search_files has not been surfaced"):
            self.assertTrue(jobs.tool_missing(text), text)

    def test_ignores_other_errors(self):
        for text in ("", None, "permission denied for file 123", "rate limit reached", "the file was not found"):
            self.assertFalse(jobs.tool_missing(text), text)


class RetryTest(unittest.TestCase):
    def run_with(self, replies, tools=("mcp__claude_ai_Google_Drive__search_files",)):
        calls = []

        def fake(cmd, prompt, timeout=None, cwd=None, **kw):
            calls.append(cmd)
            return replies[len(calls) - 1]
        with mock.patch.object(jobs, "run_cli", fake), mock.patch.object(jobs, "RETRY_WAIT", 0), \
                mock.patch.object(jobs.usage, "claude_stats", lambda *a: None), \
                mock.patch.object(jobs.usage, "record", lambda *a, **k: None):   # never the real usage log
            data, _ = jobs.claude_json("find docs", {"type": "object"}, tools=tools, route_google=False)
        return data, calls

    def test_retries_once_when_the_connector_was_not_ready(self):
        data, calls = self.run_with([reply({"docs": [], "error": SURFACED}), reply({"docs": [{"id": "d1"}], "error": ""})])
        self.assertEqual(len(calls), 2)
        self.assertEqual(data["docs"], [{"id": "d1"}])

    def test_only_one_retry(self):
        data, calls = self.run_with([reply({"error": SURFACED})] * 3)
        self.assertEqual(len(calls), 2)
        self.assertTrue(jobs.tool_missing(data["error"]))

    def test_no_retry_for_other_errors_or_without_mcp_tools(self):
        _, calls = self.run_with([reply({"error": "rate limit reached"})] * 2)
        self.assertEqual(len(calls), 1)
        _, calls = self.run_with([reply({"error": SURFACED})] * 2, tools=())
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
