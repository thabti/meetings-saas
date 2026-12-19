"""Sign in to the AI command-line tools from the setup page, and check who is signed in. No AI calls, no tokens.

Each tool's own login command runs in the background (a pty on macOS/Linux, a pipe on Windows): the first https link
it prints is shown on the page, and text the user types (a code some logins ask for) is passed to it. Status comes from
the tool's own status command; only "signed in" and the method are kept, never e-mail addresses or tokens.

    TOOLS["claude"]  claude auth login        / claude auth status --json
    TOOLS["codex"]   codex login              / codex login status
gwscli (Google) has its own flow in workspace.py (login_start / login_state); Antigravity signs in on its first run.
"""
import datetime as dt
import json
import os
import queue
import re
import subprocess
import threading
import time

from meetings.core import compat
from meetings.core import paths

TOOLS = {
    "claude": {"name": "Claude Code", "bin": ("claude", "CLAUDE_BIN"), "login": ["auth", "login"],
               "status": ["auth", "status", "--json"]},
    "codex": {"name": "Codex", "bin": ("codex", "CODEX_BIN"), "login": ["login"], "status": ["login", "status"]},
}
# Official install commands per system (shown with a Copy button; the page never runs them)
INSTALL = {
    "claude": {"mac": ["curl -fsSL https://claude.ai/install.sh | bash", "npm install -g @anthropic-ai/claude-code"],
               "linux": ["curl -fsSL https://claude.ai/install.sh | bash", "npm install -g @anthropic-ai/claude-code"],
               "windows": ["irm https://claude.ai/install.ps1 | iex", "npm install -g @anthropic-ai/claude-code"]},
    "codex": {"mac": ["brew install --cask codex", "npm install -g @openai/codex"],
              "linux": ["npm install -g @openai/codex"], "windows": ["npm install -g @openai/codex"]},
    "gwscli": {"mac": ["curl -fsSLO https://dl.google.com/workspace-cli/install.sh && GWSCLI_INSTALL_DIR=~/.local/bin bash install.sh"],
               "linux": ["curl -fsSLO https://dl.google.com/workspace-cli/install.sh && GWSCLI_INSTALL_DIR=~/.local/bin bash install.sh"],
               "windows": []},
    "agy": {"mac": ["brew install --cask antigravity-cli"], "linux": [], "windows": []},
}
DOCS = {"claude": "https://docs.claude.com/en/docs/claude-code/setup", "codex": "https://github.com/openai/codex",
        "gwscli": "https://developers.google.com/workspace/guides/workspace-cli", "agy": "https://antigravity.google"}
URL = re.compile(r"https://[^\s\"'<>\x1b]+")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
TIMEOUT_S = 600
_LOCK = threading.Lock()
_RUNS = {}   # tool -> {state, url, error, started, finished, proc, write, tail}


def binary(tool):
    name, env = TOOLS[tool]["bin"] if tool in TOOLS else (tool, None)
    return paths.which(name, env)


def install_commands(tool):
    return {"commands": INSTALL.get(tool, {}).get(paths.PLATFORM, []), "docs": DOCS.get(tool, "")}


# ---------- status ----------
def parse_claude(out, code):
    try:
        d = json.loads(out)
    except ValueError:
        return {"signed_in": False, "detail": (out.strip().splitlines() or [""])[-1][:160]}
    method = {"claude.ai": "Claude subscription", "console": "Anthropic Console (API billing)"}.get(d.get("authMethod"), d.get("authMethod") or "")
    return {"signed_in": bool(d.get("loggedIn")), "detail": method}


def parse_codex(out, code):
    text = ANSI.sub("", out).strip()
    ok = code == 0 and bool(re.search(r"logged in", text, re.I)) and not re.search(r"not logged in", text, re.I)
    m = re.search(r"logged in using (.+)", text, re.I)
    return {"signed_in": ok, "detail": f"via {m.group(1).strip()}"[:80] if ok and m else ("" if ok else text[:160])}


def status(tool):
    """{installed, path, signed_in, detail} for claude or codex (a few seconds at most, no network for codex)."""
    exe = binary(tool)
    if not exe:
        return {"installed": False, "signed_in": False, "detail": "", **install_commands(tool)}
    try:
        r = subprocess.run(compat.argv([exe, *TOOLS[tool]["status"]]), capture_output=True, text=True, timeout=25,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        res = (parse_claude if tool == "claude" else parse_codex)(r.stdout + ("" if tool == "claude" else r.stderr), r.returncode)
    except (OSError, subprocess.SubprocessError) as ex:
        res = {"signed_in": False, "detail": str(ex)[:160]}
    return {"installed": True, "path": exe, **res, **install_commands(tool)}


# ---------- sign-in ----------
def state(tool):
    with _LOCK:
        r = dict(_RUNS.get(tool) or {"state": "idle"})
    return {k: r.get(k) for k in ("state", "url", "error", "started", "finished", "prompt")}


def start(tool):
    """Run the tool's login command in the background; poll state(tool) for the link, then the result."""
    if tool not in TOOLS:
        raise ValueError("unknown tool")
    exe = binary(tool)
    with _LOCK:
        cur = _RUNS.get(tool) or {}
        if cur.get("state") in ("starting", "waiting"):
            return state(tool)
        if not exe:
            _RUNS[tool] = {"state": "failed", "error": f"{TOOLS[tool]['name']} is not installed."}
            return state(tool)
        _RUNS[tool] = {"state": "starting", "url": None, "error": None, "prompt": False, "cancelled": False,
                       "started": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    threading.Thread(target=_run, args=(tool, exe), daemon=True).start()
    return state(tool)


def send(tool, text):
    """Pass a line the user typed (e.g. the code shown after signing in in the browser) to the running login."""
    with _LOCK:
        w = (_RUNS.get(tool) or {}).get("write")
    if not w:
        raise ValueError("no sign-in is running")
    w((str(text).strip()[:400] + "\n").encode())
    return state(tool)


def cancel(tool):
    with _LOCK:
        r = _RUNS.get(tool) or {}
        p = r.get("proc")
        r["cancelled"] = True
    if p and p.poll() is None:
        p.terminate()
    return state(tool)


def _set(tool, **kw):
    with _LOCK:
        _RUNS.setdefault(tool, {}).update(kw)


def _run(tool, exe):
    use_pty = os.name != "nt"
    chunks = queue.Queue()
    env = {**os.environ, "BROWSER": os.environ.get("BROWSER", "")}   # the tool may open the browser itself; fine
    try:
        if use_pty:
            import pty
            master, slave = pty.openpty()
            p = subprocess.Popen(compat.argv([exe, *TOOLS[tool]["login"]]), stdin=slave, stdout=slave, stderr=slave, close_fds=True,
                                 start_new_session=True, env=env)
            os.close(slave)
            src = master
            write = lambda b: os.write(master, b)  # noqa: E731
        else:
            p = subprocess.Popen(compat.argv([exe, *TOOLS[tool]["login"]]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            src = p.stdout

            def write(b):
                p.stdin.write(b)
                p.stdin.flush()
    except OSError as ex:
        _set(tool, state="failed", error=str(ex)[:300])
        return
    _set(tool, proc=p, write=write)

    def pump():
        while True:
            try:
                data = os.read(src, 65536) if use_pty else src.read1(65536)
            except (OSError, ValueError):
                data = b""
            chunks.put(data)
            if not data:
                return
    threading.Thread(target=pump, daemon=True).start()

    buf, t0 = "", time.time()
    while time.time() - t0 < TIMEOUT_S and p.poll() is None:
        try:
            data = chunks.get(timeout=1)
        except queue.Empty:
            continue
        if not data:
            break
        buf = (buf + ANSI.sub("", data.decode("utf-8", "replace")))[-50_000:]
        m = URL.search(buf)
        with _LOCK:
            r = _RUNS[tool]
            if m and not r.get("url"):
                r.update(state="waiting", url=m.group(0).rstrip(".,)"))
            r["prompt"] = bool(re.search(r"(paste|enter|input).{0,40}code|code.{0,20}:\s*$", buf[-400:], re.I))
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
    if use_pty:
        try:
            os.close(src)
        except OSError:
            pass
    cancelled = (_RUNS.get(tool) or {}).get("cancelled")
    ok = not cancelled and p.returncode == 0 and status(tool).get("signed_in")
    tail = (buf.strip().splitlines() or [""])[-1][:300]
    _set(tool, state="done" if ok else "failed", proc=None, write=None, prompt=False,
         finished=dt.datetime.now().astimezone().isoformat(timespec="seconds"),
         cancelled=False,
         error=None if ok else "Cancelled." if cancelled else ("Timed out: the sign-in page was not completed." if time.time() - t0 >= TIMEOUT_S
                                else "Cancelled." if p.returncode in (-15, 1) and not tail else tail or f"exit {p.returncode}"))
