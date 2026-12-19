"""Adapter translating multi-tenant Neon Postgres rows into the exact JSON contract
expected by the Meetings web UI (src/saas/ui/index.html, ported from meetings/app.html).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import re
from collections import Counter
from typing import Any

from saas.db import Database
from saas.vault import get_current_vault


DEFAULT_CATEGORIES = ["Product", "Engineering", "Customer", "Operations", "Strategy", "Other"]
PROJECT_PALETTE = [
    "#b4593c", "#2d6a4f", "#3b6ea5", "#8a5a44", "#6d597a",
    "#b5838d", "#457b9d", "#c27c0e", "#52796f", "#9e2a2b",
]


def md_to_html(md: str) -> str:
    """Lightweight safe Markdown-to-HTML converter for meeting summaries, notes, and transcripts."""
    if not md:
        return ""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_ul = False
    in_ol = False

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def inline(s: str) -> str:
        s = html.escape(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", s)
        s = re.sub(
            r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
            r'<a href="\2" target="_blank" rel="noopener">\1</a>',
            s,
        )
        return s

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            close_lists()
            continue
        m_h = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_h:
            close_lists()
            out.append(f"<h4>{inline(m_h.group(2))}</h4>")
            continue
        m_ul = re.match(r"^[-*•]\s+(.+)$", stripped)
        if m_ul:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{inline(m_ul.group(1))}</li>")
            continue
        m_ol = re.match(r"^\d+\.\s+(.+)$", stripped)
        if m_ol:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{inline(m_ol.group(1))}</li>")
            continue
        if stripped.startswith("> "):
            close_lists()
            out.append(f"<blockquote>{inline(stripped[2:])}</blockquote>")
            continue
        close_lists()
        out.append(f"<p>{inline(stripped)}</p>")

    close_lists()
    return "\n".join(out)


def _hhmm(ts: str | None) -> str:
    if not ts:
        return ""
    m = re.search(r"T(\d{2}:\d{2})", str(ts))
    return m.group(1) if m else ""


def user_tz(settings: dict[str, Any] | None) -> dt.tzinfo:
    """The user's time zone (Settings → Time zone, set from the browser at setup); UTC if unknown."""
    name = str((settings or {}).get("timezone") or "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return dt.timezone.utc


def _as_dt(ts: Any) -> dt.datetime | None:
    if isinstance(ts, dt.datetime):
        d = ts
    else:
        try:
            d = dt.datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def is_all_day(start: Any, end: Any) -> bool:
    """Google all-day events are stored as UTC midnight to midnight."""
    s, e = _as_dt(start), _as_dt(end)
    if not s or s.astimezone(dt.timezone.utc).time() != dt.time(0, 0):
        return False
    return e is None or ((e - s).total_seconds() % 86400 == 0 and e > s)


def local_hhmm(ts: Any, tz: dt.tzinfo) -> str:
    d = _as_dt(ts)
    return f"{d.astimezone(tz):%H:%M}" if d else ""


def local_date(ts: Any, tz: dt.tzinfo) -> str:
    d = _as_dt(ts)
    return f"{d.astimezone(tz):%Y-%m-%d}" if d else _date_part(ts)


def _date_part(ts: str | None) -> str:
    if not ts:
        return ""
    return str(ts)[:10]


def _duration_min(start: str | None, end: str | None) -> int:
    if not start or not end:
        return 0
    try:
        s = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0, int((e - s).total_seconds() // 60))
    except Exception:
        return 0


def _clean_attendees(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for a in raw:
        if isinstance(a, dict):
            name = str(a.get("name") or a.get("displayName") or a.get("email") or "").strip()
        else:
            name = str(a or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


PROJECT_STATUSES = ("on_track", "at_risk", "blocked", "unknown", "done")
PROJECT_STAGES = ("idea", "discovery", "planning", "build", "testing", "live", "paused")


def _manual_value(manual: dict[str, Any], field: str) -> Any:
    """A manual override is stored as {"value": x} (or, in older rows, as x itself)."""
    v = manual.get(field)
    return v.get("value") if isinstance(v, dict) else v


def build_projects_payload(
    db: Database,
    user: dict[str, Any],
    meetings_rows: list[dict[str, Any]] | None = None,
    events_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    uid = user["id"]
    settings = user.get("settings") or {}
    proj_rows = db.list_projects(uid)
    mp_rows = db.list_meeting_projects(uid)

    by_proj_meetings: dict[str, list[str]] = {}
    for mp in mp_rows:
        by_proj_meetings.setdefault(mp["project_id"], []).append(mp["meeting_id"])

    custom_cats = list(settings.get("categories") or [])
    categories = list(dict.fromkeys([*custom_cats, *DEFAULT_CATEGORIES]))

    out_projects: list[dict[str, Any]] = []
    for p in proj_rows:
        summ = p.get("summary") if isinstance(p.get("summary"), dict) else {}
        if summ.get("archived"):
            continue
        manual = dict(summ.get("manual") or {})
        cat = manual.get("category", {}).get("value") if isinstance(manual.get("category"), dict) else manual.get("category")
        if not cat:
            cat = summ.get("category") or "Other"
        if cat not in categories:
            categories.append(cat)
        color = p.get("color") or summ.get("color") or "#b4593c"
        pinned = bool(summ.get("pinned") or manual.get("pinned"))
        if pinned:
            manual["pinned"] = True
        brief_text = summ.get("brief") or ""
        status = _manual_value(manual, "status") or summ.get("status") or p.get("status")
        if status not in PROJECT_STATUSES:
            status = "unknown"  # the DB default 'active' isn't a dashboard status; show "Unknown" like the local app
        stage = _manual_value(manual, "stage") or summ.get("stage")
        if stage not in PROJECT_STAGES:
            stage = "discovery"  # the local app's default for a project the AI hasn't classified yet
        out_projects.append({
            "id": p["id"],
            "slug": p["slug"],
            "name": p["name"],
            "user_name": p["name"],
            "user_created": True,
            "ai_name": p["name"],
            "summary": p.get("description") or summ.get("summary") or "",
            "description": p.get("description") or "",
            "color": color,
            "status": status,
            "stage": stage,
            "lead": str(_manual_value(manual, "lead") or summ.get("lead") or ""),
            "category": cat,
            "meetings": by_proj_meetings.get(p["id"], []),
            "aliases": list(summ.get("aliases") or []),
            "keywords": list(summ.get("keywords") or []),
            "manual": manual,
            "brief": {"text": brief_text, "updated_at": p.get("updated_at")} if brief_text else None,
            "chat_spaces": [],
            "portfolio": [],
            "context": None,
            "open_actions": int(p.get("open_actions") or 0),
        })

    event_projects = dict(settings.get("event_projects") or {})
    return {
        "projects": out_projects,
        "categories": categories,
        "groups": custom_cats or categories[:5],
        "event_projects": event_projects,
        "job": "",
    }


def build_api_data(
    db: Database,
    user: dict[str, Any],
    *,
    google_info: dict[str, Any],
    ai_providers: list[dict[str, Any]],
) -> dict[str, Any]:
    uid = user["id"]
    settings = user.get("settings") or {}
    tz = user_tz(settings)

    def _ev_date(e: dict[str, Any]) -> str:
        st = e.get("start_time")
        return _date_part(st) if is_all_day(st, e.get("end_time")) else local_date(st, tz)
    me = (user.get("name") or user.get("email") or "").strip()

    meetings_rows = db.list_meetings(uid, limit=250)
    actions_rows = db.list_actions(uid, include_done=True)
    events_rows = db.list_all_calendar_events(uid)
    digests_by_meeting = db.list_all_latest_digests(uid)
    links_rows = db.list_meeting_links(uid)
    ann_rows = db.list_annotations(uid)
    jobs_rows = db.list_jobs(uid, limit=30)
    # per-meeting background jobs ("context:<enrich|attachments>:<meeting id>"); a run older than 10 min is stale
    _stale = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)

    def _fresh(j: dict[str, Any]) -> bool:
        try:
            t = dt.datetime.fromisoformat(str(j.get("started_at") or j.get("created_at")))
            return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)) >= _stale
        except (TypeError, ValueError):
            return False

    ctx_running = {tuple(str(j.get("job_type"))[8:].split(":", 1)) for j in jobs_rows
                   if str(j.get("job_type") or "").startswith("context:") and j.get("status") == "running" and _fresh(j)}

    # Index actions by meeting_id and separate custom/manual standalone actions
    actions_by_meeting: dict[str, list[dict[str, Any]]] = {}
    custom_actions: list[dict[str, Any]] = []
    action_state: dict[str, bool] = {}
    action_done_at: dict[str, str] = {}
    pins: list[str] = []

    for a in actions_rows:
        akey = a["action_key"]
        if a.get("done"):
            action_state[akey] = True
            if a.get("done_at"):
                action_done_at[akey] = a["done_at"]
        else:
            action_state[akey] = False
        if a.get("pinned"):
            pins.append(akey)

        if a.get("meeting_id"):
            actions_by_meeting.setdefault(a["meeting_id"], []).append({
                "id": a["id"],
                "key": akey,
                "task": a["text"],
                "owner": a.get("owner") or "",
                "due": a.get("due_date") or "",
                "done": bool(a.get("done")),
                "ai": a.get("source") != "manual",
                "priority": a.get("priority") or "normal",
            })
        else:
            # Parse optional topic prefix stored in priority or metadata if any
            meta_topic = ""
            priority = a.get("priority") or "normal"
            if priority.startswith("topic:"):
                meta_topic = priority[6:]
            custom_actions.append({
                "id": a["id"],
                "key": akey,
                "task": a["text"],
                "owner": a.get("owner") or "",
                "due": a.get("due_date") or "",
                "done": bool(a.get("done")),
                "topic": meta_topic,
                "parent_id": "",
                "note": "",
                "ts": a.get("created_at") or "",
            })

    # Build meeting links adjacency
    meeting_by_id = {m["id"]: m for m in meetings_rows}
    links_by_meeting: dict[str, list[dict[str, Any]]] = {}
    for lk in links_rows:
        s_id, t_id = lk["source_meeting_id"], lk["target_meeting_id"]
        if s_id in meeting_by_id and t_id in meeting_by_id:
            tm = meeting_by_id[t_id]
            sm = meeting_by_id[s_id]
            links_by_meeting.setdefault(s_id, []).append({
                "kind": "note", "id": t_id, "title": tm["title"], "date": _date_part(tm["meeting_date"]), "reason": lk.get("reason") or "",
            })
            links_by_meeting.setdefault(t_id, []).append({
                "kind": "note", "id": s_id, "title": sm["title"], "date": _date_part(sm["meeting_date"]), "reason": lk.get("reason") or "",
            })

    # Build meetings list in chronological order (oldest -> newest, as app.html expects)
    cal_by_key = {(_ev_date(e), _norm(e.get("title", ""))): e for e in events_rows}
    meetings: list[dict[str, Any]] = []
    all_decisions: list[dict[str, Any]] = []
    people_counts: Counter[str] = Counter()

    for m in sorted(meetings_rows, key=lambda x: (_date_part(x.get("meeting_date")), local_hhmm(x.get("start_time"), tz))):
        mid = m["id"]
        mdate = _date_part(m.get("meeting_date"))
        people = _clean_attendees(m.get("attendees"))
        for p in people:
            people_counts[p] += 1

        mdigests = digests_by_meeting.get(mid, {})
        analysis = (mdigests.get("analysis") or {}).get("data") or {}
        gdig = mdigests.get("google_context") or mdigests.get("email_context") or {}
        gctx = gdig.get("data") or None
        context_obj = None
        if gctx and "threads" in gctx:          # saas.meeting_context: already in the dashboard's shape
            context_obj = {**gctx, "meeting_id": m["id"], "generated_at": gctx.get("generated_at") or gdig.get("created_at"),
                           "provider": gdig.get("provider_used") or ""}
        elif gctx:                              # older digests: {"emails": [...], "files"/"drive_files": [...]}
            threads = [{"subject": em.get("subject") or "(no subject)", "from": em.get("from") or "", "date": em.get("date") or "",
                        "why": em.get("snippet") or "", "url": em.get("url") or "", "kind": "fyi", "attachments": []}
                       for em in gctx.get("emails") or []]
            docs = [{"title": df.get("name") or "Drive file", "url": df.get("webViewLink") or df.get("url") or "",
                     "modified": str(df.get("modifiedTime") or "")[:10].replace("-", "/"), "mime": df.get("mimeType") or "", "why": ""}
                    for df in (gctx.get("files") or gctx.get("drive_files") or [])]
            if threads or docs:
                context_obj = {"meeting_id": m["id"], "threads": threads, "docs": docs, "context": [], "open_asks": [],
                               "generated_at": gdig.get("created_at")}

        decs = list(m.get("decisions") or analysis.get("decisions") or [])
        tldr = None
        if analysis or m.get("summary_md"):
            headline = analysis.get("headline") or ""
            points = list(analysis.get("key_points") or [])
            if headline or points or decs:
                tldr = {
                    "headline": headline,
                    "points": points,
                    "decisions": decs,
                    "provider": (mdigests.get("analysis") or {}).get("provider_used") or "claude",
                    "generated_at": (mdigests.get("analysis") or {}).get("created_at") or m.get("updated_at"),
                }

        for idx, dec_text in enumerate(decs):
            if isinstance(dec_text, str) and dec_text.strip():
                did = f"dec:{mid[:8]}:{idx}"
                all_decisions.append({
                    "id": did,
                    "title": dec_text.strip(),
                    "status": "decided",
                    "date": mdate,
                    "meeting_id": mid,
                    "meeting_title": m["title"],
                    "stakeholder": people[0] if people else me,
                    "sources": [{"kind": "note", "id": mid, "title": m["title"], "date": mdate}],
                })

        m_actions = actions_by_meeting.get(mid, [])
        for act in m_actions:
            if act.get("owner"):
                people_counts[act["owner"]] += 2

        summary_html = md_to_html(m.get("summary_md") or "")
        src_label = {"google_drive": "Google Meet notes", "upload": "Uploaded transcript", "manual": "Pasted note", "demo": "Demo note"}.get(m.get("source") or "", m.get("source") or "Note")

        meetings.append({
            "id": mid,
            "title": m.get("title") or "Untitled meeting",
            "date": mdate,
            "start": local_hhmm(m.get("start_time"), tz),
            "end": local_hhmm(m.get("end_time"), tz),
            "duration": _duration_min(m.get("start_time"), m.get("end_time")),
            "people": people,
            "reviewed": bool(m.get("reviewed")),
            "file": (m.get("meta") or {}).get("filename") or "",
            "summary_html": summary_html,
            "fallback": None,
            "actions": m_actions,
            "has_notes": bool(m.get("raw_md")),
            "has_transcript": bool(m.get("transcript_text")),
            "context": context_obj,
            "source": m.get("source") or "",
            "sources": [{"id": mid, "label": src_label, "source": m.get("source") or "", "summary_html": summary_html}],
            "aliases": [],
            "jobs": {k: "running" if (k, str(m["id"])) in ctx_running else "" for k in ("actions", "dedupe", "enrich", "attachments", "research", "jira", "meeting", "combine")},
            "jira": None,
            "research": None,
            "tldr": tldr,
            # not on the calendar: no linked event and no event that day with the same title
            "adhoc": not m.get("calendar_event_id") and (mdate, _norm(m.get("title", ""))) not in cal_by_key and m.get("source") != "demo",
            "links": links_by_meeting.get(mid, []),
            "series_title": "",
        })

    # Build calendar events list
    events: list[dict[str, Any]] = []
    meeting_by_key = {(_date_part(m.get("meeting_date")), _norm(m.get("title", ""))): m for m in meetings_rows}
    meeting_by_event = {str(m["calendar_event_id"]): m for m in meetings_rows if m.get("calendar_event_id")}
    for e in events_rows:
        edate = _ev_date(e)
        allday = is_all_day(e.get("start_time"), e.get("end_time"))
        epeople = _clean_attendees(e.get("attendees"))
        for p in epeople:
            people_counts[p] += 1
        matched = meeting_by_event.get(str(e["id"])) or meeting_by_key.get((edate, _norm(e.get("title", ""))))
        pb = e.get("prep_brief") if isinstance(e.get("prep_brief"), dict) and e.get("prep_brief") else None
        brief_obj = None
        if pb:
            brief_obj = {
                "headline": pb.get("summary") or pb.get("headline") or "",
                "summary": pb.get("summary") or "",
                "context": pb.get("context") or pb.get("talking_points") or [],
                "talking_points": pb.get("talking_points") or [],
                "open_actions": pb.get("open_actions") or [],
                "questions": pb.get("questions") or [],
                "risks": pb.get("risks") or [],
                "generated_at": e.get("prep_updated_at") or e.get("synced_at"),
            }
        events.append({
            "id": e["id"],
            "title": e.get("title") or "Untitled event",
            "date": edate,
            "start": "" if allday else local_hhmm(e.get("start_time"), tz),
            "end": "" if allday else local_hhmm(e.get("end_time"), tz),
            "all_day": allday,
            "people": epeople,
            "join": e.get("hangout_link") or "",
            "html_link": e.get("html_link") or "",
            "description": e.get("description") or "",
            "context": None,
            "prep": "",
            "brief": brief_obj,
            "research": None,
            "jira": None,
            "recording": bool(matched),
            "session_id": matched["id"] if matched else None,
            "links": [],
            "series_title": "",
        })

    # People registry
    people_list = [
        {"name": name, "n": count, "aliases": [name.lower(), name.split()[0].lower()]}
        for name, count in people_counts.most_common(120)
    ]

    # Annotations
    annotations = [
        {
            "id": a["id"],
            "meeting_id": a["meeting_id"],
            "quote": a.get("quote") or "",
            "note": a.get("note") or "",
            "tag": a.get("tag") or "",
            "where": a.get("where_loc") or "",
            "ts": a.get("created_at") or "",
        }
        for a in ann_rows
    ]

    # Projects
    projects_payload = build_projects_payload(db, user, meetings_rows, events_rows)

    # Refresh state from latest sync_job
    running_job = next((j for j in jobs_rows if j.get("status") == "running" and not str(j.get("job_type") or "").startswith("context:")), None)
    last_job = jobs_rows[0] if jobs_rows else None
    refresh_state = {
        "running": bool(running_job),
        "step": running_job.get("message") if running_job else "",
        "last": (last_job or {}).get("finished_at") or (last_job or {}).get("created_at"),
    }

    # Version hash so polling knows when data changed
    sig_src = json.dumps({
        "m": [(m["id"], m.get("updated_at")) for m in meetings_rows[:30]],
        "a": [(a["id"], a.get("done"), a.get("pinned"), a.get("updated_at")) for a in actions_rows[:50]],
        "p": [(p["id"], p.get("updated_at")) for p in projects_payload["projects"]],
        "e": len(events),
        "ann": len(annotations),
        "ref": refresh_state["running"],
    }, sort_keys=True)
    ver = hashlib.sha1(sig_src.encode()).hexdigest()[:12]

    decision_state = dict(settings.get("decision_state") or {})

    # Synthesize daily rollups (D.days) from meetings per date
    days_map: dict[str, dict[str, Any]] = {}
    by_day: dict[str, list[dict[str, Any]]] = {}
    for m in meetings:
        by_day.setdefault(m["date"], []).append(m)
    for day_str, day_ms in by_day.items():
        points: list[str] = []
        for m in day_ms:
            hl = (m.get("tldr") or {}).get("headline") or m["title"]
            points.append(hl)
        days_map[day_str] = {
            "headline": f"{len(day_ms)} meeting{'s' if len(day_ms) != 1 else ''}: " + ", ".join(m["title"] for m in day_ms[:3]),
            "summary": " · ".join(points[:4]),
            "points": points[:6],
            "generated_at": day_ms[-1].get("tldr", {}).get("generated_at") if day_ms[-1].get("tldr") else None,
        }

    # Synthesize weekly brief (D.weekly) from recent meetings, projects, and open actions
    today_dt = dt.date.today()
    win_start = (today_dt - dt.timedelta(days=6)).isoformat()
    recent_ms = [m for m in meetings if m["date"] >= win_start] or meetings[-5:]
    me_first = (me.split()[0].lower() if me else "")
    needs_me = [
        f"{a['task']}" + (f" ({m['title']})" if m.get("title") else "")
        for m in recent_ms
        for a in m.get("actions") or []
        if not a.get("done") and (not me_first or me_first in (a.get("owner") or "").lower())
    ][:8]
    workstreams = [
        {
            "name": p["name"],
            "status": p.get("status") or "unknown",
            "summary": p.get("summary") or p.get("description") or f"{len(p.get('meetings') or [])} meetings",
        }
        for p in projects_payload["projects"][:6]
    ]
    weekly_obj = None
    if recent_ms:
        weekly_obj = {
            "headline": f"{len(recent_ms)} meeting{'s' if len(recent_ms) != 1 else ''} · {len(all_decisions)} decision{'s' if len(all_decisions) != 1 else ''} · {len(needs_me)} open action{'s' if len(needs_me) != 1 else ''} for you",
            "summary": " ".join((m.get("tldr") or {}).get("headline") or m["title"] for m in recent_ms[:3]),
            "workstreams": workstreams,
            "needs_me": needs_me,
            "risks": [],
            "wins": [d["title"] for d in all_decisions[:4]],
            "date": today_dt.isoformat(),
            "window_start": win_start,
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "provider": "claude",
        }

    return {
        "version": ver,
        "today": today_dt.isoformat(),
        "me": me,
        "anarlog": False,
        "people": people_list,
        "meetings": meetings,
        "days": days_map,
        "events": events,
        "calendar_info": {
            "connected": bool(google_info.get("connected")),
            "count": len(events),
            "synced_at": refresh_state["last"],
        },
        "action_groups": [],
        "action_state": action_state,
        "action_done_at": action_done_at,
        "refresh": refresh_state,
        "annotations": annotations,
        "stack_links": None,
        "attention": [],
        "jobs_all": {"actions_all": "", "projects": "", "decisions": ""},
        "custom_actions": custom_actions,
        "pins": pins,
        "max_pins": 5,
        "decision_state": decision_state,
        "decisions": {
            "decisions": all_decisions,
            "dependencies": [],
            "generated_at": (meetings[-1].get("tldr") or {}).get("generated_at") if meetings else None,
            "provider": "claude",
        } if all_decisions else None,
        "mcp": {"url": "/mcp", "config": "Neon PostgreSQL (Cloud)"},
        "net": {"online": True, "changed": None, "catchup": False, "queued": []},
        "projects": projects_payload,
        "weekly": weekly_obj,
        "saas": {
            "user": {
                "id": user["id"],
                "email": user["email"],
                "name": user.get("name") or "",
                "avatar_url": user.get("avatar_url") or "",
                "settings": settings,
            },
            "google": google_info,
            "ai_providers": ai_providers,
            "ai_ready": any(p.get("configured") for p in ai_providers),
            "vault": {
                "active": (v := get_current_vault()) is not None,
                "strict_zero_trust": bool(settings.get("zk_strict") and settings.get("zk_vault_envelope")),
                "algorithm": "AES-256-GCM",
                "custody": v.custody if v else "none",
                "fingerprint": v.fingerprint if v else str((settings.get("zk_vault_envelope") or {}).get("fingerprint") or ""),
                "stats": db.vault_encryption_stats(uid) if hasattr(db, "vault_encryption_stats") else {"total_rows": 0, "encrypted_rows": 0, "plaintext_rows": 0},
            },
        },
    }
