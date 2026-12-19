#!/usr/bin/env python3
"""Daily meeting digest: summarises the last 7 days of meeting notes with the
Claude CLI and writes a self-contained HTML dashboard to
<notes folder>/Digests/YYYY-MM-DD.html (never overwrites).

Usage: meetings digest.py [--date YYYY-MM-DD] [--open]
"""
import datetime as dt
import html
import json
import os
import re
import sys

from meetings.core import compat  # noqa: E402
from meetings.core import paths  # noqa: E402

ROOT = paths.NOTES
OUT_DIR = os.path.join(ROOT, "Digests")
CLAUDE = paths.tool("claude", "CLAUDE_BIN")
AGY = paths.tool("agy", "AGY_BIN")
WINDOW_DAYS = 7
MAX_CHARS_PER_MEETING = 14000

SCHEMA = {
    "type": "object",
    "required": ["daily", "weekly", "unsummarised"],
    "properties": {
        "daily": {"type": "object", "required": ["headline", "summary", "highlights", "decisions", "risks"],
                  "properties": {"headline": {"type": "string"}, "summary": {"type": "string"},
                                 "highlights": {"type": "array", "items": {"type": "string"}},
                                 "decisions": {"type": "array", "items": {"type": "string"}},
                                 "risks": {"type": "array", "items": {"type": "string"}}}},
        "weekly": {"type": "object", "required": ["headline", "summary", "themes", "decisions", "follow_ups"],
                   "properties": {"headline": {"type": "string"}, "summary": {"type": "string"},
                                  "themes": {"type": "array", "items": {"type": "object", "required": ["title", "detail"],
                                             "properties": {"title": {"type": "string"}, "detail": {"type": "string"}}}},
                                  "decisions": {"type": "array", "items": {"type": "string"}},
                                  "follow_ups": {"type": "array", "items": {"type": "string"}}}},
        "unsummarised": {"type": "array", "items": {"type": "object", "required": ["id", "tldr", "key_points"],
                         "properties": {"id": {"type": "string"}, "tldr": {"type": "string"},
                                        "key_points": {"type": "array", "items": {"type": "string"}}}}},
    },
}

PROMPT = """You are writing the daily and weekly roll-up of a meeting digest for {today:%A %d %B %Y} ("today" = {today:%Y-%m-%d}).
Each meeting below has ALREADY been summarised by the note-taking app (Anarlog), with its action items.
Do NOT re-summarise meetings individually; synthesise ACROSS them:
- daily: today's meetings only (if none today, say so briefly and leave lists empty).
- weekly: all meetings in the last {days} days: recurring themes, key decisions, what needs follow-up (use the open action items).
- unsummarised: ONLY for meetings marked summarised="no": a one-sentence tldr and 3-5 key points from the raw notes. Otherwise return [].

Be specific and concise; use names, numbers and dates from the material. Do not invent facts.
Write in the language the meetings were held in.

{meetings}"""


def front_matter(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                v = v.strip()
                try:
                    v = json.loads(v)
                except Exception:
                    pass
                meta[k.strip()] = v
    return meta, text[m.end():] if m else text


def split_sections(body):
    """Split an exported note into Anarlog's summary, action items, my notes and transcript."""
    secs, cur = {}, None
    for line in body.splitlines():
        m = re.match(r"## (.+)", line)
        if m:
            cur = m.group(1).strip()
            secs[cur] = []
        elif cur:
            secs[cur].append(line)
    secs = {k: "\n".join(v).strip() for k, v in secs.items()}
    actions = []
    for line in secs.pop("Action items", "").splitlines():
        m = re.match(r"- \[([ xX])\] (.*?)(?: \[owner: ([^\]]+)\])?(?: \(due (\d{4}-\d{2}-\d{2})\))?$", line.strip())
        if m:
            actions.append({"task": m.group(2), "done": m.group(1) != " ", "owner": m.group(3) or "",
                            "due": m.group(4) or ""})
    notes = secs.pop("My notes", "")
    transcript = re.sub(r"</?details>|<summary>.*?</summary>", "", secs.pop("Transcript", "")).strip()
    summary = "\n\n".join(f"### {k}\n{v}" if k.lower() != "summary" else v for k, v in secs.items() if v)
    return {"summary": summary, "actions": actions, "notes": notes, "transcript": transcript}


def collect(today):
    start = today - dt.timedelta(days=WINDOW_DAYS - 1)
    latest = {}
    for sub in ("Inbox", "Reviewed"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, sub)):
            for f in sorted(files):
                if not f.endswith(".md"):
                    continue
                p = os.path.join(dirpath, f)
                try:   # one unreadable note must not stop the roll-up
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        meta, body = front_matter(fh.read())
                except OSError:
                    continue
                try:
                    d = dt.date.fromisoformat(str(meta.get("date", "")))
                except ValueError:
                    continue
                if not (start <= d <= today):
                    continue
                if __import__("meetings.core.config", fromlist=["_"]).hidden(meta.get("title")):
                    continue
                if meta.get("demo") is True or str(meta.get("anarlog_id") or "").startswith("demo-"):
                    continue   # demo meetings already have their summaries; never pay AI for them
                mid = str(meta.get("anarlog_id") or p)
                prev = latest.get(mid)
                if prev is None or os.path.getmtime(p) >= os.path.getmtime(prev["path"]):
                    latest[mid] = {"id": mid, "path": p, "date": d, "meta": meta, "body": body,
                                   "reviewed": sub == "Reviewed", **split_sections(body)}
    return sorted(latest.values(), key=lambda m: str(m["meta"].get("start", m["date"])))


LAST_PROVIDER = None


def run_structured_llm(prompt, schema):
    """Structured summary via llm.py: Antigravity (Gemini, sandboxed) -> Codex -> Claude.
    MEETING_LLM=codex|agy|antigravity|claude forces one provider; MEETINGS_LLM_ORDER sets a custom order."""
    global LAST_PROVIDER
    from meetings.core import llm
    pref = os.environ.get("MEETING_LLM", "auto").lower()
    order = ["antigravity" if pref == "agy" else pref] if pref in ("codex", "agy", "antigravity", "claude") else None
    data, LAST_PROVIDER = llm.run_json(prompt, schema, order=order)
    print(f"{dt.datetime.now():%F %T} summary written by {LAST_PROVIDER}", flush=True)
    return data


def ask_claude(today, meetings):
    blocks = []
    for m in meetings:
        acts = "\n".join(f"- [{'x' if a['done'] else ' '}] {a['task']}" + (f" (due {a['due']})" if a['due'] else "")
                         for a in m["actions"]) or "(none)"
        if m["summary"]:
            content = f"Summary:\n{m['summary']}\n\nAction items:\n{acts}"
        else:  # fallback: Anarlog had no summary for this one
            content = (f"Raw notes:\n{m['notes']}\n\nAction items:\n{acts}\n\nTranscript excerpt:\n"
                       f"{m['transcript'][:MAX_CHARS_PER_MEETING]}")
        meta = m["meta"]
        blocks.append(f"<meeting id=\"{m['id']}\" date=\"{m['date']}\" time=\"{str(meta.get('start',''))[11:16]}\" "
                      f"title={json.dumps(meta.get('title', ''))} participants={json.dumps(', '.join(meta.get('participants') or []))} "
                      f"summarised=\"{'yes' if m['summary'] else 'no'}\">\n{content}\n</meeting>")
    prompt = PROMPT.format(today=today, days=WINDOW_DAYS, meetings="\n\n".join(blocks))
    return run_structured_llm(prompt, SCHEMA)


# ---------------- HTML ----------------
def e(s):
    return html.escape(str(s or ""))


def lis(items, cls=""):
    items = [i for i in items or [] if i]
    if not items:
        return ""
    return f'<ul class="{cls}">' + "".join(f"<li>{e(i)}</li>" for i in items) + "</ul>"


def md_inline(t):
    t = e(t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![*\w])\*(?!\s)(.+?)\*", r"<em>\1</em>", t)
    t = re.sub(r"`(.+?)`", r"<code>\1</code>", t)
    return re.sub(r"\[(.+?)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', t)


def md_to_html(md):
    """Small Markdown renderer for Anarlog summaries: headings, nested lists, checkboxes, quotes, paragraphs."""
    out, stack = [], []
    def close_to(level):
        while len(stack) > level:
            out.append(f"</{stack.pop()}>")
    for raw in md.splitlines():
        if not raw.strip():
            continue
        m = re.match(r"^(\s*)([-*+]|\d+\.)\s+(.*)", raw)
        if m:
            depth = len(m.group(1).replace("\t", "  ")) // 2 + 1
            tag = "ol" if m.group(2)[0].isdigit() else "ul"
            close_to(depth)
            if len(stack) == depth and stack[-1] != tag:  # a numbered list right after a bulleted one (or back)
                close_to(depth - 1)
            while len(stack) < depth:
                stack.append(tag); out.append(f"<{tag}>")
            txt = m.group(3)
            cb = re.match(r"\[([ xX])\]\s+(.*)", txt)
            if cb:
                txt = ("☑ " if cb.group(1) != " " else "☐ ") + cb.group(2)
            out.append(f"<li>{md_inline(txt)}</li>")
            continue
        close_to(0)
        h = re.match(r"^(#{1,6})\s+(.*)", raw)
        if h:
            out.append(f"<h4>{md_inline(h.group(2))}</h4>")
        elif raw.startswith(">"):
            out.append(f"<blockquote>{md_inline(raw.lstrip('> '))}</blockquote>")
        elif raw.strip() != "---":
            out.append(f"<p>{md_inline(raw.strip())}</p>")
    close_to(0)
    return "\n".join(out)


def render(today, meetings, d):
    by_id = {m["id"]: m for m in meetings}
    fallback = {s.get("id"): s for s in d.get("unsummarised", [])}
    actions = [{"task": a["task"], "due": a["due"], "status": "done" if a["done"] else "open",
                "meeting_id": m["id"]} for m in meetings for a in m["actions"]]
    open_actions = [a for a in actions if a.get("status") != "done"]
    today_meetings = [m for m in meetings if m["date"] == today]
    total_min = sum(int(m["meta"].get("duration_min") or 0) for m in meetings)

    def meeting_card(m):
        if m["summary"]:
            body = f'<div class="summary">{md_to_html(m["summary"])}</div>'
        else:
            fb = fallback.get(m["id"], {})
            body = (f'<p class="tldr">{e(fb.get("tldr", ""))}</p>{lis(fb.get("key_points"))}'
                    '<p class="note">No Anarlog summary — drafted by Claude from your notes.</p>')
        meta = m["meta"]
        t = str(meta.get("start", ""))[11:16]
        endt = str(meta.get("end", ""))[11:16]
        people = meta.get("participants") or []
        if isinstance(people, str):
            people = [people]
        my_actions = [a for a in actions if a.get("meeting_id") == m["id"]]
        href = "file://" + m["path"].replace(" ", "%20")
        return f"""
      <article class="meeting" data-date="{m['date']}">
        <header>
          <div class="when"><span class="day">{m['date']:%a %d %b}</span>{f'<span class="time">{t}{"–" + endt if endt else ""}</span>' if t else ''}</div>
          <h3>{e(meta.get('title', 'Untitled'))}</h3>
          <div class="chips">{''.join(f'<span class="chip">{e(p)}</span>' for p in people[:6])}
            {'<span class="chip ok">Reviewed</span>' if m['reviewed'] else '<span class="chip warn">In inbox</span>'}</div>
        </header>
        {body}
        {('<h4>Action items</h4>' + lis([('☑ ' if a['status'] == 'done' else '☐ ') + a['task'] for a in my_actions], 'mini-actions')) if my_actions else ''}
        <a class="open" href="{e(href)}">Open full notes →</a>
      </article>"""

    def action_row(a, i):
        m = by_id.get(a.get("meeting_id"), {})
        title = m.get("meta", {}).get("title", "") if m else ""
        key = re.sub(r"\W+", "-", (a.get("task", "") + a.get("meeting_id", "")).lower())[:120]
        done = a.get("status") == "done"
        return f"""
        <li class="action" data-owner="{e(title)}" data-key="{e(key)}">
          <label><input type="checkbox" {'checked' if done else ''}><span class="task">{e(a.get('task'))}</span></label>
          <div class="ameta"><span class="owner">{e(title or 'Meeting')}</span>
            <span>{m['date']:%a %d %b}</span>
            {f'<span class="due">Due {e(a.get("due"))}</span>' if a.get('due') else ''}</div>
        </li>"""

    sorted_actions = sorted(actions, key=lambda a: (a.get("status") == "done", a.get("due") or "9999",
                                                    str(by_id[a["meeting_id"]]["date"])))
    owners = sorted({by_id[a["meeting_id"]]["meta"].get("title", "") for a in actions})
    daily, weekly = d.get("daily", {}), d.get("weekly", {})
    week_start = today - dt.timedelta(days=WINDOW_DAYS - 1)

    themes = "".join(f'<div class="theme"><h4>{e(t.get("title"))}</h4><p>{e(t.get("detail"))}</p></div>'
                     for t in weekly.get("themes", []))

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Meeting Digest · {today:%d %b %Y}</title>
<style>
:root {{
  --bg:#f6f5f2; --surface:#ffffff; --surface-2:#f0eee9; --text:#1d1c1a; --muted:#6b6860; --line:#e4e1da;
  --accent:#3b5bdb; --accent-soft:#e7ecff; --ok:#2b8a3e; --ok-soft:#e6f4ea; --warn:#b35c00; --warn-soft:#fff1e0;
  --high:#c92a2a; --high-soft:#ffe9e9; --shadow:0 1px 2px rgba(20,20,10,.05),0 4px 16px rgba(20,20,10,.04);
}}
@media (prefers-color-scheme: dark) {{ :root {{
  --bg:#141413; --surface:#1d1d1b; --surface-2:#262624; --text:#ecebe6; --muted:#a19e95; --line:#33322f;
  --accent:#8ea4ff; --accent-soft:#232a45; --ok:#69c07b; --ok-soft:#1b2e20; --warn:#f0a14a; --warn-soft:#33261a;
  --high:#ff8787; --high-soft:#3a1f1f; --shadow:none; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text);
  font:15px/1.6 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Inter,sans-serif; -webkit-font-smoothing:antialiased; }}
.wrap {{ max-width:1080px; margin:0 auto; padding:40px 24px 80px; }}
.top {{ display:flex; justify-content:space-between; align-items:flex-end; gap:16px; flex-wrap:wrap; margin-bottom:28px; }}
.eyebrow {{ color:var(--muted); font-size:13px; letter-spacing:.06em; text-transform:uppercase; margin:0 0 6px; }}
h1 {{ font-size:32px; line-height:1.15; margin:0; letter-spacing:-.02em; font-weight:650; }}
h2 {{ font-size:20px; margin:0 0 14px; letter-spacing:-.01em; }}
h3 {{ font-size:17px; margin:4px 0 8px; line-height:1.3; }}
h4 {{ font-size:12px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); margin:16px 0 6px; }}
.stats {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin:0 0 28px; }}
.stat {{ background:var(--surface); border:1px solid var(--line); border-radius:14px; padding:14px 16px; box-shadow:var(--shadow); }}
.stat b {{ display:block; font-size:26px; font-variant-numeric:tabular-nums; letter-spacing:-.02em; }}
.stat span {{ color:var(--muted); font-size:13px; }}
nav {{ display:flex; gap:4px; background:var(--surface-2); padding:4px; border-radius:12px; width:fit-content; margin-bottom:24px; position:sticky; top:12px; z-index:5; }}
nav button {{ border:0; background:transparent; color:var(--muted); font:inherit; font-weight:550; padding:8px 16px; border-radius:9px; cursor:pointer; }}
nav button[aria-selected="true"] {{ background:var(--surface); color:var(--text); box-shadow:var(--shadow); }}
section[hidden] {{ display:none; }}
.card {{ background:var(--surface); border:1px solid var(--line); border-radius:16px; padding:24px; box-shadow:var(--shadow); margin-bottom:16px; }}
.lead {{ font-size:18px; line-height:1.5; margin:0 0 12px; font-weight:550; letter-spacing:-.01em; }}
.grid2 {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
ul {{ margin:6px 0; padding-left:20px; }} li {{ margin:4px 0; }}
ul.decisions li::marker {{ content:"✓  "; color:var(--ok); }}
ul.risks li::marker {{ content:"!  "; color:var(--warn); font-weight:700; }}
.themes {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr)); gap:12px; }}
.theme {{ background:var(--surface-2); border-radius:12px; padding:14px 16px; }}
.theme h4 {{ margin:0 0 4px; color:var(--accent); }} .theme p {{ margin:0; font-size:14px; }}
.meetings {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(320px,1fr)); gap:16px; }}
.meeting {{ background:var(--surface); border:1px solid var(--line); border-radius:16px; padding:20px; box-shadow:var(--shadow); display:flex; flex-direction:column; }}
.when {{ display:flex; gap:8px; color:var(--muted); font-size:13px; font-variant-numeric:tabular-nums; }}
.day {{ color:var(--accent); font-weight:600; }}
.chips {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:6px; }}
.chip {{ font-size:12px; background:var(--surface-2); padding:2px 8px; border-radius:99px; color:var(--muted); }}
.chip.ok {{ background:var(--ok-soft); color:var(--ok); }} .chip.warn {{ background:var(--warn-soft); color:var(--warn); }}
.tldr {{ font-weight:550; margin:8px 0; }}
.meeting ul {{ font-size:14px; }}
.open {{ margin-top:auto; padding-top:12px; color:var(--accent); text-decoration:none; font-size:14px; font-weight:550; }}
.toolbar {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin-bottom:12px; }}
select, .toggle {{ font:inherit; font-size:14px; background:var(--surface); color:var(--text); border:1px solid var(--line); border-radius:9px; padding:6px 10px; }}
.actions {{ list-style:none; padding:0; margin:0; }}
.action {{ background:var(--surface); border:1px solid var(--line); border-left:4px solid var(--line); border-radius:12px; padding:12px 16px; margin-bottom:8px; }}
.action.prio-high {{ border-left-color:var(--high); }} .action.prio-medium {{ border-left-color:var(--accent); }}
.action label {{ display:flex; gap:12px; align-items:flex-start; cursor:pointer; }}
.action input {{ margin-top:4px; width:18px; height:18px; accent-color:var(--ok); flex:none; }}
.action.done .task {{ text-decoration:line-through; color:var(--muted); }}
.ameta {{ display:flex; flex-wrap:wrap; gap:6px 12px; margin:4px 0 0 30px; font-size:13px; color:var(--muted); }}
.owner {{ font-weight:600; color:var(--text); }} .due {{ color:var(--warn); }}
.pill {{ text-transform:capitalize; }} .prio-high .pill {{ color:var(--high); font-weight:600; }}
.summary {{ font-size:14px; }} .summary h4 {{ margin-top:12px; }} .summary p {{ margin:6px 0; }}
blockquote {{ margin:8px 0; padding-left:12px; border-left:3px solid var(--line); color:var(--muted); }}
code {{ background:var(--surface-2); padding:1px 5px; border-radius:5px; font-size:.9em; }}
.note {{ font-size:12px; color:var(--muted); font-style:italic; }}
.action {{ border-left-color:var(--accent); }}
.empty {{ color:var(--muted); font-style:italic; }}
footer {{ margin-top:40px; color:var(--muted); font-size:13px; }}
@media (max-width:720px) {{ .stats {{ grid-template-columns:repeat(2,1fr); }} .grid2 {{ grid-template-columns:1fr; }} h1 {{ font-size:26px; }} .wrap {{ padding:24px 16px 60px; }} }}
@media print {{ nav {{ display:none; }} section[hidden] {{ display:block; }} .card,.meeting,.stat {{ box-shadow:none; }} }}
</style></head>
<body><div class="wrap">
  <div class="top"><div><p class="eyebrow">Meeting digest · {today:%A}</p><h1>{today:%d %B %Y}</h1></div>
    <p class="eyebrow">Week of {week_start:%d %b} – {today:%d %b}</p></div>
  <div class="stats">
    <div class="stat"><b>{len(today_meetings)}</b><span>Meetings today</span></div>
    <div class="stat"><b>{len(meetings)}</b><span>Meetings this week</span></div>
    <div class="stat"><b>{total_min // 60}h {total_min % 60:02d}m</b><span>Time in meetings</span></div>
    <div class="stat"><b id="open-count">{len(open_actions)}</b><span>Open actions</span></div>
  </div>
  <nav role="tablist">
    <button role="tab" data-tab="today" aria-selected="true">Today</button>
    <button role="tab" data-tab="week">This week</button>
    <button role="tab" data-tab="meetings">Meetings</button>
    <button role="tab" data-tab="actions">Actions</button>
  </nav>

  <section id="today">
    <div class="card"><h2>{e(daily.get('headline'))}</h2><p>{e(daily.get('summary'))}</p>
      {('<h4>Highlights</h4>' + lis(daily.get('highlights'))) if daily.get('highlights') else ''}</div>
    <div class="grid2">
      <div class="card"><h2>Decisions</h2>{lis(daily.get('decisions'), 'decisions') or '<p class="empty">No decisions recorded today.</p>'}</div>
      <div class="card"><h2>Risks &amp; open questions</h2>{lis(daily.get('risks'), 'risks') or '<p class="empty">Nothing flagged.</p>'}</div>
    </div>
    {('<h2 style="margin-top:28px">Today’s meetings</h2><div class="meetings">' + ''.join(meeting_card(m) for m in today_meetings) + '</div>') if today_meetings else ''}
  </section>

  <section id="week" hidden>
    <div class="card"><p class="lead">{e(weekly.get('headline'))}</p><p>{e(weekly.get('summary'))}</p></div>
    {('<h2>Themes</h2><div class="themes">' + themes + '</div>') if themes else ''}
    <div class="grid2" style="margin-top:16px">
      <div class="card"><h2>Key decisions</h2>{lis(weekly.get('decisions'), 'decisions') or '<p class="empty">None recorded.</p>'}</div>
      <div class="card"><h2>Needs follow-up</h2>{lis(weekly.get('follow_ups'), 'risks') or '<p class="empty">Nothing outstanding.</p>'}</div>
    </div>
  </section>

  <section id="meetings" hidden>
    <div class="meetings">{''.join(meeting_card(m) for m in reversed(meetings))}</div>
  </section>

  <section id="actions" hidden>
    <div class="toolbar">
      <select id="owner-filter"><option value="">All meetings</option>{''.join(f'<option>{e(o)}</option>' for o in owners)}</select>
      <label class="toggle"><input type="checkbox" id="hide-done"> Hide completed</label>
    </div>
    <ul class="actions">{''.join(action_row(a, i) for i, a in enumerate(sorted_actions)) or '<p class="empty">No action items this week.</p>'}</ul>
  </section>

  <footer>Meeting summaries &amp; actions; daily/weekly roll-up by Meetings. Generated {dt.datetime.now():%d %b %Y, %H:%M} from {len(meetings)} meeting note(s) in ~/Documents/Meeting-Notes. Ticks are saved in this browser only.</footer>
</div>
<script>
const tabs=document.querySelectorAll('nav button');
tabs.forEach(b=>b.addEventListener('click',()=>{{tabs.forEach(t=>t.setAttribute('aria-selected',t===b));
  document.querySelectorAll('section').forEach(s=>s.hidden=s.id!==b.dataset.tab);}}));
const KEY='meeting-digest-done';
let done={{}}; try{{done=JSON.parse(localStorage.getItem(KEY)||'{{}}')}}catch(_){{}}
const rows=[...document.querySelectorAll('.action')];
function refresh(){{const owner=document.getElementById('owner-filter').value, hide=document.getElementById('hide-done').checked;let open=0;
  rows.forEach(r=>{{const c=r.querySelector('input').checked;r.classList.toggle('done',c);if(!c)open++;
    r.hidden=(owner&&r.dataset.owner!==owner)||(hide&&c);}});document.getElementById('open-count').textContent=open;}}
rows.forEach(r=>{{const cb=r.querySelector('input');if(r.dataset.key in done)cb.checked=done[r.dataset.key];
  cb.addEventListener('change',()=>{{done[r.dataset.key]=cb.checked;try{{localStorage.setItem(KEY,JSON.stringify(done))}}catch(_){{}}refresh();}});}});
document.getElementById('owner-filter').addEventListener('change',refresh);
document.getElementById('hide-done').addEventListener('change',refresh);
refresh();
</script></body></html>"""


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


def main():
    args = sys.argv[1:]
    today = dt.date.today()
    if "--date" in args:
        today = dt.date.fromisoformat(args[args.index("--date") + 1])
    meetings = collect(today)
    if not meetings:
        print(f"{dt.datetime.now():%F %T} no meetings in the last {WINDOW_DAYS} days; nothing to do")
        return
    data = ask_claude(today, meetings)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = write_new(os.path.join(OUT_DIR, f"{today:%Y-%m-%d}.html"), render(today, meetings, data))
    print(f"{dt.datetime.now():%F %T} wrote {path}")
    compat.notify(f'{len(meetings)} meetings, {sum(not a["done"] for m in meetings for a in m["actions"])} open actions',
                  "Daily meeting digest ready")
    if "--open" in args:
        compat.open_path(path)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        print(f"{dt.datetime.now():%F %T} error: {ex}", file=sys.stderr)
        sys.exit(1)
