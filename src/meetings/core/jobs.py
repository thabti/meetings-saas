"""Shared plumbing for the background jobs (enrich, attachments, jira, research, prep, mail_view, ...).

- claude_json()   one headless `claude -p` call with a JSON schema; kills the whole process tree on timeout
- digest files    safe_key / existing / newest_json / write_new_json: Digests/<sub>/<key>__<time>.json, append-only
- job_lock()      one run of a job at a time (flock on Digests/<sub>/.lock)
- is_limit()      "this failed because of a usage limit" (not the item's fault; stop the batch)
- safe_url()      only https:// links from AI / email output reach the page
- arg_value() / positional()   command-line parsing that never crashes on a missing value
- find_event() / strip_html() / notify()
Stdlib only.
"""
import contextlib
import datetime as dt
import glob
import json
import os
import re
import signal
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import scripts  # noqa: E402
from meetings.core import compat  # noqa: E402
from meetings.core import paths  # noqa: E402
from meetings.core import usage  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.core import failures  # noqa: E402

CLAUDE = paths.tool("claude", "CLAUDE_BIN")
DIGESTS = os.path.join(digest.ROOT, "Digests")


# ---------- running CLIs ----------
_CHILDREN = set()   # process groups started by run_cli that are still running


def _stop_group(pid):
    compat.stop_tree(pid)


def _on_stop(signum, _frame):
    """The job itself is being stopped (launchd bootout, `meetings off`, Ctrl-C): stop the AI runs it started too,
    they live in their own process group and would otherwise keep running and spending."""
    for pid in list(_CHILDREN):
        _stop_group(pid)
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _install_stop_handlers():
    import threading
    compat.tie_children_to_me()   # Windows: no signals reach us when stopped, so tie the children to this process
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in compat.stop_signals():
        if signal.getsignal(sig) in (signal.SIG_DFL, signal.default_int_handler):
            signal.signal(sig, _on_stop)


def _inside(path, base):
    base = os.path.abspath(base)
    try:
        return os.path.commonpath([path, base]) == base
    except ValueError:   # different drives (Windows), or mixed absolute/relative
        return False


def work_dir(cwd=None):
    """A folder a child process can start in. Windows refuses to start a process in a folder that is missing
    ("NotADirectoryError: [WinError 267] The directory name is invalid"), so a missing one is created, and a POSIX
    path such as /tmp, or one that cannot be made, falls back to the system temp folder."""
    if not cwd:
        return compat.TMP
    if os.path.isdir(cwd):
        return cwd
    full = os.path.abspath(cwd)
    ours = any(_inside(full, base) for base in (paths.CACHE, paths.APP_HOME) if base)
    if ours:   # our own work folders are made on first use; nothing is created anywhere else
        try:
            os.makedirs(full, exist_ok=True)
            return full
        except OSError:
            pass
    return compat.TMP


def run_cli(cmd, input_text=None, timeout=900, cwd=None, capture=True, env=None):
    """subprocess.run, but a timeout (or the job being stopped) ends the child AND its children (claude starts MCP
    helpers that would keep running, and spending). capture=False lets the child write to our stdout/stderr
    (e.g. a log). Returns a CompletedProcess."""
    _install_stop_handlers()
    cwd = work_dir(cwd)
    cmd = compat.argv(cmd)   # Windows: npm .cmd shims run as node + script, never through cmd.exe
    pipe = subprocess.PIPE if capture else None
    # bytes, not text mode: on Windows a text pipe turns every \n of the prompt into \r\n on the way in
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                         stdout=pipe, stderr=pipe, cwd=cwd, env=env, **compat.session_kwargs())
    _CHILDREN.add(p.pid)
    text = lambda b: None if b is None else b.decode("utf-8", "replace").replace("\r\n", "\n")  # noqa: E731
    try:
        out, err = p.communicate(None if input_text is None else input_text.encode("utf-8"), timeout=timeout)
        out, err = text(out), text(err)
    except subprocess.TimeoutExpired:
        _stop_group(p.pid)
        with contextlib.suppress(Exception):
            p.communicate(timeout=5)
        raise RuntimeError(f"timed out after {timeout}s") from None
    finally:
        _CHILDREN.discard(p.pid)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def parse_json(text):
    """JSON from a model reply: plain, fenced in ```json, or the last {...} after some prose."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    try:
        return json.loads(text)
    except ValueError:
        pass
    dec, found = json.JSONDecoder(), None   # prose around the JSON, maybe with braces of its own: try each "{"
    for i in (i for i, ch in enumerate(text) if ch == "{"):
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if not text[end:].strip():
                return obj          # the object that ends the reply
            found = found or obj
    if found is not None:
        return found
    raise ValueError("no JSON object in the reply")


# Claude's reply when an MCP tool it was given never reached it: claude.ai connectors connect in the background, and a
# headless run can start before one is ready ("no tool for it has been surfaced in this session", "is not available")
TOOL_MISSING = re.compile(r"\b(tool|connector)s?\b[^.]{0,120}?\b(not (been )?(available|surfaced|loaded|connected|enabled|found|present)"
                          r"|unavailable|isn.t available|wasn.t available|has(n.t| not) been surfaced)|\bsurfaced in this session", re.I)


RETRY_WAIT = 8
MCP_STARTUP_WAIT_MS = "30000"   # Claude Code 2.x connects claude.ai & --mcp-config servers async; wait before turn 1


def mcp_env():
    """Environment for headless Claude runs that need MCP tools: wait for connectors to finish starting before turn 1."""
    wait = os.environ.get("CLAUDE_CODE_MCP_STARTUP_WAIT_MS") or MCP_STARTUP_WAIT_MS
    return {**os.environ, "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": wait}


def tool_missing(text):
    """True when a run's error says a tool it needed wasn't there (a connector that hadn't connected yet)."""
    return bool(TOOL_MISSING.search(str(text or "")))


def claude_json(prompt, schema, tools=(), builtin="", model=None, timeout=900, cwd=None, session_id=None,
                strict_mcp=False, route_google=True, _retry=True):
    """Run Claude headlessly with a JSON schema. tools = MCP tools it may use (everything else is off),
    builtin = Claude Code tools to enable ("" = none). session_id keeps the run's files (e.g. downloads);
    otherwise nothing is saved. Returns (data, cli_output); raises RuntimeError with a readable reason.
    Google connector tools (mcp__claude_ai_Gmail__… etc.) are routed by workspace.route(): the read-only gwscli tools
    (mcp__gws__…) first, the connector as fallback, per config.json "google_source"."""
    from meetings.google import workspace  # here, not at import time: most callers never touch Google
    asked = (prompt, tuple(tools or ()), builtin)   # the retry below starts again from these
    tools, gws, note = workspace.route(tools) if route_google and not strict_mcp else (list(tools or ()), [], "")
    needs_mcp = bool(gws or any(str(t).startswith("mcp__") for t in tools))
    if needs_mcp:
        # Claude Code defers MCP tools behind ToolSearch; --tools "" strips ToolSearch and forces every connected
        # server's schemas upfront (or leaves deferred tools unreachable). --allowedTools still blocks unlisted tools.
        parts = [x.strip() for x in str(builtin or "").split(",") if x.strip()]
        if "ToolSearch" not in parts:
            parts.append("ToolSearch")
        builtin = ",".join(parts)
        if "ToolSearch" not in tools:
            tools = ["ToolSearch", *tools]
    cmd = [CLAUDE, "-p", "--output-format", "json", "--json-schema", json.dumps(schema), "--tools", builtin]
    if gws:
        cmd += ["--mcp-config", workspace.mcp_config(gws)]
        prompt += note
    if tools:
        cmd += ["--allowedTools", *tools]
    cmd += ["--session-id", session_id] if session_id else ["--no-session-persistence"]
    if strict_mcp:
        cmd.append("--strict-mcp-config")
    if model:
        cmd += ["--model", model]
    with usage.measure("llm", "claude", model=model or "", in_chars=len(prompt)) as event:
        r = run_cli(cmd, prompt, timeout=timeout, cwd=cwd, env=mcp_env() if needs_mcp else None)
        if r.returncode != 0:
            usage.claude_stats(r.stdout)
            raise RuntimeError(failures.claude_error(r))
        try:
            out = json.loads(r.stdout)
        except ValueError:
            raise RuntimeError(f"claude returned no JSON: {r.stdout[-300:] or r.stderr[-300:]}") from None
        usage.claude_stats(out)
        data = out.get("structured_output")
        if data is None:
            try:
                data = parse_json(out.get("result", ""))
            except ValueError:
                raise RuntimeError(f"no structured output: {str(out.get('result', ''))[:300]}") from None
        if not isinstance(data, dict):
            raise RuntimeError("structured output is not an object")
        event["data"] = data
    # a connector tool that hadn't connected yet: once more, a few seconds later (the second run usually has it)
    if _retry and not session_id and needs_mcp and tool_missing(data.get("error")):
        import time
        time.sleep(RETRY_WAIT)
        return claude_json(asked[0], schema, tools=asked[1], builtin=asked[2], model=model, timeout=timeout, cwd=cwd,
                           strict_mcp=strict_mcp, route_google=route_google, _retry=False)
    return data, out


# ---------- append-only digest files ----------
def safe_key(key):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(key))


def existing(sub, key):
    """Every saved file for this key, oldest first."""
    return sorted(glob.glob(os.path.join(DIGESTS, sub, f"{safe_key(key)}__*.json")))


def newest_json(sub, key):
    for p in reversed(existing(sub, key)):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue  # a half-written or broken file: use the one before it
    return None


def write_new_json(sub, key, data, now=None):
    """Save data as a NEW file Digests/<sub>/<key>__<time>.json (never overwrites; a second save in the same
    second gets _2, _3...). Returns the path."""
    now = now or dt.datetime.now().astimezone()
    return write_new_file(os.path.join(DIGESTS, sub, f"{safe_key(key)}__{now:%Y%m%dT%H%M%S}.json"), data)


def write_new_file(path, data):
    """Create path (never overwrite: path_2.json, _3... if taken) with data (JSON, or text if a str), serialised
    first and written in one call, so a crash can't leave a half-written newest file. Returns the path used."""
    blob = (data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=1)).encode("utf-8")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    stem, ext = os.path.splitext(path)
    for i in range(1, 100):
        p = f"{stem}{'' if i == 1 else f'_{i}'}{ext}"   # _2 sorts after the plain name (- would sort before)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        return p
    raise RuntimeError(f"could not create a new file like {path}")


def read_jsonl(path):
    """Records of an append-only .jsonl log; broken lines are skipped (never the whole log)."""
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    if line.strip():
                        x = json.loads(line)
                        if isinstance(x, dict):
                            out.append(x)
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def newest_valid_json(folder, pattern="*.json"):
    """The newest file in folder that parses (a broken newest file falls back to the one before), or None."""
    for p in sorted(glob.glob(os.path.join(folder, pattern)), reverse=True):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return None


@contextlib.contextmanager
def job_lock(sub, blocking=True):
    """One run of a job at a time. With blocking=False, yields False when another run holds the lock."""
    folder = os.path.join(DIGESTS, sub)
    os.makedirs(folder, exist_ok=True)
    with compat.locked(os.path.join(folder, ".lock"), blocking) as ok:
        yield ok


# ---------- errors, links, arguments ----------
is_limit = failures.is_limit   # usage/rate limit: stop the batch, don't blame the item


def safe_url(u):
    """The link if it is a plain http(s):// URL, else '' (AI and email output never put javascript: etc. on the page)."""
    u = str(u or "").strip()
    return u if re.match(r"^https?://[^\s\"'<>]+$", u) and len(u) <= 4000 else ""


def arg_value(name, default=None, cast=str, argv=None):
    """The value after --name, or default (also when the value is missing or not castable)."""
    argv = sys.argv if argv is None else argv
    if name not in argv:
        return default
    i = argv.index(name) + 1
    if i >= len(argv) or argv[i].startswith("--"):
        return default
    try:
        return cast(argv[i])
    except ValueError:
        return default


def positional(value_flags=(), argv=None):
    """Arguments that are not --flags and not the value of a --flag listed in value_flags."""
    argv = sys.argv if argv is None else argv
    skip = {argv.index(f) + 1 for f in value_flags if f in argv}
    return [a for i, a in enumerate(argv[1:], 1) if not a.startswith("--") and i not in skip]


def strip_html(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def find_event(eid, days_back=1, days_ahead=14):
    """A calendar event by id (the same window the dashboard shows), or None."""
    from meetings.web import server
    events, _ = server.calendar_events(days_back=days_back, days_ahead=days_ahead)
    return next((x for x in events if x["id"] == eid), None)


def notify(msg):
    compat.notify(msg)


# ---------- batches of meetings ----------
def select_targets(notes, default_days=3):
    """(meetings, explicit, force) from the command line: ids given -> those; else the last --days N (default)."""
    ids = positional(("--days", "--hours", "--limit", "--event"))
    force = "--force" in sys.argv
    if ids:
        return [notes[a] for a in ids if a in notes and not str(a).startswith("demo-")], True, force
    cutoff = dt.date.today() - dt.timedelta(days=arg_value("--days", default_days, int))
    return [m for m in notes.values() if m["date"] >= cutoff and not str(m.get("id", "")).startswith("demo-")], False, force


def run_batch(job, meetings, fn, label, explicit=False, max_runs=None, newest_first=True):
    """Run fn(meeting) for each meeting. Skips items in failure backoff (unless named explicitly), records the
    outcome, stops at a usage limit, and counts a run (output or error) toward max_runs, so a failing item can't
    cost money on every pass. fn returns a short result (logged) or None when there was nothing to do."""
    ran = 0
    for m in sorted(meetings, key=lambda m: (str(m["date"]), m["meta"].get("start") or ""), reverse=newest_first):
        if not explicit and not failures.should_try(job, m["id"]):
            continue
        if max_runs is not None and ran >= max_runs and not explicit:
            print(f"{dt.datetime.now():%F %T} {label}: {max_runs} per run reached; the rest next time", flush=True)
            break
        title = m["meta"].get("title", "")
        try:
            r = fn(m)
            failures.record(job, m["id"])
            if r:
                ran += 1
                print(f"{dt.datetime.now():%F %T} {label}: {title} -> {r}", flush=True)
        except Exception as ex:  # noqa: BLE001 - one meeting must not stop the others
            ran += 1
            failures.record(job, m["id"], str(ex), title)
            print(f"{dt.datetime.now():%F %T} {label} failed for {m['id']}: {ex}", file=sys.stderr, flush=True)
            if is_limit(ex):
                print(f"{dt.datetime.now():%F %T} {label}: usage limit, stopping this run", file=sys.stderr, flush=True)
                break
    return ran


# ---------- follow-up chains ----------
def start_chain(steps, log_path=None):
    """Run scripts one after another in a detached background process (e.g. after an import: actions, then email
    context, then its attachments...). steps = [["enrich.py", "--missing"], ...]. Returns immediately."""
    log = open(log_path or paths.log("meeting-digest.log"), "a")
    subprocess.Popen([*scripts.cmd("jobs.py"), "chain", json.dumps(steps)], stdout=log,
                     stderr=log, cwd=HERE, **compat.session_kwargs())


def _chain(steps):
    for st in steps:
        print(f"{dt.datetime.now():%F %T} chain: {' '.join(st)}", flush=True)
        try:   # the step writes straight to the log; a step's own run caps keep it well under the timeout
            r = run_cli([*scripts.cmd(st[0]), *st[1:]], timeout=3 * 3600, cwd=HERE,
                        capture=False)
            if r.returncode:
                print(f"{dt.datetime.now():%F %T} chain: {st[0]} exited with {r.returncode}", file=sys.stderr, flush=True)
        except RuntimeError as ex:
            print(f"{dt.datetime.now():%F %T} chain: {st[0]} {ex}", file=sys.stderr, flush=True)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "chain":
    _chain(json.loads(sys.argv[2]))
