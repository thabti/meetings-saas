#!/usr/bin/env python3
"""Ask Claude for the daily + weekly roll-up and save it as a NEW timestamped JSON file in
<notes folder>/Digests/data/. The dashboard server always shows the newest one.
Skips the Claude call when nothing has changed since the last roll-up for today.
Runs after each exported meeting (triggered by anarlog.py) and daily at 18:00.
"""
import datetime as dt
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat  # noqa: E402
from meetings.core import digest  # noqa: E402  (reuses note parsing, prompt, schema and Claude call)
from meetings.core import jobs  # noqa: E402

DATA_DIR = os.path.join(digest.ROOT, "Digests", "data")

LIST = {"type": "array", "items": {"type": "string"}}
SCHEMA = {
    "type": "object", "required": ["daily", "weekly", "action_groups", "unsummarised"],
    "properties": {
        "daily": {"type": "object", "required": ["headline", "summary", "highlights", "decisions", "risks"],
                  "properties": {"headline": {"type": "string"}, "summary": {"type": "string"},
                                 "highlights": LIST, "decisions": LIST, "risks": LIST}},
        "weekly": {"type": "object", "required": ["headline", "top", "workstreams", "decisions", "risks", "needs_me"],
                   "properties": {
                       "headline": {"type": "string"},
                       "top": LIST,
                       "workstreams": {"type": "array", "items": {"type": "object",
                                       "required": ["name", "status", "update", "next"],
                                       "properties": {"name": {"type": "string"},
                                                      "status": {"enum": ["on_track", "at_risk", "blocked"]},
                                                      "update": {"type": "string"}, "next": {"type": "string"}}}},
                       "decisions": LIST, "risks": LIST, "needs_me": LIST}},
        "action_groups": {"type": "array", "items": {"type": "object", "required": ["name", "ids"],
                          "properties": {"name": {"type": "string"}, "ids": LIST}}},
        "unsummarised": {"type": "array", "items": {"type": "object", "required": ["id", "tldr", "key_points"],
                         "properties": {"id": {"type": "string"}, "tldr": {"type": "string"}, "key_points": LIST}}},
    },
}

PROMPT = """You write the meeting digest for {me}, Director of Engineering, for {today:%A %d %B %Y} (today = {today:%Y-%m-%d}).
Each meeting below was already summarised by the note-taker. Do NOT re-summarise meetings one by one.
Write for a busy engineering director: outcomes, decisions, risks, who owes what. No filler.

- daily: today's meetings only (if none, say so in one line and leave lists empty).
- weekly (last {days} days):
  headline: one sentence, the state of things.
  top: the 3 most important things to know this week.
  workstreams: group the meetings into 2-6 workstreams/projects. For each: status (on_track | at_risk | blocked),
    update (one or two sentences of what changed), next (the next concrete step and owner).
  decisions: key decisions. risks: risks and open questions.
  needs_me: things that need {me} personally (decisions to make, approvals, replies, follow-ups owned by {me}).
- action_groups: put EVERY action id (A1, A2, …) into exactly one group, named after the workstream it belongs to
  (use the same names as weekly.workstreams).
- unsummarised: ONLY for meetings marked summarised="no": tldr + 3-5 key points. Otherwise [].
Use names, numbers and dates from the material. Do not invent facts.
Never mention action ids (A1, A2…) in any text field; they are only for action_groups.

{meetings}"""


def ask(today, meetings):
    blocks, idmap, n = [], {}, 0
    for m in meetings:
        lines = []
        for a in m["actions"]:
            n += 1
            idmap[f"A{n}"] = f"{m['id']}::{a['task']}"
            lines.append(f"- A{n} [{'x' if a['done'] else ' '}] {a['task']}" + (f" (owner: {a['owner']})" if a.get("owner") else ""))
        acts = "\n".join(lines) or "(none)"
        content = (f"Summary:\n{m['summary']}" if m["summary"] else
                   f"Raw notes:\n{m['notes']}\n\nTranscript excerpt:\n{m['transcript'][:digest.MAX_CHARS_PER_MEETING]}")
        meta = m["meta"]
        blocks.append(f"<meeting id=\"{m['id']}\" date=\"{m['date']}\" time=\"{str(meta.get('start',''))[11:16]}\" "
                      f"title={json.dumps(meta.get('title', ''))} participants={json.dumps(', '.join(meta.get('participants') or []))} "
                      f"summarised=\"{'yes' if m['summary'] else 'no'}\">\n{content}\n\nAction items:\n{acts}\n</meeting>")
    prompt = PROMPT.format(me=os.environ.get("DIGEST_OWNER") or __import__("meetings.core.config", fromlist=["_"]).ME or "the user", today=today,
                           days=digest.WINDOW_DAYS, meetings="\n\n".join(blocks))
    data = digest.run_structured_llm(prompt, SCHEMA)
    # translate short ids back to stable action keys
    data["action_groups"] = [{"name": g["name"], "keys": [idmap[i] for i in g.get("ids", []) if i in idmap]}
                             for g in data.get("action_groups", [])]
    return data


def latest_rollup():
    from meetings.sources import demo   # a real roll-up never builds on the demo one
    return demo.newest_json(DATA_DIR, skip_demo=True)


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    lock = open(os.path.join(DATA_DIR, ".lock"), "a")
    compat.lock(lock)  # one roll-up at a time

    today = dt.date.today()
    if "--date" in sys.argv:
        today = dt.date.fromisoformat(sys.argv[sys.argv.index("--date") + 1])
    meetings = digest.collect(today)
    if not meetings:
        print(f"{dt.datetime.now():%F %T} no meetings in the last {digest.WINDOW_DAYS} days; skipping")
        return

    fingerprint = hashlib.sha256(json.dumps(
        ["v2", str(today)] + [[m["id"], m["summary"], m["actions"], m["notes"][:2000]] for m in meetings],
        sort_keys=True).encode()).hexdigest()[:20]
    prev = latest_rollup()
    if prev and prev.get("fingerprint") == fingerprint and "--force" not in sys.argv:
        print(f"{dt.datetime.now():%F %T} unchanged since last roll-up; skipping")
        return

    data = ask(today, meetings)
    now = dt.datetime.now().astimezone()
    data.update({"date": str(today), "generated_at": now.isoformat(timespec="seconds"),
                 "fingerprint": fingerprint, "meeting_ids": [m["id"] for m in meetings],
                 "window_start": str(today - dt.timedelta(days=digest.WINDOW_DAYS - 1)),
                 "provider": digest.LAST_PROVIDER})
    path = jobs.write_new_file(os.path.join(DATA_DIR, f"{now:%Y-%m-%dT%H%M%S}.json"), data)
    print(f"{now:%F %T} wrote {path}")
    jobs.notify("Daily and weekly summaries refreshed")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        print(f"{dt.datetime.now():%F %T} error: {ex}", file=sys.stderr)
        sys.exit(1)
