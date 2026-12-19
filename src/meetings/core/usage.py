"""Local append-only usage log. Only the writer thread touches SQLite on the call path."""
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import ContextVar

from meetings.core import digest

INSTANCE = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("MEETINGS_INSTANCE", ""))
DB = os.path.join(digest.ROOT, "Digests", "state", "usage" + ("-" + INSTANCE if INSTANCE else "") + ".sqlite")
REAL_DB = DB  # unit tests never write here (they patch DB to a temp file when they test this module)
NOT_TESTS = "caller NOT LIKE '%unittest%' AND caller NOT LIKE '%pytest%'"
SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, ts TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
 provider TEXT, model TEXT, name TEXT, caller TEXT, ok INTEGER, status TEXT, ms INTEGER,
 in_chars INTEGER, out_chars INTEGER, tool_calls INTEGER, cost_usd REAL, error TEXT);
CREATE INDEX IF NOT EXISTS ev_day ON events(day);
CREATE TABLE IF NOT EXISTS daily (
 day TEXT, kind TEXT, provider TEXT, name TEXT, calls INTEGER, ok INTEGER, errors INTEGER, limits INTEGER,
 ms_total INTEGER, ms_max INTEGER, tool_calls INTEGER, cost_usd REAL, in_chars INTEGER, out_chars INTEGER, computed_at TEXT);
CREATE INDEX IF NOT EXISTS daily_key ON daily(day,kind,provider,name,computed_at);
"""
_writer = ThreadPoolExecutor(max_workers=1)
_attempt = ContextVar("usage_attempt", default=None)


@contextmanager
def _db(path, logging=False, real=False):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        if logging:
            db.execute("PRAGMA busy_timeout=0")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        if real:  # reports and roll-ups: rows written by test runs (before tests stopped recording) don't count
            db.execute("CREATE TEMP VIEW IF NOT EXISTS events AS SELECT * FROM main.events WHERE " + NOT_TESTS)
        db.row_factory = sqlite3.Row
        yield db


def _insert(path, values):
    try:
        with _db(path, logging=True) as db:
            db.execute("INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
    except Exception:
        pass


def caller():
    return os.path.basename(sys.argv[0]) or "server"


def record(kind, provider='', name='', ok=True, status='ok', ms=0, model='', in_chars=None,
           out_chars=None, tool_calls=None, cost_usd=None, error=''):
    try:
        if DB == REAL_DB and "unittest" in sys.modules:  # a test run's fake AI/Google calls are not usage
            return
        now = dt.datetime.now().astimezone()
        # Executor drains on normal CLI exit. Capture the path and timestamp before handing off.
        _writer.submit(_insert, DB, (now.isoformat(timespec="seconds"), now.date().isoformat(), kind,
                                    provider, model, name, caller(), int(ok), status, ms, in_chars,
                                    out_chars, tool_calls, cost_usd, str(error)[:200]))
    except Exception:
        pass


def reported_model(model):
    info = _attempt.get()
    if info is not None and isinstance(model, str) and model and not info.get("model"):
        info["model"] = model


def claude_stats(out):
    try:
        info = _attempt.get()
        if isinstance(out, str):  # failed CLI invocations may still report billable usage
            out = json.loads(out)
        reported_model(out.get("model"))
        info["cost_usd"] = out.get("total_cost_usd")
        info["tool_calls"] = out.get("tool_calls")
        if isinstance(info["tool_calls"], list):
            info["tool_calls"] = len(info["tool_calls"])
        elif not isinstance(info["tool_calls"], int):
            # One final answer turn; earlier turns approximate actual tool use.
            info["tool_calls"] = max(0, out["num_turns"] - 1) if "num_turns" in out else None
        if not info.get("model") and len(out.get("modelUsage", {})) == 1:
            info["model"] = next(iter(out["modelUsage"]))
        if out.get("is_error"):
            info.update(status="error", error=out.get("result", ""))
    except Exception:
        pass


@contextmanager
def measure(kind, provider, name="", **info):
    start = time.monotonic()
    token = _attempt.set(info)
    ex = None
    try:
        yield info
    except BaseException as failure:
        ex = failure
        raise
    finally:
        try:
            _attempt.reset(token)
            if ex is not None:
                info.update(status="error", error=str(ex))
                if "timed out" in str(ex).lower():
                    info["status"] = "timeout"
                elif isinstance(ex, FileNotFoundError):
                    info["status"] = "missing"
            if kind == "llm" and info.get("error"):
                from meetings.core import jobs
                if jobs.is_limit(info["error"]):
                    info["status"] = "limit"
            elapsed = round((time.monotonic() - start) * 1000)
            if "data" in info:
                try:
                    info["out_chars"] = len(json.dumps(info.pop("data")))
                except (TypeError, ValueError, RecursionError):
                    pass
            record(kind, provider, name or caller(), ok=info.get("status", "ok") == "ok", ms=elapsed, **info)
        except Exception:
            pass


AGG = """SELECT day,kind,provider,name,count(*) calls,sum(ok) ok,sum(1-ok) errors,
 sum(status='limit') limits,sum(ms) ms_total,max(ms) ms_max,sum(tool_calls) tool_calls,
 sum(cost_usd) cost_usd,sum(in_chars) in_chars,sum(out_chars) out_chars"""
GROUP = " GROUP BY day,kind,provider,name"


def rollup(days=3):
    _writer.submit(lambda: None).result()
    first = (dt.date.today() - dt.timedelta(days=days-1)).isoformat()
    with _db(DB, real=DB == REAL_DB) as db:
        db.execute("INSERT INTO daily " + AGG + """, ? FROM events
                   WHERE day>=? OR day NOT IN (SELECT DISTINCT day FROM daily)""" + GROUP,
                   (dt.datetime.now(dt.timezone.utc).isoformat(), first))


def report(days=30):
    _writer.submit(lambda: None).result()
    today = dt.date.today()
    def since(n):
        return (today - dt.timedelta(days=n-1)).isoformat()
    providers = ("codex", "antigravity", "claude")
    series = {since(i): dict(day=since(i), llm=dict.fromkeys(providers, 0), gws=0, mcp=0, errors=0)
              for i in range(days, 0, -1)}
    totals = dict(today=0, calls_7d=0, calls_30d=0, calls=0, limits=0, cost_usd=None, gws=0, mcp=0)
    ai, google = defaultdict(Counter), defaultdict(Counter)
    names, actions = defaultdict(Counter), defaultdict(Counter)
    mcp = Counter()
    turns = ok = 0
    first = since(max(days, 30))
    with _db(DB, real=DB == REAL_DB) as db:
        db.execute("BEGIN")
        totals["previous_calls"] = db.execute(
            "SELECT count(*) FROM events WHERE kind='llm' AND day>=? AND day<?",
            (since(days * 2), since(days))).fetchone()[0]
        # Use raw counts until the first hourly roll-up after midnight (also covers late arrivals).
        rows = db.execute("""WITH latest AS (
          SELECT *,row_number() OVER (PARTITION BY day,kind,provider,name ORDER BY computed_at DESC,rowid DESC) rn
          FROM daily WHERE day>=? AND day<?),
          ready AS (SELECT day FROM latest WHERE rn=1 GROUP BY day
                    HAVING sum(calls)=(SELECT count(*) FROM events e WHERE e.day=latest.day))
          SELECT day,kind,provider,name,calls,ok,errors,limits,ms_total,ms_max,tool_calls,cost_usd,in_chars,out_chars
          FROM latest WHERE rn=1 AND day IN ready UNION ALL """ + AGG +
          " FROM events WHERE day BETWEEN ? AND ? AND day NOT IN ready" + GROUP,
          (first, since(1), first, since(1))).fetchall()
        times = [r[0] for r in db.execute("SELECT ms FROM events WHERE day BETWEEN ? AND ? AND kind='llm' ORDER BY ms",
                                          (since(7), since(1)))]
        last = dict(db.execute("SELECT provider,max(ts) FROM events WHERE kind='llm' AND day>=? GROUP BY provider", (since(days),)))
        callers = [dict(r) for r in db.execute("""SELECT caller name,count(*) calls FROM events WHERE day>=?
                              GROUP BY caller ORDER BY calls DESC,caller LIMIT 10""", (since(days),))]
        errors = [dict(r) for r in db.execute("""SELECT ts,kind,provider,name,status,error FROM events
                              WHERE day>=? AND ok=0 ORDER BY id DESC LIMIT 10""", (since(days),))]
    for r in rows:
        day, kind, p, name, n = tuple(r)[:5]
        if kind == "llm":
            for key, period in (("today", 1), ("calls_7d", 7), ("calls_30d", 30)):
                if day >= since(period):
                    totals[key] += n
        if day not in series:
            continue
        point = series[day]
        point["errors"] += r["errors"]
        if kind == "llm":
            point["llm"][p] = point["llm"].get(p, 0) + n
            totals["calls"] += n
            totals["limits"] += r["limits"]
            ok += r["ok"]
            if r["cost_usd"] is not None:
                totals["cost_usd"] = (totals["cost_usd"] or 0) + r["cost_usd"]
            if p == "claude":
                turns += r["tool_calls"] or 0
            ai[p].update(calls=n, ok=r["ok"], ms=r["ms_total"], limits=r["limits"])
            names[p][name] += n
        elif kind in ("gws", "mcp"):
            totals[kind] += n
            point[kind] += n
            if kind == "gws":
                service, _, action = name.partition(".")
                google[service].update(calls=n, errors=r["errors"])
                actions[service][action] += n
            else:
                mcp[name] += n
    def top(counts, limit=3):
        return [dict(name=k, calls=v) for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:limit]]
    totals.update(success_rate=round(100*ok/totals["calls"], 1) if totals["calls"] else None,
                  avg_ms=round(sum(times)/len(times)) if times else None,
                  p95_ms=times[(95*len(times)-1)//100] if times else None)
    return dict(totals=totals, by_day=list(series.values()),
                by_provider=[dict(provider=p, calls=c["calls"], ok_pct=round(100*c["ok"]/c["calls"], 1),
                                  avg_ms=round(c["ms"]/c["calls"]), limits=c["limits"], last_used=last.get(p),
                                  top_callers=top(names[p])) for p, c in sorted(ai.items())],
                gws=[dict(service=s, **c, top_actions=top(actions[s])) for s, c in sorted(google.items())],
                tools=dict(claude=turns, mcp=top(mcp, 10)), callers=callers, recent_errors=errors)


if __name__ == "__main__":
    if sys.argv[1:] == ["rollup"]:
        rollup()
    elif sys.argv[1:] == ["report"]:
        print(json.dumps(report()))
    else:
        sys.exit("usage.py rollup | report")
