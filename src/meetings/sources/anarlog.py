#!/usr/bin/env python3
"""Export finished Anarlog meetings to Markdown in <notes folder>/Inbox.

- Reads Anarlog's SQLite DB strictly read-only.
- Never overwrites or deletes anything: each file is created with O_EXCL. If a
  meeting is edited after export, a new "(updated ...)" file is written next to it.
- Tracks what was exported in an append-only log, so you can freely move files
  from Inbox/ to Reviewed/ without causing re-exports.
"""
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys

from meetings.core import compat  # noqa: E402
from meetings.core import paths  # noqa: E402
from meetings.core import scripts  # noqa: E402

DB = os.path.expanduser(os.environ.get("ANARLOG_DB", "~/Library/Application Support/anarlog/app.db"))  # macOS only
OUT = paths.NOTES
INBOX = os.path.join(OUT, "Inbox")
STATE = os.path.join(OUT, "Digests", "state", "anarlog_exported.tsv")   # with the notes: shared by every install
LEGACY_STATE = os.path.join(paths.APP_HOME, "exported.tsv")                # older versions kept it with the app
SETTLE_MIN = 20          # wait this long after the last edit before exporting (no summary yet)
SUMMARY_SETTLE_MIN = 2   # once Anarlog has written a summary, export 2 min after it stops changing
GEMINI_EVERY_MIN = 20    # at most one automatic Google Meet notes check per 20 min
GEMINI_SWEEP_MIN = int(os.environ.get("GEMINI_SWEEP_MIN", "45"))  # ad-hoc calls: look for new Meet notes this often (7:00-22:00)
PREP_LEAD_MIN = 30       # prepare email/Drive context this many minutes before a meeting starts
STALE_NO_END_HOURS = 3   # export even without ended_at after this long


def parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


# ---------- ProseMirror JSON -> Markdown ----------
def inline(nodes):
    out = []
    for n in nodes or []:
        t = n.get("type")
        if t == "text":
            s = n.get("text", "")
            for m in n.get("marks", []) or []:
                mt = m.get("type")
                if mt in ("bold", "strong"):
                    s = f"**{s}**"
                elif mt in ("italic", "em"):
                    s = f"*{s}*"
                elif mt == "code":
                    s = f"`{s}`"
                elif mt in ("strike", "strikethrough"):
                    s = f"~~{s}~~"
                elif mt == "link":
                    s = f"[{s}]({(m.get('attrs') or {}).get('href', '')})"
            out.append(s)
        elif t in ("hardBreak", "hard_break"):
            out.append("  \n")
        elif t == "mention":
            a = n.get("attrs") or {}
            out.append("@" + str(a.get("label") or a.get("name") or a.get("id") or ""))
        else:
            out.append(inline(n.get("content")))
    return "".join(out)


def block(n, indent=""):
    t = n.get("type")
    c = n.get("content") or []
    a = n.get("attrs") or {}
    if t == "doc":
        return "\n\n".join(filter(None, (block(x, indent) for x in c)))
    if t == "paragraph":
        return indent + inline(c)
    if t == "heading":
        return "#" * min(int(a.get("level", 2)) + 2, 6) + " " + inline(c)
    if t in ("bulletList", "bullet_list", "orderedList", "ordered_list", "taskList", "task_list"):
        lines = []
        for i, item in enumerate(c, int(a.get("start", 1) or 1)):
            if t.startswith("ordered"):
                marker = f"{i}. "
            elif t.startswith("task") or item.get("type") in ("taskItem", "task_item"):
                marker = "- [x] " if (item.get("attrs") or {}).get("checked") else "- [ ] "
            else:
                marker = "- "
            parts = [block(x, indent + "  ") for x in item.get("content") or []]
            parts = [p for p in parts if p]
            first = parts[0].lstrip() if parts else ""
            lines.append(indent + marker + first)
            lines.extend(parts[1:])
        return "\n".join(lines)
    if t == "blockquote":
        return "\n".join("> " + l for l in block({"type": "doc", "content": c}).splitlines())
    if t in ("codeBlock", "code_block"):
        return "```\n" + inline(c) + "\n```"
    if t in ("horizontalRule", "horizontal_rule"):
        return "---"
    return indent + inline(c) if c else ""


def body_to_md(fmt, body):
    if not body:
        return ""
    if "json" in (fmt or ""):
        try:
            return block(json.loads(body)).strip()
        except Exception:
            pass
    return body.strip()


# ---------- transcript ----------
def transcript_md(words_json, speaker_names):
    try:
        words = json.loads(words_json or "[]")
    except Exception:
        return ""
    if not isinstance(words, list) or not words:
        return ""
    turns, cur_spk, cur_txt, cur_start = [], object(), [], None
    for w in words:
        if not isinstance(w, dict):
            continue
        txt = w.get("punctuated_word") or w.get("text") or w.get("word") or ""
        spk = w.get("speaker", w.get("speaker_index", w.get("channel")))
        if "start_ms" in w:
            start = w["start_ms"] / 1000
        elif isinstance(w.get("start"), (int, float)):
            start = w["start"]
        else:
            start = None
        if spk != cur_spk and cur_txt:
            turns.append((cur_spk, cur_start, " ".join(cur_txt)))
            cur_txt = []
        if not cur_txt:
            cur_start = start
        cur_spk = spk
        cur_txt.append(txt.strip())
    if cur_txt:
        turns.append((cur_spk, cur_start, " ".join(cur_txt)))
    lines = []
    for spk, start, txt in turns:
        label = speaker_names.get(str(spk)) or (f"Speaker {spk}" if spk is not None else "Speaker")
        ts = ""
        if isinstance(start, (int, float)):
            secs = int(start)
            ts = f"[{secs // 3600:d}:{secs // 60 % 60:02d}:{secs % 60:02d}] "
        lines.append(f"**{ts}{label}:** {re.sub(r' +', ' ', txt)}")
    return "\n\n".join(lines)


def yaml_str(s):
    return json.dumps(s, ensure_ascii=False)


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s).strip()
    return re.sub(r"\s+", " ", s)[:90] or "Untitled meeting"


def render(con, s):
    sid = s["id"]
    start = parse_ts(s["started_at"]) or parse_ts(s["created_at"])
    end = parse_ts(s["ended_at"])
    title = s["title"].strip() or "Untitled meeting"

    people = [r[0] for r in con.execute(
        """SELECT COALESCE(NULLIF(p.display_name,''), NULLIF(h.name,''), NULLIF(p.email,''), h.email)
           FROM session_participants p LEFT JOIN humans h ON h.id=p.human_id AND h.deleted_at IS NULL
           WHERE p.session_id=? AND p.deleted_at IS NULL""", (sid,)) if r[0]]
    tags = [r[0] for r in con.execute(
        """SELECT t.name FROM session_tags st JOIN tags t ON t.id=st.tag_id
           WHERE st.session_id=? AND st.deleted_at IS NULL AND t.deleted_at IS NULL""", (sid,))]
    docs = con.execute(
        """SELECT kind, title, body_format, body FROM session_documents
           WHERE session_id=? AND deleted_at IS NULL ORDER BY sort_order, created_at""", (sid,)).fetchall()
    actions = con.execute(
        """SELECT status, text, due_at FROM action_items
           WHERE session_id=? AND deleted_at IS NULL ORDER BY source_order, created_at""", (sid,)).fetchall()
    transcripts = con.execute(
        """SELECT words_json, speaker_hints_json FROM transcripts
           WHERE session_id=? AND deleted_at IS NULL ORDER BY started_at_ms""", (sid,)).fetchall()

    fm = ["---", f"title: {yaml_str(title)}"]
    if start:
        fm.append(f"date: {start:%Y-%m-%d}")
        fm.append(f"start: {start:%Y-%m-%d %H:%M}")
    if end:
        fm.append(f"end: {end:%Y-%m-%d %H:%M}")
        if start:
            fm.append(f"duration_min: {max(0, int((end - start).total_seconds() // 60))}")
    if people:
        fm.append("participants: [" + ", ".join(yaml_str(p) for p in people) + "]")
    fm.append("tags: [" + ", ".join(yaml_str(t) for t in ["meeting"] + tags) + "]")
    fm.append(f"anarlog_id: {sid}")
    fm += ["reviewed: false", "---", ""]

    out = ["\n".join(fm), f"# {title}", ""]
    meta = []
    if start:
        meta.append(f"**When:** {start:%a %d %b %Y, %H:%M}" + (f"–{end:%H:%M}" if end else ""))
    if people:
        meta.append("**Who:** " + ", ".join(people))
    if meta:
        out += ["  \n".join(meta), ""]

    if actions:
        out += ["## Action items", ""]
        for st, txt, due in actions:
            box = "x" if st in ("done", "completed") else " "
            out.append(f"- [{box}] {txt.strip()}" + (f" (due {due[:10]})" if due else ""))
        out.append("")

    # Generated summaries first, then raw notes
    def rank(d):
        return 1 if d["kind"] in ("note", "raw", "memo") else 0
    for d in sorted(docs, key=rank):
        md = body_to_md(d["body_format"], d["body"])
        if not md:
            continue
        heading = d["title"].strip() or {"note": "My notes"}.get(d["kind"], d["kind"].replace("_", " ").title())
        out += [f"## {heading}", "", md, ""]

    tx_parts = []
    for words_json, hints in transcripts:
        names = {}
        try:
            for h in json.loads(hints or "[]"):
                if isinstance(h, dict):
                    k = h.get("speaker", h.get("speaker_index", h.get("channel")))
                    v = h.get("name") or h.get("label") or h.get("display_name")
                    if k is not None and v:
                        names[str(k)] = v
        except Exception:
            pass
        t = transcript_md(words_json, names)
        if t:
            tx_parts.append(t)
    if tx_parts:
        out += ["## Transcript", "", "<details><summary>Show transcript</summary>", "",
                "\n\n".join(tx_parts), "", "</details>", ""]

    return title, start, "\n".join(out).rstrip() + "\n"


def load_state():
    seen = {}
    for path in (LEGACY_STATE, STATE):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) >= 2:
                        seen.setdefault(parts[0], set()).add(parts[1])
        except OSError:
            pass
    return seen


def notes_on_disk():
    """{anarlog_id: (newest mtime, path)} for notes already in the notes folder, whoever wrote them (another install,
    an earlier version, a restore). Only the front matter is read."""
    out = {}
    for sub in ("Inbox", "Reviewed"):
        for d, _, files in os.walk(os.path.join(OUT, sub)):
            for f in files:
                if not f.endswith(".md"):
                    continue
                p = os.path.join(d, f)
                try:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        head = fh.read(2048)
                    m = re.search(r"^anarlog_id:\s*\"?([^\"\n]+?)\"?\s*$", head, re.M)
                    if m:
                        t = os.path.getmtime(p)
                        if t > out.get(m.group(1), (0, ""))[0]:
                            out[m.group(1)] = (t, p)
                except OSError:
                    continue
    return out


def write_new(path, content):
    base, ext = os.path.splitext(path)
    n = 1
    while True:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            n += 1
            path = f"{base} ({n}){ext}"
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        return path


def notify(msg):
    compat.notify(msg, "Meeting notes ready")


def main():
    if not os.path.exists(DB):
        return
    os.makedirs(INBOX, exist_ok=True)
    os.makedirs(os.path.join(OUT, "Reviewed"), exist_ok=True)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    seen = load_state()
    on_disk = notes_on_disk()
    now = dt.datetime.now().astimezone()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    sessions = con.execute(
        """SELECT s.*,
             MAX(s.updated_at,
                 COALESCE((SELECT MAX(updated_at) FROM session_documents d WHERE d.session_id=s.id), ''),
                 COALESCE((SELECT MAX(updated_at) FROM transcripts t WHERE t.session_id=s.id), ''),
                 COALESCE((SELECT MAX(updated_at) FROM action_items a WHERE a.session_id=s.id), '')
             ) AS last_touch,
             EXISTS(SELECT 1 FROM session_documents d WHERE d.session_id=s.id AND d.deleted_at IS NULL
                    AND d.kind <> 'note' AND length(d.body) > 20) AS has_summary
           FROM sessions s WHERE s.deleted_at IS NULL ORDER BY s.created_at""").fetchall()

    new, new_ids = [], []
    for s in sessions:
        last = parse_ts(s["last_touch"])
        settle = SUMMARY_SETTLE_MIN if s["has_summary"] else SETTLE_MIN
        if not last or now - last < dt.timedelta(minutes=settle):
            continue  # still being recorded / summarised
        if not s["has_summary"] and not s["ended_at"] and now - last < dt.timedelta(hours=STALE_NO_END_HOURS):
            continue
        title, start, content = render(con, s)
        if content.count("\n## ") == 0:
            continue  # nothing captured
        h = hashlib.sha256(content.encode()).hexdigest()[:16]
        prev = seen.get(s["id"], set())
        if h in prev:
            continue
        have = on_disk.get(s["id"])
        if not prev and have and have[0] >= last.timestamp():
            # already in the notes folder and nothing changed since it was written: adopt it, never write a copy
            with open(STATE, "a", encoding="utf-8") as f:
                f.write(f"{s['id']}\t{h}\t{os.path.relpath(have[1], OUT)}\t{now.isoformat()}\tadopted\n")
            continue
        stamp = f"{start:%Y-%m-%d %H%M}" if start else "undated"
        name = f"{stamp} - {safe_name(title)}"
        if prev:
            name += f" (updated {now:%Y-%m-%d %H%M})"
        path = write_new(os.path.join(INBOX, name + ".md"), content)
        with open(STATE, "a", encoding="utf-8") as f:
            f.write(f"{s['id']}\t{h}\t{os.path.relpath(path, OUT)}\t{now.isoformat()}\n")
        new.append(title)
        new_ids.append(s["id"])
        print(f"exported: {path}")

    if new:
        notify(new[0] if len(new) == 1 else f"{len(new)} meetings added to your Inbox")
        # in the background, one after the other: AI summary + missing actions per new meeting (Claude -> Gemini ->
        # Codex), the daily/weekly roll-up, then related emails/Drive docs and their attachments
        from meetings.core import jobs
        from meetings.core import taskq
        if not taskq.after_meetings(new_ids, "new recordings"):  # the dashboard isn't running: the old chain
            jobs.start_chain([*(["extract_actions.py", sid] for sid in new_ids), ["dedupe_actions.py", "--missing"], ["rollup.py"], ["enrich.py", "--missing"],
                              ["attachments.py", "--missing"]])


def maybe_gemini():
    """If a calendar meeting ended 15 min-3 h ago and has no notes, look for its Google Meet (Gemini) notes.
    Rate-limited and logged (append-only) so it never loops on meetings that simply weren't recorded."""
    import re as _re
    from meetings.web import server
    log_path = os.path.join(OUT, "Digests", "state", "gemini_auto.jsonl")
    from meetings.core import jobs
    attempts = [a for a in jobs.read_jsonl(log_path) if a.get("ts")]   # a broken line must not lift the rate limit
    now = dt.datetime.now().astimezone()
    if attempts and now - dt.datetime.fromisoformat(attempts[-1]["ts"]) < dt.timedelta(minutes=GEMINI_EVERY_MIN):
        return
    norm = lambda t: _re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    noted = {(str(m["date"]), norm(m["meta"].get("title"))) for m in server.all_notes().values()}
    tried = {}
    for a in attempts:
        for e in a.get("events", []):
            tried[e] = tried.get(e, 0) + 1
    events, _ = server.calendar_events(days_back=1, days_ahead=1)  # text-compared timestamps: keep a wide window
    due = []
    for e in events:
        if e["all_day"] or not e["end"] or e["date"] != f"{now:%Y-%m-%d}":
            continue
        end = dt.datetime.fromisoformat(f"{e['date']}T{e['end']}").astimezone()
        if dt.timedelta(minutes=15) <= now - end <= dt.timedelta(hours=3) \
                and (e["date"], norm(e["title"])) not in noted and tried.get(e["id"], 0) < 3:
            due.append(e)
    # ad-hoc calls (joined from a link, not on the calendar) have no event to wait for: sweep for new Meet notes
    # every GEMINI_SWEEP_MIN minutes during the working day
    sweeps = [a for a in attempts if a.get("sweep")]
    sweep = not due and 7 <= now.hour < 22 and (not sweeps or now - dt.datetime.fromisoformat(sweeps[-1]["ts"])
                                                >= dt.timedelta(minutes=GEMINI_SWEEP_MIN))
    if not due and not sweep:
        return
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "events": [e["id"] for e in due],
                            "titles": [e["title"] for e in due], "sweep": sweep}, ensure_ascii=False) + "\n")
    log = open(paths.log("meeting-digest.log"), "a")
    subprocess.Popen([*scripts.cmd("google_meet.py"), "--days", "1"],
                     stdout=log, stderr=log, start_new_session=True)
    print(f"gemini check started for: {', '.join(e['title'] for e in due)}" if due else "gemini check started: ad-hoc meetings sweep")


def maybe_calendar():
    """Google Calendar next to Anarlog's: google_calendar.py fetches only when its last copy is old (10 min with
    the Workspace CLI, an hour through Claude), so starting it every 5 minutes costs nothing in between."""
    from meetings.sources import google_calendar
    how = google_calendar.route()
    if not how or google_calendar.fresh(how):
        return
    log = open(paths.log("meeting-digest.log"), "a")
    subprocess.Popen([*scripts.cmd("google_calendar.py")], stdout=log, stderr=log, start_new_session=True)
    print(f"calendar: fetching Google Calendar ({how})")


def maybe_prep():
    """~30 min before each meeting with other attendees, fetch related emails/Drive docs (once per event)."""
    import glob as _glob
    from meetings.web import server
    log_path = os.path.join(OUT, "Digests", "state", "prep_auto.jsonl")
    from meetings.core import jobs
    done = {a.get("event") for a in jobs.read_jsonl(log_path)}
    now = dt.datetime.now().astimezone()
    events, _ = server.calendar_events(days_back=1, days_ahead=1)
    due = []
    for e in events:
        if e["all_day"] or not e["start"] or e["date"] != f"{now:%Y-%m-%d}" or e["id"] in done or not e.get("emails"):
            continue
        mins = (dt.datetime.fromisoformat(f"{e['date']}T{e['start']}").astimezone() - now).total_seconds() / 60
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"event:{e['id']}")
        if 0 < mins <= PREP_LEAD_MIN and not _glob.glob(os.path.join(OUT, "Digests", "email", f"{safe}__*.json")):
            due.append(e)
    if not due:
        return
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    log = open(paths.log("meeting-digest.log"), "a")
    for e in due[:3]:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "event": e["id"], "title": e["title"],
                                "start": e["start"]}, ensure_ascii=False) + "\n")
        subprocess.Popen([*scripts.cmd("enrich.py"), "--event", e["id"]],
                         stdout=log, stderr=log, start_new_session=True)
        print(f"prep started: {e['start']} {e['title']}")


if __name__ == "__main__":
    from meetings.core import jobs
    try:
        with jobs.job_lock("state", blocking=False) as got:   # the 5-minute job, the digest job and `meetings refresh`
            if not got:                                       # can overlap: the second one skips
                print("export: another run is in progress")
                sys.exit(0)
            maybe_calendar()
            main()
            maybe_gemini()
            maybe_prep()
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
