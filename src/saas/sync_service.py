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
) -> dict[str, Any]:
    token, scopes = get_valid_access_token(db, box, settings, user["id"])
    if not token:
        raise RuntimeError("Google account is not connected. Sign in with Google first.")
    client = GoogleWorkspaceClient(token)
    keywords = re.sub(r"[^A-Za-z0-9 ]+", " ", meeting.get("title") or "").strip()[:80]
    emails: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    warnings: list[str] = []

    if any("gmail" in s for s in scopes):
        try:
            emails = client.search_emails(keywords, limit=6)
        except Exception as exc:
            warnings.append(f"Gmail: {exc}")
    if any("drive" in s for s in scopes):
        try:
            files = client.search_drive_files(keywords, limit=6)
        except Exception as exc:
            warnings.append(f"Drive: {exc}")

    payload = {"emails": emails, "files": files, "warnings": warnings}
    db.add_digest(user["id"], meeting["id"], "email_context", payload, provider_used="google", model_used="rest")
    return payload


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
                events = client.list_calendar_events(days_back=7, days_ahead=14)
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

        if any("drive" in s for s in scopes):
            try:
                docs = client.find_meet_notes(days=45, limit=20)
                for f in docs:
                    fid = str(f.get("id") or "")
                    if not fid:
                        continue
                    text = client.export_doc_text(fid)
                    name = str(f.get("name") or "Google Meet Note")
                    clean_title = re.sub(r"\s*-\s*Notes by Gemini.*$", "", name, flags=re.I).strip() or name
                    created_str = str(f.get("createdTime") or f.get("modifiedTime") or "")
                    mdate = created_str[:10] if len(created_str) >= 10 else dt.date.today().isoformat()
                    meeting = db.upsert_meeting(
                        user_id=user["id"],
                        external_id=f"gdrive-{fid}",
                        title=clean_title,
                        meeting_date=mdate,
                        source="google_meet",
                        drive_file_id=fid,
                        drive_url=str(f.get("webViewLink") or ""),
                        transcript_text=text[:120000],
                        raw_md=text[:120000],
                        meta={"drive_name": name, "owners": f.get("owners") or []},
                    )
                    notes_count += 1
                    if auto_analyze and not meeting.get("summary_md") and analyzed_count < 3:
                        try:
                            generate_meeting_analysis(db, ai, user, meeting)
                            analyzed_count += 1
                        except Exception as ai_exc:
                            warnings.append(f"AI analysis skipped for '{clean_title}': {ai_exc}")
            except Exception as exc:
                warnings.append(f"Drive sync warning: {exc}")

        result = {
            "calendar_events_synced": cal_count,
            "meet_notes_synced": notes_count,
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
