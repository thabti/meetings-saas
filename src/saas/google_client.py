"""Direct Google Workspace REST API client (Calendar, Drive, Gmail, Docs, Tasks) using per-user OAuth tokens."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

import httpx


CALENDAR_API = "https://www.googleapis.com/calendar/v3"
DRIVE_API = "https://www.googleapis.com/drive/v3"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
TASKS_API = "https://tasks.googleapis.com/tasks/v1"


class GoogleAPIError(RuntimeError):
    """Raised when a Google Workspace REST call fails."""


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    v = value.strip()
    if len(v) == 10 and v[4] == "-" and v[7] == "-":
        return dt.datetime.fromisoformat(v + "T00:00:00+00:00")
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(v)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


class GoogleWorkspaceClient:
    """Per-user authenticated Google Workspace REST client."""

    def __init__(self, access_token: str, timeout: float = 25.0):
        self.access_token = access_token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}", "Accept": "application/json"}

    def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = httpx.get(url, headers=self._headers(), params=params, timeout=self.timeout)
        if resp.status_code in (401, 403):
            raise GoogleAPIError(f"Google permission/auth error ({resp.status_code}): {resp.text[:250]}")
        if resp.status_code >= 400:
            raise GoogleAPIError(f"Google API error ({resp.status_code}): {resp.text[:250]}")
        return resp.json()

    # ---------- Calendar ----------

    def list_calendar_events(
        self,
        days_back: int = 7,
        days_ahead: int = 14,
        max_results: int = 60,
        calendar_id: str = "primary",
    ) -> list[dict[str, Any]]:
        now = dt.datetime.now(dt.timezone.utc)
        time_min = (now - dt.timedelta(days=days_back)).isoformat()
        time_max = (now + dt.timedelta(days=days_ahead)).isoformat()
        data = self._get(
            f"{CALENDAR_API}/calendars/{calendar_id}/events",
            params={
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": max_results,
            },
        )
        events: list[dict[str, Any]] = []
        for item in data.get("items") or []:
            if item.get("status") == "cancelled":
                continue
            start_obj = item.get("start") or {}
            end_obj = item.get("end") or {}
            start_dt = _parse_iso(start_obj.get("dateTime") or start_obj.get("date"))
            end_dt = _parse_iso(end_obj.get("dateTime") or end_obj.get("date"))
            if not start_dt:
                continue
            attendees = []
            for att in item.get("attendees") or []:
                attendees.append({
                    "email": att.get("email") or "",
                    "name": att.get("displayName") or (att.get("email") or "").split("@")[0],
                    "status": att.get("responseStatus") or "",
                    "self": bool(att.get("self")),
                })
            hangout = item.get("hangoutLink") or ""
            if not hangout:
                for ep in (item.get("conferenceData") or {}).get("entryPoints") or []:
                    if ep.get("entryPointType") == "video" and ep.get("uri"):
                        hangout = ep["uri"]
                        break
            events.append({
                "google_event_id": str(item.get("id") or ""),
                "title": str(item.get("summary") or "Untitled event"),
                "start_time": start_dt,
                "end_time": end_dt,
                "attendees": attendees,
                "hangout_link": hangout,
                "html_link": str(item.get("htmlLink") or ""),
                "description": str(item.get("description") or ""),
                "raw": {
                    "organizer": item.get("organizer"),
                    "location": item.get("location"),
                    "attachments": item.get("attachments") or [],
                },
            })
        return events

    # ---------- Drive (Google Meet "Notes by Gemini" & Docs) ----------

    def find_meet_notes(self, days: int = 45, limit: int = 25) -> list[dict[str, Any]]:
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        q = (
            "trashed = false and mimeType = 'application/vnd.google-apps.document' "
            f"and modifiedTime >= '{since}' "
            "and (name contains 'Notes by Gemini' or name contains 'Meeting notes' or name contains 'Transcript')"
        )
        data = self._get(
            f"{DRIVE_API}/files",
            params={
                "q": q,
                "orderBy": "modifiedTime desc",
                "pageSize": limit,
                "fields": "files(id,name,createdTime,modifiedTime,webViewLink,owners(displayName,emailAddress))",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        return list(data.get("files") or [])

    def export_doc_text(self, file_id: str) -> str:
        resp = httpx.get(
            f"{DRIVE_API}/files/{file_id}/export",
            headers=self._headers(),
            params={"mimeType": "text/plain"},
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise GoogleAPIError(f"Drive export failed ({resp.status_code}): {resp.text[:200]}")
        return resp.text

    def search_drive_files(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        safe_q = re.sub(r"['\\\n\r]", " ", query).strip()[:120]
        if not safe_q:
            return []
        data = self._get(
            f"{DRIVE_API}/files",
            params={
                "q": f"trashed = false and fullText contains '{safe_q}'",
                "orderBy": "modifiedTime desc",
                "pageSize": limit,
                "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        return list(data.get("files") or [])

    # ---------- Gmail ----------

    def search_emails(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []
        listing = self._get(f"{GMAIL_API}/messages", params={"q": q, "maxResults": limit})
        out: list[dict[str, Any]] = []
        for msg in (listing.get("messages") or [])[:limit]:
            mid = msg.get("id")
            if not mid:
                continue
            detail = self._get(
                f"{GMAIL_API}/messages/{mid}",
                params={"format": "metadata", "metadataHeaders": ["Subject", "From", "To", "Date"]},
            )
            headers = {
                h["name"].lower(): h["value"]
                for h in (detail.get("payload") or {}).get("headers") or []
                if isinstance(h, dict) and h.get("name")
            }
            out.append({
                "id": mid,
                "thread_id": detail.get("threadId") or "",
                "subject": headers.get("subject") or "(no subject)",
                "from": headers.get("from") or "",
                "to": headers.get("to") or "",
                "date": headers.get("date") or "",
                "snippet": detail.get("snippet") or "",
                "url": f"https://mail.google.com/mail/u/0/#inbox/{detail.get('threadId') or mid}",
            })
        return out

    # ---------- Tasks ----------

    def list_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        lists_data = self._get(f"{TASKS_API}/users/@me/lists", params={"maxResults": 5})
        tasks: list[dict[str, Any]] = []
        for tl in (lists_data.get("items") or [])[:3]:
            tl_id = tl.get("id")
            if not tl_id:
                continue
            items = self._get(
                f"{TASKS_API}/lists/{tl_id}/tasks",
                params={"showCompleted": "false", "maxResults": limit},
            )
            for t in items.get("items") or []:
                tasks.append({
                    "id": t.get("id") or "",
                    "list": tl.get("title") or "Tasks",
                    "title": t.get("title") or "",
                    "notes": t.get("notes") or "",
                    "due": t.get("due") or "",
                })
        return tasks[:limit]
