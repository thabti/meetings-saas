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


def thread_url(thread_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


def thread_id_from_url(url: str) -> str:
    """The Gmail thread/message id at the end of a mail.google.com link ('' if none)."""
    m = re.search(r"mail\.google\.com/mail/u/\d+/?#[\w-]+/(?:[\w-]+/)*([A-Za-z0-9]{10,})\s*$", url or "")
    return m.group(1) if m else ""


def _b64(data: str) -> bytes:
    import base64
    data = data.replace("-", "+").replace("_", "/")
    return base64.b64decode(data + "=" * (-len(data) % 4))


def _walk_parts(part: dict[str, Any]):
    yield part
    for p in part.get("parts") or []:
        yield from _walk_parts(p)


def html_to_text(html_text: str) -> str:
    import html as _html
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", html_text)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>|</h\d>", "\n", t)
    t = re.sub(r"(?i)<a\s[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", lambda m: f"{m.group(2)} {m.group(1)}" if m.group(1).startswith("http") else m.group(2), t)
    t = _html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n[ \t]*\n[\s]*", "\n\n", re.sub(r"[ \t\xa0]+", " ", t)).strip()


def parse_gmail_message(msg: dict[str, Any]) -> dict[str, Any]:
    """One Gmail API message (format=full) -> {id, from, to, cc, date, subject, body, url, attachments}."""
    payload = msg.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or [] if isinstance(h, dict) and h.get("name")}
    plain, html_body, atts = "", "", []
    for p in _walk_parts(payload):
        mime = str(p.get("mimeType") or "")
        body = p.get("body") or {}
        if p.get("filename"):
            atts.append({"filename": p["filename"], "mime": mime, "mimeType": mime, "size_bytes": int(body.get("size") or 0),
                         "size": _human_size(int(body.get("size") or 0)), "part_id": str(p.get("partId") or ""),
                         "message_id": msg.get("id") or ""})
        elif mime == "text/plain" and body.get("data") and not plain:
            plain = _b64(body["data"]).decode("utf-8", "replace")
        elif mime == "text/html" and body.get("data") and not html_body:
            html_body = _b64(body["data"]).decode("utf-8", "replace")
    text = plain or (html_to_text(html_body) if html_body else msg.get("snippet") or "")
    return {
        "id": msg.get("id") or "",
        "thread_id": msg.get("threadId") or "",
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "cc": headers.get("cc", ""),
        "date": headers.get("date", ""),
        "subject": headers.get("subject", ""),
        "snippet": msg.get("snippet") or "",
        "body": text[:60000],
        "url": thread_url(msg.get("threadId") or msg.get("id") or ""),
        "attachments": atts,
    }


def _human_size(n: int) -> str:
    return "" if not n else f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, round(n / 1e3))} KB"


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
        max_results: int = 1000,
        calendar_id: str = "primary",
    ) -> list[dict[str, Any]]:
        now = dt.datetime.now(dt.timezone.utc)
        time_min = (now - dt.timedelta(days=days_back)).isoformat()
        time_max = (now + dt.timedelta(days=days_ahead)).isoformat()
        items: list[dict[str, Any]] = []
        token = ""
        for _ in range(10):   # every page (250 each), not just the first
            params = {"timeMin": time_min, "timeMax": time_max, "singleEvents": "true", "orderBy": "startTime",
                      "maxResults": min(250, max_results)}
            if token:
                params["pageToken"] = token
            data = self._get(f"{CALENDAR_API}/calendars/{calendar_id}/events", params=params)
            items.extend(data.get("items") or [])
            token = data.get("nextPageToken") or ""
            if not token or len(items) >= max_results:
                break
        events: list[dict[str, Any]] = []
        for item in items[:max_results]:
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

    def find_meet_notes(self, days: int = 45, limit: int = 400) -> list[dict[str, Any]]:
        """Every Meet notes / transcript doc changed in the last `days`, newest first, across all pages (like the
        desktop app: 100 per page). Shortcuts are resolved to the doc they point at; duplicates removed."""
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        q = (
            "trashed = false and modifiedTime >= '" + since + "' "
            "and (mimeType = 'application/vnd.google-apps.document' or mimeType = 'application/vnd.google-apps.shortcut') "
            "and (name contains 'Notes by Gemini' or name contains 'Meeting notes' or name contains 'Transcript')"
        )
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        token = ""
        for _ in range(20):
            params = {
                "q": q,
                "orderBy": "modifiedTime desc",
                "pageSize": 100,
                "fields": "nextPageToken,files(id,name,mimeType,createdTime,modifiedTime,webViewLink,"
                          "shortcutDetails(targetId,targetMimeType),owners(displayName,emailAddress))",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "corpora": "allDrives",
            }
            if token:
                params["pageToken"] = token
            data = self._get(f"{DRIVE_API}/files", params=params)
            for f in data.get("files") or []:
                sc = f.get("shortcutDetails") or {}
                if f.get("mimeType") == "application/vnd.google-apps.shortcut":
                    if sc.get("targetMimeType") != "application/vnd.google-apps.document" or not sc.get("targetId"):
                        continue
                    f = {**f, "id": sc["targetId"], "webViewLink": f"https://docs.google.com/document/d/{sc['targetId']}/edit"}
                if f["id"] in seen:
                    continue
                seen.add(f["id"])
                out.append(f)
            token = data.get("nextPageToken") or ""
            if not token or len(out) >= limit:
                break
        return out[:limit]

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
                "url": thread_url(detail.get("threadId") or mid),
            })
        return out

    def search_thread_ids(self, query: str, limit: int = 8) -> list[str]:
        """Thread ids for a Gmail search (newest first, unique)."""
        q = query.strip()
        if not q:
            return []
        listing = self._get(f"{GMAIL_API}/threads", params={"q": q, "maxResults": limit})
        return [t["id"] for t in (listing.get("threads") or []) if t.get("id")][:limit]

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        """A whole Gmail thread, read-only: every message with headers, plain-text body and attachment list."""
        data = self._get(f"{GMAIL_API}/threads/{thread_id}", params={"format": "full"})
        messages = [parse_gmail_message(m) for m in data.get("messages") or []]
        return {
            "thread_id": data.get("id") or thread_id,
            "subject": next((m["subject"] for m in messages if m["subject"]), "(no subject)"),
            "thread_url": thread_url(data.get("id") or thread_id),
            "messages": messages,
        }

    def get_attachment(self, message_id: str, part_id: str) -> tuple[bytes, str, str]:
        """(bytes, filename, mime) of one attachment. Looked up by partId, which (unlike attachmentId) is stable."""
        msg = self._get(f"{GMAIL_API}/messages/{message_id}", params={"format": "full"})
        part = next((p for p in _walk_parts(msg.get("payload") or {}) if str(p.get("partId")) == str(part_id)), None)
        if not part:
            raise GoogleAPIError("Attachment not found in this email")
        body = part.get("body") or {}
        raw = body.get("data")
        if not raw and body.get("attachmentId"):
            raw = self._get(f"{GMAIL_API}/messages/{message_id}/attachments/{body['attachmentId']}").get("data")
        return _b64(raw or ""), str(part.get("filename") or "attachment"), str(part.get("mimeType") or "application/octet-stream")

    # ---------- Drive files ----------

    def drive_file(self, file_id: str) -> dict[str, Any]:
        return self._get(
            f"{DRIVE_API}/files/{file_id}",
            params={"fields": "id,name,mimeType,size,modifiedTime,webViewLink,owners(displayName,emailAddress)",
                    "supportsAllDrives": "true"},
        )

    def drive_bytes(self, file_id: str, mime: str, max_bytes: int = 15_000_000) -> tuple[bytes, str]:
        """(content, mime) of a Drive file. Google Docs/Sheets/Slides are exported (text, CSV, text); other files downloaded."""
        export = {
            "application/vnd.google-apps.document": "text/plain",
            "application/vnd.google-apps.spreadsheet": "text/csv",
            "application/vnd.google-apps.presentation": "text/plain",
        }.get(mime)
        if mime.startswith("application/vnd.google-apps.") and not export:
            return b"", mime
        url = f"{DRIVE_API}/files/{file_id}/export" if export else f"{DRIVE_API}/files/{file_id}"
        params = {"mimeType": export} if export else {"alt": "media", "supportsAllDrives": "true"}
        with httpx.stream("GET", url, headers={"Authorization": f"Bearer {self.access_token}"}, params=params,
                          timeout=self.timeout) as resp:
            if resp.status_code >= 400:
                raise GoogleAPIError(f"Drive download failed ({resp.status_code})")
            buf = bytearray()
            for chunk in resp.iter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise GoogleAPIError("File too large to read")
        return bytes(buf), export or mime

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
