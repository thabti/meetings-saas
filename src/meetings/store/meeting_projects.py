"""Append-only project choices for individual meetings and recurring series."""
import datetime as dt
import glob
import json
import os
import re

from meetings.store import briefs

STATE = briefs.STATE
LOG = os.path.join(STATE, f"meeting_projects-{briefs.INSTANCE}.jsonl" if briefs.INSTANCE else "meeting_projects.jsonl")

_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
          r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_DATE = (rf"(?:\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}|\d{{1,2}}-\d{{1,2}}-\d{{4}}|"
         rf"\d{{1,2}}[/.]\d{{1,2}}(?:[/.]\d{{2,4}})?|"
         rf"{_MONTH}\s+{_DAY}(?:,?\s+\d{{4}})?|{_DAY}\s+{_MONTH}(?:,?\s+\d{{4}})?)")
_TIME = r"(?:\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?|\d{1,2}\s*[ap]\.?m\.?)"
_STAMP = re.compile(
    rf"(?<!\w)(?:{_DATE}(?:(?:T|\s+(?:at\s+)?){_TIME})?|{_TIME}(?:\s*[-–—]\s*{_TIME})?)(?!\w)", re.I)


def series_title(title):
    """Remove scheduling stamps while retaining the title's spelling for display."""
    title = _STAMP.sub(" ", title or "")
    title = re.sub(r"\(\s*[,;–—-]?\s*\)|\[\s*[,;–—-]?\s*\]", " ", title)
    return " ".join(title.split()).strip(" -–—,:;·")


def series_key(title):
    return " ".join(re.sub(r"[\W_]+", " ", series_title(title).casefold()).split())


def load():
    """Latest (timestamp, choice) per scope and key, including resets."""
    choices = {}
    paths = [os.path.join(STATE, "meeting_projects.jsonl"),
             *sorted(glob.glob(os.path.join(STATE, "meeting_projects-*.jsonl")))]
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        scope, key = row["scope"], row["key"]
                        names = None if row.get("op") == "clear" else row["projects"]
                        stamp = dt.datetime.fromisoformat(row["ts"])
                        if not (stamp.tzinfo and scope in ("meeting", "series") and isinstance(key, str) and key):
                            continue
                        if names is not None and not (isinstance(names, list) and all(isinstance(n, str) for n in names)):
                            continue
                    except (KeyError, TypeError, ValueError):
                        continue
                    target = (scope, key)
                    if target not in choices or stamp >= choices[target][0]:
                        choices[target] = stamp, names
        except OSError:
            continue
    return choices


def write(scope, key, projects, *, by="dashboard"):
    row = dict(scope=scope, key=key, projects=projects, by=by, ts=dt.datetime.now(dt.timezone.utc).isoformat())
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def project_lookup(projects):
    """Exact names win over aliases, with stable names available after a rename."""
    out = {p["name"].casefold(): p for p in projects}
    for p in projects:
        for name in (p.get("ai_name"), p.get("user_name"), *p.get("aliases", [])):
            if name:
                out.setdefault(name.casefold(), p)
    return out


def event_key(event_id):
    return f"event:{event_id}"


def _choice(item, keys, choices):
    latest = max((choices["meeting", k] for k in keys if ("meeting", k) in choices),
                 key=lambda row: row[0], default=(None, None))
    if latest[1] is not None:
        return latest[1]
    return choices.get(("series", series_key(item.get("title"))), (None, None))[1]


def _resolved(item, keys, choices, lookup):
    names = _choice(item, keys, choices)
    if names is not None:
        return list({p["name"]: p for n in names if (p := lookup.get(n.casefold()))}.values())
    return None


def note_choices(projects, notes, events, choices):
    """Effective user choices by canonical note id. Keep explicit empty choices."""
    lookup = project_lookup(projects)
    by_session = {e["session_id"]: event_key(e["id"]) for e in events if e.get("session_id")}
    out = {}
    for note in notes:
        ids = [note["id"], *note.get("aliases", [])]
        keys = ids + [by_session[k] for k in ids if k in by_session]
        selected = _resolved(note, keys, choices, lookup)
        if selected is not None:
            out[note["id"]] = selected
    return out


def apply(projects, notes, events, *, choices=None):
    """Overlay user membership choices and return calendar assignments by event id."""
    if choices is None:
        choices = load()
    if not any(names is not None for _, names in choices.values()):
        for p in projects:
            p["manual_meetings"] = []
        return {}
    selected = note_choices(projects, notes, events, choices)
    aliases = {k for m in notes if m["id"] in selected for k in [m["id"], *m.get("aliases", [])]}
    manual = {p["name"]: [] for p in projects}
    for mid, rows in selected.items():
        for p in rows:
            manual[p["name"]].append(mid)
    for p in projects:
        p["manual_meetings"] = manual[p["name"]]
        p["meetings"] = [mid for mid in p.get("meetings", []) if mid not in aliases] + p["manual_meetings"]

    lookup = project_lookup(projects)
    note_ids = {k: [m["id"], *m.get("aliases", [])] for m in notes for k in [m["id"], *m.get("aliases", [])]}
    out = {}
    for e in events:
        eid, session = e["id"], e.get("session_id")
        keys = [event_key(eid), *note_ids.get(session, [session] if session else [])]
        selected_projects = _resolved(e, keys, choices, lookup)
        if selected_projects is not None:
            out[eid] = [p["name"] for p in selected_projects]
    return out
