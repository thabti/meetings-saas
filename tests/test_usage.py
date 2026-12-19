"""Usage analytics with isolated storage and fake providers."""
import datetime as dt
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.core import jobs
from meetings.core import usage


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "usage.sqlite")
        patch = mock.patch.object(usage, "DB", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def test_history_and_live(self):
        today = dt.date.today()
        for age in (10, 1):
            stamp = dt.datetime.combine(today - dt.timedelta(days=age), dt.time(12)).astimezone()
            with mock.patch.object(usage.dt, "datetime") as clock:
                clock.now.return_value = stamp
                usage.record("llm", "codex", "a.py", ms=10)
        usage.record("llm", "codex", "a.py", False, "limit", 30, error="x"*250)
        usage.record("gws", "gwscli", "gmail.list", False, "auth")
        usage.record("mcp", "meetings", "get_context")
        usage.rollup()
        with closing(sqlite3.connect(self.path)) as db:
            count = db.execute("SELECT count(*) FROM daily").fetchone()[0]
            self.assertEqual(count, 5)
            before = usage.report(7)
            usage.rollup()
            self.assertGreater(db.execute("SELECT count(*) FROM daily").fetchone()[0], count)
            self.assertEqual(before, usage.report(7))
        usage.record("llm", "claude", "b.py", ms=20, tool_calls=3, cost_usd=.01)
        data = usage.report(7)
        t = data["totals"]
        self.assertEqual(t["previous_calls"], 1)
        self.assertEqual(usage.report(1)["totals"]["previous_calls"], 1)
        self.assertEqual(usage.report(30)["totals"]["previous_calls"], 0)
        self.assertEqual((t["today"], t["calls"], t["calls_7d"], t["calls_30d"]), (2, 3, 3, 4))
        self.assertEqual((t["success_rate"], t["limits"], t["avg_ms"], t["p95_ms"]), (66.7, 1, 20, 30))
        self.assertEqual(t["cost_usd"], .01)
        self.assertEqual(len(data["by_day"]), 7)
        self.assertEqual([d["llm"]["codex"] for d in data["by_day"]], [0]*5 + [1, 1])
        self.assertEqual(data["by_day"][-1]["errors"], 2)
        codex = next(p for p in data["by_provider"] if p["provider"] == "codex")
        self.assertEqual((codex["calls"], codex["ok_pct"], codex["limits"]), (2, 50, 1))
        self.assertEqual(data["tools"]["claude"], 3)
        self.assertEqual(data["tools"]["mcp"], [{"name": "get_context", "calls": 1}])
        self.assertEqual(data["gws"][0]["top_actions"][0]["name"], "list")
        self.assertEqual(len(data["recent_errors"][-1]["error"]), 200)

    def test_failed_writes(self):
        with mock.patch.object(usage, "DB", os.path.join(os.devnull, "usage.sqlite")):
            usage.record("llm", "codex")
        usage.rollup()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            usage.record("llm", "codex")
            self.assertEqual(usage.report()["totals"]["calls"], 0)
        usage.record("llm", "claude")
        self.assertEqual(usage.report()["totals"]["calls"], 1)

    def test_failed_claude_and_mcp(self):
        from meetings.web import mcp_server
        result = mock.Mock(returncode=1, stdout='{"result":"usage limit","total_cost_usd":0.05}')
        with mock.patch.object(jobs, "run_cli", return_value=result), self.assertRaises(RuntimeError):
            jobs.claude_json("prompt", {}, strict_mcp=True)
        mcp_server.handle({"method": "tools/call", "params": {"name": "unknown_tool"}})
        data = usage.report()
        self.assertEqual(data["totals"]["limits"], 1)
        self.assertEqual(data["totals"]["cost_usd"], .05)
        self.assertEqual(data["totals"]["mcp"], 1)
        self.assertEqual([r["status"] for r in data["recent_errors"]], ["error", "limit"])

    def test_claude_once(self):
        result = mock.Mock(returncode=0, stdout='{"structured_output":{},"total_cost_usd":0.25,"num_turns":3}')
        with mock.patch.object(jobs, "run_cli", return_value=result):
            jobs.claude_json("prompt", {}, model="haiku", strict_mcp=True)
        data = usage.report()
        self.assertEqual(data["totals"]["calls"], 1)
        self.assertEqual(data["tools"]["claude"], 2)
        self.assertEqual(data["totals"]["cost_usd"], .25)
