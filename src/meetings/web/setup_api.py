"""First-run setup (and later: a settings wizard) behind the /setup page. No HTTP here: server.py routes
GET/POST /api/setup/* to get(path, query) / post(path, body), which return (status_code, json-able object).

  GET  /api/setup/status        what is installed, where things live, current settings (fast: slow checks are cached)
  POST /api/setup/config        save whitelisted settings (validated; merged into config.json, backup first)
  POST /api/setup/demo          {action: load|hide|show}
  GET  /api/setup/google-login  progress of the gwscli sign-in;  POST starts it ({cancel: true} stops it)
  POST /api/setup/test-ai       {provider, real?}: version check by default; real=true makes one tiny paid request
  POST /api/setup/finish        setup_done = true
  GET/POST /api/setup/find-notes  review and import local recorder exports

config.json is the only file this module writes. Each save reads the current file, merges the changed keys, first
copies the old file to config.json.bak-<YYYYmmddTHHMMSS> (never over an existing file), then writes a temp file in
the same folder and os.replace()s it onto config.json. A config.json that is not valid JSON is never replaced.
"""
import datetime as dt
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat  # noqa: E402
from meetings.core import paths  # noqa: E402
from meetings.core import scripts  # noqa: E402

CLI_PROVIDERS = ("antigravity", "codex", "claude")
API_PROVIDERS = ("openrouter", "anthropic", "openai")    # bring your own key (meetings.core.keys)
PROVIDERS = CLI_PROVIDERS + API_PROVIDERS                # llm.py RUNNERS
PROVIDER_BIN = {"antigravity": ("agy", "AGY_BIN"), "codex": ("codex", "CODEX_BIN"), "claude": ("claude", "CLAUDE_BIN")}
# tool -> (command, env override, version args)
TOOLS = {
    "claude": ("claude", "CLAUDE_BIN", ["--version"]),
    "codex": ("codex", "CODEX_BIN", ["--version"]),
    "agy": ("agy", "AGY_BIN", ["--version"]),
    "gemini": ("gemini", "GEMINI_BIN", ["--version"]),
    "gwscli": ("gwscli", "GWSCLI_BIN", ["version"]),
    "soffice": ("soffice", "SOFFICE_BIN", ["--version"]),
    "uv": ("uv", "UV_BIN", ["--version"]),
}
SOFFICE_EXTRA = ("/Applications/LibreOffice.app/Contents/MacOS/soffice", "/opt/homebrew/bin/soffice",
                 r"C:\Program Files\LibreOffice\program\soffice.exe")
GOOGLE_SOURCES = ("auto", "gwscli", "connectors")
KEYS = ("me", "data_dir", "backup_dir", "ignored_calendars", "llm_order", "google_source", "tech_stack", "port", "watch_folder",
        "hide_demo", "timezone", "atlassian")
RESTART_KEYS = ("data_dir", "port")
CACHE_S = 60
LOGIN_PREFIX = "https://accounts.google.com/"

_LOCK = threading.Lock()          # one config write at a time
_CACHE = {}                        # name -> (time, value)
_CACHE_LOCK = threading.Lock()
_GOOGLE = {"running": False}


# ---------- small helpers ----------
def _now_stamp():
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S")


def _cached(name, fn, ttl=CACHE_S, force=False):
    with _CACHE_LOCK:
        hit = _CACHE.get(name)
        if hit and not force and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _CACHE_LOCK:
        _CACHE[name] = (time.time(), val)
    return val


def _writable(path):
    """True when path (or, if it does not exist yet, its nearest existing parent) can be written."""
    p = os.path.abspath(os.path.expanduser(path or ""))
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return False
        p = parent
    return os.access(p, os.W_OK)


def _place(path):
    return {"path": path, "exists": os.path.exists(path), "writable": _writable(path)}


def read_config():
    """(dict, error). A missing file is {}; a file that is not a JSON object is an error (and is never replaced)."""
    try:
        with open(paths.CONFIG, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as ex:
        return None, f"{paths.CONFIG} could not be read ({ex}); fix or move it by hand, nothing was changed."
    if not isinstance(data, dict):
        return None, f"{paths.CONFIG} is not a JSON object; fix or move it by hand, nothing was changed."
    return data, None


def _backup_path():
    base = f"{paths.CONFIG}.bak-{_now_stamp()}"
    p, n = base, 2
    while os.path.exists(p):
        p, n = f"{base}_{n}", n + 1
    return p


def write_config(updates):
    """Merge updates into config.json (backup first, temp file + os.replace). Returns (merged, backup_path)."""
    with _LOCK:
        cur, err = read_config()
        if err:
            raise ValueError(err)
        merged = dict(cur)
        merged.update(updates)
        exists = os.path.exists(paths.CONFIG)
        if exists and merged == cur:
            return merged, None
        folder = os.path.dirname(os.path.abspath(paths.CONFIG))
        os.makedirs(folder, exist_ok=True)
        backup = None
        if exists:
            backup = _backup_path()
            with open(paths.CONFIG, "rb") as src:
                old = src.read()
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(old)
        fd, tmp = tempfile.mkstemp(prefix=".config.json.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            if exists:
                try:
                    os.chmod(tmp, os.stat(paths.CONFIG).st_mode & 0o777)
                except OSError:
                    pass
            os.replace(tmp, paths.CONFIG)
        except OSError as ex:  # the hidden temp file is left in place (nothing is ever deleted)
            raise OSError(f"{ex} (a partial copy may remain at {tmp})") from ex
        _apply_live(merged)
        return merged, backup


def _apply_live(cfg):
    """Let the running server see the new values where that is safe (no restart needed for these)."""
    mod = sys.modules.get("meetings.core.config")
    if mod is not None and isinstance(getattr(mod, "CFG", None), dict):
        mod.CFG.update(cfg)
        if not os.environ.get("MEETINGS_ME") and "me" in cfg:
            mod.ME = cfg.get("me") or ""
    llm = sys.modules.get("meetings.core.llm")
    if llm is not None and not os.environ.get("MEETINGS_LLM_ORDER") and cfg.get("llm_order"):
        llm.ORDER[:] = [p for p in str(cfg["llm_order"]).split(",") if p in PROVIDERS]
    bk = sys.modules.get("meetings.store.backup")
    if bk is not None:
        bk.DEST = bk._dest()   # a new backups folder is used from the next backup on


# ---------- validation ----------
CTRL = re.compile(r"[\x00-\x1f\x7f]")
TZ = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$")


def _text(v, name, maxlen, allow_empty=False):
    if not isinstance(v, str):
        raise ValueError(f"{name} must be text")
    v = v.strip()
    if not v and not allow_empty:
        raise ValueError(f"{name} can't be empty")
    if len(v) > maxlen:
        raise ValueError(f"{name} is too long (at most {maxlen} characters)")
    if CTRL.search(v):
        raise ValueError(f"{name} contains control characters")
    return v


def _folder(v, name, allow_empty=False):
    v = _text(v, name, 1024, allow_empty)
    if not v:
        return ""
    if not (os.path.isabs(v) or v == "~" or v.startswith("~/") or v.startswith("~\\")):
        raise ValueError(f"{name} must be a full path (starting with / or ~)")
    return v


def _list(v, name, max_items, maxlen):
    if isinstance(v, str):
        v = [x for x in re.split(r"[,\n]", v)]
    if not isinstance(v, list):
        raise ValueError(f"{name} must be a list")
    out = []
    for x in v:
        x = _text(x, name, maxlen, allow_empty=True)
        if x and x not in out:
            out.append(x)
    if len(out) > max_items:
        raise ValueError(f"{name}: at most {max_items} entries")
    return out


def _llm_order(v):
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError("llm_order must be a list of providers")
    items = [x.strip().lower() for x in v if x.strip()]
    if not items:
        raise ValueError("llm_order needs at least one provider")
    bad = [x for x in items if x not in PROVIDERS]
    if bad:
        raise ValueError(f"llm_order: unknown provider {', '.join(bad)} (known: {', '.join(PROVIDERS)})")
    if len(set(items)) != len(items):
        raise ValueError("llm_order lists a provider twice")
    return ",".join(items)


def _port(v):
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise ValueError("port must be a number")
    if isinstance(v, str):
        if not v.strip().isdigit():
            raise ValueError("port must be a number")
        v = int(v.strip())
    if not 1024 <= v <= 65535:
        raise ValueError("port must be between 1024 and 65535")
    return v


def _timezone(v):
    v = _text(v, "timezone", 64, allow_empty=True)
    if v and not TZ.match(v):
        raise ValueError("timezone must look like Europe/Paris")
    if v and _tz_database():
        try:
            import zoneinfo
            zoneinfo.ZoneInfo(v)
        except Exception:  # noqa: BLE001 - zoneinfo raises several kinds for an unknown name
            raise ValueError(f"unknown timezone {v}") from None
    return v   # no database to check against (Windows without tzdata): the Area/City shape is all we can check


def _tz_database():
    """True when Python can look up zone names. Windows has no zone database unless the tzdata package is
    installed (the app is standard library only), and then every name would look unknown."""
    try:
        import zoneinfo
        zoneinfo.ZoneInfo("UTC")
        return True
    except Exception:  # noqa: BLE001 - ImportError or ZoneInfoNotFoundError
        return False


def _hide_demo(v):
    if not isinstance(v, bool):
        raise ValueError("hide_demo must be true or false")
    return v


def _google_source(v):
    if v not in GOOGLE_SOURCES:
        raise ValueError(f"google_source must be one of {', '.join(GOOGLE_SOURCES)}")
    return v


def _atlassian(v):
    if v is None or v == {} or v == "":
        return {}
    if not isinstance(v, dict):
        raise ValueError("atlassian must be an object with site and cloud_id")
    site = str(v.get("site") or "").strip().rstrip("/")
    cid = str(v.get("cloud_id") or "").strip()
    if not site and not cid:
        return {}
    if site and not re.match(r"^https://[A-Za-z0-9._-]+$", site):
        raise ValueError("Site must be an https:// URL (e.g. https://your-team.atlassian.net)")
    if not cid or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", cid):
        raise ValueError("Cloud ID is required (UUID from your Atlassian site)")
    return {"site": site, "cloud_id": cid}


VALIDATORS = {
    "me": lambda v: _text(v, "Name", 120),
    "data_dir": lambda v: _folder(v, "Notes folder"),
    "backup_dir": lambda v: _folder(v, "Backups folder", allow_empty=True),
    "ignored_calendars": lambda v: _list(v, "ignored_calendars", 50, 200),
    "llm_order": _llm_order,
    "google_source": _google_source,
    "tech_stack": lambda v: _list(v, "tech_stack", 40, 80),
    "port": _port,
    "watch_folder": lambda v: _folder(v, "Drop folder", allow_empty=True),
    "hide_demo": _hide_demo,
    "timezone": _timezone,
    "atlassian": _atlassian,
}
assert set(VALIDATORS) == set(KEYS)


def validate(body):
    """(clean, errors): only whitelisted keys; any unknown key or bad value is an error and nothing is saved."""
    clean, errors = {}, {}
    if not isinstance(body, dict):
        return {}, {"_": "expected a JSON object"}
    for k, v in body.items():
        if k not in VALIDATORS:
            errors[k] = "not a setting this page can change"
            continue
        try:
            clean[k] = VALIDATORS[k](v)
        except ValueError as ex:
            errors[k] = str(ex)
    if not clean and not errors:
        errors["_"] = "nothing to save"
    return clean, errors


# ---------- detection ----------
def _find(cmd, env):
    exe = paths.which(cmd, env)
    if not exe and cmd == "soffice":
        exe = paths.which("libreoffice") or next((p for p in SOFFICE_EXTRA if os.access(p, os.X_OK)), "")
    return exe


def _version(exe, args):
    try:
        r = subprocess.run(compat.argv([exe, *args]), capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return None, str(ex)[:200]
    text = (r.stdout or r.stderr or "").strip()
    line = next((x.strip() for x in text.splitlines() if x.strip()), "")
    if r.returncode != 0:
        return None, (line or f"exit {r.returncode}")[:200]
    m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-+.\w]*)?", line)
    return (m.group(0) if m else line[:60]) or None, None


def tool_info(name):
    cmd, env, args = TOOLS[name]
    exe = _find(cmd, env)
    if not exe:
        return {"installed": False, "path": None, "version": None}
    ver, err = _version(exe, args)
    out = {"installed": True, "path": exe, "version": ver}
    if err:
        out["error"] = err
    return out


def tools(force=False):
    import concurrent.futures as cf

    def scan():
        with cf.ThreadPoolExecutor(len(TOOLS)) as ex:
            return dict(zip(TOOLS, ex.map(tool_info, TOOLS)))
    return _cached("tools", scan, force=force)


def anarlog():
    if paths.PLATFORM != "mac":
        return {"supported": False, "detected": False, "db": None}
    try:
        from meetings.sources import anarlog
        db = anarlog.DB
    except Exception:  # noqa: BLE001 - fall back to anarlog.py's default location
        db = os.path.expanduser(os.environ.get("ANARLOG_DB", "~/Library/Application Support/anarlog/app.db"))
    app = os.path.isdir("/Applications/Anarlog.app")
    return {"supported": True, "detected": os.path.exists(db) or app, "db": db, "db_exists": os.path.exists(db),
            "app": app}


def _google_check():
    try:
        from meetings.google import workspace
        st = workspace.status()
        val = {"ok": True, "status": st}
    except Exception as ex:  # noqa: BLE001 - a broken check must not break the setup page
        val = {"ok": False, "error": str(ex)[:300]}
    with _CACHE_LOCK:
        _CACHE["google"] = (time.time(), val)
        _GOOGLE["running"] = False


def google(force=False):
    """The gwscli + connectors check takes 10-15 s: it runs in the background, cached 60 s. Never signs in."""
    with _CACHE_LOCK:
        hit = _CACHE.get("google")
        fresh = hit and time.time() - hit[0] < CACHE_S and not force
        start = not fresh and not _GOOGLE["running"]
        if start:
            _GOOGLE["running"] = True
    if start:
        threading.Thread(target=_google_check, daemon=True).start()
    val = dict(hit[1]) if hit else {}
    if hit:
        val["checked_at"] = dt.datetime.fromtimestamp(hit[0]).astimezone().isoformat(timespec="seconds")
    val["checking"] = _GOOGLE["running"]
    return _google_brief(val)


def _google_brief(val):
    """Only what the page shows: gwscli installed/signed in/account, connectors per service, source."""
    st = val.pop("status", None)
    if st:
        g, c = st.get("gwscli") or {}, st.get("connectors") or {}
        val.update(source=st.get("source"),
                   gwscli={k: g.get(k) for k in ("installed", "version", "signed_in", "account", "name", "fix")},
                   connectors={"installed": c.get("installed"), "error": c.get("error"), "fix": c.get("fix"),
                               "services": {k: bool(v.get("ok")) for k, v in (c.get("services") or {}).items()}},
                   summary=st.get("summary") or [])
    return val


def demo(force=False):
    script = os.path.join(HERE, "src", "meetings", "sources", "demo.py")
    if not os.path.exists(script):
        return {"available": False, "loaded": None}

    def check():
        try:
            r = subprocess.run([*scripts.cmd("demo.py"), "status"], capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL, cwd=HERE)
        except (OSError, subprocess.TimeoutExpired) as ex:
            return {"available": True, "loaded": None, "error": str(ex)[:200]}
        out = {"available": True, "loaded": None}
        try:
            data = json.loads(r.stdout or "null")
        except ValueError:
            data = None
        if isinstance(data, dict):
            out["loaded"] = bool(data.get("loaded", data.get("present", data.get("count"))))
            out["detail"] = data
        else:
            text = (r.stdout or r.stderr or "").strip()
            out["text"] = text[:300]
            if r.returncode == 0 and text:
                low = text.lower()
                out["loaded"] = not re.search(r"\b(not loaded|no demo|absent|none)\b", low)
        if r.returncode != 0:
            out["error"] = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[-300:]
        return out
    return _cached("demo", check, ttl=10, force=force)


def local_timezone():
    """This computer's zone as an IANA name (Europe/Paris) when it can be known here; '' otherwise. On Windows the
    system only has its own names ("Arab Standard Time"), so '' and the setup page uses the browser's zone."""
    if os.name == "nt":
        return os.environ.get("TZ", "") if TZ.match(os.environ.get("TZ", "")) else ""
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return os.environ.get("TZ") or dt.datetime.now().astimezone().tzname() or ""


def watch_folder(cfg):
    return os.path.abspath(os.path.expanduser(cfg.get("watch_folder") or os.path.join(paths.NOTES, "Drop")))


def public_config(cfg):
    out = {k: cfg.get(k) for k in KEYS if k in cfg}
    for k in ("setup_done",):
        out[k] = bool(cfg.get(k))
    return out


def status(query=None):
    q = query or {}
    force = str(q.get("refresh", "")) in ("1", "true")
    cfg, err = read_config()
    cfg = cfg or {}
    defaults = {"data_dir": os.path.join(paths.HOME, "Documents", "Meetings"), "llm_order": "claude,antigravity,codex",
                "google_source": "auto", "port": 8765}
    return {
        "platform": paths.PLATFORM,
        "os": f"{platform.system()} {platform.release()}".strip(),
        "python": platform.python_version(),
        "python_ok": sys.version_info >= (3, 12),
        "app_home": _place(paths.APP_HOME),
        "version": paths.app_version(),
        "notes": _place(paths.NOTES),
        "backups": _place(__import__("meetings.store.backup", fromlist=["_"]).DEST),
        "config": dict(_place(paths.CONFIG), error=err),
        "configured": bool(cfg.get("me")) and os.path.exists(paths.CONFIG),
        "setup_done": bool(cfg.get("setup_done")),
        "settings": public_config(cfg),
        "defaults": defaults,
        "timezone": cfg.get("timezone") or local_timezone(),
        "tools": tools(force),
        "anarlog": anarlog(),
        "google": google(force) if str(q.get("google", "1")) != "0" else None,
        "demo": dict(demo(force), hidden=bool(cfg.get("hide_demo"))),
        "watch_folder": _place(watch_folder(cfg)),
        "providers": list(PROVIDERS),
        "api_keys": api_keys(),
        "logs": paths.LOGS,
        "port": cfg.get("port") or 8765,
    }


# ---------- actions ----------
def save_config(body):
    clean, errors = validate(body)
    if errors:
        return 400, {"ok": False, "errors": errors}
    cur, err = read_config()
    if err:
        return 409, {"ok": False, "errors": {"_": err}}
    restart = any(k in clean and clean[k] != cur.get(k) for k in RESTART_KEYS)
    try:
        merged, backup = write_config(clean)
    except (OSError, ValueError) as ex:
        return 500, {"ok": False, "errors": {"_": f"Could not save: {ex}"}}
    return 200, {"ok": True, "saved": sorted(clean), "restart_required": restart, "backup": backup,
                 "settings": public_config(merged), "config_path": paths.CONFIG}


def demo_action(body):
    action = (body or {}).get("action")
    if action in ("hide", "show"):
        code, res = save_config({"hide_demo": action == "hide"})
        return code, dict(res, demo=dict(demo(), hidden=action == "hide"))
    if action != "load":
        return 400, {"ok": False, "error": "action must be load, hide or show"}
    script = os.path.join(HERE, "src", "meetings", "sources", "demo.py")
    if not os.path.exists(script):
        return 501, {"ok": False, "error": "Demo meetings are not part of this copy (meetings/sources/demo.py is missing)."}
    try:
        r = subprocess.run([*scripts.cmd("demo.py"), "load"], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL, cwd=HERE)
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "error": "Loading the demo took more than 60 seconds."}
    except OSError as ex:
        return 500, {"ok": False, "error": str(ex)[:300]}
    text = (r.stdout or "").strip()[-600:]
    if r.returncode != 0:
        return 500, {"ok": False, "error": ((r.stderr or "").strip() or text or f"exit {r.returncode}")[-600:]}
    return 200, {"ok": True, "output": text, "demo": dict(demo(force=True), hidden=bool((read_config()[0] or {}).get("hide_demo")))}


def _login_view(st):
    st = dict(st or {})
    if st.get("url") and not str(st["url"]).startswith(LOGIN_PREFIX):
        st["url"] = None  # only ever hand a Google sign-in page to the browser
    return st


def google_login(body=None):
    from meetings.google import workspace
    if (body or {}).get("cancel"):
        return 200, _login_view(workspace.login_cancel())

    def done(what, val):
        if what == "end":
            google(force=True)
    return 200, _login_view(workspace.login_start(on_done=done))


def api_keys():
    """Bring-your-own-key providers as the page may see them (masked keys only)."""
    from meetings.core import keys
    return {p: keys.masked(p) for p in API_PROVIDERS}


def _real_test(provider, res):
    """A tiny real request (costs a few tokens; only on an explicit click)."""
    from meetings.core import llm
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    t0 = time.time()
    try:
        data, used = llm.run_json('This is a connection test. Return {"ok": true}.', schema, timeout=60, order=[provider])
    except Exception as ex:  # noqa: BLE001 - report any provider failure to the page
        from meetings.core import failures
        p = failures.explain(str(ex), provider)
        if p["kind"] == "limit":
            llm._mark_limited(provider, str(ex))   # don't keep trying it until it resets
            _CACHE.pop("accounts", None)
        return dict(res, ok=False, mode="request", error=p["title"], problem=p, seconds=round(time.time() - t0, 1))
    return dict(res, ok=data.get("ok") is True, mode="request", provider_used=used, answer=data,
                seconds=round(time.time() - t0, 1))


def ai_key(body):
    """Save, change the model of, test or remove a bring-your-own API key.
    {provider, key?, model?, clear?: true, test?: true}. A new key is tested BEFORE it is saved: a key that doesn't
    work is never stored. A saved key is added to the end of the AI order if it isn't in it yet."""
    from meetings.core import keys, llm
    provider, key, model = body.get("provider"), body.get("key"), body.get("model")
    err = keys.check(provider, key if key is not None else None, model if model is not None else None)
    if err:
        return 400, {"ok": False, "error": err}
    if body.get("clear") is True:
        return 200, {"ok": True, "key": keys.save(provider, clear=True)}
    if key is None and not keys.has(provider):
        return 400, {"ok": False, "error": "Paste the API key first."}
    res = {"provider": provider}
    if key is not None or body.get("test") is True:
        override = {"key": key.strip() if key else None, "model": model.strip() if model else None}
        llm.KEY_OVERRIDE[provider] = override
        try:
            res = _real_test(provider, res)
        finally:
            llm.KEY_OVERRIDE.pop(provider, None)
        if not res.get("ok"):
            return 200, dict(res, saved=False, key=keys.masked(provider))
    saved = keys.save(provider, key=key, model=model)
    cfg = read_config()[0] or {}
    order = [x for x in str(cfg.get("llm_order") or "claude,antigravity,codex").split(",") if x in PROVIDERS]
    if provider not in order:
        write_config({"llm_order": ",".join(order + [provider])})
        _apply_live(read_config()[0] or {})
    return 200, dict(res, ok=True, saved=True, key=saved, llm_order=(read_config()[0] or {}).get("llm_order"))


def test_ai(body):
    provider = (body or {}).get("provider")
    if provider not in PROVIDERS:
        return 400, {"ok": False, "error": f"provider must be one of {', '.join(PROVIDERS)}"}
    if provider in API_PROVIDERS:   # nothing to install: a key or not
        from meetings.core import keys
        res = {"provider": provider, "installed": keys.has(provider), "key": keys.masked(provider)}
        if not res["installed"]:
            return 200, dict(res, ok=False, error="No API key yet")
        if (body or {}).get("real") is not True:
            return 200, dict(res, ok=True, mode="key")
        return 200, _real_test(provider, res)
    cmd, env = PROVIDER_BIN[provider]
    exe = paths.which(cmd, env)
    if not exe:
        return 200, {"ok": False, "provider": provider, "installed": False, "error": f"{cmd} is not installed"}
    ver, err = _version(exe, ["--version"])
    res = {"provider": provider, "installed": True, "path": exe, "version": ver}
    if err:
        return 200, dict(res, ok=False, error=err)
    if (body or {}).get("real") is not True:
        return 200, dict(res, ok=True, mode="version")
    return 200, _real_test(provider, res)


def finish(_body=None):
    cfg = read_config()[0] or {}
    if not str(cfg.get("me") or "").strip():
        return 400, {"ok": False, "error": "Enter your name on step 2 before finishing setup.", "step": "you"}
    code, res = save_config_raw({"setup_done": True})
    if code != 200:
        return code, res
    port = os.environ.get("MEETING_DASH_PORT") or cfg.get("port") or 8765
    return 200, {"ok": True, "url": "/", "dashboard": f"http://localhost:{port}/"}


def save_config_raw(updates):
    """For keys the page may not set directly (setup_done)."""
    try:
        write_config(updates)
    except (OSError, ValueError) as ex:
        return 500, {"ok": False, "errors": {"_": f"Could not save: {ex}"}}
    return 200, {"ok": True}


# ---------- accounts: install + sign in for each tool (cli_login.py) ----------
SIGNIN_HOSTS = {"claude": ("claude.ai", "console.anthropic.com", "platform.claude.com", "claude.com"),
                "codex": ("auth.openai.com", "chatgpt.com", "platform.openai.com")}


def accounts(force=False):
    """Every tool the app can use: installed? signed in? how to install it on this system."""
    import concurrent.futures as cf
    from meetings.web import cli_login

    def scan():
        with cf.ThreadPoolExecutor(3) as ex:
            got = dict(zip(("claude", "codex"), ex.map(cli_login.status, ("claude", "codex"))))
        t = tools(force)
        g = (google() or {}).get("gwscli") or {}
        got["gwscli"] = {"installed": bool(t.get("gwscli", {}).get("installed")), "signed_in": bool(g.get("signed_in")),
                         "detail": "", "version": t.get("gwscli", {}).get("version"), **cli_login.install_commands("gwscli")}
        got["agy"] = {"installed": bool(t.get("agy", {}).get("installed")), "signed_in": None,
                      "detail": "Signs in the first time you run agy in a terminal.",
                      "version": t.get("agy", {}).get("version"), **cli_login.install_commands("agy")}
        for k in ("claude", "codex"):
            got[k]["version"] = t.get(k, {}).get("version")
            got[k].pop("path", None)
        try:   # tools paused after a usage limit, and until when (llm.py)
            from meetings.core import llm
            lim = llm.limited_until()
            for prov, key in (("antigravity", "agy"), ("codex", "codex"), ("claude", "claude")):
                if prov in lim:
                    got[key]["limited_until"] = lim[prov].isoformat(timespec="minutes")
            got["limits"] = {p: lim[p].isoformat(timespec="minutes") for p in API_PROVIDERS if p in lim}
        except Exception:
            pass
        got["platform"] = paths.PLATFORM
        return got
    return _cached("accounts", scan, ttl=30, force=force)


def _signin_view(tool, st):
    from urllib.parse import urlparse
    st = dict(st or {})
    u = urlparse(st.get("url") or "")
    host = (u.hostname or "").lower()
    if st.get("url") and not (u.scheme == "https" and any(host == h or host.endswith("." + h) for h in SIGNIN_HOSTS.get(tool, ()))):
        st["url"] = None   # only ever hand the tool's own sign-in page to the browser
    return st


def signin(body):
    """{tool: claude|codex, action: start|send|cancel, text}"""
    from meetings.web import cli_login
    tool, action = body.get("tool"), body.get("action", "start")
    if tool not in cli_login.TOOLS:
        return 400, {"error": "Choose claude or codex."}
    try:
        if action == "start":
            st = cli_login.start(tool)
        elif action == "send":
            st = cli_login.send(tool, body.get("text", ""))
        elif action == "cancel":
            st = cli_login.cancel(tool)
        else:
            return 400, {"error": "unknown action"}
    except ValueError as ex:
        return 409, {"error": str(ex)}
    _CACHE.pop("accounts", None)
    return 200, _signin_view(tool, st)


def google_client(body):
    """Your own Google OAuth client (the JSON downloaded from Google Cloud): saved privately in the app folder, then
    handed to gwscli (`gwscli auth setup --oauth_client_file=...`). The old file is never overwritten."""
    raw = body.get("json")
    if not isinstance(raw, str) or len(raw) > 20000:
        return 400, {"error": "Choose the client JSON file you downloaded from Google Cloud."}
    try:
        d = json.loads(raw)
        c = d.get("installed") or d.get("web") or {}
        ok = str(c.get("client_id", "")).endswith(".apps.googleusercontent.com") and c.get("client_secret")
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        return 400, {"error": "That isn't a Google OAuth client file (it needs client_id and client_secret). "
                              "Download it from APIs & Services → Credentials → your Desktop client → Download JSON."}
    if "installed" not in d:
        return 400, {"error": "This is a Web client. Create an OAuth client of type Desktop app instead."}
    exe = paths.which("gwscli", "GWSCLI_BIN")
    if not exe:
        return 409, {"error": "Install gwscli first (step 1)."}
    folder = os.path.join(paths.APP_HOME, "google")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"oauth-client-{_now_stamp()}.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # private to you; never replaces a file
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(raw)
    try:
        r = subprocess.run(compat.argv([exe, "auth", "setup", f"--oauth_client_file={path}"]), capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as ex:
        return 500, {"error": str(ex)[:300]}
    if r.returncode != 0:
        return 400, {"error": ((r.stderr or r.stdout).strip().splitlines() or ["gwscli auth setup failed"])[-1][:300]}
    _CACHE.pop("accounts", None)
    return 200, {"ok": True, "saved": path}


# ---------- restore from a backup (backup.py) ----------
def backups_found():
    from meetings.store import backup
    return {"folder": backup.DEST, "backups": [{k: r.get(k) for k in ("path", "file", "folder", "created", "bytes", "host", "counts", "error")}
                                               for r in backup.find_backups()[:20]]}


def restore(body):
    """{path}: a backup this page listed, or the full path of any backup file. Adds only what is missing here."""
    from meetings.store import backup
    path = str(body.get("path") or "").strip()
    if not path:
        return 400, {"error": "Choose a backup, or paste the full path of a backup file (.tar.gz)."}
    if len(path) > 2048 or CTRL.search(path):
        return 400, {"error": "That doesn't look like a file path."}
    r = backup.restore(path)
    if not r.get("ok"):
        return 400, {"error": r.get("error") or "Restore failed."}
    cfg, _err = read_config()
    if cfg:
        _apply_live(cfg)
    _CACHE.clear()
    return 200, {k: r.get(k) for k in ("ok", "file", "path", "summary", "settings_added")} | {
        "added": len(r.get("added_files") or []), "kept": len(r.get("kept_local") or [])}


# ---------- routing (server.py calls these) ----------
FIND_NOTES_PATH = "/api/setup/find-notes"
_FIND_LOCK = threading.Lock()
_FIND_PROGRESS = {"state": "idle"}


def _find_notes_status(prefs):
    from meetings.sources import find_notes
    rows = [row for row in find_notes.last_scan()
            if any(find_notes.contains(folder, row["path"]) for folder in prefs["folders"])]
    return {**_FIND_PROGRESS, "candidates": rows, "folders": prefs["folders"],
            "default_folders": find_notes.default_folders(), "prompt": prefs["prompt"]}


def _find_notes_list(value, name, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"{name} must be a list with at most {limit} entries")
    for item in value:
        if not isinstance(item, str) or not item or len(item) > 4096 or CTRL.search(item):
            raise ValueError(f"{name} contains an invalid entry")
        item.encode("utf-8")  # reject lone surrogates in JSON input
    return list(dict.fromkeys(value))


def _start_find_notes(folders, check_date=""):
    from meetings.sources import find_notes
    _FIND_PROGRESS.clear()
    _FIND_PROGRESS.update(state="scanning", check_date=check_date)

    def run():
        progress = {"state": "done"}
        try:
            find_notes.scan(folders)
        except Exception:  # a failed scan must release the progress indicator
            progress = {"state": "error", "error": "Could not finish looking for notes."}
        with _FIND_LOCK:
            _FIND_PROGRESS.update(progress)

    threading.Thread(target=run, daemon=True, name="find-notes").start()


def find_notes_action(body, queue_imports=None):
    from meetings.sources import find_notes
    action = body.get("action")
    fields = {"scan": "folders", "import": "paths", "dismiss": "ids", "prompt": "value", "check": None}
    if not isinstance(action, str) or action not in fields or set(body) - {"action", fields[action]}:
        return 400, {"error": "Invalid find-notes action or fields."}
    with _FIND_LOCK:
        try:
            prefs = find_notes.preferences()
            if action == "prompt":
                value = body.get("value")
                if value not in ("on", "off"):
                    raise ValueError("Prompt must be on or off")
                find_notes.remember("prompt", value=value)
                return 200, {"prompt": value}
            if action == "check":
                today = dt.date.today().isoformat()
                if (prefs["prompt"] != "on" or not prefs["folders"] or prefs["checked"] == today
                        or _FIND_PROGRESS["state"] == "scanning"):
                    return 200, {"started": False}
                find_notes.remember("check", date=today)
                _start_find_notes(prefs["folders"], check_date=today)
                return 202, {"started": True, "state": "scanning"}
            if _FIND_PROGRESS["state"] == "scanning":
                return 409, {"error": "A scan is already running."}
            if action == "scan":
                folders = _find_notes_list(body.get("folders", find_notes.default_folders()), "Folders", 16)
                if not all(find_notes.valid_folder(folder) for folder in folders):
                    raise ValueError("Choose absolute folders outside the notes, drop and system folders")
                find_notes.remember("folders", folders=folders)
                _start_find_notes(folders)
                return 202, {"state": "scanning", "folders": folders}
            status = _find_notes_status(prefs)
            if action == "dismiss":
                ids = _find_notes_list(body.get("ids"), "IDs", find_notes.LIMIT)
                if not ids or set(ids) - {row["id"] for row in status["candidates"]}:
                    raise ValueError("Choose notes from the last scan")
                for nid in ids:
                    find_notes.remember("dismiss", id=nid)
                return 200, _find_notes_status(prefs)
            selected = _find_notes_list(body.get("paths"), "Paths", find_notes.LIMIT)
            if (not selected or not all(map(os.path.isabs, selected))
                    or set(selected) - {row["path"] for row in status["candidates"]}):
                raise ValueError("Choose absolute paths from the last scan in allowed folders")
            imported, errors = find_notes.import_selected(selected)
            ids = [nid for _, _, nid in imported]
            result = {"imported": ids, "errors": [{"path": path, "error": error} for path, error in errors]}
            if ids:
                try:
                    if queue_imports is None:
                        from meetings.core import taskq
                        taskq.after_meetings(ids, "notes from other recorders", server_running=True)
                    else:
                        queue_imports(ids)
                except (OSError, ValueError, RuntimeError):
                    result["warning"] = "The notes were imported. Follow-up jobs could not be queued."
            return 200, _find_notes_status(prefs) | result
        except ValueError as ex:
            return 400, {"error": str(ex)}
        except OSError:
            return 500, {"error": "Could not save the notes or scan settings."}


def get(path, query=None):
    q = {k: (v[0] if isinstance(v, list) and v else v) for k, v in (query or {}).items()}
    if path == "/api/setup/status":
        return 200, status(q)
    if path == FIND_NOTES_PATH:
        from meetings.sources import find_notes
        with _FIND_LOCK:
            return 200, _find_notes_status(find_notes.preferences())
    if path == "/api/setup/google-login":
        from meetings.google import workspace
        return 200, _login_view(workspace.login_state())
    if path == "/api/setup/google":
        return 200, google(str(q.get("refresh", "")) in ("1", "true"))
    if path == "/api/setup/backups":
        return 200, backups_found()
    if path == "/api/setup/accounts":
        return 200, accounts(str(q.get("refresh", "")) in ("1", "true"))
    if path == "/api/setup/signin":
        from meetings.web import cli_login
        tool = q.get("tool")
        if tool not in cli_login.TOOLS:
            return 400, {"error": "Choose claude or codex."}
        return 200, _signin_view(tool, cli_login.state(tool))
    return 404, {"error": "not found"}


def post(path, body=None, *, queue_imports=None):
    body = body if isinstance(body, dict) else {}
    if path == FIND_NOTES_PATH:
        return find_notes_action(body, queue_imports)
    routes = {"/api/setup/config": save_config, "/api/setup/demo": demo_action, "/api/setup/google-login": google_login,
              "/api/setup/test-ai": test_ai, "/api/setup/finish": finish, "/api/setup/signin": signin,
              "/api/setup/google-client": google_client, "/api/setup/restore": restore, "/api/setup/ai-key": ai_key}
    fn = routes.get(path)
    if not fn:
        return 404, {"error": "not found"}
    return fn(body)


if __name__ == "__main__":
    print(json.dumps(status({"google": "0"}), indent=1, ensure_ascii=False))
