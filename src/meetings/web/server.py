#!/usr/bin/env python3
"""Live meeting dashboard at http://localhost:8765 (localhost only).
Builds everything on request from the notes folder (paths.NOTES) (notes + newest Claude roll-up),
so it never writes or overwrites any file. The open tab polls /api/version and refreshes itself.
"""
import datetime as dt
import gzip
import glob
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat  # noqa: E402
from meetings.sources import demo  # noqa: E402
from meetings.core import paths  # noqa: E402
from meetings.core import usage  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.store import meeting_links  # noqa: E402
from meetings.store import meeting_projects  # noqa: E402
from meetings.core import scripts  # noqa: E402

ROOT = digest.ROOT
DATA_DIR = os.path.join(ROOT, "Digests", "data")
PORT = int(os.environ.get("MEETING_DASH_PORT") or __import__("meetings.core.config", fromlist=["_"]).CFG["port"])
ANARLOG_DB = os.path.expanduser(os.environ.get("ANARLOG_DB", "~/Library/Application Support/anarlog/app.db"))
# Calendars never shown on the dashboard, even if switched on in Anarlog
IGNORED_CALENDARS = set(__import__("meetings.core.config", fromlist=["_"]).CFG["ignored_calendars"])
# meeting.localhost: Chrome sends *.localhost to this Mac and treats it as secure, so the dashboard installs as an app
ALLOWED_HOSTS = {"meeting.local", "meeting.localhost", "localhost", "127.0.0.1", "::1"}
# Extra hosts for a hosted copy (e.g. Cloud Run): "meetings.example.com,.run.app" (leading dot = any subdomain)
EXTRA_HOSTS = [h.strip().lower() for h in os.environ.get("MEETING_ALLOWED_HOSTS", "").split(",") if h.strip()]
BIND = os.environ.get("MEETING_DASH_BIND", "")  # e.g. 0.0.0.0 in a container; default = localhost only
LOG_DIR = paths.LOGS


def host_ok(host):
    return host in ALLOWED_HOSTS or any(host == h or (h.startswith(".") and host.endswith(h)) for h in EXTRA_HOSTS)


_NOTE_CACHE = {}   # path -> ((mtime_ns, size), (date, meta, sections))
_TX_CACHE = {}     # path -> ((mtime_ns, size), text)
_JSON_CACHE = {}   # path -> ((mtime_ns, size), data)


def _cached_json(p):
    st = os.stat(p)
    sig = (st.st_mtime_ns, st.st_size)
    hit = _JSON_CACHE.get(p)
    if hit and hit[0] == sig:
        return hit[1]
    with open(p, encoding="utf-8") as f:
        d = json.load(f)
    _JSON_CACHE[p] = (sig, d)
    return d


def all_notes():
    cfg_mod = __import__("meetings.core.config", fromlist=["_"])
    hide_demo = demo.hidden()
    latest = {}
    for sub in ("Inbox", "Reviewed"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, sub)):
            for f in files:
                if not f.endswith(".md"):
                    continue
                p = os.path.join(dirpath, f)
                try:
                    st = os.stat(p)
                    sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
                hit = _NOTE_CACHE.get(p)
                if hit and hit[0] == sig:
                    d, meta, secs = hit[1]
                else:
                    try:
                        with open(p, encoding="utf-8") as fh:
                            meta, body = digest.front_matter(fh.read())
                        d = dt.date.fromisoformat(str(meta.get("date", "")))
                    except (OSError, ValueError):
                        continue
                    secs = digest.split_sections(body)
                    _NOTE_CACHE[p] = (sig, (d, meta, secs))
                if cfg_mod.hidden(meta.get("title")):
                    continue
                if hide_demo and demo.is_demo_note(meta):
                    continue
                mid = str(meta.get("anarlog_id") or p)
                prev = latest.get(mid)
                if prev is None or st.st_mtime_ns >= prev["_mtime"]:
                    latest[mid] = {"id": mid, "path": p, "date": d, "meta": meta, "_mtime": st.st_mtime_ns,
                                   "reviewed": sub == "Reviewed", **secs}
    from meetings.sources import transcripts  # full Meet transcripts fetched later live next to the notes (Digests/transcripts)
    for mid, n in latest.items():
        n.pop("_mtime", None)
        if not n["transcript"]:
            tp = transcripts.path_for(mid)
            try:
                tst = os.stat(tp)
                tsig = (tst.st_mtime_ns, tst.st_size)
            except OSError:
                continue
            thit = _TX_CACHE.get(tp)
            if thit and thit[0] == tsig:
                n["transcript"] = thit[1]
            else:
                tx = re.sub(r"^<!--.*?-->\n", "", transcripts.load(mid)).strip()
                _TX_CACHE[tp] = (tsig, tx)
                n["transcript"] = tx
    return latest


# Each place that ticks actions appends to its own log (actions.jsonl on the Mac, actions-<instance>.jsonl in the
# cloud) so syncing the folder never makes two writers share one file. Reading merges all of them by time.
INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
STATE_LOG = os.path.join(ROOT, "Digests", "state", f"actions-{INSTANCE}.jsonl" if INSTANCE else "actions.jsonl")


def action_state():
    return action_history()[0]


def action_history():
    """Ticks are an append-only log: {"key": ..., "done": bool, "ts": ...} per line; last one wins."""
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(os.path.dirname(STATE_LOG), "actions*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                        rows.append((r.get("ts") or "", i, n, r["key"], bool(r["done"]), r.get("legacy", False)))
                    except (ValueError, KeyError, TypeError):
                        pass
        except OSError:
            pass
    return replay_actions(rows)


def replay_actions(rows):
    """Order across instances by timestamp, breaking ties by file and line."""
    out, times = {}, {}
    for ts, _, _, key, done, legacy in sorted(rows):
        out[key] = done
        if done and ts and not legacy:
            times[key] = ts
        else:
            times.pop(key, None)
    return out, times


OWNER_LOG = os.path.join(ROOT, "Digests", "state", f"owners-{INSTANCE}.jsonl" if INSTANCE else "owners.jsonl")


def owner_state():
    """Owners you set on action items: append-only {"key", "owner", "ts"}; last one wins, "" = back to the AI's."""
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(os.path.dirname(OWNER_LOG), "owners*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                        rows.append((str(r.get("ts", "")), i, n, r["key"], str(r.get("owner") or "")))
                    except (ValueError, KeyError, TypeError):
                        pass
        except OSError:
            pass
    out = {}
    for *_, k, o in sorted(rows):
        if o:
            out[k] = o
        else:
            out.pop(k, None)
    return out


def set_owner(key, owner, by="dashboard"):
    owner = ", ".join(dict.fromkeys(x.strip()[:60] for x in str(owner or "").split(",") if x.strip()))[:200]
    os.makedirs(os.path.dirname(OWNER_LOG), exist_ok=True)
    with open(OWNER_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"key": key, "owner": owner, "by": by,
                            "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")


def set_action(key, done, by="dashboard", legacy=False):
    os.makedirs(os.path.dirname(STATE_LOG), exist_ok=True)
    with open(STATE_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"key": key, "done": bool(done), "by": by, **({"legacy": True} if legacy else {}),
                            "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")


# ---------- your own action items ----------
# Append-only, like ticks and owners: {"op": "add"|"edit"|"hide", "id", "task", "owner", "ts"} per line; replayed in order.
# Done/undone uses the normal action log with key "custom::<id>" (stable when you edit the text).
CUSTOM_LOG = os.path.join(ROOT, "Digests", "state", f"custom_actions-{INSTANCE}.jsonl" if INSTANCE else "custom_actions.jsonl")


def custom_actions():
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(os.path.dirname(CUSTOM_LOG), "custom_actions*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    rows.append((r.get("ts", ""), i, n, r))
        except OSError:
            pass
    items = {}
    for _, _, _, r in sorted(rows, key=lambda x: x[:3]):
        cid = str(r.get("id") or "")
        if not cid:
            continue
        if r.get("op") == "add":
            items[cid] = {"id": cid, "task": r.get("task", ""), "owner": r.get("owner", ""), "topic": r.get("topic", ""),
                          "parent": r.get("parent", ""), "added": r.get("ts", ""),
                          "key": f"custom::{cid}", "custom": True, "done": False}
        elif cid in items and r.get("op") == "edit":
            items[cid].update({k: r[k] for k in ("task", "owner", "topic", "parent") if k in r})
        elif r.get("op") == "hide":
            items.pop(cid, None)
    for a in items.values():  # a sub-action whose parent was removed, or a loop, becomes top-level again
        seen, p = {a["id"]}, a["parent"]
        while p and p in items and p not in seen:
            seen.add(p); p = items[p]["parent"]
        if a["parent"] and (a["parent"] not in items or p in seen):
            a["parent"] = ""
    return sorted(items.values(), key=lambda a: a["added"], reverse=True)


def custom_action_op(body):
    """add: {"tasks": [{"task", "owner", "done", "topic", "parent"?}]} · edit: {"id", "task"?, "owner"?, "topic"?, "parent"?}
    · hide: {"id"}. "parent" is another custom action's id ("" = top level): sub-actions nest under it."""
    ok_parent = lambda v, me="": str(v or "") if re.fullmatch(r"[a-f0-9]{12}", str(v or "")) and str(v) != me else ""
    import uuid
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    op, out = body.get("op"), []
    if op == "add":
        for t in (body.get("tasks") or [])[:200]:
            task = " ".join(str((t or {}).get("task") or "").split())[:500]
            if not task:
                continue
            cid = uuid.uuid4().hex[:12]
            out.append({"op": "add", "id": cid, "task": task, "owner": str(t.get("owner") or "")[:200],
                        "topic": " ".join(str(t.get("topic") or "").split())[:200], "parent": ok_parent(t.get("parent")), "ts": now})
            if t.get("done"):
                set_action(f"custom::{cid}", True)
    elif op in ("edit", "hide") and re.fullmatch(r"[a-f0-9]{12}", str(body.get("id") or "")):
        r = {"op": op, "id": body["id"], "ts": now}
        if op == "edit":
            r.update({k: " ".join(str(body[k]).split())[:500] for k in ("task", "owner", "topic") if k in body})
            if "parent" in body:
                r["parent"] = ok_parent(body["parent"], body["id"])
        out.append(r)
    else:
        raise ValueError("bad request")
    os.makedirs(os.path.dirname(CUSTOM_LOG), exist_ok=True)
    with open(CUSTOM_LOG, "a", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps({**r, "by": "dashboard"}, ensure_ascii=False) + "\n")
    return [r["id"] for r in out]


# ---------- pinned actions (up to MAX_PINS open ones stay at the top of Actions) ----------
PIN_LOG = os.path.join(ROOT, "Digests", "state", f"pins-{INSTANCE}.jsonl" if INSTANCE else "pins.jsonl")
MAX_PINS = 3


def pin_state():
    """Append-only {"key", "pinned", "ts"}; last one wins. Returns pinned keys, oldest pin first."""
    rows = []
    for i, p in enumerate(sorted(glob.glob(os.path.join(os.path.dirname(PIN_LOG), "pins*.jsonl")))):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    rows.append((r.get("ts", ""), i, n, r))
        except OSError:
            pass
    pins = {}
    for ts, _, _, r in sorted(rows, key=lambda x: x[:3]):
        k = r.get("key")
        if not isinstance(k, str):
            continue
        if r.get("pinned"):
            pins.setdefault(k, ts)
        else:
            pins.pop(k, None)
    return [k for k, _ in sorted(pins.items(), key=lambda kv: kv[1])]


def set_pin(key, pinned, by="dashboard"):
    os.makedirs(os.path.dirname(PIN_LOG), exist_ok=True)
    with open(PIN_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"key": key, "pinned": bool(pinned), "by": by,
                            "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")


# ---------- decisions (Home: Decision Inbox, Daily Brief priorities) ----------
# decisions.py finds the decisions; only what you do with one is stored here. Append-only, one line per change:
# {"id", "status", "ts", "by", and optionally "until" (snoozed, YYYY-MM-DD), "owner" (decided by / delegated to),
#  "decision" (what was decided), "rationale", "note" (e.g. what information you asked for), "project", "title",
#  "sources" ([labels]), "text"}. Last one wins; "open" puts it back in the inbox. Nothing is ever rewritten.
DECISION_LOG = os.path.join(ROOT, "Digests", "state", f"decisions-{INSTANCE}.jsonl" if INSTANCE else "decisions.jsonl")
# The same log holds every work item's status: decisions (dec:…), dependencies (dep:…, "resolved") and the Daily
# Brief's own rows (snoozed for a day). One status per id, read by every view.
DECISION_STATUSES = ("open", "decided", "reviewed", "delegated", "info_requested", "snoozed", "deferred", "dismissed",
                     "resolved")
DECISION_TEXT = {"note": 1000, "text": 300, "owner": 120, "decision": 2000, "rationale": 2000, "project": 200, "title": 200}


def decision_state(paths=None):
    rows = []
    paths = paths if paths is not None else sorted(glob.glob(os.path.join(os.path.dirname(DECISION_LOG), "decisions*.jsonl")))
    for i, p in enumerate(paths):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("status") in DECISION_STATUSES:
                        rows.append((str(r.get("ts", "")), i, n, r))
        except OSError:
            pass
    out = {}
    for *_, r in sorted(rows, key=lambda x: x[:3]):
        if r["status"] == "open":
            out.pop(r["id"], None)
            continue
        until = str(r.get("until") or "")
        out[r["id"]] = {"status": r["status"], "ts": r.get("ts", ""), "by": str(r.get("by") or ""),
                        "until": until if re.fullmatch(r"\d{4}-\d{2}-\d{2}", until) else "",
                        "sources": [str(x)[:200] for x in r.get("sources", [])[:12]] if isinstance(r.get("sources"), list) else [],
                        **{k: str(r.get(k) or "")[:n] for k, n in DECISION_TEXT.items()}}
    return out


def set_decision(did, status, by="dashboard", **fields):
    """fields: until, owner, decision, rationale, note, project, title, text, source, sources (validated, capped)."""
    rec = {"id": did, "status": status, "by": by, "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    until = str(fields.get("until") or "")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", until):
        rec["until"] = until
    for k, n in {**DECISION_TEXT, "source": 300}.items():
        if fields.get(k):
            rec[k] = str(fields[k])[:n]
    if isinstance(fields.get("sources"), list):
        rec["sources"] = [str(x)[:200] for x in fields["sources"][:12]]
    os.makedirs(os.path.dirname(DECISION_LOG), exist_ok=True)
    with open(DECISION_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------- smart refresh ----------
import subprocess  # noqa: E402
import threading  # noqa: E402
REFRESH = {"running": False, "started": None, "finished": None, "steps": []}
STEPS = [("Anarlog recordings", ["anarlog.py"]),
         ("Google Calendar", ["google_calendar.py", "--force"]),
         ("Google Meet notes", ["google_meet.py", "--days", "3"]),
         ("Drop folder", ["drop_folder.py", "--once"]),
         ("Email & Drive context", ["enrich.py", "--missing"]),
         ("Email attachments", ["attachments.py", "--missing"]),
         ("Duplicate actions", ["dedupe_actions.py", "--missing"]),
         ("Combine recordings (Anarlog + Google Meet)", ["merge_notes.py", "--missing"]),
         ("Jira & Confluence", ["jira.py", "--missing"]),
         ("Quick links for your stack", ["stack_links.py", "--max-age-days", "14"]),
         ("Web research", ["research.py", "--missing"]),
         ("Meeting prep (next 24h)", ["prep.py", "--upcoming"]),
         ("Summaries", ["rollup.py"]),
         ("IT portfolio", ["portfolio.py", "--sync", "--max-age-hours", "24"]),
         ("Google Chat spaces", ["chat_spaces.py"]),
         ("Projects", ["projects.py"]),
         ("Decisions", ["decisions.py"])]
# A hosted copy can limit Refresh to the steps it can run, e.g. MEETINGS_REFRESH_STEPS="rollup.py"
if os.environ.get("MEETINGS_REFRESH_STEPS"):
    _keep = {x.strip() for x in os.environ["MEETINGS_REFRESH_STEPS"].split(",")}
    STEPS = [st for st in STEPS if st[1][0] in _keep]


# Refresh: cheap syncs first and soon (P1), AI catch-up after (P2, still at most hourly per roll-up kind), web research
# and stack links in the background (P3, when you are idle and the budget allows). The steps show as before.
STEP_PRIORITY = {"anarlog.py": 1, "google_calendar.py": 1, "google_meet.py": 1, "drop_folder.py": 1, "enrich.py": 1, "prep.py": 1, "portfolio.py": 1, "chat_spaces.py": 1,
                 "attachments.py": 2, "dedupe_actions.py": 2, "merge_notes.py": 2, "jira.py": 2, "rollup.py": 2, "projects.py": 2,
                 "decisions.py": 2, "stack_links.py": 3, "research.py": 3}


def run_refresh():
    from meetings.core import taskq
    at = dt.datetime.now().astimezone()
    steps = []
    for name, args in STEPS:
        pr = STEP_PRIORITY.get(args[0], 2)
        tid = taskq.enqueue([args], pr, reason="Refresh", label=name, not_before=at if pr == 2 else None)
        steps.append({"name": name, "state": "pending", "tid": tid, "priority": pr})
    REFRESH.update(running=True, started=at.isoformat(timespec="seconds"), finished=None, steps=steps)
    QWAKE.set()


def refresh_sync(tasks):
    """Keep REFRESH (what the Refresh popover shows) in step with the queue."""
    if not REFRESH.get("steps"):
        return
    st_map = {"pending": "pending", "running": "running", "done": "ok", "failed": "error", "skipped": "ok", "cancelled": "ok"}
    busy = False
    for st in REFRESH["steps"]:
        t = tasks.get(st.get("tid"))
        if not t:
            continue
        st["state"] = st_map.get(t["state"], "pending")
        if t["state"] == "pending" and t["priority"] == 3:
            st["state"], st["detail"] = "later", "in the background, when you are idle"
        elif t["state"] in ("done", "failed", "skipped"):
            st["detail"] = (t.get("detail") or "")[-200:]
        if t["state"] in ("pending", "running") and t["priority"] < 3:
            busy = True
    if REFRESH["running"] and not busy:
        REFRESH.update(running=False, finished=dt.datetime.now().astimezone().isoformat(timespec="seconds"))


# ---------- the queue runner (taskq.py): every background and on-demand job goes through here ----------
RUNNING = {}       # task id -> task, started by this server
RESET = {"busy": False}  # Settings -> Danger zone: the queue starts nothing while the data is being deleted
QWAKE = threading.Event()
ACTIVE = {"t": 0.0}  # last time you used the dashboard (POST /api/active): background work waits 10 min after it


def _run_task(t):
    from meetings.core import failures
    from meetings.core import taskq
    try:
        outs, ok = [], True
        for st in t["steps"]:
            try:
                r = subprocess.run([*scripts.cmd(st[0]), *st[1:]], capture_output=True, text=True,
                                   timeout=4 * 3600 if st[0] == "refresh_actions.py" else 3600, cwd=HERE)
                rc, out = r.returncode, r.stdout + r.stderr
            except subprocess.TimeoutExpired:
                rc, out = 1, "timed out"
            with open(os.path.join(LOG_DIR, "meeting-refresh.log"), "a") as log:
                log.write(f"--- {dt.datetime.now():%F %T} [P{t['priority']}] {' '.join(st)}\n{out}")
            outs.append(out)
            ok = ok and rc == 0
        text = "\n".join(outs)
        last = (text.strip().splitlines() or [""])[-1][-200:]
        if not ok and failures.is_limit(text):  # not the task's fault: try again when the limit lifts
            taskq.mark(t["id"], "defer", not_before=taskq.reset_iso(text), detail="usage limit: " + last)
            state = "queued"
        else:
            taskq.mark(t["id"], "done" if ok else "fail", detail=last)
            state = "done" if ok else "error"
        for k in t.get("jobkeys") or []:
            JOBS[k] = state
    finally:
        RUNNING.pop(t["id"], None)
        QWAKE.set()


def queue_runner(every=5):
    import time
    from meetings.core import taskq
    taskq.recover()
    for t in taskq.load().values():  # after a restart the page still shows what is waiting
        for k in t["jobkeys"] if t["state"] == "pending" else ():
            JOBS[k] = "queued"
    last_periodic = 0.0
    while True:
        try:
            if time.time() - last_periodic > 600:
                taskq.ensure_periodic()
                last_periodic = time.time()
            if RESET["busy"]:   # deleting the data folders: start nothing until the reset is done
                QWAKE.wait(every); QWAKE.clear()
                continue
            tasks = taskq.load()
            running = [tasks[i] for i in list(RUNNING) if i in tasks]
            budget = {**taskq.budget_today(), "paused": taskq.paused()}
            for t in taskq.pick(tasks, running, online=_net().online(), idle_s=time.time() - ACTIVE["t"], budget=budget):
                RUNNING[t["id"]] = t
                taskq.mark(t["id"], "start")
                for k in t.get("jobkeys") or []:
                    JOBS[k] = "running"
                threading.Thread(target=_run_task, args=(t,), daemon=True).start()
            refresh_sync(taskq.load())
        except Exception as ex:  # noqa: BLE001 - the runner must never stop
            print(f"{dt.datetime.now():%F %T} queue: {ex}", flush=True)
        QWAKE.wait(every)
        QWAKE.clear()


def queue_state():
    from meetings.core import taskq
    return {**taskq.summary(taskq.load()), "budget": taskq.budget_today(), "paused": taskq.paused(),
            "online": _net().online(), "idle_s": int(__import__("time").time() - ACTIVE["t"]),
            "rules": {"debounce_min": {k: v // 60 for k, v in taskq.DEBOUNCE.items()}, "gap_min": {k: v // 60 for k, v in taskq.MIN_GAP.items()},
                      "idle_min": taskq.IDLE_S // 60, "slots": {k: list(v) for k, v in {**taskq.WEEKLY, **{kk: tuple(vv) for kk, vv in (__import__("meetings.core.config", fromlist=["_"]).CFG.get("ai_schedule") or {}).items()}}.items()}}}


PREP = {}  # event_id -> "running" | "queued" | "done" | "error"
JOBS = {}  # "actions:<meeting_id>" / "enrich:<meeting_id>" -> "running" | "queued" | "done" | "error"

# ---------- offline: AI work asked for without internet waits here and runs when the connection is back ----------
QUEUE = []  # [{"what": "job"|"prep"|"project", "args": [...], "label": str, "ts": iso}]
NET = {"online": True, "changed": None, "catchup": None}


def _net():
    from meetings.core import failures
    return failures


def queue_if_offline(what, args, label):
    """True (and queued) when there is no internet; the watcher runs it later."""
    if _net().online():
        return False
    if not any(q["what"] == what and q["args"] == args for q in QUEUE):
        QUEUE.append({"what": what, "args": args, "label": label,
                      "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds")})
    return True


def net_watch(every=30):
    """Notices when the internet comes back: runs the queued AI work one item at a time, then a catch-up sync."""
    import time
    while True:
        on = _net().online(max_age=0)
        if on != NET["online"]:
            NET.update(online=on, changed=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
            print(f"{dt.datetime.now():%F %T} internet {'back' if on else 'lost'}", flush=True)
            if on:  # catch up on what the background jobs skipped while offline
                NET["catchup"] = NET["changed"]
                start_refresh()
        while on and QUEUE:
            q = QUEUE.pop(0)
            print(f"{dt.datetime.now():%F %T} running queued: {q['label']}", flush=True)
            if q["what"] == "job":
                start_job(*q["args"], wait=True)
            elif q["what"] == "prep":
                start_prep(*q["args"], wait=True)
            elif q["what"] == "project":
                start_project_refresh(*q["args"])
            elif q["what"] == "chat":
                JOBS.pop("chat:" + q["args"][0], None)
                start_chat_sync(*q["args"])
        time.sleep(every)


GSTATUS = {"data": None, "at": 0.0, "running": False}
GSTATUS_LOCK = threading.Lock()


def google_status(force=False):
    """Health of both Google sources (gwscli + claude.ai connectors), checked in the background and cached 1 h."""
    import time
    from meetings.google import workspace

    def check():
        try:
            data = workspace.status()
        except Exception as ex:  # a broken check must never take the server down
            data = {"error": str(ex)[:300]}
        with GSTATUS_LOCK:
            GSTATUS.update(data=data, at=time.time(), running=False)

    with GSTATUS_LOCK:
        if not GSTATUS["running"] and (force or GSTATUS["data"] is None or time.time() - GSTATUS["at"] > 3600):  # hourly; Check again forces
            GSTATUS["running"] = True
            threading.Thread(target=check, daemon=True).start()
        return {**(GSTATUS["data"] or {}), "checking": GSTATUS["running"]}


def actions_all_state():
    """'running' while refresh_actions.py holds its lock (it runs detached, so it survives a dashboard restart)."""
    from meetings.core import jobs
    with jobs.job_lock("actions_all", blocking=False) as free:
        return "" if free else "running"


def start_actions_all():
    if actions_all_state() == "running":
        return
    if queue_if_offline("job", ["actions_all", "all"], "refresh all actions"):
        JOBS["actions_all:all"] = "queued"
        return
    with open(os.path.join(LOG_DIR, "meeting-refresh.log"), "a") as log:
        subprocess.Popen([*scripts.cmd("refresh_actions.py")], stdout=log, stderr=log,
                         start_new_session=True, cwd=HERE)
    JOBS["actions_all:all"] = "running"


def start_job(kind, mid, wait=False):
    if kind == "actions_all":
        return start_actions_all()
    k = f"{kind}:{mid}"
    if JOBS.get(k) == "running":
        return
    one = {"project_context": ["project_context.py", mid], "jira_project": ["jira.py", "--project", mid],
           "actions": ["extract_actions.py", mid], "enrich": ["enrich.py", mid, "--force"],
           "combine": ["merge_notes.py", mid],
           "research": ["research.py", mid, "--force"], "jira": ["jira.py", mid, "--force"],
           "projects": ["projects.py", "--force"], "mail": ["mail_view.py", mid], "attachments": ["attachments.py", mid],
           "reply": ["mail_reply.py", mid], "dedupe": ["dedupe_actions.py", mid, "--force"],
           "actions_all": ["refresh_actions.py"], "decisions": ["decisions.py", "--force"]}
    # "meeting": refresh everything about one meeting, one step after the other (each step shows as running)
    steps = [(s, one[s]) for s in ("actions", "dedupe", "enrich", "attachments", "jira", "research")] if kind == "meeting" else [(kind, one[kind])]
    from meetings.core import taskq
    keys = [k, *(f"{s}:{mid}" for s, _ in steps)]
    taskq.enqueue([args for _, args in steps], taskq.P0, reason="you asked", label=f"{kind} · {mid}", jobkeys=keys)
    state = "running" if _net().online() else "queued"
    for x in keys:
        JOBS[x] = state
    QWAKE.set()
    if wait:  # callers that need the result (rare): wait until the queue has run it
        import time
        while JOBS.get(k) in ("running", "queued"):
            time.sleep(2)


TLDR = {}
PROJ_REFRESH = {}  # project name -> {"running", "started", "finished", "steps": [{name, state, detail}]}
PROJ_STEPS = [("Meetings from Anarlog", ["anarlog.py"]),
              ("Google Meet notes", ["google_meet.py", "--days", "7"]),
              ("Email, calendar & Drive files", ["project_context.py", "{name}"]),
              ("Project summary", ["projects.py"])]
if os.environ.get("MEETINGS_REFRESH_STEPS"):
    PROJ_STEPS = [st for st in PROJ_STEPS if st[1][0] in _keep]


def start_chat_sync(name, summarize=False):
    """Read the project's linked Google Chat spaces now; summarize=True also writes a new AI summary (Codex first)."""
    k = "chat:" + name
    if JOBS.get(k) == "running":
        return
    if queue_if_offline("chat", [name, bool(summarize)], f"chat · {name}"):
        JOBS[k] = "queued"
        return
    JOBS[k] = "running"

    def run():
        try:
            r = subprocess.run([*scripts.cmd("chat_spaces.py"), "--project", name, *(["--summarize"] if summarize else [])],
                               capture_output=True, text=True, timeout=600)
            rc, out = r.returncode, r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            rc, out = 1, "timed out"
        with open(os.path.join(LOG_DIR, "meeting-refresh.log"), "a") as log:
            log.write(f"--- {dt.datetime.now():%F %T} chat:{name}\n{out}")
        JOBS[k] = "done" if rc == 0 else "error"
    threading.Thread(target=run, daemon=True).start()


def start_project_refresh(name):
    st = PROJ_REFRESH.get(name)
    if st and st["running"]:
        return st
    if queue_if_offline("project", [name], f"project · {name}"):
        st = PROJ_REFRESH[name] = {"running": False, "queued": True, "started": None, "finished": None, "steps": []}
        return st
    st = PROJ_REFRESH[name] = {"running": True, "started": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                               "finished": None, "steps": [{"name": n, "state": "pending"} for n, _ in PROJ_STEPS]}

    def run():
        with open(os.path.join(LOG_DIR, "meeting-refresh.log"), "a") as log:
            for i, (n, args) in enumerate(PROJ_STEPS):
                st["steps"][i]["state"] = "running"
                args = [a.replace("{name}", name) for a in args]
                if args[0] == "projects.py":  # regrouping all projects is the expensive part: one queued run for a burst
                    from meetings.core import taskq
                    taskq.enqueue([args], taskq.P2, reason=f"project refresh · {name}", label="Project summaries")
                    QWAKE.set()
                    st["steps"][i].update(state="ok", detail="queued: runs once for all recent refreshes (at most hourly)")
                    continue
                try:
                    r = subprocess.run([*scripts.cmd(args[0]), *args[1:]],
                                       capture_output=True, text=True, timeout=1800)
                    ok, out = r.returncode == 0, (r.stderr if r.returncode and r.stderr.strip() else r.stdout)
                except subprocess.TimeoutExpired:
                    ok, out = False, "timed out"
                log.write(f"--- {dt.datetime.now():%F %T} project {name}: {n}\n{out}\n")
                st["steps"][i].update(state="ok" if ok else "error", detail=((out or "").strip().splitlines() or [""])[-1][-200:])
        st.update(running=False, finished=dt.datetime.now().astimezone().isoformat(timespec="seconds"))
    threading.Thread(target=run, daemon=True).start()
    return st


def _newest_json_glob(sub, pattern):
    """Newest file that parses (a broken newest file falls back to the one before), or {}."""
    return demo.newest_json(os.path.join(ROOT, "Digests", sub), pattern) or {}


def _newest_json(sub):
    return _newest_json_glob(sub, "*.json")


PROJECT_JOBS = ("project_context", "jira_project")
PROJECT_WRITE = threading.Lock()


def _category_revision(project, user):
    return [user["category"], (project.get("manual", {}).get("category") or {}).get("ts")]


def projects(notes=None, events=None):
    """Merge the newest classification with dashboard projects and their latest source data."""
    P, pf = _newest_json("projects"), _newest_json("portfolio")
    if demo.hidden():
        P["projects"] = [p for p in P.get("projects", []) if not p.get("demo")]
    by_row = {r["row"]: r for r in pf.get("rows", [])}
    for p in P.get("projects", []):
        p["portfolio"] = [by_row[r] for r in p.get("portfolio", []) if isinstance(r, int) and r in by_row]
    try:
        ov = __import__("meetings.store.overrides", fromlist=["_"])
        ov.apply(P.get("projects", []))
        for p in P.get("projects", []):  # pinned before colours existed: give each its own, once (saved, then editable)
            if p.get("pinned") and not p.get("color"):
                p["color"] = ov.set(p["name"], "color", ov.free_color(except_project=p["name"]))["value"]
    except Exception:
        pass
    from meetings.store import categories
    from meetings.store import user_projects
    from meetings.core import jobs
    user = {}
    try:  # a bad line in user_projects.jsonl must never take the whole payload down
        user = user_projects.load()
        P["projects"] = user_projects.merge(P.get("projects", []), user)
        stubs = [p for p in P["projects"] if p.get("user_created") and "ai" not in p]
        if stubs:
            __import__("meetings.store.overrides", fromlist=["_"]).apply(stubs)
    except Exception as ex:  # noqa: BLE001
        print(f"{dt.datetime.now():%F %T} projects: user projects skipped ({ex})", flush=True)
        P.setdefault("projects", [])
    catalog = categories.load()
    P.update(categories=catalog.names(), groups=catalog.config_names())
    suggestions = categories.suggestion_states()
    for p in P["projects"]:
        p["category"] = catalog.display(p.get("category"))
        if "ai" in p:
            p["ai"]["category"] = catalog.display(p["ai"].get("category"))
        manual = p.get("manual", {})
        if "category" in manual:
            manual["category"] = {**manual["category"], "value": catalog.display(manual["category"]["value"])}
        key = p.get("user_name", "").lower()
        suggestion = suggestions.get(key, {})
        if key not in user or suggestion.get("revision") != _category_revision(p, user[key]):
            continue
        status = suggestion.get("status")
        if status == "pending" and not categories.suggestion_pending(suggestion):
            status = "error"
        if status in ("pending", "error", "applied", "proposed"):
            p["category_suggestion"] = {"status": status}
        if status == "proposed":
            proposed = categories.suggestion_result(suggestion.get("result"), P["categories"])
            p["category_suggestion"]["result"] = proposed
    try:  # email/calendar/Drive context saved under the AI's name or your name: newest wins
        from meetings.ai import project_context
        ctx = project_context.latest_all()
        for p in P.get("projects", []):
            if p.get("user_created"):
                key = p["user_name"]
                p["gather_jobs"] = {k: JOBS.get(f"{k}:{key}", "") for k in PROJECT_JOBS}
                p["jira"] = jobs.newest_json("jira", "project:" + project_context.slug(key))
            cs = [ctx.get(project_context.slug(n)) for n in (p["name"], p.get("ai_name"), p.get("user_name")) if n]
            cs = [c for c in cs if c]
            p["context"] = max(cs, key=lambda c: c.get("generated_at", "")) if cs else None
            p["refresh"] = PROJ_REFRESH.get(p["name"])
    except Exception:
        pass
    try:  # Google Chat spaces you linked to the project (chat_spaces.py): what needs you, recent messages
        from meetings.google import chat_spaces
        for p in P.get("projects", []):
            p["chat"] = chat_spaces.for_project([n for n in (p["name"], p.get("ai_name"), *p.get("aliases", [])) if n])
            p["chat_job"] = JOBS.get("chat:" + p["name"], "")
    except Exception:
        pass
    try:
        from meetings.store import briefs
        briefs.apply(P["projects"])
        for p in P["projects"]:
            if p.get("user_created") and p["user_name"].lower() != p["name"].lower():
                p["brief"] = briefs.get(p["user_name"]) or p["brief"]
    except Exception:
        pass
    if pf:
        P["portfolio_info"] = {"url": pf.get("url", ""), "generated_at": pf.get("generated_at"), "rows": len(by_row)}
    choices = meeting_projects.load()
    if (notes is None or events is None) and any(names is not None for _, names in choices.values()):
        data = api_data()
        notes, events = data["meetings"], data["events"]
    P["event_projects"] = meeting_projects.apply(P["projects"], notes or [], events or [], choices=choices)
    return P


def set_meeting_projects(body):
    if not isinstance(body, dict) or body.get("scope") not in ("meeting", "series"):
        raise ValueError("Choose this meeting or the whole series.")
    mid, eid = body.get("meeting_id"), body.get("event_id")
    supplied = [key for key in (mid, eid) if key is not None]
    if len(supplied) != 1 or not isinstance(supplied[0], str) or not supplied[0]:
        raise ValueError("Choose one meeting or calendar event.")
    scope, names = body["scope"], body.get("projects")
    clear = body.get("clear") is True or ("projects" in body and names is None)
    if not clear and not (isinstance(names, list) and all(isinstance(n, str) for n in names)):
        raise ValueError("Projects must be a list of names.")
    with PROJECT_WRITE:
        data = api_data()
        notes, events = data["meetings"], data["events"]
        if mid:
            item = next((m for m in notes if mid == m["id"] or mid in m.get("aliases", [])), None)
            key = item["id"] if item else ""
        else:
            item = next((e for e in events if eid == e["id"]), None)
            key = meeting_projects.event_key(eid)
        if item is None:
            raise ValueError("Unknown meeting or calendar event.")
        if scope == "series":
            key = meeting_projects.series_key(item["title"])
            if not key:
                raise ValueError("This meeting has no usable series title.")

        stored = None
        if not clear:
            lookup = meeting_projects.project_lookup(projects(notes, events)["projects"])
            stored = []
            for name in names:
                p = lookup.get(name.strip().casefold())
                if p is None:
                    raise ValueError(f"Unknown project: {name}")
                stable = p.get("user_name") or p.get("ai_name") or p["name"]
                if stable not in stored:
                    stored.append(stable)
        meeting_projects.write(scope, key, stored)
        result = projects(notes, events)
        return {"ok": True, "projects": result["projects"], "event_projects": result["event_projects"]}


def item_key(kind, item_id):
    if kind not in ("note", "event") or not isinstance(item_id, str) or not item_id:
        raise ValueError("Choose a meeting or a calendar event.")
    data = api_data()
    if kind == "note":
        m = next((x for x in data["meetings"] if x["id"] == item_id or item_id in (x.get("aliases") or [])), None)
        if not m:
            raise ValueError("Unknown meeting.")
        return f"note:{m['id']}", data
    if not any(e["id"] == item_id for e in data["events"]):
        raise ValueError("Unknown calendar event.")
    return f"event:{item_id}", data


def link_suggestions(kind, item_id):
    """The chain icon: meetings worth connecting to this one (no AI), plus what is already connected."""
    key, data = item_key(kind, item_id)
    linked = meeting_links.graph(data["meetings"], data["events"]).get(key, [])
    return {"key": key, "links": linked, "suggestions": meeting_links.suggest(
        key, data["meetings"], data["events"], (data.get("projects") or {}).get("projects", []), linked)}


def set_meeting_links(body):
    """Connect (or disconnect) one meeting with one or more others. Body: {kind, id, add: [keys], remove: [keys]}."""
    if not isinstance(body, dict):
        raise ValueError("expected a link object")
    key, data = item_key(body.get("kind"), body.get("id"))
    alive = {f"note:{i}": f"note:{m['id']}" for m in data["meetings"] for i in [m["id"], *(m.get("aliases") or [])]}
    alive.update({f"event:{e['id']}": f"event:{e['id']}" for e in data["events"]})
    for op in ("add", "remove"):
        keys = body.get(op) or []
        if not isinstance(keys, list) or len(keys) > 50:
            raise ValueError("expected a list of meetings")
        for k in keys:
            if k not in alive:
                raise ValueError(f"Unknown meeting: {k}")
            if alive[k] != key:
                meeting_links.write(key, alive[k], op == "add")
    return {"ok": True, "key": key}


def project_category_suggest(body):
    """Reserve one attempt before calling the model, then save only if the category stayed put."""
    from meetings.store import categories
    from meetings.store import overrides
    from meetings.store import user_projects

    name = body.get("name")
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 80:
        return 400, {"error": "Invalid project name."}
    key = name.strip().lower()

    def current():
        user = user_projects.load().get(key)
        data = projects()
        project = next((p for p in data["projects"] if p.get("user_name", "").lower() == key), None)
        return project, user, data

    with PROJECT_WRITE:
        p, user, data = current()
        if not p or not user or user["archived"]:
            return 404, {"error": "Unknown or archived user project."}
        revision = _category_revision(p, user)
        prior = categories.suggestion_states().get(key, {})
        if categories.suggestion_pending(prior):
            return 409, {"error": "A category suggestion is already running."}
        if body.get("again") is not True and (prior or any(revision)):
            return 409, {"error": "Use the category menu to request another suggestion."}
        attempt = categories.record_suggestion(key, "pending", revision)

    failed = False
    try:
        answer = categories.suggest({**p, "name": user["name"]}, data["categories"])
    except (RuntimeError, OSError):
        failed = True

    with PROJECT_WRITE:
        p, user, data = current()
        if categories.suggestion_states().get(key, {}).get("ts") != attempt["ts"]:
            return 200, data
        if not p or not user or _category_revision(p, user) != revision:
            categories.record_suggestion(key, "superseded", revision)
        elif failed:
            categories.record_suggestion(key, "error", revision)
        else:
            result = categories.suggestion_result(answer, data["categories"])
            if result["is_new"]:
                categories.record_suggestion(key, "proposed", revision, result=result)
            else:
                value = result["category"]
                user_projects.write("edit", {"name": user["name"], "category": value}, by="ai")
                override_ts = None
                if revision[1]:
                    override_ts = overrides.set(p["name"], "category", value, by="ai")["ts"]
                categories.record_suggestion(key, "applied", [value, override_ts])
        return 200, projects()


def extracted_actions():
    """All AI-extracted action files, grouped by meeting id."""
    out = {}
    for p in sorted(glob.glob(os.path.join(ROOT, "Digests", "actions", "*.json"))):
        if demo.hidden() and demo.is_demo_file(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            out.setdefault(d["meeting_id"], []).extend(d.get("actions", []))
            if d.get("tldr"):
                TLDR[d["meeting_id"]] = {**d["tldr"], "generated_at": d.get("generated_at"),
                                         "provider": d.get("provider")}
        except (OSError, ValueError, KeyError):
            pass
    return out


def start_prep(event_id, wait=False):
    if PREP.get(event_id) == "running":
        return
    if queue_if_offline("prep", [event_id], f"prep · {event_id}"):
        PREP[event_id] = "queued"
        return
    PREP[event_id] = "running"

    def run():
        try:
            r = subprocess.run([*scripts.cmd("prep.py"), "--event", event_id],
                               capture_output=True, text=True, timeout=2400)
            rc, out = r.returncode, r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            rc, out = 1, "timed out"
        with open(os.path.join(LOG_DIR, "meeting-refresh.log"), "a") as log:
            log.write(f"--- {dt.datetime.now():%F %T} prep {event_id}\n{out}")
        PREP[event_id] = "done" if rc == 0 else "error"
    if wait:
        return run()
    threading.Thread(target=run, daemon=True).start()


def start_refresh():
    if not REFRESH["running"]:
        threading.Thread(target=run_refresh, daemon=True).start()
        REFRESH["running"] = True
    return REFRESH


def email_context(sub="email"):
    """Newest email/Drive context file per meeting (or, with sub="research" / "prep", web research / meeting prep)."""
    by_prefix = {}
    for p in sorted(glob.glob(os.path.join(ROOT, "Digests", sub, "[!_]*.json"))):
        base = os.path.basename(p)
        prefix = base.rsplit("__", 1)[0] if "__" in base else base
        by_prefix.setdefault(prefix, []).append(p)
    out = {}
    for paths_ in by_prefix.values():
        for p in reversed(paths_):
            try:
                d = _cached_json(p)
                out[d.get("meeting_id")] = d
                break
            except (OSError, ValueError):
                continue
    return out


def _att_pub(i):
    """What the page needs about one pulled attachment (see attachments.py)."""
    if not i:
        return None
    out = {k: i[k] for k in ("status", "size", "kind", "summary", "points", "relevance", "error") if i.get(k)}
    if i.get("path", "").startswith("Attachments/"):
        out["url"] = "/att/" + "/".join(quote(x) for x in i["path"].split("/")[1:])
    return out


def att_path(rel):
    """Absolute path of a pulled attachment from its /att/ link part, or None (never outside Attachments/)."""
    base = os.path.realpath(os.path.join(ROOT, "Attachments"))
    p = os.path.realpath(os.path.join(base, unquote(rel)))
    return p if p.startswith(base + os.sep) and os.path.isfile(p) else None


PREV_DIR = os.path.join(paths.CACHE, "att-previews")


def att_preview(p):
    """A PNG of the file's first page/slide made by Quick Look (cached; macOS only)."""
    if sys.platform != "darwin":
        return None
    out = os.path.join(PREV_DIR, hashlib.sha1(f"{p}|{os.stat(p).st_mtime_ns}".encode()).hexdigest())
    png = os.path.join(out, os.path.basename(p) + ".png")
    if not os.path.isfile(png):
        os.makedirs(out, exist_ok=True)
        try:
            subprocess.run(["/usr/bin/qlmanage", "-t", "-s", "1600", "-o", out, p], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            return None
    return png if os.path.isfile(png) else None


def pdf2png():
    """meetings/web/pdf2png.swift compiled once into the cache (keeps transparency; `qlmanage -t` paints a white page). None if no swiftc."""
    src = os.path.join(HERE, "src", "meetings", "web", "pdf2png.swift")
    exe = os.path.join(PREV_DIR, f"pdf2png-{os.stat(src).st_mtime_ns:x}")
    if not os.path.isfile(exe):
        os.makedirs(PREV_DIR, exist_ok=True)
        try:
            subprocess.run(["/usr/bin/swiftc", "-O", src, "-o", exe], capture_output=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            return None
    return exe if os.access(exe, os.X_OK) else None


QL_LOCK = threading.Lock()
QL_TYPES = {"pptx", "ppt", "pps", "ppsx", "key", "odp", "docx", "doc", "rtf", "odt", "pages", "xlsx", "xls", "ods", "numbers"}
SOFFICE = next((x for x in (paths.which("soffice", "SOFFICE_BIN"), paths.which("libreoffice"),
                            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
                            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "LibreOffice", "program", "soffice.exe"))
                if x and os.path.isfile(x)), None)
PDF_PAGE = ("<!doctype html><html><head><meta charset='utf-8'><base href='/attfull/{key}/'><style>html,body{{margin:0;height:100%}}"
            "embed{{width:100%;height:100%;border:0}}</style></head><body><embed src='{name}' type='application/pdf'></body></html>")
MAX_PAGES = 200
SHEET = ("<!doctype html><html><head><meta charset='utf-8'><base href='/attfull/{key}/'><style>"
         "body{{margin:0}}div.slide{{width:{w}px;max-width:none}}div.slide img{{display:block;width:100%;height:auto}}"
         "</style></head><body>{pages}</body></html>")


def _pages_html(key, d, n):
    """The viewer page for page-001.png… in d: one div.slide per page (the panel's ‹ n / N › walks these)."""
    names = sorted(f for f in os.listdir(d) if re.fullmatch(r"page-\d{3}\.png", f))[:n]
    if not names:
        return None
    return SHEET.format(key=key, w=960, pages="".join(f'<div class="slide"><img src="{x}" alt="Page {i + 1}"></div>'
                                                        for i, x in enumerate(names)))


def att_full(p):
    """Every slide/page of a PDF, Office or iWork file, ready for the side panel (cached).
    PDF: rendered page by page (macOS), else shown in the browser's own PDF viewer. Office/iWork: LibreOffice makes a
    PDF first (it uses the fonts embedded in the file), else Quick Look's HTML preview (macOS).
    Returns the cache key; the page is PREV_DIR/<key>/full/index.html."""
    ext = os.path.splitext(p)[1].lower().lstrip(".")
    if ext != "pdf" and ext not in QL_TYPES:
        return None
    if sys.platform != "darwin" and ext != "pdf" and not SOFFICE:
        return None
    key = hashlib.sha1(f"{p}|{os.stat(p).st_mtime_ns}|full3".encode()).hexdigest()  # bump the tag to rebuild old previews
    out = os.path.join(PREV_DIR, key, "full")
    page = os.path.join(out, "index.html")
    with QL_LOCK:  # one conversion at a time, even when the panel asks twice
        if os.path.isfile(page):
            return key
        os.makedirs(out, exist_ok=True)
        try:
            h = (_render_pages(p, ext, key, out) or (_quicklook(p, key, out) if ext != "pdf" else None)
                 if sys.platform == "darwin" else _pdf_embed(p, ext, key, out))
        except (OSError, subprocess.TimeoutExpired):
            h = None
        if not h:
            return None
        with open(page + ".tmp", "w", encoding="utf-8") as f:
            f.write(h)
        os.replace(page + ".tmp", page)
    return key


def _render_pages(p, ext, key, out):
    tool = pdf2png()
    if not tool or (ext != "pdf" and not SOFFICE):
        return None
    pdf = p if ext == "pdf" else _to_pdf(p, out)
    if not pdf:
        return None
    subprocess.run([tool, "--pages", "2", out, pdf], capture_output=True, timeout=240)
    return _pages_html(key, out, MAX_PAGES)


def _to_pdf(p, out):
    """LibreOffice → PDF in out (None without LibreOffice or when it fails)."""
    if not SOFFICE:
        return None
    prof = "file:" + ("///" + os.path.join(PREV_DIR, "lo-profile").replace("\\", "/").lstrip("/") if os.name == "nt"
                      else "//" + quote(os.path.join(PREV_DIR, "lo-profile")))
    subprocess.run([SOFFICE, "--headless", "--norestore", "--nologo", f"-env:UserInstallation={prof}",
                    "--convert-to", "pdf", "--outdir", out, p], capture_output=True, timeout=240, cwd=out)
    pdf = os.path.join(out, os.path.splitext(os.path.basename(p))[0] + ".pdf")
    return pdf if os.path.isfile(pdf) else None


def _pdf_embed(p, ext, key, out):
    """Linux/Windows: the browser's PDF viewer shows every page (Office files go through LibreOffice first)."""
    import shutil
    pdf = p if ext == "pdf" else _to_pdf(p, out)
    if not pdf:
        return None
    name = "document.pdf"
    if not os.path.exists(os.path.join(out, name)):
        shutil.copyfile(pdf, os.path.join(out, name))   # a new file in the cache; the original is never touched
    return PDF_PAGE.format(key=key, name=name)


def _quicklook(p, key, out):
    """Fallback without LibreOffice: Quick Look's own HTML (less faithful: no embedded fonts, boxes can overlap)."""
    subprocess.run(["/usr/bin/qlmanage", "-p", "-o", out, p], capture_output=True, timeout=180)
    d = (glob.glob(os.path.join(out, "*.qlpreview")) or [""])[0]
    src = os.path.join(d, "Preview.html")
    if not d or not os.path.isfile(src):
        return None
    pdfs = sorted(glob.glob(os.path.join(d, "Attachment*.pdf")))
    tool = pdf2png()  # browsers can't draw a PDF in <img>: render each vector picture to a transparent PNG
    for i in range(0, len(pdfs), 60):
        subprocess.run([tool, "3", d, *pdfs[i:i + 60]] if tool else
                       ["/usr/bin/sips", "-s", "format", "png", *pdfs[i:i + 60], "--out", d], capture_output=True, timeout=180)
    if not tool:  # sips names them AttachmentN.png
        for f in pdfs:
            if os.path.isfile(f[:-4] + ".png"):
                os.replace(f[:-4] + ".png", f + ".png")
    with open(src, encoding="utf-8", errors="replace") as f:
        h = f.read()
    h = re.sub(r'src="(Attachment\d+\.pdf)"', lambda m: f'src="{m.group(1)}.png"'
               if os.path.isfile(os.path.join(d, m.group(1) + ".png")) else m.group(0), h)
    return re.sub(r"<head>", f'<head><base href="/attfull/{key}/ql/">', h, count=1)


def att_full_file(key, name):
    """One image of a cached preview (rendered pages, or a Quick Look picture under ql/), or None."""
    ql = name.startswith("ql/")
    name = name[3:] if ql else name
    if not re.fullmatch(r"[0-9a-f]{40}", key) or not re.fullmatch(r"[\w.-]{1,80}", name) or name.startswith("."):
        return None
    dirs = glob.glob(os.path.join(PREV_DIR, key, "full", "*.qlpreview")) if ql else [os.path.join(PREV_DIR, key, "full")]
    for d in dirs:
        f = os.path.join(d, name)
        if os.path.isfile(f):
            return f
    return None


def with_files(c, pulled):
    """The email context with each attachment marked as pulled (local link, summary) or not."""
    if not c or not pulled:
        return c
    by = {(i.get("thread_url"), str(i.get("filename", "")).lower()): i for i in pulled.get("items", [])}
    threads = []
    for t in c.get("threads", []):
        atts = []
        for a in t.get("attachments") or []:
            a = {"filename": a} if isinstance(a, str) else dict(a)
            s = _att_pub(by.get((t.get("url"), str(a.get("filename", "")).lower())))
            if s:
                a["saved"] = s
            atts.append(a)
        threads.append({**t, "attachments": atts})
    return {**c, "threads": threads}


DEDUPE = True   # dedupe_actions.py turns this off to see the raw lists


def apply_action_dupes(meetings):
    """Hide duplicate action items under the one kept (dedupe_actions.py, newest result per meeting). The kept item
    gets merged=[{key, task, owner}] and merged_keys; a group only applies while all its items still exist."""
    dupes = email_context("action_dupes")
    for m in meetings:
        res = next((dupes[i] for i in [m["id"], *m.get("aliases", [])] if i in dupes), None)
        if not res or not res.get("groups"):
            continue
        by = {a["key"]: a for a in m["actions"]}
        hide = set()
        for g in res["groups"]:
            keep, ds = by.get(g.get("keep")), [by[k] for k in g.get("dupes", []) if k in by and k not in hide]
            if not keep or not ds or g.get("keep") in hide:
                continue
            keep["merged"] = keep.get("merged", []) + [{"key": d["key"], "task": d["task"], "owner": d.get("owner", "")} for d in ds]
            keep["merged_keys"] = [x["key"] for x in keep["merged"]]
            keep["merged_why"] = g.get("why", "")
            hide.update(d["key"] for d in ds)
        if hide:
            m["actions"] = [a for a in m["actions"] if a["key"] not in hide]


def _strip_ids(x):
    """Remove internal action ids like (A14) / (A6, A8) from summary text."""
    if isinstance(x, str):
        return re.sub(r"\s*\((?:A\d+(?:,\s*)?)+\)", "", x)
    if isinstance(x, list):
        return [_strip_ids(i) for i in x]
    if isinstance(x, dict):
        return {k: _strip_ids(v) for k, v in x.items()}
    return x


def rollups():
    out = []
    for p in sorted(glob.glob(os.path.join(DATA_DIR, "*.json"))):
        if demo.hidden() and demo.is_demo_file(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    return out


def _local(ts):
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None


def _people(raw):
    out = []
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return out
    if isinstance(data, dict):
        data = data.get("participants") or data.get("attendees") or list(data.values())
    for p in data if isinstance(data, list) else []:
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, dict):
            n = p.get("name") or p.get("display_name") or p.get("displayName") or ""
            if not n and p.get("email"):
                local = p["email"].split("@")[0]
                n = " ".join(w.capitalize() for w in re.split(r"[._-]+", local) if w) or p["email"]
            if n and not p.get("is_resource") and not p.get("resource"):
                out.append(n)
    return out


def _emails(raw):
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return [p["email"] for p in data if isinstance(p, dict) and p.get("email") and not p.get("is_current_user")
            and not str(p.get("email")).endswith("resource.calendar.google.com")]


def calendar_events(days_back=60, days_ahead=45):
    """Read-only: events from calendars switched ON in Anarlog, plus Google Calendar (sources/google_calendar.py,
    the newest fetch in Digests/calendar). An event in both is shown once (Anarlog's, which knows its recording)."""
    events, info = _anarlog_events(days_back, days_ahead)
    g = google_calendar_events(days_back, days_ahead)
    if g:
        have = {(_norm_title(e["title"]), e["date"], e["start"]) for e in events}
        events = sorted(events + [e for e in g if (_norm_title(e["title"]), e["date"], e["start"]) not in have],
                        key=lambda e: (e["date"], e["start"] or "00:00"))
        info = {**info, "google": len(g)}
    return events, info


def _norm_title(t):
    return re.sub(r"\W+", " ", str(t or "").lower()).strip()


def google_calendar_events(days_back=60, days_ahead=45):
    """The newest Google Calendar fetch, in the same shape as Anarlog's events (ids start with "g-")."""
    from meetings.core import jobs
    d = jobs.newest_json("calendar", "google") or {}
    lo = dt.date.today() - dt.timedelta(days=days_back)
    hi = dt.date.today() + dt.timedelta(days=days_ahead)
    out = []
    for e in d.get("events") or []:
        if e.get("all_day"):
            try:
                st = dt.datetime.fromisoformat(str(e.get("start"))[:10])
            except ValueError:
                continue
            en = None
        else:
            st, en = _local(str(e.get("start") or "")), _local(str(e.get("end") or ""))
            if not st:
                continue
        if not lo <= st.date() <= hi:
            continue
        att = [a for a in e.get("attendees") or [] if isinstance(a, dict)]
        out.append({"id": "g-" + re.sub(r"[^A-Za-z0-9_-]+", "_", str(e.get("id")))[:120], "title": e.get("title") or "(No title)",
                    "date": f"{st:%Y-%m-%d}", "start": "" if e.get("all_day") else f"{st:%H:%M}",
                    "end": "" if (e.get("all_day") or not en) else f"{en:%H:%M}",
                    "duration": int((en - st).total_seconds() // 60) if en and not e.get("all_day") else 0,
                    "all_day": bool(e.get("all_day")), "location": e.get("location") or "", "link": e.get("link") or "",
                    "description": (e.get("description") or "")[:4000], "calendar": "Google Calendar", "color": "",
                    "people": [a.get("name") or a.get("email", "").split("@")[0] for a in att if not a.get("self")][:40],
                    "emails": [a["email"] for a in att if a.get("email") and not a.get("self")][:60],
                    "session_id": ""})
    return out


def _anarlog_events(days_back=60, days_ahead=45):
    """Read-only: events from calendars switched ON in Anarlog."""
    if not os.path.exists(ANARLOG_DB):
        return [], {"connected": 0, "enabled": 0}
    try:
        con = sqlite3.connect(f"file:{ANARLOG_DB}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        cals = [c for c in con.execute("SELECT id, name, enabled, color FROM calendars WHERE deleted_at IS NULL").fetchall()
                if c["name"] not in IGNORED_CALENDARS]
        ignored = ",".join("?" * len(IGNORED_CALENDARS)) or "''"
        info = {"connected": len(cals), "enabled": sum(1 for c in cals if c["enabled"]),
                "calendars": [{"name": c["name"], "enabled": bool(c["enabled"])} for c in cals]}
        now = dt.datetime.now(dt.timezone.utc)
        lo = (now - dt.timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%S")
        hi = (now + dt.timedelta(days=days_ahead)).strftime("%Y-%m-%dT%H:%M:%S")
        rows = con.execute(
            """SELECT e.*, c.name AS cal_name, c.color AS cal_color,
                      (SELECT s.id FROM sessions s WHERE s.event_id = e.id AND s.deleted_at IS NULL LIMIT 1) AS session_id
               FROM events e JOIN calendars c ON c.id = e.calendar_id
               WHERE c.enabled = 1 AND c.deleted_at IS NULL AND e.deleted_at IS NULL
                 AND c.name NOT IN (""" + ignored + """)
                 AND e.started_at >= ? AND e.started_at <= ?
               ORDER BY e.started_at""", (*sorted(IGNORED_CALENDARS), lo, hi)).fetchall()
        con.close()
    except sqlite3.Error as ex:
        return [], {"connected": 0, "enabled": 0, "error": str(ex)}
    out = []
    for r in rows:
        st, en = _local(r["started_at"]), _local(r["ended_at"])
        if not st:
            continue
        out.append({"id": r["id"], "title": r["title"] or "(No title)", "date": f"{st:%Y-%m-%d}",
                    "start": "" if r["is_all_day"] else f"{st:%H:%M}",
                    "end": "" if (r["is_all_day"] or not en) else f"{en:%H:%M}",
                    "duration": int((en - st).total_seconds() // 60) if en and not r["is_all_day"] else 0,
                    "all_day": bool(r["is_all_day"]), "location": r["location"], "link": r["meeting_link"],
                    "description": (r["description"] or "")[:4000], "calendar": r["cal_name"],
                    "color": r["cal_color"], "people": _people(r["participants_json"]),
                    "emails": _emails(r["participants_json"]),
                    "session_id": r["session_id"] or ""})
    return out, info


def version():
    h = hashlib.sha1()
    try:  # calendar changes in Anarlog also refresh the open tab
        con = sqlite3.connect(f"file:{ANARLOG_DB}?mode=ro", uri=True, timeout=2)
        h.update(str(con.execute("SELECT MAX(updated_at), COUNT(*) FROM events").fetchone()).encode())
        h.update(str(con.execute("SELECT GROUP_CONCAT(enabled) FROM calendars").fetchone()).encode())
        con.close()
    except sqlite3.Error:
        pass
    try:
        h.update(str(os.path.getmtime(__import__("meetings.core.paths", fromlist=["_"]).CONFIG)).encode())
    except OSError:
        pass
    for sub in ("Inbox", "Reviewed", "Digests/calendar", "Digests/data", "Digests/email", "Digests/state", "Digests/actions", "Digests/projects",
                "Digests/portfolio", "Digests/project_context", "Digests/transcripts", "Digests/research", "Digests/prep", "Digests/jira",
                "Digests/attachments", "Digests/action_dupes", "Digests/decisions", "Digests/chat_spaces", "Digests/merged"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, sub)):
            for f in sorted(files):
                if f.endswith((".md", ".json", ".jsonl")):
                    p = os.path.join(dirpath, f)
                    try:
                        h.update(f"{p}{os.path.getmtime(p)}".encode())
                    except OSError:
                        pass
    return h.hexdigest()[:16]


def hhmm(s):
    s = str(s or "")
    return s[11:16] if len(s) >= 16 else ""


def clean_people(people):
    """Emails become names (marco.rossi@x -> Marco Rossi); duplicates (case/spacing) are dropped."""
    out, seen = [], set()
    for p in people or []:
        p = str(p).strip()
        if "@" in p:
            p = " ".join(w.capitalize() for w in re.split(r"[._-]+", p.split("@")[0]) if w)
        k = re.sub(r"\s+", " ", p.lower())
        if p and k not in seen:
            seen.add(k)
            out.append(p)
    return out


def merge_recordings(meetings):
    """Recordings of the same meeting (same day, same title, e.g. Anarlog + Google Meet, or a restarted Meet)
    become one meeting. The richest recording is the primary; the others stay available as `sources`."""
    groups = {}
    for m in meetings:
        groups.setdefault((m["date"], _norm_title(m["title"])), []).append(m)
    out = []
    for g in groups.values():
        def label(x):
            return ("Google Meet" if x["id"].startswith("gemini-") else "Drop folder" if x["id"].startswith("drop-")
                    else "Demo" if x["id"].startswith("demo-") else "Anarlog") + (f" {x['start']}" if x["start"] else "")
        srcs = [{"id": x["id"], "label": label(x), "start": x["start"], "end": x["end"],
                 "summary_html": x["summary_html"], "fallback": x["fallback"], "file": x["file"],
                 "source": x["source"], "has_transcript": x["has_transcript"], "has_notes": x.get("has_notes", False),
                 "duration": x.get("duration"), "actions": len(x["actions"])} for x in g]
        if len(g) == 1:
            out.append({**g[0], "sources": srcs, "aliases": []})
            continue
        primary = max(g, key=lambda x: (len(x["actions"]), len(x["summary_html"]), x["id"]))
        seen, actions = set(), []
        for x in [primary] + [y for y in g if y is not primary]:
            for a in x["actions"]:
                k = _norm_title(a["task"])
                if k not in seen:
                    seen.add(k)
                    actions.append(a)
        people = clean_people([p for x in g for p in x["people"]])
        starts = [x["start"] for x in g if x["start"]]
        ends = [x["end"] for x in g if x["end"]]
        start, end = (min(starts) if starts else ""), (max(ends) if ends else "")
        dur = 0
        if start and end:
            dur = max(0, (int(end[:2]) * 60 + int(end[3:])) - (int(start[:2]) * 60 + int(start[3:])))
        srcs.sort(key=lambda s: (s["id"] != primary["id"], s["start"]))
        out.append({**primary, "start": start, "end": end, "duration": dur or primary["duration"],
                    "people": people, "actions": actions, "sources": srcs,
                    "aliases": [x["id"] for x in g if x is not primary],
                    "has_transcript": any(x["has_transcript"] for x in g),
                    "context": primary["context"] or next((x["context"] for x in g if x["context"]), None)})
    return sorted(out, key=lambda m: (m["date"], m["start"]))


def _with_owners(acts):
    owners = owner_state()
    for a in acts:
        if a["key"] in owners:
            a["owner"] = owners[a["key"]]
    return acts


def _build_data():
    notes = all_notes()
    rolls = rollups()
    days, fallback = {}, {}
    for r in rolls:  # oldest -> newest, so newer wins
        if r.get("date") and r.get("daily"):
            days[r["date"]] = {**r["daily"], "generated_at": r.get("generated_at")}
        for u in r.get("unsummarised", []):
            fallback[u.get("id")] = u
    latest = rolls[-1] if rolls else {}
    if latest.get("weekly"):
        latest = {**latest, "weekly": _strip_ids(latest["weekly"])}
    days = {k: _strip_ids(v) for k, v in days.items()}
    ctx, web, briefs_, jx = email_context(), email_context("research"), email_context("prep"), email_context("jira")
    pulled = email_context("attachments")
    meetings = []
    for m in sorted(notes.values(), key=lambda m: (str(m["date"]), hhmm(m["meta"].get("start")))):
        meta = m["meta"]
        people = meta.get("participants") or []
        if not people and m["transcript"]:  # ad-hoc calls often have no attendee list: use the transcript's speakers
            people = list(dict.fromkeys(re.findall(r"^\*\*([^*\n:]{2,60}):\*\*", m["transcript"], re.M)))[:15]
        meetings.append({
            "id": m["id"], "title": meta.get("title") or "Untitled meeting", "date": str(m["date"]),
            "start": hhmm(meta.get("start")), "end": hhmm(meta.get("end")),
            "duration": int(meta.get("duration_min") or 0),
            "people": clean_people(people if isinstance(people, list) else [people]),
            "reviewed": m["reviewed"], "file": os.path.relpath(m["path"], ROOT),
            "summary_html": digest.md_to_html(m["summary"]) if m["summary"] else "",
            "fallback": fallback.get(m["id"]),
            "actions": [{**a, "key": f"{m['id']}::{a['task']}"} for a in m["actions"]],
            "has_notes": bool(m["notes"]), "has_transcript": bool(m["transcript"]),
            "context": with_files(ctx.get(m["id"]), pulled.get(m["id"])), "source": meta.get("source") or "",
        })
    meetings = merge_recordings(meetings)
    extra = extracted_actions()
    from meetings.ai import merge_notes
    merged = email_context("merged")  # merge_notes.py: one summary from all the recordings of a meeting
    for m in meetings:
        have = {_norm_title(a["task"]) for a in m["actions"]}
        for mid in [m["id"], *m.get("aliases", [])]:
            for a in extra.get(mid, []):
                if _norm_title(a["task"]) not in have:
                    have.add(_norm_title(a["task"]))
                    m["actions"].append({**a, "key": f"{mid}::{a['task']}", "ai": True})
        m["jobs"] = {k: JOBS.get(f"{k}:{m['id']}", "") for k in ("actions", "dedupe", "enrich", "attachments", "research", "jira", "meeting", "combine")}
        m["jira"] = next((jx[i] for i in [m["id"], *m.get("aliases", [])] if i in jx), None)
        m["research"] = next((web[i] for i in [m["id"], *m.get("aliases", [])] if i in web), None)
        m["tldr"] = next((TLDR[i] for i in [m["id"], *m.get("aliases", [])] if i in TLDR), None)
        if len(m["sources"]) > 1 and merge_notes.needs_merge(m):
            fp = merge_notes.fingerprint(m)
            mg = next((merged[i] for i in [m["id"], *m["aliases"]]
                       if i in merged and merged[i].get("fingerprint") == fp), None)
            m["merged"] = {"fresh": bool(mg)}
            if mg:
                m["merged"].update({k: mg.get(k) for k in ("only_in", "conflicts", "open_questions", "sources", "provider", "generated_at")})
                m["tldr"] = {"headline": mg.get("headline", ""), "points": mg.get("points", []), "decisions": mg.get("decisions", []),
                             "provider": mg.get("provider"), "generated_at": mg.get("generated_at"), "merged": True,
                             "sources": mg.get("sources", [])}
    if DEDUPE:
        apply_action_dupes(meetings)
    owners = owner_state()
    for m in meetings:  # owners you set win over the AI's (the AI's stays in owner_ai)
        for a in m["actions"]:
            k = a.get("key") or f"{m['id']}::{a['task']}"
            if k in owners:
                a["owner_ai"], a["owner"] = a.get("owner", ""), owners[k]
    events, cal_info = calendar_events()
    # ad hoc: a meeting you joined from a link or call, with no calendar event (still everywhere, just flagged)
    _n = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    sess, cal = {e.get("session_id") for e in events if e.get("session_id")}, {(e["date"], _n(e["title"])) for e in events}
    for m in meetings:
        m["adhoc"] = not (({m["id"], *m.get("aliases", [])} & sess) or (m["date"], _n(m["title"])) in cal
                          or str(m["id"]).startswith("demo-"))   # demo meetings have no calendar to match
    for e in events:
        e["context"] = ctx.get(f"event:{e['id']}")
        e["prep"] = PREP.get(e["id"], "")
        e["brief"] = briefs_.get(f"event:{e['id']}")
        e["research"] = web.get(f"event:{e['id']}")
        e["jira"] = jx.get(f"event:{e['id']}")
        e["recording"] = bool(e.get("session_id"))
    try:
        g = meeting_links.graph(meetings, events)
    except Exception as ex:  # a damaged log never breaks the page
        print(f"meeting links: {ex}", file=sys.stderr)
        g = {}
    for m in meetings:
        m["links"] = g.get(f"note:{m['id']}", [])
    for e in events:
        e["links"] = g.get(f"event:{e['id']}", [])
    for item in [*meetings, *events]:
        item["series_title"] = (meeting_projects.series_title(item["title"])
                                if meeting_projects.series_key(item["title"]) else "")
    decs = _newest_json("decisions")
    ticks, done_at = action_history()
    return {"version": version(), "today": str(dt.date.today()), "me": __import__("meetings.core.config", fromlist=["_"]).ME,
            "anarlog": sys.platform == "darwin" and os.path.exists(ANARLOG_DB),   # Record & join
            "people": _people_registry(meetings, events, decs, latest),
            "meetings": meetings, "days": days,
            "events": events, "calendar_info": cal_info,
            "action_groups": latest.get("action_groups", []), "action_state": ticks, "action_done_at": done_at,
            "refresh": REFRESH, "annotations": __import__("meetings.store.annotations", fromlist=["_"]).load(),
            "stack_links": _newest_json_glob("research", "_stack_links__*.json"),
            "attention": __import__("meetings.core.failures", fromlist=["_"]).attention(),
            "jobs_all": {"actions_all": actions_all_state() or ("queued" if JOBS.get("actions_all:all") == "queued" else ""),
                         "projects": JOBS.get("projects:all", ""), "decisions": JOBS.get("decisions:all", "")},
            "custom_actions": _with_owners(custom_actions()),
            "pins": pin_state(), "max_pins": MAX_PINS, "decision_state": decision_state(), "decisions": decs,
            "mcp": {"url": f"http://meeting.localhost:{PORT}/mcp", "script": os.path.join(HERE, "src", "meetings"), "args": ["mcp_server.py"],
                    "python": sys.executable, "repo": os.path.realpath(HERE), "app_dir": HERE, "config": paths.CONFIG},
            "net": {"online": NET["online"], "changed": NET["changed"], "catchup": NET["catchup"],
                    "queued": [{"label": q["label"], "what": q["what"], "ts": q["ts"]} for q in QUEUE]},
            "projects": {**projects(meetings, events), "job": JOBS.get("projects:all", "")},
            "weekly": {**latest.get("weekly", {}), "date": latest.get("date"),
                       "window_start": latest.get("window_start"),
                       "generated_at": latest.get("generated_at"),
                       "provider": latest.get("provider") or "claude"} if latest else None}


def _people_registry(meetings, events, decs, latest):
    """One canonical name per person (people.py): attendees, action owners, decision stakeholders, dependency owners."""
    from meetings.core import people
    w = []
    for m in meetings:
        w += [(p, 1) for p in m.get("people", [])]
        w += [(o, 2) for a in m.get("actions", []) for o in people.split_names(a.get("owner"))]
    w += [(p, 1) for e in events for p in e.get("people", [])]
    w += [(o, 2) for a in custom_actions() for o in people.split_names(a.get("owner"))]
    for d in (decs or {}).get("decisions", []):
        w.append((d.get("stakeholder"), 1))
    for d in (decs or {}).get("dependencies", []):
        w.append((d.get("owner"), 1))   # waiting_on is often a team or vendor: matched on the page, not added
    return people.registry(w, __import__("meetings.core.config", fromlist=["_"]).CFG.get("people_aliases") or {})


# ---------- cached, compressed /api/data ----------
# Built once per change (files on disk + in-memory job state), not once per request. The list the page loads is
# "light": the long note-taker summaries and calendar descriptions come from /api/detail when a meeting is opened.
DATA = {"key": None, "full": None, "light": None, "gz": None, "etag": None}
DATA_LOCK = threading.Lock()


def data_key():
    """Changes whenever anything shown on the page changes."""
    live = json.dumps([sorted(JOBS.items()), sorted(PREP.items()), REFRESH.get("running"), str(dt.date.today()),
                       NET["online"], len(QUEUE), actions_all_state()])
    return hashlib.sha1(f"{version()}|{live}".encode()).hexdigest()[:16]


def _first_para(h):
    m = re.search(r"<p>(.*?)</p>", h or "", re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""


KWSKIP = {"flow", "data privacy", "privacy", "expo", "kube", "cloud", "api", "payments", "pay", "engage", "discovery",
          "platform", "console"}  # same list as the page's KWSKIP


def _stack_hits(text, techs):
    """How often each tech_stack product is named in a meeting's summary (the page ranks Quick links with it)."""
    t = " " + html.unescape(re.sub(r"<[^>]+>", " ", text or "")).lower() + " "
    out = {}

    def cnt(k):
        return len(re.findall(rf"(?:^|[^a-z0-9]){re.escape(k)}(?=$|[^a-z0-9])", t))

    def own(x, k):  # "react native" is not also a mention of React (same rule as the page)
        longer = [ll for y in techs if y is not x for ll in y.get("keywords", []) if ll != k and len(ll) > len(k) and f" {k} " in f" {ll} "]
        return max(0, cnt(k) - sum(cnt(ll) for ll in longer))
    for x in techs:
        n = sum(own(x, k) for k in x.get("keywords", []) if k not in KWSKIP)
        if n:
            out[x["name"]] = n
    return out


def _fp(*parts):
    return hashlib.sha1("\x00".join(p or "" for p in parts).encode()).hexdigest()[:10]


def _stub_research(r):
    if not r:
        return None
    return {"stub": True, "topics": r.get("topics", []), "generated_at": r.get("generated_at"),
            "n_links": len(r.get("links") or []), "n_subjects": len(r.get("subjects") or [])}


def _stub_jira(j):
    if not j:
        return None
    return {"stub": True, "terms": j.get("terms", []), "generated_at": j.get("generated_at"),
            "n_issues": len(j.get("issues") or []), "n_pages": len(j.get("pages") or [])}


def _lighten(full):
    light = {**full, "meetings": [], "events": []}
    techs = (full.get("stack_links") or {}).get("techs") or []
    for m in full["meetings"]:
        x = {k: v for k, v in m.items() if k != "summary_html"}
        x["headline"] = _first_para(m.get("summary_html")) or (m.get("fallback") or {}).get("tldr", "")
        x["has_summary"] = bool(m.get("summary_html"))
        # web research and Jira results load with the meeting's detail; the list keeps a small stub (terms, counts)
        x["research"], x["jira"] = _stub_research(m.get("research")), _stub_jira(m.get("jira"))
        x["has_detail"] = x["has_summary"] or any(s.get("summary_html") for s in m.get("sources") or []) \
            or bool(m.get("research") or m.get("jira"))
        x["stack_hits"] = _stack_hits(m.get("summary_html"), techs)
        x["dv"] = _fp(m.get("summary_html"), *[s.get("summary_html") for s in m.get("sources") or []],
                      json.dumps(m.get("research"), sort_keys=True), json.dumps(m.get("jira"), sort_keys=True))
        if m.get("sources"):
            x["sources"] = [{**{k: v for k, v in s.items() if k != "summary_html"}, "has_summary": bool(s.get("summary_html"))}
                            for s in m["sources"]]
        light["meetings"].append(x)
    for e in full["events"]:
        # description, Email & Drive and web research are only shown on the event's own page
        x = {k: v for k, v in e.items() if k not in ("description", "context", "research")}
        c = e.get("context") or {}
        x["has_desc"] = bool((e.get("description") or "").strip())
        x["ctx_n"], x["asks_n"] = len(c.get("threads") or []) + len(c.get("docs") or []), len(c.get("open_asks") or [])
        x["has_detail"] = bool(x["has_desc"] or e.get("context") or e.get("research"))
        x["dv"] = _fp(e.get("description"), json.dumps(e.get("context"), sort_keys=True), json.dumps(e.get("research"), sort_keys=True))
        light["events"].append(x)
    return light


def calendar_at_start():
    """When the dashboard starts, queue a Google Calendar fetch if the last one is old, so today's meetings show
    without waiting for the 5-minute sync (the job fetches today first, then the fortnight)."""
    try:
        from meetings.core import taskq
        from meetings.sources import google_calendar
        how = google_calendar.route()
        if how and not google_calendar.fresh(how):
            taskq.enqueue([["google_calendar.py"]], priority=taskq.P1, reason="dashboard started",
                          label="Google Calendar")
    except Exception as ex:  # noqa: BLE001 - never stop the dashboard over this
        print(f"calendar at start: {ex}", flush=True)


def cached_data():
    key = data_key()
    with DATA_LOCK:
        if DATA["key"] != key:
            full = _build_data()
            full["version"] = key  # the page compares this with /api/version
            light = _lighten(full)
            body = json.dumps(light, ensure_ascii=False).encode("utf-8")
            m_idx = {}
            for x in full["meetings"]:
                m_idx[x["id"]] = x
                for a in x.get("aliases") or []:
                    m_idx[a] = x
            e_idx = {x["id"]: x for x in full["events"]}
            DATA.update(key=key, full=full, light=body, gz=gzip.compress(body, 4), etag=f'"{key}"',
                        m_idx=m_idx, e_idx=e_idx)
        return dict(DATA)


def api_data():
    """Everything (full fields), cached until something changes. Shared: callers must not modify it."""
    return cached_data()["full"]


def detail(item_id):
    """The heavy fields of one meeting (summary, each recording's summary) or calendar event (description)."""
    cd = cached_data()
    m = (cd.get("m_idx") or {}).get(item_id)
    if m:
        return {"id": m["id"], "summary_html": m.get("summary_html", ""),
                "sources": {s["id"]: s.get("summary_html", "") for s in m.get("sources") or []},
                "research": m.get("research"), "jira": m.get("jira")}
    e = (cd.get("e_idx") or {}).get(item_id)
    if e:
        return {"id": e["id"], "description": e.get("description", ""), "context": e.get("context"), "research": e.get("research")}
    return None


NOTE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
body{{margin:0;background:#f6f7fb;color:#1f2330;font:15px/1.65 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
main{{max-width:760px;margin:0 auto;padding:40px 20px 80px}} a{{color:#5b5bd6}}
.card{{background:#fff;border:1px solid #e8eaf2;border-radius:18px;padding:28px 32px;box-shadow:0 1px 2px rgba(30,35,60,.04),0 8px 24px rgba(30,35,60,.05)}}
h1{{font-size:26px;letter-spacing:-.02em;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 8px;padding-top:20px;border-top:1px solid #eef0f6}}
h4{{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:#8a90a6;margin:18px 0 4px}}
.meta{{color:#6b7189;margin-bottom:8px}} .transcript p{{margin:8px 0;font-size:14px}}
</style></head><body><main><p><a href="/">← Back to dashboard</a></p><div class="card">
<h1>{title}</h1><div class="meta">{when}</div>{body}</div></main></body></html>"""


def note_page(mid):
    m = all_notes().get(mid)
    if not m:
        return None
    meta = m["meta"]
    parts = []
    if m["actions"]:
        parts.append("<h2>Action items</h2><ul>" + "".join(
            f"<li>{'☑' if a['done'] else '☐'} {html.escape(a['task'])}" +
            (f" <em>(due {html.escape(a['due'])})</em>" if a['due'] else "") + "</li>" for a in m["actions"]) + "</ul>")
    if m["summary"]:
        parts.append("<h2>Summary</h2>" + digest.md_to_html(m["summary"]))
    if m["notes"]:
        parts.append("<h2>My notes</h2>" + digest.md_to_html(m["notes"]))
    if m["transcript"]:
        parts.append('<h2>Transcript</h2><div class="transcript">' + digest.md_to_html(m["transcript"]) + "</div>")
    people = meta.get("participants") or []
    when = f"{m['date']:%A %d %B %Y}" + (f" · {hhmm(meta.get('start'))}–{hhmm(meta.get('end'))}" if hhmm(meta.get("start")) else "")
    if people:
        when += " · " + html.escape(", ".join(people if isinstance(people, list) else [people]))
    return NOTE_PAGE.format(title=html.escape(meta.get("title") or "Meeting"), when=when, body="".join(parts))


def note_detail(mid):
    """My notes + transcript of a meeting (and its other recordings) as HTML, for the dashboard's transcript panel."""
    notes = all_notes()
    m = next((x for x in api_data()["meetings"] if x["id"] == mid or mid in x.get("aliases", [])), None)
    if not m:
        return {"parts": []}
    parts = []
    for i in [m["id"], *m.get("aliases", [])]:
        n = notes.get(i)
        if not n:
            continue
        label = next((s["label"] for s in m.get("sources", []) if s["id"] == i), "")
        if n["notes"]:
            parts.append({"id": i, "label": label, "kind": "notes", "html": digest.md_to_html(n["notes"])})
        if n["transcript"]:
            parts.append({"id": i, "label": label, "kind": "transcript", "html": digest.md_to_html(n["transcript"])})
    return {"parts": parts}


BACKUP = {"running": False, "last": None}


def run_reset(confirm):
    """Delete all meeting data (meetings.store.reset: backs up first). Refused while jobs, a refresh or a backup run."""
    from meetings.store import reset
    if confirm != reset.WORD:
        return {"ok": False, "error": f"Type {reset.WORD} to confirm."}
    if RESET["busy"]:
        return {"ok": False, "error": "A reset is already running."}
    RESET["busy"] = True
    try:
        if RUNNING or REFRESH.get("running") or BACKUP.get("running"):
            return {"ok": False, "error": "Jobs are running. Wait until they finish (or pause the queue), then try again."}
        r = reset.reset(confirm)
        if r.get("removed"):
            JOBS.clear()
        return r
    finally:
        RESET["busy"] = False
        QWAKE.set()


def run_backup(force=False):
    """One backup to the backup folder (skipped when nothing changed). Local first: works offline."""
    if BACKUP["running"]:
        return {"ok": False, "error": "a backup is already running"}
    BACKUP["running"] = True
    try:
        from meetings.store import backup
        BACKUP["last"] = backup.backup(force=force)
    except Exception as ex:
        BACKUP["last"] = {"ok": False, "error": str(ex)}
    finally:
        BACKUP["running"] = False
    return BACKUP["last"]


def usage_loop():
    import time
    while True:
        try:
            usage.rollup(days=3)
        except Exception:
            pass
        time.sleep(3600)


def backup_loop():
    import time
    hours = float(os.environ.get("MEETINGS_BACKUP_HOURS", "3"))
    if hours <= 0:
        return
    time.sleep(120)
    while True:
        r = run_backup()
        if r and not r.get("skipped"):
            print(f"{dt.datetime.now():%F %T} backup: {r.get('file') or r.get('error')}", flush=True)
        time.sleep(hours * 3600)


class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype, etag=None, gz=None):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "") and (
            gz is not None or (len(b) > 2048 and ctype.startswith(("text/", "application/json", "application/manifest"))))
        if use_gz:
            b = gz if gz is not None else gzip.compress(b, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if etag:  # the browser may keep it but must ask first (a 304 costs a few bytes)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
        else:
            self.send_header("Cache-Control", "no-store")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urlparse(self.path).path
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if not host_ok(host):  # blocks DNS-rebinding from other websites
            return self.send(403, "Forbidden host", "text/plain")
        try:
            if path == "/" and not (lambda c: c.get("setup_done") or c.get("me"))(__import__("meetings.core.config", fromlist=["_"]).load()):
                self.send_response(302)   # first run: the setup page (re-read each time, so finishing it takes effect at once)
                self.send_header("Location", "/setup")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/":
                p = os.path.join(HERE, "src", "meetings", "ui", "app.html")
                st = os.stat(p)
                with open(p, "rb") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8", etag=f'"{st.st_mtime_ns:x}-{st.st_size:x}"')
            elif path in ("/setup", "/setup/"):  # first-run setup, and later a settings wizard
                with open(os.path.join(HERE, "src", "meetings", "ui", "setup.html"), encoding="utf-8") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8")
            elif path.startswith("/api/setup/"):
                from meetings.web import setup_api
                code, obj = setup_api.get(path, parse_qs(urlparse(self.path).query))
                self.send(code, json.dumps(obj, ensure_ascii=False), "application/json")
            elif path in ("/favicon.svg", "/favicon.ico", "/logo.svg"):
                with open(os.path.join(HERE, "src", "meetings", "ui", "brand", "logo.svg"), encoding="utf-8") as f:
                    self.send(200, f.read(), "image/svg+xml")
            elif path in ("/install", "/install/"):  # install the dashboard as a desktop app
                with open(os.path.join(HERE, "src", "meetings", "ui", "install.html"), encoding="utf-8") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/manifest.webmanifest":  # installable as a desktop app (Chrome: Install; Safari: Add to Dock)
                self.send(200, json.dumps({
                    "name": "Meetings", "short_name": "Meetings", "id": "/", "start_url": "/", "scope": "/",
                    "display": "standalone", "background_color": "#fbfaf7", "theme_color": "#fbfaf7",
                    "description": "Meeting notes, actions and projects",
                    # lets the /install page see that the app is already installed
                    "related_applications": [{"platform": "webapp", "url": f"http://{self.headers.get('Host', '')}/manifest.webmanifest"}],
                    "icons": [{"src": f"/icons/{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"}
                              for s in (128, 192, 256, 512, 1024)]}), "application/manifest+json")
            elif re.fullmatch(r"/icons/(128|192|256|512|1024)\.png", path):
                # brand/icons/*.png are tracked in git (Chrome needs 192 and 512 to offer Install); 1024 is the master
                s = int(path.split("/")[-1][:-4])
                f = os.path.join(HERE, "src", "meetings", "ui", "brand", "icon-1024.png" if s == 1024 else f"icons/{s}.png")
                with open(f, "rb") as fh:
                    self.send(200, fh.read(), "image/png")
            elif path == "/api/data":
                d = cached_data()
                self.send(200, d["light"], "application/json", etag=d["etag"], gz=d["gz"])
            elif path == "/api/detail":
                q = parse_qs(urlparse(self.path).query)
                r = detail((q.get("id") or [""])[0])
                self.send(200 if r else 404, json.dumps(r or {"error": "not found"}, ensure_ascii=False), "application/json")
            elif path == "/mcp":
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/api/link-suggestions":
                q = parse_qs(urlparse(self.path).query)
                try:
                    r = link_suggestions((q.get("kind") or [""])[0], (q.get("id") or [""])[0])
                except ValueError as ex:
                    return self.send(404, str(ex), "text/plain")
                self.send(200, json.dumps(r, ensure_ascii=False), "application/json")
            elif path == "/api/version":
                self.send(200, json.dumps({"version": data_key(), "app": paths.app_version(), "refresh": REFRESH,
                                           "online": NET["online"], "queued": len(QUEUE)}), "application/json")
            elif path == "/api/update":  # is a newer release out? (GitHub, at most every 6 hours; the page's update card)
                from meetings.system import updates
                force = "force" in parse_qs(urlparse(self.path).query)
                self.send(200, json.dumps(updates.status(force=force)), "application/json")
            elif path == "/sw.js":  # service worker: offline page shell + cached meeting details
                p = os.path.join(HERE, "src", "meetings", "ui", "sw.js")
                st = os.stat(p)
                with open(p, "rb") as f:
                    self.send(200, f.read(), "text/javascript; charset=utf-8", etag=f'"{st.st_mtime_ns:x}"')
            elif path.startswith("/attprev/"):  # first page of a pulled Office file as an image (Quick Look)
                p = att_path(path[9:])
                png = att_preview(p) if p else None
                if not png:
                    return self.send(404, "no preview", "text/plain")
                with open(png, "rb") as f:
                    self.send(200, f.read(), "image/png", etag=f'"{os.stat(p).st_mtime_ns:x}"')
            elif path.startswith("/attview/"):  # every slide/page of a pulled Office file (Quick Look HTML, no scripts)
                p = att_path(path[9:])
                key = att_full(p) if p else None
                if not key:
                    return self.send(404, "no preview", "text/plain")
                with open(os.path.join(PREV_DIR, key, "full", "index.html"), "rb") as f:
                    b = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; font-src 'self' data:; object-src 'self'")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")  # tiny; its images are cached by content hash instead
                self.end_headers()
                self.wfile.write(b)
            elif path.startswith("/attfull/"):  # the images inside that preview
                key, _, name = path[9:].partition("/")
                f = att_full_file(key, name)
                if not f:
                    return self.send(404, "not found", "text/plain")
                import mimetypes
                ctype = mimetypes.guess_type(f)[0] or "application/octet-stream"
                if not (ctype.startswith(("image/", "font/")) or ctype == "application/pdf") or ctype == "image/svg+xml":
                    return self.send(404, "not found", "text/plain")
                with open(f, "rb") as fh:
                    self.send(200, fh.read(), ctype, etag=f'"{os.stat(f).st_mtime_ns:x}"')
            elif path.startswith("/att/"):  # a pulled email attachment (<notes folder>/Attachments)
                p = att_path(path[5:])
                if not p:
                    return self.send(404, "not found", "text/plain")
                import mimetypes
                ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
                risky = re.match(r"(text/html|application/xhtml|image/svg|text/xml|application/xml|.*javascript)", ctype)  # never run a file's scripts on this site
                with open(p, "rb") as f:
                    b = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8" if risky else ctype)
                self.send_header("Content-Length", str(len(b)))
                if risky:
                    self.send_header("Content-Security-Policy", "sandbox")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Disposition", f"{'attachment' if risky else 'inline'}; filename*=UTF-8''{quote(os.path.basename(p))}")
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                self.wfile.write(b)
            elif re.fullmatch(r"/fonts/[a-z0-9-]+\.(woff2|css)", path):
                p = os.path.join(HERE, "src", "meetings", "ui", "fonts", path.rsplit("/", 1)[1])
                st = os.stat(p)
                with open(p, "rb") as f:
                    self.send(200, f.read(), "font/woff2" if path.endswith(".woff2") else "text/css; charset=utf-8",
                              etag=f'"{st.st_mtime_ns:x}"')
            elif path == "/api/search":
                from meetings.ask import search
                q = parse_qs(urlparse(self.path).query)
                g = lambda k: (q.get(k) or [""])[0]
                ids = None
                if g("project"):
                    p = next((x for x in projects().get("projects", []) if x["name"] == g("project")), None)
                    ids = p["meetings"] if p else []
                res = search.search(g("q")[:300], limit=min(int(g("limit") or 25), 60), meeting_ids=ids,
                                    people=[g("person")] if g("person") else None,
                                    date_from=g("from") or None, date_to=g("to") or None,
                                    kinds=g("kind").split(",") if g("kind") else None)
                self.send(200, json.dumps({"results": res}, ensure_ascii=False), "application/json")
            elif path == "/api/reset":   # what Settings -> Danger zone would delete (sizes, counts); nothing changes
                from meetings.store import reset
                self.send(200, json.dumps(reset.inventory(), ensure_ascii=False), "application/json")
            elif path == "/api/backups":
                from meetings.store import backup
                self.send(200, json.dumps({**backup.status(), "running": BACKUP["running"], "result": BACKUP["last"],
                                           "every_hours": float(os.environ.get("MEETINGS_BACKUP_HOURS", "3"))},
                                          ensure_ascii=False), "application/json")
            elif path == "/api/chat-spaces":  # your Google Chat spaces (gwscli, read-only), to link one to a project
                from meetings.google import chat_spaces
                q = parse_qs(urlparse(self.path).query)
                try:
                    rows = chat_spaces.search((q.get("q") or [""])[0])
                except RuntimeError as ex:
                    return self.send(502, str(ex)[:300], "text/plain")
                proj = next((p for p in projects().get("projects", []) if p["name"] == (q.get("project") or [""])[0]), None)
                sug = {s["space"] for s in chat_spaces.suggest([proj["name"], *proj.get("aliases", [])], rows)} if proj else set()
                self.send(200, json.dumps({"spaces": [{**r, "suggested": r["space"] in sug} for r in rows]}, ensure_ascii=False), "application/json")
            elif path == "/api/usage":
                q = parse_qs(urlparse(self.path).query)
                try:
                    days = max(1, min(90, int(q.get("days", ["30"])[0])))
                except ValueError:
                    days = 30
                self.send(200, json.dumps(usage.report(days)), "application/json")
            elif path == "/api/chats":
                from meetings.ask import chat
                q = parse_qs(urlparse(self.path).query)
                g = lambda k: (q.get(k) or [""])[0]
                scoped = g("meeting_id") or g("project") or g("page") or g("scope") == "all"
                rows = chat.history(200 if scoped else 40, g("meeting_id") or None, g("project") or None, g("page") or None)
                if g("scope") == "all":  # questions asked on the Ask page (no meeting/project)
                    rows = [r for r in rows if not r.get("meeting_id") and not r.get("project")]
                self.send(200, json.dumps({"chats": rows}, ensure_ascii=False), "application/json")
            elif path == "/api/queue":  # what runs, what waits, today's AI budget
                self.send(200, json.dumps(queue_state(), ensure_ascii=False), "application/json")
            elif path == "/api/google-login":  # Settings: progress of "Sign in again"
                from meetings.google import workspace
                self.send(200, json.dumps(workspace.login_state()), "application/json")
            elif path == "/api/google-status":  # Settings: is Gmail/Drive/Calendar/… reachable via gwscli and via the connectors?
                self.send(200, json.dumps(google_status(), ensure_ascii=False), "application/json")
            elif path == "/api/mail-reply":  # state of a reply draft being saved (mail_reply.py)
                from meetings.core import jobs
                rid = (parse_qs(urlparse(self.path).query).get("rid") or [""])[0]
                if not re.fullmatch(r"[0-9A-Za-z_-]{1,80}", rid):
                    return self.send(400, "bad id", "text/plain")
                self.send(200, json.dumps({"rid": rid, "state": JOBS.get(f"reply:{rid}", ""), "draft": jobs.newest_json("mail_drafts", rid)},
                                          ensure_ascii=False), "application/json")
            elif path == "/api/mail":  # one email thread for the side panel (loaded on request by mail_view.py)
                from meetings.google import mail_view
                q = parse_qs(urlparse(self.path).query)
                key = mail_view.key_for({k: (q.get(k) or [""])[0][:500] for k in ("url", "subject", "from", "date")})
                self.send(200, json.dumps({"key": key, "mail": mail_view.newest(key), "state": JOBS.get(f"mail:{key}", "")},
                                          ensure_ascii=False), "application/json")
            elif path == "/api/transcript":
                mid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
                self.send(200, json.dumps(note_detail(mid), ensure_ascii=False), "application/json")
            elif path.startswith("/note/"):
                page = note_page(unquote(path[6:]))
                self.send(200 if page else 404, page or "Not found", "text/html; charset=utf-8")
            else:
                self.send(404, "Not found", "text/plain")
        except Exception as ex:  # keep serving
            self.send(500, f"error: {ex}", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if path == "/mcp" and host_ok(host):
            return self.mcp_post()
        # custom header can't be sent cross-site without a CORS preflight we never answer
        if not host_ok(host) or self.headers.get("X-Meetings") != "1":
            return self.send(403, "Forbidden", "text/plain")
        try:
            if path == "/api/setup/find-notes":
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 <= n <= 4 * 1024 * 1024:
                        return self.send(413, '{"error":"The note selection is too large."}', "application/json")
                    body = json.loads(self.rfile.read(n) or b"{}")
                except (ValueError, RecursionError):
                    return self.send(400, '{"error":"Expected a JSON request."}', "application/json")
            else:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 60000:
                    return self.send(413, '{"error":"Request body is too large."}', "application/json")
                body = json.loads(self.rfile.read(n) or b"{}")
            if path == "/api/failure-clear":
                from meetings.core import failures
                job, key = str(body.get("job") or "").strip(), str(body.get("key") or "").strip()
                if body.get("all"):
                    for a in failures.attention(days=30):
                        if not job or a["job"] == job:
                            failures.record(a["job"], a["key"])
                    return self.send(200, '{"ok":true}', "application/json")
                if not job or not key:
                    return self.send(400, '{"error":"job and key required"}', "application/json")
                failures.record(job, key)
                return self.send(200, '{"ok":true}', "application/json")
            if path == "/api/failure-retry":
                from meetings.core import failures, taskq
                job, key = str(body.get("job") or "").strip(), str(body.get("key") or "").strip()
                if not job or not key:
                    return self.send(400, '{"error":"job and key required"}', "application/json")
                failures.record(job, key)
                if job == "calendar":
                    taskq.enqueue([["google_calendar.py", "--force"]], taskq.P0, reason="retry", label="Google Calendar")
                    QWAKE.set()
                elif job == "gemini":
                    step = ["google_meet.py", "--days", "7"] if key == "search" else ["google_meet.py", "--doc", key]
                    taskq.enqueue([step], taskq.P0, reason="retry", label="Google Meet notes")
                    QWAKE.set()
                elif job == "prep":
                    start_prep(key)
                elif job in ("enrich", "jira", "research", "attachments", "actions", "dedupe", "project_context", "decisions"):
                    start_job(job, key)
                else:
                    return self.send(400, '{"error":"cannot retry this job directly"}', "application/json")
                return self.send(200, '{"ok":true}', "application/json")
            if path == "/api/shutdown":   # the installer / `meetings restart`: stop, so the new code can start
                self.send(200, json.dumps({"ok": True}), "application/json")
                threading.Timer(0.3, lambda: os._exit(0)).start()
                return
            if path == "/api/upgrade":   # the page's "Update": `meetings upgrade` to the newest release, detached
                from meetings.system import updates
                r = updates.start()
                return self.send(200 if r.get("ok") else 409, json.dumps(r), "application/json")
            if path.startswith("/api/setup/"):
                from meetings.web import setup_api

                def queue_imports(ids):
                    from meetings.core import taskq
                    taskq.after_meetings(ids, "notes from other recorders", server_running=True)
                    QWAKE.set()

                code, obj = setup_api.post(path, body, queue_imports=queue_imports)
                return self.send(code, json.dumps(obj, ensure_ascii=False), "application/json")
            if path == "/api/action":
                keys = body.get("keys") or [body.get("key")]
                for k in keys:
                    if isinstance(k, str) and "::" in k:
                        set_action(k, body.get("done", True), legacy=body.get("legacy") is True)
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/custom-action":
                try:
                    ids = custom_action_op(body)
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                self.send(200, json.dumps({"ok": True, "ids": ids, "custom_actions": _with_owners(custom_actions())},
                                          ensure_ascii=False), "application/json")
            elif path == "/api/pin":
                k = body.get("key")
                if not (isinstance(k, str) and "::" in k and len(k) < 600):
                    return self.send(400, "bad key", "text/plain")
                set_pin(k, bool(body.get("pinned", True)))
                self.send(200, json.dumps({"ok": True, "pins": pin_state()}), "application/json")
            elif path == "/api/decision":
                did, st = body.get("id"), body.get("status")
                if not (isinstance(did, str) and did.startswith("dec:") and len(did) < 600 and st in DECISION_STATUSES):
                    return self.send(400, "bad decision", "text/plain")
                set_decision(did, st, **{k: body.get(k) for k in (*DECISION_TEXT, "until", "source", "sources")})
                self.send(200, json.dumps({"ok": True, "decision_state": decision_state()}), "application/json")
            elif path == "/api/owner":
                k = body.get("key")
                if not (isinstance(k, str) and "::" in k):
                    return self.send(400, "bad key", "text/plain")
                set_owner(k, body.get("owner", ""))
                self.send(200, json.dumps({"ok": True, "owner": owner_state().get(k, "")}), "application/json")
            elif path == "/api/backup":
                self.send(200, json.dumps(run_backup(force=bool(body.get("force"))), ensure_ascii=False), "application/json")
            elif path == "/api/reset":   # Settings -> Danger zone: back up, then delete all meeting data
                self.send(200, json.dumps(run_reset(str(body.get("confirm") or "")), ensure_ascii=False), "application/json")
            elif path == "/api/restore":
                from meetings.store import backup
                try:
                    r = backup.restore(str(body.get("file") or ""))
                except (ValueError, OSError) as ex:
                    r = {"ok": False, "error": str(ex)}
                self.send(200, json.dumps(r, ensure_ascii=False), "application/json")
            elif path == "/api/job":
                kind, mid = body.get("kind"), str(body.get("meeting_id") or "")
                if kind not in ("actions", "dedupe", "enrich", "attachments", "research", "jira", "projects", "decisions", "meeting", "actions_all", "combine") or not re.fullmatch(r"[A-Za-z0-9_\-@.:]{1,200}", mid):
                    return self.send(400, "bad request", "text/plain")
                if kind == "combine":
                    meeting = next((m for m in api_data()["meetings"] if mid == m["id"] or mid in m["aliases"]), None)
                    if not meeting or not meeting.get("merged"):
                        return self.send(404, "Two recordings with notes are required", "text/plain")
                    mid = meeting["id"]
                start_job(kind, mid)
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/open-file":  # open a pulled attachment in its app, or show it in Finder (this Mac only)
                u = str(body.get("url") or "")
                p = att_path(u[5:]) if u.startswith("/att/") else None
                if not p:
                    return self.send(404, "not found", "text/plain")
                if sys.platform != "darwin" or os.environ.get("K_SERVICE"):
                    return self.send(501, "not here", "text/plain")
                compat.open_path(p, bool(body.get("reveal")))
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/record-join":  # Record & join: Anarlog first (it records the call), then the call
                url = str(body.get("url") or "")
                if not re.match(r"https://[^\s]+$", url) or len(url) > 4000:
                    return self.send(400, "bad url", "text/plain")
                if sys.platform != "darwin" or not os.path.exists(ANARLOG_DB):
                    return self.send(501, "Anarlog is not installed on this Mac", "text/plain")
                if not compat.open_app("Anarlog"):
                    return self.send(500, "could not open Anarlog", "text/plain")
                threading.Timer(1.5, compat.open_url, args=(url,)).start()   # give Anarlog a moment to come up
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/open-url":  # quick view: open a link in the default browser (this Mac only)
                url = str(body.get("url") or "")
                if not re.match(r"https?://[^\s]+$", url) or len(url) > 4000:
                    return self.send(400, "bad url", "text/plain")
                if sys.platform != "darwin" or os.environ.get("K_SERVICE"):  # hosted copy: the page opens a tab itself
                    return self.send(501, "not here", "text/plain")
                compat.open_url(url)
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/google-login":  # Settings → Sign in again: gwscli auth login, its URL opened in the browser
                from meetings.google import workspace
                if sys.platform != "darwin" or os.environ.get("K_SERVICE"):
                    return self.send(501, json.dumps({"error": "only on the Mac that runs the dashboard"}), "application/json")
                if body.get("cancel"):
                    return self.send(200, json.dumps(workspace.login_cancel()), "application/json")

                def done(what, val):
                    if what == "url" and workspace.LOGIN_URL.fullmatch(val):
                        compat.open_url(val)  # the default browser; the page can't (popup blocker)
                    elif what == "end":
                        google_status(force=True)
                self.send(200, json.dumps(workspace.login_start(on_done=done)), "application/json")
            elif path == "/api/active":  # you are using the dashboard: background (P3) work waits 10 minutes
                import time
                ACTIVE["t"] = time.time()
                self.send(200, '{"ok": true}', "application/json")
            elif path == "/api/queue-settings":  # Settings → Queue: daily AI budget, pause background work
                from meetings.core import taskq
                try:
                    taskq.set_setting(str(body.get("key")), body.get("value"))
                except (ValueError, KeyError, TypeError) as ex:
                    return self.send(400, str(ex) or "bad setting", "text/plain")
                QWAKE.set()
                self.send(200, json.dumps(queue_state(), ensure_ascii=False), "application/json")
            elif path == "/api/queue":  # Run now (→ P0) / Skip / Cancel one waiting task
                from meetings.core import taskq
                tid, op = str(body.get("id") or ""), body.get("op")
                t = taskq.load().get(tid)
                if not t or t["state"] != "pending" or op not in ("run", "skip", "cancel"):
                    return self.send(400, "no such waiting task", "text/plain")
                if op == "run":
                    taskq.enqueue(t["steps"], taskq.P0, reason="Run now", label=t["label"], jobkeys=t["jobkeys"],
                                  not_before=dt.datetime.now().astimezone())
                else:
                    taskq.mark(tid, op, detail="by you")
                QWAKE.set()
                self.send(200, json.dumps(queue_state(), ensure_ascii=False), "application/json")
            elif path == "/api/google-status":  # Settings → Check again
                self.send(200, json.dumps(google_status(force=True), ensure_ascii=False), "application/json")
            elif path == "/api/mail-load":  # fetch the whole thread from Gmail (a small AI job)
                from meetings.google import mail_view
                t = {k: str(body.get(k) or "")[:500] for k in ("url", "subject", "from", "date")}
                if t["url"] and not t["url"].startswith("https://mail.google.com/"):
                    return self.send(400, "not a Gmail link", "text/plain")
                key = mail_view.key_for(t)
                os.makedirs(mail_view.OUT_DIR, exist_ok=True)
                with open(os.path.join(mail_view.OUT_DIR, f"{key}.request.json"), "w", encoding="utf-8") as f:
                    json.dump(t, f, ensure_ascii=False)
                start_job("mail", key)
                self.send(200, json.dumps({"ok": True, "key": key, "state": JOBS.get(f"mail:{key}", "")}), "application/json")
            elif path == "/api/mail-reply":  # save a reply / reply-all as a Gmail DRAFT in the thread (never sends)
                from meetings.core import jobs
                from meetings.google import mail_reply
                req = {"key": str(body.get("key") or "")[:40], "message_url": str(body.get("message_url") or "")[:600],
                       "reply_all": bool(body.get("reply_all")), "to": body.get("to") or [], "cc": body.get("cc") or [],
                       "subject": str(body.get("subject") or "")[:300], "body": str(body.get("body") or "")[:20000]}
                if req["message_url"] and not req["message_url"].startswith("https://mail.google.com/"):
                    return self.send(400, "not a Gmail link", "text/plain")
                try:
                    mail_reply.args_for(req)   # same checks as the job: recipients, non-empty text
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                rid = f"{re.sub(r'[^0-9A-Za-z]', '', req['key'])[:24] or 'mail'}-{dt.datetime.now():%Y%m%d%H%M%S%f}"
                jobs.write_new_file(os.path.join(jobs.DIGESTS, "mail_drafts", f"{rid}.request.json"), req)
                start_job("reply", rid)
                self.send(200, json.dumps({"ok": True, "rid": rid, "state": JOBS.get(f"reply:{rid}", "")}), "application/json")
            elif path == "/api/prep":
                eid = str(body.get("event_id") or "")
                if not re.fullmatch(r"[A-Za-z0-9_\-@.:]{1,200}", eid):
                    return self.send(400, "bad event id", "text/plain")
                start_prep(eid)
                self.send(200, json.dumps({"ok": True}), "application/json")
            elif path == "/api/annotate":
                from meetings.store import annotations
                op = body.get("op")
                if op == "add":
                    r = annotations.add(body.get("meeting_id"), body.get("quote"), body.get("note"), body.get("tag"), body.get("where", ""))
                elif op == "edit":
                    r = annotations.edit(body.get("id"), body.get("note"), body.get("tag"))
                elif op == "hide":
                    r = annotations.hide(body.get("id"))
                else:
                    return self.send(400, "bad op", "text/plain")
                self.send(200, json.dumps({"ok": True, "event": r, "annotations": annotations.load()}, ensure_ascii=False), "application/json")
            elif path in ("/api/chat-link", "/api/chat-sync"):  # link/unlink a Chat space to a project; read its spaces now
                from meetings.google import chat_spaces
                name = str(body.get("project") or "")
                if not any(p["name"] == name for p in projects().get("projects", [])):
                    return self.send(400, "unknown project", "text/plain")
                if path == "/api/chat-link":
                    try:
                        chat_spaces.link(name, body.get("space"), body.get("name"), bool(body.get("on", True)))
                    except ValueError as ex:
                        return self.send(400, str(ex), "text/plain")
                if path == "/api/chat-sync" or body.get("on", True):
                    start_chat_sync(name, summarize=bool(body.get("summarize")))
                self.send(200, json.dumps({"ok": True, "projects": projects().get("projects", [])}, ensure_ascii=False), "application/json")
            elif path == "/api/category":
                from meetings.store import categories
                if not isinstance(body, dict):
                    return self.send(400, "expected a category object", "text/plain")
                try:
                    with PROJECT_WRITE:
                        categories.write(body.get("op"), body.get("name"), body.get("to"))
                        data = projects()
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                self.send(200, json.dumps(data, ensure_ascii=False), "application/json")
            elif path == "/api/project-category-suggest":
                if not isinstance(body, dict):
                    return self.send(400, "expected a project object", "text/plain")
                code, result = project_category_suggest(body)
                self.send(code, json.dumps(result, ensure_ascii=False), "application/json")
            elif path == "/api/meeting-links":  # the chain icon: connect meetings (append-only log)
                try:
                    result = set_meeting_links(body)
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                self.send(200, json.dumps(result, ensure_ascii=False), "application/json")
            elif path == "/api/meeting-projects":
                try:
                    result = set_meeting_projects(body)
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                self.send(200, json.dumps(result, ensure_ascii=False), "application/json")
            elif path in ("/api/project-create", "/api/project-edit", "/api/project-archive"):
                from meetings.store import user_projects
                from meetings.google import chat_spaces
                if not isinstance(body, dict):
                    return self.send(400, "expected a project object", "text/plain")
                op = path.split("-")[-1]
                try:
                    with PROJECT_WRITE:
                        existing = projects()["projects"]
                        name = user_projects.write(op, body, existing)
                        if op == "edit" and ("category" in body or "new_category" in body):
                            p = next((p for p in existing if p.get("user_name") == name), {})
                            if p.get("manual", {}).get("category"):
                                from meetings.store import overrides
                                value = user_projects.load()[name.lower()]["category"]
                                overrides.set(p["name"], "category", value)
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                started, suggestions = [], []
                if op == "create":
                    for kind in PROJECT_JOBS:
                        start_job(kind, name)
                        started.append(kind)
                    if _net().online():
                        try:
                            suggestions = chat_spaces.suggest([name, *body.get("keywords", [])], chat_spaces.search())
                        except (RuntimeError, OSError, subprocess.TimeoutExpired):
                            pass  # optional discovery must not fail a saved project
                data = projects()
                rows = data["projects"]
                project = next((p for p in rows if p.get("user_name") == name), None)
                self.send(200, json.dumps(dict(ok=True, project=project, projects=rows, started=started,
                                               categories=data["categories"], groups=data["groups"],
                                               event_projects=data["event_projects"],
                                               chat_suggestions=suggestions)), "application/json")
            elif path == "/api/project-set":
                from meetings.store import overrides
                name = str(body.get("name") or "")
                with PROJECT_WRITE:
                    if not any(p["name"] == name for p in projects().get("projects", [])):
                        return self.send(400, "unknown project", "text/plain")
                    try:
                        sets = body.get("fields") if isinstance(body.get("fields"), dict) else {body.get("field"): body.get("value")}
                        if "new_category" in body:
                            from meetings.store import categories
                            if set(sets) != {"category"}:
                                raise ValueError("Choose a project category.")
                            sets["category"] = categories.write("add", body["new_category"])
                        if "name" in sets:  # a rename is stored under the AI's name
                            cur = next(p for p in projects().get("projects", []) if p["name"] == name)
                            if cur.get("user_created"):
                                raise ValueError("User project names are read-only.")
                            new = str(sets.pop("name") or "").strip()
                            if new and any(p["name"].lower() == new.lower() and p is not cur for p in projects().get("projects", [])):
                                return self.send(400, f"There is already a project called {new}.", "text/plain")
                            overrides.set(cur.get("ai_name") or cur["name"], "name", "" if new == (cur.get("ai_name") or cur["name"]) else new)
                        try:
                            lim = int(body.get("pin_limit") or 0) or None
                        except (TypeError, ValueError):
                            lim = None
                        for f, v in sets.items():
                            overrides.set(name, f, v, body.get("note", ""), max_pins=lim)
                            if f == "pinned" and v:  # a newly pinned project gets its own colour (kept if it had one)
                                cur = next((p for p in projects().get("projects", []) if p["name"] == name), {})
                                if not cur.get("color"):
                                    overrides.set(name, "color", overrides.free_color(except_project=name))
                    except ValueError as ex:
                        return self.send(400, str(ex), "text/plain")
                    data = projects()
                self.send(200, json.dumps({**data, "ok": True}, ensure_ascii=False), "application/json")
            elif path == "/api/project-brief":
                from meetings.store import briefs
                name = str(body.get("name") or "")
                if not any(p["name"] == name for p in projects().get("projects", [])):
                    return self.send(400, "unknown project", "text/plain")
                briefs.set(name, body.get("text", ""))
                self.send(200, json.dumps({"ok": True, "projects": projects().get("projects", [])}, ensure_ascii=False), "application/json")
            elif path == "/api/project-refresh":
                name = str(body.get("name") or "")
                if not any(p["name"] == name for p in projects().get("projects", [])):
                    return self.send(400, "unknown project", "text/plain")
                self.send(200, json.dumps(start_project_refresh(name)), "application/json")
            elif path == "/api/chat":
                from meetings.ask import chat
                hist = [h for h in (body.get("history") or []) if isinstance(h, dict)][-3:]
                try:
                    r = chat.ask(str(body.get("q") or ""), str(body.get("meeting_id") or "") or None,
                                 str(body.get("project") or "") or None, hist, str(body.get("page") or "") or None)
                except ValueError as ex:
                    return self.send(400, str(ex), "text/plain")
                self.send(200, json.dumps(r, ensure_ascii=False), "application/json")
            elif path == "/api/refresh":
                self.send(200, json.dumps(start_refresh()), "application/json")
            else:
                self.send(404, "Not found", "text/plain")
        except Exception as ex:
            self.send(500, f"error: {ex}", "text/plain")

    def mcp_post(self):
        """MCP over Streamable HTTP (JSON responses, no SSE stream, no sessions): one POST = one or more JSON-RPC
        messages. Works with the 2025 versions (initialize first) and the stateless 2026-07-28 version."""
        origin = self.headers.get("Origin")
        if origin:  # a web page trying to reach us through the browser (DNS rebinding): only our own pages
            o = (urlparse(origin).hostname or "").lower()
            if not host_ok(o):
                return self.send(403, json.dumps({"error": "forbidden origin"}), "application/json")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                return self.send(413, json.dumps({"error": "too large"}), "application/json")
            body = json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            return self.send(400, json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}), "application/json")
        from meetings.web import mcp_server
        msgs = body if isinstance(body, list) else [body]
        out = [r for r in (mcp_server.respond(m) for m in msgs) if r is not None]
        if not out:  # only notifications / responses
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send(200, json.dumps(out if isinstance(body, list) else out[0], ensure_ascii=False), "application/json")

    def log_message(self, *a):
        pass


class Server6(ThreadingHTTPServer):
    import socket
    address_family = socket.AF_INET6


if __name__ == "__main__":
    import threading
    # run as a script (python meetings server.py): register this module under its package name too, so chat, search and
    # the MCP server share this process's state instead of importing a second copy
    sys.modules["meetings.web.server"] = sys.modules["__main__"]
    import meetings.web as _web
    _web.server = sys.modules["__main__"]
    os.makedirs(LOG_DIR, exist_ok=True)
    if BIND:  # container / hosted: one listener on the given address
        print(f"Meeting dashboard on {BIND}:{PORT}", flush=True)
        (Server6 if ":" in BIND else ThreadingHTTPServer)((BIND, PORT), H).serve_forever()
    try:
        s6 = Server6(("::1", PORT), H)
        threading.Thread(target=s6.serve_forever, daemon=True).start()
    except OSError as ex:
        print(f"IPv6 listener unavailable: {ex}", flush=True)
    print(f"Meeting dashboard on http://meeting.local:{PORT}", flush=True)
    threading.Thread(target=usage_loop, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=net_watch, daemon=True).start()
    if os.environ.get("MEETINGS_QUEUE_RUNNER", "1") != "0":  # one runner per data folder (test servers set 0)
        threading.Thread(target=queue_runner, daemon=True).start()
        threading.Thread(target=calendar_at_start, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
