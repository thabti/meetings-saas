"""Recorded meetings that aren't on the calendar (ad hoc) still appear, on the right day, with a real title."""
import datetime as dt

from saas import sync_service as ss

DUBAI = dt.timezone(dt.timedelta(hours=4))
USER = {"id": "u1", "email": "me@example.com", "settings": {"timezone": "Asia/Dubai"}}
EVENT = {"id": "ev-1", "title": "Checkout review", "start_time": dt.datetime(2026, 12, 20, 10, 0, tzinfo=DUBAI),
         "end_time": dt.datetime(2026, 12, 20, 10, 45, tzinfo=DUBAI),
         "attendees": [{"email": "dana@acme.example", "name": "Dana"}, {"email": "room@resource.calendar.google.com"}]}


class DB:
    def __init__(self, events=(), existing=None):
        self.events, self.existing, self.upserts, self.titles = list(events), existing, [], []

    def list_all_calendar_events(self, uid, days_back=0, days_ahead=0):
        return self.events

    def get_meeting_by_external_id(self, uid, ext):
        return self.existing

    def upsert_meeting(self, **kw):
        self.upserts.append(kw)
        return {"id": "m1", **kw}

    def update_meeting_title(self, uid, mid, title):
        self.titles.append(title)


def test_recording_during_a_calendar_meeting_is_linked():
    p = ss.place_meeting(DB([EVENT]), USER, "Recorded Meeting", dt.datetime(2026, 12, 20, 10, 3, tzinfo=DUBAI), None)
    assert not p["adhoc"] and p["event"]["id"] == "ev-1" and p["title"] == "Checkout review"
    assert p["end"] == EVENT["end_time"] and [a["email"] for a in p["attendees"]] == ["dana@acme.example"]


def test_recording_with_no_calendar_event_is_kept_as_ad_hoc():
    start = dt.datetime(2026, 12, 20, 0, 30, tzinfo=DUBAI)          # 20:30 UTC the day before
    p = ss.place_meeting(DB([EVENT]), USER, "Quick call with Sam", start, None)
    assert p["adhoc"] and p["event"] is None and p["title"] == "Quick call with Sam"
    assert p["meeting_date"] == "2026-12-20"                          # local day, not the UTC one


def test_date_only_exports_match_by_title():
    db = DB([EVENT])
    assert ss.place_meeting(db, USER, "Checkout review notes", None, None, day="2026-12-20")["event"]["id"] == "ev-1"
    assert ss.place_meeting(db, USER, "Hiring sync", None, None, day="2026-12-20")["adhoc"]
    assert ss.place_meeting(db, USER, "Recorded Meeting", None, None, day="2026-12-20")["adhoc"]   # generic: no guess


def test_ai_names_meetings_with_generic_titles_only():
    class AI:
        def __init__(self, title): self.title = title
        def analyze_meeting(self, user, m):
            return {"summary_md": "- x", "decisions": [], "actions": [], "suggested_project": "", "title": self.title}, "p", "m"

    class FullDB(DB):
        def update_meeting_summary(self, *a): pass
        def add_digest(self, *a, **k): pass

    db = FullDB()
    ss.generate_meeting_analysis(db, AI("Checkout API latency review"), USER, {"id": "m1", "title": "Meeting started"})
    ss.generate_meeting_analysis(db, AI("Something else"), USER, {"id": "m2", "title": "Weekly sync"})
    assert db.titles == ["Checkout API latency review"]


def _client(db):
    from fastapi.testclient import TestClient
    from saas.app import create_app
    from saas.config import Settings

    db.init_schema = lambda: None
    db.get_user_by_session_hash = lambda h: USER
    db.get_user_by_api_token_hash = lambda h, source="": USER
    c = TestClient(create_app(settings=Settings(), db=db))
    return c


def test_ingest_endpoint_places_tray_recordings(monkeypatch):
    import saas.app as app_mod
    db = DB([EVENT])
    c = _client(db)
    monkeypatch.setattr(app_mod, "generate_meeting_analysis", lambda *a, **k: None, raising=False)
    body = {"external_id": "local-rec:1", "source": "local_recorder", "title": "Recorded Meeting", "content": "hello " * 20,
            "meeting_date": "2026-12-20", "start_time": "2026-12-20T06:02:00Z", "end_time": "2026-12-20T06:40:00Z"}
    r = c.post("/api/sync/ingest", json=body, headers={"Authorization": "Bearer mtg_x"})
    assert r.status_code == 200, r.text
    assert r.json()["calendar_event"] == "Checkout review" and not r.json()["adhoc"]
    m = db.upserts[-1]
    assert m["title"] == "Checkout review" and m["calendar_event_id"] == "ev-1" and m["meta"]["adhoc"] is False

    r = c.post("/api/sync/ingest", json={**body, "external_id": "local-rec:2", "title": "Recorded Meeting",
                                         "start_time": "2026-12-20T15:00:00Z", "end_time": "2026-12-20T15:20:00Z"},
               headers={"Authorization": "Bearer mtg_x"})
    assert r.json()["adhoc"] and db.upserts[-1]["calendar_event_id"] == "" and db.upserts[-1]["meeting_date"] == "2026-12-20"


def test_reingest_keeps_a_title_the_ai_already_gave():
    db = DB([], existing={"id": "m1", "title": "Pricing call with Sam"})
    c = _client(db)
    r = c.post("/api/sync/ingest", json={"external_id": "local-rec:3", "source": "local_recorder", "title": "Recorded Meeting",
                                         "content": "hello " * 20, "start_time": "2026-12-20T15:00:00Z"},
               headers={"Authorization": "Bearer mtg_x"})
    assert r.status_code == 200 and db.upserts[-1]["title"] == "Pricing call with Sam"
