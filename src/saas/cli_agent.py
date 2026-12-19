"""Generators for the self-contained local multi-source sync CLI (`meetings-sync`)
and one-line macOS/Linux installer (`install.sh`).

Supports automatic background ingestion from:
  - Anarlog (macOS SQLite DB & Markdown exports)
  - Granola (macOS cache-v3.json / cache-v4.json notes & transcripts)
  - Drop Folder (~/Meetings/Drop for .vtt, .srt, .md, .txt from Zoom/Teams/Otter/Fireflies)
"""
from __future__ import annotations


MEETINGS_SYNC_PY = r'''#!/usr/bin/env python3
"""meetings-sync — Background multi-source meeting importer for Meetings Cloud.

Watches Anarlog, Granola, and ~/Meetings/Drop, deduplicates by content hash,
and pushes new meetings securely over HTTPS to your Meetings Cloud account.
Zero third-party dependencies (Python 3.9+ stdlib only).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HOME = Path.home()
CFG_DIR = HOME / ".meetings-sync"
CFG_FILE = CFG_DIR / "config.json"
STATE_FILE = CFG_DIR / "state.json"
DROP_DIR = HOME / "Meetings" / "Drop"
PLIST_PATH = HOME / "Library" / "LaunchAgents" / "com.meetings.sync.plist"

ANARLOG_PATHS = [
    HOME / "Library" / "Application Support" / "anarlog" / "app.db",
    HOME / "Library" / "Application Support" / "Anarlog" / "app.db",
    HOME / "Library" / "Application Support" / "Anarlog" / "anarlog.db",
]
GRANOLA_PATHS = [
    HOME / "Library" / "Application Support" / "Granola" / "cache-v3.json",
    HOME / "Library" / "Application Support" / "Granola" / "cache-v4.json",
]


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def notify_mac(title: str, body: str) -> None:
    if platform.system() != "Darwin":
        return
    try:
        safe_t = title.replace('"', "'")
        safe_b = body.replace('"', "'")
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe_b}" with title "{safe_t}"'],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        pass


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:24]


# ---------- Source 1: Anarlog ----------

def collect_anarlog() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    db_path = next((p for p in ANARLOG_PATHS if p.exists()), None)
    if not db_path:
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "sessions" if "sessions" in tables else ("meetings" if "meetings" in tables else "")
        if not table:
            conn.close()
            return out
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT 60").fetchall()
        for r in rows:
            d = dict(r)
            transcript = str(d.get("transcript") or d.get("content") or d.get("notes") or "").strip()
            if len(transcript) < 30:
                continue
            sid = str(d.get("id") or d.get("session_id") or content_hash(transcript))
            title = str(d.get("title") or "Anarlog Meeting").strip()
            created = str(d.get("created_at") or d.get("date") or dt.date.today().isoformat())[:10]
            out.append({
                "external_id": f"anarlog:{sid}",
                "source": "anarlog",
                "title": title,
                "meeting_date": created if re.fullmatch(r"\d{4}-\d{2}-\d{2}", created) else dt.date.today().isoformat(),
                "content": transcript[:140000],
                "attendees": [],
            })
        conn.close()
    except Exception as exc:
        print(f"[anarlog] read skipped: {exc}", file=sys.stderr)
    return out


# ---------- Source 2: Granola ----------

def _extract_prosemirror(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "\n".join(_extract_prosemirror(x) for x in node if x)
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("text") or "")
        parts = [_extract_prosemirror(c) for c in (node.get("content") or [])]
        return "\n".join(p for p in parts if p)
    return ""


def collect_granola() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cache_path = next((p for p in GRANOLA_PATHS if p.exists()), None)
    if not cache_path:
        return out
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        cache = raw.get("cache") if isinstance(raw, dict) else None
        if isinstance(cache, str):
            cache = json.loads(cache)
        state = (cache or raw).get("state") or {}
        docs = state.get("documents") or {}
        transcripts = state.get("transcripts") or {}
        items = docs.values() if isinstance(docs, dict) else (docs if isinstance(docs, list) else [])
        for doc in list(items)[:80]:
            if not isinstance(doc, dict) or doc.get("deleted_at"):
                continue
            did = str(doc.get("id") or "")
            title = str(doc.get("title") or "Granola Meeting").strip()
            mdate = str(doc.get("created_at") or dt.date.today().isoformat())[:10]
            notes_txt = str(doc.get("notes_markdown") or doc.get("notes_plain") or _extract_prosemirror(doc.get("notes")) or "").strip()
            tr_raw = transcripts.get(did) if isinstance(transcripts, dict) else None
            tr_txt = ""
            if isinstance(tr_raw, list):
                tr_txt = "\n".join(f"{seg.get('source', 'Speaker')}: {seg.get('text', '')}" for seg in tr_raw if isinstance(seg, dict) and seg.get("text"))
            combined = "\n\n".join(p for p in (notes_txt, tr_txt) if p).strip()
            if len(combined) < 30:
                continue
            people = []
            for p in (doc.get("people") or {}).get("attendees") or []:
                if isinstance(p, dict):
                    nm = p.get("name") or p.get("email")
                    if nm:
                        people.append(str(nm))
            out.append({
                "external_id": f"granola:{did or content_hash(combined)}",
                "source": "granola",
                "title": title,
                "meeting_date": mdate if re.fullmatch(r"\d{4}-\d{2}-\d{2}", mdate) else dt.date.today().isoformat(),
                "content": combined[:140000],
                "attendees": people[:20],
            })
    except Exception as exc:
        print(f"[granola] read skipped: {exc}", file=sys.stderr)
    return out


# ---------- Source 3: Drop Folder ----------

def collect_drop_folder(folder: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not folder.exists():
        return out
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".vtt", ".srt", ".md", ".txt"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
            if len(text) < 20:
                continue
            mtime = dt.datetime.fromtimestamp(p.stat().st_mtime).date().isoformat()
            m_date = re.search(r"(\d{4}-\d{2}-\d{2})", p.stem)
            out.append({
                "external_id": f"drop:{p.name}",
                "source": "drop_folder",
                "title": re.sub(r"^\d{4}-\d{2}-\d{2}[_\-\s]*", "", p.stem).replace("_", " ").strip() or p.stem,
                "meeting_date": m_date.group(1) if m_date else mtime,
                "content": text[:140000],
                "attendees": [],
            })
        except Exception as exc:
            print(f"[drop] skipped {p.name}: {exc}", file=sys.stderr)
    return out


# ---------- Push to Meetings Cloud ----------

def push_meeting(server_url: str, token: str, item: dict[str, Any]) -> dict[str, Any]:
    url = server_url.rstrip("/") + "/api/sync/ingest"
    data = json.dumps(item).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "meetings-sync/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_once(cfg: dict[str, Any], days_override: int | None = None) -> int:
    server = str(cfg.get("server_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not server or not token:
        print("Not configured. Run: meetings-sync login --url <URL> --token <TOKEN>", file=sys.stderr)
        return 0
    drop_dir = Path(cfg.get("drop_dir") or str(DROP_DIR)).expanduser()
    drop_dir.mkdir(parents=True, exist_ok=True)
    state = load_json(STATE_FILE, {"hashes": {}, "last_sync": None, "total_synced": 0})
    hashes: dict[str, str] = state.setdefault("hashes", {})

    sync_days = days_override if days_override is not None else int(cfg.get("sync_days", 14))
    cutoff = (dt.date.today() - dt.timedelta(days=sync_days)).isoformat() if sync_days > 0 else ""

    items = [*collect_anarlog(), *collect_granola(), *collect_drop_folder(drop_dir)]
    if cutoff:
        items = [it for it in items if not it.get("meeting_date") or it["meeting_date"] >= cutoff]
    pushed = 0
    for item in items:
        h = content_hash(item["title"] + "\n" + item["content"])
        if hashes.get(item["external_id"]) == h:
            continue
        try:
            push_meeting(server, token, item)
            hashes[item["external_id"]] = h
            pushed += 1
            print(f"[synced] ({item['source']}) {item['title']}")
        except urllib.error.HTTPError as exc:
            print(f"[error] HTTP {exc.code} pushing {item['title']}: {exc.read().decode('utf-8', 'ignore')[:200]}", file=sys.stderr)
        except Exception as exc:
            print(f"[error] pushing {item['title']}: {exc}", file=sys.stderr)

    state["last_sync"] = dt.datetime.now(dt.timezone.utc).isoformat()
    state["total_synced"] = int(state.get("total_synced") or 0) + pushed
    save_json(STATE_FILE, state)
    if pushed > 0:
        notify_mac("Meetings Sync", f"Imported {pushed} new meeting{'s' if pushed != 1 else ''} into Meetings Cloud.")
    return pushed


def install_launchd() -> None:
    if platform.system() != "Darwin":
        print("launchd is macOS-only. On Linux, run `meetings-sync watch` under systemd or cron.")
        return
    exe = str(Path(sys.argv[0]).resolve())
    log_file = str(CFG_DIR / "sync.log")
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.meetings.sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>{exe}</string>
    <string>watch</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log_file}</string>
  <key>StandardErrorPath</key><string>{log_file}</string>
</dict>
</plist>
"""
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(plist, encoding="utf-8")
    subprocess.run(["launchctl", "unload", str(PLIST_PATH)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "load", str(PLIST_PATH)], check=False)
    print(f"✓ Installed macOS background agent ({PLIST_PATH})")
    print(f"  Watching: Anarlog, Granola, and {DROP_DIR}")


def main() -> None:
    p = argparse.ArgumentParser(prog="meetings-sync", description="Meetings Cloud local background sync CLI")
    sub = p.add_subparsers(dest="cmd")

    lg = sub.add_parser("login", help="Save your Meetings Cloud URL and personal sync token")
    lg.add_argument("--url", required=True)
    lg.add_argument("--token", required=True)

    sub.add_parser("scan", help="Scan Anarlog, Granola, and Drop Folder once and push new meetings")
    wt = sub.add_parser("watch", help="Run continuously in the background")
    wt.add_argument("--interval", type=int, default=60)
    sub.add_parser("install-service", help="Install macOS launchd background daemon")
    sub.add_parser("status", help="Show detected local sources and last sync time")

    args = p.parse_args()
    if args.cmd == "login":
        cfg = load_json(CFG_FILE, {})
        cfg["server_url"] = args.url.strip().rstrip("/")
        cfg["token"] = args.token.strip()
        cfg.setdefault("drop_dir", str(DROP_DIR))
        save_json(CFG_FILE, cfg, mode=0o600)
        DROP_DIR.mkdir(parents=True, exist_ok=True)
        print(f"✓ Saved credentials to {CFG_FILE}")
    elif args.cmd == "scan":
        n = run_once(load_json(CFG_FILE, {}))
        print(f"Done ({n} imported).")
    elif args.cmd == "watch":
        print(f"meetings-sync watching every {args.interval}s…")
        while True:
            try:
                run_once(load_json(CFG_FILE, {}))
            except Exception as exc:
                print(f"[watch] error: {exc}", file=sys.stderr)
            time.sleep(max(15, args.interval))
    elif args.cmd == "install-service":
        install_launchd()
    elif args.cmd == "status":
        cfg = load_json(CFG_FILE, {})
        st = load_json(STATE_FILE, {})
        print("Server:  ", cfg.get("server_url") or "(not configured)")
        print("Anarlog: ", "detected" if any(x.exists() for x in ANARLOG_PATHS) else "not found")
        print("Granola: ", "detected" if any(x.exists() for x in GRANOLA_PATHS) else "not found")
        print("Drop dir:", cfg.get("drop_dir") or DROP_DIR)
        print("Last sync:", st.get("last_sync") or "never")
        print("Synced:  ", len(st.get("hashes") or {}), "meetings tracked")
    else:
        p.print_help()


if __name__ == "__main__":
    main()
'''


def render_install_script(base_url: str) -> str:
    clean_base = base_url.rstrip("/")
    return f"""#!/bin/sh
set -eu

BASE_URL="${{MEETINGS_URL:-{clean_base}}}"
BIN_DIR="$HOME/.local/bin"
BIN_PATH="$BIN_DIR/meetings-sync"

echo "Installing meetings-sync from $BASE_URL ..."
mkdir -p "$BIN_DIR" "$HOME/Meetings/Drop"
curl -fsSL "$BASE_URL/cli/meetings_sync.py" -o "$BIN_PATH"
chmod +x "$BIN_PATH"

if [ -n "${{MEETINGS_TOKEN:-}}" ]; then
  "$BIN_PATH" login --url "$BASE_URL" --token "$MEETINGS_TOKEN"
  "$BIN_PATH" scan || true
  if [ "$(uname -s)" = "Darwin" ]; then
    "$BIN_PATH" install-service
  fi
else
  echo ""
  echo "Next: connect your account with your Personal Sync Token from Settings -> Sync Agent:"
  echo "  $BIN_PATH login --url $BASE_URL --token <YOUR_TOKEN>"
  echo "  $BIN_PATH install-service"
fi

echo ""
echo "✓ meetings-sync installed at $BIN_PATH"
echo "  Drop transcripts (.vtt, .srt, .md, .txt) into ~/Meetings/Drop, or let it auto-read Anarlog & Granola."
"""
