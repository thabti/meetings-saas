#!/usr/bin/env python3
"""Your own project brief: goal, scope, owners, dates, what "done" means. Written by you, never by the AI.

Append-only log Digests/state/briefs.jsonl (briefs-<instance>.jsonl in the cloud), one version per line:
  {"project": "Stripe", "text": "...markdown...", "by": "dashboard", "ts": ...}
The newest version per project wins; older versions stay in the log as history. An empty text clears the brief.
The brief is fed to the AI (project summaries, email/calendar/Drive refresh, Ask) as the user's own ground truth.
"""
import datetime as dt
import glob
import json
import os
import re

from meetings.core import digest

STATE = os.path.join(digest.ROOT, "Digests", "state")
INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
LOG = os.path.join(STATE, f"briefs-{INSTANCE}.jsonl" if INSTANCE else "briefs.jsonl")
MAX = 8000


def _rows():
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(STATE, "briefs*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                        if r.get("project") and isinstance(r.get("text"), str):
                            rows.append((str(r.get("ts", "")), i, n, r))
                    except (ValueError, AttributeError):
                        pass
        except OSError:
            pass
    return [r for *_, r in sorted(rows, key=lambda x: x[:3])]


def load():
    """{project name (lower): {"text", "ts", "by", "versions"}} for projects with a non-empty brief."""
    out, count = {}, {}
    for r in _rows():
        k = r["project"].lower()
        count[k] = count.get(k, 0) + 1
        if r["text"].strip():
            out[k] = {"text": r["text"], "ts": r.get("ts", ""), "by": r.get("by", ""), "versions": count[k]}
        else:
            out.pop(k, None)
    return out


def get(project):
    return load().get(str(project).lower())


def set(project, text, by="dashboard"):
    ev = {"project": str(project)[:120], "text": str(text or "").strip()[:MAX], "by": by,
          "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return ev


def apply(projects):
    b = load()
    for p in projects:
        p["brief"] = b.get(p["name"].lower())
    return projects
