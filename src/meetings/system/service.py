#!/usr/bin/env python3
"""Meetings' background jobs, registered per user (no admin rights) on macOS, Linux and Windows.

Usage: python -X utf8 -I <app>/meetings service.py install|uninstall|start|stop|restart|status|info [--dry-run] [--port N]
       python -X utf8 -I <app>/meetings service.py run <job>   (Windows launcher: one job, its output in the log)

Jobs (kept small on purpose; the dashboard's own work queue, taskq.py inside server.py, runs the AI roll-ups):
    dashboard  server.py, kept running (and the work queue inside it)
    sync       anarlog.py every 5 min: new Anarlog recordings (macOS), Google Meet notes after a meeting,
               email/Drive context 30 min before a meeting. Cheap: it only enqueues AI work.
    prep       every 30 min: queues prep.py --upcoming (prep briefs for the next 24 h) in the dashboard's work queue, within the AI budget

Each job runs `<python> -X utf8 -I <APP_HOME>/app/<script>`; <python> is the interpreter running this file (the installer uses
the uv-managed Python), logs go to paths.LOGS/<job>.log.
    macOS    ~/Library/LaunchAgents/com.meetings.<job>.plist, launchctl bootstrap/bootout gui/<uid>
    Linux    ~/.config/systemd/user/meetings-<job>.service (+ .timer), systemctl --user; without a user systemd
             (WSL, containers) it prints the commands / crontab lines to use instead and starts the dashboard now
    Windows  Task Scheduler tasks "Meetings <Job>" (schtasks), started through pythonw (no console window)

File policy: Meetings only writes, replaces or moves aside unit files that carry OWNED_MARK (files it wrote itself).
A file with the same name but without the mark is never touched: it is reported and skipped. Uninstall unregisters
the jobs and MOVES the unit files into APP_HOME/old-services (nothing is deleted); notes and the app stay where they are.
"""
import argparse
import datetime as dt
import json
import ntpath
import os
import plistlib
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from typing import NamedTuple
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import paths  # noqa: E402

OWNED_MARK = "managed-by: meetings service.py"
DEFAULT_PORT = 8765
# environment passed on to the jobs when set while installing (so a custom MEETINGS_HOME etc. keeps working)
PASS_ENV = ("MEETINGS_HOME", "MEETING_NOTES_DIR", "MEETINGS_CACHE", "MEETING_LOG_DIR", "MEETINGS_CONFIG", "ANARLOG_DB")
ANARLOG_DIR = os.path.join(paths.HOME, "Library", "Application Support", "anarlog")


class Job(NamedTuple):
    name: str
    script: str
    args: tuple
    every_min: int      # 0 = keep running
    run_at_load: bool   # periodic jobs: also run once at login
    about: str


JOBS = (
    Job("dashboard", "server.py", (), 0, True, "dashboard and work queue (kept running)"),
    Job("sync", "anarlog.py", (), 5, True, "new recordings, Google Meet notes and pre-meeting context (every 5 min)"),
    Job("prep", "taskq.py", ("enqueue", "1", "Prep briefs (next 24 h)", "--", "prep.py", "--upcoming", "--hours", "24"), 30, False,
        "queues prep briefs for the next 24 h every 30 min (the dashboard's queue runs them within the AI budget)"),
)
DASH = JOBS[0]


# ---------- names and commands (pure) ----------
def label(job, platform):
    if platform == "mac":
        return f"com.meetings.{job.name}"
    if platform == "windows":
        return f"Meetings {job.name.capitalize()}"
    return f"meetings-{job.name}"


def _join(platform):
    return ntpath.join if platform == "windows" else posixpath.join


def command(job, python, app_dir, platform="mac"):
    """The process a job runs: <python> -X utf8 -I <app_dir>/src/meetings <script> [args] (UTF-8 mode: -I ignores
    PYTHONUTF8). src/meetings/__main__.py maps the script name to its module (src/meetings/core/scripts.py)."""
    return [python, "-X", "utf8", "-I", _join(platform)(app_dir, "src", "meetings"), job.script, *job.args]


def log_path(job, logs, platform="mac"):
    return _join(platform)(logs, f"{job.name}.log")


def job_env(environ, port=None, home=None, platform="mac"):
    """Environment for the jobs: PATH (so claude, codex, gwscli... are found), overrides set at install time, port."""
    env = {}
    if platform != "windows":
        home = home or paths.HOME
        env["PATH"] = ":".join([f"{home}/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                                "/usr/sbin", "/sbin"])
    for k in PASS_ENV:
        if environ.get(k, "").strip():
            env[k] = environ[k].strip()
    if port:
        env["MEETING_DASH_PORT"] = str(int(port))
    return env


# ---------- macOS: LaunchAgents (pure) ----------
def render_plist(job, python, app_dir, logs, env, watch=()):
    d = {"Label": label(job, "mac"), "ProgramArguments": command(job, python, app_dir, "mac"),
         "WorkingDirectory": app_dir, "EnvironmentVariables": dict(env),
         "StandardOutPath": log_path(job, logs), "StandardErrorPath": log_path(job, logs)}
    if job.every_min == 0:
        d.update(RunAtLoad=True, KeepAlive=True, ThrottleInterval=10)
    else:
        d.update(RunAtLoad=job.run_at_load, StartInterval=job.every_min * 60, ProcessType="Background")
        if watch:  # e.g. Anarlog's database: export soon after a recording ends instead of waiting 5 min
            d.update(WatchPaths=list(watch), ThrottleInterval=30)
    text = plistlib.dumps(d, sort_keys=True).decode()
    head, sep, rest = text.partition("<plist")
    return f"{head}<!-- {OWNED_MARK} -->\n{sep}{rest}"


def plist_port(text):
    """MEETING_DASH_PORT recorded in one of our plists (so an upgrade keeps a custom port), or None."""
    try:
        v = plistlib.loads(text.encode()).get("EnvironmentVariables", {}).get("MEETING_DASH_PORT")
        return int(v) if v else None
    except Exception:  # noqa: BLE001 - unreadable file: no port
        return None


# ---------- Linux: systemd --user (pure) ----------
def sd_quote(s):
    """One systemd ExecStart/Environment word: double-quoted, with %, $, \\ and " escaped."""
    s = str(s).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{s}"'


def render_systemd(job, python, app_dir, logs, env):
    """{filename: content}: the .service, plus a .timer for periodic jobs."""
    name, log = label(job, "linux"), log_path(job, logs, "linux").replace("%", "%%")
    lines = [f"# {OWNED_MARK}", "[Unit]", f"Description=Meetings: {job.about}", "", "[Service]",
             "Type=" + ("simple" if job.every_min == 0 else "oneshot"),
             f"WorkingDirectory={sd_quote(app_dir)}"]
    lines += [f"Environment={sd_quote(f'{k}={v}')}" for k, v in env.items()]
    lines += ["ExecStart=" + " ".join(sd_quote(a) for a in command(job, python, app_dir, "linux")),
              f"StandardOutput=append:{log}", f"StandardError=append:{log}"]
    if job.every_min == 0:
        lines += ["Restart=always", "RestartSec=10", "", "[Install]", "WantedBy=default.target"]
    else:
        lines += ["Nice=10"]
    out = {f"{name}.service": "\n".join(lines) + "\n"}
    if job.every_min:
        out[f"{name}.timer"] = "\n".join([
            f"# {OWNED_MARK}", "[Unit]", f"Description=Meetings: {job.about}", "", "[Timer]",
            f"OnBootSec={2 if job.run_at_load else job.every_min}min", f"OnUnitActiveSec={job.every_min}min",
            f"Unit={name}.service", "", "[Install]", "WantedBy=timers.target"]) + "\n"
    return out


def systemd_units(platform_jobs):
    """What `systemctl --user enable` gets: the dashboard service and the timers of the periodic jobs."""
    return [label(j, "linux") + (".service" if j.every_min == 0 else ".timer") for j in platform_jobs]


def unit_port(text):
    m = re.search(r'^Environment="MEETING_DASH_PORT=(\d+)"', text, re.M)
    return int(m.group(1)) if m else None


def render_cron(jobs, python, app_dir, logs, env):
    """crontab lines for systems without a user systemd (shown to the user, never installed by us)."""
    pre = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    out = []
    for j in jobs:
        cmd = f"cd {shlex.quote(app_dir)} && {pre} " + " ".join(shlex.quote(a) for a in command(j, python, app_dir, "linux"))
        cmd += f" >> {shlex.quote(log_path(j, logs, 'linux'))} 2>&1"
        out.append(("@reboot " if j.every_min == 0 else f"*/{j.every_min} * * * * ") + cmd)
    return out


# ---------- Windows: Task Scheduler (pure) ----------
def win_pythonw(python):
    """pythonw.exe next to python.exe (no console window), when it exists."""
    d, b = ntpath.split(python)
    if b.lower() == "python.exe":
        w = ntpath.join(d, "pythonw.exe")
        if os.path.exists(w):
            return w
    return python


def win_python_console(python):
    """python.exe next to pythonw.exe (the job itself runs hidden with CREATE_NO_WINDOW, its tools share that console)."""
    d, b = ntpath.split(python)
    if b.lower() == "pythonw.exe":
        c = ntpath.join(d, "python.exe")
        if os.path.exists(c):
            return c
    return python


def win_action(job, pythonw, app_dir, env_file=None):
    """(program, arguments) for the task: pythonw runs `service.py run <job>`, which runs the job's script with
    python -X utf8 -I and its output appended to the job's log (pythonw has no stdout of its own). env_file: the
    job environment saved at install time (a task does not see user variables set after you logged in)."""
    extra = f' --env-file "{env_file}"' if env_file else ""
    return pythonw, f'-X utf8 -I "{ntpath.join(app_dir, "src", "meetings")}" service.py run {job.name}{extra}'


def win_tr(job, pythonw, app_dir, env_file=None):
    exe, args = win_action(job, pythonw, app_dir, env_file)
    return f'"{exe}" {args}'


def render_task_xml(job, pythonw, app_dir, user, start, env_file=None):
    """Task Scheduler XML for the dashboard: at logon, plus every 5 min as a watchdog (a running instance is kept,
    IgnoreNew), no time limit, also on battery."""
    exe, args = win_action(job, pythonw, app_dir, env_file)
    e = lambda s: escape(str(s))  # noqa: E731
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{e(OWNED_MARK)}. Meetings: {e(job.about)}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{e(user)}</UserId>
    </LogonTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{e(start)}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{e(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{e(exe)}</Command>
      <Arguments>{e(args)}</Arguments>
      <WorkingDirectory>{e(app_dir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def schtasks_create(job, pythonw, app_dir, xml_path=None, schedule=None, env_file=None):
    """schtasks arguments that register a job. The dashboard: XML (xml_path) or a fallback schedule ("ONLOGON" or
    "MINUTE"); periodic jobs: every n minutes. /F replaces a task of the same name: only called for our own tasks."""
    name = label(job, "windows")
    if job.every_min == 0 and xml_path:
        return ["schtasks", "/Create", "/TN", name, "/XML", xml_path, "/F"]
    base = ["schtasks", "/Create", "/TN", name, "/TR", win_tr(job, pythonw, app_dir, env_file), "/RL", "LIMITED"]
    if job.every_min == 0 and schedule == "ONLOGON":
        return base + ["/SC", "ONLOGON", "/F"]
    return base + ["/SC", "MINUTE", "/MO", str(job.every_min or 5), "/F"]


def task_is_ours(query_xml, app_dir):
    """A registered task we may replace or remove: it carries our mark or runs our app folder."""
    q = query_xml.lower()
    return OWNED_MARK in query_xml or ntpath.join(app_dir, "service.py").lower() in q \
        or any(f'{ntpath.join(app_dir, *pkg)}" service.py run'.lower() in q for pkg in (("src", "meetings"), ("meetings",)))


# ---------- files we own ----------
def file_state(path, content):
    """'new' (absent), 'same', 'ours' (ours, different: may be replaced) or 'foreign' (not ours: never touched)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            old = f.read()
    except FileNotFoundError:
        return "new"
    if old == content:
        return "same"
    return "ours" if OWNED_MARK in old else "foreign"


def write_owned(path, content, dry=False, say=print):
    """Write one of OUR unit files. A file without OWNED_MARK is never replaced. Returns the file_state."""
    st = file_state(path, content)
    if st == "foreign":
        say(f"  skipped (not created by Meetings, left as is): {path}")
    elif st == "same":
        say(f"  unchanged: {path}")
    elif dry:
        say(f"  [dry-run] would {'create' if st == 'new' else 'replace our own'} {path}")
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.new-{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)  # a fresh temp file, then swap it in
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        if st == "new" and os.path.exists(path):   # appeared meanwhile: not ours to replace
            say(f"  skipped (appeared while installing): {path}; the new version is at {tmp}")
            return "foreign"
        os.replace(tmp, path)  # only ever 'new' or our own file ('ours')
        say(f"  {'created' if st == 'new' else 'updated'}: {path}")
    return st


def move_aside(path, dest_dir, dry=False, say=print, stamp=None):
    """Uninstall: move OUR unit file into dest_dir (never deleted, never onto an existing file)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if OWNED_MARK not in f.read():
                say(f"  left as is (not created by Meetings): {path}")
                return None
    except FileNotFoundError:
        return None
    stamp = stamp or dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    base = os.path.join(dest_dir, f"{os.path.basename(path)}.{stamp}")
    dest, n = base, 2
    while os.path.exists(dest):
        dest, n = f"{base}_{n}", n + 1
    if dry:
        say(f"  [dry-run] would move {path} -> {dest}")
        return dest
    os.makedirs(dest_dir, exist_ok=True)
    try:
        os.rename(path, dest)
    except OSError as ex:
        say(f"  could not move {path} ({ex}); it is unregistered and can be deleted by hand")
        return None
    say(f"  moved {path} -> {dest}")
    return dest


# ---------- running commands ----------
class Ctx:
    def __init__(self, dry=False, app_dir=None, python=None, port=None, platform=None, unit_dir=None):
        self.dry = dry
        self.platform = platform or paths.PLATFORM
        self.app_dir = os.path.abspath(app_dir or os.path.join(paths.APP_HOME, "app"))
        self.python = python or sys.executable
        self.port = port
        self.logs = paths.LOGS
        self.unit_dir = unit_dir or os.environ.get("MEETINGS_SERVICE_DIR") or (
            os.path.join(paths.HOME, "Library", "LaunchAgents") if self.platform == "mac" else
            os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(paths.HOME, ".config"), "systemd", "user")
            if self.platform == "linux" else os.path.join(paths.APP_HOME, "service"))
        self.old_dir = os.path.join(paths.APP_HOME, "old-services")
        self.failed = False  # the dashboard could not be registered (CI runner, no login session...)

    def run(self, cmd, mutate=True, quiet=False):
        """Run a command; with --dry-run, commands that change something are only printed. Returns (rc, output)."""
        if self.dry and mutate:
            print("  [dry-run] would run: " + " ".join(shlex.quote(str(c)) for c in cmd))
            return 0, ""
        try:
            # schtasks/launchctl print in the console code page; never fail on a byte we cannot decode
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as ex:
            return 127, str(ex)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode and not quiet:
            print(f"  ! {' '.join(map(str, cmd))}: {out.strip()[:300]}")
        return r.returncode, out

    def jobs(self):
        return JOBS

    def env(self):
        return job_env(os.environ, self.port, platform=self.platform)


def config_port():
    try:
        import json
        with open(paths.CONFIG, encoding="utf-8") as f:
            return int(json.load(f).get("port") or DEFAULT_PORT)
    except (OSError, ValueError, TypeError, AttributeError):
        return DEFAULT_PORT


def previous_port(ctx):
    """The port an earlier install pinned in our dashboard unit (so re-running the installer keeps it)."""
    if ctx.platform == "windows":
        return None  # install.ps1 keeps MEETING_DASH_PORT as a user environment variable
    name = label(DASH, ctx.platform) + (".plist" if ctx.platform == "mac" else ".service")
    try:
        with open(os.path.join(ctx.unit_dir, name), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    if OWNED_MARK not in text:
        return None
    return plist_port(text) if ctx.platform == "mac" else unit_port(text)


def effective_port(ctx):
    return int(ctx.port or os.environ.get("MEETING_DASH_PORT") or previous_port(ctx) or config_port())


def dashboard_up(port, timeout=2):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def stop_dashboard(port, seconds=20):
    """Ask a running dashboard on this computer to stop, and wait until its port is free. True when it's free."""
    import time
    if not dashboard_up(port):
        return True
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST",
                                     headers={"X-Meetings": "1", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).close()
    except OSError:
        pass   # an older version without /api/shutdown, or not ours: the service manager's restart has to do
    for _ in range(int(seconds * 2)):
        if not dashboard_up(port, timeout=1):
            return True
        time.sleep(0.5)
    return False


def wait_for_dashboard(port, seconds):
    import time
    for _ in range(int(seconds)):
        if dashboard_up(port):
            return True
        time.sleep(1)
    return dashboard_up(port)


def make_skeleton(ctx):
    for d in (os.path.join(paths.NOTES, "Inbox"), os.path.join(paths.NOTES, "Reviewed"),
              os.path.join(paths.NOTES, "Digests", "state"), paths.LOGS):
        if os.path.isdir(d):
            continue
        if ctx.dry:
            print(f"  [dry-run] would create folder {d}")
        else:
            os.makedirs(d, exist_ok=True)
            print(f"  created folder {d}")


# ---------- macOS ----------
class Mac:
    def __init__(self, ctx):
        self.ctx = ctx
        self.domain = f"gui/{os.getuid()}"

    def plist(self, job):
        return os.path.join(self.ctx.unit_dir, label(job, "mac") + ".plist")

    def loaded(self, job):
        return self.ctx.run(["launchctl", "print", f"{self.domain}/{label(job, 'mac')}"], mutate=False, quiet=True)[0] == 0

    def install(self):
        c = self.ctx
        watch = ()
        if os.path.isdir(ANARLOG_DIR):
            watch = (os.path.join(ANARLOG_DIR, "app.db"), os.path.join(ANARLOG_DIR, "app.db-wal"))
        legacy = os.path.join(c.unit_dir, "com.user.meeting-dashboard.plist")
        if os.path.exists(legacy):
            print(f"  note: an older dashboard job is registered ({legacy}). It is left alone; if it uses the same port,\n"
                  f"        stop it with: launchctl bootout {self.domain}/com.user.meeting-dashboard")
        for j in c.jobs():
            st = write_owned(self.plist(j), render_plist(j, c.python, c.app_dir, c.logs, c.env(),
                                                        watch if j.name == "sync" else ()), c.dry)
            if st == "foreign":
                continue
            target = f"{self.domain}/{label(j, 'mac')}"
            if self.loaded(j):
                if st in ("new", "ours"):  # changed: reload it
                    c.run(["launchctl", "bootout", target], quiet=True)
                    if c.run(["launchctl", "bootstrap", self.domain, self.plist(j)])[0] and j.every_min == 0:
                        c.failed = True
                elif j.every_min == 0:  # same job, maybe new code (upgrade): restart the dashboard
                    c.run(["launchctl", "kickstart", "-k", target])
            else:
                c.run(["launchctl", "enable", target])
                if c.run(["launchctl", "bootstrap", self.domain, self.plist(j)])[0] and j.every_min == 0:
                    c.failed = True

    def start(self):
        for j in self.ctx.jobs():
            target = f"{self.domain}/{label(j, 'mac')}"
            if not os.path.exists(self.plist(j)):
                print(f"  {label(j, 'mac')}: not installed (run: meetings install, or the installer)")
                continue
            self.ctx.run(["launchctl", "enable", target])
            if not self.loaded(j):
                self.ctx.run(["launchctl", "bootstrap", self.domain, self.plist(j)])
            elif j.every_min == 0:
                self.ctx.run(["launchctl", "kickstart", target])

    def stop(self):
        for j in self.ctx.jobs():
            target = f"{self.domain}/{label(j, 'mac')}"
            if self.loaded(j):
                self.ctx.run(["launchctl", "bootout", target], quiet=True)
            self.ctx.run(["launchctl", "disable", target])  # stays off after login until `start`

    def restart(self):
        self.ctx.run(["launchctl", "kickstart", "-k", f"{self.domain}/{label(DASH, 'mac')}"])

    def uninstall(self):
        self.stop()
        for j in self.ctx.jobs():
            move_aside(self.plist(j), self.ctx.old_dir, self.ctx.dry)

    def status(self):
        rows = []
        for j in self.ctx.jobs():
            if not os.path.exists(self.plist(j)):
                rows.append((j, "not installed"))
                continue
            rc, out = self.ctx.run(["launchctl", "print", f"{self.domain}/{label(j, 'mac')}"], mutate=False, quiet=True)
            if rc:
                rows.append((j, "stopped"))
                continue
            state = re.search(r"^\s*state = (\S+)", out, re.M)
            pid = re.search(r"^\s*pid = (\d+)", out, re.M)
            last = re.search(r"last exit code = (.+)", out)
            s = state.group(1) if state else "loaded"
            s += f" (pid {pid.group(1)})" if pid else ""
            s += f", last exit {last.group(1).strip()}" if last and not pid else ""
            rows.append((j, s))
        return rows


# ---------- Linux ----------
class Linux:
    def __init__(self, ctx):
        self.ctx = ctx

    def available(self):
        return bool(shutil.which("systemctl")) and \
            self.ctx.run(["systemctl", "--user", "show-environment"], mutate=False, quiet=True)[0] == 0

    def sc(self, *args, **kw):
        return self.ctx.run(["systemctl", "--user", *args], **kw)

    def install(self):
        c = self.ctx
        if not self.available():
            return self.fallback(start=not os.environ.get("CI"))  # on CI, main() starts it after the checks
        changed, ok = False, []
        for j in c.jobs():
            states = [write_owned(os.path.join(c.unit_dir, fn), text, c.dry)
                      for fn, text in render_systemd(j, c.python, c.app_dir, c.logs, c.env()).items()]
            if "foreign" in states:
                continue
            changed = changed or any(s in ("new", "ours") for s in states)
            ok.append(j)
        if changed:
            self.sc("daemon-reload")
        if ok and self.sc("enable", "--now", *systemd_units(ok))[0]:
            c.failed = True
        if DASH in ok:
            self.sc("restart", label(DASH, "linux") + ".service")  # new code after an upgrade
        self.linger_hint()

    def linger_hint(self):
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        rc, out = self.ctx.run(["loginctl", "show-user", user, "--property=Linger"], mutate=False, quiet=True)
        if rc == 0 and "Linger=no" in out:
            print("  note: the jobs run while you are logged in. To keep them running after logout and start them at\n"
                  f"        boot, run once: loginctl enable-linger {user}")

    def start(self):
        if not self.available():
            return self.fallback(start=True)
        self.sc("enable", "--now", *systemd_units(self.ctx.jobs()))

    def stop(self):
        if not self.available():
            return self.fallback(start=False)
        self.sc("disable", "--now", *systemd_units(self.ctx.jobs()))
        self.sc("stop", *(label(j, "linux") + ".service" for j in self.ctx.jobs()), quiet=True)

    def restart(self):
        if not self.available():
            return self.fallback(start=False)
        self.sc("restart", label(DASH, "linux") + ".service")

    def uninstall(self):
        if self.available():
            self.stop()
        for j in self.ctx.jobs():
            for fn in render_systemd(j, "", "", "", {}):
                move_aside(os.path.join(self.ctx.unit_dir, fn), self.ctx.old_dir, self.ctx.dry)
        if self.available():
            self.sc("daemon-reload")
        else:
            print("  if you added Meetings lines to your crontab, remove them with: crontab -e")

    def status(self):
        if not self.available():
            return [(j, "no user systemd (see: meetings install)") for j in self.ctx.jobs()]
        rows = []
        for j in self.ctx.jobs():
            unit = label(j, "linux") + (".service" if j.every_min == 0 else ".timer")
            rc, out = self.sc("is-active", unit, mutate=False, quiet=True)
            rows.append((j, out.strip() or ("active" if rc == 0 else "inactive")))
        return rows

    def fallback(self, start):
        c = self.ctx
        print("  systemd --user is not available here (WSL without systemd, a container...).")
        print("  Start the dashboard by hand:")
        cmd = " ".join(shlex.quote(a) for a in command(DASH, c.python, c.app_dir, "linux"))
        print(f"    nohup {cmd} >> {shlex.quote(log_path(DASH, c.logs, 'linux'))} 2>&1 &")
        print("  Or add these lines with `crontab -e` (start at boot, periodic jobs):")
        for line in render_cron(c.jobs(), c.python, c.app_dir, c.logs, c.env()):
            print("    " + line)
        if not start:
            print(f"  To stop it: pkill -f {shlex.quote(os.path.join(c.app_dir, 'meetings') + ' server.py')}")
            return
        start_detached(c)


# ---------- Windows ----------
class Windows:
    def __init__(self, ctx):
        self.ctx = ctx
        self.pythonw = win_pythonw(ctx.python)
        # the jobs' environment (port, MEETINGS_HOME...): a task does not see user variables set after login, so the
        # launcher (service.py run) reads this file; it is found next to the app folder (default_env_file)
        self.env_file = os.path.join(ctx.unit_dir, "env.json")

    def query(self, job):
        rc, out = self.ctx.run(["schtasks", "/Query", "/TN", label(job, "windows"), "/XML"], mutate=False, quiet=True)
        return out if rc == 0 else None

    def install(self):
        c = self.ctx
        import json
        self._write_text(self.env_file, json.dumps(c.env(), indent=1, sort_keys=True) + "\n", "utf-8")
        for j in c.jobs():
            existing = self.query(j)
            if existing is not None and not task_is_ours(existing, c.app_dir):
                print(f"  skipped: a task named \"{label(j, 'windows')}\" exists and was not created by Meetings")
                continue
            tr = win_tr(j, self.pythonw, c.app_dir)
            if len(tr) > 261:
                print(f"  warning: the task command is {len(tr)} characters (schtasks allows 261); a shorter MEETINGS_HOME helps")
            if j.every_min == 0:
                xml = os.path.join(c.unit_dir, "dashboard-task.xml")
                user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
                start = dt.datetime.now().replace(microsecond=0).isoformat()
                text = render_task_xml(j, self.pythonw, c.app_dir, user, start)
                self._write_text(xml, text, "utf-16")  # schtasks reads UTF-16 task XML
                rc = c.run(schtasks_create(j, self.pythonw, c.app_dir, xml_path=xml), quiet=True)[0]
                if rc:  # some systems refuse logon triggers without admin rights: plain schedules instead
                    rc = c.run(schtasks_create(j, self.pythonw, c.app_dir, schedule="ONLOGON"),
                               quiet=True)[0]
                    if rc:
                        rc = c.run(schtasks_create(j, self.pythonw, c.app_dir, schedule="MINUTE"))[0]
                if rc:
                    c.failed = True
                else:   # new code after an upgrade: end the task, stop its server, start again
                    c.run(["schtasks", "/End", "/TN", label(j, "windows")], quiet=True)
                    if not c.dry:
                        stop_dashboard(effective_port(c))
                    c.run(["schtasks", "/Run", "/TN", label(j, "windows")])
            else:
                c.run(schtasks_create(j, self.pythonw, c.app_dir))

    def _write_text(self, path, text, encoding):
        """Our own files in APP_HOME\\service (task XML, job environment): replaced on every install."""
        if self.ctx.dry:
            print(f"  [dry-run] would write {path}")
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.new-{os.getpid()}"
        with open(tmp, "x", encoding=encoding) as f:
            f.write(text)
        os.replace(tmp, path)

    def _ours(self):
        return [j for j in self.ctx.jobs() if (q := self.query(j)) is not None and task_is_ours(q, self.ctx.app_dir)]

    def start(self):
        for j in self._ours():
            self.ctx.run(["schtasks", "/Change", "/TN", label(j, "windows"), "/ENABLE"])
        self.ctx.run(["schtasks", "/Run", "/TN", label(DASH, "windows")])

    def stop(self):
        for j in self._ours():
            self.ctx.run(["schtasks", "/Change", "/TN", label(j, "windows"), "/DISABLE"])
            self.ctx.run(["schtasks", "/End", "/TN", label(j, "windows")], quiet=True)

    def restart(self):
        self.ctx.run(["schtasks", "/End", "/TN", label(DASH, "windows")], quiet=True)
        if not self.ctx.dry:
            stop_dashboard(effective_port(self.ctx))
        self.ctx.run(["schtasks", "/Run", "/TN", label(DASH, "windows")])

    def uninstall(self):
        for j in self._ours():
            self.ctx.run(["schtasks", "/End", "/TN", label(j, "windows")], quiet=True)
            self.ctx.run(["schtasks", "/Delete", "/TN", label(j, "windows"), "/F"])  # unregisters the task only

    def status(self):
        rows = []
        for j in self.ctx.jobs():
            rc, out = self.ctx.run(["schtasks", "/Query", "/TN", label(j, "windows"), "/FO", "LIST"], mutate=False, quiet=True)
            m = re.search(r"^Status:\s*(.+)$", out, re.M)
            rows.append((j, (m.group(1).strip() if m else "registered") if rc == 0 else "not installed"))
        return rows


def start_detached(ctx):
    """Start the dashboard now as a plain background process (no service manager: CI runners, WSL, containers)."""
    port = effective_port(ctx)
    if dashboard_up(port):
        if ctx.dry:
            print(f"  [dry-run] would restart the dashboard on port {port} (new code)")
            return
        if not stop_dashboard(port):
            print(f"  The dashboard on port {port} did not stop; restart it yourself to use the new version.")
            return
        print(f"  Restarting the dashboard on port {port} with this version.")
    cmd = command(DASH, ctx.python, ctx.app_dir, ctx.platform)
    if ctx.platform == "windows":
        cmd[0] = win_python_console(cmd[0])
    if ctx.dry:
        print("  [dry-run] would start now: " + " ".join(shlex.quote(a) for a in cmd))
        return
    os.makedirs(ctx.logs, exist_ok=True)
    log = open(log_path(DASH, ctx.logs, ctx.platform), "a")
    kw = dict(cwd=ctx.app_dir, stdout=log, stderr=log, stdin=subprocess.DEVNULL, env={**os.environ, **ctx.env()})
    if ctx.platform == "windows":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:  # outlive the installer's console / job object when allowed
            subprocess.Popen(cmd, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), **kw)
        except OSError:
            subprocess.Popen(cmd, creationflags=flags, **kw)
    else:
        subprocess.Popen(cmd, start_new_session=True, **kw)
    print(f"  Started the dashboard directly on port {port} (it does not come back after a reboot by itself).")


def seed_config_port(ctx):
    """--port on a first install: write {"port": N} as a NEW config.json (never touches an existing one; the setup
    page merges into it), so the port holds wherever the dashboard is started from."""
    if not ctx.port or os.path.exists(paths.CONFIG):
        return
    if ctx.dry:
        print(f"  [dry-run] would create {paths.CONFIG} with port {int(ctx.port)}")
        return
    try:
        os.makedirs(os.path.dirname(paths.CONFIG), exist_ok=True)
        fd = os.open(paths.CONFIG, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write('{\n  "port": %d\n}\n' % int(ctx.port))
    print(f"  created {paths.CONFIG} (port {int(ctx.port)})")


def backend(ctx):
    return {"mac": Mac, "linux": Linux, "windows": Windows}[ctx.platform](ctx)


# ---------- the Windows launcher ----------
def default_env_file(app_dir=HERE):
    """APP_HOME/service/env.json for an app folder APP_HOME/app (or APP_HOME/versions/<v> when there is no link)."""
    for base in (os.path.dirname(app_dir), os.path.dirname(os.path.dirname(app_dir))):
        p = os.path.join(base, "service", "env.json")
        if os.path.exists(p):
            return p
    return None


def run_job(name, env_file=None):
    """`service.py run <job>`: run the job's script with python -X utf8 -I, output appended to its log, no window."""
    job = next((j for j in JOBS if j.name == name), None)
    if not job:
        sys.exit(f"unknown job: {name}")
    env = dict(os.environ)
    env_file = env_file or default_env_file()
    if env_file:
        import json
        try:
            with open(env_file, encoding="utf-8") as f:
                env.update({str(k): str(v) for k, v in json.load(f).items()})
        except (OSError, ValueError, AttributeError):
            pass
    logs = env.get("MEETING_LOG_DIR") or paths.LOGS
    os.makedirs(logs, exist_ok=True)
    cmd = command(job, win_python_console(sys.executable) if paths.PLATFORM == "windows" else sys.executable, HERE,
                  paths.PLATFORM)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if paths.PLATFORM == "windows":
        from meetings.core import compat
        compat.tie_children_to_me()   # ending the task ends the server too
    with open(log_path(job, logs, paths.PLATFORM), "a", encoding="utf-8") as log:
        log.write(f"--- {dt.datetime.now():%F %T} start\n")
        log.flush()
        return subprocess.call(cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                               creationflags=flags, env=env)


# ---------- command line ----------
def info(ctx):
    """key=value lines for the installers (also what is already there: notes, backups, finished setup)."""
    out = {"platform": ctx.platform, "app_home": paths.APP_HOME, "app_dir": ctx.app_dir, "notes": paths.NOTES,
           "logs": paths.LOGS, "config": paths.CONFIG, "port": effective_port(ctx), "python": ctx.python,
           "units": ctx.unit_dir, "version": paths.app_version()}
    notes = 0
    for sub in ("Inbox", "Reviewed"):
        for _, _, files in os.walk(os.path.join(paths.NOTES, sub)):
            notes += sum(f.endswith(".md") for f in files)
    out["notes_count"] = notes
    try:
        from meetings.store import backup
        out["backups"] = backup.DEST
        out["backup_count"] = len([f for f in os.listdir(backup.DEST) if backup.NAME.match(f)]) if os.path.isdir(backup.DEST) else 0
    except Exception:
        out["backups"], out["backup_count"] = "", 0
    try:
        with open(paths.CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        out["setup_done"] = int(bool(cfg.get("setup_done") or cfg.get("me")))
    except (OSError, ValueError):
        out["setup_done"] = 0
    return out


def print_status(ctx):
    print(f"Meetings background jobs ({ctx.platform}):")
    for j, s in backend(ctx).status():
        print(f"  {j.name:<10} {s:<34} {j.about}")
    port = effective_port(ctx)
    print(f"  dashboard  {'answering' if dashboard_up(port) else 'not answering'} on http://localhost:{port}/")
    print(f"  logs       {paths.LOGS}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Register Meetings' background jobs for this user (no admin rights).")
    ap.add_argument("action", choices=["install", "uninstall", "start", "stop", "restart", "status", "info", "run"])
    ap.add_argument("job", nargs="?", help="for `run`: the job name")
    ap.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
    ap.add_argument("--port", type=int, help="pin the dashboard port (MEETING_DASH_PORT) in the jobs")
    ap.add_argument("--python", help="interpreter for the jobs (default: the one running this)")
    ap.add_argument("--app-dir", help="the app folder (with meetings/) the jobs run (default: APP_HOME/app)")
    ap.add_argument("--env-file", help="for `run`: JSON environment saved by install (Windows)")
    a = ap.parse_args(argv)
    if a.action == "run":
        return run_job(a.job or "", a.env_file)
    ctx = Ctx(dry=a.dry_run, app_dir=a.app_dir, python=a.python, port=a.port)
    if a.action in ("install", "start") and ctx.port is None:
        ctx.port = os.environ.get("MEETING_DASH_PORT") or previous_port(ctx)  # keep a port pinned earlier
    if a.action == "info":
        for k, v in info(ctx).items():
            print(f"{k}={v}")
        return 0
    if a.action == "status":
        print_status(ctx)
        return 0
    b = backend(ctx)
    if a.action == "install":
        if not os.path.exists(os.path.join(ctx.app_dir, "src", "meetings", "__main__.py")) and not ctx.dry:
            sys.exit(f"no src/meetings/ package in {ctx.app_dir}: install the app first (install.sh / install.ps1)")
        print(f"Installing Meetings background jobs ({ctx.platform}{', dry run' if ctx.dry else ''})")
        print(f"  python {ctx.python}\n  app    {ctx.app_dir}\n  units  {ctx.unit_dir}")
        make_skeleton(ctx)
        seed_config_port(ctx)
        b.install()
        if os.environ.get("CI") or ctx.failed:  # no login session to run the jobs: start the dashboard directly
            if ctx.failed:
                print("  the dashboard job could not be registered here; starting the dashboard directly instead")
            wait_for_dashboard(effective_port(ctx), 0 if ctx.dry else 10)
            start_detached(ctx)
    elif a.action == "uninstall":
        print(f"Unregistering Meetings background jobs{' (dry run)' if ctx.dry else ''}")
        b.uninstall()
        print("Your notes and the app are kept. Delete them yourself if you want:")
        print(f"  notes     {paths.NOTES}\n  app       {paths.APP_HOME}\n  logs      {paths.LOGS}\n  cache     {paths.CACHE}")
    else:
        getattr(b, a.action)()
    return 0


if __name__ == "__main__":
    sys.exit(main())
