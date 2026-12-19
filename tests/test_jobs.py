"""Tests for jobs.py (shared job plumbing) and the fixes made with it. No network, no AI calls.

Run: python3 -I -m unittest discover -s tests -v
"""
import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import attachments  # noqa: E402
from meetings.core import jobs  # noqa: E402


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(jobs, "DIGESTS", self.tmp.name)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_write_new_json_never_overwrites(self):
        now = dt.datetime(2026, 12, 12, 10, 0, 0).astimezone()
        a = jobs.write_new_json("email", "event:abc/1", {"n": 1}, now)
        b = jobs.write_new_json("email", "event:abc/1", {"n": 2}, now)   # same second
        self.assertNotEqual(a, b)
        self.assertTrue(os.path.basename(a).startswith("event_abc_1__20261212T100000"))
        self.assertTrue(b.endswith("_2.json"))
        self.assertEqual(jobs.newest_json("email", "event:abc/1"), {"n": 2})
        self.assertEqual(len(jobs.existing("email", "event:abc/1")), 2)

    def test_newest_json_skips_a_broken_newest_file(self):
        jobs.write_new_json("jira", "m1", {"ok": True}, dt.datetime(2026, 1, 1).astimezone())
        with open(os.path.join(self.tmp.name, "jira", "m1__20990101T000000.json"), "w") as f:
            f.write('{"half": ')
        self.assertEqual(jobs.newest_json("jira", "m1"), {"ok": True})
        self.assertIsNone(jobs.newest_json("jira", "nothing"))

    def test_newest_valid_json(self):
        d = os.path.join(self.tmp.name, "data")
        os.makedirs(d)
        for name, text in (("2026-01-01.json", '{"a": 1}'), ("2026-01-02.json", "{bad")):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        self.assertEqual(jobs.newest_valid_json(d), {"a": 1})

    def test_read_jsonl_skips_bad_lines(self):
        p = os.path.join(self.tmp.name, "log.jsonl")
        with open(p, "w") as f:
            f.write('{"ts": 1}\n{broken\n\n[1, 2]\n{"ts": 2}\n')
        self.assertEqual(jobs.read_jsonl(p), [{"ts": 1}, {"ts": 2}])
        self.assertEqual(jobs.read_jsonl(os.path.join(self.tmp.name, "missing.jsonl")), [])

    def test_job_lock_non_blocking(self):
        with jobs.job_lock("x") as a:
            self.assertTrue(a)
            # a second open file description on the same lock file is refused while the first holds it
            with jobs.job_lock("x", blocking=False) as b:
                self.assertFalse(b)
        with jobs.job_lock("x", blocking=False) as c:
            self.assertTrue(c)


class ParsingTests(unittest.TestCase):
    def test_parse_json_variants(self):
        self.assertEqual(jobs.parse_json('{"a": 1}'), {"a": 1})
        self.assertEqual(jobs.parse_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(jobs.parse_json('Sure, {here} it is:\n{"a": {"b": [1]}}'), {"a": {"b": [1]}})
        with self.assertRaises(ValueError):
            jobs.parse_json("no json here")

    def test_is_limit_is_specific(self):
        for msg in ("Claude AI usage limit reached|1765", "API 429: rate limited", "resets at 5pm", "quota exceeded",
                    "Individual quota reached", "Overloaded"):
            self.assertTrue(jobs.is_limit(msg), msg)
        for msg in ("token limit for this document", "size limit 12 MB", "file not found", ""):
            self.assertFalse(jobs.is_limit(msg), msg)

    def test_safe_url(self):
        self.assertEqual(jobs.safe_url(" https://x.y/a?b=1 "), "https://x.y/a?b=1")
        self.assertEqual(jobs.safe_url("http://x.y"), "http://x.y")
        for u in ("javascript:alert(1)", "https://x.y/a b", 'https://x.y/"onmouseover', None, "data:text/html,1"):
            self.assertEqual(jobs.safe_url(u), "", u)

    def test_arg_value_and_positional(self):
        argv = ["x.py", "id1", "--days", "7", "--force", "id2", "--hours"]
        self.assertEqual(jobs.arg_value("--days", 3, int, argv), 7)
        self.assertEqual(jobs.arg_value("--hours", 24.0, float, argv), 24.0)    # missing value: default
        self.assertEqual(jobs.arg_value("--limit", 40, int, argv), 40)
        self.assertEqual(jobs.arg_value("--days", 3, int, ["x", "--days", "seven"]), 3)
        self.assertEqual(jobs.positional(("--days",), argv), ["id1", "id2"])

    def test_strip_html(self):
        self.assertEqual(jobs.strip_html("<p>Agenda:<br>1. <b>Stripe</b></p>"), "Agenda: 1. Stripe")


class RunTests(unittest.TestCase):
    def test_run_cli_kills_the_process_tree_on_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "grandchild-alive")
            with open(os.path.join(d, "grandchild.py"), "w") as f:   # writes the marker after 2 s, unless killed
                f.write(f"import time\ntime.sleep(2)\nopen({marker!r}, 'w').close()\n")
            with open(os.path.join(d, "child.py"), "w") as f:        # starts the grandchild, then hangs
                f.write("import subprocess, sys, time\n"
                        f"subprocess.Popen([sys.executable, {os.path.join(d, 'grandchild.py')!r}])\ntime.sleep(30)\n")
            t = time.time()
            with self.assertRaises(RuntimeError):
                jobs.run_cli([sys.executable, os.path.join(d, "child.py")], timeout=0.5, cwd=d)
            self.assertLess(time.time() - t, 10)
            time.sleep(2.5)
            self.assertFalse(os.path.exists(marker), "grandchild survived the timeout")

    def test_stopping_the_job_stops_its_ai_runs(self):
        """launchd/`meetings off` sends SIGTERM to the job: the child group run_cli started must go too."""
        import signal
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "child-alive")
            with open(os.path.join(d, "child.py"), "w") as f:
                f.write(f"import time\ntime.sleep(3)\nopen({marker!r}, 'w').close()\n")
            with open(os.path.join(d, "job.py"), "w") as f:   # a job that runs the child through run_cli
                f.write(f"import sys\nsys.path.insert(0, {os.path.join(HERE, 'src')!r})\nfrom meetings.core import jobs\n"
                        f"jobs.run_cli([sys.executable, {os.path.join(d, 'child.py')!r}], timeout=60)\n")
            job = subprocess.Popen([sys.executable, "-I", os.path.join(d, "job.py")])
            time.sleep(1.0)
            job.send_signal(signal.SIGTERM)
            job.wait(timeout=10)
            time.sleep(3)
            self.assertFalse(os.path.exists(marker), "the AI run kept going after its job was stopped")

    def test_uncaptured_output_goes_to_our_stdout(self):
        r = jobs.run_cli([sys.executable, "-c", "print('hi')"], timeout=10, capture=False)
        self.assertEqual(r.returncode, 0)
        self.assertIsNone(r.stdout)

    def test_run_batch_counts_failures_and_stops_at_limits(self):
        ms = [{"id": f"m{i}", "date": dt.date(2026, 12, i), "meta": {"title": f"T{i}"}} for i in range(1, 6)]
        calls = []

        def fn(m):
            calls.append(m["id"])
            if m["id"] == "m4":
                raise RuntimeError("usage limit reached")
            raise RuntimeError("boom")
        with mock.patch.object(jobs.failures, "should_try", return_value=True), \
                mock.patch.object(jobs.failures, "record") as rec, mock.patch("sys.stderr"):
            n = jobs.run_batch("t", ms, fn, "test")
        self.assertEqual(calls, ["m5", "m4"])      # newest first; stops at the usage limit
        self.assertEqual(n, 2)
        self.assertEqual(rec.call_count, 2)
        with mock.patch.object(jobs.failures, "should_try", return_value=True), \
                mock.patch.object(jobs.failures, "record"), mock.patch("sys.stderr"):
            calls.clear()
            jobs.run_batch("t", ms, lambda m: calls.append(m["id"]) or (_ for _ in ()).throw(RuntimeError("x")), "test", max_runs=2)
        self.assertEqual(len(calls), 2)           # failed runs count toward the cap (no paid retry storm)


class AttachmentRetryTests(unittest.TestCase):
    def test_retry_due(self):
        now = dt.datetime.now().astimezone()
        self.assertFalse(attachments.retry_due({"status": "saved"}))
        self.assertTrue(attachments.retry_due({"status": "failed"}))                       # old record, no tries yet
        self.assertFalse(attachments.retry_due({"status": "failed", "tries": 1, "tried_at": now.isoformat()}))
        old = (now - dt.timedelta(hours=attachments.RETRY_H + 1)).isoformat()
        self.assertTrue(attachments.retry_due({"status": "failed", "tries": 1, "tried_at": old}))
        self.assertFalse(attachments.retry_due({"status": "failed", "tries": attachments.MAX_TRIES, "tried_at": old}))

    def test_unreported_files_count_as_tries_and_pull_retries(self):
        w = {"thread_url": "https://mail.google.com/x", "subject": "S", "from": "A", "date": "2026-12-01",
             "filename": "plan.pdf", "mimeType": "application/pdf"}
        m = {"id": "m1", "date": dt.date(2026, 12, 1), "meta": {"title": "T"}, "summary": "", "notes": ""}
        saved = []
        now = dt.datetime.now().astimezone().isoformat()
        prev = {"items": [{**w, "status": "failed", "tries": 1, "tried_at": now}]}
        with mock.patch.object(attachments, "wanted_for", return_value=[w]), \
                mock.patch.object(attachments.jobs, "newest_json", return_value=prev), \
                mock.patch.object(attachments.jobs, "write_new_json", side_effect=lambda *a, **k: saved.append(a[2]) or "p"), \
                mock.patch.object(attachments, "download", return_value=({}, 0)) as dl:
            self.assertIsNone(attachments.run_meeting(m))                 # automatic: inside the retry wait, nothing
            dl.assert_not_called()
            attachments.run_meeting(m, explicit=True)                      # Pull: tries again now
            dl.assert_called_once()
        it = saved[-1]["items"][0]
        self.assertEqual((it["status"], it["tries"]), ("failed", 2))       # not reported back = another failed try

    def test_html_attachment_is_read_without_textutil(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.html")
            with open(p, "w") as f:
                f.write('<html><style>x{}</style><script>alert(1)</script><p>Q4 &amp; plan</p><img src="https://t.example/x.png"></html>')
            with mock.patch("subprocess.run") as run:
                t = attachments.extract_text(p)
            run.assert_not_called()
            self.assertEqual(t.split(), ["Q4", "&", "plan"])


class ProjectIdStripTests(unittest.TestCase):
    def test_meeting_ids_removed_but_not_product_names(self):
        import re
        with open(os.path.join(HERE, "src", "meetings", "ai", "projects.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn(r'r"\s*\(?\bM\d+\b\)?"', src)   # the old pattern ate "M365"
        idmap = {"M1": 1, "M3": 3}
        line = next(x for x in src.splitlines() if x.strip().startswith("strip = lambda"))
        body = line.split("=", 1)[1] + "".join(src.splitlines()[src.splitlines().index(line) + 1:][:2])
        strip = eval(body.strip(), {"re": re, "idmap": idmap})  # noqa: S307 - our own source
        self.assertEqual(strip("Move to M365 (M1, M3)"), "Move to M365")
        self.assertEqual(strip("Apple M2 chips (M2)"), "Apple M2 chips (M2)")


if __name__ == "__main__":
    json  # noqa: B018
    unittest.main()
