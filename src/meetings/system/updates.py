"""Is there a newer release? And "Update" from the page. Stdlib only.

- The newest release comes from GitHub's public API (no sign-in), checked at most every 6 hours (1 hour after a
  failure) and kept in memory; the page asks /api/update and shows a small card when a newer version exists.
- Only for installs from GitHub (the installer's .install-source): a copy run from a checkout ("local:" or no
  record) is never offered an update. `"update_check": false` in config.json turns the check off.
- start() runs `meetings upgrade` detached from the server (the installer restarts the server, so the upgrade must
  outlive it) with its output in a new log file under the cache. Nothing is deleted: the installer adds a new
  versions/ folder and switches the app pointer.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

from meetings.core import paths

EVERY, RETRY = 6 * 3600, 3600
_lock = threading.Lock()
_cache = {"at": 0.0, "ok": False, "release": None, "error": ""}
_run = {"proc": None, "log": "", "started": 0.0, "target": ""}


def parse(v):
    """'v1.2.10' / '1.2.10' -> (1, 2, 10); () when it isn't a version."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", str(v or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def newer(latest, current):
    a, b = parse(latest), parse(current)
    return bool(a and b and a > b)


def source():
    """What the installer recorded for this copy: {'source', 'repo', 'ref', ...}; {} for a checkout."""
    out = {}
    try:
        with open(os.path.join(paths.HERE, ".install-source"), encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k:
                    out[k] = v
    except OSError:
        pass
    return out


def enabled():
    from meetings.core import config
    try:
        if config.load().get("update_check") is False:
            return False
    except Exception:  # noqa: BLE001 - a broken config.json never blocks the page
        pass
    return source().get("source", "").startswith("github:")


def latest_release(repo, timeout=10):
    """{'tag', 'version', 'url', 'notes', 'published'} of the newest published release, or raises OSError/ValueError."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        raise ValueError(f"not a GitHub repo: {repo!r}")
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "meetings-app"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    tag = str(d.get("tag_name") or "")
    if not parse(tag):
        raise ValueError(f"the newest release has no version tag ({tag!r})")
    url = str(d.get("html_url") or "")
    return {"tag": tag[:40], "version": ".".join(map(str, parse(tag))),
            "url": url if url.startswith(f"https://github.com/{repo}/") else f"https://github.com/{repo}/releases",
            "notes": str(d.get("body") or "")[:4000], "published": str(d.get("published_at") or "")[:40]}


def check(force=False, fetch=latest_release):
    """The cached newest release, fetched again when it's due. Never raises."""
    now = time.time()
    with _lock:
        due = now - _cache["at"] > (EVERY if _cache["ok"] else RETRY)
        if not (force or due):
            return _cache["release"], _cache["error"]
        _cache["at"] = now   # one check at a time, even if it's slow
    try:
        rel, err = fetch(source().get("repo") or "thabti/meetings"), ""
    except (OSError, ValueError) as ex:
        rel, err = None, str(ex)[:200]
    with _lock:
        _cache.update(ok=rel is not None, error=err, release=rel or _cache["release"])
        return _cache["release"], err


def running():
    p = _run["proc"]
    return bool(p and p.poll() is None)


def log_tail(n=1500):
    try:
        with open(_run["log"], encoding="utf-8", errors="replace") as f:
            return f.read()[-n:]
    except OSError:
        return ""


def status(force=False):
    """What the page needs for its update card."""
    cur = paths.app_version()
    out = {"current": cur, "enabled": enabled(), "available": False, "latest": "", "url": "", "notes": "",
           "upgrading": running(), "target": _run["target"], "error": ""}
    if _run["proc"] and not out["upgrading"] and _run["proc"].returncode:
        out["failed"] = True
        out["log"] = log_tail()
    if not out["enabled"]:
        return out
    rel, err = check(force)
    out["error"] = err
    if rel:
        out.update(latest=rel["version"], url=rel["url"], notes=rel["notes"], available=newer(rel["version"], cur))
    return out


def command(tag):
    """The detached `meetings upgrade` for this system, pinned to the release tag."""
    cmd = [sys.executable, "-I", os.path.join(paths.HERE, "src", "meetings"), "upgrade"]
    env = {**os.environ, "MEETINGS_REF": tag, "PYTHONIOENCODING": "utf-8"}
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000))
    else:
        kw["start_new_session"] = True   # launchd kills the server's process group on restart, not this one
        if paths.PLATFORM == "linux" and paths.which("systemd-run"):
            # systemd stops the whole cgroup on restart: run the upgrade in its own scope
            cmd = ["systemd-run", "--user", "--scope", "--quiet", *cmd]
    return cmd, env, kw


def start():
    """Start the upgrade to the newest release. {'ok': True, 'target': tag} or {'ok': False, 'error': ...}."""
    with _lock:
        if running():
            return {"ok": True, "target": _run["target"], "already": True}
        if not enabled():
            return {"ok": False, "error": "This copy wasn't installed from GitHub: update it with git pull, or run the installer."}
    rel, err = check(force=True)
    if not rel:
        return {"ok": False, "error": f"Couldn't check for a new version: {err or 'no release found'}"}
    if not newer(rel["version"], paths.app_version()):
        return {"ok": False, "error": f"Already up to date ({paths.app_version()})."}
    cmd, env, kw = command(rel["tag"])
    with _lock:
        if running():
            return {"ok": True, "target": _run["target"], "already": True}
        log = os.path.join(paths.cache("upgrade"), f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}-{rel['tag']}.log")
        try:
            f = open(log, "x", encoding="utf-8")
        except FileExistsError:
            return {"ok": True, "target": _run["target"], "already": True}
        with f:
            f.write(f"Upgrading {paths.app_version()} -> {rel['version']}\n$ {' '.join(cmd)}\n")
            f.flush()
            try:
                proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                        cwd=paths.cache("upgrade"), **kw)
            except OSError as ex:
                return {"ok": False, "error": f"Couldn't start the upgrade: {ex}"}
        _run.update(proc=proc, log=log, started=time.time(), target=rel["version"])
        return {"ok": True, "target": rel["version"]}
