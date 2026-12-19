#!/usr/bin/env python3
"""Full-text search over meetings: summaries, AI briefs, action items, your notes, transcripts,
related email/Drive titles and your annotations.

SQLite FTS5 in memory (stdlib only, nothing written to disk). The index is rebuilt when the dashboard's
data version changes. Swap the internals of `query()` for a vector store later without touching callers.
Usage: meetings search.py "vendor contract" [--meeting ID] [--limit 10]
"""
import glob
import html
import json
import os
import re
import sqlite3
import sys
import threading

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.store import annotations  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.web import server  # noqa: E402

CHUNK = 700  # characters per transcript/summary chunk
# how much each kind of text counts (FTS5 bm25 is negative: more negative = better)
BOOST = {"title": 1.6, "brief": 1.4, "annotation": 1.5, "summary": 1.2, "action": 1.2, "notes": 1.2,
         "context": 1.0, "transcript": 0.8}
KIND_LABEL = {"title": "Title & attendees", "brief": "AI summary", "annotation": "Your annotation",
              "summary": "Notes", "action": "Action item", "notes": "My notes", "context": "Email & Drive",
              "transcript": "Transcript"}
_LOCK = threading.Lock()
_IDX = {"version": None, "db": None, "meetings": {}}


def _text(h):
    h = re.sub(r"</(p|li|h\d)>|<br\s*/?>", "\n", h or "")
    return html.unescape(re.sub(r"<[^>]+>", " ", h))


def _chunks(text, size=CHUNK):
    """Split on blank lines / lines, then pack into ~size-character chunks."""
    parts, cur = [], ""
    for line in re.split(r"\n+", text or ""):
        line = line.strip()
        if not line:
            continue
        if cur and len(cur) + len(line) > size:
            parts.append(cur)
            cur = ""
        cur = (cur + "\n" + line).strip()
        while len(cur) > size * 2:
            parts.append(cur[:size])
            cur = cur[size:]
    if cur:
        parts.append(cur)
    return parts


def documents(data=None):
    """(meeting_id, kind, text) rows for every meeting, plus a meeting lookup."""
    data = data or server.api_data()
    notes = server.all_notes()
    ann = annotations.load()
    rows, meetings = [], {}
    alias = {}
    for m in data["meetings"]:
        meetings[m["id"]] = {"id": m["id"], "title": m["title"], "date": m["date"], "start": m["start"],
                             "people": m["people"], "aliases": m.get("aliases", [])}
        ids = [m["id"], *m.get("aliases", [])]
        for i in ids:
            alias[i] = m["id"]
        add = lambda kind, text: rows.append((m["id"], kind, text)) if text and text.strip() else None
        add("title", f"{m['title']}\n{', '.join(m['people'])}")
        t = m.get("tldr") or {}
        add("brief", "\n".join([t.get("headline", ""), *t.get("points", []), *("Decision: " + d for d in t.get("decisions", []))]))
        for a in m["actions"]:
            add("action", a["task"] + (f" (owner: {a['owner']})" if a.get("owner") else ""))
        c = m.get("context") or {}
        ctx = [*(c.get("context") or []), *(f"{x.get('who', '')} asks: {x.get('ask', '')}" for x in c.get("open_asks") or []),
               *(f"Email: {x.get('subject', '')} ({x.get('from', '')}) {x.get('why', '')}" for x in c.get("threads") or []),
               *(f"Doc: {x.get('title', '')} {x.get('why', '')}" for x in c.get("docs") or []),
               *(f"Chat: {x.get('from', '')} in {x.get('space', '')}: {x.get('text', '')}" for x in c.get("chats") or [])]
        for ch in _chunks("\n".join(ctx)):
            add("context", ch)
        seen_summary = False
        for i in ids:
            n = notes.get(i)
            if not n:
                continue
            for kind in ("summary", "notes", "transcript"):
                for ch in _chunks(_text(digest.md_to_html(n[kind])) if kind != "transcript" else re.sub(r"<[^>]+>", " ", n[kind])):
                    add(kind, ch)
            seen_summary = seen_summary or bool(n["summary"])
        if not seen_summary and m.get("fallback"):
            f = m["fallback"]
            add("summary", "\n".join([f.get("tldr", ""), *f.get("key_points", [])]))
    for a in ann:
        mid = alias.get(a["meeting_id"])
        if mid:
            rows.append((mid, "annotation", f"[{a['tag']}] {a['quote']}\n{a['note']}".strip()))
    return rows, meetings


# what the index is built from: notes, transcripts, AI actions/summaries, email context, merges/hidden/owner state
# (ticking an action or opening a meeting must not rebuild the whole index)
SOURCES = ("Inbox", "Reviewed", "Digests/email", "Digests/actions", "Digests/data", "Digests/transcripts")
STATE_FILES = re.compile(r"^(annotations|owners|merges|hidden|overrides|renames).*\.jsonl$")


def _signature():
    h = []
    for sub in SOURCES:
        for dirpath, _, files in os.walk(os.path.join(digest.ROOT, sub)):
            for f in files:
                if f.endswith((".md", ".json")):
                    try:
                        st = os.stat(os.path.join(dirpath, f))
                        h.append(f"{dirpath}/{f}{st.st_mtime_ns}{st.st_size}")
                    except OSError:
                        pass
    for p in glob.glob(os.path.join(annotations.STATE, "*.jsonl")):
        if STATE_FILES.match(os.path.basename(p)):
            try:
                h.append(f"{p}{os.path.getsize(p)}")
            except OSError:
                pass
    try:
        h.append(str(os.path.getmtime(__import__("meetings.core.paths", fromlist=["_"]).CONFIG)))
    except OSError:
        pass
    return __import__("hashlib").sha1("".join(sorted(h)).encode()).hexdigest()


def _index():
    v = _signature()
    with _LOCK:
        if _IDX["version"] == v and _IDX["db"] is not None:
            return _IDX
        rows, meetings = documents()
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.execute("CREATE VIRTUAL TABLE c USING fts5(mid UNINDEXED, kind UNINDEXED, body, "
                   "tokenize='unicode61 remove_diacritics 2')")
        db.executemany("INSERT INTO c(mid, kind, body) VALUES (?,?,?)", rows)
        _IDX.update(version=v, db=db, meetings=meetings, rows=len(rows))
        return _IDX


def _fts(q, mode="and"):
    toks = [t for t in re.findall(r"\w+", (q or "").lower()) if len(t) > 1 or not t.isascii()]
    stop = {"the", "and", "for", "with", "what", "who", "did", "does", "about", "was", "were", "are", "is", "we",
            "our", "on", "in", "of", "to", "a", "an", "it", "at", "how", "when", "why", "which", "any", "do", "me",
            "my", "i", "us", "that", "this", "from", "have", "has", "be", "been", "there", "say", "said", "tell",
            "week", "weeks", "today", "yesterday", "month", "last", "past", "days", "changed", "happened", "should", "where", "stand"}
    keep = [t for t in toks if t not in stop] or toks
    return (" OR " if mode == "or" else " ").join(f'"{t}"*' for t in dict.fromkeys(keep))


def _mark(s):
    return html.escape(s).replace("\x01", "<mark>").replace("\x02", "</mark>")


def query(q, meeting_ids=None, people=None, date_from=None, date_to=None, kinds=None, limit=40):
    """Matching chunks, best first: [{mid, kind, text, snippet(html), score}]. Falls back to OR when AND finds nothing."""
    idx = _index()
    keep = set(meeting_ids) if meeting_ids else None
    out = []
    for mode in ("and", "or"):
        expr = _fts(q, mode)
        if not expr:
            return []
        try:
            cur = idx["db"].execute("SELECT mid, kind, body, snippet(c, 2, char(1), char(2), '…', 18), bm25(c) "
                                    "FROM c WHERE c MATCH ? ORDER BY bm25(c) LIMIT 2000", (expr,))
        except sqlite3.OperationalError:
            return []
        have = {(r["mid"], r["text"]) for r in out}
        for mid, kind, body, snip, score in cur:
            if (mid, body) in have:
                continue
            m = idx["meetings"].get(mid)
            if not m or (keep and mid not in keep) or (kinds and kind not in kinds):
                continue
            if (date_from and m["date"] < date_from) or (date_to and m["date"] > date_to):
                continue
            if people and not any(p.lower() in " ".join(m["people"]).lower() for p in people):
                continue
            # OR matches (only some words) rank below every AND match
            out.append({"mid": mid, "kind": kind, "text": body, "snippet": _mark(snip),
                        "score": score * BOOST.get(kind, 1) * (1 if mode == "and" else 0.5) + (0 if mode == "and" else 1000)})
        if len(out) >= min(limit, 8):
            break
    out.sort(key=lambda r: r["score"])
    return out[:limit]


def search(q, limit=20, **kw):
    """Results grouped by meeting: [{id, title, date, start, people, hits: [{kind, label, snippet}]}]."""
    by = {}
    for r in query(q, limit=400, **kw):
        g = by.setdefault(r["mid"], {**_IDX["meetings"][r["mid"]], "score": 0, "hits": []})
        # best chunk counts most (and sets the tier: all words vs some); more chunks only add relevance
        g["score"] += r["score"] if not g["hits"] else 0.3 * (r["score"] - (1000 if r["score"] >= 500 else 0))
        if len(g["hits"]) < 3 and not any(h["kind"] == r["kind"] and h["snippet"] == r["snippet"] for h in g["hits"]):
            g["hits"].append({"kind": r["kind"], "label": KIND_LABEL.get(r["kind"], r["kind"]), "snippet": r["snippet"]})
    res = sorted(by.values(), key=lambda g: g["score"])[:limit]
    for g in res:
        g.pop("score", None)
    return res


def meeting_text(mid, max_chars=60000):
    """Everything indexed for one meeting, in a readable order (for chat about a single meeting)."""
    idx = _index()
    order = ["title", "brief", "annotation", "summary", "notes", "action", "context", "transcript"]
    rows = idx["db"].execute("SELECT kind, body FROM c WHERE mid = ?", (mid,)).fetchall()
    rows.sort(key=lambda r: order.index(r[0]) if r[0] in order else 99)
    out, n = [], 0
    for kind, body in rows:
        if n + len(body) > max_chars:
            break
        out.append({"mid": mid, "kind": kind, "text": body})
        n += len(body)
    return out


def meetings():
    return _index()["meetings"]


if __name__ == "__main__":
    a = sys.argv[1:]
    lim = int(a[a.index("--limit") + 1]) if "--limit" in a else 10
    mid = a[a.index("--meeting") + 1] if "--meeting" in a else None
    q = " ".join(x for i, x in enumerate(a) if not x.startswith("--") and (i == 0 or a[i - 1] not in ("--limit", "--meeting")))
    for g in search(q, limit=lim, meeting_ids=[mid] if mid else None):
        print(f"{g['date']} {g['title']}")
        for h in g["hits"]:
            print(f"   [{h['label']}] {re.sub('</?mark>', '*', html.unescape(h['snippet']))}")
    print(json.dumps({"chunks": _IDX.get("rows")}))
