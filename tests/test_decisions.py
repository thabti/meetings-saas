"""Decision / priority statuses (Home): an append-only log, last entry wins, "open" restores, snooze keeps its date."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import datetime as dt  # noqa: E402

from meetings.ai import decisions  # noqa: E402
from meetings.web import server  # noqa: E402


class Decisions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, "state", "decisions.jsonl")
        p = mock.patch.object(server, "DECISION_LOG", self.log)
        p.start(); self.addCleanup(p.stop)

    def test_last_wins_open_restores_and_snooze_date(self):
        server.set_decision("dec:a", "dismissed", text="Approve opt-in")
        server.set_decision("dec:b", "snoozed", until="2026-12-13", text="Chase RCA")
        server.set_decision("dec:c", "snoozed", until="not a date")
        st = server.decision_state()
        self.assertEqual(st["dec:a"]["status"], "dismissed")
        self.assertEqual(st["dec:a"]["text"], "Approve opt-in")
        self.assertEqual(st["dec:b"]["until"], "2026-12-13")
        self.assertEqual(st["dec:c"]["until"], "")
        server.set_decision("dec:a", "open")
        self.assertNotIn("dec:a", server.decision_state())
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 4)                # nothing rewritten

    def test_bad_lines_and_statuses_are_ignored(self):
        os.makedirs(os.path.dirname(self.log))
        with open(self.log, "w", encoding="utf-8") as f:
            f.write('not json\n{"id": "dec:x", "status": "exploded"}\n{"id": 5, "status": "decided"}\n')
        self.assertEqual(server.decision_state(), {})

    def test_recorded_decision_keeps_owner_rationale_project_sources(self):
        server.set_decision("dec:ai:1", "decided", owner="Alex Morgan", decision="Go with a named team",
                            rationale="Visibility", project="Storefront", sources=["Prep brief · Acme", "x" * 500],
                            title="Choose the delivery model", until="bad")
        st = server.decision_state()["dec:ai:1"]
        self.assertEqual((st["owner"], st["decision"], st["rationale"], st["project"]),
                         ("Alex Morgan", "Go with a named team", "Visibility", "Storefront"))
        self.assertEqual(st["sources"][0], "Prep brief · Acme")
        self.assertEqual(len(st["sources"][1]), 200)
        self.assertTrue(st["ts"])
        self.assertEqual(st["until"], "")


class FindDecisions(unittest.TestCase):
    DATA = {
        "projects": {"projects": [{"name": "Acme renewal", "status": "at_risk", "lead": "Jonathon", "summary": "Renewal",
                                   "open_questions": ["Two-year term?"]}]},
        "events": [{"id": "ev1", "title": "Acme contract review", "date": "2026-12-13", "start": "15:30", "people": ["Ravi"],
                    "brief": {"project": "Acme renewal", "decisions_needed": ["Agree the contract term"]}},
                   {"id": "ev-old", "title": "Old", "date": "2026-11-01", "brief": {"decisions_needed": ["x"]}}],
        "meetings": [{"id": "m1", "title": "Acme sync", "date": "2026-12-09", "start": "10:00", "people": ["Ravi"],
                      "actions": [{"task": "Send the quote: by Friday", "owner": "Ravi"}],
                      "tldr": {"headline": "Quote is up 22%", "decisions": ["Keep AMS separate"]},
                      "context": {"open_asks": [{"ask": "Approve budget", "who": "Nadia"}]}}],
        "weekly": {"needs_me": ["Take the Acme proposal to the chief"]},
    }

    def test_inputs_codes_and_window(self):
        text, codes, prev = decisions.build_inputs(self.DATA, {"decisions": [{"id": "dec:ai:abc", "title": "Pick term", "question": "Which?"}]},
                                                   {"dec:ai:abc": {"status": "decided"}}, dt.date(2026, 12, 12))
        self.assertEqual(codes["E1"]["id"], "ev1")                       # the old event is outside the window
        self.assertNotIn("E2", codes)
        self.assertEqual(codes["M1"], {"type": "meeting", "id": "m1", "label": "Acme sync", "date": "2026-12-09", "time": "10:00"})
        self.assertIn("waiting in email: Approve budget (Nadia)", text["meetings"])
        self.assertIn("[D1] (decided) Pick term", text["previous"])
        self.assertEqual(prev, {"D1": "dec:ai:abc"})

    def test_clean_checks_sources_and_keeps_ids(self):
        _, codes, prev = decisions.build_inputs(self.DATA, {"decisions": [{"id": "dec:ai:abc", "title": "t"}]}, {}, dt.date(2026, 12, 12))
        base = {"project": "acme RENEWAL", "kind": "budget", "question": "Which term?", "stakeholder": "Ravi", "summary": "S.",
                "background": [], "options": [{"option": "1 year", "tradeoffs": "flexible"}, {"bad": 1}], "delay_impact": "",
                "recommendation": "Ask Finance.", "deadline": "31 Dec", "urgency": "urgent", "meeting": "E1", "same_as": ""}
        out = decisions.clean({"decisions": [
            {**base, "title": "Agree the contract term", "sources": ["E1", "M1", "Z9"], "same_as": "D1"},
            {**base, "title": "Invented", "sources": ["Z1"]},                                      # no valid source: dropped
            {**base, "title": "New one", "sources": ["P1"], "meeting": "P1"},
        ]}, codes, prev, ["Acme renewal"])
        self.assertEqual([d["title"] for d in out], ["Agree the contract term", "New one"])
        a, b = out
        self.assertEqual(a["id"], "dec:ai:abc")                          # same decision as last run: same id
        self.assertEqual([s["id"] for s in a["sources"]], ["ev1", "m1"])
        self.assertEqual((a["project"], a["deadline"], a["urgency"]), ("Acme renewal", "", "medium"))
        self.assertEqual(len(a["options"]), 1)
        self.assertEqual(a["meeting"]["id"], "ev1")
        self.assertTrue(b["id"].startswith("dec:ai:") and b["meeting"] is None)   # a project is not a meeting

    def test_ticked_actions_are_not_sent_as_open_and_weekly_lines_get_codes(self):
        data = {**self.DATA, "meetings": [{**self.DATA["meetings"][0], "actions": [
            {"key": "k1", "task": "Send the quote: by Friday", "owner": "Ravi", "done": False},
            {"key": "k2", "task": "Book the room", "owner": "Ravi", "done": False}]}],
            "weekly": {"needs_me": ["Take the Acme proposal to the chief", "Approve VPN"], "risks": ["Slip"]}}
        text, codes, _ = decisions.build_inputs(data, None, {}, dt.date(2026, 12, 12), {"k2": True})
        self.assertIn("[A1] Send the quote (Ravi)", text["meetings"])
        self.assertNotIn("Book the room", text["meetings"])               # ticked in the dashboard
        self.assertEqual(codes["A1"]["id"], "k1")
        self.assertEqual((codes["W1"]["id"], codes["W2"]["id"], codes["W0"]["id"]), ("needs_me:0", "needs_me:1", "risks"))

    def test_actions_and_dependencies_link_to_ids(self):
        data = {**self.DATA, "meetings": [{**self.DATA["meetings"][0], "actions": [{"key": "k1", "task": "Confirm the term", "owner": "Alex"}]}]}
        _, codes, prev = decisions.build_inputs(data, {"decisions": [], "dependencies": [{"id": "dep:ai:old", "title": "x", "blocked": "y"}]},
                                                {}, dt.date(2026, 12, 12))
        base = {"project": "", "kind": "budget", "question": "?", "stakeholder": "Priya R Nair", "summary": "", "background": [], "options": [],
                "delay_impact": "", "recommendation": "", "deadline": "", "urgency": "high", "meeting": "", "same_as": ""}
        canon = lambda n: {"Priya R Nair": "Priya Nair"}.get(n, n)  # noqa: E731
        decs = decisions.clean({"decisions": [{**base, "title": f"Decision {i}", "sources": ["M1", "W1", "A1"], "actions": ["A1", "A9"]}
                                              for i in range(6)]}, codes, prev, ["Acme renewal"], canon)
        self.assertEqual(decs[0]["actions"], ["k1"])                     # A-codes become action keys, not sources
        self.assertEqual([s["type"] for s in decs[0]["sources"]], ["meeting", "weekly"])
        self.assertEqual(decs[0]["stakeholder"], "Priya Nair")
        self.assertEqual([d["urgency"] for d in decs], ["high"] * 4 + ["medium"] * 2)   # at most 4 high
        deps = decisions.clean_deps({"dependencies": [
            {"title": "Infra approval for GKE", "project": "acme renewal", "blocked": "Go-live (M1)", "waiting_on": "Finance",
             "owner": "Priya R Nair", "decision": "decision 0", "due": "2026-12-20", "blocks_delivery": True,
             "sources": ["M1"], "actions": [], "same_as": "B1"},
            {"title": "No source", "project": "", "blocked": "", "waiting_on": "", "owner": "", "decision": "", "due": "soon",
             "blocks_delivery": False, "sources": ["Z1"], "actions": [], "same_as": ""}]}, codes, prev, ["Acme renewal"], decs, canon)
        self.assertEqual(len(deps), 1)
        d = deps[0]
        self.assertEqual((d["id"], d["project"], d["owner"], d["decision"], d["due"], d["blocked"]),
                         ("dep:ai:old", "Acme renewal", "Priya Nair", decs[0]["id"], "2026-12-20", "Go-live"))

    def test_status_is_shared_and_a_decision_unblocks_its_dependency(self):
        saved = {"decisions": [{"id": "dec:ai:1", "title": "Approve infra", "meeting": {"type": "event", "id": "ev1"}, "sources": []}],
                 "dependencies": [{"id": "dep:ai:1", "title": "GKE approval", "decision": "dec:ai:1", "blocked": "Go-live",
                                   "sources": [{"type": "event", "id": "ev1"}]},
                                  {"id": "dep:ai:2", "title": "Other", "decision": "", "sources": [{"type": "event", "id": "ev2"}]}]}
        got = decisions.for_event(saved, {}, "ev1")
        self.assertEqual([(x["kind"], x["status"]) for x in got], [("decision", "open"), ("dependency", "open")])
        state = {"dec:ai:1": {"status": "decided"}}
        got = decisions.for_event(saved, state, "ev1")
        self.assertEqual([(x["kind"], x["status"]) for x in got], [("decision", "decided"), ("dependency", "unblocked")])
        self.assertEqual(decisions.for_event(saved, {**state, "dep:ai:1": {"status": "resolved"}}, "ev1")[1:], [])

    def test_source_codes_leave_the_text(self):
        codes = {"M2": {"label": "Acme sync"}, "E1": {"label": "Contract review"}}
        self.assertEqual(decisions.strip_codes("Dec 9 (M2, E1): quote up. E1 prep: named team. M365 and (M9) stay.", codes),
                         "Dec 9: quote up. \u201cContract review\u201d prep: named team. M365 and (M9) stay.")


if __name__ == "__main__":
    unittest.main()
