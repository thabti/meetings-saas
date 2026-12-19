#!/usr/bin/env python3
"""Reset: delete all meeting data and start empty (Settings -> Danger zone, or `meetings reset`).

The one place besides the guided uninstaller that deletes data, and only when you type DELETE. It always makes a fresh,
verified backup first and stops if that fails, so Settings -> Backups -> Restore brings everything back.

Deleted, inside the notes folder: Inbox, Reviewed (the notes), Digests (summaries, actions, projects, every AI result,
ticks, owners, pins, chat, the work queue), Attachments, Drop (transcripts waiting to be imported), and the attachment
previews in the cache. Kept: your settings (config.json), API keys, backups, logs and the app itself. The empty folders
are made again, so the dashboard keeps working and new notes arrive as before.
"""
import os
import shutil

from meetings.core import paths
from meetings.system.uninstaller import forbidden

WORD = "DELETE"
PARTS = ("Inbox", "Reviewed", "Digests", "Attachments", "Drop")   # inside the notes folder
REMAKE = ("Inbox", "Reviewed", os.path.join("Digests", "state"))  # made again, empty


def _inside(path, folder):
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(folder)]) == os.path.abspath(folder)
    except ValueError:
        return False


def _size(path):
    n = files = 0
    for dirpath, _, names in os.walk(path):
        for f in names:
            try:
                n += os.path.getsize(os.path.join(dirpath, f))
                files += 1
            except OSError:
                pass
    return n, files


def targets(notes=None, cache=None):
    """[(label, path)] that a reset deletes and that exist now."""
    notes, cache = notes or paths.NOTES, cache or paths.CACHE
    out = [(p, os.path.join(notes, p)) for p in PARTS]
    out.append(("attachment previews", os.path.join(cache, "att-previews")))
    return [(k, p) for k, p in out if os.path.lexists(p)]


def inventory(notes=None, cache=None):
    """What a reset would delete, for the confirmation: folders, files, bytes, notes."""
    rows, total, files = [], 0, 0
    for k, p in targets(notes, cache):
        n, f = _size(p)
        rows.append({"label": k, "path": p, "bytes": n, "files": f})
        total, files = total + n, files + f
    notes = notes or paths.NOTES
    count = sum(1 for sub in ("Inbox", "Reviewed") for _, _, fs in os.walk(os.path.join(notes, sub))
                for f in fs if f.endswith(".md"))
    return {"notes_folder": notes, "parts": rows, "bytes": total, "files": files, "notes": count,
            "kept": ["settings (config.json)", "API keys", "backups", "logs", "the app"], "word": WORD}


def check(notes, backup_dir=""):
    """Why a reset must not run here, or "" when it may."""
    if forbidden(notes):
        return f"{notes} is a system or home folder"
    if not any(os.path.isdir(os.path.join(notes, x)) for x in ("Inbox", "Digests", "Reviewed")):
        return f"{notes} doesn't look like a Meetings notes folder (no Inbox, Reviewed or Digests inside)"
    for part in PARTS:
        if backup_dir and _inside(backup_dir, os.path.join(notes, part)):
            return f"the backup folder {backup_dir} is inside {part}; choose another backup folder first"
    return ""


def reset(confirm, notes=None, cache=None, make_backup=None):
    """Back up, then delete the meeting data and make the empty folders again. `confirm` must be WORD.
    Returns {"ok", "backup", "removed": [...], "errors": [...]} or {"ok": False, "error"}."""
    notes, cache = notes or paths.NOTES, cache or paths.CACHE
    if confirm != WORD:
        return {"ok": False, "error": f"Type {WORD} to confirm."}
    if make_backup is None:
        from meetings.store import backup as _b
        make_backup, dest = (lambda: _b.backup(force=True)), _b.DEST
    else:
        dest = ""
    why = check(notes, dest)
    if why:
        return {"ok": False, "error": f"Nothing deleted: {why}."}
    b = make_backup()
    if not b.get("ok"):
        return {"ok": False, "error": f"Nothing deleted: the backup failed ({b.get('error') or 'unknown error'})."}
    removed, errors = [], []
    for label, p in targets(notes, cache):
        if forbidden(p) or not (_inside(p, notes) or _inside(p, cache)):
            errors.append(f"kept {p}: outside the notes folder")
            continue
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
            removed.append(p)
        except OSError as ex:
            errors.append(f"could not delete {p}: {ex}")
    for sub in REMAKE:
        os.makedirs(os.path.join(notes, sub), exist_ok=True)
    return {"ok": not errors, "backup": b.get("path") or b.get("file"), "removed": removed, "errors": errors,
            **({"error": "; ".join(errors)} if errors else {})}


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def main(argv=()):
    """`meetings reset`: show what goes, ask for DELETE, back up, delete."""
    import sys
    inv = inventory()
    print(f"Reset Meetings: delete all meeting data in {inv['notes_folder']}")
    for r in inv["parts"]:
        print(f"  • {r['label']}: {r['files']} files, {human(r['bytes'])}  {r['path']}")
    if not inv["parts"]:
        print("  (nothing to delete)")
        return 0
    print(f"  {inv['notes']} notes in all. Kept: " + ", ".join(inv["kept"]) + ".")
    print("  A verified backup is made first; `meetings restore` brings it back.")
    if "--yes-delete" in argv:
        word = WORD
    elif not sys.stdin or not sys.stdin.isatty():
        print("Run it in a terminal to confirm. Nothing deleted.")
        return 1
    else:
        word = input(f"\nType {WORD} to delete everything, or press Enter to keep: ").strip()
    if word != WORD:
        print("Nothing deleted.")
        return 0
    print("Backing up…")
    r = reset(word)
    if r.get("backup"):
        print(f"  ✓ backup: {r['backup']}")
    for p in r.get("removed", []):
        print(f"  ✓ deleted {p}")
    print(("Done: Meetings is empty. Restart it to clear the open dashboard: meetings restart" if r["ok"]
           else f"! {r.get('error')}"))
    return 0 if r["ok"] else 1
