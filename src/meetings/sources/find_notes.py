"""Find local recorder exports for review, without importing or modifying them."""
import contextlib
import datetime as dt
import hashlib
import io
import os
import re
import stat
import time
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree

from meetings.core import paths
from meetings.sources import drop_folder as drop

PREVIEW_BYTES = 64 * 1024
LIMIT = 200
FOLDER_NAMES = ("Downloads", "Desktop", "Documents")
RECORDERS = re.compile(r"(?i)(?<![a-z0-9])(otter|fireflies|teams|zoom|granola|tl[.; ]?dv)(?![a-z0-9])")
NOTES_HEADING = re.compile(r"(?im)^\s*#*\s*(?:meeting notes|meeting minutes|transcript)\b")
TIME_LINE = re.compile(r"(?m)^\s*\[?(?:\d{1,2}:)?\d{1,2}:\d{2}\]?\s+\S")
FILE_ERRORS = (OSError, ValueError, KeyError, OverflowError, RecursionError, RuntimeError,
               ElementTree.ParseError, zipfile.BadZipFile, zlib.error)
_DIR_FD = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")
_last = (None, [], {}, 90)


def default_folders():
    return [os.path.join(paths.HOME, name) for name in FOLDER_NAMES]


def state_path():
    return os.path.join(paths.NOTES, "Digests", "state", "find_notes.jsonl")


def remember(op, **fields):
    drop.append_log(state_path(), {"op": op, **fields})


def preferences():
    state = {"folders": [], "prompt": "off", "dismissed": set(), "checked": ""}
    for rec in drop.read_log(state_path()):
        op = rec.get("op")
        if op == "dismiss":
            state["dismissed"].add(rec["id"])
        elif op == "folders":
            state["folders"] = rec["folders"]
        elif op == "prompt":
            state["prompt"] = rec["value"]
        elif op == "check":
            state["checked"] = rec["date"]
    return state


def _system_path(path):
    # macOS exposes /private/var (its temp folders live there) as /var too.
    if paths.PLATFORM == "mac" and (path == "/var" or path.startswith("/var/")):
        return "/private" + path
    return path


def contains(folder, path):
    folder, path = (os.path.normcase(_system_path(p)) for p in (folder, path))
    if paths.PLATFORM == "mac":
        folder, path = folder.casefold(), path.casefold()
    try:
        return os.path.commonpath((folder, path)) == folder
    except ValueError:  # different drives
        return False


def _excluded():
    return (paths.NOTES, drop.default_folder(), os.path.join(paths.HOME, "Library"),
            os.path.join(paths.HOME, "Pictures"), "/Volumes", "/media", "/run/media", "/mnt")


def _visible(name):
    return not name.startswith((".", "~")) and not name.lower().endswith(drop.TEMP_SUFFIXES)


def valid_folder(folder):
    if not os.path.isabs(folder) or folder.startswith(("//", "\\\\")):
        return False
    absolute = os.path.abspath(folder)
    return (absolute == folder and not contains(absolute, paths.HOME)
            and all(_visible(part) for part in Path(folder).parts[1:])
            and not any(contains(p, absolute) for p in _excluded()))


def _linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _hidden(st):
    return bool(getattr(st, "st_flags", 0) & stat.UF_HIDDEN
                or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)


def _offline(st):
    return bool(getattr(st, "st_flags", 0) & getattr(stat, "UF_DATALESS", 0)
                or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_OFFLINE)


@contextlib.contextmanager
def _directory(path):
    """Open each component without following links where directory descriptors are available."""
    anchor, *parts = Path(_system_path(path)).parts
    if _DIR_FD:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(anchor, flags)
        try:
            for part in parts:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)
    else:
        current = anchor
        for part in parts:
            current = os.path.join(current, part)
            st = os.lstat(current)
            if _linked(st) or not stat.S_ISDIR(st.st_mode):
                raise OSError("Linked or unavailable folder")
        yield path


@contextlib.contextmanager
def _open_file(path, expected):
    """Verify the listed file again before reading, including after opening it."""
    folder, name = os.path.split(path)
    with _directory(folder) as parent:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        if _DIR_FD:
            fd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent)
        else:
            if _linked(os.lstat(path)):
                raise OSError("Linked file")
            fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as f:
            if not _same_file(os.fstat(f.fileno()), expected):
                raise OSError("File changed since it was listed")
            yield f


def _same_file(st, expected):
    return (stat.S_ISREG(st.st_mode) and os.path.samestat(st, expected)
            and st.st_mtime_ns == expected.st_mtime_ns and st.st_size == expected.st_size)


class _ZipPreview:
    """ZIP needs its directory at EOF. Cap total bytes read, even across seeks."""
    def __init__(self, file):
        self.file = file
        self.left = PREVIEW_BYTES

    def seek(self, *args):
        return self.file.seek(*args)

    def tell(self):
        return self.file.tell()

    def seekable(self):
        return True

    def read(self, size=-1):
        if size < 0:
            start = self.tell()
            size = self.seek(0, os.SEEK_END) - start
            self.seek(start)
        if size > self.left:
            raise ValueError("ZIP preview exceeds the read budget")
        data = self.file.read(size)
        self.left -= len(data)
        return data


def _file_kind(path, st, cutoff, excluded):
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    if (ext in drop.EXTS and _visible(name) and stat.S_ISREG(st.st_mode)
            and not (_linked(st) or _hidden(st) or _offline(st))
            and 0 < st.st_size <= drop.MAX_BYTES and st.st_mtime >= cutoff
            and not any(contains(p, path) for p in excluded)):
        return "md" if ext == ".markdown" else ext[1:]
    return ""


def _preview(kind, f):
    if kind == "docx":
        # Leave room in the archive read budget for ZIP headers and the central directory.
        return drop.docx_text(_ZipPreview(f), preview_bytes=48 * 1024)
    size = 2048 if kind in ("vtt", "srt") else PREVIEW_BYTES
    return drop.decode(f.read(size))


def _short_conversation(text):
    labels = [speaker for line in text.splitlines() if (speaker := drop.split_speaker(line)[0])]
    return len(labels) >= 3 and 1 < len(set(labels)) < len(labels)


def _describe(path, st, kind, text):
    name = os.path.basename(path)
    title, date, _ = drop.title_from_name(name)
    recorder = RECORDERS.search(name) or RECORDERS.search("\n".join(text.splitlines()[:8])[:2048])
    app = re.sub(r"[.; ]", "", recorder[1].lower()) if recorder else "other"
    if kind == "json":
        meta, turns = drop.parse_json_transcript(text)
        # A large JSON export may end mid-object. Classify from complete entries in the preview.
        if not turns and st.st_size > PREVIEW_BYTES and (text.lstrip().startswith("[") or re.search(
                r'"(?:sentences|segments|utterances|transcript|entries|monologues)"\s*:\s*\[', text)):
            entries = re.findall(r'\{(?:[^{}"]|"(?:[^"\\]|\\.)*")*\}', text)
            _, turns = drop.parse_json_transcript("[" + ",".join(entries) + "]")
        if not turns:
            return None
        title = str(meta.get("title") or meta.get("name") or title)
        date = drop.find_date(str(meta.get("date") or meta.get("dateString") or meta.get("created_at") or ""))[0] or date
    elif kind not in ("vtt", "srt"):
        meta, body = drop.parse_front_matter(text)
        if not (recorder or drop.parse_plain_transcript(body) or _short_conversation(body) or drop.parse_cues(body)[0]
                or NOTES_HEADING.search(body) or len(TIME_LINE.findall(body)) >= 2):
            return None
        heading = re.search(r"(?m)^#\s+(.+)", body)
        title = str(meta.get("title") or (heading[1] if heading else title))
        date = drop.find_date(str(meta.get("date") or meta.get("start") or ""))[0] or date
    title = title.strip()[:200] or name
    title.encode("utf-8")  # reject malformed escaped characters in imported metadata
    return {"path": path, "name": name, "folder": os.path.dirname(path), "size": st.st_size,
            "modified": st.st_mtime, "kind": kind, "app_guess": app, "title": title,
            "date": str(date or dt.date.fromtimestamp(st.st_mtime)), "already_imported": False, "id": drop.note_id(path)}


def _imported():
    return {r.get("id") or drop.note_id(r["path"]) for r in drop.read_log(drop.state_path())
            if r.get("status") == "imported" and (r.get("id") or r.get("path"))}


def scan(folders, days=90, max_depth=3, limit=LIMIT):
    """Search the given folders. The root is depth zero and the result cap stops the walk."""
    global _last
    found, snapshots, seen = [], {}, _imported() | preferences()["dismissed"]
    cutoff, excluded = time.time() - days * 86400, _excluded()

    def walk(folder, depth):
        try:
            with _directory(folder) as parent, os.scandir(parent) as entries:
                for entry in entries:
                    path = os.path.join(folder, entry.name)
                    if not _visible(entry.name) or any(contains(p, path) for p in excluded):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                st = entry.stat(follow_symlinks=False)
                                if not (_linked(st) or _hidden(st) or _offline(st)):
                                    walk(path, depth + 1)
                                    if len(found) >= limit:
                                        return
                            continue
                        if not entry.name.lower().endswith(drop.EXTS) or drop.note_id(path) in seen:
                            continue
                        # Windows: a scandir entry's stat has st_ino/st_dev = 0, so it could never match the opened
                        # file in _same_file; os.lstat gives the real identity on every system
                        st = os.lstat(path) if os.name == "nt" else entry.stat(follow_symlinks=False)
                        kind = _file_kind(path, st, cutoff, excluded)
                        if not kind:
                            continue
                        sample = ""
                        if kind not in ("vtt", "srt") or not RECORDERS.search(entry.name):
                            with _open_file(path, st) as f:
                                sample = _preview(kind, f)
                        candidate = _describe(path, st, kind, sample)
                        if candidate:
                            found.append(candidate)
                            snapshots[path] = st
                            seen.add(candidate["id"])
                            if len(found) >= limit:
                                return
                    except FILE_ERRORS:
                        continue
        except OSError:
            pass  # a missing folder or a permission denial

    for folder in folders:
        if len(found) >= limit:
            break
        folder = os.fspath(folder)
        if valid_folder(folder):
            walk(folder, 0)
    found.sort(key=lambda row: row["modified"], reverse=True)
    _last = (paths.NOTES, found, snapshots, days)
    return [dict(row) for row in found]


def last_scan():
    root, rows, _, _ = _last
    if root != paths.NOTES:
        return []
    hidden = preferences()["dismissed"] | _imported()
    return [dict(row) for row in rows if row["id"] not in hidden]


def import_selected(paths_list):
    """Import only currently offered files through the drop-folder writer and state log."""
    paths_list = list(map(os.fspath, paths_list))
    offered = {row["path"]: row for row in last_scan()}
    if any(path not in offered for path in paths_list):
        raise ValueError("Choose files from the last scan")
    imported, errors = [], []
    _, _, snapshots, days = _last
    cutoff, excluded = time.time() - days * 86400, _excluded()
    with drop._Lock(os.path.dirname(drop.state_path())) as locked:
        if not locked:
            raise ValueError("An import is already running. Try again in a moment.")
        done = _imported()
        for path in dict.fromkeys(paths_list):
            row = offered[path]
            if row["id"] in done:
                continue
            try:
                st = snapshots[path]
                kind = _file_kind(path, st, cutoff, excluded)
                if not kind:
                    raise ValueError("File is outside the scan limits. Look for notes again.")
                with _open_file(path, st) as f:
                    raw = f.read(drop.MAX_BYTES + 1)
                    if len(raw) != st.st_size or not _same_file(os.fstat(f.fileno()), st):
                        raise ValueError("File changed during import. Look for notes again.")
                source = io.BytesIO(raw)
                if not _describe(path, st, kind, _preview(kind, source)):
                    raise ValueError("File no longer looks like meeting notes.")
                source.seek(0)
                info = drop.parse_file(path, source=source, modified=st.st_mtime)
                if not info:
                    raise ValueError("No usable meeting notes in this file.")
                rec = {"path": path, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha1": hashlib.sha1(raw).hexdigest()}
                imported.append(drop.save_import(paths.NOTES, info, rec))
            except FILE_ERRORS as ex:
                errors.append((path, str(ex)))
    return imported, errors
