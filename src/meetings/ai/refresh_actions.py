#!/usr/bin/env python3
"""Refresh and tidy every meeting's action items in one go (the Actions page's "Refresh all actions"):
1. find missing action items in each meeting of the window (notes, summary, transcript)   extract_actions.extract
2. merge items that are the same work said twice                                          dedupe_actions
3. re-group projects once at the end                                                       projects.py --if-idle
Text-only AI work through llm.py (Claude -> Gemini -> Codex; a provider at its usage limit is skipped).
Nothing is deleted or overwritten: every result is a new file; your ticks, owners and pins stay as they are.

Usage: meetings refresh_actions.py [--days 14]
"""
import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
from meetings.core import failures  # noqa: E402
from meetings.core import jobs  # noqa: E402
from meetings.core import scripts  # noqa: E402

DAYS = 14


def main():
    from meetings.ai import extract_actions
    from meetings.web import server
    failures.offline_exit("refresh actions")
    days = jobs.arg_value("--days", DAYS, int)
    with jobs.job_lock("actions_all", blocking=False) as got:
        if not got:
            print("refresh actions: already running")
            return
        data = server.api_data()
        cutoff = str(dt.date.today() - dt.timedelta(days=days))
        ms = sorted((m for m in data["meetings"] if m["date"] >= cutoff and (m["has_notes"] or m["has_transcript"] or m.get("summary_html"))),
                    key=lambda m: m["date"], reverse=True)
        print(f"{dt.datetime.now():%F %T} refresh actions: {len(ms)} meetings in the last {days} days", flush=True)
        added = 0
        for i, m in enumerate(ms, 1):
            try:
                n, _ = extract_actions.extract(m["id"], projects=False, data=data)
                added += n
                failures.record("actions", m["id"])
                print(f"{dt.datetime.now():%F %T} [{i}/{len(ms)}] {m['title']}: {n} new", flush=True)
            except Exception as ex:  # noqa: BLE001 - one meeting must not stop the rest
                failures.record("actions", m["id"], str(ex), m["title"])
                print(f"{dt.datetime.now():%F %T} [{i}/{len(ms)}] {m['title']} failed: {ex}", file=sys.stderr, flush=True)
                if jobs.is_limit(ex) and "all providers failed" in str(ex):
                    print("refresh actions: every AI provider is at its limit; stopping", file=sys.stderr)
                    break
        print(f"{dt.datetime.now():%F %T} refresh actions: {added} new items; merging duplicates", flush=True)
    for step in (["dedupe_actions.py", "--days", str(days)], ["projects.py", "--if-idle"]):
        try:
            jobs.run_cli([*scripts.cmd(step[0]), *step[1:]], timeout=3600, cwd=HERE, capture=False)
        except RuntimeError as ex:
            print(f"refresh actions: {step[0]} {ex}", file=sys.stderr)
    jobs.notify(f"Actions refreshed: {added} new item{'s' if added != 1 else ''}, duplicates merged")


if __name__ == "__main__":
    main()
