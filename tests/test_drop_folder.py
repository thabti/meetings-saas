"""Drop-folder import (watch_folder.py): formats, metadata, the append-only log, settle time. No AI, no network.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
Temp folders are created with mkdtemp and left in place (nothing is deleted).
"""
import datetime as dt
import glob
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import digest  # noqa: E402
from meetings.sources import drop_folder as wf  # noqa: E402

VTT = """WEBVTT

NOTE exported by a recorder

1
00:00:01.000 --> 00:00:04.000
<v Alice Park>Morning everyone, let's start with the launch.</v>

2
00:00:04.500 --> 00:00:07.000
<v Alice Park>We are two days behind.</v>

3
00:01:05.000 --> 00:01:09.500
<v Ben Ortiz>I can take the release notes &amp; the checklist.</v>

4
00:02:10.000 --> 00:02:12.000
<v Alice Park>Thanks Ben.</v>
"""

SRT = """1
00:00:02,000 --> 00:00:03,000
Carla Diaz: Hi both.

2
00:00:03,500 --> 00:00:05,000
Carla Diaz: Quick one today.

3
00:00:05,000 --> 00:00:09,000
Dev Moreno: Fine by me.
"""

MD = """---
title: Budget review
date: 2026-11-03
start: 2026-11-03 10:15
participants:
  - Erin Moss
  - Femi Ade
---
# Budget review

Short intro line.

## Summary
We agreed to keep the Q1 budget flat.

### Details
Two vendors were compared.

## Action items
- [ ] Send the budget sheet (owner: Erin Moss) (due 2026-11-10)
- [x] Book the follow-up
"""

OTTER_TXT = """Gina Lowe  0:03
Welcome to the retro.
Hal Kim  0:12
Thanks. The deploy went fine.
Gina Lowe  0:40
What should we change?
Hal Kim  1:05
Smaller pull requests.
"""

PLAIN_NOTES = """Ideas for the offsite
Owner: Ivy
Budget: small
Location: TBD
We could do a half-day workshop and a dinner.
"""


def docx_bytes(paragraphs):
    """A minimal .docx: [(style or '', text)]."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = ""
    for style, text in paragraphs:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body += f"<w:p>{ppr}<w:r><w:t xml:space=\"preserve\">{text}</w:t></w:r></w:p>"
    doc = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def notes_in(root):
    out = []
    for p in sorted(glob.glob(os.path.join(root, "Inbox", "*.md"))):
        with open(p, encoding="utf-8") as f:
            meta, body = digest.front_matter(f.read())
        out.append((p, meta, digest.split_sections(body)))
    return out


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="meetings-wf-test-")
        self.drop = os.path.join(self.root, "Drop")
        os.makedirs(self.drop)
        self.lines = []

    def put(self, name, data, age=300):
        p = os.path.join(self.drop, name)
        with open(p, "xb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        t = time.time() - age
        os.utime(p, (t, t))
        return p

    def run_once(self, **kw):
        return wf.run_once(self.drop, self.root, out=self.lines.append, **kw)


class FormatTests(Fixture):
    def test_vtt_merges_turns_keeps_first_timestamp(self):
        self.put("2026-12-01 0930 Launch sync.vtt", VTT)
        imported, errors = self.run_once()
        self.assertEqual((len(imported), errors), (1, []))
        [(path, meta, secs)] = notes_in(self.root)
        self.assertEqual(meta["title"], "Launch sync")
        self.assertEqual((meta["date"], meta["start"]), ("2026-12-01", "2026-12-01 09:30"))
        self.assertEqual(meta["participants"], ["Alice Park", "Ben Ortiz"])
        self.assertTrue(meta["anarlog_id"].startswith("drop-"))
        self.assertEqual(meta["source_file"], os.path.abspath(os.path.join(self.drop, "2026-12-01 0930 Launch sync.vtt")))
        self.assertEqual(meta["duration_min"], 2)
        tx = secs["transcript"]
        self.assertIn("**[00:00:01] Alice Park:** Morning everyone, let's start with the launch. We are two days behind.", tx)
        self.assertIn("**[00:01:05] Ben Ortiz:** I can take the release notes & the checklist.", tx)
        self.assertEqual(tx.count("Alice Park:"), 2)
        self.assertNotIn("-->", tx)

    def test_srt_speaker_prefixes(self):
        self.put("Weekly sync_20261202.srt", SRT)
        self.run_once()
        [(_, meta, secs)] = notes_in(self.root)
        self.assertEqual((meta["title"], meta["date"]), ("Weekly sync", "2026-12-02"))
        self.assertEqual(meta["participants"], ["Carla Diaz", "Dev Moreno"])
        self.assertIn("**[00:00:02] Carla Diaz:** Hi both. Quick one today.", secs["transcript"])

    def test_markdown_front_matter_sections_and_actions(self):
        self.put("budget.md", MD)
        self.run_once()
        [(_, meta, secs)] = notes_in(self.root)
        self.assertEqual((meta["title"], meta["start"]), ("Budget review", "2026-11-03 10:15"))
        self.assertEqual(meta["participants"], ["Erin Moss", "Femi Ade"])
        self.assertIn("keep the Q1 budget flat", secs["summary"])
        self.assertIn("Two vendors", secs["summary"])
        self.assertEqual(secs["actions"][0], {"task": "Send the budget sheet", "done": False, "owner": "Erin Moss", "due": "2026-11-10"})
        self.assertTrue(secs["actions"][1]["done"])

    def test_docx_headings_and_transcript(self):
        self.put("Dec 4 2026 Design crit.docx", docx_bytes([("Title", "Design crit"), ("Heading1", "Notes"),
                                                           ("", "The new nav is approved."), ("Heading1", "Next steps"),
                                                           ("ListParagraph", "Update the icons")]))
        self.run_once()
        [(_, meta, secs)] = notes_in(self.root)
        self.assertEqual((meta["title"], meta["date"]), ("Design crit", "2026-12-04"))
        self.assertIn("new nav is approved", secs["summary"])
        self.assertEqual(secs["actions"][0]["task"], "Update the icons")

    def test_plain_text_transcript_and_plain_notes(self):
        self.put("Retro 2026-12-05.txt", OTTER_TXT)
        self.put("offsite ideas.txt", PLAIN_NOTES)
        self.run_once()
        notes = {m["title"]: s for _, m, s in notes_in(self.root)}
        self.assertIn("**[00:00:03] Gina Lowe:** Welcome to the retro.", notes["Retro"]["transcript"])
        self.assertEqual(notes["offsite ideas"]["transcript"], "")
        self.assertIn("half-day workshop", notes["offsite ideas"]["summary"])

    def test_simple_json_and_unrelated_json(self):
        self.put("call.json", json.dumps({"title": "Vendor call", "date": "2026-12-06T13:00:00",
                                          "sentences": [{"speaker_name": "Kay", "text": "Hello", "start_time": 1.5},
                                                        {"speaker_name": "Lou", "text": "Hi", "start_time": 4}]}))
        self.put("settings.json", json.dumps({"theme": "dark"}))
        imported, _ = self.run_once()
        self.assertEqual(len(imported), 1)
        [(_, meta, secs)] = notes_in(self.root)
        self.assertEqual((meta["title"], meta["start"]), ("Vendor call", "2026-12-06 13:00"))
        self.assertIn("**[00:00:01] Kay:** Hello", secs["transcript"])


class LogTests(Fixture):
    def test_rerun_imports_nothing_and_change_gives_new_version_same_id(self):
        src = self.put("2026-12-01 Launch sync.vtt", VTT)
        self.assertEqual(len(self.run_once()[0]), 1)
        self.assertEqual(self.run_once(), ([], []))
        t = time.time() - 200
        os.utime(src, (t, t))   # touched, not changed: still nothing
        self.assertEqual(self.run_once(), ([], []))
        with open(src, "a", encoding="utf-8") as f:   # changed (appended a cue)
            f.write("\n5\n00:03:00.000 --> 00:03:02.000\n<v Ben Ortiz>One more thing.</v>\n")
        os.utime(src, (t, t))
        imported, _ = self.run_once()
        self.assertEqual(len(imported), 1)
        notes = notes_in(self.root)
        self.assertEqual(len(notes), 2)
        self.assertEqual(len({m["anarlog_id"] for _, m, _ in notes}), 1)
        newest = max((p for p, _, _ in notes), key=os.path.getmtime)
        self.assertIn("updated", os.path.basename(newest))
        log = wf.read_log(wf.state_path(self.root))
        self.assertEqual([r["status"] for r in log], ["imported", "unchanged", "imported"])

    def test_unsettled_file_waits(self):
        self.put("fresh.vtt", VTT, age=5)
        self.assertEqual(self.run_once(), ([], []))
        self.assertEqual(notes_in(self.root), [])

    def test_dry_run_writes_nothing(self):
        self.put("2026-12-01 Launch sync.vtt", VTT)
        imported, _ = self.run_once(dry_run=True)
        self.assertEqual(len(imported), 1)
        self.assertEqual(notes_in(self.root), [])
        self.assertFalse(os.path.exists(wf.state_path(self.root)))

    def test_source_is_never_changed(self):
        src = self.put("2026-12-01 Launch sync.vtt", VTT)
        def state():
            with open(src, "rb") as f:
                return os.path.getmtime(src), f.read()
        before = state()
        self.run_once()
        self.assertEqual(state(), before)

    def test_broken_docx_is_logged_once(self):
        self.put("broken.docx", b"not a zip")
        imported, errors = self.run_once()
        self.assertEqual((imported, len(errors)), ([], 1))
        self.assertEqual(self.run_once(), ([], []))


class NameTests(unittest.TestCase):
    def test_dates_in_file_names(self):
        cases = {
            "2026-12-14 1430 Weekly sync.vtt": ("Weekly sync", dt.date(2026, 12, 14), dt.time(14, 30)),
            "Weekly sync_20261214.transcript.vtt": ("Weekly sync", dt.date(2026, 12, 14), None),
            "Dec 14 2026 Design review.txt": ("Design review", dt.date(2026, 12, 14), None),
            "Project kickoff - 14 December 2026 at 3pm.docx": ("Project kickoff", dt.date(2026, 12, 14), dt.time(15, 0)),
            "Marketing 12 2026 plan.md": ("Marketing 12 2026 plan", None, None),
        }
        for name, want in cases.items():
            self.assertEqual(wf.title_from_name(name), want, name)

    def test_id_is_stable_per_path(self):
        self.assertEqual(wf.note_id("/a/b.vtt"), wf.note_id("/a/b.vtt"))
        self.assertNotEqual(wf.note_id("/a/b.vtt"), wf.note_id("/a/c.vtt"))


if __name__ == "__main__":
    unittest.main()
