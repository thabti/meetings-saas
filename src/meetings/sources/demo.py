#!/usr/bin/env python3
"""Demo data: a fictional company's last two weeks of meetings, so a new user sees a full dashboard with no
accounts connected. No AI, no network.

Usage: meetings demo.py load      write the demo notes and their pre-computed summaries (only what is missing)
       meetings demo.py status    is the demo data there? is it hidden?

Everything is made up: the company "Northwind Labs", its people and projects. Dates are relative to today, so the
demo always looks current; the content is otherwise fixed.

- Notes go to <notes folder>/Inbox/Demo/ with `demo: true` in the front matter and ids starting "demo-".
- Summaries (tldr), extra actions, the daily/weekly roll-up, project groups and the decision inbox are written as
  the files the AI jobs would write (Digests/actions, Digests/data, Digests/projects, Digests/decisions), marked
  "demo": true. Roll-up, project and decision files are named "0000-demo-*.json" so they sort BEFORE any real
  file: as soon as a real AI run writes one, the real one is the newest and wins.
- Nothing is ever deleted. To hide the demo set "hide_demo": true in config.json (see hidden(), is_demo_note(),
  is_demo_file() and newest_json() for the dashboard's filters).
"""
import datetime as dt
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import paths  # noqa: E402

PREFIX = "demo-"
FILE_PREFIX = "0000-demo-"
PROVIDER = "demo"
LOG_NAME = "demo.jsonl"

# ---------- the fictional company ----------
JORDAN, PRIYA, TOMAS, MEI = "Jordan Ellis", "Priya Raman", "Tomás Lindqvist", "Mei Tanaka"
LEO, AISHA, SAM, MARTA = "Leo Brandt", "Aisha Bello", "Sam Whitfield", "Marta Novak"
MOBILE, DATA, ONBOARD = "Mobile app relaunch", "Data platform migration", "Customer onboarding"


def M(mid, back, start, minutes, title, people, summary, actions, tldr, projects=(), transcript=()):
    """One meeting. back = working days before today; actions = [(task, owner, done)]."""
    return {"id": PREFIX + mid, "back": back, "start": start, "minutes": minutes, "title": title, "people": people,
            "summary": summary.strip(), "actions": actions, "tldr": tldr, "projects": list(projects),
            "transcript": list(transcript)}


MEETINGS = [
    M("mobile-kickoff", 9, "10:00", 60, "Mobile app relaunch kickoff", [JORDAN, MEI, LEO, SAM, AISHA], """
### Goal
Relaunch the Northwind Field app (iOS and Android) on the new design system by the end of next month, replacing the
five-year-old hybrid app. Success = crash-free sessions above 99.5% and app-store rating back above 4.2.

### Scope agreed
- Rebuild sign-in, job list, job detail and photo upload; settings and reports stay as web views for v1.
- Offline mode for the job list is a must for field technicians; offline photo upload is a stretch goal.
- Beta with 40 customer technicians two weeks before launch.

### Open points
- Leo to confirm whether push notifications are in v1 or v1.1.
- Aisha flagged that three large customers need SSO on day one.
""", [("Draft the v1 scope one-pager and share with the team", LEO, True),
      ("List the beta customers and their device mix", AISHA, True),
      ("Estimate offline mode for the job list", MEI, True),
      ("Confirm SSO requirements with the three large customers", AISHA, False)],
      {"headline": "The mobile relaunch is scoped for next month: core flows rebuilt, offline job list required, beta two weeks before launch.",
       "points": ["v1 rebuilds sign-in, job list, job detail and photo upload; settings stay web views",
                  "Offline job list is a must; offline photo upload is a stretch goal",
                  "Beta with 40 customer technicians two weeks before launch",
                  "Three large customers need SSO on day one"],
       "decisions": ["Settings and reports stay as web views for v1", "Offline job list is in scope for v1"]},
      [MOBILE]),

    M("onboarding-funnel", 8, "15:00", 45, "Customer onboarding: funnel review", [AISHA, MARTA, LEO, JORDAN], """
### Where new customers drop off
- 68% of new workspaces finish sign-up, but only 31% invite a second user in the first week.
- Workspaces that import their customer list in week one are 3x more likely to convert to paid.
- The CSV import fails for about 1 in 6 files, mostly date formats and semicolon separators.

### Ideas discussed
- Guided checklist in the app for the first seven days.
- Fix the CSV import before any new onboarding emails go out.
- A short welcome email series (three emails) instead of the single long email today.
""", [("Break down CSV import failures by error type", MARTA, True),
      ("Draft the first-week checklist", LEO, False),
      ("Write the three welcome emails", AISHA, False)],
      {"headline": "Onboarding loses most customers before they invite a teammate; a failing CSV import is the biggest fixable cause.",
       "points": ["68% finish sign-up, only 31% invite a second user in week one",
                  "Week-one CSV import makes conversion 3x more likely",
                  "About 1 in 6 CSV imports fail (dates, separators)",
                  "Plan: in-app checklist + three-email welcome series"],
       "decisions": ["Fix the CSV import before sending new onboarding emails"]},
      [ONBOARD]),

    M("data-cutover-plan", 7, "11:00", 60, "Data platform migration: cutover plan", [JORDAN, TOMAS, PRIYA, MARTA], """
### Status
- 41 of 47 pipelines run on the new platform in parallel; outputs match within 0.1% for 38 of them.
- The three mismatching pipelines are billing aggregates; the difference is time-zone handling at month end.
- The old warehouse contract ends on the 31st; running both costs about 9k per month extra.

### Cutover plan
1. Freeze pipeline changes 48 hours before.
2. Switch dashboards and the finance export on a Saturday morning.
3. Keep the old warehouse read-only for 30 days as a fallback.

### Risks
- Finance month-end close needs the billing aggregates right; Marta wants two clean daily comparisons first.
- On-call coverage for the cutover weekend is not confirmed.
""", [("Fix time-zone handling in the three billing aggregates", TOMAS, True),
      ("Run two clean daily comparisons of the billing outputs", MARTA, False),
      ("Confirm on-call coverage for the cutover weekend", PRIYA, False),
      ("Write the rollback runbook", TOMAS, False)],
      {"headline": "The warehouse cutover is planned for a Saturday before the contract ends; billing aggregates must match first.",
       "points": ["41 of 47 pipelines run in parallel; 38 match within 0.1%",
                  "Billing aggregates differ at month end (time zones)",
                  "Old warehouse stays read-only 30 days as fallback",
                  "On-call for the cutover weekend not yet confirmed"],
       "decisions": ["Cut over on a Saturday morning with a 48-hour change freeze",
                     "Keep the old warehouse read-only for 30 days"]},
      [DATA]),

    M("mobile-design", 6, "13:30", 45, "Mobile app relaunch: design review", [MEI, SAM, LEO], """
### Reviewed
- Job list and job detail on phone and tablet; the new design system components render well on both platforms.
- Photo upload: technicians take 10-30 photos per job, so the upload queue needs clear progress and retry.

### Feedback
- Status colours fail contrast on outdoor screens; Sam will darken them.
- Tablet layout should show the job map next to the list.

### Decision
- Push notifications move to v1.1; v1 shows an in-app badge instead.
""", [("Darken the status colours and re-check contrast", SAM, True),
      ("Add a tablet layout with map next to the job list", MEI, False),
      ("Tell the beta customers push notifications come in v1.1", LEO, True)],
      {"headline": "Designs for the core screens are approved with fixes; push notifications move to v1.1.",
       "points": ["Core screens work on phone and tablet", "Upload queue needs progress and retry for 10-30 photos per job",
                  "Status colours too light outdoors", "Tablet gets a map-next-to-list layout"],
       "decisions": ["Push notifications move to v1.1; v1 uses an in-app badge"]},
      [MOBILE]),

    M("one-on-one-1", 10, "14:00", 30, "Jordan / Priya 1:1", [JORDAN, PRIYA], """
### Topics
- Priya's team is stretched between the migration and on-call; one engineer is out next week.
- Hiring: two backend candidates in final round; Priya wants a decision by Friday.
- Career: Priya would like to own the platform roadmap for next year.
""", [("Share feedback on the two backend candidates", JORDAN, True),
      ("Draft a first version of the platform roadmap", PRIYA, False)],
      {"headline": "Platform team is stretched by the migration and on-call; two backend hires are close.",
       "points": ["One engineer out next week", "Two backend candidates in the final round", "Priya to draft next year's platform roadmap"],
       "decisions": []}),

    M("one-on-one-2", 5, "14:00", 30, "Jordan / Priya 1:1", [JORDAN, PRIYA], """
### Topics
- One backend offer accepted, starts in three weeks; second candidate declined.
- The cutover weekend still has no second on-call person; Priya proposes paying weekend cover.
- Roadmap draft is half done; review it in the next 1:1.
""", [("Approve weekend on-call pay for the cutover", JORDAN, False),
      ("Finish the platform roadmap draft", PRIYA, False)],
      {"headline": "One backend hire is in; the cutover weekend still needs a second on-call person.",
       "points": ["Offer accepted, start in three weeks", "Second candidate declined", "Weekend on-call cover needs approval"],
       "decisions": ["Reopen the second backend role"]}),

    M("planning", 4, "10:00", 90, "Q1 planning: engineering priorities", [JORDAN, PRIYA, MEI, TOMAS, LEO, AISHA], """
### Priorities for next quarter
1. Finish the data platform migration and switch off the old warehouse.
2. Launch the relaunched mobile app and reach 99.5% crash-free sessions.
3. Raise week-one activation (second user invited) from 31% to 45%.

### Capacity
- Mobile: 4 engineers; Platform: 5 (one starting in three weeks); Growth: 2.
- The onboarding checklist needs one mobile engineer for two weeks after launch.

### Not doing next quarter
- The public API v2 moves to the quarter after.
""", [("Publish the quarter priorities to the whole team", JORDAN, False),
      ("Plan the onboarding checklist work after the mobile launch", LEO, False)],
      {"headline": "Next quarter: finish the migration, launch the mobile app, raise activation to 45%; API v2 waits.",
       "points": ["Three priorities: migration, mobile launch, activation", "Platform gets a new engineer in three weeks",
                  "Onboarding checklist needs one mobile engineer after launch", "Public API v2 moves out a quarter"],
       "decisions": ["Public API v2 moves to the following quarter", "Activation target: 45% invite a second user in week one"]},
      [MOBILE, DATA, ONBOARD]),

    M("onboarding-emails", 3, "16:00", 45, "Customer onboarding: welcome email workshop", [AISHA, LEO, SAM, MARTA], """
### Agreed series
- Day 0: welcome + one link to import customers (with the fixed CSV import).
- Day 2: invite your team, with a short video.
- Day 6: checklist progress and a booking link for a 15-minute call.

### Measurement
- Marta will track invites and imports per cohort; first readout two weeks after the first send.
""", [("Record the 'invite your team' video", SAM, False),
      ("Set up cohort tracking for invites and imports", MARTA, False),
      ("Schedule the first send after the CSV import fix ships", AISHA, False)],
      {"headline": "A three-email welcome series is agreed; it goes out once the CSV import fix ships.",
       "points": ["Day 0 import, day 2 invite, day 6 checklist + call", "Cohort tracking for invites and imports",
                  "First readout two weeks after the first send"],
       "decisions": ["The series waits for the CSV import fix"]},
      [ONBOARD]),

    M("mobile-beta", 2, "11:00", 45, "Mobile app relaunch: beta readiness", [MEI, LEO, AISHA, JORDAN], """
### Readiness
- Builds are in internal testing on both stores; crash-free sessions 99.1% over the last three days.
- Offline job list works; offline photo upload is not ready and will not be in the beta.
- SSO works for two of the three large customers; the third uses an older identity setup.

### Go / no-go for beta
- Go for the beta next Tuesday with 32 technicians (8 fewer than planned, because of the SSO gap).
""", [("Fix the two top crashes in photo upload", MEI, False),
      ("Send beta invitations to the 32 technicians", AISHA, False),
      ("Find a workaround for the third customer's SSO", LEO, False)],
      {"headline": "Mobile beta is a go for next Tuesday with 32 technicians; offline photo upload stays out.",
       "points": ["Crash-free sessions 99.1% (target 99.5%)", "Offline job list ready; offline photo upload is not",
                  "SSO works for two of three large customers", "Beta size cut from 40 to 32"],
       "decisions": ["Beta starts next Tuesday with 32 technicians", "Offline photo upload is not in the beta"]},
      [MOBILE], transcript=[
          (12, MEI, "Both builds have been in internal testing since Monday. Crash-free is at ninety-nine point one."),
          (31, LEO, "What are the top crashes?"),
          (36, MEI, "Two in photo upload when the queue has more than twenty photos. We have fixes in review."),
          (58, AISHA, "For the beta list, the third large customer still can't sign in with their identity setup."),
          (75, JORDAN, "Then let's start with the customers who can sign in and add them when SSO works."),
          (90, LEO, "Agreed. Go for Tuesday with thirty-two technicians.")]),

    M("data-go-no-go", 1, "16:00", 30, "Data platform migration: cutover go/no-go", [JORDAN, TOMAS, PRIYA, MARTA], """
### Checks
- Billing aggregates now match the old warehouse for two clean days in a row.
- 45 of 47 pipelines migrated; the last two are archive jobs that can move after the cutover.
- Rollback runbook written and reviewed.

### Decision
- **Go** for the cutover this Saturday, 08:00, with a 48-hour freeze starting Thursday morning.
- Weekend on-call: Priya and Tomás; weekend cover pay approved.
""", [("Announce the change freeze to all engineering teams", PRIYA, False),
      ("Run the cutover on Saturday 08:00", TOMAS, False),
      ("Check the finance export on Monday morning", MARTA, False)],
      {"headline": "Go for the warehouse cutover on Saturday 08:00; billing numbers matched two days in a row.",
       "points": ["Billing aggregates match for two clean days", "45 of 47 pipelines migrated; two archive jobs move later",
                  "Rollback runbook reviewed", "Weekend on-call: Priya and Tomás"],
       "decisions": ["Cutover goes ahead Saturday 08:00", "Two archive jobs move after the cutover"]},
      [DATA], transcript=[
          (5, TOMAS, "Billing matched on Tuesday and Wednesday, to the cent."),
          (19, MARTA, "Finance is fine with that. I'll check the export first thing Monday."),
          (33, PRIYA, "On-call is me and Tomás. The weekend pay is approved."),
          (48, JORDAN, "Then it's a go for Saturday at eight. Freeze starts Thursday morning.")]),
]

STANDUPS = [
    (0, "Platform: cutover freeze starts Thursday. Mobile: first beta feedback in. Growth: CSV fix released.",
     [("Confirm the Saturday cutover window with customer support", JORDAN, False)]),
    (4, "Mobile: tablet layout started. Platform: billing time-zone fix merged. Growth: CSV import errors analysed.",
     [("Pair on the billing comparison script", TOMAS, True)]),
    (3, "Mobile: two photo-upload crashes found in internal testing. Platform: first clean billing comparison.",
     [("Share the crash reports with the mobile team", MEI, True)]),
    (2, "Platform: second clean billing comparison; rollback runbook in review. Mobile: crash fixes in review.",
     [("Review the rollback runbook", PRIYA, True)]),
    (1, "Platform: go/no-go this afternoon. Mobile: beta invitations go out tomorrow. Growth: CSV fix in QA.",
     [("Prepare the go/no-go checklist", TOMAS, True), ("Book the weekend on-call handover", PRIYA, False)]),
]
for _back, _text, _acts in STANDUPS:
    MEETINGS.append(M(f"standup-{_back}", _back, "09:30", 15, "Platform standup", [PRIYA, TOMAS, MEI, JORDAN],
                      "### Updates\n" + "\n".join(f"- {x.strip()}." for x in _text.rstrip(".").split(". ")), _acts,
                      {"headline": _text.split(". ")[0] + ".", "points": [x.strip().rstrip(".") for x in _text.split(". ")],
                       "decisions": []}, [DATA, MOBILE]))

EXTRA_ACTIONS = {  # what the AI "action finder" would have added (shown as AI-found actions)
    PREFIX + "data-go-no-go": [{"task": "Tell customer support about the Saturday maintenance window", "owner": PRIYA, "done": False}],
    PREFIX + "mobile-beta": [{"task": "Prepare a feedback form for beta technicians", "owner": LEO, "done": False}],
}

PROJECTS = [
    {"name": MOBILE, "aliases": ["Field app", "Mobile v2"], "category": "Product", "stage": "testing", "status": "on_track",
     "lead": MEI, "summary": "Rebuild of the Northwind Field app on the new design system. Beta starts next Tuesday with "
     "32 technicians; offline photo upload and push notifications moved out of v1.",
     "next_steps": ["Fix the two photo-upload crashes (Mei Tanaka)", "Send beta invitations (Aisha Bello)",
                    "SSO workaround for the third large customer (Leo Brandt)"],
     "risks": ["Crash-free sessions at 99.1%, below the 99.5% target", "One large customer cannot sign in yet"],
     "open_questions": ["Does offline photo upload make the launch or v1.1?"]},
    {"name": DATA, "aliases": ["Warehouse migration", "Cutover"], "category": "Data & AI", "stage": "build",
     "status": "on_track", "lead": TOMAS, "summary": "Move all 47 pipelines from the old warehouse before its contract "
     "ends. Cutover is a go for Saturday 08:00; the old warehouse stays read-only for 30 days.",
     "next_steps": ["Run the cutover Saturday 08:00 (Tomás Lindqvist)", "Check the finance export Monday (Marta Novak)"],
     "risks": ["Month-end billing depends on the new aggregates"], "open_questions": []},
    {"name": ONBOARD, "aliases": ["Activation", "Welcome emails"], "category": "Product", "stage": "planning",
     "status": "at_risk", "lead": AISHA, "summary": "Raise week-one activation from 31% to 45%. The welcome email series "
     "and checklist wait on the CSV import fix, which is in QA.",
     "next_steps": ["Ship the CSV import fix", "Record the invite video (Sam Whitfield)", "Set up cohort tracking (Marta Novak)"],
     "risks": ["Checklist needs a mobile engineer after the mobile launch"], "open_questions": ["Who owns the in-app checklist?"]},
]


# ---------- dates ----------
def working_day(back, today=None):
    """The working day (Mon-Fri) `back` working days before today."""
    d = today or dt.date.today()
    n = 0
    while n < back:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return d


# ---------- locations and helpers ----------
def root():
    return paths.NOTES


def demo_dir(base=None):
    return os.path.join(base or root(), "Inbox", "Demo")


def digests(base=None):
    return os.path.join(base or root(), "Digests")


def _as_you(text):
    """The demo's main person (Jordan Ellis) becomes you, from config "me", so "My actions" has something in it."""
    try:
        from meetings.core import config
        me = (config.load().get("me") or "").strip()
    except Exception:
        me = ""
    if not me or me == JORDAN or re.search(r'["\\]', me):
        return text
    first = me.split()[0]
    return re.sub(r"\bJordan\b", first, text.replace(JORDAN, me))


def write_new(path, text):
    """Create path (never overwrite: returns None when it already exists)."""
    text = _as_you(text)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def dump(data):
    return json.dumps(data, ensure_ascii=False, indent=1)


def safe_key(key):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(key))


def key(mid, task):
    return f"{mid}::{task}"


def note_ids(base=None):
    """Demo ids of the notes already there (Inbox and Reviewed, in case a demo note was moved)."""
    found = {}
    for sub in ("Inbox", "Reviewed"):
        for dirpath, _, files in os.walk(os.path.join(base or root(), sub)):
            for fn in files:
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        head = f.read(4096)
                except OSError:
                    continue
                m = re.search(r"^anarlog_id:\s*\"?(demo-[\w-]+)", head, re.M)
                if m and re.search(r"^demo:\s*true\s*$", head, re.M):
                    found[m.group(1)] = p
    return found


# ---------- what gets written ----------
def note_text(m, today):
    d = working_day(m["back"], today)
    hh, mm = map(int, m["start"].split(":"))
    start = dt.datetime.combine(d, dt.time(hh, mm))
    end = start + dt.timedelta(minutes=m["minutes"])
    fm = ["---", f"title: {json.dumps(m['title'], ensure_ascii=False)}", f"date: {d:%Y-%m-%d}",
          f"start: {start:%Y-%m-%d %H:%M}", f"end: {end:%Y-%m-%d %H:%M}", f"duration_min: {m['minutes']}",
          "participants: [" + ", ".join(json.dumps(p, ensure_ascii=False) for p in m["people"]) + "]",
          'tags: ["meeting", "demo"]', f"anarlog_id: {m['id']}", "demo: true", "reviewed: false", "---", ""]
    out = ["\n".join(fm), f"# {m['title']}", "",
           f"**When:** {start:%a %d %b %Y, %H:%M}–{end:%H:%M}  \n**Who:** {', '.join(m['people'])}", "",
           "_Demo meeting: Northwind Labs is a made-up company. Hide the demo with \"hide_demo\": true in config.json._", ""]
    if m["actions"]:
        out += ["## Action items", ""]
        out += [f"- [{'x' if done else ' '}] {task} [owner: {owner}]" for task, owner, done in m["actions"]]
        out.append("")
    out += ["## Summary", "", m["summary"], ""]
    if m["transcript"]:
        lines = [f"**[{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}] {who}:** {text}" for s, who, text in m["transcript"]]
        out += ["## Transcript", "", "<details><summary>Show transcript</summary>", "", "\n\n".join(lines), "",
                "</details>", ""]
    name = f"{d:%Y-%m-%d} {hh:02d}{mm:02d} - {re.sub(r' +', ' ', re.sub(r'[^A-Za-z0-9 ._-]+', ' ', m['title'])).strip()}.md"
    return name, "\n".join(out).rstrip() + "\n"


def actions_file(m, now):
    return {"meeting_id": m["id"], "generated_at": now.isoformat(timespec="seconds"), "provider": PROVIDER, "demo": True,
            "tldr": m["tldr"], "actions": EXTRA_ACTIONS.get(m["id"], [])}


def _src(m, today):
    return {"type": "meeting", "id": m["id"], "label": m["title"], "date": str(working_day(m["back"], today)),
            "time": m["start"]}


def _by(mid):
    return next(m for m in MEETINGS if m["id"] == PREFIX + mid)


def rollup_files(today, now):
    """Three daily roll-ups (the last three working days), the newest with the weekly summary."""
    def days_meetings(back):
        return [m for m in MEETINGS if m["back"] == back]
    weekly = {
        "headline": "The warehouse cutover is a go for Saturday and the mobile beta starts Tuesday; onboarding waits on the CSV import fix.",
        "top": ["Data platform cutover: go for Saturday 08:00, 48-hour freeze from Thursday",
                "Mobile beta next Tuesday with 32 technicians (SSO gap for one large customer)",
                "Onboarding emails and checklist wait on the CSV import fix"],
        "workstreams": [
            {"name": DATA, "status": "on_track", "update": "Billing aggregates matched two days in a row; 45 of 47 pipelines migrated.",
             "next": "Cutover Saturday 08:00 (Tomás Lindqvist)"},
            {"name": MOBILE, "status": "on_track", "update": "Builds in internal testing at 99.1% crash-free; beta size cut to 32.",
             "next": "Fix two photo-upload crashes before Tuesday (Mei Tanaka)"},
            {"name": ONBOARD, "status": "at_risk", "update": "Welcome series agreed, blocked on the CSV import fix.",
             "next": "Ship the CSV import fix, then schedule the first send (Aisha Bello)"}],
        "decisions": ["Cutover Saturday 08:00 with a 48-hour freeze", "Push notifications move to mobile v1.1",
                      "Public API v2 moves out a quarter"],
        "risks": ["Month-end billing depends on the new warehouse", "One large customer cannot use SSO in the beta"],
        "needs_me": ["Publish next quarter's priorities to the team", "Decide whether offline photo upload is in the launch"],
    }
    groups = {}
    for m in MEETINGS:
        name = m["projects"][0] if m["projects"] else "Team"
        for task, _, _ in m["actions"]:
            groups.setdefault(name, []).append(key(m["id"], task))
    out = []
    for i, back in enumerate((3, 2, 1), 1):
        d = working_day(back, today)
        ms = days_meetings(back)
        heads = [m["tldr"]["headline"] for m in ms if not m["title"].endswith("standup")] or [ms[0]["tldr"]["headline"]]
        daily = {"headline": heads[0], "summary": " ".join(heads),
                 "highlights": [p for m in ms for p in m["tldr"]["points"][:2]][:5],
                 "decisions": [x for m in ms for x in m["tldr"]["decisions"]][:5],
                 "risks": [r for p in PROJECTS for r in p["risks"] if any(p["name"] in m["projects"] for m in ms)][:3]}
        out.append((f"{FILE_PREFIX}{i}.json", {
            "date": str(d), "generated_at": now.isoformat(timespec="seconds"), "provider": PROVIDER, "demo": True,
            "fingerprint": "demo", "meeting_ids": [m["id"] for m in MEETINGS if m["back"] <= 7 + back],
            "window_start": str(d - dt.timedelta(days=6)), "daily": daily, "weekly": weekly,
            "action_groups": [{"name": n, "keys": ks} for n, ks in groups.items()], "unsummarised": []}))
    return out


def projects_file(today, now):
    projects = []
    for p in PROJECTS:
        ids = [m["id"] for m in MEETINGS if p["name"] in m["projects"]]
        projects.append({**p, "meetings": ids, "portfolio": [], "core": False, "demo": True})
    assigned = {i for p in projects for i in p["meetings"]}
    return {"generated_at": now.isoformat(timespec="seconds"), "provider": PROVIDER, "demo": True, "fingerprint": "demo",
            "projects": projects, "unassigned": [m["id"] for m in MEETINGS if m["id"] not in assigned]}


def decisions_file(today, now):
    go, beta, emails, plan = _by("data-go-no-go"), _by("mobile-beta"), _by("onboarding-emails"), _by("planning")
    one2 = _by("one-on-one-2")
    soon = lambda n: str(today + dt.timedelta(days=n))  # noqa: E731
    decisions = [
        {"id": "dec:demo:offline-photos", "title": "Offline photo upload: launch or v1.1?", "project": MOBILE,
         "kind": "scope", "question": "Do we hold the mobile launch for offline photo upload, or ship it in v1.1?",
         "stakeholder": LEO, "summary": "Offline photo upload is not ready for the beta. Field technicians ask for it, "
         "but finishing it would push the launch by about two weeks.",
         "background": ["Technicians take 10-30 photos per job, often with poor signal",
                        "The offline job list already works"],
         "options": [{"option": "Ship v1 without it", "tradeoffs": "Launch on time; upload queue retries when back online"},
                     {"option": "Hold the launch two weeks", "tradeoffs": "Complete offline story; misses the planned date"}],
         "delay_impact": "Beta feedback cannot cover offline uploads either way.",
         "recommendation": "Ship v1 without it and make it the first v1.1 item.", "deadline": soon(5),
         "urgency": "high", "meeting": _src(beta, today), "sources": [_src(beta, today)],
         "actions": [key(beta["id"], beta["actions"][2][0])]},
        {"id": "dec:demo:weekend-cover", "title": "Weekend on-call pay for the cutover", "project": DATA,
         "kind": "resources", "question": "Approve paid weekend cover for two engineers during the cutover?",
         "stakeholder": PRIYA, "summary": "The cutover needs two people on call on Saturday and Sunday.",
         "background": ["One engineer is out next week"], "options": [],
         "delay_impact": "Without cover the cutover would move past the contract end date.",
         "recommendation": "Approve.", "deadline": soon(1), "urgency": "medium", "meeting": _src(one2, today),
         "sources": [_src(one2, today), _src(go, today)], "actions": [key(one2["id"], one2["actions"][0][0])]},
        {"id": "dec:demo:checklist-owner", "title": "Who builds the onboarding checklist?", "project": ONBOARD,
         "kind": "resources", "question": "Which team builds the in-app first-week checklist after the mobile launch?",
         "stakeholder": AISHA, "summary": "The checklist needs one mobile engineer for two weeks; mobile is busy until launch.",
         "background": ["Activation target is 45% for next quarter"],
         "options": [{"option": "Mobile team after launch", "tradeoffs": "Starts in about five weeks"},
                     {"option": "Growth team builds a web version first", "tradeoffs": "Sooner, but web only"}],
         "delay_impact": "Every week of delay pushes the activation target.", "recommendation": "",
         "deadline": soon(10), "urgency": "low", "meeting": _src(plan, today),
         "sources": [_src(plan, today), _src(emails, today)], "actions": [key(plan["id"], plan["actions"][1][0])]},
    ]
    dependencies = [
        {"id": "dep:demo:csv-fix", "title": "Welcome emails wait for the CSV import fix", "project": ONBOARD,
         "blocked": "The first welcome email send", "waiting_on": "Growth team (CSV import fix in QA)", "owner": AISHA,
         "decision": "", "due": soon(4), "blocks_delivery": True, "sources": [_src(emails, today)],
         "actions": [key(emails["id"], emails["actions"][2][0])]},
        {"id": "dep:demo:sso", "title": "Third large customer's SSO", "project": MOBILE,
         "blocked": "8 beta technicians of one customer", "waiting_on": "The customer's identity team", "owner": LEO,
         "decision": "", "due": soon(6), "blocks_delivery": False,
         "sources": [_src(beta, today)], "actions": [key(beta["id"], beta["actions"][2][0])]},
    ]
    return {"generated_at": now.isoformat(timespec="seconds"), "provider": PROVIDER, "demo": True, "fingerprint": "demo",
            "decisions": decisions, "dependencies": dependencies}


# ---------- commands ----------
def load(base=None, today=None, out=print):
    """Write whatever demo file is missing. Returns the list of files created (empty on a second run)."""
    base = base or root()
    today = today or dt.date.today()
    now = dt.datetime.now().astimezone()
    created = []
    have = note_ids(base)
    for m in MEETINGS:
        if m["id"] in have:
            continue
        name, text = note_text(m, today)
        p = os.path.join(demo_dir(base), name)
        stem, n = p[:-3], 1
        while True:
            got = write_new(p, text)
            if got:
                created.append(got)
                break
            n += 1
            p = f"{stem} ({n}).md"
    for m in MEETINGS:
        folder = os.path.join(digests(base), "actions")
        if glob.glob(os.path.join(folder, f"{safe_key(m['id'])}__*.json")):
            continue
        p = write_new(os.path.join(folder, f"{safe_key(m['id'])}__{now:%Y%m%dT%H%M%S}.json"), dump(actions_file(m, now)))
        if p:
            created.append(p)
    singles = [("data", n, d) for n, d in rollup_files(today, now)]
    singles += [("projects", f"{FILE_PREFIX}projects.json", projects_file(today, now)),
                ("decisions", f"{FILE_PREFIX}decisions.json", decisions_file(today, now))]
    for sub, name, data in singles:
        p = write_new(os.path.join(digests(base), sub, name), dump(data))
        if p:
            created.append(p)
    if created:
        log = os.path.join(digests(base), "state", LOG_NAME)
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "op": "load", "today": str(today),
                                "files": [os.path.relpath(p, base) for p in created]}, ensure_ascii=False) + "\n")
    for p in created:
        out(f"created: {p}")
    out(f"demo: {len(created)} file(s) created" if created else "demo: already loaded, nothing to do")
    return created


def status(base=None):
    """{"notes": n of N, "digests": n of N, "hidden": bool, "loaded": first load date or ""}."""
    base = base or root()
    notes = note_ids(base)
    d = digests(base)
    digest_files = sum(1 for m in MEETINGS if glob.glob(os.path.join(d, "actions", f"{safe_key(m['id'])}__*.json")))
    digest_files += sum(1 for sub, n in [("data", f"{FILE_PREFIX}{i}.json") for i in (1, 2, 3)]
                        + [("projects", f"{FILE_PREFIX}projects.json"), ("decisions", f"{FILE_PREFIX}decisions.json")]
                        if os.path.exists(os.path.join(d, sub, n)))
    loads = []
    try:
        with open(os.path.join(d, "state", LOG_NAME), encoding="utf-8") as f:
            loads = [json.loads(x) for x in f if x.strip()]
    except (OSError, ValueError):
        pass
    return {"notes": len([i for i in notes if any(m["id"] == i for m in MEETINGS)]), "notes_expected": len(MEETINGS),
            "digests": digest_files, "digests_expected": len(MEETINGS) + 5, "hidden": hidden(),
            "loaded": (loads[0].get("today", "") if loads else "")}


# ---------- filters for the dashboard (config "hide_demo") ----------
_HIDDEN = {"mtime": None, "value": False}


def hidden():
    """True when config.json says "hide_demo": true. Re-read when the file changes, so switching it on or off
    needs no restart (the dashboard already rebuilds its payload when config.json changes)."""
    try:
        mtime = os.path.getmtime(paths.CONFIG)
    except OSError:
        return False
    if mtime != _HIDDEN["mtime"]:
        try:
            with open(paths.CONFIG, encoding="utf-8") as f:
                value = bool(json.load(f).get("hide_demo"))
        except (OSError, ValueError, AttributeError):
            value = False
        _HIDDEN.update(mtime=mtime, value=value)
    return _HIDDEN["value"]


def is_demo_note(meta, mid=""):
    meta = meta or {}
    return meta.get("demo") is True or str(meta.get("anarlog_id") or mid or "").startswith(PREFIX)


def is_demo_file(path="", data=None):
    """A demo Digests file: named 0000-demo-*, or its JSON says "demo": true, or it belongs to a demo meeting."""
    name = os.path.basename(path or "")
    if name.startswith(FILE_PREFIX) or name.startswith(safe_key(PREFIX)):
        return True
    return isinstance(data, dict) and (data.get("demo") is True or str(data.get("meeting_id", "")).startswith(PREFIX))


def newest_json(folder, pattern="*.json", skip_demo=None):
    """Like jobs.newest_valid_json, but skips demo files when the demo is hidden (or skip_demo=True)."""
    skip = hidden() if skip_demo is None else skip_demo
    for p in sorted(glob.glob(os.path.join(folder, pattern)), reverse=True):
        if skip and is_demo_file(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if skip and is_demo_file(p, data):
            continue
        return data
    return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else "status"
    if cmd == "load":
        load()
        if hidden():
            print('note: "hide_demo" is true in config.json, so the dashboard does not show the demo')
        return 0
    if cmd == "status":
        s = status()
        present = s["notes"] > 0
        print(f"demo data: {'present' if present else 'not loaded'} ({s['notes']}/{s['notes_expected']} notes, "
              f"{s['digests']}/{s['digests_expected']} summary files)"
              + (f", first loaded {s['loaded']}" if s["loaded"] else "")
              + ("; hidden by config hide_demo" if s["hidden"] else ""))
        return 0
    print(__doc__.split("\n\n")[1])
    return 2


if __name__ == "__main__":
    sys.exit(main())
