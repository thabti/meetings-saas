#!/usr/bin/env python3
"""Find the open work items that need management attention: decisions and dependencies (Home: Decision inbox,
Dependencies, People, Daily Brief, the Prep tab).

Usage: meetings decisions.py [--force]
One llm.py call (Claude -> Gemini -> Codex) over text already on disk: recent meeting summaries, decisions and open
actions, prep briefs of upcoming meetings, project reviews, the weekly summary and the email asks found by enrich.py.
It returns
- decisions: choices that need your input (similar mentions merged; routine tasks are not decisions);
- dependencies: something that blocks delivery until someone else does something (an approval, a vendor, a team).
Every item cites its sources by code (checked here: unknown codes are dropped, an item with no valid source is
dropped), names the open actions that are steps of it (A-codes -> action keys) and the weekly "needs you" lines it
covers (W-codes), so the page shows one item instead of three copies. A dependency names the decision that would
unblock it, so recording that decision shows the dependency as unblocked everywhere.
Items keep their id from one run to the next (the model is shown the previous list), so what you did with one
(Digests/state/decisions.jsonl) stays with it. Saves a NEW file in Digests/decisions/; the dashboard shows the newest.
Skips the AI call when the material is unchanged (no daily rerun).
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import config  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.core import failures  # noqa: E402
from meetings.core import jobs  # noqa: E402
from meetings.core import llm  # noqa: E402
from meetings.core import people  # noqa: E402

OUT_DIR = os.path.join(digest.ROOT, "Digests", "decisions")
DAYS_BACK, DAYS_AHEAD, MAX_DECISIONS, MAX_DEPS = 21, 7, 15, 12
KINDS = ["delivery_conflict", "budget", "technical_direction", "waiting_on_you", "resources", "scope", "vendor", "other"]
STR = {"type": "string"}
LIST = {"type": "array", "items": STR}
SCHEMA = {"type": "object", "required": ["decisions", "dependencies"], "properties": {"decisions": {"type": "array", "items": {
    "type": "object",
    "required": ["title", "project", "kind", "question", "stakeholder", "summary", "background", "options",
                 "delay_impact", "recommendation", "deadline", "urgency", "meeting", "sources", "actions", "same_as"],
    "properties": {
        "title": STR, "project": STR, "kind": {"enum": KINDS}, "question": STR, "stakeholder": STR, "summary": STR,
        "background": LIST,
        "options": {"type": "array", "items": {"type": "object", "required": ["option", "tradeoffs"],
                                               "properties": {"option": STR, "tradeoffs": STR}}},
        "delay_impact": STR, "recommendation": STR, "deadline": STR, "urgency": {"enum": ["high", "medium", "low"]},
        "meeting": STR, "sources": LIST, "actions": LIST, "same_as": STR}}},
    "dependencies": {"type": "array", "items": {
        "type": "object",
        "required": ["title", "project", "blocked", "waiting_on", "owner", "decision", "due", "blocks_delivery",
                     "sources", "actions", "same_as"],
        "properties": {
            "title": STR, "project": STR, "blocked": STR, "waiting_on": STR, "owner": STR, "decision": STR, "due": STR,
            "blocks_delivery": {"type": "boolean"}, "sources": LIST, "actions": LIST, "same_as": STR}}}}}

PROMPT = """You maintain the decision inbox of {me}, a senior engineering manager / director.
Today is {today}. Below is source material, each item with a code in brackets.

Find the DECISIONS that need {me_short}'s input or approval: choices between alternatives that are not settled yet.
Typical ones: conflicting delivery dates, budget or contract approval, unresolved technical direction, stakeholders
waiting for management input, resource allocation conflicts, scope trade-offs, vendor choices.

Rules:
- A routine task ("send the report", "share the RCA", "book a meeting") is NOT a decision. Only include it if it
  hides a real choice someone is waiting for {me_short} to make, and then phrase the choice.
- Something already decided in a meeting ("decisions:" lines) is settled: do not list it again unless the material
  shows it was reopened.
- Merge every mention of the same decision (a prep brief, a project question and a meeting) into ONE decision and
  cite all of them in sources.
- Previous items are listed under PREVIOUS. When an item is the same one, set same_as to its code (D-code for a
  decision, B-code for a dependency) and keep its wording unless the facts changed. Never recreate one the user
  already closed (status shown) unless the material shows it is open again; then set same_as anyway.
- Use only facts from the material. No invented numbers, dates, names or options. Use "" or [] when unknown.
- At most {max} decisions, the most important first.

Then find the DEPENDENCIES: delivery that is blocked or will slip until someone else acts (an approval, a vendor
deliverable, another team, access, budget). Not every open action is a dependency: only ones that hold up a
project, a release or a decision. At most {max_deps}, the most damaging first.

Fields:
- title: imperative, at most 8 words (e.g. "Approve the 2027 Acme renewal budget").
- project: the project's exact name from PROJECTS, or "".
- question: the one specific question {me_short} must answer, ending with "?".
- stakeholder: the person waiting on the decision or most affected (a name from the material), or "".
- summary: exactly two sentences on the situation.
- background: 2-4 short points: what led here and earlier discussions (with dates).
- options: the alternatives the material actually mentions, each with its trade-offs; [] if none are supported.
- delay_impact: one sentence on what happens if the decision waits, only if the material supports it, else "".
- recommendation: one sentence, the next step you suggest. It is shown as an AI suggestion, never as a decision.
- deadline: YYYY-MM-DD only when the material states a real deadline (a contract date, a release date, "by Friday").
  The date of the next meeting about it is NOT a deadline (that goes in meeting). Else "".
- urgency: high only when the deadline is within 2 days or delivery is blocked right now; medium when it is due
  within 2 weeks or money/contract is at stake; else low. At most 4 decisions are high.
- meeting: the code of the meeting where it is (or will next be) discussed: an E-code (upcoming) or M-code, or "".
- sources: every code the decision is based on (at least one), including each W-code it covers.
- actions: the A-codes of open actions that are steps of this decision (e.g. "confirm the contract term"), or [].
- same_as: a D-code from PREVIOUS, or "".

Dependency fields:
- title: at most 8 words, what is waiting (e.g. "Infrastructure approval for GKE production").
- project: exact name from PROJECTS, or "". blocked: what cannot move until it is resolved (one short phrase).
- waiting_on: who or what it waits for (a person, team or vendor named in the material).
- owner: the person responsible for getting it resolved (a name from the material), or "".
- decision: the exact title of one of YOUR decisions above that would unblock it, or "".
- due: YYYY-MM-DD when it must be resolved to avoid a slip, only if the material says so, else "".
- blocks_delivery: true when a release, launch or contract date slips if it is not resolved.
- sources, actions, same_as: as for decisions (same_as takes a B-code).

PROJECTS:
{projects}

UPCOMING MEETINGS WITH PREP BRIEFS:
{events}

RECENT MEETINGS (newest first):
{meetings}

WEEKLY SUMMARY:
{weekly}

PREVIOUS (decisions D, dependencies B):
{previous}
"""


def latest():
    from meetings.sources import demo   # the first real run must not build on the demo file
    return demo.newest_json(OUT_DIR, skip_demo=True)


def clip(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def build_inputs(data, prev, state, today, done=None):
    """The prompt's source blocks and the code -> source map (pure: tested). done: action key -> ticked (the tick
    log, server.action_state()); a ticked action is not sent as open."""
    done = done or {}
    start, end = str(today - dt.timedelta(days=DAYS_BACK)), str(today + dt.timedelta(days=DAYS_AHEAD))
    codes, blocks = {}, {"projects": [], "events": [], "meetings": [], "weekly": [], "previous": []}
    na = 0
    for i, p in enumerate((data.get("projects") or {}).get("projects", []), 1):
        c = f"P{i}"
        codes[c] = {"type": "project", "id": p["name"], "label": p["name"]}
        lines = [f"[{c}] {p['name']} - status {p.get('status', 'unknown')}, lead {p.get('lead') or 'unknown'}: {clip(p.get('summary'), 300)}"]
        for k in ("open_questions", "risks", "next_steps"):
            if p.get(k):
                lines.append(f"  {k.replace('_', ' ')}: " + "; ".join(clip(x, 200) for x in p[k][:4]))
        blocks["projects"].append("\n".join(lines))
    evs = [e for e in data.get("events", []) if e.get("brief") and str(today) <= e.get("date", "") <= end]
    for i, e in enumerate(sorted(evs, key=lambda e: (e["date"], e.get("start", ""))), 1):
        c, b = f"E{i}", e["brief"]
        codes[c] = {"type": "event", "id": e["id"], "label": e["title"], "date": e["date"], "time": e.get("start", "")}
        lines = [f"[{c}] {e['date']} {e.get('start', '')} \"{e['title']}\" - with {', '.join(e.get('people', [])[:8]) or 'unknown'}"
                 + (f" - project {b['project']}" if b.get("project") else "")]
        for k in ("decisions_needed", "questions", "risks"):
            if b.get(k):
                lines.append(f"  {k.replace('_', ' ')}: " + "; ".join(clip(x, 220) for x in b[k][:4]))
        if b.get("open_items"):
            lines.append("  open items: " + "; ".join(clip(f"{x.get('task', '')} ({x.get('owner', '')})", 160) for x in b["open_items"][:5]))
        blocks["events"].append("\n".join(lines))
    ms = [m for m in data.get("meetings", []) if start <= m.get("date", "") <= str(today) and not str(m.get("id", "")).startswith("demo-")]
    for i, m in enumerate(sorted(ms, key=lambda m: (m["date"], m.get("start", "")), reverse=True)[:40], 1):
        c, t, ctx = f"M{i}", m.get("tldr") or {}, m.get("context") or {}
        codes[c] = {"type": "meeting", "id": m["id"], "label": m["title"], "date": m["date"], "time": m.get("start", "")}
        lines = [f"[{c}] {m['date']} {m.get('start', '')} \"{m['title']}\" - attendees {', '.join(m.get('people', [])[:8]) or 'unknown'}"]
        if t.get("headline"):
            lines.append("  summary: " + clip(t["headline"] + " " + " ".join(t.get("points", [])[:3]), 700))
        if t.get("decisions"):
            lines.append("  decisions: " + "; ".join(clip(x, 200) for x in t["decisions"][:4]))
        acts = [a for a in m.get("actions", []) if not done.get(a.get("key"), a.get("done"))][:8]
        if acts:
            parts = []
            for a in acts:
                na += 1
                codes[f"A{na}"] = {"type": "action", "id": a.get("key", ""), "label": clip(a["task"].split(":")[0], 120),
                                   "meeting": m["id"], "owner": a.get("owner", "")}
                parts.append(f"[A{na}] " + clip(a["task"].split(":")[0] + (f" ({a['owner']})" if a.get("owner") else ""), 120))
            lines.append("  open actions: " + "; ".join(parts))
        asks = ctx.get("open_asks") or []
        if asks:
            lines.append("  waiting in email: " + "; ".join(clip(f"{a.get('ask', '')} ({a.get('who', '')})", 200) for a in asks[:4]))
        subj = [x.get("subject", "") for x in (ctx.get("threads") or [])[:4] if x.get("subject")]
        if subj:
            lines.append("  related emails: " + "; ".join(clip(s, 120) for s in subj))
        blocks["meetings"].append("\n".join(lines))
    w = data.get("weekly") or {}
    wdate = str(w.get("generated_at", ""))[:10]
    for i, x in enumerate(w.get("needs_me", [])[:10], 1):   # one code per line: the page hides the lines an item covers
        codes[f"W{i}"] = {"type": "weekly", "id": f"needs_me:{i - 1}", "label": "Weekly summary", "date": wdate}
        blocks["weekly"].append(f"[W{i}] needs you: {clip(x, 220)}")
    if w.get("risks"):
        codes["W0"] = {"type": "weekly", "id": "risks", "label": "Weekly summary", "date": wdate}
        blocks["weekly"].append("[W0] risks: " + "; ".join(clip(x, 200) for x in w["risks"][:4]))
    prev_codes = {}
    for i, d in enumerate((prev or {}).get("decisions", [])[:30], 1):
        c = f"D{i}"
        prev_codes[c] = d["id"]
        st = (state.get(d["id"]) or {}).get("status", "open")
        blocks["previous"].append(f"[{c}] ({st}) {d.get('title', '')}: {clip(d.get('question', ''), 200)}")
    for i, d in enumerate((prev or {}).get("dependencies", [])[:30], 1):
        c = f"B{i}"
        prev_codes[c] = d["id"]
        st = (state.get(d["id"]) or {}).get("status", "open")
        blocks["previous"].append(f"[{c}] ({st}) dependency: {d.get('title', '')} - blocks {clip(d.get('blocked', ''), 120)}")
    text = {k: "\n\n".join(v) if k in ("events", "meetings") else "\n".join(v) for k, v in blocks.items()}
    return text, codes, prev_codes


def strip_codes(s, codes):
    """Source codes the model left in text: "(M3, E1)" goes, a bare one becomes its title. Unknown codes stay."""
    s = re.sub(r"\s*\((?:\s*[MEPWDAB]\d+\s*[,;]?)+\)", lambda m: "" if all(c in codes for c in re.findall(r"[MEPWDAB]\d+", m.group(0))) else m.group(0), str(s or ""))
    return re.sub(r"\b([MEPWDAB]\d+)\b", lambda m: f"\u201c{codes[m.group(1)]['label']}\u201d" if m.group(1) in codes else m.group(0), s)


def _refs(d, codes):
    """(source codes, action keys) the model cited, unknown codes dropped. A-codes are actions, not sources."""
    cited = [c for c in d.get("sources", []) if c in codes]
    acts = [c for c in [*d.get("actions", []), *cited] if c in codes and codes[c]["type"] == "action"]
    return (list(dict.fromkeys(c for c in cited if codes[c]["type"] != "action")),
            list(dict.fromkeys(codes[c]["id"] for c in acts if codes[c]["id"])))


def _date(v):
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v or "")) else ""


def clean(out, codes, prev_codes, projects, canon=None):
    """Model output -> stored decisions: valid sources only, stable ids, capped lengths, no source codes in text
    (pure: tested). canon: person name -> canonical name (people.resolver)."""
    canon = canon or (lambda n: str(n or "").strip())
    names = {p.lower(): p for p in projects}
    tx = lambda v, n: clip(strip_codes(v, codes), n)  # noqa: E731
    res, seen = [], set()
    for d in (out or {}).get("decisions", [])[:MAX_DECISIONS]:
        srcs, akeys = _refs(d, codes)
        if not srcs or not str(d.get("title", "")).strip():
            continue
        key = re.sub(r"[^a-z0-9]+", " ", (str(d.get("project", "")) + " " + d["title"]).lower()).strip()
        did = prev_codes.get(d.get("same_as", "")) or "dec:ai:" + hashlib.sha1(key.encode()).hexdigest()[:12]
        if did in seen:   # the model listed one twice: keep the first
            continue
        seen.add(did)
        mt = d.get("meeting", "")
        res.append({
            "id": did, "title": clip(d["title"], 90), "project": names.get(str(d.get("project", "")).lower(), ""),
            "kind": d.get("kind") if d.get("kind") in KINDS else "other", "question": tx(d.get("question"), 300),
            "stakeholder": clip(canon(d.get("stakeholder")), 80), "summary": tx(d.get("summary"), 500),
            "background": [tx(x, 300) for x in d.get("background", [])[:4] if str(x).strip()],
            "options": [{"option": tx(o.get("option"), 160), "tradeoffs": tx(o.get("tradeoffs"), 300)}
                        for o in d.get("options", [])[:4] if isinstance(o, dict) and str(o.get("option", "")).strip()],
            "delay_impact": tx(d.get("delay_impact"), 300), "recommendation": tx(d.get("recommendation"), 300),
            "deadline": _date(d.get("deadline")),
            "urgency": d.get("urgency") if d.get("urgency") in ("high", "medium", "low") else "medium",
            "meeting": codes[mt] if mt in codes and codes[mt]["type"] in ("event", "meeting") else None,
            "sources": [codes[c] for c in srcs], "actions": akeys})
    high = [d for d in res if d["urgency"] == "high"]
    for d in high[4:]:   # "at most 4 high": the rest (least important, listed last) become medium
        d["urgency"] = "medium"
    return res


def clean_deps(out, codes, prev_codes, projects, decisions, canon=None):
    """Model output -> stored dependencies, each linked to the decision that unblocks it (by title) (pure: tested)."""
    canon = canon or (lambda n: str(n or "").strip())
    names = {p.lower(): p for p in projects}
    by_title = {re.sub(r"\W+", " ", d["title"].lower()).strip(): d["id"] for d in decisions}
    tx = lambda v, n: clip(strip_codes(v, codes), n)  # noqa: E731
    res, seen = [], set()
    for d in (out or {}).get("dependencies", [])[:MAX_DEPS]:
        srcs, akeys = _refs(d, codes)
        if not srcs or not str(d.get("title", "")).strip():
            continue
        key = re.sub(r"[^a-z0-9]+", " ", (str(d.get("project", "")) + " " + d["title"]).lower()).strip()
        did = prev_codes.get(d.get("same_as", "")) if str(d.get("same_as", "")).startswith("B") else None
        did = did or "dep:ai:" + hashlib.sha1(key.encode()).hexdigest()[:12]
        if did in seen:
            continue
        seen.add(did)
        res.append({
            "id": did, "title": clip(d["title"], 90), "project": names.get(str(d.get("project", "")).lower(), ""),
            "blocked": tx(d.get("blocked"), 200), "waiting_on": clip(canon(d.get("waiting_on")), 120),
            "owner": clip(canon(d.get("owner")), 80),
            "decision": by_title.get(re.sub(r"\W+", " ", str(d.get("decision", "")).lower()).strip(), ""),
            "due": _date(d.get("due")), "blocks_delivery": bool(d.get("blocks_delivery")),
            "sources": [codes[c] for c in srcs], "actions": akeys})
    return res


def status(item, state, decided_ids=()):
    """The one status an item shows everywhere (the page's WM() reads the same log): a decision is open / snoozed /
    delegated / decided / ...; a dependency is open, resolved, or unblocked once the decision it waits on is decided."""
    st = (state.get(item["id"]) or {}).get("status", "open")
    if item["id"].startswith("dep:") and st not in ("resolved", "snoozed") and item.get("decision") in decided_ids:
        return "unblocked"
    return st


def for_event(saved, state, event_id):
    """Open decisions and dependencies the AI tied to one upcoming meeting, with their status (MCP get_prep)."""
    saved = saved or {}
    decided = {i for i, s in state.items() if s.get("status") == "decided"}
    cites = lambda x: (x.get("meeting") or {}).get("id") == event_id or any(  # noqa: E731
        s.get("type") == "event" and s.get("id") == event_id for s in x.get("sources", []))
    out = []
    for kind in ("decisions", "dependencies"):
        for x in saved.get(kind, []):
            st = status(x, state, decided)
            if cites(x) and st not in ("resolved", "reviewed", "dismissed"):
                out.append({**x, "kind": kind[:-1].replace("dependencie", "dependency"), "status": st})
    return out


def main():
    failures.offline_exit("decisions")
    force = "--force" in sys.argv
    with jobs.job_lock("decisions"):
        from meetings.web import server
        data, prev = server.api_data(), latest()
        today = dt.date.today()
        text, codes, prev_codes = build_inputs(data, prev, server.decision_state(), today, server.action_state())
        if not (text["events"] or text["meetings"] or text["projects"]):
            print("decisions: no material; skipping")
            return
        # no date in it: an unchanged inbox is not re-analysed just because a day passed
        fingerprint = hashlib.sha256(json.dumps(["v2", text], sort_keys=True).encode()).hexdigest()[:20]
        if prev and prev.get("fingerprint") == fingerprint and not force:
            print(f"{dt.datetime.now():%F %T} decisions: unchanged; skipping")
            return
        prompt = PROMPT.format(me=config.ME or "the user", me_short=(config.ME or "the user").split(" ")[0], today=today,
                               max=MAX_DECISIONS, max_deps=MAX_DEPS, projects=text["projects"] or "(none)", events=text["events"] or "(none)",
                               meetings=text["meetings"] or "(none)", weekly=text["weekly"] or "(none)",
                               previous=text["previous"] or "(none)")
        try:
            out, provider = llm.run_json(prompt, SCHEMA, timeout=1200)
        except Exception as ex:  # noqa: BLE001 - recorded for the dashboard's "needs attention", then reported
            failures.record("decisions", "all", str(ex), "Decision inbox")
            raise
        failures.record("decisions", "all")
        projects = [p["name"] for p in (data.get("projects") or {}).get("projects", [])]
        now = dt.datetime.now().astimezone()
        canon = people.resolver(data.get("people") or [])
        decs = clean(out, codes, prev_codes, projects, canon)
        res = {"generated_at": now.isoformat(timespec="seconds"), "provider": provider, "fingerprint": fingerprint,
               "decisions": decs, "dependencies": clean_deps(out, codes, prev_codes, projects, decs, canon)}
        path = jobs.write_new_file(os.path.join(OUT_DIR, f"{now:%Y-%m-%dT%H%M%S}.json"), res)
        print(f"{now:%F %T} decisions: {len(decs)} decisions, {len(res['dependencies'])} dependencies by {provider} -> {path}")


if __name__ == "__main__":
    main()
