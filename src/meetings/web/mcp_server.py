#!/usr/bin/env python3
"""Meetings MCP server (stdio, no dependencies).

Gives Claude the same data as the dashboard: meetings with summaries and action items, email & Drive context,
the daily/weekly briefs, your calendar, and the ability to tick off actions or trigger a smart refresh.
Also served over HTTP by the dashboard at http://meeting.localhost:8765/mcp (Streamable HTTP, JSON responses).
Register:  claude mcp add --scope user meetings -- /opt/homebrew/bin/python3 -I <this file>   (relays to /mcp)
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import usage  # noqa: E402
from meetings.web import server  # noqa: E402

from meetings.core import config  # noqa: E402
ME = config.ME or "me"
DASH = "http://127.0.0.1:8765"


def strip_html(h):
    h = re.sub(r"<h4>(.*?)</h4>", r"\n## \1\n", h or "")
    h = re.sub(r"<li>(.*?)</li>", r"- \1\n", h)
    h = re.sub(r"<p>(.*?)</p>", r"\1\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    return re.sub(r"\n{3,}", "\n\n", h).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").strip()


def data():
    return server.api_data()


def is_done(d, m, a):
    k = a.get("key") or f"{m['id']}::{a['task']}"
    return d["action_state"].get(k, a["done"])


def brief(m, d):
    s = strip_html(m["summary_html"]) or (m.get("fallback") or {}).get("tldr", "")
    first = next((l for l in s.splitlines() if l and not l.startswith("#")), "")
    return {"id": m["id"], "title": m["title"], "date": m["date"], "time": m["start"], "attendees": m["people"],
            "open_actions": sum(1 for a in m["actions"] if not is_done(d, m, a)), "tldr": first[:300]}


# ---------------- tools ----------------
def list_meetings(days=7, query=""):
    d = data()
    since = str(dt.date.today() - dt.timedelta(days=int(days)))
    q = (query or "").lower()
    out = [brief(m, d) for m in d["meetings"] if m["date"] >= since and
           (not q or q in (m["title"] + " " + " ".join(m["people"]) + " " + strip_html(m["summary_html"])).lower())]
    return sorted(out, key=lambda x: (x["date"], x["time"]), reverse=True)


def get_meeting(id):
    d = data()
    m = next((x for x in d["meetings"] if x["id"] == id or id in x.get("aliases", [])), None)
    if not m:
        return {"error": f"no meeting {id}. Use list_meetings or search_meetings first."}
    return {"id": m["id"], "title": m["title"], "date": m["date"], "time": f"{m['start']}-{m['end']}",
            "attendees": m["people"], "summary": strip_html(m["summary_html"]) or m.get("fallback"),
            "recordings": [x["label"] for x in m.get("sources", [])],
            "actions": [{"key": a.get("key") or f"{m['id']}::{a['task']}", "task": a["task"], "owner": a.get("owner", ""),
                         "done": is_done(d, m, a)} for a in m["actions"]],
            "email_and_drive_context": m.get("context"), "source": m.get("source") or None,
            "dashboard_url": f"http://meeting.local:8765/#note={m['id']}"}


def search_meetings(query, days=365):
    """Full-text search (notes, AI summaries, actions, transcripts, email/Drive context, annotations)."""
    from meetings.ask import search
    since = str(dt.date.today() - dt.timedelta(days=int(days)))
    strip = lambda h: re.sub(r"</?mark>", "**", h).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&#x27;", "'").replace("&quot;", '"')
    return [{"id": g["id"], "title": g["title"], "date": g["date"], "attendees": g["people"],
             "matches": [f"[{h['label']}] {strip(h['snippet'])}" for h in g["hits"]]}
            for g in search.search(query, limit=15, date_from=since)]


def set_project(name, status="", stage="", category="", note=""):
    """Set a project's status / stage / category yourself (kept over the AI's). Pass "reset" to go back to the AI's."""
    from meetings.store import overrides
    ps = server.projects().get("projects", [])
    p = next((x for x in ps if x["name"].lower() == name.lower()), None)
    if not p:
        return {"error": f"no project {name}. Use list_projects."}
    done = {}
    for f, v in (("status", status), ("stage", stage), ("category", category)):
        if v:
            overrides.set(p["name"], f, "" if v == "reset" else v, note, by="mcp")
            done[f] = v
    return {"ok": True, "project": p["name"], "set": done}


def set_project_brief(name, text):
    """Write (replace) the user's own brief for a project. Older versions stay in the log."""
    from meetings.store import briefs
    p = next((x for x in server.projects().get("projects", []) if x["name"].lower() == name.lower()), None)
    if not p:
        return {"error": f"no project {name}. Use list_projects."}
    briefs.set(p["name"], text, by="mcp")
    return {"ok": True, "project": p["name"], "chars": len(text or "")}


def list_annotations(meeting_id=""):
    from meetings.store import annotations
    return [a for a in annotations.load() if not meeting_id or a["meeting_id"] == meeting_id]



def list_actions(mine=True, include_done=False):
    d = data()
    groups = {k: g["name"] for g in d.get("action_groups", []) for k in g["keys"]}
    out = []
    for m in d["meetings"]:
        for a in m["actions"]:
            done = is_done(d, m, a)
            if (done and not include_done) or (mine and ME.split()[0].lower() not in (a.get("owner") or "").lower()):
                continue
            k = a.get("key") or f"{m['id']}::{a['task']}"
            out.append({"key": k, "task": a["task"], "owner": a.get("owner", ""), "done": done,
                        "workstream": groups.get(k, "Other"), "meeting": m["title"], "meeting_id": m["id"], "date": m["date"]})
    for a in d.get("custom_actions", []):  # the user's own action items (not from a meeting)
        done = d["action_state"].get(a["key"], False)
        if (done and not include_done) or (mine and a.get("owner") and ME.split()[0].lower() not in a["owner"].lower()):
            continue
        out.append({"key": a["key"], "task": a["task"], "owner": a.get("owner", ""), "done": done,
                    "workstream": a.get("topic") or "My actions", "meeting": "", "meeting_id": "", "date": a["added"][:10],
                    "created": a["added"]})
    return sorted(out, key=lambda x: (x["workstream"], x["date"]))


def set_action_owner(key, owner):
    """Set who owns an action item (comma-separated names); "" goes back to the AI's owner."""
    if "::" not in key:
        return {"error": "key must come from list_actions or get_meeting"}
    server.set_owner(key, owner, by="claude")
    return {"ok": True, "key": key, "owner": owner}


def set_action_done(key, done=True):
    if "::" not in key:
        return {"error": "key must come from list_actions or get_meeting"}
    server.set_action(key, done, by="claude")
    return {"ok": True, "key": key, "done": bool(done)}


def weekly_summary():
    d = data()
    return {"weekly": d.get("weekly"), "today": d["days"].get(d["today"])}


def calendar(days_ahead=1, days_back=0):
    d = data()
    lo = str(dt.date.today() - dt.timedelta(days=int(days_back)))
    hi = str(dt.date.today() + dt.timedelta(days=int(days_ahead)))
    noted = {(m["date"], re.sub(r"\W+", " ", m["title"].lower()).strip()) for m in d["meetings"]}
    return [{"title": e["title"], "date": e["date"], "time": "all day" if e["all_day"] else f"{e['start']}-{e['end']}",
             "attendees": e["people"], "link": e["link"],
             "has_notes": (e["date"], re.sub(r"\W+", " ", e["title"].lower()).strip()) in noted}
            for e in d["events"] if lo <= e["date"] <= hi]


def list_projects():
    d = data()
    P = d.get("projects") or {}
    return {"generated_at": P.get("generated_at"), "provider": P.get("provider"),
            "projects": [{k: p.get(k) for k in ("name", "category", "stage", "status", "lead", "summary")}
                         | {"meetings": len(p.get("meetings", [])),
                            "portfolio": [f"#{r.get('id')} {r.get('name')} ({r.get('status', '')}, {r.get('rag', '') or 'no RAG'})"
                                          for r in p.get("portfolio", [])] or "not in the IT portfolio"}
                         for p in P.get("projects", [])]}


def get_project(name):
    d = data()
    ps = (d.get("projects") or {}).get("projects", [])
    q = name.lower()
    p = next((x for x in ps if x["name"].lower() == q or q in [a.lower() for a in x.get("aliases", [])]), None) \
        or next((x for x in ps if q in x["name"].lower()), None)
    if not p:
        return {"error": f"no project {name}. Use list_projects."}
    ms = [m for m in d["meetings"] if m["id"] in p["meetings"] or set(m.get("aliases", [])) & set(p["meetings"])]
    return {**p, "meetings": [{"id": m["id"], "date": m["date"], "title": m["title"],
                               "headline": (m.get("tldr") or {}).get("headline", "")} for m in ms],
            "open_actions": [{"task": a["task"], "owner": a.get("owner", ""), "key": a["key"], "meeting": m["title"]}
                             for m in ms for a in m["actions"] if not is_done(d, m, a)]}


# ---------------- jobs: run inside the dashboard when we are the dashboard, else ask it over HTTP ----------------
IN_DASH = sys.modules.get("__main__") is server   # the dashboard imports this module for /mcp


def _dash_post(path, body):
    req = urllib.request.Request(f"{DASH}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Meetings": "1", "Content-Type": "application/json", "Host": "localhost"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"{}")


def _job(kind, target=""):
    """Start an AI job (non-blocking). Offline, the dashboard queues it and runs it when the internet is back."""
    try:
        if IN_DASH:
            if kind == "refresh":
                server.start_refresh()
            elif kind == "prep":
                server.start_prep(target)
            elif kind == "project":
                server.start_project_refresh(target)
            else:
                server.start_job(kind, target)
        else:
            path, body = {"refresh": ("/api/refresh", {}), "prep": ("/api/prep", {"event_id": target}),
                          "project": ("/api/project-refresh", {"name": target})}.get(kind, ("/api/job", {"kind": kind, "meeting_id": target}))
            _dash_post(path, body)
    except Exception as ex:
        return {"error": f"dashboard not reachable ({ex}). Run: meetings on"}
    online = server.NET["online"] if IN_DASH else True
    return {"started": True, "job": kind, "target": target or None,
            "note": "Runs in the background (1-4 min). Check with job_status." if online else
                    "No internet: queued, runs automatically when the connection is back."}


def refresh(scope="all", id=""):
    """scope: all (full sync) | meeting (actions, email & Drive, Jira, web for one meeting) | actions | email | jira |
    web | project (id = project name) | prep (id = calendar event id)."""
    kind = {"all": "refresh", "meeting": "meeting", "actions": "actions", "email": "enrich", "jira": "jira",
            "web": "research", "project": "project", "prep": "prep"}.get(scope)
    if not kind:
        return {"error": "scope must be all, meeting, actions, email, jira, web, project or prep"}
    if kind != "refresh" and not id:
        return {"error": f"scope {scope} needs an id"}
    if kind == "project":
        p = _find_project(data(), id)
        if not p:
            return {"error": f"no project {id}. Use list_projects."}
        id = p["name"]
    return _job(kind, id)


def job_status():
    d = data()
    running = [{"meeting": m["title"], "id": m["id"], "jobs": {k: v for k, v in (m.get("jobs") or {}).items() if v in ("running", "queued")}}
               for m in d["meetings"] if any(v in ("running", "queued") for v in (m.get("jobs") or {}).values())]
    prep = [{"event": e["title"], "id": e["id"], "prep": e["prep"]} for e in d.get("events", []) if e.get("prep") in ("running", "queued")]
    return {"refresh": d.get("refresh"), "meeting_jobs": running, "prep": prep, "internet": (d.get("net") or {}).get("online", True),
            "queued_offline": (d.get("net") or {}).get("queued", [])}


def health():
    """Last sync, internet, offline queue and background work that keeps failing."""
    d = data()
    r = d.get("refresh") or {}
    return {"last_sync": r.get("finished"), "sync_running": r.get("running"), "internet": (d.get("net") or {}).get("online", True),
            "queued_offline": (d.get("net") or {}).get("queued", []), "failing": d.get("attention", []),
            "meetings": len(d["meetings"]), "projects": len((d.get("projects") or {}).get("projects", []))}


# ---------------- context packs (the same Markdown as the dashboard's "Copy for AI") ----------------
_norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
_md_list = lambda xs: "\n".join(f"- {x}" for x in (xs or []) if x)


def _sec(h, body):
    body = (body or "").strip()
    return f"## {h}\n\n{body}\n" if body else ""


def _find_meeting(d, id):
    return next((x for x in d["meetings"] if x["id"] == id or id in (x.get("aliases") or [])), None)


def _find_event(d, id):
    return next((e for e in d.get("events", []) if e["id"] == id), None)


def _find_project(d, name):
    ps, q = (d.get("projects") or {}).get("projects", []), (name or "").lower()
    return next((x for x in ps if x["name"].lower() == q or q in [a.lower() for a in x.get("aliases", [])]), None) \
        or next((x for x in ps if q and q in x["name"].lower()), None)


def _event_for(d, m):
    return next((e for e in d.get("events", []) if (e.get("session_id") and e["session_id"] in [m["id"], *m.get("aliases", [])])
                 or (e["date"] == m["date"] and _norm(e["title"]) == _norm(m["title"]))), None)


def _ctx_md(c):
    if not c:
        return ""
    return "\n\n".join(x for x in [
        f"### What's new\n\n{_md_list(c.get('context'))}" if c.get("context") else "",
        "### Waiting for a reply\n\n" + "\n".join(f"- **{a.get('who')}**: {a.get('ask')}" for a in c["open_asks"]) if c.get("open_asks") else "",
        "### Emails\n\n" + "\n".join(f"- [{t.get('subject')}]({t.get('url')}) ({str(t.get('from', '')).split('(')[0].strip()}, {t.get('date')}): {t.get('why', '')}"
                                     for t in c["threads"]) if c.get("threads") else "",
        "### Google Chat\n\n" + "\n".join(f"- {x.get('from')} in {x.get('space') or 'Chat'} ({x.get('date')}): \"{x.get('text')}\" {x.get('why', '')}"
                                          for x in c["chats"]) if c.get("chats") else "",
        "### Files\n\n" + "\n".join([f"- [{x.get('title')}]({x.get('url')}) (Drive): {x.get('why', '')}" for x in c.get("docs") or []]
                                     + [_att_md(a, t) for t in c.get("threads") or [] for a in t.get("attachments") or []]
                                     + [f"- [{l.get('title')}]({l.get('url')}) (link shared in [email: {t.get('subject')}]({t.get('url')}))"
                                        for t in c.get("threads") or [] for l in t.get("links") or []])
        if c.get("docs") or any(t.get("attachments") or t.get("links") for t in c.get("threads") or []) else ""] if x)


def _att_md(a, t):
    """One attachment line: local file path (when pulled), what it is, the email it came in."""
    a = a if isinstance(a, dict) else {"filename": a}
    s = a.get("saved") or {}
    where = f"saved at {os.path.join(server.ROOT, 'Attachments', urllib.parse.unquote(s['url'][5:]))}, " if s.get("url") else ""
    what = f": {s['summary']}" + "".join(f"\n  - {p}" for p in s.get("points") or []) if s.get("summary") else ""
    return f"- {a.get('filename')} (attachment, {where}[email: {t.get('subject')}]({t.get('url')})){what}"


def _brief_md(b, event_id=None):
    if not b:
        return ""
    h = lambda t, a: f"### {t}\n\n{_md_list(a)}" if a else ""
    # the prep brief's own "decisions needed" goes stale once you decide; the Decision inbox items tied to this meeting
    # carry their live status (same items and statuses as the dashboard)
    saved = server.api_data().get("decisions")
    if saved and event_id:
        from meetings.ai import decisions
        work = decisions.for_event(saved, server.decision_state(), event_id)
        b = {**b, "decisions_needed": [f"{x['title']} ({x['kind']}, {x['status']}" + (f"; {x['stakeholder']} is waiting" if x.get("stakeholder") else "")
                                       + (f"; blocks {x['blocked']}" if x.get("blocked") else "") + ")" for x in work]}
    return "\n\n".join(x for x in [f"**{b.get('headline', '')}**", f"**Goal:** {b['objective']}" if b.get("objective") else "",
                                   h("Talking points", b.get("talking_points")), h("Questions to ask", b.get("questions")),
                                   h("Decisions needed", b.get("decisions_needed")), h("Background", b.get("background")),
                                   h("Open items", [f"{a.get('task')}{' (' + a['owner'] + ')' if a.get('owner') else ''}" for a in b.get("open_items") or []]),
                                   h("Watch out for", b.get("risks")),
                                   "### Read first\n\n" + "\n".join(f"- [{r.get('title')}]({r.get('url')}): {r.get('why', '')}" for r in b["read_first"]) if b.get("read_first") else ""] if x)


def _jira_md(j):
    if not j or not (j.get("issues") or j.get("pages")):
        return ""
    return "\n\n".join(x for x in [
        "### Jira\n\n" + "\n".join(f"- [{i['key']} {i.get('summary', '')}]({i.get('url')}) · {i.get('status', '')}{' · ' + i['assignee'] if i.get('assignee') else ''}: {i.get('why', '')}"
                                   for i in j["issues"]) if j.get("issues") else "",
        "### Confluence\n\n" + "\n".join(f"- [{p.get('title')}]({p.get('url')}){' · ' + p['space'] if p.get('space') else ''}: {p.get('why', '')}"
                                         for p in j["pages"]) if j.get("pages") else ""] if x)


def _web_md(r):
    if not r:
        return ""
    subj = "\n\n".join(f"### {x['name']}\n\n{x.get('what', '')}\n\n" + " · ".join(f"[{l}]({x[k]})" for k, l in (("website", "Website"), ("api", "API reference"), ("docs", "Developer docs")) if x.get(k))
                       + (f"\n\n{_md_list(x.get('facts'))}" if x.get("facts") else "") for x in r.get("subjects") or [])
    links = "\n".join(f"- [{l.get('title') or l['url']}]({l['url']}) · {l.get('kind', '')}: {l.get('why', '')}" for l in r.get("links") or [])
    return "\n\n".join(x for x in [subj, f"Topics: {'; '.join(r['topics'])}" if r.get("topics") else "", f"### Reading\n\n{links}" if links else ""] if x)


def _open(d, m):
    return [a for a in m["actions"] if not is_done(d, m, a)]


def _linked_md(d, keys):
    """Meetings the user connected (chain icon): headline, decisions and open actions of each."""
    out = []
    for k in keys or []:
        kind, _, i = k.partition(":")
        if kind == "event":
            e = _find_event(d, i)
            if e:
                out.append(f"- **{e['title']}** ({e['date']} {e.get('start', '')}, upcoming event id {e['id']})")
            continue
        x = _find_meeting(d, i)
        if not x:
            continue
        t = x.get("tldr") or {}
        line = f"- **{x['title']}** ({x['date']}, id {x['id']}): {t.get('headline') or x.get('headline', '')}"
        line += "".join(f"\n  - Decided: {dc}" for dc in (t.get("decisions") or [])[:4])
        line += "".join(f"\n  - [ ] {a['task']}{' (' + a['owner'] + ')' if a.get('owner') else ''}" for a in _open(d, x)[:5])
        out.append(line)
    return "\n".join(out)


def meeting_context(id, include_transcript=False):
    d = data()
    m = _find_meeting(d, id)
    if not m:
        return None
    t, ev = m.get("tldr") or {}, _event_for(d, m)
    head = [f"**When:** {m['date']} {m['start']}-{m['end']}".rstrip("-"), "**Type:** ad hoc (not on the calendar)" if m.get("adhoc") else "",
            f"**Attendees:** {', '.join(m['people'])}" if m["people"] else "",
            f"**Projects:** {', '.join(p['name'] for p in (d.get('projects') or {}).get('projects', []) if m['id'] in p.get('meetings', []))}"
            if any(m["id"] in p.get("meetings", []) for p in (d.get("projects") or {}).get("projects", [])) else "",
            f"**Dashboard:** http://meeting.localhost:8765/#note={m['id']}"]
    acts = "\n".join(f"- [{'x' if is_done(d, m, a) else ' '}] {a['task']}{' (' + a['owner'] + ')' if a.get('owner') else ''} `key: {a.get('key')}`" for a in m["actions"])
    ann = "\n".join(f"- “{a.get('quote', '')}”{' → ' + a['note'] if a.get('note') else ''}" for a in list_annotations(m["id"]))
    ser = [x for x in d["meetings"] if _norm(x["title"]) == _norm(m["title"]) and x["date"] < m["date"]][-3:][::-1]
    earlier = "\n".join(f"- **{x['title']}** ({x['date']}, id {x['id']}): {(x.get('tldr') or {}).get('headline') or x.get('headline', '')}" for x in ser)
    tx = ""
    if include_transcript:
        n = server.all_notes()
        note = n.get(m["id"]) or next((n[a] for a in m.get("aliases", []) if a in n), None)
        tx = ((note or {}).get("transcript") or "")[:60000]
    summary = "\n\n".join(x for x in [f"**{t.get('headline', '')}**" if t else (m.get("headline") or ""), _md_list(t.get("points")),
                                      f"### Decisions\n\n{_md_list(t.get('decisions'))}" if t.get("decisions") else ""] if x)
    return "\n".join(x for x in [f"# {m['title']}\n", "  \n".join(h for h in head if h) + "\n", _sec("Summary", summary),
                                 _sec("Action items", acts), _sec("Prep brief (before the meeting)", _brief_md((ev or {}).get("brief"), (ev or {}).get("id"))),
                                 _sec("Notes", re.sub(r"(?m)^## ", "### ", strip_html(m.get("summary_html") or ""))), _sec("Email & Files", _ctx_md(m.get("context"))),
                                 _sec("Jira & Confluence", _jira_md(m.get("jira"))), _sec("Web", _web_md(m.get("research"))),
                                 _sec("My annotations", ann), _sec("Connected meetings", _linked_md(d, m.get("links"))),
                                 _sec("Earlier meetings in this series", earlier),
                                 _sec("Transcript", tx)] if x)


def event_context(id):
    d = data()
    e = _find_event(d, id)
    if not e:
        return None
    desc = re.sub(r"<[^>]+>", " ", e.get("description") or "").replace("&nbsp;", " ").strip()
    rel = [m for m in d["meetings"][::-1] if m["date"] < e["date"] and (_norm(m["title"]) == _norm(e["title"])
           or len(set(p.lower() for p in m["people"]) & set(p.lower() for p in e["people"])) >= 3)][:3]
    carry = "\n".join(f"- [ ] {a['task']}{' (' + a['owner'] + ')' if a.get('owner') else ''} · from {m['title']}, {m['date']}" for m in rel[:2] for a in _open(d, m))
    return "\n".join(x for x in [f"# {e['title']}\n", "  \n".join(h for h in [f"**When:** {e['date']} {e['start']}-{e['end']} (calendar event)",
                                 f"**Attendees:** {', '.join(e['people'])}" if e["people"] else "", f"**Join:** {e['link']}" if e.get("link") else "",
                                 f"**Event id:** {e['id']}"] if h) + "\n",
                                 _sec("Prep brief", _brief_md(e.get("brief"), e.get("id"))), _sec("Agenda (calendar description)", desc[:6000]),
                                 _sec("Open from last time", carry), _sec("Email & Files", _ctx_md(e.get("context"))),
                                 _sec("Jira & Confluence", _jira_md(e.get("jira"))), _sec("Web", _web_md(e.get("research"))),
                                 _sec("Connected meetings", _linked_md(d, e.get("links"))),
                                 _sec("Earlier related meetings", "\n".join(f"- **{m['title']}** ({m['date']}, id {m['id']}): {(m.get('tldr') or {}).get('headline') or m.get('headline', '')}" for m in rel))] if x)


def project_context(name):
    d = data()
    p = _find_project(d, name)
    if not p:
        return None
    ms = [m for m in d["meetings"] if m["id"] in p["meetings"] or set(m.get("aliases", [])) & set(p["meetings"])]
    seen, issues, pages = set(), [], []
    for m in ms:
        for i in (m.get("jira") or {}).get("issues", []):
            if i["key"] not in seen:
                seen.add(i["key"]); issues.append(i)
        pages += [x for x in (m.get("jira") or {}).get("pages", []) if x["url"] not in {y["url"] for y in pages}]
    opens = "\n".join(f"- [ ] {a['task']}{' (' + a['owner'] + ')' if a.get('owner') else ''} · {m['title']}, {m['date']} `key: {a.get('key')}`" for m in ms for a in _open(d, m))
    port = "\n".join(f"- #{r.get('id')} {r.get('name')} · {r.get('status', '')} · RAG {r.get('rag') or 'n/a'}" for r in p.get("portfolio") or [])
    return "\n".join(x for x in [f"# Project: {p['name']}\n", "  \n".join(h for h in [
        f"**Status:** {p.get('status')} · **Stage:** {p.get('stage')} · **Category:** {p.get('category')}",
        f"**Lead:** {p['lead']}" if p.get("lead") else "", f"**Also called:** {', '.join(p['aliases'])}" if p.get("aliases") else "",
        f"**Dashboard:** http://meeting.localhost:8765/#project={urllib.parse.quote(p['name'])}"] if h) + "\n",
        _sec("Summary", p.get("summary")), _sec("My brief", (p.get("brief") or {}).get("text") if isinstance(p.get("brief"), dict) else p.get("brief")),
        _sec("Next steps", _md_list(p.get("next_steps"))), _sec("Risks", _md_list(p.get("risks"))),
        _sec("Open questions", _md_list(p.get("open_questions"))), _sec("IT portfolio", port), _sec("Open actions", opens),
        _sec("Jira & Confluence", _jira_md({"issues": issues[:20], "pages": pages[:12]})), _sec("Email, calendar & Drive", _ctx_md(p.get("context"))),
        _sec(f"Meetings ({len(ms)})", "\n".join(f"- {m['date']} **{m['title']}** (id {m['id']}): {(m.get('tldr') or {}).get('headline') or m.get('headline', '')}" for m in ms[::-1]))] if x)


def get_context(kind, id, include_transcript=False):
    """Everything about one meeting, calendar event or project as one Markdown document."""
    md = {"meeting": lambda: meeting_context(id, include_transcript), "event": lambda: event_context(id),
          "project": lambda: project_context(id)}.get(kind, lambda: None)()
    if md is None:
        return {"error": f"no {kind} {id}. kind is meeting, event or project; find ids with list_meetings, upcoming or list_projects."}
    return {"kind": kind, "id": id, "markdown": md, "chars": len(md)}


# ---------------- more tools ----------------
def get_transcript(id, max_chars=60000):
    n = server.all_notes()
    d = data()
    m = _find_meeting(d, id)
    ids = [id] + ([m["id"], *m.get("aliases", [])] if m else [])
    note = next((n[i] for i in ids if i in n), None)
    if not note:
        return {"error": f"no meeting {id}"}
    t = note.get("transcript") or ""
    return {"id": id, "title": note["meta"].get("title"), "chars": len(t), "truncated": len(t) > int(max_chars),
            "transcript": t[:int(max_chars)] or None, "my_notes": (note.get("notes") or "")[:20000] or None}


def upcoming(hours=48):
    d = data()
    now = dt.datetime.now()
    out = []
    for e in d.get("events", []):
        if not e.get("start"):
            continue
        st = dt.datetime.fromisoformat(f"{e['date']}T{e['start']}")
        if now - dt.timedelta(minutes=30) <= st <= now + dt.timedelta(hours=float(hours)):
            out.append({"id": e["id"], "title": e["title"], "start": f"{e['date']} {e['start']}", "end": e["end"],
                        "attendees": e["people"], "link": e.get("link") or None, "prep": "ready" if e.get("brief") else (e.get("prep") or "none"),
                        "headline": (e.get("brief") or {}).get("headline")})
    return {"events": sorted(out, key=lambda x: x["start"])}


def get_prep(event_id):
    d = data()
    e = _find_event(d, event_id)
    if not e:
        return {"error": f"no event {event_id}. Use upcoming."}
    return {"event": e["title"], "start": f"{e['date']} {e['start']}", "brief": e.get("brief"), "status": e.get("prep") or None,
            "email_and_drive": e.get("context"), "hint": None if e.get("brief") else "No brief yet: call prepare_meeting."}


def prepare_meeting(event_id):
    return _job("prep", event_id)


_BUL = re.compile(r"^(?:[-*+>](?=\s|\[)|[•◦▪·–—]|\d{1,3}[.)](?=\s)|[a-z][.)](?=\s)|\[[ xX]\])", re.I)


def parse_list(text, topic=""):
    """A pasted list -> actions, like the dashboard: bullets removed, headings become topics, [x] = done, @name = owner."""
    rows = [(len(l) - len(l.lstrip()), l.strip()) for l in str(text or "").replace("\t", "    ").splitlines() if l.strip()]
    out, heading = [], topic
    for i, (ind, t) in enumerate(rows):
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        bul = bool(_BUL.match(t))
        if re.match(r"^#{1,6}\s", t) or (not bul and len(rows) > 1 and (t.endswith(":") or re.fullmatch(r"\*\*[^*]+\*\*:?", t) or (nxt and (_BUL.match(nxt[1]) or nxt[0] > ind)))):
            heading = re.sub(r"^#+\s*|\*\*|:$", "", t).strip()
            continue
        t = re.sub(r"^(?:[-*•◦▪·–—+>]\s*)+", "", t)
        t = re.sub(r"^(?:\d{1,3}|[a-z])[.)]\s+", "", t, flags=re.I)
        done = False
        cb = re.match(r"^\[([ xX])\]\s*", t)
        if cb:
            done, t = cb.group(1) != " ", t[cb.end():]
        owners = re.findall(r"(?:^|\s)@([\w.'-]+)", t)
        t = re.sub(r"(?:^|\s)@[\w.'-]+", " ", t.replace("**", "")).strip()
        if t:
            out.append({"task": " ".join(t.split()), "owner": ", ".join(owners), "done": done, "topic": heading})
    return out


def add_actions(tasks=None, owner="", topic="", text=""):
    """Add the user's own action items: a list of tasks, or pasted text (one per line; headings become topics)."""
    items = [{"task": t, "owner": owner or ME, "topic": topic} for t in (tasks or []) if str(t).strip()]
    items += [{**x, "owner": x["owner"] or owner or ME} for x in parse_list(text, topic)]
    if not items:
        return {"error": "no tasks"}
    ids = server.custom_action_op({"op": "add", "tasks": items})
    return {"ok": True, "added": len(ids), "keys": [f"custom::{i}" for i in ids], "topics": sorted({x["topic"] for x in items if x["topic"]})}


def update_action(key, done=None, owner=None, text=None, topic=None):
    """Change an action item: done, owner, and (for the user's own actions) text and topic."""
    if "::" not in str(key):
        return {"error": "key must come from list_actions, get_meeting or get_context"}
    changed = {}
    if done is not None:
        server.set_action(key, bool(done), by="mcp"); changed["done"] = bool(done)
    if owner is not None:
        server.set_owner(key, owner, by="mcp"); changed["owner"] = owner
    if text is not None or topic is not None:
        if not key.startswith("custom::"):
            return {"error": "text and topic can only change on your own actions (keys starting with custom::)", "changed": changed}
        body = {"op": "edit", "id": key.split("::", 1)[1]}
        if text is not None:
            body["task"] = text
        if topic is not None:
            body["topic"] = topic
        server.custom_action_op(body); changed.update({k: v for k, v in (("text", text), ("topic", topic)) if v is not None})
    return {"ok": True, "key": key, "changed": changed}


def pin_action(key, pinned=True):
    d = data()
    if "::" not in str(key):
        return {"error": "key must come from list_actions"}
    if pinned:
        rows = {(a.get("key") or f"{m['id']}::{a['task']}"): is_done(d, m, a) for m in d["meetings"] for a in m["actions"]}
        rows.update({a["key"]: d["action_state"].get(a["key"], False) for a in d.get("custom_actions", [])})
        open_pins = [k for k in d.get("pins", []) if k in rows and not rows[k]]
        if key not in open_pins and len(open_pins) >= d.get("max_pins", 3):
            return {"error": f"{len(open_pins)} actions are already pinned (limit {d.get('max_pins', 3)}). Unpin one first.", "pinned": open_pins}
    server.set_pin(key, bool(pinned), by="mcp")
    return {"ok": True, "key": key, "pinned": bool(pinned)}


def get_references(meeting_id="", project=""):
    """Internal and web references: Jira issues, Confluence pages, subject facts and official links, reading."""
    d = data()
    if meeting_id:
        m = _find_meeting(d, meeting_id)
        if not m:
            return {"error": f"no meeting {meeting_id}"}
        return {"meeting": m["title"], "jira": m.get("jira"), "web": m.get("research")}
    p = _find_project(d, project)
    if not p:
        return {"error": "pass meeting_id or project"}
    ms = [m for m in d["meetings"] if m["id"] in p["meetings"]]
    return {"project": p["name"], "jira": [m["jira"] for m in ms if m.get("jira")], "web": [m["research"] for m in ms if m.get("research")]}


# ---------------- tool table: (function, description, properties, required, hints) ----------------
RO = {"readOnlyHint": True, "openWorldHint": False}
W = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
JOB = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
S = lambda **k: {n: ({"type": t} if isinstance(t, str) else t) for n, t in k.items()}

TOOLS = {
    "get_context": (get_context, "START HERE for context: everything about one meeting, calendar event or project as one Markdown "
                    "document (summary, decisions, actions with keys, prep brief, notes, email & Drive, Jira & Confluence, web, "
                    "earlier meetings). kind = meeting | event | project; id = meeting id, event id or project name.",
                    S(kind={"type": "string", "enum": ["meeting", "event", "project"]}, id="string", include_transcript="boolean"), ["kind", "id"], RO),
    "search_meetings": (search_meetings, "Full-text search across meeting notes, AI summaries, action items, transcripts, "
                        "related email/Drive context and the user's annotations. Returns matching meetings with snippets.",
                        S(query="string", days="integer"), ["query"], RO),
    "list_meetings": (list_meetings, "Recent meetings (including ad-hoc ones not on the calendar) with a one-line summary and open-action count.",
                      S(days="integer", query="string"), [], RO),
    "get_meeting": (get_meeting, "One meeting as structured data: summary, action items (with keys), email/Drive context, links.",
                    S(id="string"), ["id"], RO),
    "get_transcript": (get_transcript, "The meeting's transcript and the user's own notes (long; use get_context first).",
                       S(id="string", max_chars="integer"), ["id"], RO),
    "upcoming": (upcoming, "Calendar meetings starting in the next N hours (default 48) with prep status.", S(hours="number"), [], RO),
    "get_prep": (get_prep, "The prep brief for an upcoming calendar event (talking points, questions, decisions, risks, read first).",
                 S(event_id="string"), ["event_id"], RO),
    "calendar": (calendar, "Calendar events (from Anarlog) with whether notes exist.", S(days_ahead="integer", days_back="integer"), [], RO),
    "weekly_summary": (weekly_summary, "This week's brief (workstreams with status, decisions, risks, what needs me) and today's brief.", {}, [], RO),
    "list_actions": (list_actions, f"Action items grouped by workstream or topic. mine=true limits to {ME}'s.",
                     S(mine="boolean", include_done="boolean"), [], RO),
    "list_annotations": (list_annotations, "The user's own highlights and notes on meetings.", S(meeting_id="string"), [], RO),
    "list_projects": (list_projects, "Projects: category, stage, status, lead, summary, IT portfolio entries.", {}, [], RO),
    "get_project": (get_project, "One project as structured data: summary, next steps, risks, open questions, meetings, open actions.",
                    S(name="string"), ["name"], RO),
    "get_references": (get_references, "Jira issues, Confluence pages, subject facts, official links and reading for a meeting or project.",
                       S(meeting_id="string", project="string"), [], RO),
    "job_status": (job_status, "What is running now: sync steps, per-meeting jobs, prep, and work queued while offline.", {}, [], RO),
    "health": (health, "Last sync, internet, offline queue and background work that keeps failing.", {}, [], RO),
    "add_actions": (add_actions, "Add the user's own action items: tasks (list) or text (a pasted list: one per line, headings "
                    "become topics, [x] = done, @name = owner). Only when the user asks. Owner defaults to the user.",
                    S(tasks={"type": "array", "items": {"type": "string"}}, text="string", owner="string", topic="string"), [],
                    {**W, "idempotentHint": False}),
    "update_action": (update_action, "Mark an action done/undone, change its owner, or (own actions only) its text or topic.",
                      S(key="string", done="boolean", owner="string", text="string", topic="string"), ["key"], W),
    "set_action_done": (set_action_done, "Mark an action item done (or not done). Use the key from list_actions/get_context.",
                        S(key="string", done="boolean"), ["key"], W),
    "set_action_owner": (set_action_owner, "Change who owns an action item (comma-separated full names); \"\" resets to the AI's owner.",
                         S(key="string", owner="string"), ["key", "owner"], W),
    "pin_action": (pin_action, "Pin (or unpin) an action to the top of the user's Actions page (limited number of pins).",
                   S(key="string", pinned="boolean"), ["key"], W),
    "set_project": (set_project, "Set a project's status (on_track/at_risk/blocked/unknown/done), stage (idea/discovery/planning/build/"
                    "testing/live/paused) or category; \"reset\" returns to the AI's value.",
                    S(name="string", status="string", stage="string", category="string", note="string"), ["name"], W),
    "set_project_brief": (set_project_brief, "Write or replace the user's own brief for a project. Only when the user asks; show them the text first.",
                          S(name="string", text="string"), ["name", "text"], W),
    "refresh": (refresh, "Start background work (AI, costs money, 1-4 min): scope all = full sync; meeting/actions/email/jira/web = one "
                "meeting (id = meeting id); project (id = name); prep (id = event id). Returns at once; check job_status.",
                S(scope={"type": "string", "enum": ["all", "meeting", "actions", "email", "jira", "web", "project", "prep"]}, id="string"), [], JOB),
    "prepare_meeting": (prepare_meeting, "Write (or rewrite) the prep brief for an upcoming calendar event in the background.",
                        S(event_id="string"), ["event_id"], JOB),
}

# ---------------- resources (attach as context, e.g. @meetings:meeting://<id> in Claude Code) and prompts ----------------
from urllib.parse import quote, unquote  # noqa: E402
import urllib.parse  # noqa: E402,F811


def resources_list():
    d = data()
    since = str(dt.date.today() - dt.timedelta(days=14))
    out = [{"uri": "actions://open", "name": "My open actions", "mimeType": "text/markdown"},
           {"uri": "brief://week", "name": "This week's brief", "mimeType": "text/markdown"},
           {"uri": "calendar://upcoming", "name": "Upcoming meetings (48h)", "mimeType": "text/markdown"}]
    out += [{"uri": f"event://{e['id']}", "name": f"Upcoming: {e['date']} {e['start']} {e['title']}", "mimeType": "text/markdown"}
            for e in upcoming(48)["events"][:10] for e in [e | {"date": e["start"][:10], "start": e["start"][11:]}]]
    out += [{"uri": f"meeting://{m['id']}", "name": f"{m['date']} {m['title']}", "mimeType": "text/markdown"}
            for m in d["meetings"][::-1] if m["date"] >= since]
    out += [{"uri": f"project://{quote(p['name'])}", "name": f"Project: {p['name']}", "mimeType": "text/markdown"}
            for p in (d.get("projects") or {}).get("projects", [])]
    return out


def resource_read(uri):
    kind, _, rest = uri.partition("://")
    rest = unquote(rest)
    if kind in ("meeting", "event", "project"):
        md = {"meeting": meeting_context, "event": event_context, "project": project_context}[kind](rest)
    elif uri == "actions://open":
        rows = list_actions(mine=True)
        md = "# My open actions\n\n" + "\n".join(f"- [ ] {a['task']} · {a['workstream']}{' · ' + a['meeting'] if a['meeting'] else ''} `key: {a['key']}`" for a in rows)
    elif uri == "brief://week":
        w = weekly_summary()
        md = "# This week\n\n```json\n" + json.dumps(w, ensure_ascii=False, indent=1) + "\n```"
    elif uri == "calendar://upcoming":
        md = "# Upcoming meetings\n\n" + "\n".join(f"- {e['start']} **{e['title']}** · prep {e['prep']} (event id {e['id']})" for e in upcoming(48)["events"])
    else:
        md = None
    if md is None:
        raise KeyError(uri)
    return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": md}]}


PROMPTS = {
    "prep_next_meeting": ("Prepare me for my next meeting.", []),
    "project_status": ("A short status update for one project (for a manager or steering group).", [{"name": "name", "description": "Project name", "required": True}]),
    "follow_up": ("Draft the follow-up message for a meeting.", [{"name": "meeting_id", "description": "Meeting id (from list_meetings)", "required": True}]),
    "weekly_review": ("Review my week: what moved, what's stuck, what needs me.", []),
}


def prompt_get(name, args):
    args = args or {}
    if name == "prep_next_meeting":
        ev = next((e for e in upcoming(24)["events"] if len(e["attendees"]) > 1), None)
        if not ev:
            text = "There is no meeting with other attendees in the next 24 hours. Say so briefly."
        else:
            text = ("Prepare me for this meeting in 10 bullet points or fewer: goal, what changed since last time, open items "
                    "(with owners), questions to ask, risks, and what to read first.\n\n" + event_context(ev["id"]))
    elif name == "project_status":
        md = project_context(args.get("name", ""))
        text = ("Write a concise status update for this project: status (RAG) and why, progress since last update, next steps "
                "with owners and dates, risks and asks. Max 150 words.\n\n" + (md or f"(no project {args.get('name')})"))
    elif name == "follow_up":
        md = meeting_context(args.get("meeting_id", ""))
        text = ("Draft a short follow-up message to the attendees: thanks, 2-3 line recap, decisions, next steps with owners. "
                "Plain text, ready to paste.\n\n" + (md or f"(no meeting {args.get('meeting_id')})"))
    elif name == "weekly_review":
        text = ("Review my week from this data: what moved, what is stuck, what needs me (top 5), and which actions to close or "
                "chase.\n\n" + json.dumps({"week": weekly_summary(), "open_actions": list_actions(mine=True)[:60]}, ensure_ascii=False, indent=1))
    else:
        raise KeyError(name)
    return {"description": PROMPTS[name][0], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


# ---------------- JSON-RPC (shared by stdio and the dashboard's /mcp endpoint) ----------------
SUPPORTED = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
INSTRUCTIONS = ("The user's meetings, action items, projects, prep briefs and calendar (from their meeting dashboard). "
                "For context about a meeting, event or project call get_context first; it returns one Markdown document with "
                "action keys you can pass to update_action. refresh and prepare_meeting start paid AI jobs: only when asked.")


def handle(msg):
    if msg.get("method") != "tools/call":
        return _handle(msg)
    name = (msg.get("params") or {}).get("name") or "unknown"
    with usage.measure("mcp", "meetings", name) as event:
        result = _handle(msg)
        if result.get("isError"):
            event.update(status="error", error=result["content"][0]["text"])
        return result


def _handle(msg):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        want = params.get("protocolVersion")
        return {"protocolVersion": want if want in SUPPORTED else "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}, "prompts": {"listChanged": False}},
                "serverInfo": {"name": "meetings", "title": "Meetings dashboard", "version": "2.0"}, "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": n, "title": n.replace("_", " ").capitalize(), "description": desc,
                           "inputSchema": {"type": "object", "properties": props, "required": req}, "annotations": hints}
                          for n, (_, desc, props, req, hints) in TOOLS.items()]}
    if method == "tools/call":
        fn = TOOLS.get(params.get("name"), (None,))[0]
        if not fn:
            return {"content": [{"type": "text", "text": f"unknown tool {params.get('name')}"}], "isError": True}
        try:
            res = fn(**(params.get("arguments") or {}))
        except TypeError as ex:
            return {"content": [{"type": "text", "text": f"bad arguments: {ex}"}], "isError": True}
        except Exception as ex:
            return {"content": [{"type": "text", "text": f"error: {ex}"}], "isError": True}
        if isinstance(res, dict) and "markdown" in res:  # context packs read best as plain Markdown
            out = {"content": [{"type": "text", "text": res["markdown"]}]}
        else:
            out = {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=1)}]}
        out["structuredContent"] = res if isinstance(res, dict) else {"items": res}
        if isinstance(res, dict) and res.get("error"):
            out["isError"] = True
        return out
    if method == "resources/list":
        return {"resources": resources_list()}
    if method == "resources/templates/list":
        return {"resourceTemplates": [{"uriTemplate": "meeting://{id}", "name": "Meeting context", "mimeType": "text/markdown"},
                                      {"uriTemplate": "event://{id}", "name": "Calendar event context", "mimeType": "text/markdown"},
                                      {"uriTemplate": "project://{name}", "name": "Project context", "mimeType": "text/markdown"}]}
    if method == "resources/read":
        return resource_read(params.get("uri", ""))
    if method == "prompts/list":
        return {"prompts": [{"name": n, "description": desc, "arguments": a} for n, (desc, a) in PROMPTS.items()]}
    if method == "prompts/get":
        return prompt_get(params.get("name"), params.get("arguments"))
    if "id" in msg:
        raise LookupError(method)
    return None


def respond(msg):
    """One JSON-RPC message -> its response (None for notifications)."""
    if not isinstance(msg, dict) or "id" not in msg:
        return None
    try:
        res = handle(msg)
        return {"jsonrpc": "2.0", "id": msg["id"], "result": res if res is not None else {}}
    except LookupError as ex:
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"method not found: {ex}"}}
    except KeyError as ex:
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32002, "message": f"not found: {ex}"}}
    except Exception as ex:
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(ex)}}


def _forward(line, msg_id=None):
    """stdio relay: send the message to the dashboard's /mcp (shared cache, live job state).
    None only when the dashboard is NOT running (then the message is answered here). If the dashboard got the
    message but answered late or failed, an error is returned instead: running it here too could add the same
    actions twice or start a second paid job."""
    req = urllib.request.Request(f"{DASH}/mcp", data=line.encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                                          "Host": "meeting.localhost", "MCP-Protocol-Version": "2025-06-18"})
    def err(text):
        return json.dumps({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": text}})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read()
            return body.decode() if body else ""
    except urllib.error.HTTPError as ex:
        return err(f"dashboard error {ex.code}") if ex.code >= 500 else ex.read().decode()
    except urllib.error.URLError as ex:
        if isinstance(ex.reason, (ConnectionRefusedError, FileNotFoundError, OSError)) and not isinstance(ex.reason, TimeoutError):
            return None   # not running: answer from the files on disk
        return err(f"dashboard did not answer: {ex.reason}")
    except (TimeoutError, OSError) as ex:
        return err(f"dashboard did not answer in time ({ex}); the request may still be running, check job_status")


def main():
    """stdio transport. Each message goes to the dashboard's /mcp endpoint; if the dashboard is not running it is
    answered here, from the files on disk."""
    import urllib.error  # noqa: F401
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "id" not in msg:  # notification
            continue
        out = _forward(line, msg.get("id"))
        if out is None:
            r = respond(msg)
            out = json.dumps(r, ensure_ascii=False) if r else ""
        if out:
            sys.stdout.write(out.strip() + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
