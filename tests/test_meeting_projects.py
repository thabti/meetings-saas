"""Meeting membership replay and API validation with isolated state."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.store import meeting_projects as mp  # noqa: E402
from meetings.web import server  # noqa: E402


class MeetingProjects(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.log = os.path.join(self.state, "meeting_projects-test.jsonl")
        self.enterContext(patch.multiple(mp, STATE=self.state, LOG=self.log))
        self.notes = [
            {"id": "m1", "aliases": ["recording"], "title": "NW / Acme Daily - Dec 13"},
            {"id": "m2", "title": "NW / Acme Daily"},
            {"id": "m3", "title": "Planning"},
        ]
        self.events = [
            {"id": "e1", "title": "NW/Acme Daily (14 Dec 2026)"},
            {"id": "e2", "title": "NW/Acme Daily", "session_id": "recording"},
            {"id": "e3", "title": "Interview"},
        ]
        self.series = mp.series_key(self.notes[0]["title"])

    def projects(self):
        return [
            {"name": "Store", "meetings": ["recording", "m2", "m3"]},
            {"name": "Checkout", "ai_name": "Payments", "aliases": ["Pay"], "meetings": ["m2"]},
            {"name": "Delivery", "user_name": "Ship", "meetings": []},
        ]

    def test_series_key(self):
        for title in ("NW / Acme Daily - Dec 13", "NW / Acme Daily", " NW/ACME_Daily ",
                      "NW / Acme Daily — 2026-12-13T09:30", "NW / Acme Daily (13 December 2026, 9:30 AM)",
                      "09:30–10:00 NW / Acme Daily", "NW / Acme Daily · 12/13/2026",
                      "NW / Acme Daily - Dec 13 at 9 AM"):
            with self.subTest(title=title):
                self.assertEqual(mp.series_key(title), "nw acme daily")
        self.assertEqual(mp.series_key("R&D 1-2-1"), "r d 1 2 1")
        self.assertEqual(mp.series_title("Daily (Ops) - Dec 13"), "Daily (Ops)")
        self.assertNotEqual(mp.series_key("NW / Acme Weekly"), self.series)

    def test_replay_newest_across_instances_and_bad_lines(self):
        older = dict(scope="series", key=self.series, projects=["Store"], ts="2020-12-13T12:00:00+04:00")
        newer = dict(older, projects=["Checkout"], ts="2020-12-13T09:00:00+00:00")
        with open(os.path.join(self.state, "meeting_projects.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(newer) + "\n")
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps(older) + "\n{partial\n")
            f.write(json.dumps(dict(newer, op="clear", ts="2020-12-13T09:00:01+00:00")) + "\n")
            f.write(json.dumps(older) + "\n")
        self.assertIsNone(mp.load()["series", self.series][1])
        mp.write("series", self.series, ["Delivery"], by="test")
        self.assertEqual(mp.load()["series", self.series][1], ["Delivery"])
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual(json.loads(f.readlines()[-1])["by"], "test")

    def test_apply_series_moves_aliases_and_matches_project_names(self):
        mp.write("series", self.series, ["pAyMeNtS", "PAY", "ship", "Unknown"])
        projects = self.projects()
        out = mp.apply(projects, self.notes, self.events)
        self.assertEqual([p["meetings"] for p in projects], [["m3"], ["m1", "m2"], ["m1", "m2"]])
        self.assertEqual([p["manual_meetings"] for p in projects], [[], ["m1", "m2"], ["m1", "m2"]])
        self.assertEqual(out, {"e1": ["Checkout", "Delivery"], "e2": ["Checkout", "Delivery"]})

    def test_meeting_beats_series_and_clear_falls_back(self):
        mp.write("meeting", "recording", [])
        mp.write("series", self.series, ["Checkout"])
        projects = self.projects()
        out = mp.apply(projects, self.notes, self.events)
        self.assertEqual(projects[1]["meetings"], ["m2"])
        self.assertEqual(out, {"e1": ["Checkout"], "e2": []})
        mp.write("meeting", "m1", None)
        projects = self.projects()
        mp.apply(projects, self.notes, self.events)
        self.assertEqual(projects[1]["meetings"], ["m1", "m2"])
        mp.write("series", self.series, None)
        projects = self.projects()
        self.assertEqual(mp.apply(projects, self.notes, self.events), {})
        self.assertEqual(projects[0]["meetings"], ["recording", "m2", "m3"])

    def test_api_validates_and_saves_event_occurrence(self):
        def projects(notes, events):
            rows = self.projects()
            return {"projects": rows, "event_projects": mp.apply(rows, notes, events)}

        with patch.object(server, "api_data", return_value={"meetings": self.notes, "events": self.events}), \
                patch.object(server, "projects", side_effect=projects):
            body = dict(event_id="e1", title="Client-supplied title", scope="meeting", projects=["Checkout", "PAY"])
            for bad in (dict(body, projects=["Unknown"]), dict(body, meeting_id="m1"), dict(body, event_id="missing")):
                with self.assertRaises(ValueError):
                    server.set_meeting_projects(bad)
            self.assertFalse(os.path.exists(self.log))
            response = server.set_meeting_projects(body)
            self.assertEqual(response["event_projects"], {"e1": ["Checkout"]})
            self.assertEqual(mp.load()["meeting", "event:e1"][1], ["Payments"])
            response = server.set_meeting_projects(dict(body, clear=True))
            self.assertEqual(response["event_projects"], {})
            response = server.set_meeting_projects(dict(body, scope="series", projects=[]))
            self.assertEqual(response["event_projects"], {"e1": [], "e2": []})

    def test_route_uses_dashboard_write_guards(self):
        request = object.__new__(server.H)
        request.path = "/api/meeting-projects"
        for headers, expected in [
            ({"Host": "unexpected.example", "X-Meetings": "1"}, 403),
            ({"Host": "meeting.localhost"}, 403),
            ({"Host": "meeting.localhost", "X-Meetings": "1"}, 200),
        ]:
            with self.subTest(headers=headers):
                request.headers = headers
                request.rfile = io.BytesIO(b"{}")
                with patch.object(request, "send") as send, patch.object(server, "set_meeting_projects",
                        return_value={"ok": True, "projects": [], "event_projects": {}}) as save:
                    request.do_POST()
                self.assertEqual(send.call_args.args[0], expected)
                self.assertEqual(save.call_count, int(expected == 200))
