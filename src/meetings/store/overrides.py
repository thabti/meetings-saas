#!/usr/bin/env python3
"""Your own project classification (status, stage, category), kept over the AI's.

Append-only log Digests/state/projects.jsonl (projects-<instance>.jsonl in the cloud), one event per line:
  {"project": "Same-day Delivery", "field": "status", "value": "at_risk", "note": "...", "ts": ...}
value "" means "back to the AI's value". The newest event per (project, field) wins.
"""
import datetime as dt
import glob
import json
import os
import re

from meetings.core import digest

STATE = os.path.join(digest.ROOT, "Digests", "state")
INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
LOG = os.path.join(STATE, f"projects-{INSTANCE}.jsonl" if INSTANCE else "projects.jsonl")
FIELDS = {"status": ["on_track", "at_risk", "blocked", "unknown", "done"],  # done: only you set it (the AI never does)
          "stage": ["idea", "discovery", "planning", "build", "testing", "live", "paused"],
          "category": None,  # any text (the dashboard offers your groups + the generic ones)
          "name": None,  # your name for the project (shown everywhere; the AI's name stays as an alias)
          "pinned": ["yes"],
          "backlog": ["yes", "no"],  # yes = in the Backlog column, no = out of it (default: not in the portfolio)  # pinned to the top of Projects (at most MAX_PINS)
          "rank": None,  # your order of the cards (a number as text; smaller = first)
          "color": None}  # the project's colour (#rrggbb): sidebar square, cards, header; unique among pinned projects
NUMERIC = {"rank"}
MAX_PINS = 3
COLOR = re.compile(r"#[0-9a-f]{6}")
# muted, distinct on the light sidebar; the first unused one goes to a newly pinned project
PALETTE = ["#c4645a", "#6f8fbf", "#6f9e88", "#c9a050", "#9a7bb8", "#5fa3a8", "#c47a9b", "#8c8a5e", "#d08a4e", "#7a8796"]


def colors_in_use(ov=None, except_project=""):
    """{colour: project} for pinned projects that have one (the newest event per field already won)."""
    ov = load() if ov is None else ov
    return {v["color"]["value"]: k for k, v in ov.items()
            if "pinned" in v and "color" in v and k != str(except_project).lower()}


def free_color(ov=None, except_project=""):
    used = colors_in_use(ov, except_project)
    return next((c for c in PALETTE if c not in used), PALETTE[len(used) % len(PALETTE)])


def load():
    """{project name (lower): {field: {"value", "note", "ts"}}} with resets removed."""
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(STATE, "projects*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                        if r.get("project") and r.get("field") in FIELDS:
                            rows.append((str(r.get("ts", "")), i, n, r))
                    except (ValueError, AttributeError):
                        pass
        except OSError:
            pass
    out = {}
    for *_, r in sorted(rows, key=lambda x: x[:3]):
        d = out.setdefault(r["project"].lower(), {})
        if r.get("value"):
            d[r["field"]] = {"value": r["value"], "note": r.get("note", ""), "ts": r.get("ts", "")}
        else:
            d.pop(r["field"], None)
    return out


def set(project, field, value, note="", by="dashboard", max_pins=None):
    if field not in FIELDS:
        raise ValueError("bad field")
    value = str(value or "").strip()[:60]
    if value and FIELDS[field] and value not in FIELDS[field]:
        raise ValueError("bad value")
    if value and field in NUMERIC:
        value = f"{float(value):g}"
    if field == "color" and value:
        value = value.lower()
        if not COLOR.fullmatch(value):
            raise ValueError("bad colour (use #rrggbb)")
        who = colors_in_use(except_project=project).get(value)
        if who:
            raise ValueError(f"That colour is already used by {who}. Pick another one.")
    if field == "pinned" and value:
        others = [k for k, v in load().items() if "pinned" in v and k != str(project).lower()]
        limit = max(1, min(10, int(max_pins or MAX_PINS)))  # Settings → Pinned projects (sent by the page)
        if len(others) >= limit:
            raise ValueError(f"You can pin up to {limit} projects. Unpin one first, or raise the limit in Settings.")
    ev = {"project": str(project)[:120], "field": field, "value": value, "note": str(note or "").strip()[:500], "by": by,
          "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return ev


def apply(projects):
    """Put your values on top of the AI's; keep the AI's in p["ai"] and yours in p["manual"].
    A rename is stored under the AI's name; later settings may be stored under either name, newest wins."""
    ov = load()
    for p in projects:
        ai_name = p["name"]
        mine = dict(ov.get(ai_name.lower(), {}))
        new = (mine.get("name") or {}).get("value", "")
        if new and new.lower() != ai_name.lower():
            for f, v in ov.get(new.lower(), {}).items():
                if f != "name" and (f not in mine or str(v.get("ts", "")) >= str(mine[f].get("ts", ""))):
                    mine[f] = v
        p["ai"] = {f: p.get(f) for f in FIELDS}
        p["ai"]["name"] = ai_name
        p["manual"] = mine
        for f, v in mine.items():
            p[f] = v["value"]
        if p["name"] != ai_name:
            p["ai_name"] = ai_name
            p["aliases"] = [ai_name, *[a for a in p.get("aliases", []) if a.lower() != ai_name.lower()]]
    return projects
