#!/usr/bin/env python3
"""Backups of all meeting data, and restore from them. Local first: the notes folder is the working copy; backups go to
the backup folder (MEETINGS_BACKUP_DIR, config "backup_dir", iCloud Drive on a Mac that has it, else "Meetings Backups"
next to the notes folder). Point it at a synced folder (Dropbox, OneDrive, Google Drive) to keep copies off this computer.

Usage: meetings backup.py --now            back up now (skipped when nothing changed since the last backup)
       meetings backup.py --force          back up even if nothing changed
       meetings backup.py --list           list backups
       meetings backup.py --verify FILE    check a backup against its manifest
       meetings backup.py --find           backups found on this computer (backups folder, Desktop, Downloads)
       meetings backup.py --restore FILE   restore MISSING data from a backup (a name, or the full path of any backup file);
                                  never overwrites or deletes anything

A backup is one file: <iCloud Drive or next to the notes folder>/Meetings Backups/meeting-notes-<YYYYmmdd-HHMMSS>.tar.gz containing
  Meeting-Notes/...      every file of the notes folder (notes, summaries, actions, projects, logs, transcripts…)
  app/config.json        your settings (projects, hidden titles, AI order)
  manifest.json          when, from which computer, and every file with its size and sha256
Backups are never changed or deleted by this script. Restore only adds what is missing locally: missing files are
copied, and lines missing from the append-only logs (*.jsonl: ticks, owners, overrides, annotations, chat) are
appended. A file that exists locally with different content is left alone and reported.
"""
import datetime as dt
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import digest  # noqa: E402
from meetings.core import paths  # noqa: E402

ROOT = digest.ROOT
ICLOUD = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs")  # macOS: iCloud Drive when it is on


def _dest():
    from meetings.core import config
    chosen = os.environ.get("MEETINGS_BACKUP_DIR") or str(config.CFG.get("backup_dir") or "")
    if chosen:
        return os.path.abspath(os.path.expanduser(chosen))
    return (os.path.join(ICLOUD, "Meetings Backups") if os.path.isdir(ICLOUD)
            else os.path.join(os.path.dirname(paths.NOTES), "Meetings Backups"))


DEST = _dest()
CONFIG = paths.CONFIG
LOG = os.path.join(ROOT, "Digests", "state", "backups.jsonl")  # local record of backups made (not part of the fingerprint)
SKIP = re.compile(r"(^|/)(\.DS_Store|\.lock|\.[^/]*\.lock)$|\.partial$")
NAME = re.compile(r"^meeting-notes-(\d{8}-\d{6})\.tar\.gz$")


def _files():
    """(archive path, local path) for everything we back up."""
    out = []
    for dirpath, _, files in os.walk(ROOT):
        for f in sorted(files):
            p = os.path.join(dirpath, f)
            rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
            if not SKIP.search(rel) and os.path.isfile(p):
                out.append(("Meeting-Notes/" + rel, p))
    if os.path.isfile(CONFIG):
        out.append(("app/config.json", CONFIG))
    return sorted(out)


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def manifest():
    return _summary([{"path": a, "size": os.path.getsize(p), "sha256": _sha(p)} for a, p in _files()])


def _summary(files):
    fp = hashlib.sha256("\n".join(f"{f['path']} {f['sha256']}" for f in files
                                  if not f["path"].endswith("Digests/state/backups.jsonl")).encode()).hexdigest()
    return {"format": 1, "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "host": socket.gethostname().split(".")[0], "root": ROOT, "fingerprint": fp,
            "counts": {"files": len(files), "notes": sum(f["path"].startswith(("Meeting-Notes/Inbox/", "Meeting-Notes/Reviewed/"))
                                                        and f["path"].endswith(".md") for f in files),
                       "bytes": sum(f["size"] for f in files)},
            "files": files}


def available():
    """The backup folder exists or can be created (every system; no iCloud needed)."""
    d = DEST
    while d and not os.path.exists(d):
        d = os.path.dirname(d) if os.path.dirname(d) != d else ""
    return bool(d) and os.access(d, os.W_OK)


def _log_rows():
    try:
        with open(LOG, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except (OSError, ValueError):
        return []


def backup(force=False):
    """Write a new backup file; returns a dict describing it (or why it was skipped)."""
    if not available():
        return {"ok": False, "error": f"Can't write to the backup folder {DEST}. Choose another one (config \"backup_dir\")."}
    m = manifest()
    last = (_log_rows() or [{}])[-1]
    if not force and last.get("fingerprint") == m["fingerprint"] and os.path.exists(os.path.join(DEST, last.get("file", ""))):
        return {"ok": True, "skipped": True, "reason": "nothing changed since the last backup", "file": last.get("file")}
    os.makedirs(DEST, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"meeting-notes-{stamp}.tar.gz"
    final = os.path.join(DEST, name)
    if os.path.exists(final):
        return {"ok": False, "error": "a backup with this time already exists"}
    tmp = final + ".partial"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        # manifest.json first (quick to read for the backup list), then each file read ONCE: archived and hashed from
        # the same bytes; manifest-final.json at the end records exactly what was archived, so a log line appended
        # after the first manifest was made can't fail verification
        b = json.dumps(m, ensure_ascii=False, indent=1).encode()
        ti = tarfile.TarInfo("manifest.json"); ti.size = len(b); ti.mtime = int(dt.datetime.now().timestamp())
        tar.addfile(ti, io.BytesIO(b))
        files = []
        for a, p in _files():
            try:
                with open(p, "rb") as f:
                    data = f.read()
                ti = tar.gettarinfo(p, arcname=a)
            except OSError:
                continue   # vanished or unreadable since the listing
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
            files.append({"path": a, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        m = {**_summary(files), "created": m["created"]}
        b = json.dumps(m, ensure_ascii=False, indent=1).encode()
        ti = tarfile.TarInfo("manifest-final.json"); ti.size = len(b); ti.mtime = int(dt.datetime.now().timestamp())
        tar.addfile(ti, io.BytesIO(b))
    os.rename(tmp, final)  # final did not exist; the backup appears complete or not at all
    v = verify(final)
    row = {"file": name, "fingerprint": m["fingerprint"], "files": m["counts"]["files"], "bytes": os.path.getsize(final),
           "verified": v["ok"], "ts": m["created"]}
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"ok": v["ok"], **row, "path": final, **({} if v["ok"] else {"error": v.get("error")})}


def _ensure_local(path):
    """iCloud may keep only a placeholder (.name.icloud) when 'Optimize Mac Storage' is on: ask macOS to download it."""
    if os.path.exists(path):
        return True
    ph = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".icloud")
    if os.path.exists(ph):
        try:   # macOS iCloud only
            subprocess.run(["brctl", "download", path], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return False
        for _ in range(60):
            if os.path.exists(path):
                return True
            import time
            time.sleep(1)
    return os.path.exists(path)


def _resolve(name):
    """A backup in the backups folder by its name, or any backup file by its full path (e.g. one you moved, or the
    final backup the uninstaller left on your Desktop)."""
    name = os.path.expanduser(str(name or "").strip().strip('"'))
    if os.path.isabs(name) and os.path.isfile(name):
        if not name.endswith(".tar.gz"):
            raise ValueError("a Meetings backup is a .tar.gz file")
        return name
    base = os.path.basename(name)
    if not NAME.match(base):
        raise ValueError("not a backup file name")
    return os.path.join(DEST, base)


def find_backups(extra=()):
    """Backups this computer can see: the backups folder, the uninstaller's "Meetings final backup" folders on the
    Desktop / in the home folder, Downloads, and any extra folders. Newest first; each {path, file, created, counts}."""
    home = os.path.expanduser("~")
    folders = [DEST, *extra, os.path.join(home, "Downloads")]
    for base in (os.path.join(home, "Desktop"), home):
        try:
            folders += [os.path.join(base, d) for d in os.listdir(base) if d.startswith("Meetings final backup")]
        except OSError:
            pass
    seen, out = set(), []
    for d in dict.fromkeys(folders):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            p = os.path.join(d, f)
            if not NAME.match(f) or p in seen:
                continue
            seen.add(p)
            row = {"path": p, "file": f, "folder": d, "bytes": os.path.getsize(p),
                   "created": dt.datetime.strptime(NAME.match(f).group(1), "%Y%m%d-%H%M%S").astimezone().isoformat(timespec="seconds")}
            try:
                m = read_manifest(p)
                row.update({"host": m.get("host"), "counts": m.get("counts")})
            except (OSError, KeyError, ValueError, tarfile.TarError):
                row["error"] = "unreadable"
            out.append(row)
    return sorted(out, key=lambda r: r["file"], reverse=True)


def _merge_config(data, rep):
    """Settings from the backup that this computer doesn't have yet are added; settings you already have stay."""
    try:
        theirs = json.loads(data.decode("utf-8"))
    except ValueError:
        rep["kept_local"].append("app/config.json (unreadable in the backup)")
        return
    try:
        with open(CONFIG, encoding="utf-8") as f:
            mine = json.load(f)
    except (OSError, ValueError):
        rep["kept_local"].append("app/config.json (the local one is unreadable; left as it is)")
        return
    new = {k: v for k, v in theirs.items() if k not in mine and k != "port"}
    if not new:
        return
    tmp = CONFIG + f".restore-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({**mine, **new}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)   # config.json is the app's own settings file; only keys it lacked were added
    rep["settings_added"] = sorted(new)


def read_manifest(path):
    with tarfile.open(path, "r:gz") as tar:
        return json.load(tar.extractfile("manifest.json"))


def verify(path):
    try:
        path = path if os.path.isabs(path) else _resolve(path)
        if not _ensure_local(path):
            return {"ok": False, "error": "the backup is in iCloud but not downloaded yet (needs internet)"}
        with tarfile.open(path, "r:gz") as tar:   # one pass over the archive
            got, manifests = {}, {}
            for ti in tar:
                if not ti.isfile():
                    continue
                data = tar.extractfile(ti).read()
                if ti.name in ("manifest.json", "manifest-final.json"):
                    manifests[ti.name] = json.loads(data)
                else:
                    got[ti.name] = hashlib.sha256(data).hexdigest()
            m = manifests.get("manifest-final.json") or manifests["manifest.json"]   # older backups: only the first
            bad = sum(got.get(f["path"]) != f["sha256"] for f in m["files"])
        return {"ok": bad == 0, "files": len(m["files"]), "bad": bad, **({"error": f"{bad} files do not match"} if bad else {})}
    except (OSError, KeyError, ValueError, tarfile.TarError) as ex:
        return {"ok": False, "error": str(ex)}


def list_backups():
    out = []
    if not os.path.isdir(DEST):
        return out
    for f in os.listdir(DEST):
        local = NAME.match(f)
        cloud = re.match(r"^\.(meeting-notes-\d{8}-\d{6}\.tar\.gz)\.icloud$", f)
        if not (local or cloud):
            continue
        name = local.group(0) if local else cloud.group(1)
        stamp = NAME.match(name).group(1)
        row = {"file": name, "created": dt.datetime.strptime(stamp, "%Y%m%d-%H%M%S").astimezone().isoformat(timespec="seconds"),
               "downloaded": bool(local)}
        if local:
            p = os.path.join(DEST, name)
            row["bytes"] = os.path.getsize(p)
            try:
                m = read_manifest(p)
                row.update({"host": m.get("host"), "counts": m.get("counts")})
            except (OSError, KeyError, ValueError, tarfile.TarError):
                row["error"] = "unreadable"
        out.append(row)
    return sorted(out, key=lambda r: r["file"], reverse=True)


def status():
    rows = _log_rows()
    last = rows[-1] if rows else None
    return {"available": available(), "dir": DEST, "last": last, "backups": list_backups()[:30]}


def restore(name):
    """Add what is missing locally from a backup. Never overwrites or deletes."""
    try:
        path = _resolve(name)
    except ValueError as ex:
        return {"ok": False, "error": str(ex)}
    if not _ensure_local(path):
        return {"ok": False, "error": "the backup is in iCloud but not downloaded yet (needs internet)"}
    v = verify(path)
    if not v.get("ok"):
        return {"ok": False, "error": f"this backup did not pass its check: {v.get('error') or 'damaged'}"}
    rep = {"ok": True, "file": os.path.basename(path), "path": path, "added_files": [], "appended_lines": {},
           "kept_local": [], "settings_added": []}
    with tarfile.open(path, "r:gz") as tar:
        names = set(tar.getnames())   # newer backups also record exactly what was archived, at the end
        m = json.load(tar.extractfile("manifest-final.json" if "manifest-final.json" in names else "manifest.json"))
        for f in m["files"]:
            a = f["path"]
            if a.startswith("Meeting-Notes/"):
                rel = a[len("Meeting-Notes/"):]
                dst = os.path.normpath(os.path.join(ROOT, rel))
                if not dst.startswith(os.path.normpath(ROOT) + os.sep):
                    continue  # never write outside the notes folder
            elif a == "app/config.json":
                dst = CONFIG
                if os.path.exists(dst):   # a new install already has one: add the settings it lacks
                    data = tar.extractfile(a).read()
                    if hashlib.sha256(data).hexdigest() == f["sha256"]:
                        _merge_config(data, rep)
                    continue
            else:
                continue
            data = tar.extractfile(a).read()
            if hashlib.sha256(data).hexdigest() != f["sha256"]:
                rep["kept_local"].append(f"{a} (damaged in the backup, skipped)")
                continue
            if not os.path.exists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                rep["added_files"].append(a)
            elif dst.endswith(".jsonl"):
                with open(dst, encoding="utf-8", errors="replace") as fh:
                    have = set(x.rstrip("\n") for x in fh)
                missing = [x for x in data.decode("utf-8", "replace").splitlines() if x.strip() and x not in have]
                if missing:
                    with open(dst, "a", encoding="utf-8") as fh:  # append-only, like the app itself
                        fh.write("\n".join(missing) + "\n")
                    rep["appended_lines"][a] = len(missing)
            elif _sha(dst) != f["sha256"]:
                rep["kept_local"].append(a)
    rep["summary"] = (f"{len(rep['added_files'])} files added, "
                      f"{sum(rep['appended_lines'].values())} log lines added, "
                      + (f"{len(rep['settings_added'])} settings added, " if rep["settings_added"] else "") +
                      f"{len(rep['kept_local'])} local files kept as they are")
    return rep


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        sys.exit(__doc__)
    if a[0] in ("--now", "--force"):
        r = backup(force=a[0] == "--force")
        print(json.dumps(r, indent=1))
        sys.exit(0 if r.get("ok") else 1)
    elif a[0] == "--find":
        for r in find_backups():
            print(r["path"], (r.get("counts") or {}).get("notes", "?"), "notes", r.get("host", ""))
    elif a[0] == "--list":
        for r in list_backups():
            print(r["file"], r.get("bytes", "in iCloud"), (r.get("counts") or {}).get("files", ""), r.get("host", ""))
    elif a[0] == "--verify" and len(a) > 1:
        print(json.dumps(verify(a[1]), indent=1))
    elif a[0] == "--restore" and len(a) > 1:
        print(json.dumps(restore(a[1]), indent=1))
    else:
        sys.exit(__doc__)
