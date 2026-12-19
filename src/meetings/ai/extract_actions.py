#!/usr/bin/env python3
"""Find action items the note-taker missed, from a meeting's notes, summary and transcript.

Usage: meetings extract_actions.py <meeting_id> [--no-projects]
Uses llm.py (Claude -> Gemini -> Codex). Saves a NEW file in Digests/actions/; the dashboard adds these
items to the meeting (marked AI) without touching existing items or ticks.
"""
import datetime as dt
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import digest  # noqa: E402
from meetings.core import jobs  # noqa: E402
from meetings.core import llm  # noqa: E402
from meetings.web import server  # noqa: E402
from meetings.core import scripts  # noqa: E402

OUT_DIR = os.path.join(digest.ROOT, "Digests", "actions")
SCHEMA = {"type": "object", "required": ["tldr", "actions"], "properties": {
    "tldr": {"type": "object", "required": ["headline", "points", "decisions"],
             "properties": {"headline": {"type": "string"}, "points": {"type": "array", "items": {"type": "string"}},
                            "decisions": {"type": "array", "items": {"type": "string"}}}},
    "actions": {"type": "array", "items": {
    "type": "object", "required": ["title", "description", "owner"],
    "properties": {"title": {"type": "string"}, "description": {"type": "string"}, "owner": {"type": "string"}}}}}}

PROMPT = """Meeting: {title} ({date})
Attendees: {people}

Below are the notes of this meeting (one or more recordings).

1. tldr: a summary for a busy Director of Engineering who skipped the meeting.
   headline: one sentence with the outcome. points: 3-5 short bullets (what was found, what changed, risks,
   numbers/dates). decisions: what was decided (empty if nothing). Specific, with names. No filler.
2. actions: list the concrete action items that were agreed
or assigned and are NOT already in the existing list. An action item is a specific next step someone committed
to or was asked to do. Skip vague ideas and things that were only discussed.
- title: 2-6 words, imperative ("Share design document").
- description: one sentence with the specifics (what, for whom, by when if said).
- owner: the person's full name, spelled exactly as in the attendee list when they are on it (transcripts often
  misspell names), several separated by ", ", or "Unassigned". The note-taker is {me}; use that name for them.
Return an empty list if nothing new.

Existing action items:
{existing}

{notes}"""


def main():
    if len(sys.argv) < 2 or sys.argv[1].startswith("--"):
        sys.exit(__doc__)
    try:
        extract(sys.argv[1], projects="--no-projects" not in sys.argv)
    except LookupError as ex:
        sys.exit(str(ex))


def extract(mid, projects=True, data=None):
    """Find missing action items (and the short summary) for one meeting; saves a new Digests/actions file.
    Returns (number of new items, path). data = a server.api_data() result to reuse across meetings."""
    data = data or server.api_data()
    m = next((x for x in data["meetings"] if x["id"] == mid or mid in x.get("aliases", [])), None)
    if not m:
        raise LookupError(f"no meeting {mid}")
    raw = server.all_notes()
    parts = []
    for src in m.get("sources") or [{"id": m["id"], "label": "notes"}]:
        n = raw.get(src["id"])
        if not n:
            continue
        txt = "\n\n".join(x for x in [n["summary"], n["notes"] and "My notes:\n" + n["notes"],
                                      n["transcript"] and "Transcript:\n" + n["transcript"][:40000]] if x)
        parts.append(f"<recording {src['label']}>\n{txt}\n</recording>")
    existing = "\n".join(f"- {a['task']}" + (f" (owner: {a['owner']})" if a.get("owner") else "") for a in m["actions"]) or "(none)"
    prompt = PROMPT.format(me=__import__("meetings.core.config", fromlist=["_"]).ME or "the user", title=m["title"], date=m["date"], people=", ".join(m["people"]) or "unknown",
                           existing=existing, notes="\n\n".join(parts) or "(no notes)")
    out, provider = llm.run_json(prompt, SCHEMA)
    have = {re.sub(r"\W+", " ", a["task"].lower()).strip() for a in m["actions"]}
    new = []
    for a in out.get("actions", []):
        task = f"{a['title'].strip()}: {a['description'].strip()}" if a.get("description") else a["title"].strip()
        if re.sub(r"\W+", " ", task.lower()).strip() not in have:
            new.append({"task": task, "owner": "" if a.get("owner", "").lower() == "unassigned" else a.get("owner", ""),
                        "done": False})
    os.makedirs(OUT_DIR, exist_ok=True)
    now = dt.datetime.now().astimezone()
    path = jobs.write_new_json("actions", m["id"], {"meeting_id": m["id"], "generated_at": now.isoformat(timespec="seconds"),
                                                   "provider": provider, "tldr": out.get("tldr"), "actions": new}, now)
    print(f"{now:%F %T} actions: {len(new)} new for {m['title']} by {provider} -> {path}")
    if projects:  # re-group projects with the new summary (skips itself if unchanged)
        import subprocess
        subprocess.Popen([*scripts.cmd("projects.py"), "--if-idle"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return len(new), path


if __name__ == "__main__":
    main()
