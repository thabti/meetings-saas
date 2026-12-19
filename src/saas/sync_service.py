"""Google Workspace sync, AI enrichment, prep brief generation, and demo data seeding."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from typing import Any

from saas.ai_engine import AIEngine
from saas.config import Settings
from saas.crypto import SecretBox
from saas.db import Database
from saas.google_client import GoogleWorkspaceClient
from saas.google_oauth import get_valid_access_token


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:60] or "general"


def _action_key(meeting_id: str, text: str) -> str:
    h = hashlib.sha1(f"{meeting_id}:{text.strip().lower()}".encode("utf-8")).hexdigest()[:16]
    return f"act-{h}"


def _clean_vtt_or_srt(raw: str) -> str:
    """Strip WebVTT / SRT timestamps and cue indices into clean readable transcript text."""
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.upper() == "WEBVTT" or re.fullmatch(r"\d+", s):
            continue
        if re.match(r"^\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->", s) or re.match(r"^\d{2}:\d{2}[.,]\d{3}\s*-->", s):
            continue
        lines.append(s)
    return "\n".join(lines)


def generate_meeting_analysis(
    db: Database,
    ai: AIEngine,
    user: dict[str, Any],
    meeting: dict[str, Any],
) -> dict[str, Any]:
    data, provider, model = ai.analyze_meeting(user, meeting)
    summary_md = str(data.get("summary_md") or "").strip()
    decisions = [str(d).strip() for d in (data.get("decisions") or []) if str(d).strip()][:20]
    db.update_meeting_summary(user["id"], meeting["id"], summary_md, decisions)
    ai_title = re.sub(r"\s+", " ", str(data.get("title") or "")).strip().strip('"')[:120]
    if ai_title and is_generic_title(meeting.get("title") or "") and not is_generic_title(ai_title):
        db.update_meeting_title(user["id"], meeting["id"], ai_title)   # "Meeting started …" / "Recorded Meeting" -> what it was about
    db.add_digest(user["id"], meeting["id"], "summary", data, provider_used=provider, model_used=model)

    project_id = None
    proj_name = str(data.get("suggested_project") or "").strip()
    if proj_name:
        proj = db.upsert_project(user["id"], _slug(proj_name), proj_name)
        project_id = proj["id"]
        db.link_meeting_project(user["id"], meeting["id"], project_id)

    created_actions = []
    for item in (data.get("actions") or [])[:25]:
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            continue
        act = db.upsert_action(
            user_id=user["id"],
            action_key=_action_key(meeting["id"], str(item["text"])),
            text=str(item["text"]).strip(),
            owner=str(item.get("owner") or "").strip(),
            due_date=str(item.get("due_date") or "").strip(),
            meeting_id=meeting["id"],
            project_id=project_id,
            priority=str(item.get("priority") or "normal").lower() if str(item.get("priority") or "").lower() in ("high", "normal", "low") else "normal",
            source="ai",
        )
        created_actions.append(act)

    return {
        "meeting_id": meeting["id"],
        "provider": provider,
        "model": model,
        "summary_md": summary_md,
        "decisions": decisions,
        "actions_count": len(created_actions),
        "project": proj_name,
    }


def enrich_meeting_google_context(
    db: Database,
    box: SecretBox,
    settings: Settings,
    user: dict[str, Any],
    meeting: dict[str, Any],
    ai: AIEngine | None = None,
    read_attachments: bool = True,
) -> dict[str, Any]:
    """Related email threads, Drive files and attachments for a meeting (saas.meeting_context)."""
    from saas.meeting_context import build_meeting_context
    return build_meeting_context(db, box, settings, ai, user, meeting, read_attachments=read_attachments)


def enrich_recent_meetings(
    db: Database,
    box: SecretBox,
    settings: Settings,
    ai: AIEngine | None,
    user: dict[str, Any],
    days: int = 3,
    max_runs: int = 3,
) -> int:
    """After a sync: gather context for recent meetings that have none yet (capped: each run may cost one AI call)."""
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    done = 0
    for m in db.list_meetings(user["id"], limit=60):
        if done >= max_runs:
            break
        if str(m.get("meeting_date") or "") < since:
            continue
        if "google_context" in db.latest_digests(user["id"], m["id"]):
            continue
        try:
            full = db.get_meeting(user["id"], m["id"]) or m
            enrich_meeting_google_context(db, box, settings, user, full, ai=ai)
            done += 1
        except Exception:
            break   # Google not connected / quota: try again next sync
    return done


MAX_ANALYZE_PER_RUN = 4
FIRST_SYNC_DAYS = 14      # default: bring in the last two weeks of Meet notes (user can expand in Settings)
RESYNC_DAYS = 14          # later runs: docs changed in the last two weeks

_TITLE_TIME = re.compile(r"(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2})(?: (GMT([+-]\d{1,2}):?(\d{2})?|[A-Z]{2,5}))?")
_TZ_ABBR = {"UTC": 0, "GMT": 0, "EST": -5, "EDT": -4, "CST": -6, "CDT": -5, "PST": -8, "PDT": -7, "CET": 1,
            "CEST": 2, "BST": 1, "IST": 5.5, "GST": 4, "AST": 3}
# titles that say nothing about the meeting (recorder defaults, Meet's "Meeting started …"): replaced by the calendar
# event's title, or by the AI's title once the meeting is summarised
_GENERIC = re.compile(r"^\s*(meeting started\b.*|untitled\b.*|meeting notes?|notes|transcript|recorded meeting|imported meeting|"
                      r"recording\b.*|new recording|voice memo\b.*|anarlog meeting|granola meeting|meeting|call|instant meeting|"
                      r"rec-\d+|audio\b.*|zoom meeting|teams meeting|google meet|meet)\s*$", re.I)


def is_generic_title(title: str) -> bool:
    return not (title or "").strip() or bool(_GENERIC.match(title or ""))


def match_event_by_title(events: list[dict[str, Any]], day: str, title: str, tz: dt.tzinfo) -> dict[str, Any] | None:
    """No start time (an export with only a date): the event that day whose title matches most of the words."""
    words = set(re.findall(r"\w{3,}", (title or "").lower()))
    if not words or is_generic_title(title):
        return None
    best, best_score = None, 0.0
    for ev in events:
        st = ev.get("start_time")
        if isinstance(st, str):
            try:
                st = dt.datetime.fromisoformat(st.replace("Z", "+00:00"))
            except ValueError:
                continue
        if not isinstance(st, dt.datetime) or st.astimezone(tz).date().isoformat() != day:
            continue
        ew = set(re.findall(r"\w{3,}", str(ev.get("title") or "").lower()))
        score = len(words & ew) / max(1, min(len(words), len(ew)))
        if score > best_score:
            best, best_score = ev, score
    return best if best_score >= 0.6 else None


def place_meeting(db: Database, user: dict[str, Any], title: str, start: dt.datetime | None,
                  end: dt.datetime | None, day: str = "", events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Where a recorded meeting belongs: its calendar event (attendees, title, end time) or, with none, an ad hoc
    meeting kept on its own. Works with a start time (nearest event within 45 min) or only a date (title match)."""
    from saas.data_adapter import user_tz
    tz = user_tz(user.get("settings") or {})
    if start and not start.tzinfo:
        start = start.replace(tzinfo=tz)
    day = start.astimezone(tz).date().isoformat() if start else (day or dt.date.today().isoformat())
    if events is None:
        try:
            back = max(2, (dt.date.today() - dt.date.fromisoformat(day)).days + 2)
        except ValueError:
            back = 2
        events = db.list_all_calendar_events(user["id"], days_back=back, days_ahead=1)
    ev = match_event(events, start, title) if start else match_event_by_title(events, day, title, tz)
    if ev and is_generic_title(title):
        title = ev.get("title") or title
    if ev and start and not end:
        end = ev.get("end_time")
        if isinstance(end, str):
            end = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
    attendees = [a for a in (ev.get("attendees") or []) if isinstance(a, dict) and "resource.calendar" not in str(a.get("email"))] if ev else []
    return {"title": title, "meeting_date": day, "start": start, "end": end, "event": ev, "attendees": attendees, "adhoc": ev is None}


def title_start(doc_name: str, tz: dt.tzinfo | None = None) -> dt.datetime | None:
    """Start time from a Meet doc name ("Weekly sync - 2026/12/04 16:47 GMT+04:00 - Notes by Gemini"), timezone-aware.
    Without an offset in the name the time is taken as the user's local time."""
    m = _TITLE_TIME.search(doc_name or "")
    if not m:
        return None
    off: float | None = None
    if m.group(7):
        hours = int(m.group(7))
        off = hours + (1 if hours >= 0 and not m.group(7).startswith("-") else -1) * int(m.group(8) or 0) / 60
    elif m.group(6) in _TZ_ABBR:
        off = _TZ_ABBR[m.group(6)]
    zone = dt.timezone(dt.timedelta(hours=off)) if off is not None else (tz or dt.timezone.utc)
    try:
        return dt.datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), tzinfo=zone)
    except ValueError:
        return None


def clean_note_title(doc_name: str) -> str:
    t = re.sub(r"\s*-\s*Notes by Gemini.*$|\s*-\s*Transcript\s*$", "", doc_name or "", flags=re.I)
    t = _TITLE_TIME.sub("", t)
    return re.sub(r"\s*[-–]\s*$|^\s*[-–]\s*", "", re.sub(r"\s{2,}", " ", t)).strip() or (doc_name or "").strip()


def note_duration_min(text: str) -> int:
    m = re.search(r"transcription ended after (\d+):(\d{2}):(\d{2})", text or "", re.I)
    return int(m[1]) * 60 + int(m[2]) + (1 if int(m[3]) >= 30 else 0) if m else 0


def match_event(events: list[dict[str, Any]], start: dt.datetime | None, title: str) -> dict[str, Any] | None:
    """The calendar event a Meet note belongs to: the nearest start within 45 minutes (title words break ties)."""
    if not start:
        return None
    words = set(re.findall(r"\w{3,}", title.lower()))
    best, best_score = None, None
    for ev in events:
        st = ev.get("start_time")
        if isinstance(st, str):
            try:
                st = dt.datetime.fromisoformat(st.replace("Z", "+00:00"))
            except ValueError:
                continue
        if not isinstance(st, dt.datetime):
            continue
        gap = abs((st - start).total_seconds()) / 60
        if gap > 45:
            continue
        overlap = len(words & set(re.findall(r"\w{3,}", str(ev.get("title") or "").lower())))
        score = gap - 20 * overlap
        if best_score is None or score < best_score:
            best, best_score = ev, score
    return best


def import_meet_notes(db: Database, client: GoogleWorkspaceClient, user: dict[str, Any], warnings: list[str]) -> tuple[int, int]:
    """Bring in every Meet notes / transcript doc in Drive like the desktop app does: all pages, start time from the
    doc name, linked to its calendar event (attendees, end time). Docs unchanged since the last import are skipped.
    Returns (imported or updated, unchanged)."""
    from saas.data_adapter import user_tz
    tz = user_tz(user.get("settings") or {})
    existing = {m.get("external_id"): m for m in db.list_meetings(user["id"], limit=5000)}
    first = not any(str(k or "").startswith("gdrive-") for k in existing)
    raw_sync_days = (user.get("settings") or {}).get("sync_days")
    if isinstance(raw_sync_days, int) and raw_sync_days >= 1:
        days = max(1, min(365, raw_sync_days))
    else:
        days = FIRST_SYNC_DAYS if first else RESYNC_DAYS
    docs = client.find_meet_notes(days=days, limit=250)
    events = db.list_all_calendar_events(user["id"], days_back=days + 7, days_ahead=1) if docs else []
    imported = unchanged = 0
    for f in docs:
        fid = str(f.get("id") or "")
        if not fid:
            continue
        ext = f"gdrive-{fid}"
        old = existing.get(ext)
        modified = str(f.get("modifiedTime") or "")
        if old and (old.get("meta") or {}).get("drive_modified") == modified and old.get("has_transcript"):
            unchanged += 1
            continue
        try:
            text = client.export_doc_text(fid)
        except Exception as exc:
            warnings.append(f"Couldn't read '{f.get('name')}': {str(exc)[:120]}")
            continue
        name = str(f.get("name") or "Google Meet note")
        start = title_start(name, tz)
        if not start:   # no time in the name: the doc's creation time is the best guess
            try:
                start = dt.datetime.fromisoformat(str(f.get("createdTime") or "").replace("Z", "+00:00"))
            except ValueError:
                start = None
        title = clean_note_title(name)
        ev = match_event(events, start, title)
        if ev and is_generic_title(title):
            title = ev.get("title") or title
        if old and is_generic_title(title) and not is_generic_title(old.get("title") or ""):
            title = old["title"]   # the AI (or you) already named this meeting
        dur = note_duration_min(text)
        end = start + dt.timedelta(minutes=dur) if start and dur else (ev.get("end_time") if ev else None)
        if isinstance(end, str):
            end = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
        attendees = [a for a in (ev.get("attendees") or []) if isinstance(a, dict) and "resource.calendar" not in str(a.get("email"))] if ev else []
        mdate = start.astimezone(tz).date().isoformat() if start else dt.date.today().isoformat()
        db.upsert_meeting(
            user_id=user["id"],
            external_id=ext,
            title=title,
            meeting_date=mdate,
            source="google_meet",
            start_time=start,
            end_time=end,
            attendees=attendees,
            calendar_event_id=str(ev["id"]) if ev else "",
            drive_file_id=fid,
            drive_url=str(f.get("webViewLink") or ""),
            transcript_text=text[:200000],
            raw_md=text[:200000],
            meta={"drive_name": name, "drive_modified": modified, "owners": f.get("owners") or [],
                  "duration_min": dur, "adhoc": ev is None},
        )
        imported += 1
    return imported, unchanged


def sync_google_workspace(
    db: Database,
    box: SecretBox,
    settings: Settings,
    ai: AIEngine,
    user: dict[str, Any],
    auto_analyze: bool = True,
) -> dict[str, Any]:
    job = db.create_job(user["id"], "google_sync", "Syncing Google Calendar and Drive Meet notes…")
    try:
        token, scopes = get_valid_access_token(db, box, settings, user["id"])
        if not token:
            raise RuntimeError("No Google OAuth token found. Please connect your Google account.")
        client = GoogleWorkspaceClient(token)
        cal_count = 0
        notes_count = 0
        analyzed_count = 0
        warnings: list[str] = []

        if any("calendar" in s for s in scopes):
            try:
                raw_sync_days = (user.get("settings") or {}).get("sync_days")
                sync_days = int(raw_sync_days) if isinstance(raw_sync_days, int) and raw_sync_days >= 1 else 14
                events = client.list_calendar_events(days_back=max(1, min(365, sync_days)), days_ahead=21)
                for ev in events:
                    db.upsert_calendar_event(
                        user_id=user["id"],
                        google_event_id=ev["google_event_id"],
                        title=ev["title"],
                        start_time=ev["start_time"],
                        end_time=ev["end_time"],
                        attendees=ev["attendees"],
                        hangout_link=ev["hangout_link"],
                        html_link=ev["html_link"],
                        description=ev["description"],
                        raw=ev["raw"],
                    )
                    cal_count += 1
            except Exception as exc:
                warnings.append(f"Calendar sync warning: {exc}")

        skipped_count = 0
        if any("drive" in s for s in scopes):
            try:
                notes_count, skipped_count = import_meet_notes(db, client, user, warnings)
            except Exception as exc:
                warnings.append(f"Drive sync warning: {exc}")

        # summaries: newest meetings without one first, a few per run (each is one AI call); the rest next run,
        # so a backlog drains steadily instead of only the first 3 ever being summarised
        if auto_analyze:
            todo = [m for m in db.list_meetings(user["id"], limit=400) if not m.get("summary_md") and m.get("has_transcript")]
            for m in todo[:MAX_ANALYZE_PER_RUN]:
                full = db.get_meeting(user["id"], m["id"]) or m
                try:
                    generate_meeting_analysis(db, ai, user, full)
                    analyzed_count += 1
                except Exception as ai_exc:
                    warnings.append(f"AI analysis skipped for '{m.get('title')}': {ai_exc}")
                    break   # no AI configured / limit reached: don't try every meeting

        context_count = 0
        try:
            context_count = enrich_recent_meetings(db, box, settings, ai, user)
        except Exception as exc:
            warnings.append(f"Email & files context skipped: {exc}")

        result = {
            "meeting_context_gathered": context_count,
            "calendar_events_synced": cal_count,
            "meet_notes_synced": notes_count,
            "meet_notes_unchanged": skipped_count,
            "meetings_analyzed": analyzed_count,
            "warnings": warnings,
        }
        db.finish_job(job["id"], "completed", result=result, message=f"Synced {cal_count} events and {notes_count} Meet notes.")
        return result
    except Exception as exc:
        db.finish_job(job["id"], "failed", error=str(exc), message="Google sync failed.")
        raise


def generate_event_prep(
    db: Database,
    box: SecretBox,
    settings: Settings,
    ai: AIEngine,
    user: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any]:
    title_q = re.sub(r"[^A-Za-z0-9 ]+", " ", event.get("title") or "").strip()
    past = db.search_meetings(user["id"], title_q, limit=5) if title_q else db.list_meetings(user["id"], limit=5)
    if not past:
        past = db.list_meetings(user["id"], limit=4)
    open_actions = db.list_actions(user["id"], include_done=False)[:15]
    emails: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    token, scopes = get_valid_access_token(db, box, settings, user["id"])
    if token and title_q:
        client = GoogleWorkspaceClient(token)
        if any("gmail" in s for s in scopes):
            try:
                emails = client.search_emails(title_q[:80], limit=5)
            except Exception:
                pass
        if any("drive" in s for s in scopes):
            try:
                files = client.search_drive_files(title_q[:80], limit=5)
            except Exception:
                pass

    brief, provider, model = ai.build_prep_brief(user, event, past, open_actions, emails, files)
    brief["provider"] = provider
    brief["model"] = model
    brief["related_emails"] = emails
    brief["related_files"] = files
    db.save_event_prep(user["id"], event["id"], brief)
    return brief


def seed_demo_data(db: Database, user: dict[str, Any]) -> dict[str, Any]:
    today = dt.date.today()
    me = user.get("name") or user.get("email", "").split("@")[0] or "You"

    p_cloud = db.upsert_project(
        user["id"],
        "cloud-launch",
        "Cloud Run SaaS Launch",
        "Multi-tenant Cloud Run deployment, Neon PostgreSQL migration, and Google Workspace OAuth rollout.",
        color="#4f46e5",
        status="active",
        summary={"health": "On track", "next_milestone": "Beta onboarding with test Google accounts"},
    )
    p_ai = db.upsert_project(
        user["id"],
        "ai-byok",
        "AI BYOK & Claude Tokens",
        "Support Claude Pro/Team setup-tokens, Anthropic API keys, OpenAI, OpenRouter, and platform fallback keys.",
        color="#0ea5e9",
        status="active",
        summary={"health": "In progress", "next_milestone": "Ship key testing and usage telemetry"},
    )

    m1 = db.upsert_meeting(
        user["id"],
        "demo-launch-review",
        "SaaS Architecture & Cloud Run Cutover",
        (today - dt.timedelta(days=1)).isoformat(),
        source="demo",
        attendees=[{"name": me, "email": user["email"]}, {"name": "Elena Rostova", "email": "elena@acme.example"}, {"name": "Marcus Vance", "email": "marcus@acme.example"}],
        summary_md=(
            "- Confirmed Neon PostgreSQL as the primary multi-tenant datastore with Fernet-encrypted OAuth & AI credentials.\n"
            "- Agreed to request elevated Google Workspace read-only scopes (Gmail, Calendar, Drive, Docs, Sheets, Slides, Contacts, Tasks) during Google login.\n"
            "- Approved BYOK AI support including Claude setup-tokens for Team users alongside OpenAI and OpenRouter."
        ),
        decisions=[
            "Host the multi-tenant backend on Google Cloud Run with Neon DB.",
            "Encrypt all Google OAuth refresh tokens and user AI keys at rest using Fernet.",
            "Allow operator-supplied platform Claude token as a seamless fallback.",
        ],
        transcript_text=(
            f"{me}: Let's finalize the SaaS cutover plan. We're moving from local files to Neon PostgreSQL.\n"
            "Elena: Great. When users sign in with Google, we should prompt for Gmail, Calendar, and Drive scopes up front.\n"
            "Marcus: And for AI, Team users should be able to paste a Claude setup-token or their own OpenAI key, with a fallback key option.\n"
            f"{me}: Agreed. Let's document every OAuth scope for test accounts and ship the Cloud Run deploy script."
        ),
    )
    db.link_meeting_project(user["id"], m1["id"], p_cloud["id"])
    db.link_meeting_project(user["id"], m1["id"], p_ai["id"])

    m2 = db.upsert_meeting(
        user["id"],
        "demo-customer-feedback",
        "Design Partner Weekly — Prep Briefs & Search",
        (today - dt.timedelta(days=3)).isoformat(),
        source="demo",
        attendees=[{"name": me, "email": user["email"]}, {"name": "Priya Nair", "email": "priya@partner.example"}],
        summary_md=(
            "- Partners love having pre-meeting briefs that combine past decisions, open actions, and recent Gmail threads.\n"
            "- Requested instant full-text search across transcripts and cited Q&A chat.\n"
            "- Confirmed Google Meet 'Notes by Gemini' auto-import from Drive is the #1 integration."
        ),
        decisions=[
            "Prioritize PostgreSQL native full-text search across titles, summaries, and transcripts.",
            "Include related Gmail threads and Drive docs inside every upcoming meeting prep brief.",
        ],
        transcript_text=(
            "Priya: The prep brief before our Monday standup saved me 20 minutes.\n"
            f"{me}: We're adding direct Gmail and Drive search so every brief links the exact threads and docs."
        ),
    )
    db.link_meeting_project(user["id"], m2["id"], p_cloud["id"])

    actions_seed = [
        (m1["id"], p_cloud["id"], "Add Google Cloud OAuth test users and verify Gmail/Calendar/Drive consent screen", me, (today + dt.timedelta(days=2)).isoformat(), "high"),
        (m1["id"], p_ai["id"], "Configure PLATFORM_CLAUDE_OAUTH_TOKEN in Cloud Run Secret Manager", me, (today + dt.timedelta(days=3)).isoformat(), "high"),
        (m1["id"], p_cloud["id"], "Run load test against Neon connection pooler", "Marcus Vance", (today + dt.timedelta(days=5)).isoformat(), "normal"),
        (m2["id"], p_cloud["id"], "Share SaaS onboarding link with Priya's team", "Elena Rostova", (today + dt.timedelta(days=4)).isoformat(), "normal"),
    ]
    for mid, pid, txt, owner, due, prio in actions_seed:
        db.upsert_action(user["id"], _action_key(mid, txt), txt, owner=owner, due_date=due, meeting_id=mid, project_id=pid, priority=prio, source="demo")

    now = dt.datetime.now(dt.timezone.utc)
    db.upsert_calendar_event(
        user["id"],
        "demo-evt-1",
        "Beta Launch Readiness & OAuth Review",
        now + dt.timedelta(hours=4),
        now + dt.timedelta(hours=5),
        attendees=[{"name": me, "email": user["email"]}, {"name": "Elena Rostova", "email": "elena@acme.example"}],
        hangout_link="https://meet.google.com/demo-beta-launch",
        description="Review Google OAuth scopes, Neon DB health, and BYOK Claude token flow.",
    )
    db.upsert_calendar_event(
        user["id"],
        "demo-evt-2",
        "Design Partner Demo — Priya Nair",
        now + dt.timedelta(days=1, hours=2),
        now + dt.timedelta(days=1, hours=3),
        attendees=[{"name": me, "email": user["email"]}, {"name": "Priya Nair", "email": "priya@partner.example"}],
        hangout_link="https://meet.google.com/demo-partner-call",
        description="Walk through Cloud Run SaaS dashboard, Google sync, and cited AI chat.",
    )

    return {"meetings": 2, "projects": 2, "actions": len(actions_seed), "calendar_events": 2}


# ---------- background sync (the desktop app's every-5-minutes service, for every signed-in user) ----------

def _job_age_min(job: dict[str, Any] | None) -> float | None:
    if not job:
        return None
    try:
        t = dt.datetime.fromisoformat(str(job.get("finished_at") or job.get("started_at") or job.get("created_at")))
    except (TypeError, ValueError):
        return None
    t = t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 60


def sync_due(db: Database, user_id: str, interval_min: int) -> bool:
    """True when the user wasn't synced in the last interval and no sync is running (a stuck one counts after 20 min)."""
    last = db.last_job(user_id, "google_sync")
    age = _job_age_min(last)
    if age is None:
        return True
    if last and last.get("status") == "running":
        return age > 20
    return age >= interval_min


def background_vault(db: Database, box: SecretBox, settings: Settings, user: dict[str, Any]):
    """(ok, vault) for writing this user's data without a browser. Strict Zero-Trust users can't be synced in the
    background (their key only exists in their browser): ok=False. Users whose key lives in their Drive
    appDataFolder get it from there (fetch only, never created). Users without a vault: (True, None)."""
    from saas.vault import UserVault, VaultError, get_or_create_drive_dek
    us = user.get("settings") or {}
    if isinstance(us.get("zk_vault_envelope"), dict) and us.get("zk_strict"):
        return False, None
    token, scopes = get_valid_access_token(db, box, settings, user["id"])
    if not token:
        return False, None
    if not any("drive.appdata" in s for s in scopes):
        return True, None
    try:
        dek, _ = get_or_create_drive_dek(token, create=False)
    except VaultError:
        return False, None   # key not reachable now: writing without it would leave data unencrypted
    return True, UserVault(dek, user["id"], custody="google_drive_appdata")


def sync_all_users(db: Database, box: SecretBox, settings: Settings, max_users: int = 50) -> dict[str, Any]:
    """Sync every user with Google connected whose last sync is older than settings.sync_interval_minutes."""
    from saas.vault import use_vault
    out = {"checked": 0, "synced": 0, "skipped_strict": 0, "not_due": 0, "errors": 0}
    for uid in db.google_user_ids():
        if out["synced"] >= max_users:
            break
        out["checked"] += 1
        if not sync_due(db, uid, settings.sync_interval_minutes):
            out["not_due"] += 1
            continue
        user = db.get_user(uid)
        if not user:
            continue
        try:
            ok, vault = background_vault(db, box, settings, user)
            if not ok:
                out["skipped_strict"] += 1
                continue
            with use_vault(vault):
                sync_google_workspace(db, box, settings, AIEngine(db, box, settings), user, True)
            out["synced"] += 1
        except Exception:
            out["errors"] += 1
    return out
