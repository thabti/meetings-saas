"""Duplicate-action merging and reply-draft checks (no AI calls, nothing written outside a temp folder)."""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import dedupe_actions  # noqa: E402
from meetings.google import mail_reply  # noqa: E402
from meetings.web import server  # noqa: E402


class DedupeTests(unittest.TestCase):
    def meeting(self):
        acts = [{"key": f"m1::T{i}", "task": f"Task {i}", "owner": ""} for i in range(1, 6)]
        return {"id": "m1", "title": "T", "date": "2026-12-09", "actions": acts}

    def test_ai_groups_are_sanitised(self):
        m = self.meeting()
        reply = {"meetings": [{"meeting": "m1", "groups": [
            {"keep": "A1", "dupes": ["A2", "A2", "A9", "A1"], "why": "same"},    # repeats, unknown and self ids dropped
            {"keep": "A2", "dupes": ["A3"], "why": "x"},                          # A2 is already used: whole group dropped
            {"keep": "A4", "dupes": ["A5"], "why": "y"}]}]}
        saved = []
        with mock.patch.object(dedupe_actions.llm, "run_json", return_value=(reply, "codex")), \
                mock.patch.object(dedupe_actions.jobs, "write_new_json", side_effect=lambda *a, **k: saved.append(a[2])):
            dedupe_actions.check([m])
        g = saved[0]["groups"]
        self.assertEqual([(x["keep"], x["dupes"]) for x in g], [("m1::T1", ["m1::T2"]), ("m1::T4", ["m1::T5"])])
        self.assertEqual(saved[0]["fingerprint"], dedupe_actions.fingerprint(m))

    def test_server_hides_duplicates_under_the_kept_item(self):
        m = self.meeting()
        res = {"m1": {"groups": [{"keep": "m1::T1", "dupes": ["m1::T2", "m1::T3"], "why": "same"},
                                 {"keep": "m1::T9", "dupes": ["m1::T4"], "why": "gone"}]}}   # keep missing: ignored
        with mock.patch.object(server, "email_context", return_value=res):
            server.apply_action_dupes([m])
        self.assertEqual([a["key"] for a in m["actions"]], ["m1::T1", "m1::T4", "m1::T5"])
        self.assertEqual(m["actions"][0]["merged_keys"], ["m1::T2", "m1::T3"])


class ReplyTests(unittest.TestCase):
    def test_reply_arguments(self):
        a = mail_reply.args_for({"to": ["A@x.com", "bad", "a@x.com"], "cc": ["a@x.com", "c@y.org"], "subject": "Call",
                                 "body": " hi ", "message_url": "https://mail.google.com/x#all/thread-f:1|msg-f:255"})
        self.assertEqual(a["to"], ["a@x.com"])
        self.assertEqual(a["cc"], ["c@y.org"])            # nobody twice
        self.assertEqual(a["subject"], "Re: Call")
        self.assertEqual(a["replyToMessageId"], "ff")       # stays in the thread
        self.assertTrue(a["includeSignature"])
        self.assertEqual(mail_reply.args_for({"to": ["a@x.com"], "subject": "RE: x", "body": "y"})["subject"], "RE: x")

    def test_reply_refuses_empty_or_unaddressed(self):
        with self.assertRaises(ValueError):
            mail_reply.args_for({"to": ["not-an-email"], "body": "hi"})
        with self.assertRaises(ValueError):
            mail_reply.args_for({"to": ["a@x.com"], "body": "   "})


if __name__ == "__main__":
    unittest.main()


class GeminiNoNotesTests(unittest.TestCase):
    def test_an_empty_extraction_is_not_usable(self):
        from meetings.sources import google_meet
        empty = {"title": "x", "headline": "", "topics": [], "next_steps": [], "details": []}
        self.assertTrue(google_meet.usable(empty))   # a reason: the next AI is tried
        self.assertEqual(google_meet.usable({**empty, "topics": [{"title": "t", "bullets": ["b"]}]}), "")
        self.assertEqual(google_meet.usable({**empty, "headline": "A summary wasn't produced for this meeting"}), "")

    def test_no_summary_without_transcript_is_skipped_not_failed(self):
        from meetings.sources import google_meet
        doc = {"id": "abc", "title": "UX - Catch-up - 2026/12/09 15:00 GMT+03:00 - Notes by Gemini"}
        x = {"headline": "", "topics": [], "next_steps": [], "details": [], "attendees": [], "title": "UX"}
        with self.assertRaises(google_meet.NoNotes):
            google_meet.write_note(doc, dict(x), transcript="", no_summary=True)
        with self.assertRaises(ValueError):     # an ordinary empty extraction is still a (retried) failure
            google_meet.write_note(doc, dict(x), transcript="")
