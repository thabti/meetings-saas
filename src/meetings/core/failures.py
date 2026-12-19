#!/usr/bin/env python3
"""Failed background work, with retry backoff, so a broken item is not retried (and paid for) on every sync.

Append-only log: Digests/state/failures.jsonl, one line per event:
  {"ts": ..., "job": "research", "key": "<meeting id>", "title": "...", "error": "..."}   a failure
  {"ts": ..., "job": "research", "key": "<meeting id>", "ok": true}                       a later success
An item that failed n times in a row is retried after BACKOFF_H[n-1] hours; after len(BACKOFF_H) + 1 failures it is
skipped until you run it by hand (dashboard button or an explicit id), which always runs.
Usage limits ("limit", "resets") are not the item's fault and are not recorded.
"""
import datetime as dt
import json
import os
import re
import socket
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat  # noqa: E402
from meetings.core import digest  # noqa: E402

LOG = os.path.join(digest.ROOT, "Digests", "state", "failures.jsonl")
BACKOFF_H = [1, 6, 24]
JOB_NAMES = {"research": "Web research", "enrich": "Email & Drive", "prep": "Meeting prep", "gemini": "Google Meet import",
             "actions": "Action items", "jira": "Jira & Confluence", "attachments": "Email attachments",
             "project_context": "Project context", "dedupe": "Duplicate actions", "decisions": "Decision inbox",
             "chat": "Google Chat spaces", "calendar": "Google Calendar"}
LIMIT = re.compile(r"usage limit|rate[ -]?limit|limit (?:reached|exceeded)|reached your .*limit|hit your .*limit|"
                   r"resets? (?:at|in|on)\b|\b429\b|quota|overloaded|too many requests", re.I)


RESETS = re.compile(r"(?:resets?|try again|retry|available again)\s+in\s+((?:\d+\s*(?:d|h|m|s)[a-z]*\s*,?\s*)+)", re.I)
AUTH = re.compile(r"not (?:logged|signed) in|log ?in required|please (?:log|sign) in|unauthori[sz]ed|\b401\b|"
                  r"invalid (?:api )?key|authenticat|expired token|credentials", re.I)
NETWORK = re.compile(r"getaddrinfo|ENOTFOUND|ECONNREFUSED|ECONNRESET|network is unreachable|could not resolve|"
                     r"connection (?:refused|reset|error)|no internet|offline", re.I)
PROVIDER_NAMES = {"antigravity": "Gemini (Antigravity)", "codex": "Codex", "claude": "Claude Code",
                  "openrouter": "OpenRouter", "anthropic": "Claude API", "openai": "OpenAI API"}


def reset_after(msg):
    """'Resets in 41h1m2s' / 'try again in 2 hours' -> a timedelta, or None."""
    import datetime as dt
    m = RESETS.search(str(msg or ""))
    if not m:
        return None
    secs = 0
    for n, unit in re.findall(r"(\d+)\s*([dhms])", m.group(1).lower()):
        secs += int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    return dt.timedelta(seconds=secs) if secs else None


def explain(msg, provider=""):
    """A plain-language version of an AI tool's error for the page: {kind, title, detail, reset_at, raw}."""
    import datetime as dt
    raw = str(msg or "").strip()
    text = re.sub(r"^all providers failed:\s*", "", raw)
    name = PROVIDER_NAMES.get(provider, provider or "This tool")
    after = reset_after(text)
    reset_at = (dt.datetime.now().astimezone() + after) if after else None

    def when(t):
        days = (t.date() - dt.date.today()).days
        day = "today" if days == 0 else "tomorrow" if days == 1 else t.strftime("%A")
        return f"{day} at {t:%H:%M}"
    if is_limit(text):
        out = {"kind": "limit", "title": "Usage limit reached",
               "detail": f"{name} has used up the quota of your plan"
                         + (f"; it resets {when(reset_at)} (in {_span(after)})." if reset_at else ".")
                         + " Meetings uses your next AI tool until then; upgrading your plan raises the limit."}
    elif AUTH.search(text):
        api = provider in ("openrouter", "anthropic", "openai")
        out = {"kind": "auth", "title": "Key not accepted" if api else "Not signed in",
               "detail": (f"{name} didn't accept the API key. Check it was copied completely and is still active."
                          if api else
                          f"{name} needs you to sign in again. Use Sign in in its ⋯ menu.")}
    elif NETWORK.search(text):
        out = {"kind": "network", "title": "No connection",
               "detail": f"{name} couldn't reach its service. Check the internet connection and try again."}
    elif re.search(r"timed? ?out", text, re.I):
        out = {"kind": "timeout", "title": "No answer in time",
               "detail": f"{name} didn't answer within the time limit. It may be busy; try again in a minute."}
    elif re.search(r"not installed|no such file|command not found|not found", text, re.I):
        out = {"kind": "missing", "title": "Not installed", "detail": f"{name} isn't installed on this computer."}
    else:
        out = {"kind": "other", "title": "The test didn't work", "detail": f"{name} returned an error (details below)."}
    return {**out, "reset_at": reset_at.isoformat(timespec="minutes") if reset_at else None, "raw": raw[-1500:]}


def _span(td):
    h, m = divmod(int(td.total_seconds()) // 60, 60)
    d, h = divmod(h, 24)
    return " ".join(x for x in (f"{d} d" if d else "", f"{h} h" if h else "", f"{m} min" if m and not d else "") if x) or "1 min"


def is_limit(msg):
    """True when an error is a usage/rate limit: not the item's fault (don't back off), stop the batch."""
    return bool(LIMIT.search(str(msg or "")))


_NET = {"t": 0.0, "ok": True}


def online(max_age=20):
    """True when the internet is reachable (AI providers, Gmail, Drive). Cached for max_age seconds."""
    if time.time() - _NET["t"] < max_age:
        return _NET["ok"]
    ok = False
    for host in ("api.anthropic.com", "www.google.com", "1.1.1.1"):
        try:
            socket.create_connection((host, 443), timeout=3).close()
            ok = True
            break
        except OSError:
            continue
    _NET.update(t=time.time(), ok=ok)
    return ok


def offline_exit(what):
    """Scripts call this first: with no internet, skip quietly (the dashboard runs them again when it's back)."""
    if not online(max_age=0):
        print(f"{_now():%F %T} {what}: offline, skipped (runs again when the internet is back)", flush=True)
        sys.exit(0)


def _now():
    return dt.datetime.now().astimezone()


_CACHE = {"sig": None, "state": {}}


def _read():
    """Every record; a broken line (half-written, sync conflict) is skipped, not the whole log."""
    out = []
    try:
        with open(LOG, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    if line.strip():
                        out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def _state():
    """(job, key) -> {"n": consecutive failures, "ts": last failure, "error", "title"} (re-read only when the log changes)"""
    try:
        st_ = os.stat(LOG)
        sig = (LOG, st_.st_mtime_ns, st_.st_size)
    except OSError:
        sig = (LOG, None, None)
    if _CACHE["sig"] == sig:
        return _CACHE["state"]
    st = {}
    for r in _read():
        k = (r.get("job"), r.get("key"))
        if r.get("ok"):
            st.pop(k, None)
        else:
            s = st.setdefault(k, {"n": 0})
            s.update(n=s["n"] + 1, ts=r.get("ts"), error=r.get("error", ""), title=r.get("title") or s.get("title", ""))
    _CACHE.update(sig=sig, state=st)
    return st


def next_retry(s):
    """When a failing item may run again (None = gave up)."""
    if s["n"] > len(BACKOFF_H):
        return None
    try:
        return dt.datetime.fromisoformat(s["ts"]) + dt.timedelta(hours=BACKOFF_H[s["n"] - 1])
    except (ValueError, TypeError):
        return None


def should_try(job, key):
    s = _state().get((job, key))
    if not s:
        return True
    nr = next_retry(s)
    return nr is not None and _now() >= nr


def _append(rec):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        compat.lock(f)
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        compat.unlock(f)


def record(job, key, error=None, title=""):
    """Call after every attempt: error=None for success (only logged when it clears an earlier failure)."""
    if error is None:
        if (job, key) in _state():
            _append({"ts": _now().isoformat(timespec="seconds"), "job": job, "key": key, "ok": True})
        return
    msg = str(error)
    if is_limit(msg) or not online(max_age=0):
        return  # usage limits and lost connections are not the item's fault
    _append({"ts": _now().isoformat(timespec="seconds"), "job": job, "key": key, "title": title[:160], "error": msg[:1000]})


def clear(job, match=None):
    """Clear failing items for a job (append-only ok records). match: optional substring or predicate on error."""
    for (j, key), s in list(_state().items()):
        if j != job:
            continue
        err = s.get("error", "")
        if match is None or (match(err) if callable(match) else str(match) in err):
            record(job, key)


def attention(days=7):
    """Items still failing, newest first, for the dashboard."""
    cutoff = _now() - dt.timedelta(days=days)
    out = []
    for (job, key), s in _state().items():
        ts = dt.datetime.fromisoformat(s["ts"])
        if ts < cutoff:
            continue
        nr = next_retry(s)
        out.append({"job": job, "job_name": JOB_NAMES.get(job, job), "key": key, "title": s.get("title", ""),
                    "failures": s["n"], "last": s["ts"], "error": s.get("error", ""),
                    "retry_at": nr.isoformat(timespec="minutes") if nr else None})
    return sorted(out, key=lambda x: x["last"], reverse=True)


def claude_error(r):
    """A readable reason from a failed `claude -p --output-format json` run (the JSON's result, not its first bytes)."""
    try:
        out = json.loads(r.stdout)
        why = out.get("result") or out.get("subtype") or ""
        if out.get("api_error_status"):
            why = f"API {out['api_error_status']}: {why}"
        if why:
            return f"claude failed: {str(why).strip()[:600]}"
    except (ValueError, AttributeError):
        pass
    return f"claude failed: {(r.stderr or '').strip()[:600] or (r.stdout or '')[:600]}"


if __name__ == "__main__":
    for a in attention(days=30):
        print(f"{a['last']}  {a['job_name']}: {a['title'] or a['key']} · {a['failures']}x · "
              f"{'retry ' + a['retry_at'] if a['retry_at'] else 'gave up (run it by hand)'}\n    {a['error'][:300]}")
