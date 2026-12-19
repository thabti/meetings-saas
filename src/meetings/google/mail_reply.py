#!/usr/bin/env python3
"""Save a reply (or reply-all) to an email as a Gmail DRAFT in the same thread, for the user to review and send in
Gmail. Claude may only use Gmail create_draft: nothing is ever sent from here.

Usage: meetings mail_reply.py <request id>    (the dashboard writes Digests/mail_drafts/<id>.request.json first)
Saves a NEW file Digests/mail_drafts/<id>__<time>.json with the draft's link (or the error).
"""
import datetime as dt
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import failures  # noqa: E402
from meetings.core import jobs  # noqa: E402

SUB = "mail_drafts"
TOOLS = ["mcp__claude_ai_Gmail__create_draft"]
EMAIL = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[A-Za-z]{2,}$")
SCHEMA = {"type": "object", "required": ["ok"], "properties": {
    "ok": {"type": "boolean"}, "draft_id": {"type": "string"}, "thread_id": {"type": "string"},
    "view_url": {"type": "string"}, "error": {"type": "string"}}}

PROMPT = """Create ONE Gmail draft by calling create_draft exactly once with exactly these arguments (JSON). Do not change,
shorten, translate or add to any field. Do not call any other tool. Never send anything.

{args}

Then return: ok (true if the draft was created), draft_id, thread_id and view_url as create_draft returned them;
error = the reason if it failed."""


def message_id(url):
    """Gmail API message id (hex) from a message link (...#all/thread-f:N|msg-f:M), or ''."""
    m = re.search(r"msg-f:(\d+)", url or "")
    return format(int(m.group(1)), "x") if m else ""


def clean(addrs):
    out = []
    for a in addrs or []:
        a = str(a).strip().lower()
        if EMAIL.match(a) and a not in out:
            out.append(a)
    return out[:40]


def args_for(req):
    """The create_draft arguments for a request (validated; the body is the user's text, sent as plain text)."""
    to, cc = clean(req.get("to")), [a for a in clean(req.get("cc")) if a not in clean(req.get("to"))]
    if not to:
        raise ValueError("no valid recipient")
    body = str(req.get("body") or "").strip()
    if not body:
        raise ValueError("empty reply")
    subject = str(req.get("subject") or "").strip()
    if subject and not re.match(r"(?i)^re:", subject):
        subject = "Re: " + subject
    a = {"to": to, "cc": cc, "subject": subject[:300], "body": body[:20000], "includeSignature": True}
    mid = message_id(req.get("message_url"))
    if mid:
        a["replyToMessageId"] = mid   # keeps the draft in the thread
    return a


def run(rid):
    with open(os.path.join(jobs.DIGESTS, SUB, f"{rid}.request.json"), encoding="utf-8") as f:
        req = json.load(f)
    now = dt.datetime.now().astimezone()
    out = {"rid": rid, "reply_all": bool(req.get("reply_all")), "generated_at": now.isoformat(timespec="seconds")}
    try:
        a = args_for(req)
        data, _ = jobs.claude_json(PROMPT.format(args=json.dumps(a, ensure_ascii=False, indent=1)), SCHEMA, tools=TOOLS,
                                   model=os.environ.get("MAIL_MODEL", "haiku"), timeout=300)
        out.update(ok=bool(data.get("ok")), draft_id=str(data.get("draft_id") or ""), thread_id=str(data.get("thread_id") or ""),
                   view_url=jobs.safe_url(data.get("view_url")), error=str(data.get("error") or "")[:300],
                   to=a["to"], cc=a["cc"])
    except (ValueError, RuntimeError, OSError) as ex:
        out.update(ok=False, error=str(ex)[:300])
    path = jobs.write_new_json(SUB, rid, out)
    print(f"{now:%F %T} reply draft {'saved' if out['ok'] else 'failed: ' + out.get('error', '')} -> {path}")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    if len(sys.argv) != 2 or not re.fullmatch(r"[0-9A-Za-z_-]{1,80}", sys.argv[1]):
        sys.exit(__doc__)
    failures.offline_exit("reply draft")
    sys.exit(run(sys.argv[1]))
