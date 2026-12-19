#!/usr/bin/env python3
"""Import notes and transcripts that any recorder exports (Otter, Fireflies, Zoom, Teams, Granola, plain notes)
from a "drop" folder into <notes folder>/Inbox. No AI, no network.

Usage: meetings drop_folder.py [--once] [--dry-run] [--folder PATH] [--every SECONDS] [--queue]
  --once      one pass, then exit (default: keep watching, one pass every --every seconds, default 60)
  --dry-run   print what would be imported; write nothing
  --folder    the drop folder (default: config.json "watch_folder", else <notes folder>/Drop, created if missing)
  --queue     after importing, ask the running dashboard's work queue for the usual follow-ups (summary, actions...)

Formats: .md .markdown .txt .vtt .srt .docx, and .json when it is a simple list of {speaker, text, start} lines.
- The source file is never modified or moved. Each import is a NEW note file (O_EXCL; " (2)" on a clash).
- Each source file has a stable id "drop-" + sha1(absolute path)[:12]: when it changes, a new note version with the
  same id is written and the dashboard shows the newest file for that id.
- What was imported is remembered in the append-only log <notes folder>/Digests/state/watch_folder.jsonl.
- Files changed less than SETTLE_SEC ago are left for the next pass (a recorder may still be writing them).
"""
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import zipfile
from xml.etree import ElementTree as ET

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import paths  # noqa: E402

SETTLE_SEC = 60
MAX_BYTES = 50 * 1024 * 1024
EXTS = (".md", ".markdown", ".txt", ".vtt", ".srt", ".docx", ".json")
TEMP_SUFFIXES = (".part", ".crdownload", ".download", ".tmp", ".partial")
STATE_NAME = "watch_folder.jsonl"
GENERIC_TITLES = {"", "recording", "transcript", "audio transcript", "meeting", "notes", "meeting notes", "untitled",
                  "audio", "zoom", "teams", "otter", "fireflies", "granola", "closed caption", "captions"}
MONTH_WORDS = {w: i for i, n in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                            "september", "october", "november", "december"), 1) for w in (n, n[:3])}
MONTH_WORDS["sept"] = 9


# ---------- locations ----------
def notes_root():
    return paths.NOTES


def default_folder(root=None):
    """config.json "watch_folder", else <notes>/Drop."""
    try:
        from meetings.core import config
        configured = str(config.CFG.get("watch_folder") or "").strip()
    except Exception:  # noqa: BLE001 - a broken config must not stop the import
        configured = ""
    if configured:
        return os.path.abspath(os.path.expanduser(configured))
    return os.path.join(root or notes_root(), "Drop")


def state_path(root=None):
    return os.path.join(root or notes_root(), "Digests", "state", STATE_NAME)


# ---------- small helpers ----------
def read_text(path):
    if hasattr(path, "read"):
        return decode(path.read(MAX_BYTES + 1))
    with open(path, "rb") as f:
        raw = f.read(MAX_BYTES + 1)
    return decode(raw)


def decode(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def ts_label(secs):
    secs = max(0, int(secs or 0))
    return f"[{secs // 3600:02d}:{secs // 60 % 60:02d}:{secs % 60:02d}]"


def clock(s):
    """'1:02' / '01:02:03' / '00:01:02.500' / '00:01:02,500' -> seconds (float), or None."""
    m = re.fullmatch(r"\s*(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?\s*", str(s or ""))
    if not m:
        return None
    h, mi, se, frac = int(m.group(1) or 0), int(m.group(2)), int(m.group(3)), m.group(4) or "0"
    return h * 3600 + mi * 60 + se + int(frac) / (10 ** len(frac))


def clean_inline(s):
    s = html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def yaml_str(s):
    return json.dumps(str(s), ensure_ascii=False)


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|#\n\r\t]+', " ", s).strip()
    return re.sub(r"\s+", " ", s)[:80].strip(" .") or "Meeting"


def name_like(s):
    """A plausible speaker label: 1-5 words, starts with a letter, not a sentence."""
    s = (s or "").strip()
    if not s or len(s) > 40 or not s[0].isalpha():
        return False
    words = s.split()
    return 1 <= len(words) <= 5 and not re.search(r"[.!?;,]$|https?|\d{3,}", s)


# ---------- transcripts ----------
def merge_turns(cues, max_unlabelled=60):
    """cues = [(start_secs|None, speaker|None, text)] -> turns with consecutive same-speaker cues merged.
    Unlabelled cues are grouped into paragraphs of about max_unlabelled seconds."""
    turns = []
    for start, spk, text in cues:
        text = text.strip()
        if not text:
            continue
        last = turns[-1] if turns else None
        same = last is not None and last["speaker"] == spk
        if same and spk is None and start is not None and last["start"] is not None and start - last["start"] > max_unlabelled:
            same = False
        if same:
            last["text"] += " " + text
        else:
            turns.append({"start": start, "speaker": spk, "text": text})
    return turns


def turns_md(turns):
    out = []
    for t in turns:
        ts = (ts_label(t["start"]) + " ") if t["start"] is not None else ""
        who = t["speaker"] or ("" if ts else "Speaker")
        label = f"{ts}{who}".strip()
        out.append(f"**{label}:** {re.sub(r' +', ' ', t['text'])}" if who else f"**{label}** {t['text']}")
    return "\n\n".join(out)


def speakers(turns):
    return list(dict.fromkeys(t["speaker"] for t in turns if t["speaker"]))


_TIMING = re.compile(r"((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)\s*-->\s*((?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)")


def split_speaker(text):
    """(speaker|None, text) from one cue's text: <v Name>, [Name], Name:, >> Name:."""
    m = re.match(r"\s*<v(?:\.[\w.-]+)?\s+([^>]+)>(.*)$", text, re.S)
    if m:
        return clean_inline(m.group(1)), clean_inline(m.group(2))
    text = clean_inline(text)
    text = re.sub(r"^(?:>>|-)\s*", "", text)
    m = re.match(r"^\[([^\]]{1,40})\]\s*:?\s*(.+)$", text) or re.match(r"^([^:]{1,40}):\s+(.+)$", text)
    if m and name_like(m.group(1)):
        return m.group(1).strip(), m.group(2).strip()
    return None, text


def parse_cues(text):
    """WebVTT or SRT -> (turns, end_secs)."""
    cues, end = [], 0.0
    for block in re.split(r"\n\s*\n", text):
        lines = [x for x in block.split("\n") if x.strip()]
        idx = next((i for i, x in enumerate(lines) if _TIMING.search(x)), None)
        if idx is None:
            continue  # WEBVTT header, NOTE, STYLE, REGION blocks
        m = _TIMING.search(lines[idx])
        start, stop = clock(m.group(1)), clock(m.group(2))
        end = max(end, stop or 0)
        body = " ".join(lines[idx + 1:])
        spk, said = split_speaker(body)
        cues.append((start, spk, said))
    return merge_turns(cues), end


_HEAD_TS = re.compile(r"^\[?([^\W\d_][^\[\]:]{0,40}?)\]?\s+\(?(\d{1,2}:\d{2}(?::\d{2})?)\)?$")
_INLINE = re.compile(r"^(?:\*\*)?(?:\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*[-–]?\s*)?(?:\*\*)?([^\W\d_][^:\[\]*]{0,40}?)(?:\*\*)?\s*"
                     r"(?:\((\d{1,2}:\d{2}(?::\d{2})?)\))?\s*:(?:\*\*)?\s+(.+)$")


def parse_plain_transcript(text):
    """Speaker-labelled plain text (Otter/Teams/Zoom .txt or .docx, "Name: text" lines) -> turns, or [] when the text
    does not look like a conversation (so ordinary notes are kept as notes)."""
    cues, cur, total, covered = [], None, 0, 0
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        total += len(line)
        m = _HEAD_TS.match(line)
        if m and name_like(m.group(1)):
            cur = [clock(m.group(2)), m.group(1).strip(), ""]
            cues.append(cur)
            covered += len(line)
            continue
        m = _INLINE.match(line)
        if m and name_like(m.group(2)):
            cur = [clock(m.group(1) or m.group(3)), m.group(2).strip(), m.group(4)]
            cues.append(cur)
            covered += len(line)
            continue
        if cur is not None:
            cur[2] = (cur[2] + " " + line).strip()
            covered += len(line)
    names = [c[1] for c in cues]
    distinct = set(names)
    if len(cues) < 4 or len(distinct) < 2 or len(distinct) == len(names) or not total or covered / total < 0.6:
        return []
    return merge_turns([(c[0], c[1], clean_inline(c[2])) for c in cues])


def parse_json_transcript(text):
    """A simple JSON export: {title?, date?, <list of {speaker, text, start}>}. (meta, turns) or (meta, [])."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}, []
    meta, items = {}, None
    if isinstance(data, dict):
        meta = {k: data[k] for k in ("title", "name", "date", "dateString", "created_at", "start_time") if isinstance(data.get(k), (str, int, float))}
        for k in ("sentences", "segments", "utterances", "transcript", "entries", "monologues"):
            if isinstance(data.get(k), list):
                items = data[k]
                break
    elif isinstance(data, list):
        items = data
    cues = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        said = next((it[k] for k in ("text", "sentence", "content", "raw_text", "words") if isinstance(it.get(k), str)), "")
        spk = next((it[k] for k in ("speaker_name", "speaker", "name", "participant") if isinstance(it.get(k), str)), None)
        start = None
        for k in ("start_time", "start", "startTime", "offset", "start_ms"):
            v = it.get(k)
            if isinstance(v, (int, float)):
                start = v / 1000 if k.endswith("ms") else v
                break
            if isinstance(v, str) and clock(v) is not None:
                start = clock(v)
                break
        if said:
            cues.append((start, (spk or "").strip() or None, clean_inline(said)))
    return meta, merge_turns(cues)


# ---------- Word ----------
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(path, preview_bytes=None):
    """Paragraphs of a .docx as Markdown-ish text (Title/Heading styles -> #, lists -> -)."""
    with zipfile.ZipFile(path) as z:
        info = z.getinfo("word/document.xml")
        if info.file_size > MAX_BYTES:
            raise ValueError("document too large")
        with z.open(info) as f:
            xml = f.read(preview_bytes) if preview_bytes is not None else f.read()
    markup = xml.replace(b"\0", b"")
    if b"<!DOCTYPE" in markup or b"<!ENTITY" in markup:
        raise ValueError("unexpected DTD in the document")
    if preview_bytes is not None and info.file_size > preview_bytes:
        parser = ET.XMLPullParser(events=("end",))
        parser.feed(xml)
        paragraphs = (p for _, p in parser.read_events() if p.tag == _W + "p")
    else:
        paragraphs = ET.fromstring(xml).iter(_W + "p")
    lines = []
    for p in paragraphs:
        parts = []
        for el in p.iter():
            if el.tag == _W + "t":
                parts.append(el.text or "")
            elif el.tag == _W + "tab":
                parts.append("\t")
            elif el.tag in (_W + "br", _W + "cr"):
                parts.append("\n")
        text = "".join(parts).strip()
        if not text:
            lines.append("")
            continue
        style = p.find(f"{_W}pPr/{_W}pStyle")
        val = (style.get(_W + "val") if style is not None else "") or ""
        level = 1 if val.lower() == "title" else (int(m.group(1)) if (m := re.match(r"(?i)heading\s*(\d)", val)) else 0)
        if level:
            text = "#" * min(level, 6) + " " + text.replace("\n", " ")
        elif p.find(f"{_W}pPr/{_W}numPr") is not None or val.lower().startswith("list"):
            text = "- " + text
        lines.append(text)
    return "\n".join(lines)


# ---------- metadata ----------
def parse_front_matter(text):
    """Front matter like digest.front_matter, plus YAML block lists ("key:\\n  - a\\n  - b"). (meta, body)."""
    m = re.match(r"---\n(.*?)\n---\n?", text, re.S)
    if not m:
        return {}, text
    meta, last = {}, None
    for line in m.group(1).splitlines():
        item = re.match(r"\s+-\s+(.*)$", line)
        if item and last is not None:
            if not isinstance(meta.get(last), list):
                meta[last] = []
            meta[last].append(item.group(1).strip().strip("\"'"))
            continue
        if ":" in line and not line.startswith((" ", "\t")):
            k, v = line.split(":", 1)
            v = v.strip()
            try:
                v = json.loads(v)
            except ValueError:
                if v.startswith("[") and v.endswith("]"):
                    v = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
                else:
                    v = v.strip("\"'")
            last = k.strip()
            meta[last] = v
    return meta, text[m.end():]


def _time_after(s, pos):
    """HH:MM right after a date in a name/string ('_1430', ' 14-30', 'T14:30', ' at 2.30 pm', ' 3pm')."""
    tail = s[pos:pos + 20]
    m = re.match(r"(?:[T _@,-]+|\s+at\s+)(\d{1,2})[:.h-]?(\d{2})(?:[:.-]?\d{2})?\s*([ap]\.?m\.?)?(?!\d)", tail, re.I) \
        or re.match(r"(?:[T _@,-]+|\s+at\s+)(\d{1,2})()\s*([ap]\.?m\.?)(?![a-z])", tail, re.I)
    if not m:
        return None, 0
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    ap = (m.group(3) or "").lower().replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None, 0
    return dt.time(h, mi), m.end()


def find_date(s):
    """(date, time|None, (start, end) span) of the first date in s, or (None, None, None).
    YYYY-MM-DD, YYYY_MM_DD, YYYYMMDD, 'Dec 14 2026', '14 December 2026', 'December 14, 2026'."""
    s = s or ""
    pats = [
        ("ymd", r"(?<!\d)(\d{4})[-_./](\d{1,2})[-_./](\d{1,2})(?!\d)"),
        ("ymd", r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
        ("mdy", r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})(?!\d)"),
        ("dmy", r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})(?!\d)"),
    ]
    best = None
    for kind, pat in pats:
        for m in re.finditer(pat, s):
            try:
                if kind == "ymd":
                    d = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                elif kind == "mdy":
                    d = dt.date(int(m.group(3)), MONTH_WORDS[m.group(1).lower()], int(m.group(2)))
                else:
                    d = dt.date(int(m.group(3)), MONTH_WORDS[m.group(2).lower()], int(m.group(1)))
            except (KeyError, ValueError):
                continue
            if best is None or m.start() < best[2][0]:
                tm, extra = _time_after(s, m.end())
                best = (d, tm, (m.start(), m.end() + extra))
            break
    if best is None and (m := re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[T_-]?(\d{2})(\d{2})(\d{2})?(?!\d)", s)):
        try:   # 20261214-153000 / 20261214T1530
            best = (dt.date(int(m[1]), int(m[2]), int(m[3])), dt.time(int(m[4]), int(m[5])), m.span())
        except ValueError:
            pass
    return best if best else (None, None, None)


def title_from_name(filename):
    """File name without extensions and date/time -> (title, date|None, time|None)."""
    base = os.path.basename(filename)
    while True:
        stem, ext = os.path.splitext(base)
        if ext.lower() in (*EXTS, ".transcript", ".captions", ".cc") and stem:
            base = stem
            continue
        break
    d, tm, span = find_date(base)
    if d is None and (m := re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[T_-]?(\d{2})(\d{2})(\d{2})?(?!\d)", base)):
        try:
            d, tm, span = dt.date(int(m[1]), int(m[2]), int(m[3])), dt.time(int(m[4]), int(m[5])), m.span()
        except ValueError:
            pass
    utc = False
    if span:
        utc = base[max(0, span[0] - 3):span[0]].upper() == "GMT"
        base = base[:span[0] - (3 if utc else 0)] + " " + base[span[1]:]
    if utc and d and tm:   # Zoom: GMT20261214-153000 is UTC
        local = dt.datetime.combine(d, tm, tzinfo=dt.timezone.utc).astimezone()
        d, tm = local.date(), local.time().replace(second=0, microsecond=0)
    title = re.sub(r"[_]+", " ", base)
    title = re.sub(r"(?i)\b(?:transcript|captions?|recording)\b\s*$", "", title.strip(" -–—|,.()[]"))
    title = re.sub(r"\s+", " ", title).strip(" -–—|,.()[]")
    return title, d, tm


def parse_when(v):
    """'2026-12-14', '2026-12-14 15:30', '2026-12-14T15:30:00Z', 'Dec 14 2026 3pm', epoch ms -> (date, time|None)."""
    if isinstance(v, (int, float)) and v > 0:
        x = dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v)
        return x.date(), x.time().replace(second=0, microsecond=0)
    s = str(v or "").strip()
    if not s:
        return None, None
    try:
        x = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if x.tzinfo:
            x = x.astimezone().replace(tzinfo=None)
        has_time = bool(re.search(r"\d[T ]\d{1,2}:\d{2}", s))
        return x.date(), (x.time().replace(second=0, microsecond=0) if has_time else None)
    except ValueError:
        pass
    d, tm, _ = find_date(s)
    return d, tm


def as_list(v):
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [x.strip() for x in re.split(r"[,;]", v) if x.strip()]
    return []


# ---------- note body ----------
ACTION_HEAD = re.compile(r"(?i)\b(action items?|actions|next steps|to-?dos?|follow[- ]?ups?|tasks)\b")
TRANSCRIPT_HEAD = re.compile(r"(?i)\btranscript\b")


def action_lines(text):
    out = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(?:[-*+•]|\d+[.)])\s+(?:\[([ xX])\]\s*)?(.+)$", line)
        done, task = (m.group(1) or " ", m.group(2)) if m else (" ", line)
        task = re.sub(r"\s+", " ", task).strip()
        owner = ""
        om = re.search(r"\s*[\(\[](?:owner|assignee|assigned to)\s*:?\s*([^)\]]+)[\)\]]", task, re.I)
        if om:
            owner, task = om.group(1).strip(), (task[:om.start()] + task[om.end():]).strip()
        elif (om := re.match(r"^@([\w.-]+(?: [A-Z][\w.-]+)?)[:\s-]+(.+)$", task)):
            owner, task = om.group(1), om.group(2)
        due = ""
        dm = re.search(r"\s*\((?:due|by)\s*:?\s*(\d{4}-\d{2}-\d{2})\)", task, re.I)
        if dm:
            due, task = dm.group(1), (task[:dm.start()] + task[dm.end():]).strip()
        task = task.replace("[", "(").replace("]", ")")
        if task:
            out.append(f"- [{'x' if done in 'xX' else ' '}] {task}" + (f" [owner: {owner}]" if owner else "")
                       + (f" (due {due})" if due else ""))
    return out


def sections_from_markdown(text):
    """Markdown body -> (title from the first H1 or '', [(heading, content)]). Preamble before any heading is 'Notes'."""
    lines = text.split("\n")
    heads = [(i, len(m.group(1)), m.group(2).strip()) for i, x in enumerate(lines) if (m := re.match(r"^(#{1,6})\s+(.+?)\s*#*$", x))]
    title = ""
    if heads and heads[0][1] == 1 and sum(1 for h in heads if h[1] == 1) == 1:
        title = heads[0][2]
        lines[heads[0][0]] = ""
        heads = heads[1:]
    level = min((h[1] for h in heads), default=2)
    secs, cur, buf = [], "Notes", []
    starts = {i: h for i, _, h in [(i, lv, h) for i, lv, h in heads if lv == level]}
    for i, x in enumerate(lines):
        if i in starts:
            if "\n".join(buf).strip():
                secs.append((cur, "\n".join(buf).strip()))
            cur, buf = starts[i], []
            continue
        m = re.match(r"^(#{1,6})\s+(.+)$", x)
        if m:   # a deeper heading inside a section: keep it below the section level (### or deeper)
            x = "#" * min(6, 3 + len(m.group(1)) - level - 1) + " " + m.group(2)
        buf.append(x)
    if "\n".join(buf).strip():
        secs.append((cur, "\n".join(buf).strip()))
    return title, secs


def build_body(text, prefer_transcript=False):
    """Plain/Markdown text -> (title_from_heading, summary_sections, action_lines, transcript_turns, transcript_raw)."""
    if prefer_transcript or not re.search(r"(?m)^#{1,6}\s", text):
        turns = parse_plain_transcript(text)
        if turns:
            title = ""
            if (m := re.match(r"\s*#\s+(.+)", text)):
                title = m.group(1).strip()
            return title, [], [], turns, ""
    title, secs = sections_from_markdown(text)
    summary, actions, turns, raw_tx = [], [], [], ""
    for head, content in secs:
        if TRANSCRIPT_HEAD.search(head):
            t = parse_plain_transcript(content)
            if t:
                turns += t
            else:
                raw_tx = (raw_tx + "\n\n" + content).strip()
        elif ACTION_HEAD.search(head) and len(head) < 60:
            actions += action_lines(content)
        else:
            t = parse_plain_transcript(content) if head == "Notes" else []
            if t:
                turns += t
            else:
                summary.append((head, content))
    return title, summary, actions, turns, raw_tx


# ---------- one file ----------
def note_id(path):
    return "drop-" + hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()[:12]


def parse_file(path, *, source=None, modified=None):
    """Everything needed for a note, or None when the file has nothing usable (e.g. an unrelated .json)."""
    ext = os.path.splitext(path)[1].lower()
    source = path if source is None else source
    meta, title_h, summary, actions, turns, raw_tx, end_secs = {}, "", [], [], [], "", 0
    if ext in (".vtt", ".srt"):
        turns, end_secs = parse_cues(read_text(source))
    elif ext == ".json":
        meta, turns = parse_json_transcript(read_text(source))
        if not turns:
            return None
        if meta.get("name") and not meta.get("title"):
            meta["title"] = meta["name"]
        meta["date"] = meta.get("date") or meta.get("dateString") or meta.get("start_time") or meta.get("created_at")
    else:
        text = docx_text(source) if ext == ".docx" else read_text(source)
        if ext in (".md", ".markdown", ".txt"):
            meta, text = parse_front_matter(text)
        title_h, summary, actions, turns, raw_tx = build_body(text)
    if not (summary or actions or turns or raw_tx):
        return None
    if turns and not end_secs:
        end_secs = max((t["start"] or 0 for t in turns), default=0)
    name_title, name_d, name_t = title_from_name(path)
    title = str(meta.get("title") or "").strip() or title_h or name_title
    d, tm = parse_when(meta.get("start")) if meta.get("start") else (None, None)
    if d is None:
        d, tm2 = parse_when(meta.get("date"))
        tm = tm or tm2
    if d is not None and tm is None and isinstance(meta.get("start"), str) and (m := re.fullmatch(r"(\d{1,2}):(\d{2})", meta["start"].strip())):
        tm = dt.time(int(m[1]) % 24, int(m[2]) % 60)
    if d is None:
        d, tm = name_d, name_t
    elif tm is None and d == name_d:
        tm = name_t
    duration = int(meta.get("duration_min") or 0) if str(meta.get("duration_min") or "").isdigit() else 0
    duration = duration or (round(end_secs / 60) if end_secs else 0)
    if d is None:   # last resort: the file's modification time (the export usually happens right after the call)
        mt = dt.datetime.fromtimestamp(os.path.getmtime(path) if modified is None else modified) - dt.timedelta(minutes=duration)
        d, tm = mt.date(), mt.time().replace(second=0, microsecond=0)
    if title.strip().lower() in GENERIC_TITLES:
        title = f"Recorded meeting {tm:%H:%M}" if tm else "Recorded meeting"
    people = as_list(meta.get("participants") or meta.get("attendees")) or speakers(turns)
    return {"title": title[:200], "date": d, "time": tm, "duration": duration, "people": people[:30],
            "summary": summary, "actions": actions, "turns": turns, "raw_transcript": raw_tx, "format": ext.lstrip(".")}


def render_note(info, nid, source_path):
    d, tm = info["date"], info["time"]
    fm = ["---", f"title: {yaml_str(info['title'])}", f"date: {d:%Y-%m-%d}"]
    if tm:
        fm.append(f"start: {d:%Y-%m-%d} {tm:%H:%M}")
        if info["duration"]:
            e = dt.datetime.combine(d, tm) + dt.timedelta(minutes=info["duration"])
            fm.append(f"end: {e:%Y-%m-%d %H:%M}")
    if info["duration"]:
        fm.append(f"duration_min: {info['duration']}")
    if info["people"]:
        fm.append("participants: [" + ", ".join(yaml_str(p) for p in info["people"]) + "]")
    fm += ['tags: ["meeting", "drop"]', f"anarlog_id: {nid}", f"source_file: {yaml_str(os.path.abspath(source_path))}",
           f"imported_from: {yaml_str(info['format'])}", "reviewed: false", "---", ""]
    out = ["\n".join(fm), f"# {info['title']}", ""]
    meta = [f"**When:** {d:%a %d %b %Y}" + (f", {tm:%H:%M}" if tm else "")]
    if info["people"]:
        meta.append("**Who:** " + ", ".join(info["people"]))
    out += ["  \n".join(meta), ""]
    if info["actions"]:
        out += ["## Action items", "", *info["actions"], ""]
    for head, content in info["summary"]:
        out += [f"## {head}", "", content, ""]
    tx = turns_md(info["turns"]) if info["turns"] else info["raw_transcript"]
    if tx:
        out += ["## Transcript", "", "<details><summary>Show transcript</summary>", "", tx, "", "</details>", ""]
    return "\n".join(out).rstrip() + "\n"


def write_new(path, content):
    """Create path with O_EXCL; 'name (2).md', 'name (3).md'... if taken. Never overwrites."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    base, ext = os.path.splitext(path)
    for n in range(1, 1000):
        p = path if n == 1 else f"{base} ({n}){ext}"
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return p
    raise RuntimeError(f"could not create a new file like {path}")


# ---------- the log ----------
def read_log(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if isinstance(r, dict):
                        out.append(r)
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def append_log(path, rec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rec = {"ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **rec}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


class _Lock:
    """One pass at a time (a lock on Digests/state/.watch_folder.lock; flock on macOS/Linux, msvcrt on Windows)."""
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.f = open(os.path.join(folder, ".watch_folder.lock"), "a+")
        self.ok = False

    def __enter__(self):
        try:
            import fcntl
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.ok = True
            except OSError:
                self.ok = False
        except ImportError:
            import msvcrt
            try:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                self.ok = True
            except OSError:
                self.ok = False
        return self.ok

    def __exit__(self, *exc):
        if self.ok:
            try:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_UN)
            except ImportError:
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        self.f.close()


# ---------- a pass ----------
def save_import(root, info, rec, *, updated=False, dry_run=False, out=print):
    """Write the common note format and import log entry."""
    src, nid = rec["path"], note_id(rec["path"])
    stamp = f"{info['date']:%Y-%m-%d}" + (f" {info['time']:%H%M}" if info["time"] else "")
    name = f"{stamp} - {safe_name(info['title'])}"
    if updated:
        name += f" (updated {dt.datetime.now():%Y-%m-%d %H%M})"
    if dry_run:
        out(f"would import: {src} -> Inbox/{name}.md ({nid})")
        return src, "", nid
    note = write_new(os.path.join(root, "Inbox", name + ".md"), render_note(info, nid, src))
    append_log(state_path(root), {**rec, "status": "imported", "id": nid, "note": os.path.relpath(note, root),
                                  "title": info["title"], "date": str(info["date"])})
    out(f"imported: {src} -> {note} ({nid})")
    return src, note, nid


def candidates(folder):
    for dirpath, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")))
        for fn in sorted(files):
            low = fn.lower()
            if fn.startswith((".", "~$", "~")) or low.endswith(TEMP_SUFFIXES) or not low.endswith(EXTS):
                continue
            yield os.path.join(dirpath, fn)


def run_once(folder=None, root=None, dry_run=False, settle=SETTLE_SEC, now=None, out=print):
    """One pass. Returns (imported [(source, note path, id)], errors [(source, message)])."""
    root = root or notes_root()
    folder = os.path.abspath(folder or default_folder(root))
    if not dry_run:
        os.makedirs(folder, exist_ok=True)
    if not os.path.isdir(folder):
        return [], []
    log_path = state_path(root)
    log = read_log(log_path)
    fast = {(r.get("path"), r.get("size"), r.get("mtime_ns")) for r in log}
    done = {(r.get("path"), r.get("sha1")) for r in log if r.get("status") in ("imported", "skipped", "error")}
    versions = {}
    for r in log:
        if r.get("status") == "imported":
            versions[r.get("path")] = versions.get(r.get("path"), 0) + 1
    now = now if now is not None else time.time()
    imported, errors = [], []
    for src in candidates(folder):
        try:
            st = os.stat(src)
        except OSError:
            continue
        apath = os.path.abspath(src)
        if now - st.st_mtime < settle or st.st_size == 0:
            continue   # still being written (or empty): next pass
        if (apath, st.st_size, st.st_mtime_ns) in fast:
            continue
        rec = {"path": apath, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        if st.st_size > MAX_BYTES:
            if not dry_run:
                append_log(log_path, {**rec, "sha1": "", "status": "skipped", "why": "too large"})
            continue
        try:
            with open(src, "rb") as f:
                sha = hashlib.sha1(f.read()).hexdigest()
        except OSError:
            continue
        rec["sha1"] = sha
        if (apath, sha) in done:   # touched but not changed
            if not dry_run:
                append_log(log_path, {**rec, "status": "unchanged"})
            continue
        nid = note_id(apath)
        try:
            info = parse_file(src)
        except Exception as ex:  # noqa: BLE001 - one broken file must not stop the others
            errors.append((src, str(ex)))
            print(f"error: {src}: {ex}", file=sys.stderr, flush=True)
            if not dry_run:
                append_log(log_path, {**rec, "status": "error", "error": str(ex)[:300], "id": nid})
            continue
        if info is None:
            if not dry_run:
                append_log(log_path, {**rec, "status": "skipped", "why": "nothing to import", "id": nid})
            continue
        imported.append(save_import(root, info, rec, updated=bool(versions.get(apath)), dry_run=dry_run, out=out))
        if not dry_run:
            versions[apath] = versions.get(apath, 0) + 1
    return imported, errors


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv

    def val(flag, default=None):
        if flag in argv:
            i = argv.index(flag) + 1
            if i < len(argv) and not argv[i].startswith("--"):
                return argv[i]
        return default
    folder = val("--folder")
    folder = os.path.abspath(os.path.expanduser(folder)) if folder else None
    dry, once, queue = "--dry-run" in argv, "--once" in argv or "--dry-run" in argv, "--queue" in argv
    try:
        every = max(10, int(val("--every", "60")))
    except ValueError:
        every = 60
    root = notes_root()
    while True:
        with _Lock(os.path.dirname(state_path(root))) as got:
            if not got:
                print("watch folder: another run is in progress")
                imported, errors = [], []
            else:
                imported, errors = run_once(folder, root, dry_run=dry)
        if imported and queue and not dry:
            try:
                from meetings.core import taskq
                taskq.after_meetings([i for _, _, i in imported], "drop folder")
            except Exception as ex:  # noqa: BLE001 - the notes are imported either way
                print(f"watch folder: follow-ups not queued ({ex})", file=sys.stderr)
        if once:
            return 1 if errors else 0
        time.sleep(every)


if __name__ == "__main__":
    sys.exit(main())
