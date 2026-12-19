"""Meetings you connect by hand (the chain icon), and suggestions of which ones to connect. No AI.

A link joins two items, each "note:<meeting id>" or "event:<calendar event id>". Links are symmetric and
append-only: Digests/state/meeting_links.jsonl gets {"op": "link"|"unlink", "a", "b", "ts"}; the newest row
for a pair wins. Connected meetings share context: the meeting's chat, get_context (MCP) and prep briefs read them.
"""
import datetime as dt
import glob
import json
import os
import re

from meetings.store import briefs

STATE = briefs.STATE
LOG = os.path.join(STATE, f"meeting_links-{briefs.INSTANCE}.jsonl" if briefs.INSTANCE else "meeting_links.jsonl")
KEY = re.compile(r"^(note|event):\S.{0,300}$")
STOP = {"the", "and", "for", "with", "meeting", "call", "sync", "weekly", "daily", "catch", "up", "meet", "notes",
        "review", "update", "chat", "session", "discussion", "a", "of", "to", "on", "in", "x", "re"}


def pair(a, b):
    return tuple(sorted((a, b)))


def load():
    """{(a, b): linked?} from every log (newest row per pair wins)."""
    rows = {}
    for path in [os.path.join(STATE, "meeting_links.jsonl"), *sorted(glob.glob(os.path.join(STATE, "meeting_links-*.jsonl")))]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        a, b, op, ts = r["a"], r["b"], r["op"], dt.datetime.fromisoformat(r["ts"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if op not in ("link", "unlink") or not (isinstance(a, str) and isinstance(b, str)) or a == b:
                        continue
                    k = pair(a, b)
                    if k not in rows or ts >= rows[k][0]:
                        rows[k] = ts, op == "link"
        except OSError:
            continue
    return {k: v for k, (_, v) in rows.items()}


def write(a, b, linked, *, by="dashboard"):
    if not (KEY.match(a or "") and KEY.match(b or "")) or a == b:
        raise ValueError("Choose two different meetings.")
    a, b = pair(a, b)
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"op": "link" if linked else "unlink", "a": a, "b": b, "by": by,
                            "ts": dt.datetime.now(dt.timezone.utc).isoformat()}, ensure_ascii=False) + "\n")


def canon(notes):
    """Any id a meeting had (aliases, merged recordings) → 'note:<its current id>'."""
    out = {}
    for m in notes:
        for i in [m["id"], *(m.get("aliases") or [])]:
            out[f"note:{i}"] = f"note:{m['id']}"
    return out


def graph(notes, events, links=None):
    """{key: [connected keys]} for meetings and events that still exist."""
    links = load() if links is None else links
    c = canon(notes)
    alive = set(c.values()) | {f"event:{e['id']}" for e in events}
    out = {}
    for (a, b), on in links.items():
        if not on:
            continue
        a, b = c.get(a, a), c.get(b, b)
        if a != b and a in alive and b in alive:
            out.setdefault(a, [])
            out.setdefault(b, [])
            if b not in out[a]:
                out[a].append(b)
            if a not in out[b]:
                out[b].append(a)
    return out


def words(title):
    return {w for w in re.sub(r"[^\w]+", " ", (title or "").lower()).split() if len(w) > 2 and w not in STOP and not w.isdigit()}


def _item(key, notes, events):
    kind, _, i = key.partition(":")
    pool = notes if kind == "note" else events
    return next((x for x in pool if x["id"] == i or (kind == "note" and i in (x.get("aliases") or []))), None)


def suggest(key, notes, events, projects=(), linked=(), n=8):
    """Meetings worth connecting to `key`, best first, each with the reasons (no AI: titles, people, projects, Jira)."""
    me = _item(key, notes, events)
    if not me:
        return []
    kind = key.split(":", 1)[0]
    me_key = f"{kind}:{me['id']}"
    skip = {me_key, *linked}
    w, ppl = words(me.get("title")), {p.lower() for p in me.get("people") or []}
    proj_of = {}
    for p in projects:
        for mid in p.get("meetings") or []:
            proj_of.setdefault(mid, set()).add(p["name"])
    mine_p = set().union(*(proj_of.get(i, set()) for i in [me["id"], *(me.get("aliases") or [])])) if kind == "note" else set()
    jira = lambda m: {i.get("key") for i in ((m.get("jira") or {}).get("issues") or []) if i.get("key")}  # noqa: E731
    mine_j = jira(me)
    try:
        day = dt.date.fromisoformat(str(me.get("date")))
    except ValueError:
        day = None
    out = []
    for kind2, pool in (("note", notes), ("event", events)):
        for m in pool:
            k = f"{kind2}:{m['id']}"
            if k in skip or (kind2 == "event" and m.get("session_id") and f"note:{m['session_id']}" in skip):
                continue
            why, score = [], 0
            shared_w = w & words(m.get("title"))
            if shared_w and len(shared_w) >= max(1, min(2, len(w))):
                score += 3 * len(shared_w)
                why.append("similar title")
            overlap = len(ppl & {p.lower() for p in m.get("people") or []})
            if overlap >= 2:
                score += min(overlap, 6)
                why.append(f"{overlap} same people")
            shared_p = mine_p & set().union(*(proj_of.get(i, set()) for i in [m["id"], *(m.get("aliases") or [])])) if kind2 == "note" else set()
            if shared_p:
                score += 4
                why.append("same project: " + ", ".join(sorted(shared_p))[:60])
            shared_j = mine_j & jira(m) if kind2 == "note" else set()
            if shared_j:
                score += 3 * len(shared_j)
                why.append("same Jira: " + ", ".join(sorted(shared_j)[:3]))
            if score < 4:
                continue
            try:
                gap = abs((dt.date.fromisoformat(str(m.get("date"))) - day).days) if day else 60
            except ValueError:
                gap = 60
            score += 3 if gap <= 7 else 1 if gap <= 30 else 0
            out.append({"key": k, "id": m["id"], "kind": kind2, "title": m.get("title", ""), "date": str(m.get("date", "")),
                        "start": m.get("start", ""), "score": score, "why": why})
    out.sort(key=lambda x: (x["score"], x["date"]), reverse=True)
    return out[:n]
