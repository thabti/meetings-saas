#!/usr/bin/env python3
"""Benchmark the dashboard's hot paths (no AI calls, read-only).

Usage: python3 -I tools/bench.py [--http]     --http also times the running dashboard's endpoints
Prints median / min of several runs for: loading notes, building the dashboard payload, calendar,
search, MCP context, and (with --http) /api/data cold+304, /api/detail, /api/search.
"""
import gzip
import json
import os
import statistics
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))


def timeit(label, fn, n=5):
    xs = []
    out = None
    for _ in range(n):
        t = time.perf_counter()
        out = fn()
        xs.append((time.perf_counter() - t) * 1000)
    print(f"{label:<38} median {statistics.median(xs):8.1f} ms   min {min(xs):8.1f} ms")
    return out


def main():
    from meetings.web import server
    from meetings.ask import search
    notes = timeit("all_notes()", server.all_notes)
    print(f"{'':<38} {len(notes)} notes")
    timeit("calendar_events()", server.calendar_events, n=3)
    data = timeit("_build_data() (full payload)", server._build_data, n=3)
    full = json.dumps(data, ensure_ascii=False).encode()
    light = json.dumps(server._lighten(data), ensure_ascii=False).encode()
    print(f"{'payload: full / light / light gz':<38} {len(full) / 1e6:.2f} MB / {len(light) / 1e6:.2f} MB / {len(gzip.compress(light, 6)) / 1e3:.0f} KB")
    timeit("search.search('checkout payment')", lambda: search.search("checkout payment"), n=5)
    try:
        from meetings.web import mcp_server
        mid = sorted(notes.values(), key=lambda m: str(m["date"]))[-1]["id"]
        timeit("mcp get_context(meeting)", lambda: mcp_server.get_context("meeting", mid), n=3)
    except Exception as ex:  # noqa: BLE001
        print(f"mcp get_context: skipped ({ex})")
    if "--http" in sys.argv:
        base = "http://127.0.0.1:%d" % __import__("meetings.core.config", fromlist=["_"]).CFG.get("port", 8765)
        hdr = {"Host": "meeting.localhost", "Accept-Encoding": "gzip"}

        def get(path, extra=None):
            r = urllib.request.urlopen(urllib.request.Request(base + path, headers={**hdr, **(extra or {})}), timeout=60)
            return r.status, r.headers.get("ETag"), r.read()
        st, etag, body = timeit("GET /api/data", lambda: get("/api/data"), n=5)
        print(f"{'':<38} {len(body) / 1e3:.0f} KB on the wire")
        try:
            timeit("GET /api/data (If-None-Match)", lambda: get("/api/data", {"If-None-Match": etag}), n=5)
        except urllib.error.HTTPError as ex:
            if ex.code != 304:
                raise
            timeit("GET /api/data (304)", lambda: _304(get, etag), n=5)
        mid = sorted(notes.values(), key=lambda m: str(m["date"]))[-1]["id"]
        timeit("GET /api/detail", lambda: get(f"/api/detail?id={mid}"), n=5)
        timeit("GET /api/search", lambda: get("/api/search?q=checkout"), n=5)


def _304(get, etag):
    try:
        get("/api/data", {"If-None-Match": etag})
    except urllib.error.HTTPError as ex:
        if ex.code != 304:
            raise


if __name__ == "__main__":
    main()
