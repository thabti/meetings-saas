#!/usr/bin/env python3
"""Meeting prep: for calendar events in the next 24 hours, prepare a briefing before the meeting.

For each upcoming event that has no prep yet:
  1. Email & Drive context      enrich.py --event <id>     (Claude, read-only Gmail/Drive)
  2. Preparation summary        llm.run_json               (Claude -> Gemini -> Codex, text only)
     from the agenda, earlier meetings in the series / with the same people, their open actions,
     the project's status and brief and the email context. (Web research is not part of prep: it runs for
     meetings after they happen, see research.py.)

Saves a NEW json file per run in <notes folder>/Digests/prep/event_<id>__<time>.json (append-only;
the dashboard shows the newest per event). Runs every 30 minutes from launchd (com.user.meeting-prep).

Usage: meetings prep.py --upcoming [--hours 24]     # events starting in the next N hours without prep
       meetings prep.py --event <event_id>          # (re)prepare one event now
"""
import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import config  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.core import failures  # noqa: E402
from meetings.core import jobs  # noqa: E402
from meetings.core import llm  # noqa: E402
from meetings.web import server  # noqa: E402
from meetings.core import scripts  # noqa: E402

OUT_DIR = os.path.join(digest.ROOT, "Digests", "prep")
MAX_PER_RUN = int(os.environ.get("PREP_MAX_PER_RUN", "6"))
# events that never need prep (case-insensitive substrings of the title); extend with config.json "prep_skip_titles"
SKIP = ["focus", "lunch", "ooo", "out of office", "block", "holiday", "vacation", "commute", "busy", "prayer",
        "gym", "personal", "do not book", "dnb", "reminder"] + [s.lower() for s in config.CFG.get("prep_skip_titles", [])]
STOP = {"the", "and", "for", "with", "meeting", "call", "sync", "weekly", "daily", "review", "update", "discussion",
        "session", "catch", "up", "of", "to", "on", "a", "in", "x"}

SCHEMA = {
    "type": "object",
    "required": ["headline", "objective", "background", "talking_points", "questions", "decisions_needed",
                 "open_items", "risks", "read_first"],
    "properties": {
        "headline": {"type": "string"},
        "objective": {"type": "string"},
        "background": {"type": "array", "items": {"type": "string"}},
        "talking_points": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {"type": "string"}},
        "decisions_needed": {"type": "array", "items": {"type": "string"}},
        "open_items": {"type": "array", "items": {"type": "object", "required": ["task", "owner"],
                       "properties": {"task": {"type": "string"}, "owner": {"type": "string"}}}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "read_first": {"type": "array", "items": {"type": "object", "required": ["title", "url", "why"],
                       "properties": {"title": {"type": "string"}, "url": {"type": "string"}, "why": {"type": "string"}}}},
    },
}

PROMPT = """You are preparing {me}, a Director of Engineering, for a meeting that starts {when}.
Write a short, specific preparation brief from the material below. No filler, no generic advice: every bullet must
come from the material (names, dates, numbers, systems). If the material is thin, say less rather than invent.

Meeting: {title}
When: {date} {start}-{end} ({duration} min)
Attendees: {people}
{project}

Calendar description / agenda:
{agenda}

Earlier related meetings (newest first):
{earlier}

Open action items from those meetings:
{actions}

Project status:
{proj}

Related email & Drive (searched for this meeting):
{ctx}

Return:
- headline: one sentence, what this meeting is really about and what matters most.
- objective: what {me} should walk out with.
- background: 2-5 bullets of context to refresh on (what happened last time, where things stand).
- talking_points: 3-6 things to raise, most important first.
- questions: 2-5 sharp questions to ask, naming who to ask when clear.
- decisions_needed: decisions that should be made in this meeting (empty if none).
- open_items: still-open actions relevant to this meeting (task, owner), max 8.
- risks: 0-4 risks or sensitivities to watch.
- read_first: 0-4 links to read before the meeting, ONLY from the email/Drive material above, exact URLs."""


def words(t):
    return {w for w in server._norm_title(t).split() if len(w) > 2 and w not in STOP}


def common_words(titles):
    """Title words that appear in more than 5% of meetings (e.g. "app", "web", "team"): sharing one of them says
    little, so they count 1 instead of 3. Otherwise "Automation on App and Web" matches "Health care & Super App/Web"."""
    df = {}
    for t in titles:
        for x in words(t):
            df[x] = df.get(x, 0) + 1
    cap = max(3, len(titles) * 0.05)
    return {x for x, k in df.items() if k > cap}


def title_score(a, b, common):
    return sum(1 if x in common else 3 for x in words(a) & words(b))


def related(e, notes, n=4):
    """Earlier meetings with a similar title or at least 3 shared attendees (same scoring as the dashboard)."""
    ppl = {p.lower() for p in e["people"]}
    common = common_words([m["meta"].get("title", "") for m in notes.values()])
    out = []
    for m in notes.values():
        if str(m["date"]) > e["date"]:
            continue
        t = m["meta"].get("title", "")
        shared = title_score(t, e["title"], common)
        mp = server.clean_people(m["meta"].get("participants") or [])
        overlap = sum(1 for p in mp if p.lower() in ppl)
        score = (6 if server._norm_title(t) == server._norm_title(e["title"]) else 0) + shared + (overlap - 1 if overlap >= 3 else 0)
        if score >= 3:
            out.append((score, str(m["date"]), m))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [m for *_, m in out[:n]]


newest = jobs.newest_json


def has_prep(eid):
    return bool(jobs.existing("prep", f"event:{eid}"))


def project_for(e, related_ms):
    text = (e["title"] + " " + (e.get("description") or "")).lower()
    P = server.projects().get("projects", [])
    ids = {m["id"] for m in related_ms}
    for p in P:
        terms = [p["name"], *(p.get("aliases") or [])]
        if any(len(t) > 2 and t.lower() in text for t in terms) or ids & set(p.get("meetings", [])):
            return p
    return None


def skip(e):
    t = e["title"].lower()
    if e.get("all_day") or not e.get("start"):
        return "all-day"
    if any(s in t for s in SKIP):
        return "title"
    others = [p for p in e["people"] if p.lower() != (config.ME or "").lower()]
    if not others:
        return "no other attendees"
    return ""


def step(args, timeout=900):
    """Run a helper script; its failure (or timeout) only means less context, never a failed prep."""
    try:
        r = jobs.run_cli([*scripts.cmd(args[0]), *args[1:]], timeout=timeout, cwd=HERE)
    except RuntimeError as ex:
        print(f"  {args[0]}: {ex}", file=sys.stderr, flush=True)
        return False
    if r.returncode != 0:
        print(f"  {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}", file=sys.stderr, flush=True)
    return r.returncode == 0


def prepare(e, notes, state):
    eid = e["id"]
    print(f"{dt.datetime.now():%F %T} prep: {e['date']} {e['start']} {e['title']}", flush=True)
    step(["enrich.py", "--event", eid])
    rel = related(e, notes)
    try:  # meetings you connected to this event (chain icon) come first
        links = next((x.get("links") or [] for x in server.api_data()["events"] if x["id"] == eid), [])
    except Exception:
        links = []
    linked = [notes[k[5:]] for k in links if k.startswith("note:") and k[5:] in notes]
    rel = linked + [m for m in rel if m["id"] not in {x["id"] for x in linked}][:max(0, 4 - len(linked))]
    acts = []
    for m in rel:
        for a in m["actions"]:
            if not state.get(f"{m['id']}::{a['task']}"):
                acts.append(f"- {a['task']}" + (f" (owner: {a['owner']})" if a.get("owner") else "") + f" [{m['date']}]")
    earlier = "\n\n".join(f"## {m['meta'].get('title')} ({m['date']})\n{(m['summary'] or m['notes'])[:2500]}" for m in rel) or "(none found)"
    p = project_for(e, rel)
    proj = "(no matching project)"
    if p:
        proj = f"{p['name']} · status {p.get('status')} · stage {p.get('stage')}\n{p.get('summary', '')}"
        for k, lbl in (("next_steps", "Next steps"), ("risks", "Risks"), ("open_questions", "Open questions")):
            if p.get(k):
                proj += f"\n{lbl}:\n" + "\n".join(f"- {x}" for x in p[k][:6])
        if p.get("brief"):
            proj += f"\nProject brief (written by {config.ME}, ground truth):\n{p['brief']['text'][:2500]}"
    c = newest("email", f"event:{eid}") or {}
    ctx = "\n".join([*(f"- {x}" for x in c.get("context", [])),
                     *(f"- Email: {t.get('subject')} | {t.get('url')} | {t.get('why')}" for t in c.get("threads", [])),
                     *(f"- Doc: {d.get('title')} | {d.get('url')} | {d.get('why')}" for d in c.get("docs", [])),
                     *(f"- Waiting: {a.get('who')}: {a.get('ask')}" for a in c.get("open_asks", []))]) or "(none)"
    desc = jobs.strip_html(e.get("description"))
    start = dt.datetime.fromisoformat(f"{e['date']}T{e.get('start') or '09:00'}")   # all-day events have no start
    hrs = max(0, round((start - dt.datetime.now()).total_seconds() / 3600))
    prompt = PROMPT.format(me=config.ME or "the user", when=f"in about {hrs} hours" if hrs else "soon",
                           title=e["title"], date=e["date"], start=e["start"], end=e.get("end", ""),
                           duration=e.get("duration") or "?", people=", ".join(e["people"]) or "unknown",
                           project=f"Project: {p['name']}" if p else "", agenda=desc[:3000] or "(none)",
                           earlier=earlier[:10000], actions="\n".join(acts[:25]) or "(none)", proj=proj[:5000],
                           ctx=ctx[:5000])
    data, provider = llm.run_json(prompt, SCHEMA, timeout=600)
    allowed = {t.get("url") for t in c.get("threads", [])} | {d.get("url") for d in c.get("docs", [])}
    data["read_first"] = [x for x in data.get("read_first", []) if x.get("url") in allowed]
    now = dt.datetime.now().astimezone()
    data.update({"event_id": eid, "meeting_id": f"event:{eid}", "title": e["title"], "date": e["date"], "start": e["start"],
                 "people": e["people"], "project": p["name"] if p else "", "related": [m["id"] for m in rel],
                 "provider": provider, "generated_at": now.isoformat(timespec="seconds")})
    path = jobs.write_new_json("prep", f"event:{eid}", data, now)
    print(f"  -> {path} ({provider})", flush=True)
    return path


def main():
    failures.offline_exit("prep")
    explicit = "--event" in sys.argv
    with jobs.job_lock("prep", blocking=explicit) as got:   # the 30-minute run skips if one is already going
        if not got:
            print(f"{dt.datetime.now():%F %T} prep: another run is in progress", flush=True)
            return
        if explicit:   # the dashboard's Prepare button: any event it shows (14 days ahead)
            eid = jobs.arg_value("--event")
            e = eid and jobs.find_event(eid)
            if not e:
                sys.exit(f"no calendar event {eid}")
            prepare(e, server.all_notes(), server.action_state())
            return
        hours = jobs.arg_value("--hours", 24.0, float)
        now = dt.datetime.now()
        events, _ = server.calendar_events(days_back=0, days_ahead=max(1, int(hours // 24) + 1))
        todo = []
        for e in events:
            if not e.get("start") or skip(e):
                continue
            start = dt.datetime.fromisoformat(f"{e['date']}T{e['start']}")
            if now < start <= now + dt.timedelta(hours=hours) and not has_prep(e["id"]) and failures.should_try("prep", e["id"]):
                todo.append((start, e))
        if not todo:   # the common case every 30 minutes: stop before loading every note
            print(f"{dt.datetime.now():%F %T} prep: nothing new in the next {hours:g}h", flush=True)
            return
        todo.sort(key=lambda x: x[0])
        notes, state = server.all_notes(), server.action_state()
        done = []
        for _, e in todo[:MAX_PER_RUN]:
            try:
                prepare(e, notes, state)
                failures.record("prep", e["id"])
                done.append(e["title"])
            except Exception as ex:  # noqa: BLE001
                failures.record("prep", e["id"], str(ex), f"{e['date']} {e['title']}")
                print(f"{dt.datetime.now():%F %T} prep failed for {e['title']}: {ex}", file=sys.stderr, flush=True)
                if jobs.is_limit(ex):
                    break
    if done:
        jobs.notify(f"Prep ready: {done[0]}" + (f" +{len(done) - 1} more" if len(done) > 1 else ""))


if __name__ == "__main__":
    main()
