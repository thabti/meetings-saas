#!/usr/bin/env python3
"""The background work queue: what runs, in which order, and when — so AI tokens go where they matter.

Every job script stays runnable on its own; the queue only decides WHEN it runs. The dashboard server runs the
queue (server.queue_runner); other processes (anarlog.py, google_meet.py, launchd jobs) just enqueue, because the
queue is an append-only file: Digests/state/queue.jsonl, one event per line, replayed to get the current state.

Priorities
  P0  you asked (clicked Refresh project, Prepare now, Re-check, opened an email…)   runs now, up to 2 at once
  P1  soon      (prep for a meeting within 3 h, a meeting that just ended, the Refresh button's sync steps)
  P2  normal    (roll-ups, decisions, attachments, Jira for new meetings)            debounced, once an hour at most
  P3  background (full project regroup, research, stack links…)                      spread over the week, when idle

Guards: one AI task at a time below P0; P2 waits when today's AI budget is spent; P3 only uses its share of the
budget, only after 10 min without you using the dashboard, and the weekly kinds wait for their day. A task that
fails on a usage limit is put back with not_before = the reset time (never marked failed). Offline: tasks wait.
"""
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import uuid

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat  # noqa: E402
from meetings.core import config  # noqa: E402
from meetings.core import digest  # noqa: E402

STATE = os.path.join(digest.ROOT, "Digests", "state")
INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
LOG = os.path.join(STATE, f"queue-{INSTANCE}.jsonl" if INSTANCE else "queue.jsonl")
USAGE_DB = os.path.join(STATE, f"usage-{INSTANCE}.sqlite" if INSTANCE else "usage.sqlite")
SETTINGS = os.path.join(STATE, f"queue_settings-{INSTANCE}.jsonl" if INSTANCE else "queue_settings.jsonl")  # append-only

P0, P1, P2, P3 = 0, 1, 2, 3
NAMES = {P0: "Now", P1: "Soon", P2: "Normal", P3: "Background"}
DEBOUNCE = {"rollup.py": 30 * 60, "projects.py": 30 * 60, "decisions.py": 30 * 60}  # P2: a burst → one run
MIN_GAP = {"rollup.py": 7200, "projects.py": 3600, "decisions.py": 3600}  # P2/P3: the brief every 2 h, the rest hourly
NO_AI = {"anarlog.py", "portfolio.py", "chat_spaces.py"}  # cheap steps (portfolio/chat read: gwscli first)
NEEDS_NET = True  # every job reads Google, Atlassian or an AI provider; anarlog.py is local but harmless to wait
# weekly P3 slots: script (+ first flag) → (weekday 0=Mon, hour). config "ai_schedule" overrides, e.g. {"research.py": [0, 3]}
WEEKLY = {"stack_links.py --max-age-days": (1, 3), "projects.py --full": (None, 3), "research.py --missing": (0, 3),
          "decisions.py --force": (4, 3)}   # (None, h) = every day at h
# the background work the queue keeps scheduled by itself (steps, label)
PERIODIC = [([["projects.py", "--full"]], "Full project regroup (nightly)"),
            ([["stack_links.py", "--max-age-days", "14"]], "Quick links for your stack (weekly)"),
            ([["research.py", "--missing"]], "Web research catch-up (weekly)"),
            ([["decisions.py", "--force"]], "Decisions: full pass (weekly)")]
DEFAULT_BUDGET = {"daily_codex_chars": 1_500_000, "daily_claude_usd": 3.0, "background_share": 0.3}
IDLE_S = 600
STALE_RUNNING_S = 4 * 3600
ACTIVE = {"P0": 2, "other": 1}


def now():
    return dt.datetime.now().astimezone()


def _iso(t):
    return t.isoformat(timespec="seconds") if t else None


def _parse(s):
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except (TypeError, ValueError):
        return None


def task_key(steps):
    """Identity of a task: its command lines. Two enqueues of the same work become one task."""
    return " && ".join(" ".join(map(str, st)) for st in steps)


def script(steps):
    return steps[0][0] if steps and steps[0] else ""


def kind(steps):
    """Script plus its first flag (so 'projects.py --full' is its own weekly kind)."""
    st = steps[0] if steps else []
    return f"{st[0]} {st[1]}" if len(st) > 1 and str(st[1]).startswith("--") else (st[0] if st else "")


# ---------- the log ----------
def _append(ev, path=None):
    path = path or LOG
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(ev, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        compat.lock(f)  # anarlog.py and the server may append at the same moment
        f.write(line)
        f.flush()
        compat.unlock(f)


def _events(path=None):
    try:
        with open(path or LOG, encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                    if isinstance(ev, dict) and ev.get("id") and ev.get("op"):
                        yield ev
                except ValueError:
                    continue
    except OSError:
        return


def replay(events):
    """{id: task} from the events, oldest first. A task: id, key, steps, priority, not_before, state, enq, started,
    finished, detail, reason, label, jobkeys, runs."""
    tasks = {}
    for ev in events:
        t, op = tasks.get(ev["id"]), ev["op"]
        if op == "enqueue":
            tasks[ev["id"]] = {"id": ev["id"], "key": ev.get("key") or task_key(ev.get("steps") or []),
                               "steps": ev.get("steps") or [], "priority": int(ev.get("priority", P2)),
                               "not_before": ev.get("not_before"), "state": "pending", "enq": ev.get("ts"),
                               "started": None, "finished": None, "detail": "", "reason": ev.get("reason", ""),
                               "label": ev.get("label", ""), "jobkeys": ev.get("jobkeys") or [], "runs": 0}
        elif t is None:
            continue
        elif op == "update":  # a repeated enqueue: higher priority, earlier start, extra job keys
            t["priority"] = min(t["priority"], int(ev.get("priority", t["priority"])))
            if "not_before" in ev:
                t["not_before"] = ev["not_before"]
            t["jobkeys"] = list(dict.fromkeys(t["jobkeys"] + (ev.get("jobkeys") or [])))
        elif op == "start":
            t.update(state="running", started=ev.get("ts"), runs=t["runs"] + 1)
        elif op == "defer":  # usage limit, offline or a crash: back in the queue
            t.update(state="pending", not_before=ev.get("not_before"), detail=ev.get("detail", t["detail"]))
        elif op in ("done", "fail", "skip", "cancel"):
            t.update(state={"done": "done", "fail": "failed", "skip": "skipped", "cancel": "cancelled"}[op],
                     finished=ev.get("ts"), detail=ev.get("detail", ""))
    return tasks


_LOAD_CACHE = {}   # path -> ((mtime_ns, size), tasks)


def load(path=None):
    p = path or LOG
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    hit = _LOAD_CACHE.get(p)
    if hit and hit[0] == sig:
        return {k: dict(v) for k, v in hit[1].items()}
    tasks = replay(_events(p))
    _LOAD_CACHE[p] = (sig, tasks)
    return {k: dict(v) for k, v in tasks.items()}


# ---------- scheduling ----------
def weekly_slot(k, at=None, schedule=None):
    """Next start time for a weekly P3 kind, or None if it has no slot."""
    sched = {**WEEKLY, **{key: tuple(v) for key, v in ((schedule if schedule is not None else
                                                         config.CFG.get("ai_schedule")) or {}).items()}}
    if k not in sched:
        return None
    day, hour = sched[k]
    at = at or now()
    base = at.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    if day is None:  # daily
        return base if base > at else base + dt.timedelta(days=1)
    slot = base + dt.timedelta(days=(int(day) - at.weekday()) % 7)
    return slot if slot > at else slot + dt.timedelta(days=7)


def ensure_periodic(path=None, at=None):
    """Keep one pending task per periodic background kind (enqueue merges duplicates, so this is safe to call often)."""
    pending = {t["key"] for t in load(path).values() if t["state"] in ("pending", "running")}
    for steps, label in PERIODIC:
        if task_key(steps) not in pending:
            enqueue(steps, P3, reason="scheduled", label=label, path=path, at=at)


def enqueue(steps, priority=P2, reason="", label="", jobkeys=(), not_before=None, path=None, at=None):
    """Add work (or merge into the same pending/running work). steps = [["enrich.py", "<id>", "--force"], ...].
    Returns the task id."""
    from meetings.core import scripts
    steps = [[scripts.canonical(st[0]), *map(str, st[1:])] for st in steps if st]   # current script names
    if not steps:
        raise ValueError("no steps")
    at, key = at or now(), task_key(steps)
    if not_before is None and priority == P3:  # a weekly/daily slot comes first...
        not_before = weekly_slot(kind(steps), at)
    if not_before is None and priority >= P2 and script(steps) in DEBOUNCE:  # ...else bursts are merged
        not_before = at + dt.timedelta(seconds=DEBOUNCE[script(steps)])
    nb = _iso(not_before) if isinstance(not_before, dt.datetime) else not_before
    p = path or LOG
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a+", encoding="utf-8") as f:
        compat.lock(f)
        try:
            f.seek(0)
            evs = []
            for line in f:
                try:
                    ev = json.loads(line)
                    if isinstance(ev, dict) and ev.get("id") and ev.get("op"):
                        evs.append(ev)
                except ValueError:
                    continue
            for t in replay(evs).values():
                if t["key"] == key and t["state"] == "pending":
                    upd = {"op": "update", "id": t["id"], "ts": _iso(at), "priority": min(priority, t["priority"]),
                           "jobkeys": list(jobkeys)}
                    if priority <= t["priority"]:   # same or higher priority: keep the earlier start time
                        cur, new_nb = _parse(t["not_before"]), _parse(nb)
                        if cur is not None and (new_nb is None or new_nb < cur):
                            upd["not_before"] = nb
                    f.write(json.dumps(upd, ensure_ascii=False) + "\n")
                    f.flush()
                    return t["id"]
            tid = uuid.uuid4().hex[:12]
            rec = {"op": "enqueue", "id": tid, "ts": _iso(at), "key": key, "steps": steps, "priority": priority,
                   "not_before": nb, "reason": reason, "label": label or key, "jobkeys": list(jobkeys)}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            return tid
        finally:
            compat.unlock(f)


def mark(tid, op, path=None, **info):
    _append({"op": op, "id": tid, "ts": _iso(now()), **info}, path)


def _order(t):
    return (t["priority"], t["not_before"] or t["enq"] or "", t["enq"] or "")


def last_finished(tasks, scr):
    ts = [_parse(t["finished"]) for t in tasks.values() if t["state"] == "done" and script(t["steps"]) == scr]
    ts = [x for x in ts if x]
    return max(ts) if ts else None


def ready(tasks, at=None, online=True, idle_s=10 ** 9, budget=None, running=()):
    """Pending tasks that may start now, best first (the caller applies the concurrency limits)."""
    at, budget = at or now(), budget or {"day_left": True, "background_left": True}
    last_done = {}
    for t in tasks.values():
        if t["state"] == "done":
            ts = _parse(t["finished"])
            if ts:
                scr = script(t["steps"])
                if scr not in last_done or ts > last_done[scr]:
                    last_done[scr] = ts
    out = []
    for t in sorted((t for t in tasks.values() if t["state"] == "pending"), key=_order):
        nb = _parse(t["not_before"])
        if nb and nb > at:
            continue
        scr = script(t["steps"])
        if NEEDS_NET and not online and scr not in NO_AI:
            continue
        if t["priority"] >= P2:
            last = last_done.get(scr)
            if scr in MIN_GAP and last and (at - last).total_seconds() < MIN_GAP[scr]:
                continue
            if any(script(r["steps"]) == scr for r in running):
                continue
            if scr not in NO_AI and not budget.get("day_left", True):
                continue
        if t["priority"] == P3 and (idle_s < IDLE_S or not budget.get("background_left", True)):
            continue
        if t["priority"] >= P2 and budget.get("paused"):
            continue
        out.append(t)
    return out


def pick(tasks, running, **kw):
    """The tasks to start now, given what runs already: P0 up to 2 at once, everything else 1 at a time."""
    running = list(running)
    n0 = sum(1 for r in running if r["priority"] == P0)
    other = sum(1 for r in running if r["priority"] > P0)
    out = []
    for t in ready(tasks, running=running, **kw):
        if t["priority"] == P0 and n0 < ACTIVE["P0"]:
            out.append(t)
            n0 += 1
        elif t["priority"] > P0 and other < ACTIVE["other"]:
            out.append(t)
            other += 1
    return out


# ---------- your settings from the dashboard (Settings → Queue): newest value per key wins ----------
def settings(path=None):
    out = {}
    try:
        with open(path or SETTINGS, encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                    if isinstance(ev, dict) and ev.get("key"):
                        out[ev["key"]] = ev.get("value")
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def set_setting(key, value, path=None):
    if key == "ai_budget":
        v = {"daily_codex_chars": int(value["daily_codex_chars"]), "daily_claude_usd": float(value["daily_claude_usd"]),
             "background_share": float(value["background_share"])}
        if not (10_000 <= v["daily_codex_chars"] <= 100_000_000 and 0 <= v["daily_claude_usd"] <= 500 and 0 <= v["background_share"] <= 1):
            raise ValueError("Budget out of range.")
        value = v
    elif key == "paused":
        value = bool(value)
    else:
        raise ValueError("Unknown setting.")
    path = path or SETTINGS
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"key": key, "value": value, "ts": _iso(now())}) + "\n")
    return value


def paused(path=None):
    return bool(settings(path).get("paused"))


# ---------- budget (read from usage.py's database) ----------
def budget_today(db=None, cfg=None):
    cfg = {**DEFAULT_BUDGET, **((cfg if cfg is not None else {**(config.CFG.get("ai_budget") or {}),
                                                               **(settings().get("ai_budget") or {})}) or {})}
    used = {"codex_chars": 0, "claude_usd": 0.0}
    try:
        con = sqlite3.connect(f"file:{db or USAGE_DB}?mode=ro", uri=True, timeout=2)
        day = now().strftime("%Y-%m-%d")
        row = con.execute("""SELECT coalesce(sum(CASE WHEN provider='codex' THEN in_chars + coalesce(out_chars, 0) END), 0),
                                    coalesce(sum(CASE WHEN provider LIKE 'claude%' THEN cost_usd END), 0)
                             FROM events WHERE day = ? AND kind = 'llm' AND caller NOT LIKE '%unittest%'""", (day,)).fetchone()
        con.close()
        used = {"codex_chars": int(row[0] or 0), "claude_usd": float(row[1] or 0)}
    except sqlite3.Error:
        pass
    share = float(cfg["background_share"])
    frac = max(used["codex_chars"] / max(1, cfg["daily_codex_chars"]), used["claude_usd"] / max(0.01, cfg["daily_claude_usd"]))
    return {**used, "limit_codex_chars": cfg["daily_codex_chars"], "limit_claude_usd": cfg["daily_claude_usd"],
            "background_share": share, "used_frac": round(frac, 3),
            "day_left": frac < 1, "background_left": frac < 1 - share}


LIMIT_AT = re.compile(r"(?:until|try again at)\s+(\d{1,2}):(\d{2})\s*([AP]M)?", re.I)


def limit_reset(text, at=None):
    """When a usage limit lifts, from messages like 'resets in 41h1m2s' / 'try again at 1:30 PM' / 'until 09:32'; else +1 h."""
    from meetings.core import failures
    at = at or now()
    after = failures.reset_after(text)
    if after:
        return at + after
    m = None
    for m in LIMIT_AT.finditer(text or ""):
        pass
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
        if 0 <= mi < 60:
            if ap == "PM" and h < 12:
                h += 12
            if ap == "AM" and h == 12:
                h = 0
            t = at.replace(hour=h % 24, minute=mi, second=0, microsecond=0)
            return t if t > at else t + dt.timedelta(days=1)
    return at + dt.timedelta(hours=1)


def reset_iso(text, at=None):
    return _iso(limit_reset(text, at))


def recover(path=None, at=None):
    """After a server restart: tasks left 'running' go back to the queue (their process is gone)."""
    at = at or now()
    for t in load(path).values():
        if t["state"] == "running":
            mark(t["id"], "defer", path, not_before=_iso(at), detail="restarted")


def summary(tasks, at=None, limit_done=15):
    """What the page shows: running, next (P0–P2), background (P3), done today."""
    at = at or now()
    today = at.strftime("%Y-%m-%d")
    row = lambda t: {k: t[k] for k in ("id", "label", "priority", "state", "not_before", "enq", "started", "finished",  # noqa: E731
                                       "detail", "reason")} | {"pname": NAMES.get(t["priority"], "")}
    allt = sorted(tasks.values(), key=_order)
    return {"running": [row(t) for t in allt if t["state"] == "running"],
            "next": [row(t) for t in allt if t["state"] == "pending" and t["priority"] < P3][:30],
            "background": [row(t) for t in allt if t["state"] == "pending" and t["priority"] == P3][:30],
            "done": [row(t) for t in sorted(tasks.values(), key=lambda t: t["finished"] or "", reverse=True)
                     if t["state"] in ("done", "failed", "skipped") and (t["finished"] or "").startswith(today)][:limit_done],
            "today": [row(t) for t in sorted(tasks.values(), key=lambda t: t["started"] or "")
                      if (t["started"] or "").startswith(today) and t["state"] in ("done", "failed", "running")][-300:]}


def server_up(timeout=2):
    """Is the dashboard (which runs the queue) up? If not, callers fall back to running their chain directly."""
    import urllib.request
    port = int(os.environ.get("MEETING_DASH_PORT") or config.CFG.get("port", 8765))
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def after_meetings(ids, source="new meetings", extra=(), *, server_running=False):
    """New meetings arrived: their actions and related email soon (P1); attachments, Jira and roll-ups after (P2,
    roll-ups debounced so a burst of meetings gives one run). Returns False when the dashboard isn't running."""
    if not server_running and not server_up():
        return False
    ids = [str(i) for i in ids]
    enqueue([*(["extract_actions.py", i] for i in ids), ["dedupe_actions.py", "--missing"]], P1, reason=source,
            label=f"Actions for {len(ids)} new meeting{'s' if len(ids) != 1 else ''}")
    enqueue([["enrich.py", "--missing"]], P1, reason=source, label="Email & Drive for new meetings")
    enqueue([["attachments.py", "--missing"]], P2, reason=source, label="Email attachments", not_before=now())
    enqueue([["merge_notes.py", "--missing"]], P2, reason=source, label="Combine recordings", not_before=now())
    for st in extra:  # e.g. jira / research for imported Google Meet notes
        label = {"jira.py": "Jira & Confluence", "research.py": "Web research"}.get(st[0], st[0])
        enqueue([st], P3 if st[0] == "research.py" else P2, reason=source, label=label, not_before=None if st[0] == "research.py" else now())
    enqueue([["rollup.py"]], P2, reason=source, label="Daily & weekly summaries")
    enqueue([["projects.py"]], P2, reason=source, label="Project summaries")
    enqueue([["decisions.py"]], P2, reason=source, label="Decisions")
    return True


if __name__ == "__main__":
    # python3 taskq.py                                   quick look at the queue and today's budget
    # python3 taskq.py enqueue <0-3> <label> -- <script> [args]   add work through the queue (budget, duplicates merged);
    #                                                              the background service uses this for prep briefs
    if sys.argv[1:2] == ["enqueue"] and "--" in sys.argv:
        i = sys.argv.index("--")
        prio, label = int(sys.argv[2]), " ".join(sys.argv[3:i])
        print(enqueue([sys.argv[i + 1:]], max(P0, min(P3, prio)), reason="scheduled", label=label))
    else:
        print(json.dumps({"budget": budget_today(), **summary(load())}, indent=1, ensure_ascii=False))
