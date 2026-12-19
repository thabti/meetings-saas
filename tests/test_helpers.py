"""Unit tests for the pure helpers (stdlib unittest, no network, no AI calls, never touches ~/Documents).

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import attachments  # noqa: E402
from meetings.core import digest  # noqa: E402
from meetings.ai import enrich  # noqa: E402
from meetings.core import failures  # noqa: E402
from meetings.core import llm  # noqa: E402
from meetings.google.mail_view import thread_id  # noqa: E402


class DigestTests(unittest.TestCase):
    def test_front_matter_parses_json_values(self):
        meta, body = digest.front_matter('---\ntitle: "Sync"\nparticipants: ["A", "B"]\nduration_min: 30\n---\nHello')
        self.assertEqual(meta, {"title": "Sync", "participants": ["A", "B"], "duration_min": 30})
        self.assertEqual(body, "Hello")

    def test_front_matter_without_header(self):
        self.assertEqual(digest.front_matter("just text"), ({}, "just text"))

    def test_split_sections_actions_and_transcript(self):
        body = ("## Summary\nWe agreed.\n## Action items\n- [ ] Ship it [owner: Sam] (due 2026-12-20)\n- [x] Done thing\n"
                "## My notes\nmine\n## Transcript\n<details><summary>t</summary>\n**A:** hi\n</details>")
        s = digest.split_sections(body)
        self.assertEqual(s["summary"], "We agreed.")
        self.assertEqual(s["actions"][0], {"task": "Ship it", "done": False, "owner": "Sam", "due": "2026-12-20"})
        self.assertTrue(s["actions"][1]["done"])
        self.assertEqual(s["notes"], "mine")
        self.assertEqual(s["transcript"], "**A:** hi")

    def test_md_to_html_escapes_and_nests(self):
        h = digest.md_to_html("# Title\n- a <b>\n  - b **bold**\n1. one\n> quote")
        self.assertIn("<h4>Title</h4>", h)
        self.assertIn("a &lt;b&gt;", h)
        self.assertIn("<ul>\n<li>b <strong>bold</strong></li>\n</ul>", h)
        self.assertIn("<ol>", h)
        self.assertIn("<blockquote>quote</blockquote>", h)

    def test_md_inline_only_http_links(self):
        self.assertIn('<a href="https://x.y">x</a>', digest.md_inline("[x](https://x.y)"))
        self.assertNotIn("<a", digest.md_inline("[x](javascript:alert(1))"))


class LlmTests(unittest.TestCase):
    def test_strict_closes_objects_and_requires_all(self):
        s = llm.strict({"type": "object", "properties": {"a": {"type": "object", "properties": {"b": {"type": "string"}}}}})
        self.assertFalse(s["additionalProperties"])
        self.assertEqual(s["required"], ["a"])
        self.assertEqual(s["properties"]["a"]["required"], ["b"])

    def test_parse_strips_fences_and_prose(self):
        self.assertEqual(llm._parse('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(llm._parse('Here you go:\n{"a": {"b": 2}}'), {"a": {"b": 2}})


class MailTests(unittest.TestCase):
    def test_thread_id_from_decimal_link(self):
        self.assertEqual(thread_id("https://mail.google.com/mail/?authuser=x#all/thread-f:1700000000000000001"), "17979cfe362a0001")

    def test_thread_id_from_hex_and_garbage(self):
        self.assertEqual(thread_id("https://mail.google.com/mail/u/0/#inbox/17979cfe362a0001"), "17979cfe362a0001")
        self.assertEqual(thread_id("https://example.com/"), "")
        self.assertEqual(thread_id(None), "")


class EnrichTests(unittest.TestCase):
    def test_clean_attachments_drops_inline_and_duplicates(self):
        out = enrich.clean_attachments(["image001.png", {"filename": "Plan.pdf", "mimeType": "application/pdf"},
                                        {"filename": "plan.PDF"}, "invite.ics", "Outlook-abc.png", "deck.pptx"])
        self.assertEqual([a["filename"] for a in out], ["Plan.pdf", "deck.pptx"])

    def test_clean_links_filters_and_unwraps(self):
        out = enrich.clean_links([
            {"url": "https://meet.google.com/abc", "title": "join"},
            {"url": "http://insecure.example/doc", "title": "http"},
            {"url": "https://eur01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fdocs.google.com%2Fd%2F1&data=x", "title": "Spec"},
            {"url": "https://docs.google.com/d/1", "title": "dup"},
            {"url": "https://site.atlassian.net/wiki/x", "title": "Design", "kind": "confluence"}, "not a dict"])
        self.assertEqual([l["url"] for l in out], ["https://docs.google.com/d/1", "https://site.atlassian.net/wiki/x"])
        self.assertEqual(out[0]["kind"], "other")


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_safe_name_blocks_traversal(self):
        self.assertEqual(attachments.safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(attachments.safe_name("a/b\\c:d.pdf"), "b_c_d.pdf")
        self.assertEqual(attachments.safe_name(".hidden"), "hidden")
        self.assertEqual(attachments.safe_name(""), "attachment")
        self.assertEqual(attachments.safe_name('Q4 "final" <v2>?.pdf'), "Q4 _final_ _v2_.pdf")   # Windows-safe
        self.assertEqual(attachments.safe_name("notes. "), "notes")
        self.assertEqual(attachments.safe_name("CON.txt"), "_CON.txt")
        self.assertEqual(attachments.safe_name("a|b*c"), "a_b_c")

    def test_store_never_overwrites(self):
        a, b = os.path.join(self.d, "a"), os.path.join(self.d, "b")
        for path, text in ((a, "one"), (b, "two")):
            with open(path, "w") as f:
                f.write(text)
        out = os.path.join(self.d, "out")
        p1, _ = attachments.store(a, out, "x.txt")
        p2, _ = attachments.store(a, out, "x.txt")   # same content: reused
        p3, _ = attachments.store(b, out, "x.txt")   # different content: new name
        self.assertEqual(p1, p2)
        self.assertEqual(os.path.basename(p3), "x (2).txt")
        with open(p1) as f:
            self.assertEqual(f.read(), "one")

    def _zip(self, name, files):
        p = os.path.join(self.d, name)
        with zipfile.ZipFile(p, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return p

    def test_extract_docx_and_pptx(self):
        docx = self._zip("a.docx", {"word/document.xml": "<w:p><w:t>Hello &amp; bye</w:t></w:p><w:p><w:t>Two</w:t></w:p>"})
        self.assertEqual(attachments.extract_text(docx).split(), ["Hello", "&", "bye", "Two"])
        pptx = self._zip("a.pptx", {"ppt/slides/slide2.xml": "<a:p><a:t>Second</a:t></a:p>",
                                    "ppt/slides/slide10.xml": "<a:p><a:t>Tenth</a:t></a:p>",
                                    "ppt/slides/slide1.xml": "<a:p><a:t>First</a:t></a:p>"})
        t = attachments.extract_text(pptx)
        self.assertLess(t.index("First"), t.index("Second"))
        self.assertLess(t.index("Second"), t.index("Tenth"))

    def test_extract_bad_zip_is_empty(self):
        p = os.path.join(self.d, "bad.docx")
        with open(p, "w") as f:
            f.write("not a zip")
        with mock.patch("sys.stderr"):
            self.assertEqual(attachments.extract_text(p), "")


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(failures, "LOG", os.path.join(self.tmp.name, "f.jsonl"))
        self.p.start()
        self.o = mock.patch.object(failures, "online", return_value=True)
        self.o.start()

    def tearDown(self):
        self.p.stop()
        self.o.stop()
        self.tmp.cleanup()

    def test_backoff_then_clear(self):
        self.assertTrue(failures.should_try("jira", "m1"))
        failures.record("jira", "m1", "boom", "Title")
        self.assertFalse(failures.should_try("jira", "m1"))          # waits BACKOFF_H[0] hours
        self.assertEqual(failures.attention()[0]["failures"], 1)
        failures.record("jira", "m1")                                # success clears it
        self.assertTrue(failures.should_try("jira", "m1"))
        self.assertEqual(failures.attention(), [])

    def test_limits_are_not_the_items_fault(self):
        failures.record("jira", "m2", "usage limit reached, resets 5pm")
        self.assertTrue(failures.should_try("jira", "m2"))

    def test_gives_up_after_backoff_steps(self):
        old = (dt.datetime.now().astimezone() - dt.timedelta(days=30)).isoformat(timespec="seconds")
        with open(failures.LOG, "a") as f:
            for _ in range(len(failures.BACKOFF_H) + 1):
                f.write(json.dumps({"ts": old, "job": "jira", "key": "m3", "error": "x"}) + "\n")
        self.assertFalse(failures.should_try("jira", "m3"))


if __name__ == "__main__":
    unittest.main()
