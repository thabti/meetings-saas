"""Consistent meeting sync: Meet notes import like the desktop app, background sync rules (no network, no DB)."""
import datetime as dt

from saas import sync_service as ss
from saas.data_adapter import is_all_day, local_date, local_hhmm, user_tz

DUBAI = dt.timezone(dt.timedelta(hours=4))


def test_title_start_and_clean_title():
    assert ss.title_start("Weekly sync - 2026/12/04 16:47 GMT+04:00 - Notes by Gemini") == dt.datetime(2026, 12, 4, 16, 47, tzinfo=DUBAI)
    assert ss.title_start("X 2026/12/04 09:00 GMT-05:30").utcoffset() == dt.timedelta(hours=-5, minutes=-30)
    assert ss.title_start("Standup 2026/12/04 09:00 PST").utcoffset() == dt.timedelta(hours=-8)
    assert ss.title_start("No time here") is None
    assert ss.clean_note_title("Weekly sync - 2026/12/04 16:47 GMT+04:00 - Notes by Gemini") == "Weekly sync"
    assert ss.note_duration_min("... Transcription ended after 00:41:40") == 42


def test_match_event_nearest_within_45_minutes():
    start = dt.datetime(2026, 12, 4, 16, 47, tzinfo=DUBAI)
    evs = [{"id": "a", "title": "Lunch", "start_time": start - dt.timedelta(minutes=10)},
           {"id": "b", "title": "Weekly sync", "start_time": start - dt.timedelta(minutes=17)},
           {"id": "c", "title": "Weekly sync", "start_time": start + dt.timedelta(hours=3)}]
    assert ss.match_event(evs, start, "Weekly sync")["id"] == "b"      # title words beat a closer unrelated event
    assert ss.match_event(evs[2:], start, "Weekly sync") is None        # 3 h away: not this meeting


class FakeDB:
    def __init__(self, existing=()):
        self.rows = {m["external_id"]: m for m in existing}
        self.upserts = []

    def list_meetings(self, uid, limit=0):
        return list(self.rows.values())

    def list_all_calendar_events(self, uid, days_back=0, days_ahead=0):
        return [{"id": "ev-1", "title": "Checkout review", "start_time": dt.datetime(2026, 12, 4, 12, 45, tzinfo=dt.timezone.utc),
                 "end_time": dt.datetime(2026, 12, 4, 13, 30, tzinfo=dt.timezone.utc),
                 "attendees": [{"email": "dana@acme.example", "name": "Dana"}, {"email": "room@resource.calendar.google.com"}]}]

    def upsert_meeting(self, **kw):
        self.upserts.append(kw)


class FakeClient:
    def __init__(self, docs):
        self.docs, self.reads, self.days = docs, [], None

    def find_meet_notes(self, days=0, limit=0):
        self.days = days
        return self.docs

    def export_doc_text(self, fid):
        self.reads.append(fid)
        return "Notes...\nTranscription ended after 00:30:00"


DOC = {"id": "D1", "name": "Meeting started 2026/12/04 16:47 GMT+04:00 - Notes by Gemini", "modifiedTime": "2026-12-04T14:00:00Z",
       "webViewLink": "https://docs.google.com/document/d/D1/edit"}
USER = {"id": "u1", "settings": {"timezone": "Asia/Dubai"}}


def test_import_links_calendar_event_and_uses_title_time():
    db, client, warn = FakeDB(), FakeClient([DOC]), []
    assert ss.import_meet_notes(db, client, USER, warn) == (1, 0)
    assert client.days == ss.FIRST_SYNC_DAYS                     # first run looks four months back
    m = db.upserts[0]
    assert m["title"] == "Checkout review"                       # "Meeting started …" replaced by the event title
    assert m["meeting_date"] == "2026-12-04" and m["start_time"].hour == 16
    assert m["end_time"] - m["start_time"] == dt.timedelta(minutes=30)
    assert m["calendar_event_id"] == "ev-1" and [a["email"] for a in m["attendees"]] == ["dana@acme.example"]
    assert m["meta"]["drive_modified"] == DOC["modifiedTime"]


def test_import_skips_unchanged_docs_and_rereads_edited_ones():
    old = {"external_id": "gdrive-D1", "has_transcript": True, "meta": {"drive_modified": DOC["modifiedTime"]}}
    client = FakeClient([DOC])
    assert ss.import_meet_notes(FakeDB([old]), client, USER, []) == (0, 1) and client.reads == []
    assert client.days == ss.RESYNC_DAYS
    edited = FakeClient([{**DOC, "modifiedTime": "2026-12-05T08:00:00Z"}])
    assert ss.import_meet_notes(FakeDB([old]), edited, USER, []) == (1, 0)


class JobsDB:
    def __init__(self, job):
        self.job = job

    def last_job(self, uid, kind):
        return self.job


def _ago(minutes):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).isoformat()


def test_sync_due_rules():
    assert ss.sync_due(JobsDB(None), "u", 10)
    assert not ss.sync_due(JobsDB({"status": "completed", "finished_at": _ago(4)}), "u", 10)
    assert ss.sync_due(JobsDB({"status": "completed", "finished_at": _ago(11)}), "u", 10)
    assert not ss.sync_due(JobsDB({"status": "running", "started_at": _ago(5)}), "u", 0)   # Refresh doesn't double up
    assert ss.sync_due(JobsDB({"status": "running", "started_at": _ago(25)}), "u", 10)     # a stuck run is retried


def test_strict_zero_trust_users_are_not_synced_in_background():
    user = {"id": "u", "settings": {"zk_vault_envelope": {"fingerprint": "x"}, "zk_strict": True}}
    assert ss.background_vault(None, None, None, user) == (False, None)


def test_times_shown_in_user_time_zone():
    tz = user_tz({"timezone": "Asia/Dubai"})
    assert local_hhmm("2026-12-17T06:58:00+00:00", tz) == "10:58"
    assert local_date("2026-12-17T21:30:00+00:00", tz) == "2026-12-18"
    assert is_all_day("2026-12-17T00:00:00+00:00", "2026-12-18T00:00:00+00:00")
    assert not is_all_day("2026-12-17T00:00:00+00:00", "2026-12-17T00:30:00+00:00")
    assert user_tz({"timezone": "Not/AZone"}) == dt.timezone.utc


def test_cron_endpoint_needs_the_secret():
    from fastapi.testclient import TestClient
    from saas.app import create_app
    from saas.config import Settings

    class MiniDB:
        def init_schema(self): pass
        def get_user_by_session_hash(self, h): return None
        def google_user_ids(self): return []

    c = TestClient(create_app(settings=Settings(cron_secret="s3cret"), db=MiniDB()))
    assert c.post("/internal/cron/sync").status_code == 404
    assert c.post("/internal/cron/sync", headers={"X-Cron-Secret": "wrong"}).status_code == 404
    r = c.post("/internal/cron/sync", headers={"X-Cron-Secret": "s3cret"})
    assert r.status_code == 200 and r.json()["checked"] == 0
