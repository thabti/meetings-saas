"""Backup tests in a temp folder (never touches iCloud or the real notes)."""
import os
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import backup  # noqa: E402


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src, self.dest = os.path.join(self.tmp.name, "notes"), os.path.join(self.tmp.name, "icloud")
        os.makedirs(os.path.join(self.src, "Inbox"))
        os.makedirs(os.path.join(self.src, "Digests", "state"))
        with open(os.path.join(self.src, "Inbox", "a.md"), "w") as f:
            f.write("---\ndate: 2026-12-01\n---\nhi")
        self.log = os.path.join(self.src, "Digests", "state", "actions.jsonl")
        with open(self.log, "w") as f:
            f.write('{"k": 1}\n')
        self.patches = [mock.patch.object(backup, "ROOT", self.src), mock.patch.object(backup, "DEST", self.dest),
                        mock.patch.object(backup, "LOG", os.path.join(self.src, "Digests", "state", "backups.jsonl")),
                        mock.patch.object(backup, "CONFIG", os.path.join(self.tmp.name, "none.json")),
                        mock.patch.object(backup, "available", return_value=True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_append_during_backup_still_verifies(self):
        real = backup.manifest

        def manifest_then_append():   # the app appends a tick right after the first manifest was made
            m = real()
            with open(self.log, "a") as f:
                f.write('{"k": 2}\n')
            return m
        with mock.patch.object(backup, "manifest", manifest_then_append):
            r = backup.backup(force=True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["verified"])
        path = os.path.join(self.dest, r["file"])
        with tarfile.open(path) as t:
            names = t.getnames()
            self.assertEqual(names[0], "manifest.json")             # first: quick to read for the list
            self.assertIn("manifest-final.json", names)
            self.assertIn(b'"k": 2', t.extractfile("Meeting-Notes/Digests/state/actions.jsonl").read())
        self.assertTrue(backup.verify(path)["ok"])

    def test_unchanged_data_is_skipped_and_restore_adds_only_missing(self):
        first = backup.backup()
        self.assertTrue(first["ok"])
        self.assertTrue(backup.backup().get("skipped"))
        with open(self.log, "a") as f:    # a line only in the backup's copy... then restore into a fresh folder
            f.write('{"k": 3}\n')
        __import__("time").sleep(1.1)       # backup names have one-second resolution (a clash is refused)
        second = backup.backup()
        self.assertTrue(second["ok"], second)
        fresh = os.path.join(self.tmp.name, "fresh")
        os.makedirs(os.path.join(fresh, "Digests", "state"))
        with open(os.path.join(fresh, "Digests", "state", "actions.jsonl"), "w") as f:
            f.write('{"k": 1}\n{"k": 9}\n')
        with mock.patch.object(backup, "ROOT", fresh):
            rep = backup.restore(second["file"])
        self.assertTrue(rep["ok"])
        self.assertIn("Meeting-Notes/Inbox/a.md", rep["added_files"])
        with open(os.path.join(fresh, "Digests", "state", "actions.jsonl")) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[:2], ['{"k": 1}', '{"k": 9}'])   # local lines kept, in place
        self.assertIn('{"k": 3}', lines)                        # missing ones appended


if __name__ == "__main__":
    unittest.main()
