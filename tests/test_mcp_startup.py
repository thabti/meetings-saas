"""Headless Claude calls with MCP tools wait for async connectors to connect (CLAUDE_CODE_MCP_STARTUP_WAIT_MS)
and keep ToolSearch enabled so deferred MCP tools load without dumping every connected server's schemas upfront.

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


def reply(data):
    return subprocess.CompletedProcess([], 0, json.dumps({"structured_output": data, "result": ""}), "")


class McpStartupTests(unittest.TestCase):
    def run_json(self, tools, builtin="", strict_mcp=False, route_google=False):
        seen = {}

        def fake(cmd, prompt, timeout=None, cwd=None, env=None):
            seen["cmd"], seen["env"] = cmd, env
            return reply({"ok": True})

        with mock.patch.object(jobs, "run_cli", fake), \
                mock.patch.object(jobs.usage, "claude_stats", lambda *a: None), \
                mock.patch.object(jobs.usage, "record", lambda *a, **k: None):
            jobs.claude_json("test", {"type": "object"}, tools=tools, builtin=builtin,
                             strict_mcp=strict_mcp, route_google=route_google)
        return seen["cmd"], seen["env"]

    def test_mcp_calls_enable_tool_search_and_startup_wait(self):
        cmd, env = self.run_json(["mcp__claude_ai_Google_Calendar__list_events"])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "ToolSearch")
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--no-session-persistence")]
        self.assertEqual(allowed, ["ToolSearch", "mcp__claude_ai_Google_Calendar__list_events"])
        self.assertEqual(env["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"], jobs.MCP_STARTUP_WAIT_MS)

    def test_existing_builtins_preserved_alongside_tool_search(self):
        cmd, _ = self.run_json(["mcp__claude_ai_Gmail__get_thread", "Read(/x/**)"], builtin="Read")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,ToolSearch")

    def test_non_mcp_calls_leave_tools_and_env_alone(self):
        cmd, env = self.run_json(["WebSearch", "WebFetch"], builtin="WebSearch,WebFetch", strict_mcp=True)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "WebSearch,WebFetch")
        self.assertNotIn("ToolSearch", cmd)
        self.assertIsNone(env)

    def test_user_wait_override_is_respected(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_MCP_STARTUP_WAIT_MS": "45000"}):
            _, env = self.run_json(["mcp__claude_ai_Google_Drive__search_files"])
        self.assertEqual(env["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"], "45000")


class TranscriptToolSearchTests(unittest.TestCase):
    def test_ignores_tool_search_and_reads_drive_result(self):
        from meetings.google import workspace
        from meetings.sources import transcripts
        stream = "\n".join(json.dumps(x) for x in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu_ts", "name": "ToolSearch"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_ts",
                                                      "content": [{"type": "tool_reference", "tool_name": transcripts.READ}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu_rd", "name": transcripts.READ}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_rd",
                                                      "content": [{"type": "text", "text": json.dumps({"fileContent": "# Notes\nHello"})}]}]}},
        ])
        seen = {}

        def fake(cmd, prompt, timeout=None, cwd=None, env=None):
            seen["cmd"], seen["env"] = cmd, env
            return subprocess.CompletedProcess(cmd, 0, stream, "")

        with mock.patch.object(workspace, "direct", return_value=None), \
                mock.patch.object(jobs, "run_cli", fake), \
                mock.patch.object(jobs.usage, "record", lambda *a, **k: None):
            text = transcripts.doc_text("abcdefghijkl")
        self.assertEqual(text, "# Notes\nHello")
        self.assertEqual(seen["cmd"][seen["cmd"].index("--tools") + 1], "ToolSearch")
        self.assertEqual(seen["env"]["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"], jobs.MCP_STARTUP_WAIT_MS)

    def test_raises_if_only_tool_search_ran(self):
        from meetings.google import workspace
        from meetings.sources import transcripts
        stream = "\n".join(json.dumps(x) for x in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu_ts", "name": "ToolSearch"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_ts", "content": []}]}},
        ])
        fake = lambda cmd, prompt, timeout=None, cwd=None, env=None: subprocess.CompletedProcess(cmd, 0, stream, "")  # noqa: E731
        with mock.patch.object(workspace, "direct", return_value=None), \
                mock.patch.object(jobs, "run_cli", fake), \
                mock.patch.object(jobs.usage, "record", lambda *a, **k: None), \
                self.assertRaises(RuntimeError):
            transcripts.doc_text("abcdefghijkl")


if __name__ == "__main__":
    unittest.main()
