"""Jira & Confluence job: skips quietly when unconfigured and clears stale config failures instead of spamming Needs attention.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import contextlib
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import jira  # noqa: E402
from meetings.core import config, failures, jobs  # noqa: E402
from meetings.web import server  # noqa: E402


class JiraUnconfiguredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="meetings-jira-")
        self.log = os.path.join(self.tmp, "failures.jsonl")
        for patch in (
            mock.patch.object(failures, "LOG", self.log),
            mock.patch.dict(failures._CACHE, {"sig": None, "state": {}}),
            mock.patch.object(failures, "online", return_value=True),
            mock.patch.object(jobs, "job_lock", lambda *a, **k: contextlib.nullcontext(True)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_automatic_run_skips_quietly_and_clears_stale_config_failures(self):
        failures.record("jira", "m1", 'no "atlassian": {"cloud_id": ...} in config.json', "Checkout sync")
        failures.record("jira", "m2", 'no "atlassian": {"cloud_id": ...} in config.json', "Digital Services")
        failures.record("research", "m1", "other failure", "Checkout sync")
        notes = {"m1": {"id": "m1", "date": dt.date.today(), "meta": {"title": "Checkout sync"}, "actions": [],
                        "summary": "s", "notes": "n"}}
        with mock.patch.dict(config.CFG, {}, clear=True), \
                mock.patch.object(server, "all_notes", return_value=notes), \
                mock.patch.object(sys, "argv", ["jira.py", "--missing"]):
            jira.main()
        attn = failures.attention()
        self.assertEqual([(a["job"], a["key"]) for a in attn], [("research", "m1")])

    def test_explicit_run_reports_missing_config(self):
        notes = {"m1": {"id": "m1", "date": dt.date.today(), "meta": {"title": "Checkout sync"}, "actions": [],
                        "summary": "s", "notes": "n"}}
        with mock.patch.dict(config.CFG, {}, clear=True), \
                mock.patch.object(server, "all_notes", return_value=notes), \
                mock.patch.object(sys, "argv", ["jira.py", "m1"]):
            with self.assertRaises(SystemExit) as ex:
                jira.main()
        self.assertIn("cloud_id", str(ex.exception))
        self.assertEqual(failures.attention(), [])


if __name__ == "__main__":
    unittest.main()
