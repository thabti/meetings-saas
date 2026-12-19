"""`meetings uninstall`: stop the background service, offer a fresh backup, then ask, part by part, what to remove.

Defaults keep everything. Notes and backups need a typed confirmation, and notes are only removed after a verified
backup made in this run (or when the user types that they want no backup). Without a terminal (a script, CI) it only
stops the service and prints the folders. The app never deletes anything on its own; only this, on request.

Safety: a path is removed only if it is one of the app's own folders, never the home folder, a drive root or
Documents itself; the notes folder must look like a Meetings notes folder (Inbox or Digests inside it); from the
backups folder only the backup files themselves are removed.
"""
import datetime as dt
import os
import re
import shutil
import sys

from meetings.core import paths

BACKUP_NAME = re.compile(r"^meeting-notes-\d{8}-\d{6}\.tar\.gz(\.partial)?$")


# ---------- what is there ----------
def size_of(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for d, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
    return total


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def count_notes(notes):
    return sum(1 for sub in ("Inbox", "Reviewed") for _, _, fs in os.walk(os.path.join(notes, sub)) for f in fs if f.endswith(".md"))


def backup_files(folder):
    try:
        return sorted(os.path.join(folder, f) for f in os.listdir(folder) if BACKUP_NAME.match(f))
    except OSError:
        return []


def command_path():
    return (os.path.join(paths.APP_HOME, "bin") if paths.PLATFORM == "windows"
            else os.path.join(paths.HOME, ".local", "bin", "meetings"))


def inventory(backup_dir=None):
    """Every part that can be removed: {key: {label, path(s), exists, size, note}}."""
    from meetings.store import backup
    bdir = backup_dir or backup.DEST
    bfiles = backup_files(bdir)
    parts = {
        "app": {"label": "App, settings and old versions", "paths": [paths.APP_HOME]},
        "logs": {"label": "Logs and cache", "paths": [paths.LOGS, paths.CACHE]},
        "command": {"label": "The `meetings` command", "paths": [command_path()]},
        "notes": {"label": "Your notes", "paths": [paths.NOTES]},
        "backups": {"label": "Your backups", "paths": bfiles, "folder": bdir},
    }
    for p in parts.values():
        p["paths"] = [x for x in dict.fromkeys(p["paths"]) if x and os.path.exists(x)]
        # logs/cache inside the app folder (Windows) go with the app
        if p is not parts["app"]:
            p["paths"] = [x for x in p["paths"] if not _inside(x, paths.APP_HOME) or p is parts["command"] and paths.PLATFORM == "windows"]
        p["exists"] = bool(p["paths"])
        p["size"] = sum(size_of(x) for x in p["paths"])
    parts["notes"]["count"] = count_notes(paths.NOTES) if parts["notes"]["exists"] else 0
    parts["backups"]["count"] = len(bfiles)
    return parts


def _inside(path, folder):
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(folder)]) == os.path.abspath(folder)
    except ValueError:
        return False


# ---------- safety ----------
def forbidden(path):
    """Paths that must never be removed, whatever the settings say."""
    p = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
    home = os.path.normcase(os.path.abspath(paths.HOME)).rstrip("\\/")
    bad = {home, os.path.normcase(os.path.join(home, "Documents")), os.path.normcase(os.path.join(home, "Desktop")),
           os.path.normcase(os.path.join(home, "Library")), os.path.normcase(os.path.join(home, ".local")),
           os.path.normcase(os.path.join(home, ".local", "bin")), os.path.normcase(os.path.join(home, ".local", "share"))}
    if p in bad or len(p) <= 3 or home.startswith(p + os.sep) or p == os.path.normcase(os.path.dirname(home)):
        return True
    return False


def safe_to_remove(key, path):
    """(ok, reason)."""
    if forbidden(path):
        return False, "a system or home folder"
    if key == "notes" and not any(os.path.isdir(os.path.join(path, x)) for x in ("Inbox", "Digests", "Reviewed")):
        return False, "it doesn't look like a Meetings notes folder (no Inbox or Digests inside)"
    if key == "backups" and not BACKUP_NAME.match(os.path.basename(path)):
        return False, "not a Meetings backup file"
    if key == "command" and paths.PLATFORM != "windows":
        if os.path.basename(path) != "meetings":
            return False, "not the meetings command"
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read().replace("\\", "/")
            mine = paths.APP_HOME.replace("\\", "/").rstrip("/") + "/" in text   # any separator, any OS
        except OSError:
            mine = False
        if not mine:
            return False, "it belongs to another Meetings install"
    return True, ""


def remove(key, path, dry=False):
    ok, why = safe_to_remove(key, path)
    if not ok:
        return False, f"kept {path}: {why}"
    if dry:
        return True, f"would remove {path}"
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as ex:
        return False, f"could not remove {path}: {ex}"
    return True, f"removed {path}"


def remove_from_user_path(folder, dry=False):
    """Windows: take Meetings' bin folder out of the user PATH."""
    if paths.PLATFORM != "windows":
        return None
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        try:
            cur, kind = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            return False
        parts = [x for x in cur.split(";") if x]
        keep = [x for x in parts if os.path.normcase(os.path.expandvars(x).rstrip("\\")) != os.path.normcase(folder.rstrip("\\"))]
        if keep == parts:
            return False
        if not dry:
            winreg.SetValueEx(k, "Path", 0, kind, ";".join(keep))
    return True


# ---------- the conversation ----------
def ask(q, default=False):
    a = input(f"{q} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not a else a in ("y", "yes")


def typed(q, word):
    return input(f"{q}\n  Type {word!r} to confirm, or press Enter to keep: ").strip().lower() == word


def run(argv=(), service_uninstall=None, out=print):
    dry = "--dry-run" in argv
    if service_uninstall:
        service_uninstall()
    parts = inventory()
    out("\nWhat Meetings has on this computer:")
    for k, p in parts.items():
        extra = (f", {plural(p['count'], 'note')}" if k == "notes" else f", {plural(p['count'], 'backup')} in {p['folder']}" if k == "backups" else "")
        where = p["paths"][0] if p["paths"] and k != "backups" else ""
        out(f"  {'•' if p['exists'] else '·'} {p['label']}: " + (f"{human(p['size'])}{extra}  {where}" if p["exists"] else "none"))
    if not sys.stdin or not sys.stdin.isatty() or "--keep-all" in argv:
        out("\nThe background service is stopped. Nothing was deleted (run `meetings uninstall` in a terminal to choose what to remove).")
        return 0

    out("\nEverything is kept unless you say otherwise.\n")
    pick = {k: False for k in parts}
    for k in ("app", "logs", "command"):
        if parts[k]["exists"]:
            pick[k] = ask(f"Remove {parts[k]['label'].lower()}?")
    if parts["notes"]["exists"]:
        pick["notes"] = typed(f"Remove YOUR NOTES ({plural(parts['notes']['count'], 'note')}, {human(parts['notes']['size'])}) at "
                              f"{paths.NOTES}? This can't be undone.", "delete my notes")
    if parts["backups"]["exists"]:
        pick["backups"] = typed(f"Remove your {plural(parts['backups']['count'], 'backup')} ({human(parts['backups']['size'])}) "
                                f"from {parts['backups']['folder']}?", "delete backups")

    # a fresh, verified backup before anything with data goes; outside the backups folder if that is being removed
    backup_ok, backup_path = None, None
    if parts["notes"]["exists"]:
        want = True if pick["notes"] else ask("Make a fresh backup of your notes first?", True)
        if want:
            from meetings.store import backup
            if pick["backups"]:
                backup.DEST = os.path.join(paths.HOME, "Desktop" if os.path.isdir(os.path.join(paths.HOME, "Desktop")) else "",
                                           f"Meetings final backup {dt.date.today()}")
                out(f"  Your backups are being removed, so this one goes to {backup.DEST}")
            if dry:
                out(f"  would back up {paths.NOTES} to {backup.DEST}")
                backup_ok = True
            else:
                out("  Backing up…")
                r = backup.backup(force=True)
                backup_ok = bool(r.get("ok"))
                backup_path = r.get("path") if backup_ok else None
                out(f"  {'✓ Saved and verified' if backup_ok else '✗ Backup failed'}: {r.get('path') or r.get('error')}")
        if pick["notes"] and not backup_ok:
            if not typed("There is no verified backup from this run. Remove your notes anyway?", "no backup"):
                pick["notes"] = False
                out("  Keeping your notes.")

    chosen = [k for k, v in pick.items() if v]
    if not chosen:
        out("\nNothing removed. The background service is stopped; `meetings start` turns it back on.")
        if backup_path:
            out(f"Your latest backup: {backup_path}")
        return 0
    out("\nAbout to remove: " + ", ".join(parts[k]["label"].lower() for k in chosen))
    if not ask("Go ahead?"):
        out("Nothing removed.")
        return 0
    order = [k for k in ("backups", "notes", "logs", "command", "app") if pick[k]]   # the app (this code) last
    for k in order:
        for p in parts[k]["paths"]:
            ok, msg = remove(k, p, dry)
            out(("  ✓ " if ok else "  ! ") + msg)
        if k == "command" and paths.PLATFORM == "windows":
            if remove_from_user_path(command_path(), dry):
                out("  ✓ removed it from your user PATH")
    kept = [parts[k]["label"].lower() for k in parts if parts[k]["exists"] and not pick[k]]
    if kept:
        out("Kept: " + ", ".join(kept))
    if backup_path:
        out(f"Your latest backup: {backup_path} (restore it after a new install: Settings → Backup, or backup.py --restore)")
    out("Done. Also remove the desktop app if you installed it (in its window: ⋮ → Uninstall Meetings).")
    return 0
