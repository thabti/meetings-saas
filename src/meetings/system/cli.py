#!/usr/bin/env python3
"""The `meetings` command (macOS, Linux, Windows): control the background jobs and open the dashboard.

    meetings status            jobs, dashboard, folders
    meetings start | stop      start everything / stop everything and keep it off (also after login) until start
    meetings restart           restart the dashboard (e.g. after editing config.json)
    meetings open [setup]      open the dashboard (or the setup page) in the browser
    meetings logs [-n 40] [-f] the last lines of the logs (-f: keep following)
    meetings upgrade           download and install the newest version (keeps your notes and settings)
    meetings uninstall         stop the background jobs, offer a backup, then ask what to remove (keeps everything
                               by default; --keep-all: only stop the jobs; --dry-run: only show what would happen)
    meetings restore [FILE]    bring back notes and settings from a backup (lists the ones it finds; adds only what
                               is missing here, never overwrites)
    meetings reset             delete all meeting data and start empty (backs up first; asks you to type DELETE;
                               keeps settings, API keys, backups and logs)
    meetings version           the installed version and where it came from

Installed as ~/.local/bin/meetings (macOS/Linux) or %LOCALAPPDATA%\\Meetings\\bin\\meetings.cmd (Windows), which run
`<python> -X utf8 -I <APP_HOME>/app/src/meetings` (the package folder; src/meetings/__main__.py).
"""
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import paths  # noqa: E402
from meetings.system import service  # noqa: E402

LOGS = ("dashboard.log", "sync.log", "prep.log", "meeting-refresh.log")


def ctx(dry=False):
    return service.Ctx(dry=dry, app_dir=HERE)


def url(page=""):
    return f"http://localhost:{service.effective_port(ctx())}/{page}"


def open_browser(u):
    """Google Chrome when installed (the dashboard installs as an app there), else the default browser."""
    if paths.PLATFORM == "mac":
        for app in ("/Applications/Google Chrome.app", os.path.expanduser("~/Applications/Google Chrome.app")):
            if os.path.isdir(app):
                return subprocess.call(["/usr/bin/open", "-a", app, u]) == 0
    elif paths.PLATFORM == "linux":
        for b in ("google-chrome-stable", "google-chrome"):
            if shutil.which(b):
                subprocess.Popen([b, u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return True
    try:
        from meetings.core import compat
        return compat.open_url(u)
    except Exception:  # noqa: BLE001 - compat missing or failing: the stdlib way
        import webbrowser
        return webbrowser.open(u)


def tail(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    return lines[-n:]


def logs(n=30, follow=False):
    files = [os.path.join(paths.LOGS, f) for f in LOGS]
    if not any(os.path.exists(p) for p in files):
        print(f"No logs yet in {paths.LOGS}")
    for p in files:
        lines = tail(p, n)
        if lines is not None:
            print(f"==> {p} <==")
            print("\n".join(lines))
            print()
    if not follow:
        return
    sizes = {p: os.path.getsize(p) if os.path.exists(p) else 0 for p in files}
    try:
        while True:
            time.sleep(1)
            for p in files:
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                if size > sizes[p]:
                    with open(p, "rb") as f:
                        f.seek(sizes[p])
                        sys.stdout.write(f"[{os.path.basename(p)}] " + f.read().decode("utf-8", "replace"))
                        sys.stdout.flush()
                sizes[p] = size
    except KeyboardInterrupt:
        pass


def source_info():
    """What the installer recorded in this version's folder (.install-source: key=value lines)."""
    out = {}
    try:
        with open(os.path.join(HERE, ".install-source"), encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k:
                    out[k] = v
    except OSError:
        pass
    return out


def version():
    src = source_info()
    print(f"Meetings {paths.app_version()} ({os.path.basename(os.path.realpath(HERE))})")
    print(f"  app     {os.path.realpath(HERE)}")
    if src:
        print(f"  source  {src.get('source', '?')} (repo {src.get('repo', '?')}, ref {src.get('ref', '?')}), "
              f"installed {src.get('installed', '?')}")
    print(f"  python  {sys.executable} ({sys.version.split()[0]})")


def restore(argv):
    """Pick a backup (or pass its path) and add everything this computer is missing from it."""
    from meetings.store import backup
    path = next((a for a in argv if not a.startswith("--")), "")
    if not path:
        found = backup.find_backups()
        if not found:
            print(f"No backups found in {backup.DEST}, the Desktop or Downloads.\n"
                  "Pass the file: meetings restore /path/to/meeting-notes-YYYYmmdd-HHMMSS.tar.gz")
            return 1
        print("Backups found on this computer (newest first):")
        for i, r in enumerate(found[:12], 1):
            c = r.get("counts") or {}
            print(f"  {i:>2}. {r['created'][:16].replace('T', ' ')}  {c.get('notes', '?')} notes  "
                  f"{r['bytes'] / 1e6:.1f} MB  {r.get('host') or ''}\n      {r['path']}")
        if not sys.stdin.isatty():
            print("Run it in a terminal to choose one, or pass the file: meetings restore <path>")
            return 1
        a = input("Restore which one? [1] ").strip() or "1"
        if not a.isdigit() or not 1 <= int(a) <= min(12, len(found)):
            print("Nothing restored.")
            return 1
        path = found[int(a) - 1]["path"]
    print(f"Restoring from {path}\n  into {paths.NOTES}\n  (only what is missing here is added; nothing is overwritten)")
    if sys.stdin.isatty() and "--yes" not in argv and input("Go ahead? [Y/n] ").strip().lower() in ("n", "no"):
        print("Nothing restored.")
        return 0
    r = backup.restore(path)
    if not r.get("ok"):
        print(f"Not restored: {r.get('error')}")
        return 1
    print(f"✓ {r['summary']}.")
    if r.get("settings_added"):
        print("  settings added: " + ", ".join(r["settings_added"]))
    try:
        service.backend(ctx()).restart()   # pick up restored settings
        print(f"Dashboard restarted: {url()}")
    except Exception:
        print("Restart the dashboard to see everything: meetings restart")
    return 0


def latest_installer(repo, ref, windows):
    """Download the newest installer of the repo (so an upgrade never depends on the installed version's own
    installer knowing the new layout). A new file in the cache; None when offline."""
    import time
    import urllib.request
    name = "install.ps1" if windows else "install.sh"
    url = f"https://raw.githubusercontent.com/{repo}/{ref}/{name}"
    dest = os.path.join(paths.cache("installer"), f"{time.strftime('%Y%m%dT%H%M%S')}-{name}")
    try:
        with urllib.request.urlopen(url, timeout=30) as r, open(dest, "xb") as f:
            f.write(r.read())
        return dest
    except OSError as ex:
        print(f"Couldn't download the latest installer ({ex}); using this version's own.")
        return None


def upgrade(dry=False):
    """Run the newest installer: it fetches the newest code into a new versions/ folder, backs up first, switches the
    app pointer and restarts the jobs. Nothing is deleted."""
    src = source_info()
    env = {**os.environ}
    for k in ("repo", "ref"):
        if src.get(k):
            env.setdefault(f"MEETINGS_{k.upper()}", src[k])
    repo, ref = env.get("MEETINGS_REPO") or "thabti/meetings", env.get("MEETINGS_REF") or "main"
    if not os.environ.get("MEETINGS_REF") and re.match(r"v\d", ref):   # installed from a release: go to the newest one
        from meetings.system import updates
        try:
            ref = env["MEETINGS_REF"] = updates.latest_release(repo)["tag"]
        except (OSError, ValueError) as ex:
            print(f"Couldn't find the newest release ({ex}); reinstalling {ref}.")
    windows = paths.PLATFORM == "windows"
    local = src.get("source", "")[len("local:"):] if src.get("source", "").startswith("local:") else ""
    if local and os.path.exists(os.path.join(local, "install.ps1" if windows else "install.sh")):
        script, extra = os.path.join(local, "install.ps1" if windows else "install.sh"), ["--from-here"]
        if windows:
            env["MEETINGS_FROM_HERE"] = "1"
    else:
        script = latest_installer(repo, ref, windows) or os.path.join(HERE, "install.ps1" if windows else "install.sh")
        extra = []
    if windows:
        if dry:
            env["MEETINGS_DRY_RUN"] = "1"
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    else:
        cmd = ["sh", script, *extra, "--no-open", *(["--dry-run"] if dry else [])]
    print("Running: " + " ".join(cmd))
    return subprocess.call(cmd, env=env)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv.pop(0) if argv else "status"
    dry = "--dry-run" in argv
    if cmd in ("status", ""):
        service.print_status(ctx())
        print(f"  notes      {paths.NOTES}\n  settings   {paths.CONFIG}")
        print("\nCommands: meetings status | start | stop | restart | open | logs | restore | upgrade | uninstall | version")
    elif cmd in ("start", "on"):
        service.backend(ctx(dry)).start()
        print(f"Started. Dashboard: {url()}")
    elif cmd in ("stop", "off"):
        service.backend(ctx(dry)).stop()
        print("Stopped, and kept off after login. Turn back on with: meetings start")
    elif cmd == "restart":
        service.backend(ctx(dry)).restart()
        print(f"Restarted. Dashboard: {url()}")
    elif cmd == "open":
        open_browser(url("setup" if argv and argv[0] == "setup" else ""))
    elif cmd == "logs":
        n = int(argv[argv.index("-n") + 1]) if "-n" in argv[:-1] else 30
        logs(n, follow="-f" in argv)
    elif cmd == "upgrade":
        return upgrade(dry)
    elif cmd == "restore":
        return restore(argv)
    elif cmd == "reset":
        from meetings.store import reset
        return reset.main(argv)
    elif cmd == "uninstall":
        from meetings.system import uninstaller
        flags = ["--dry-run"] if dry else []
        return uninstaller.run(argv, service_uninstall=lambda: service.main(["uninstall", *flags, "--app-dir", HERE]))
    elif cmd == "install":
        extra = ["--app-dir", HERE]
        link = os.path.join(paths.APP_HOME, "python")  # the interpreter link the installer made (macOS/Linux)
        if cmd == "install" and "--python" not in argv and os.path.exists(link) and paths.PLATFORM != "windows":
            extra += ["--python", link]
        return service.main([cmd, *argv, *extra])
    elif cmd == "version":
        version()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
