"""The work queue (taskq.py) and incremental project grouping: no AI, no network, temp files only.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import datetime as dt
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import projects  # noqa: E402
from meetings.core import taskq  # noqa: E402

T0 = dt.datetime(2026, 12, 14, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=4)))  # a Monday


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "queue.jsonl")
        self.q = lambda **kw: taskq.enqueue(path=self.path, at=T0, **kw)

    def tasks(self):
        return taskq.load(self.path)

    def test_dedupe_and_priority_upgrade(self):
        a = self.q(steps=[["enrich.py", "m1", "--force"]], priority=taskq.P2, jobkeys=["enrich:m1"])
        b = self.q(steps=[["enrich.py", "m1", "--force"]], priority=taskq.P0, jobkeys=["meeting:m1"])
        self.assertEqual(a, b)
        t = self.tasks()[a]
        self.assertEqual(t["priority"], taskq.P0)
        self.assertEqual(t["jobkeys"], ["enrich:m1", "meeting:m1"])
        self.assertEqual(len(self.tasks()), 1)

    def test_burst_of_rollups_is_one_debounced_run(self):
        ids = {self.q(steps=[["rollup.py"]], priority=taskq.P2) for _ in range(5)}
        self.assertEqual(len(ids), 1)
        t = self.tasks()[ids.pop()]
        self.assertEqual(taskq._parse(t["not_before"]), T0 + dt.timedelta(minutes=30))
        self.assertEqual(taskq.ready(self.tasks(), at=T0), [])  # not yet
        self.assertEqual(len(taskq.ready(self.tasks(), at=T0 + dt.timedelta(minutes=31))), 1)

    def test_min_gap_after_a_run(self):
        tid = self.q(steps=[["projects.py"]], priority=taskq.P2, not_before=T0)
        taskq.mark(tid, "start", self.path)
        taskq.mark(tid, "done", self.path)
        self.q(steps=[["projects.py"]], priority=taskq.P2, not_before=T0)
        tasks = self.tasks()
        for t in tasks.values():  # pretend it finished just now
            if t["state"] == "done":
                t["finished"] = taskq._iso(T0)
        self.assertEqual(taskq.ready(tasks, at=T0 + dt.timedelta(minutes=20)), [])
        self.assertEqual(len(taskq.ready(tasks, at=T0 + dt.timedelta(minutes=61))), 1)

    def test_order_and_concurrency(self):
        p3 = self.q(steps=[["research.py", "--missing"]], priority=taskq.P3, not_before=T0)
        p2 = self.q(steps=[["attachments.py", "--missing"]], priority=taskq.P2, not_before=T0)
        p1 = self.q(steps=[["enrich.py", "--missing"]], priority=taskq.P1)
        p0a = self.q(steps=[["mail_view.py", "a"]], priority=taskq.P0)
        p0b = self.q(steps=[["mail_view.py", "b"]], priority=taskq.P0)
        p0c = self.q(steps=[["mail_view.py", "c"]], priority=taskq.P0)
        order = [t["id"] for t in taskq.ready(self.tasks(), at=T0, idle_s=3600)]
        self.assertEqual(order[:3], [p0a, p0b, p0c])
        self.assertEqual(order[3:], [p1, p2, p3])
        picked = [t["id"] for t in taskq.pick(self.tasks(), [], at=T0, idle_s=3600)]
        self.assertEqual(picked, [p0a, p0b, p1])  # two P0 at once, one of everything else

    def test_budget_and_idle_gate_background(self):
        self.q(steps=[["research.py", "--missing"]], priority=taskq.P3, not_before=T0)
        self.q(steps=[["mail_view.py", "x"]], priority=taskq.P0)
        busy = taskq.ready(self.tasks(), at=T0, idle_s=30)
        self.assertEqual([script for t in busy for script in [taskq.script(t["steps"])]], ["mail_view.py"])
        spent = {"day_left": False, "background_left": False}
        out = taskq.ready(self.tasks(), at=T0, idle_s=3600, budget=spent)
        self.assertEqual([taskq.script(t["steps"]) for t in out], ["mail_view.py"])  # what you click always runs

    def test_offline_waits(self):
        self.q(steps=[["enrich.py", "--missing"]], priority=taskq.P1)
        self.q(steps=[["anarlog.py"]], priority=taskq.P1)
        out = taskq.ready(self.tasks(), at=T0, online=False)
        self.assertEqual([taskq.script(t["steps"]) for t in out], ["anarlog.py"])

    def test_defer_on_usage_limit_and_recover(self):
        tid = self.q(steps=[["projects.py", "--force"]], priority=taskq.P0)
        taskq.mark(tid, "start", self.path)
        taskq.mark(tid, "defer", self.path, not_before=taskq.reset_iso("try again at 1:30 PM", T0), detail="usage limit")
        t = self.tasks()[tid]
        self.assertEqual(t["state"], "pending")
        self.assertEqual(taskq._parse(t["not_before"]).hour, 13)
        taskq.mark(tid, "start", self.path)
        taskq.recover(self.path, at=T0)  # the server restarted mid-run
        self.assertEqual(self.tasks()[tid]["state"], "pending")

    def test_limit_reset_parsing(self):
        self.assertEqual(taskq.limit_reset("usage limit until 09:32", T0).strftime("%d %H:%M"), "15 09:32")  # tomorrow
        self.assertEqual(taskq.limit_reset("try again at 1:30 PM", T0).strftime("%H:%M"), "13:30")
        self.assertEqual(taskq.limit_reset("no time here", T0), T0 + dt.timedelta(hours=1))

    def test_weekly_and_daily_slots(self):
        sched = {"stack_links.py --max-age-days": (1, 3), "projects.py --full": (None, 3)}
        self.assertEqual(taskq.weekly_slot("stack_links.py --max-age-days", T0, sched).strftime("%a %H:%M"), "Tue 03:00")
        self.assertEqual(taskq.weekly_slot("projects.py --full", T0, sched).strftime("%d %H:%M"), "15 03:00")
        self.assertIsNone(taskq.weekly_slot("enrich.py", T0, sched))

    def test_periodic_is_kept_once(self):
        taskq.ensure_periodic(self.path, at=T0)
        taskq.ensure_periodic(self.path, at=T0)
        bg = [t for t in self.tasks().values() if t["priority"] == taskq.P3]
        self.assertEqual(len(bg), len(taskq.PERIODIC))
        self.assertTrue(all(t["not_before"] for t in bg))
        full = next(t for t in bg if t["steps"] == [["projects.py", "--full"]])
        self.assertEqual(taskq._parse(full["not_before"]).strftime("%d %H:%M"), "15 03:00")  # its slot, not the debounce

    def test_cancel_and_skip(self):
        a = self.q(steps=[["research.py", "x"]], priority=taskq.P3)
        taskq.mark(a, "skip", self.path, detail="by you")
        self.assertEqual(self.tasks()[a]["state"], "skipped")
        b = self.q(steps=[["research.py", "x"]], priority=taskq.P3)  # a new ask after a skip is a new task
        self.assertNotEqual(a, b)

    def test_budget_reads_usage(self):
        db = os.path.join(tempfile.mkdtemp(), "usage.sqlite")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE events (day TEXT, kind TEXT, provider TEXT, in_chars INTEGER, out_chars INTEGER, cost_usd REAL, caller TEXT)")
        day = taskq.now().strftime("%Y-%m-%d")
        con.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", [(day, "llm", "codex", 1_200_000, 0, None, "x"),
                                                                      (day, "llm", "claude", 0, 0, 1.0, "x")])
        con.commit()
        con.close()
        b = taskq.budget_today(db, {"daily_codex_chars": 1_500_000, "daily_claude_usd": 3, "background_share": 0.3})
        self.assertEqual(b["codex_chars"], 1_200_000)
        self.assertTrue(b["day_left"])
        self.assertFalse(b["background_left"])  # 80% used > 70%


class IncrementalProjectsTests(unittest.TestCase):
    PREV = {"projects": [{"name": "Same-day Delivery", "aliases": ["SF"], "category": "E-Commerce", "summary": "Delivery promise",
                          "meetings": ["m1"]}, {"name": "Loyalty", "category": "Product", "summary": "Rewards", "meetings": ["m2"]}],
            "unassigned": ["m3"]}

    def test_known_meetings(self):
        self.assertEqual(projects.known_meetings(self.PREV), {"m1", "m2", "m3"})

    def test_merge(self):
        idmap = {"N1": "m4", "N2": "m5", "N3": "m6"}
        out = {"assign": [{"id": "N1", "projects": ["sf", "Loyalty"]}, {"id": "N2", "projects": ["Nope"]}, {"id": "X9", "projects": ["Loyalty"]}],
               "new_projects": [{"name": "Segment events", "category": "Data & AI", "summary": "Push events", "meetings": ["N3"]},
                                {"name": "Loyalty", "category": "Product", "summary": "dup", "meetings": ["N2"]}]}
        ps, un = projects.merge_incremental(self.PREV, out, idmap, ["Data & AI", "Product", "Other"])
        by = {p["name"]: p for p in ps}
        self.assertEqual(by["Same-day Delivery"]["meetings"], ["m1", "m4"])
        self.assertEqual(by["Loyalty"]["meetings"], ["m2", "m4"])
        self.assertEqual(by["Segment events"]["meetings"], ["m6"])
        self.assertEqual(un, ["m3", "m5"])
        self.assertEqual(self.PREV["projects"][0]["meetings"], ["m1"])  # the previous file is not changed

    def test_prompt_only_has_new_meetings(self):
        m = {"id": "m9", "date": "2026-12-14", "start": "10:00", "title": "Segment sync", "people": ["A"], "tldr": {"headline": "x"}, "actions": []}
        prompt, idmap = projects.incremental_prompt(self.PREV, [m], ["Other"])
        self.assertEqual(idmap, {"N1": "m9"})
        self.assertIn("[N1]", prompt)
        self.assertNotIn("[M1]", prompt)
        self.assertIn("Same-day Delivery (E-Commerce)", prompt)


if __name__ == "__main__":
    unittest.main()
