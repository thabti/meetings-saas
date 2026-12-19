"""Google Calendar events for the dashboard (sources/google_calendar.py + server.google_calendar_events). No network,
no AI.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import jobs  # noqa: E402
from meetings.sources import google_calendar as gc  # noqa: E402
from meetings.web import server  # noqa: E402

TODAY = dt.date.today()
API_EVENT = {  # what the Workspace CLI returns (Calendar API shape)
    "id": "abc123", "summary": "Launch review", "status": "confirmed",
    "start": {"dateTime": f"{TODAY}T10:00:00+03:00"}, "end": {"dateTime": f"{TODAY}T11:00:00+03:00"},
    "conferenceData": {"entryPoints": [{"entryPointType": "video", "uri": "https://meet.google.com/abc-defg-hij"}]},
    "attendees": [{"email": "me@example.com", "self": True, "responseStatus": "accepted"},
                  {"email": "avery@example.com", "displayName": "Avery Example"},
                  {"email": "room-1@resource.calendar.google.com", "resource": True}]}


class NormalizeTests(unittest.TestCase):
    def test_api_shape(self):
        [e] = gc.normalize([API_EVENT])
        self.assertEqual((e["id"], e["title"], e["all_day"]), ("abc123", "Launch review", False))
        self.assertEqual(e["link"], "https://meet.google.com/abc-defg-hij")
        self.assertEqual([a["email"] for a in e["attendees"]], ["me@example.com", "avery@example.com"])   # no rooms

    def test_connector_shape_and_filters(self):
        got = gc.normalize([
            {"id": "x1", "title": "Day off", "start": f"{TODAY}", "end": f"{TODAY}", "all_day": True},
            {"id": "x2", "title": "Cancelled", "start": f"{TODAY}T09:00:00Z", "end": "", "all_day": False, "status": "cancelled"},
            {"id": "x3", "title": "Declined", "start": f"{TODAY}T09:00:00Z", "end": "", "all_day": False,
             "attendees": [{"email": "me@example.com", "self": True, "response": "declined"}]},
            {"id": "x4", "title": "Bad link", "start": f"{TODAY}T09:00:00Z", "end": "", "all_day": False,
             "link": "javascript:alert(1)"},
            {"id": "x4", "title": "Duplicate", "start": f"{TODAY}T09:00:00Z", "end": "", "all_day": False}])
        self.assertEqual([e["id"] for e in got], ["x1", "x4"])
        self.assertEqual(got[1]["link"], "")   # only https links reach the page


class DashboardTests(unittest.TestCase):
    def test_events_in_the_dashboard_shape_and_deduplicated(self):
        stored = {"fetched_at": "x", "events": gc.normalize([API_EVENT, {
            "id": "y", "title": "Weekly sync", "start": f"{TODAY}T14:00:00+00:00", "end": f"{TODAY}T14:30:00+00:00",
            "all_day": False}])}
        with mock.patch.object(jobs, "newest_json", return_value=stored):
            g = server.google_calendar_events(1, 1)
            self.assertEqual({e["title"] for e in g}, {"Launch review", "Weekly sync"})
            launch = next(e for e in g if e["title"] == "Launch review")
            self.assertTrue(launch["id"].startswith("g-"))
            self.assertEqual((launch["duration"], launch["people"], launch["emails"]), (60, ["Avery Example"], ["avery@example.com"]))
            anarlog = [{**launch, "id": "anarlog-1", "calendar": "Work"}]   # the same meeting, already in Anarlog
            with mock.patch.object(server, "_anarlog_events", return_value=(anarlog, {"connected": 1, "enabled": 1})):
                events, info = server.calendar_events(1, 1)
        self.assertEqual([e["id"] for e in events if e["title"] == "Launch review"], ["anarlog-1"])
        self.assertEqual(info["google"], 2)

    def test_fresh_depends_on_the_route(self):
        recent = {"fetched_at": (dt.datetime.now().astimezone() - dt.timedelta(minutes=40)).isoformat()}
        with mock.patch.object(jobs, "newest_json", return_value=recent):
            self.assertTrue(gc.fresh("claude"))     # hourly through Claude
            self.assertFalse(gc.fresh("gwscli"))    # every 30 minutes with the Workspace CLI
        with mock.patch.object(jobs, "newest_json", return_value=None):
            self.assertFalse(gc.fresh("claude"))


class ConnectorProblemTests(unittest.TestCase):
    def check(self, status, service="calendar"):
        from meetings.google import workspace
        cache = tempfile.mkdtemp(prefix="meetings-conn-")
        with mock.patch.object(workspace, "CACHE", cache), mock.patch.object(workspace, "connectors_status", return_value=status):
            return workspace.connector_problem(service)

    def test_connected_missing_and_needs_sign_in(self):
        ok = {"installed": True, "services": {"calendar": {"ok": True, "state": "Connected"}}}
        self.assertEqual(self.check(ok), "")
        self.assertIn("connect it at claude.ai", self.check({"installed": True, "services": {}}))
        self.assertIn("Needs authentication", self.check(
            {"installed": True, "services": {"calendar": {"ok": False, "state": "Needs authentication"}}}))
        self.assertIn("Install Claude Code", self.check({"installed": False, "fix": "Install Claude Code and sign in"}))


if __name__ == "__main__":
    unittest.main()
