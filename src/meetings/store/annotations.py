#!/usr/bin/env python3
"""Your highlights and notes on meetings: an append-only log, like the action ticks.

Each line of Digests/state/annotations.jsonl (annotations-<instance>.jsonl in the cloud) is one event:
  {"op": "add", "id": ..., "meeting_id": ..., "quote": ..., "note": ..., "tag": ..., "where": ..., "ts": ...}
  {"op": "edit", "id": ..., "note": ..., "tag": ..., "ts": ...}
  {"op": "hide", "id": ..., "ts": ...}       # hidden from the dashboard; the line stays in the log
Reading merges every annotations*.jsonl by time.
"""
import datetime as dt
import glob
import json
import os
import re
import uuid

from meetings.core import digest

STATE = os.path.join(digest.ROOT, "Digests", "state")
INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
LOG = os.path.join(STATE, f"annotations-{INSTANCE}.jsonl" if INSTANCE else "annotations.jsonl")
TAGS = ["note", "decision", "risk", "follow_up", "question"]


def _events():
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(STATE, "annotations*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                        if isinstance(r, dict) and r.get("id"):
                            rows.append((str(r.get("ts", "")), i, n, r))
                    except ValueError:
                        pass
        except OSError:
            pass
    return [r for *_, r in sorted(rows, key=lambda x: x[:3])]


def load():
    """Visible annotations, oldest first."""
    out = {}
    for e in _events():
        op, aid = e.get("op"), e["id"]
        if op == "add":
            out[aid] = {k: e.get(k, "") for k in ("id", "meeting_id", "quote", "note", "tag", "where", "ts")}
        elif op == "edit" and aid in out:
            out[aid].update({k: e[k] for k in ("note", "tag") if k in e}, edited=e.get("ts", ""))
        elif op == "hide":
            out.pop(aid, None)
    return list(out.values())


def _append(ev):
    os.makedirs(STATE, exist_ok=True)
    ev["ts"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return ev


def clean(s, n):
    return re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(s or "")).strip()[:n]


def add(meeting_id, quote, note, tag, where="", by="dashboard"):
    tag = tag if tag in TAGS else "note"
    quote, note = clean(quote, 1500), clean(note, 2000)
    if not (quote or note):
        raise ValueError("empty annotation")
    return _append({"op": "add", "id": uuid.uuid4().hex[:12], "meeting_id": clean(meeting_id, 200), "quote": quote,
                    "note": note, "tag": tag, "where": clean(where, 40), "by": by})


def edit(aid, note=None, tag=None, by="dashboard"):
    ev = {"op": "edit", "id": clean(aid, 40), "by": by}
    if note is not None:
        ev["note"] = clean(note, 2000)
    if tag in TAGS:
        ev["tag"] = tag
    return _append(ev)


def hide(aid, by="dashboard"):
    return _append({"op": "hide", "id": clean(aid, 40), "by": by})
