#!/usr/bin/env python3
"""End-to-end check of an installed, running Meetings (used by CI on macOS, Linux and Windows; stdlib only).

    python tools/e2e.py --port 8775                     first-run flow: setup page, name, demo, links, finish
    python tools/e2e.py --port 8775 --expect-version 9.9.9   only: the running dashboard is this version

It talks to the dashboard over HTTP like the page does (X-Meetings header). Exits 1 on the first failure.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def call(base, path, body=None, timeout=60):
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST",
                                 headers={"X-Meetings": "1", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, r.geturl(), raw
    except urllib.error.HTTPError as ex:
        return ex.code, base + path, ex.read()


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what, flush=True)
    if not ok:
        sys.exit(1)


def wait_up(base, seconds=90):
    for _ in range(seconds):
        try:
            if call(base, "/api/version", timeout=3)[0] == 200:
                return True
        except OSError:
            pass
        time.sleep(1)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--expect-version")
    a = ap.parse_args()
    base = f"http://127.0.0.1:{a.port}"
    check(wait_up(base), f"dashboard answers on {base}")

    if a.expect_version:
        got = None
        for _ in range(60):   # the restart after an upgrade may take a moment
            try:
                got = json.loads(call(base, "/api/version", timeout=3)[2]).get("app")
            except (OSError, ValueError):
                got = None
            if got == a.expect_version:
                break
            time.sleep(1)
        check(got == a.expect_version, f"the running dashboard is version {a.expect_version} (got {got})")
        return

    code, url, raw = call(base, "/")
    check(code == 200 and url.endswith("/setup"), "a fresh install opens the setup page")
    check(b"Meetings" in raw, "the setup page loads")
    code, _, raw = call(base, "/api/setup/status")
    st = json.loads(raw)
    check(code == 200 and st.get("python_ok") and st["app_home"]["writable"] and st["notes"]["writable"],
          f"setup status: {st.get('platform')}, Python {st.get('python')}, folders writable")
    code, _, raw = call(base, "/api/setup/config", {"me": "Casey Example"})
    check(code == 200 and json.loads(raw).get("ok"), "saving your name")
    code, _, raw = call(base, "/api/setup/demo", {"action": "load"}, timeout=120)
    check(code == 200, f"loading the demo meetings ({raw[:120]!r})")
    meetings = []
    for _ in range(30):
        data = json.loads(call(base, "/api/data")[2])
        meetings = data.get("meetings") or []
        if len(meetings) >= 10:
            break
        time.sleep(1)
    check(len(meetings) >= 10, f"the dashboard shows the demo meetings ({len(meetings)})")
    check(any(m.get("tldr") for m in meetings), "demo meetings have summaries without any AI")
    check(len((data.get("projects") or {}).get("projects") or []) >= 3, "demo projects are there")
    ids = [m["id"] for m in meetings[:2]]
    code, _, _ = call(base, "/api/meeting-links", {"kind": "note", "id": ids[0], "add": [f"note:{ids[1]}"]})
    check(code == 200, "connecting two meetings")
    code, _, raw = call(base, f"/api/link-suggestions?kind=note&id={ids[0]}")
    check(code == 200 and "suggestions" in json.loads(raw), "link suggestions")
    code, _, raw = call(base, "/api/setup/backups")
    check(code == 200 and "backups" in json.loads(raw), "the setup page can list backups")
    code, _, _ = call(base, "/api/setup/finish", {})
    check(code == 200, "finishing setup")
    code, url, raw = call(base, "/")
    check(code == 200 and not url.endswith("/setup") and b"<html" in raw.lower(), "after setup, / is the dashboard")
    code, _, raw = call(base, "/api/search?q=cutover")
    check(code == 200, "search answers")
    print("all end-to-end checks passed")


if __name__ == "__main__":
    main()
