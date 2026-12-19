"""Anarlog import (anarlog.py): notes already in the folder (another install, an earlier version, a restore) are found
by their anarlog_id, so they are adopted instead of being written again. No Anarlog database needed.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.sources import anarlog  # noqa: E402


class AdoptTests(unittest.TestCase):
    def test_notes_on_disk_finds_ids_and_the_newest_copy(self):
        d = tempfile.mkdtemp(prefix="meetings-export-test-")
        def note(rel, aid, age):
            p = os.path.join(d, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(f'---\ntitle: "T"\nanarlog_id: {aid}\n---\n# T\n')
            t = time.time() - age
            os.utime(p, (t, t))
            return p
        note("Inbox/a.md", "abc-1", 300)
        newest = note("Inbox/a (2).md", "abc-1", 10)
        note("Reviewed/b.md", '"xyz-2"', 50)
        with open(os.path.join(d, "Inbox", "plain.md"), "w") as f:
            f.write("no front matter\n")
        with mock.patch.object(anarlog, "OUT", d):
            found = anarlog.notes_on_disk()
        self.assertEqual(set(found), {"abc-1", "xyz-2"})
        self.assertEqual(found["abc-1"][1], newest)

    def test_state_lives_with_the_notes(self):
        self.assertTrue(anarlog.STATE.startswith(os.path.join(anarlog.OUT, "Digests", "state")))


if __name__ == "__main__":
    unittest.main()
