"""Reset (store/reset.py): Settings -> Danger zone and `meetings reset` delete the meeting data, only after a backup.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import reset  # noqa: E402


def touch(p, text="x"):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


class ResetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.notes, self.cache = os.path.join(base, "Meetings"), os.path.join(base, "cache")
        touch(os.path.join(self.notes, "Inbox", "2026-01-05 Kickoff with Acme.md"), "# Kickoff")
        touch(os.path.join(self.notes, "Reviewed", "2026-01-02 Planning.md"), "# Planning")
        touch(os.path.join(self.notes, "Digests", "state", "ticks.jsonl"), "{}\n")
        touch(os.path.join(self.notes, "Attachments", "m1", "deck.pdf"))
        touch(os.path.join(self.notes, "Other", "keep.txt"))           # not ours: kept
        touch(os.path.join(self.cache, "att-previews", "a.png"))
        touch(os.path.join(self.cache, "llm-limits.jsonl"))           # not data: kept
        self.backups = []

    def tearDown(self):
        self.tmp.cleanup()

    def ok_backup(self):
        self.backups.append(1)
        return {"ok": True, "path": "/backups/meeting-notes-x.tar.gz"}

    def test_inventory_counts_notes_and_changes_nothing(self):
        inv = reset.inventory(self.notes, self.cache)
        self.assertEqual(inv["notes"], 2)
        self.assertEqual({r["label"] for r in inv["parts"]},
                         {"Inbox", "Reviewed", "Digests", "Attachments", "attachment previews"})
        self.assertTrue(os.path.exists(os.path.join(self.notes, "Inbox", "2026-01-05 Kickoff with Acme.md")))

    def test_needs_the_word(self):
        for word in ("", "delete", "yes", None):
            r = reset.reset(word, self.notes, self.cache, make_backup=self.ok_backup)
            self.assertFalse(r["ok"])
        self.assertEqual(self.backups, [])
        self.assertTrue(os.path.isdir(os.path.join(self.notes, "Inbox")))

    def test_no_delete_when_the_backup_fails(self):
        r = reset.reset("DELETE", self.notes, self.cache, make_backup=lambda: {"ok": False, "error": "disk full"})
        self.assertFalse(r["ok"])
        self.assertIn("disk full", r["error"])
        self.assertTrue(os.path.exists(os.path.join(self.notes, "Reviewed", "2026-01-02 Planning.md")))

    def test_reset_backs_up_deletes_and_makes_empty_folders(self):
        r = reset.reset("DELETE", self.notes, self.cache, make_backup=self.ok_backup)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.backups, [1])
        self.assertEqual(r["backup"], "/backups/meeting-notes-x.tar.gz")
        for sub in ("Inbox", "Reviewed", os.path.join("Digests", "state")):
            self.assertEqual(os.listdir(os.path.join(self.notes, sub)), [])
        self.assertFalse(os.path.exists(os.path.join(self.notes, "Attachments")))
        self.assertFalse(os.path.exists(os.path.join(self.cache, "att-previews")))
        self.assertTrue(os.path.exists(os.path.join(self.notes, "Other", "keep.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.cache, "llm-limits.jsonl")))

    def test_refuses_a_folder_that_is_not_a_notes_folder(self):
        other = os.path.join(self.tmp.name, "Projects")
        touch(os.path.join(other, "code.py"))
        r = reset.reset("DELETE", other, self.cache, make_backup=self.ok_backup)
        self.assertFalse(r["ok"])
        self.assertEqual(self.backups, [])
        self.assertTrue(os.path.exists(os.path.join(other, "code.py")))

    def test_refuses_when_the_backup_folder_is_inside_the_data(self):
        why = reset.check(self.notes, os.path.join(self.notes, "Digests", "backups"))
        self.assertIn("backup folder", why)
        self.assertEqual(reset.check(self.notes, os.path.join(self.tmp.name, "Meetings Backups")), "")


if __name__ == "__main__":
    unittest.main()
