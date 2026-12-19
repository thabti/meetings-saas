"""Demo data (demo.py): notes parse, ids, idempotent load, the files the dashboard reads. No AI, no network.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
Temp folders are created with mkdtemp and left in place (nothing is deleted).
"""
import datetime as dt
import glob
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.sources import demo  # noqa: E402
from meetings.core import digest  # noqa: E402


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="meetings-demo-test-")
        self.today = dt.date(2026, 12, 14)   # a Monday
        self.created = demo.load(self.root, self.today, out=lambda *_: None)

    def notes(self):
        out = []
        for p in sorted(glob.glob(os.path.join(self.root, "Inbox", "Demo", "*.md"))):
            with open(p, encoding="utf-8") as f:
                meta, body = digest.front_matter(f.read())
            out.append((meta, digest.split_sections(body)))
        return out

    def test_notes_parse_with_the_right_keys(self):
        notes = self.notes()
        self.assertTrue(12 <= len(notes) <= 16)
        for meta, secs in notes:
            for k in ("title", "date", "start", "end", "participants", "anarlog_id"):
                self.assertIn(k, meta)
            self.assertIs(meta["demo"], True)
            self.assertTrue(meta["anarlog_id"].startswith("demo-"))
            self.assertIsInstance(meta["participants"], list)
            dt.date.fromisoformat(meta["date"])
            self.assertTrue(secs["summary"])
            self.assertTrue(dt.date.fromisoformat(meta["date"]) <= self.today)   # today's standup is the newest
            self.assertLess(dt.date.fromisoformat(meta["date"]).weekday(), 5)
        self.assertEqual(len({m["anarlog_id"] for m, _ in notes}), len(notes))
        done = [a for _, s in notes for a in s["actions"] if a["done"]]
        self.assertTrue(done and all(a["owner"] for _, s in notes for a in s["actions"]))

    def test_second_load_creates_nothing(self):
        self.assertTrue(self.created)
        self.assertEqual(demo.load(self.root, self.today, out=lambda *_: None), [])
        self.assertEqual(demo.load(self.root, self.today + dt.timedelta(days=3), out=lambda *_: None), [])
        s = demo.status(self.root)
        self.assertEqual((s["notes"], s["digests"]), (s["notes_expected"], s["digests_expected"]))

    def test_digest_files_use_the_dashboard_shapes(self):
        ids = {m["anarlog_id"] for m, _ in self.notes()}
        for p in glob.glob(os.path.join(self.root, "Digests", "actions", "*.json")):
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            self.assertIn(d["meeting_id"], ids)
            self.assertEqual(set(d["tldr"]), {"headline", "points", "decisions"})
            self.assertTrue(os.path.basename(p).startswith(d["meeting_id"] + "__"))
        with open(os.path.join(self.root, "Digests", "projects", "0000-demo-projects.json"), encoding="utf-8") as f:
            P = json.load(f)
        self.assertEqual(len(P["projects"]), 3)
        for p in P["projects"]:
            self.assertTrue(set(p["meetings"]) <= ids and p["meetings"])
        rolls = sorted(glob.glob(os.path.join(self.root, "Digests", "data", "*.json")))
        with open(rolls[-1], encoding="utf-8") as f:
            r = json.load(f)
        self.assertTrue(r["weekly"]["headline"] and r["daily"]["headline"])
        keys = {f"{m['anarlog_id']}::{a['task']}" for m, s in self.notes() for a in s["actions"]}
        for g in r["action_groups"]:
            self.assertTrue(set(g["keys"]) <= keys)
        with open(os.path.join(self.root, "Digests", "decisions", "0000-demo-decisions.json"), encoding="utf-8") as f:
            D = json.load(f)
        for d in D["decisions"] + D["dependencies"]:
            self.assertTrue(d["sources"] and all(s["id"] in ids for s in d["sources"]))
            self.assertTrue(set(d["actions"]) <= keys)

    def test_related_meetings_share_title_people_and_project(self):
        from meetings.store import meeting_links
        notes = [{"id": m["anarlog_id"], "title": m["title"], "date": m["date"], "people": m["participants"]}
                 for m, _ in self.notes()]
        with open(os.path.join(self.root, "Digests", "projects", "0000-demo-projects.json"), encoding="utf-8") as f:
            projects = json.load(f)["projects"]
        sug = meeting_links.suggest("note:demo-data-go-no-go", notes, [], projects)
        self.assertEqual(sug[0]["id"], "demo-data-cutover-plan")

    def test_filters(self):
        self.assertTrue(demo.is_demo_note({"demo": True}))
        self.assertTrue(demo.is_demo_note({"anarlog_id": "demo-x"}))
        self.assertFalse(demo.is_demo_note({"anarlog_id": "abc"}))
        folder = os.path.join(self.root, "Digests", "projects")
        self.assertIsNone(demo.newest_json(folder, skip_demo=True))
        self.assertEqual(len(demo.newest_json(folder, skip_demo=False)["projects"]), 3)

    def test_hide_demo_config_is_read_fresh(self):
        from unittest import mock
        cfg = os.path.join(self.root, "config.json")
        with mock.patch.object(demo.paths, "CONFIG", cfg):
            self.assertFalse(demo.hidden())
            with open(cfg, "x", encoding="utf-8") as f:
                json.dump({"hide_demo": True}, f)
            self.assertTrue(demo.hidden())
            self.assertIsNone(demo.newest_json(os.path.join(self.root, "Digests", "projects")))


if __name__ == "__main__":
    unittest.main()
