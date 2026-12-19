"""Combining two recordings of one meeting (merge_notes.py): pure parts only, no AI.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import merge_notes  # noqa: E402

LONG = "<p>" + "Decided to move work to Jira. " * 12 + "</p>"
M = {"id": "gemini-1", "title": "NW / Acme Daily", "date": "2026-12-13", "sources": [
    {"id": "gemini-1", "label": "Google Meet 10:00", "summary_html": LONG + "<ul><li>Azure</li></ul>"},
    {"id": "an-2", "label": "Anarlog 10:00", "summary_html": LONG + "<ul><li>Jira</li></ul>"},
    {"id": "an-3", "label": "Anarlog 10:40", "summary_html": ""}]}


class MergeNotesTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(merge_notes.plain("<p>A &amp; B</p><ul><li>one</li><li>two</li></ul>"), "A & B\n- one\n- two")

    def test_only_recordings_with_notes_count(self):
        self.assertEqual([sid for _, sid, _ in merge_notes.usable_sources(M)], ["gemini-1", "an-2"])
        self.assertTrue(merge_notes.needs_merge(M))
        self.assertFalse(merge_notes.needs_merge({**M, "sources": M["sources"][:1]}))

    def test_fingerprint_changes_with_a_recording(self):
        fp = merge_notes.fingerprint(M)
        same = {**M, "sources": list(reversed(M["sources"]))}
        self.assertEqual(fp, merge_notes.fingerprint(same))  # order doesn't matter
        changed = {**M, "sources": [M["sources"][0], {**M["sources"][1], "summary_html": LONG + "<p>new</p>"}]}
        self.assertNotEqual(fp, merge_notes.fingerprint(changed))

    def test_prompt_has_both_and_is_capped(self):
        p = merge_notes.build_prompt(M, cap=8000)
        self.assertIn("=== Google Meet 10:00 ===", p)
        self.assertIn("=== Anarlog 10:00 ===", p)
        self.assertNotIn("Anarlog 10:40", p)

    def test_short_and_fallback_notes_are_included(self):
        meeting = {**M, "sources": [
            {"id": "an-2", "label": "Anarlog", "summary_html": "<p>Ship on Monday.</p>"},
            {"id": "gemini-1", "label": "Google Meet", "fallback": {"tldr": "Dana owns rollout.", "key_points": ["Start with staging."]}},
        ]}
        self.assertTrue(merge_notes.needs_merge(meeting))
        prompt = merge_notes.build_prompt(meeting)
        self.assertIn("Ship on Monday.", prompt)
        self.assertIn("Dana owns rollout.\nStart with staging.", prompt)

    def test_clean_drops_unknown_sources_and_junk(self):
        out = {"headline": "H", "points": ["a", "", 3], "decisions": ["d"], "open_questions": [],
               "only_in": [{"source": "anarlog 10:00", "fact": "f"}, {"source": "Zoom", "fact": "x"}, "junk"],
               "conflicts": [{"topic": "Tool", "versions": [{"source": "Google Meet 10:00", "says": "Azure"},
                                                           {"source": "Teams", "says": "?"}]}]}
        c = merge_notes.clean(out, ["Google Meet 10:00", "Anarlog 10:00"])
        self.assertEqual(c["points"], ["a", "3"])
        self.assertEqual(c["only_in"], [{"source": "Anarlog 10:00", "fact": "f"}])
        self.assertEqual(c["conflicts"][0]["versions"], [{"source": "Google Meet 10:00", "says": "Azure"}])


if __name__ == "__main__":
    unittest.main()
