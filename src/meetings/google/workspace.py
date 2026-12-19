#!/usr/bin/env python3
"""Google Workspace access: the Workspace CLI (`gwscli`, direct) and the claude.ai connectors (through Claude Code).

- run()        one READ-ONLY gwscli call -> (kind, data); kind: ok | approval | auth | missing | error
- catalog()    the read-only gwscli actions as MCP tools (used by gws_mcp.py, cached per gwscli version)
- route()      what a Claude job gets for the Google connector tools it asks for (gwscli first, connectors as fallback)
- status()     health of both sources, per service, for Settings (gwscli probes + `claude mcp list`)

Source order comes from config.json "google_source" (or MEETINGS_GOOGLE_SOURCE):
  auto (default)  gwscli tools first, the claude.ai connector for the same call if gwscli fails or needs approval
  gwscli          gwscli only            connectors      claude.ai connectors only (the old behaviour)

Only read actions are ever exposed. Gmail may answer a read of an EXTERNAL sender's mail with an approval prompt
("This agent wants to read ... Allow once / Don't allow"): that is the user's decision, never ours. We never answer it
(stdin is closed, so the CLI fails fast) and report kind "approval"; in auto mode the connector is used instead.
"""
import concurrent.futures as cf
import contextlib
import datetime as dt
import json
import time
import os
import re
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import compat, paths  # noqa: E402
from meetings.core import usage  # noqa: E402
from meetings.core import config  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.core import scripts  # noqa: E402

CACHE = paths.CACHE
EVENTS = os.path.join(digest.ROOT, "Digests", "state", "google.jsonl")  # append-only: recent gwscli trouble

# The only gwscli actions anything here may call. Everything that writes, sends, shares, trashes or labels is absent.
READ = {
    "gmail": ["search_threads", "get_thread", "get_message", "list_labels"],
    "calendar": ["list_events", "search_events", "get_event", "list_calendars", "suggest_time"],
    "drive": ["search_files", "read_file_content", "get_file_metadata", "list_recent_files", "list_shared_drives",
              "get_shared_drive_metadata", "list_file_revisions", "download_file_content"],
    "docs": ["read_doc"],
    "sheets": ["get_spreadsheet", "get_values"],
    "slides": ["read_presentation", "read_slide_page", "read_slide_page_thumbnail"],
    "chat": ["search_messages", "list_messages", "search_conversations", "list_memberships"],
    "people": ["get_user_profile", "search_directory_people", "search_contacts"],
    "tasks": ["list_task_lists", "list_tasks", "get_task"],
}
# claude.ai connector name -> gwscli service (connector tools are mcp__claude_ai_<Name>__<action>)
CONNECTORS = {"Gmail": "gmail", "Google_Calendar": "calendar", "Google_Drive": "drive", "Google_Docs": "docs",
              "Google_Sheets": "sheets", "Google_Slides": "slides"}
LABELS = {"gmail": "Gmail", "calendar": "Calendar", "drive": "Drive", "docs": "Docs", "sheets": "Sheets",
          "slides": "Slides", "chat": "Chat", "people": "People", "tasks": "Tasks"}
SERVER = "gws"  # MCP server name in Claude jobs: tools are mcp__gws__<service>_<action>


def binary():
    for p in (paths.which("gwscli", "GWSCLI_BIN"),):
        if p and os.access(p, os.X_OK):
            return p
    return None


def source():
    s = (os.environ.get("MEETINGS_GOOGLE_SOURCE") or config.load().get("google_source") or "auto").strip().lower()
    return s if s in ("auto", "gwscli", "connectors") else "auto"


# ---------- one call ----------
def args_to_argv(args):
    """MCP-style arguments -> gwscli flags. Lists repeat the flag; dicts become JSON strings; bools are --k=true/false."""
    argv = []
    for k, v in (args or {}).items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,60}", str(k)) or v is None:
            continue
        if isinstance(v, bool):
            argv.append(f"--{k}={'true' if v else 'false'}")
        elif isinstance(v, (list, tuple)):
            argv += [x for item in v for x in (f"--{k}", item if isinstance(item, str) else json.dumps(item))]
        elif isinstance(v, dict):
            argv += [f"--{k}", json.dumps(v)]
        else:
            argv += [f"--{k}", str(v)]
    return argv


def classify(code, out, err):
    """(kind, message) for a finished gwscli call."""
    text = f"{out}\n{err}"
    if re.search(r"wants to read .* Do you want to allow|confirmation required via stdin|ALLOW_ONCE", text, re.S):
        m = re.search(r'wants to read \*\*"?(.*?)"?\*\*', text)
        return "approval", ("Google asks you to approve reading " + (f'"{m.group(1)}"' if m else "this item") +
                            " (an external sender). Background jobs can't approve it.")
    # a successful call's output is data (a space name, a timestamp like ...914018Z): only errors are checked for auth
    if re.search(r"unauthenticated|invalid_grant|not (logged|signed) in|auth login|\b401\b|token (has )?expired|"
                 r"insufficient.?scope|PERMISSION_DENIED.*scope", text if code != 0 else err, re.I):
        return "auth", (err or out).strip()[:300] or "not signed in"
    if code != 0:
        return "error", (err or out).strip()[:300] or f"exit {code}"
    return "ok", ""


def run(service, action, args=None, timeout=120):
    """One read-only gwscli call. Returns (kind, data_or_message). Never prompts: stdin is closed."""
    with usage.measure("gws", "gwscli", f"{service}.{action}") as event:
        kind, result = _read(service, action, args, timeout, event)
        event.update(status=kind, error=result if kind != "ok" else "")
        return kind, result


def _read(service, action, args, timeout, event):
    if action not in READ.get(service, ()):
        return "error", f"{service} {action} is not a read action"
    exe = binary()
    if not exe:
        return "missing", "gwscli is not installed"
    try:
        r = subprocess.run(compat.argv([exe, service, action, *args_to_argv(args)]), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "error", f"timed out after {timeout}s"
    except OSError as ex:
        return "missing", str(ex)
    event["out_chars"] = len(r.stdout)
    kind, msg = classify(r.returncode, r.stdout, r.stderr)
    if kind != "ok":
        return kind, msg
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return "ok", r.stdout
    if isinstance(data, dict) and data.get("isError"):
        text = " ".join(c.get("text", "") for c in data.get("content") or [] if isinstance(c, dict))
        kind, msg = classify(1, text, "")
        return kind, msg or text[:300] or "error"
    return "ok", data


def direct(service, action, args=None, timeout=120):
    """A read for code that needs no AI: the data, or None when gwscli is off/unavailable (caller falls back)."""
    if source() == "connectors" or not binary():
        return None
    kind, data = run(service, action, args, timeout=timeout)
    if kind != "ok":
        note(service, action, kind, data)
        return None
    return data


def note(service, action, kind, msg):
    """Append a gwscli problem to Digests/state/google.jsonl (Settings shows the recent ones)."""
    try:
        os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
        rec = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "service": service,
               "action": action, "kind": kind, "error": str(msg)[:300]}
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def recent_events(hours=48, limit=200):
    cut = dt.datetime.now().astimezone() - dt.timedelta(hours=hours)
    out = []
    try:
        with open(EVENTS, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
            if dt.datetime.fromisoformat(e["at"]) >= cut:
                out.append(e)
        except (ValueError, KeyError, TypeError):
            continue
    return out


# ---------- tool catalog (from `gwscli <service> <action> --help`) ----------
FLAG = re.compile(r"^\s+--(\w+)(?: (\w+))?\s{2,}(.*)$")


def parse_help(text):
    """MCP input schema from a gwscli --help text (flags section only; global/meta flags skipped)."""
    props, required, cur = {}, [], None
    body = text.split("Global Flags:")[0]
    desc = body.split("\nUsage:")[0].strip()
    for line in body.split("Flags:", 1)[-1].splitlines():
        m = FLAG.match(line)
        if m:
            name, typ, d = m.groups()
            if name in ("schema", "show-scopes", "help", "oauth_token"):
                cur = None
                continue
            t = {"int": "integer", "stringArray": "array", "float": "number", "bool": "boolean", None: "boolean"}.get(typ, "string")
            cur = props[name] = {"type": t, "description": d.strip()}
            if t == "array":
                cur["items"] = {"type": "string"}
            if d.strip().startswith("Required"):
                required.append(name)
        elif cur is not None and line.strip():
            cur["description"] += " " + line.strip()
    for p in props.values():
        p["description"] = p["description"][:1500]
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return desc[:2000], schema


def _probe_cli(name, cmd, timeout, connector=False):
    kind, provider = ("tool", "claude") if connector else ("gws", "gwscli")
    with usage.measure(kind, provider, name) as event:
        r = subprocess.run(compat.argv(cmd), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           **({"cwd": compat.TMP} if connector else {}))
        event.update(status="error" if r.returncode else "ok", out_chars=len(r.stdout),
                     error=f"exit {r.returncode}" if r.returncode else "")
        return r


def version():
    exe = binary()
    if not exe:
        return None
    try:
        r = _probe_cli("cli.version", [exe, "version"], 20)
        m = re.search(r"version\s+(\S+)", r.stdout)
        return m.group(1) if m else (r.stdout.strip()[:40] or None)
    except (OSError, subprocess.TimeoutExpired):
        return None


_CAT_LOCK = threading.Lock()


def catalog():
    """[{name, description, inputSchema}] for every READ action, cached per gwscli version (help text = live schema)."""
    exe, ver = binary(), version()
    if not exe or not ver:
        return []
    path = os.path.join(CACHE, f"gwscli-tools-{re.sub(r'[^0-9A-Za-z.]', '_', ver)}.json")
    with _CAT_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass

        def one(sa):
            s, a = sa
            try:
                r = _probe_cli(f"{s}.{a} --help", [exe, s, a, "--help"], 60)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if r.returncode != 0 or "Usage:" not in r.stdout:
                return None
            desc, schema = parse_help(r.stdout)
            return {"name": f"{s}_{a}", "description": f"[Google {LABELS[s]}, read-only] {desc}", "inputSchema": schema}

        with cf.ThreadPoolExecutor(8) as ex:
            tools = [t for t in ex.map(one, [(s, a) for s, acts in READ.items() for a in acts]) if t]
        if tools:
            os.makedirs(CACHE, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(tools, f, ensure_ascii=False)
            os.replace(tmp, path)  # a cache file of our own, rebuilt per gwscli version
        return tools


# ---------- routing for Claude jobs ----------
def split_tool(name):
    """mcp__claude_ai_Gmail__get_thread -> ("gmail", "get_thread"), else None."""
    m = re.fullmatch(r"mcp__claude_ai_(\w+?)__(\w+)", name or "")
    if not m or m.group(1) not in CONNECTORS:
        return None
    s, a = CONNECTORS[m.group(1)], m.group(2)
    return (s, a) if a in READ.get(s, ()) else None


def route(tools, healthy=None):
    """For the connector tools a Claude job asks for: (allowed_tools, gws_allow, prompt_note).
    gws_allow = the gwscli tools to serve (empty = none, the job runs exactly as before)."""
    tools = list(tools or ())
    every = {f"{s}_{a}" for s, acts in READ.items() for a in acts}
    direct = {t[len(f"mcp__{SERVER}__"):] for t in tools if t.startswith(f"mcp__{SERVER}__")} & every  # gwscli-only (Chat…)
    tools = [t for t in tools if not t.startswith(f"mcp__{SERVER}__")]
    pairs = [p for p in (split_tool(t) for t in tools) if p]
    mode = source()
    if not (pairs or direct) or mode == "connectors":
        return tools, [], ""
    ok = (binary() is not None) if healthy is None else healthy
    if not ok:
        if mode == "gwscli":  # asked for gwscli only, but it is unavailable: keep the run honest, no silent fallback
            return [t for t in tools if not split_tool(t)], [], ""
        return tools, [], ""
    gws = sorted({f"{s}_{a}" for s, a in pairs} | direct)
    allowed = [f"mcp__{SERVER}__{n}" for n in gws]
    if mode == "auto":
        allowed += tools  # the connectors stay available as the per-call fallback
        note_ = ("\n\nGoogle Workspace tools: use the `gws` tools (mcp__gws__<service>_<action>) first. If one returns an "
                 "error, or says Google needs the user's approval, call the matching claude_ai connector tool for that "
                 "same request instead. Never try to approve anything yourself.")
    else:
        allowed += [t for t in tools if not split_tool(t)]
        note_ = "\n\nGoogle Workspace tools: use the `gws` tools (mcp__gws__<service>_<action>)."
    return allowed, gws, note_


def mcp_config(gws_allow):
    """--mcp-config JSON that starts gws_mcp.py with only these tools."""
    return json.dumps({"mcpServers": {SERVER: {"command": sys.executable,
                                                "args": [*scripts.cmd("gws_mcp.py")[1:], "--allow", ",".join(gws_allow)]}}})


# ---------- health ----------
PROBES = {  # cheap read calls; a "not found" answer for docs/sheets/slides still proves the API is reachable
    "gmail": ("list_labels", {}),
    "calendar": ("list_calendars", {}),
    "drive": ("list_recent_files", {"pageSize": 1}),
    "docs": ("read_doc", {"documentId": "probe"}),
    "sheets": ("get_values", {"spreadsheetId": "probe", "range": "A1"}),
    "slides": ("read_presentation", {"presentationId": "probe"}),
    "chat": ("search_conversations", {"pageSize": 1}),
    "people": ("get_user_profile", {}),
    "tasks": ("list_task_lists", {}),
}
NOT_FOUND = re.compile(r"not found or unavailable|not found|NOT_FOUND|404", re.I)


def probe(service):
    action, args = PROBES[service]
    kind, data = run(service, action, args, timeout=60)
    if kind == "error" and service in ("docs", "sheets", "slides") and NOT_FOUND.search(str(data)):
        return {"ok": True, "note": "reachable"}
    if kind == "ok":
        who = data if isinstance(data, dict) and service == "people" else {}
        return {"ok": True, **({"account": who["emailAddress"]} if who.get("emailAddress") else {}),
                **({"name": who["name"]} if who.get("name") else {})}
    return {"ok": False, "kind": kind, "error": str(data)[:300]}


def gwscli_status():
    exe = binary()
    if not exe:
        return {"installed": False, "fix": "Install it: curl -fsSLO https://dl.google.com/workspace-cli/install.sh && "
                                           "GWSCLI_INSTALL_DIR=~/.local/bin bash install.sh, then gwscli auth login"}
    st = {"installed": True, "path": exe, "version": version(), "source": source()}
    try:
        r = _probe_cli("auth.status", [exe, "auth", "status"], 30)
        scopes = re.findall(r"https://www\.googleapis\.com/auth/([\w.]+)", r.stdout)
        st["signed_in"] = r.returncode == 0 and bool(scopes)
        st["scopes"] = scopes
    except (OSError, subprocess.TimeoutExpired):
        st["signed_in"] = False
    with cf.ThreadPoolExecutor(len(PROBES)) as ex:
        st["services"] = dict(zip(PROBES, ex.map(probe, PROBES)))
    st["account"] = (st["services"].get("people") or {}).get("account")
    st["name"] = (st["services"].get("people") or {}).get("name")
    ev = recent_events()
    st["approvals"] = sum(1 for e in ev if e.get("kind") == "approval")
    st["recent"] = ev[-5:]
    if not st["signed_in"]:
        st["fix"] = "Sign in: run `gwscli " + " ".join(login_args()[1:]) + "` in Terminal and open the link it prints."
    return st


# ---------- sign in again (started from Settings; the user finishes it in the browser) ----------
LOGIN = {"state": "idle", "url": None, "error": None, "started": None, "finished": None}
_LOGIN_PROC = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_URL = re.compile(r"https://accounts\.google\.com/o/oauth2/[^\s\x1b]+")


def login_state():
    with _LOGIN_LOCK:
        return dict(LOGIN)


def login_cancel():
    p = _LOGIN_PROC.get("p")
    if p and p.poll() is None:
        p.terminate()
    return login_state()


def login_args():
    """`gwscli auth login` with read-only scopes for the services in READ only. A bare `auth login` asks for every
    gwscli scope (33, including send mail, write Docs, post to Chat): a long consent page and far more than we use."""
    return ["auth", "login", *READ, "--bundle=readonly"]


def login_start(on_done=None, timeout=600):
    """Run `gwscli auth login` in the background. It prints the Google sign-in URL (after ~30 s, only to a terminal,
    hence the pty), then waits for the browser redirect on a localhost port. Returns the state; one login at a time."""
    import queue
    import time
    use_pty = os.name != "nt"   # Windows has no pty: read the output through a pipe instead
    exe = binary()
    with _LOGIN_LOCK:
        if LOGIN["state"] in ("starting", "waiting"):
            return dict(LOGIN)
        if not exe:
            LOGIN.update(state="failed", error="gwscli is not installed", url=None)
            return dict(LOGIN)
        LOGIN.update(state="starting", url=None, error=None, finished=None,
                     started=dt.datetime.now().astimezone().isoformat(timespec="seconds"))

    def work():
        with usage.measure("gws", "gwscli", "auth.login") as event:
            login(event)

    def login(event):
        chunks = queue.Queue()
        try:
            if use_pty:
                import pty
                master, slave = pty.openpty()
                p = subprocess.Popen(compat.argv([exe, *login_args()]), stdin=slave, stdout=slave, stderr=slave, close_fds=True,
                                     start_new_session=True)
                os.close(slave)
                src = master
            else:
                p = subprocess.Popen(compat.argv([exe, *login_args()]), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                src = p.stdout
        except OSError as ex:
            event.update(status="missing", error=str(ex))
            with _LOGIN_LOCK:
                LOGIN.update(state="failed", error=str(ex))
            return

        def pump():   # one reader thread: the same loop below works for a pty and for a pipe
            while True:
                try:
                    data = os.read(src, 65536) if use_pty else src.read1(65536)
                except (OSError, ValueError):
                    data = b""
                chunks.put(data)
                if not data:
                    return
        threading.Thread(target=pump, daemon=True).start()
        _LOGIN_PROC["p"] = p
        buf, t0 = b"", time.time()
        while time.time() - t0 < timeout and p.poll() is None:
            try:
                data = chunks.get(timeout=1)
            except queue.Empty:
                continue
            if not data:
                break
            buf += data
            m = LOGIN_URL.search(buf.decode("utf-8", "replace"))
            with _LOGIN_LOCK:
                if m and not LOGIN["url"] and b"Waiting for authorization" in buf:
                    LOGIN.update(state="waiting", url=m.group(0))
                    if on_done:
                        on_done("url", m.group(0))
            buf = buf[-200_000:]
        if p.poll() is None:  # nobody finished the sign-in in time
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        if use_pty:
            with contextlib.suppress(OSError):
                os.close(src)
        tail = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", buf.decode("utf-8", "replace")).strip().splitlines()[-1:] or [""]
        with _LOGIN_LOCK:
            ok = p.returncode == 0
            if not ok:
                event.update(status="timeout" if time.time() - t0 >= timeout else "auth", error="Sign-in failed")
            LOGIN.update(state="done" if ok else "failed", finished=dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                         url=None, error=None if ok else ("Cancelled." if p.returncode == -15 and time.time() - t0 < timeout else
                                                          "Timed out: the sign-in page was not completed." if
                                                          time.time() - t0 >= timeout else tail[0][:300] or f"exit {p.returncode}"))
        if on_done:
            on_done("end", ok)

    threading.Thread(target=work, daemon=True).start()
    return login_state()


CONNECTOR_NAMES = {"Gmail": "gmail", "Google Calendar": "calendar", "Google Drive": "drive", "Google Docs": "docs",
                   "Google Sheets": "sheets", "Google Slides": "slides"}


def parse_mcp_list(text):
    """`claude mcp list` -> {service: {ok, state}} for the claude.ai Google connectors."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*claude\.ai ([^:]+):\s*\S+\s+-\s+(.+?)\s*$", line)
        if m and m.group(1).strip() in CONNECTOR_NAMES:
            state = re.sub(r"^[^A-Za-z]+", "", m.group(2)).strip()
            out[CONNECTOR_NAMES[m.group(1).strip()]] = {"ok": state.lower().startswith("connected"), "state": state}
    return out


def connectors_status():
    claude = paths.tool("claude", "CLAUDE_BIN")
    if not os.access(claude, os.X_OK):
        return {"installed": False, "fix": "Install Claude Code and sign in: https://claude.com/claude-code"}
    try:
        r = _probe_cli("mcp.list", [claude, "mcp", "list"], 90, connector=True)
    except subprocess.TimeoutExpired:
        return {"installed": True, "error": "claude mcp list timed out"}
    except OSError as ex:
        return {"installed": True, "error": str(ex)}
    svc = parse_mcp_list(r.stdout)
    st = {"installed": True, "services": svc}
    missing = [LABELS[s] for s in CONNECTOR_NAMES.values() if s not in svc]
    bad = [LABELS[s] for s, v in svc.items() if not v["ok"]]
    if missing or bad:
        st["fix"] = ("Connect " + ", ".join(missing + bad) + " at claude.ai → Settings → Connectors "
                     "(signed in as the same Google account).")
    return st


def connector_problem(service, max_age_min=15):
    """'' when Claude's Google connector for this service (calendar, drive…) is connected, else what to do about it.
    Jobs ask before they rely on a connector, so "Claude can't use Google Calendar" is reported as such instead of
    looking like an empty calendar. `claude mcp list` takes 10-20 s, so its answer is kept for max_age_min."""
    path = os.path.join(CACHE, "connectors-status.json")
    st = None
    try:
        if time.time() - os.path.getmtime(path) < max_age_min * 60:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
    except (OSError, ValueError):
        st = None
    if st is None:
        st = connectors_status()
        try:
            os.makedirs(CACHE, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f)
            os.replace(tmp, path)   # our own cache file, replaced whole
        except OSError:
            pass
    if not st.get("installed"):
        return st.get("fix") or "Claude Code is not installed"
    if st.get("error"):
        return f"could not check Claude's connectors: {st['error']}"
    svc = (st.get("services") or {}).get(service)
    label = {"calendar": "Google Calendar", "drive": "Google Drive", "gmail": "Gmail"}.get(service, service)
    if not svc:
        return f"Claude Code can't use {label}: connect it at claude.ai → Settings → Connectors (same Google account), then sign Claude Code in with that claude.ai account"
    if not svc.get("ok"):
        return f"Claude's {label} connector: {svc.get('state')}. Open claude.ai → Settings → Connectors and connect it again"
    return ""


def status():
    """Both sources, checked in parallel (about 10-15 s; the server caches it)."""
    with cf.ThreadPoolExecutor(2) as ex:
        g, c = ex.submit(gwscli_status), ex.submit(connectors_status)
        st = {"gwscli": g.result(), "connectors": c.result(), "source": source(),
              "checked_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    st["summary"] = summarize(st)
    return st


def summarize(st):
    """Per service: which source works, and a level (ok | partial | down) the page can colour."""
    g, c = st.get("gwscli") or {}, st.get("connectors") or {}
    rows = []
    for s, label in LABELS.items():
        gs = (g.get("services") or {}).get(s)
        cs = (c.get("services") or {}).get(s)
        g_ok, c_ok = bool(gs and gs.get("ok")), bool(cs and cs.get("ok"))
        need_c = s in CONNECTOR_NAMES.values()  # chat/people/tasks have no claude.ai connector
        level = "ok" if g_ok and (c_ok or not need_c) else "partial" if (g_ok or c_ok) else "down"
        if s == "gmail" and g_ok and g.get("approvals") and not c_ok:
            level = "partial"
        rows.append({"service": s, "label": label, "gwscli": g_ok, "connector": c_ok if need_c else None, "level": level})
    return rows


if __name__ == "__main__":
    print(json.dumps(status(), indent=1, ensure_ascii=False))
