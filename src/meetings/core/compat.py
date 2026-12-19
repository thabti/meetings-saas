"""The few things that differ between macOS, Linux and Windows: file locks, stopping a process tree, opening a file
or link, and desktop notifications. Stdlib only; every function degrades quietly where a system lacks the feature."""
import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from meetings.core import paths

WINDOWS = os.name == "nt"
TMP = tempfile.gettempdir()   # neutral working folder for tools (was /tmp)


_SHIM = re.compile(r'"%~?dp0%?\\?([^"%]+)"\s*%\*')   # npm's cmd shim: ... "%dp0%\node_modules\pkg\cli.js" %*


def argv(cmd, windows=None):
    """The command to start an outside tool (claude, codex, gwscli…) with. On Windows a tool installed with npm is a
    `.cmd` file; starting one goes through cmd.exe, which mangles arguments with quotes, & | < > ^ % (our JSON schemas,
    prompts) and caps the line at 8191 characters. So an npm shim is run the way npm itself runs it: node + its
    script (or the .exe it wraps). Anything else, and every other system, is returned unchanged."""
    windows = WINDOWS if windows is None else windows
    cmd = list(cmd)
    if not (windows and cmd and str(cmd[0]).lower().endswith((".cmd", ".bat"))):
        return cmd
    shim = str(cmd[0])
    try:
        with open(shim, encoding="utf-8", errors="replace") as f:
            m = None
            for m in _SHIM.finditer(f.read()):
                pass   # the last match is the program line
    except OSError:
        return cmd
    if not m:
        return cmd
    here = os.path.dirname(shim)
    target = os.path.normpath(os.path.join(here, m.group(1).replace("\\", os.sep).replace("/", os.sep)))
    if not os.path.isfile(target):
        return cmd
    if target.lower().endswith(".exe"):
        return [target, *cmd[1:]]
    node = os.path.join(here, "node.exe")
    node = node if os.path.isfile(node) else (shutil.which("node") or "")
    return [node, target, *cmd[1:]] if node else cmd
if WINDOWS:
    import msvcrt
else:
    import fcntl


# ---------- file locks (one writer at a time; same API on every system) ----------
def lock(f, blocking=True):
    """Exclusive lock on an open file. Non-blocking: raises BlockingIOError when someone else holds it."""
    if not WINDOWS:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    pos = f.tell()
    f.seek(0)
    try:
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not blocking:
                    raise BlockingIOError("locked by another process") from None
                __import__("time").sleep(0.2)
    finally:
        f.seek(pos)


def unlock(f):
    if not WINDOWS:
        fcntl.flock(f, fcntl.LOCK_UN)
        return
    pos = f.tell()
    f.seek(0)
    with contextlib.suppress(OSError):
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    f.seek(pos)


@contextlib.contextmanager
def locked(path, blocking=True):
    """with locked(".../.lock"): ...   (yields False instead of waiting when blocking=False and it's taken)"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a") as f:
        try:
            lock(f, blocking)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            unlock(f)


# ---------- child processes ----------
def session_kwargs():
    """Popen arguments that put a child (and what it starts) in its own group, so it can be stopped as a whole."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_tree(pid):
    """Stop a process and everything it started."""
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)
        try:
            if sig == signal.SIGKILL:
                os.waitpid(pid, 0)
            else:
                _wait(pid, 5)
            return
        except (ChildProcessError, TimeoutError):
            continue


def _wait(pid, secs):
    import time
    end = time.time() + secs
    while time.time() < end:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            return
        time.sleep(0.1)
    raise TimeoutError


def tie_children_to_me():
    """Windows: put this process in a job object that ends every process it starts when it ends (killed by the task
    scheduler, Ctrl-C, a crash). POSIX does the same with process groups and the stop handlers in jobs.py."""
    if not WINDOWS or getattr(tie_children_to_me, "handle", None):
        return
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                   "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    job = k32.CreateJobObjectW(None, None)
    if not job:
        return
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) and \
            k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        tie_children_to_me.handle = job   # kept open for the life of this process; closing it ends the children


def stop_signals():
    """The signals that mean 'this job is being stopped' on this system."""
    return [s for s in (getattr(signal, n, None) for n in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK")) if s is not None]


# ---------- the desktop ----------
def _detached(cmd):
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **session_kwargs())
        return True
    except OSError:
        return False


def open_path(path, reveal=False):
    """Open a file in its app, or show it in the file manager (reveal)."""
    if paths.PLATFORM == "mac":
        return _detached(["/usr/bin/open", *(["-R"] if reveal else []), path])
    if WINDOWS:
        if reveal:
            return _detached(["explorer", "/select,", os.path.normpath(path)])
        try:
            os.startfile(path)  # noqa: S606  (the user's own file, opened on request)
            return True
        except OSError:
            return False
    target = os.path.dirname(path) if reveal else path
    return bool(shutil.which("xdg-open")) and _detached(["xdg-open", target])


def open_app(name):
    """Open (or bring forward) an installed app by name. macOS only; False elsewhere."""
    if paths.PLATFORM != "mac":
        return False
    return _detached(["/usr/bin/open", "-a", name])


def open_url(url):
    """The default browser (the page itself can't: popup blockers)."""
    if paths.PLATFORM == "mac":
        return _detached(["/usr/bin/open", url])
    import webbrowser
    return webbrowser.open(url)


def _mac_notifier_app():
    """Build (once) a tiny LSUIElement .app bundle with Meetings' icon so macOS Notification Center shows our icon."""
    app = os.path.join(paths.APP_HOME, "MeetingsNotifier.app")
    applet = os.path.join(app, "Contents", "MacOS", "applet")
    icns = os.path.join(app, "Contents", "Resources", "applet.icns")
    icon_src = os.path.join(paths.HERE, "src", "meetings", "ui", "brand", "icon-1024.png")
    if os.path.isfile(applet) and os.path.isfile(icns):
        if not os.path.isfile(icon_src) or os.path.getmtime(icns) >= os.path.getmtime(icon_src):
            return applet
    import plistlib
    import tempfile
    os.makedirs(paths.APP_HOME, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="meetings-notifier-") as td:
        tmp_app = os.path.join(td, "MeetingsNotifier.app")
        script = (
            'on run argv\n'
            '  if (count of argv) >= 2 then\n'
            '    display notification (item 1 of argv) with title (item 2 of argv)\n'
            '  else if (count of argv) = 1 then\n'
            '    display notification (item 1 of argv) with title "Meetings"\n'
            '  end if\n'
            'end run\n'
        )
        subprocess.run(["osacompile", "-o", tmp_app, "-e", script], check=True, capture_output=True, timeout=20)
        if os.path.isfile(icon_src):
            iconset = os.path.join(td, "AppIcon.iconset")
            os.makedirs(iconset, exist_ok=True)
            for sz in (16, 32, 128, 256, 512):
                subprocess.run(["sips", "-z", str(sz), str(sz), icon_src, "--out", os.path.join(iconset, f"icon_{sz}x{sz}.png")],
                               check=True, capture_output=True, timeout=15)
                subprocess.run(["sips", "-z", str(sz * 2), str(sz * 2), icon_src, "--out", os.path.join(iconset, f"icon_{sz}x{sz}@2x.png")],
                               check=True, capture_output=True, timeout=15)
            subprocess.run(["iconutil", "-c", "icns", iconset, "-o", os.path.join(tmp_app, "Contents", "Resources", "applet.icns")],
                           check=True, capture_output=True, timeout=15)
        plist_path = os.path.join(tmp_app, "Contents", "Info.plist")
        with open(plist_path, "rb") as f:
            pl = plistlib.load(f)
        pl["CFBundleIdentifier"] = "com.meetings.notifier"
        pl["CFBundleName"] = "Meetings"
        pl["CFBundleDisplayName"] = "Meetings"
        pl["CFBundleIconFile"] = "applet"
        pl["LSUIElement"] = True
        with open(plist_path, "wb") as f:
            plistlib.dump(pl, f)
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", tmp_app], capture_output=True, timeout=15)
        if os.path.exists(app):
            shutil.rmtree(app, ignore_errors=True)
        shutil.move(tmp_app, app)
    lsreg = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    if os.path.isfile(lsreg):
        subprocess.run([lsreg, "-f", app], capture_output=True, timeout=15)
    return applet if os.path.isfile(applet) else ""


def notify(message, title="Meetings"):
    """A desktop notification; silently nothing where the system has no way to show one."""
    message, title = str(message)[:240], str(title)[:80]
    try:
        if paths.PLATFORM == "mac":
            applet = ""
            try:
                applet = _mac_notifier_app()
            except (OSError, subprocess.SubprocessError):
                applet = ""
            if applet:
                r = subprocess.run([applet, message, title], capture_output=True, timeout=15)
                if r.returncode == 0:
                    return
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
            subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                           capture_output=True, timeout=15)
        elif WINDOWS:
            ps = ("Add-Type -AssemblyName System.Windows.Forms;$n=New-Object System.Windows.Forms.NotifyIcon;"
                  "$n.Icon=[System.Drawing.SystemIcons]::Information;$n.Visible=$true;"
                  "$n.ShowBalloonTip(8000,$env:MEETINGS_T,$env:MEETINGS_M,'Info');Start-Sleep 9;$n.Dispose()")
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                             env={**os.environ, "MEETINGS_T": title, "MEETINGS_M": message},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            icon = os.path.join(paths.HERE, "src", "meetings", "ui", "brand", "icons", "256.png")
            cmd = ["notify-send", "-a", "Meetings"] + (["-i", icon] if os.path.isfile(icon) else []) + [title, message]
            subprocess.run(cmd, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


if __name__ == "__main__" and len(sys.argv) > 1:   # python compat.py notify "text"
    notify(sys.argv[2] if len(sys.argv) > 2 else "Test", "Meetings")
