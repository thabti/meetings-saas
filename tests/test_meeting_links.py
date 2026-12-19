"""Connected meetings (meeting_links.py): the append-only log, the graph and the suggestions. No AI, no network.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import meeting_links  # noqa: E402

NOTES = [
    {"id": "a", "aliases": ["a-old"], "title": "Segment Snowflake events", "date": "2026-12-10", "people": ["Ana", "Bo", "Cy"],
     "jira": {"issues": [{"key": "CRM-1"}]}},
    {"id": "b", "title": "Segment Snowflake follow-up", "date": "2026-12-12", "people": ["Ana", "Bo"]},
    {"id": "c", "title": "Lunch", "date": "2026-12-12", "people": ["Zed"]},
    {"id": "d", "title": "Weekly CRM", "date": "2026-11-01", "people": ["Dee"], "jira": {"issues": [{"key": "CRM-1"}]}},
]
EVENTS = [{"id": "e1", "title": "Segment Snowflake go-live", "date": "2026-12-16", "people": ["Ana", "Bo"]}]
PROJECTS = [{"name": "Segment", "meetings": ["a", "d"]}]


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = [mock.patch.object(meeting_links, "STATE", self.tmp.name),
                  mock.patch.object(meeting_links, "LOG", os.path.join(self.tmp.name, "meeting_links.jsonl"))]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def test_link_unlink_newest_wins_and_is_symmetric(self):
        meeting_links.write("note:b", "note:a-old", True)
        g = meeting_links.graph(NOTES, EVENTS)
        self.assertEqual(g["note:a"], ["note:b"])   # an old id resolves to the meeting
        self.assertEqual(g["note:b"], ["note:a"])
        meeting_links.write("note:a-old", "note:b", False)
        self.assertEqual(meeting_links.graph(NOTES, EVENTS), {})

    def test_events_and_gone_items(self):
        meeting_links.write("note:a", "event:e1", True)
        meeting_links.write("note:a", "note:gone", True)
        self.assertEqual(meeting_links.graph(NOTES, EVENTS), {"note:a": ["event:e1"], "event:e1": ["note:a"]})

    def test_bad_keys_are_refused(self):
        for a, b in (("note:a", "note:a"), ("x:a", "note:b"), ("", "note:b")):
            with self.assertRaises(ValueError):
                meeting_links.write(a, b, True)

    def test_suggestions_rank_and_explain(self):
        s = meeting_links.suggest("note:a", NOTES, EVENTS, PROJECTS)
        keys = [x["key"] for x in s]
        self.assertIn("note:b", keys)
        self.assertIn("event:e1", keys)
        self.assertIn("note:d", keys)                    # same project + same Jira issue
        self.assertNotIn("note:c", keys)
        self.assertNotIn("note:a", keys)
        d = next(x for x in s if x["key"] == "note:d")
        self.assertTrue(any("Jira" in w for w in d["why"]) and any("project" in w for w in d["why"]))

    def test_suggestions_skip_already_connected(self):
        self.assertNotIn("note:b", [x["key"] for x in meeting_links.suggest("note:a", NOTES, EVENTS, PROJECTS, ["note:b"])])


if __name__ == "__main__":
    unittest.main()
