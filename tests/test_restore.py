"""Restore (backup.py): any backup file, verified first, adds only what is missing, settings merged. Temp folders only.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import backup  # noqa: E402
from meetings.web import setup_api  # noqa: E402


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


class RestoreTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.mkdtemp(prefix="meetings-restore-test-")
        self.home, self.old, self.new = os.path.join(t, "home"), os.path.join(t, "old-notes"), os.path.join(t, "new-notes")
        self.bk, self.cfg_old, self.cfg_new = os.path.join(t, "Backups"), os.path.join(t, "old.json"), os.path.join(t, "new.json")
        write(os.path.join(self.old, "Inbox", "a.md"), "---\ntitle: A\ndate: 2026-12-01\n---\nnotes A\n")
        write(os.path.join(self.old, "Digests", "state", "actions.jsonl"), '{"k": 1}\n{"k": 2}\n')
        write(os.path.join(self.old, "Inbox", "same.md"), "from the backup\n")
        write(self.cfg_old, json.dumps({"me": "Alex Morgan", "llm_order": "claude", "port": 9000}))
        with self.at(self.old, self.cfg_old):
            r = backup.backup(force=True)
        self.assertTrue(r["ok"], r)
        self.file = r["path"]
        # a fresh install: an almost empty notes folder and a config with only a port
        write(os.path.join(self.new, "Digests", "state", "actions.jsonl"), '{"k": 2}\n{"k": 3}\n')
        write(os.path.join(self.new, "Inbox", "same.md"), "changed here\n")
        write(self.cfg_new, json.dumps({"port": 8775}))

    def at(self, root, cfg):
        return mock.patch.multiple(backup, ROOT=root, CONFIG=cfg, DEST=self.bk,
                                   LOG=os.path.join(root, "Digests", "state", "backups.jsonl"))

    def test_restore_from_a_file_anywhere_adds_only_what_is_missing(self):
        moved = os.path.join(self.home, "Desktop", "Meetings final backup 2026-12-14", os.path.basename(self.file))
        os.makedirs(os.path.dirname(moved))
        with open(self.file, "rb") as a, open(moved, "wb") as b:
            b.write(a.read())
        with self.at(self.new, self.cfg_new):
            r = backup.restore(moved)
        self.assertTrue(r["ok"], r)
        self.assertEqual(read(os.path.join(self.new, "Inbox", "a.md")), "---\ntitle: A\ndate: 2026-12-01\n---\nnotes A\n")
        self.assertEqual(read(os.path.join(self.new, "Inbox", "same.md")), "changed here\n")          # never overwritten
        self.assertEqual(read(os.path.join(self.new, "Digests", "state", "actions.jsonl")), '{"k": 2}\n{"k": 3}\n{"k": 1}\n')
        cfg = json.loads(read(self.cfg_new))
        self.assertEqual(cfg, {"port": 8775, "me": "Alex Morgan", "llm_order": "claude"})        # added, port kept
        self.assertEqual(r["settings_added"], ["llm_order", "me"])

    def test_finds_backups_in_the_folder_and_on_the_desktop(self):
        final = os.path.join(self.home, "Desktop", "Meetings final backup 2026-12-14")
        os.makedirs(final)
        name = "meeting-notes-20261201-090000.tar.gz"
        with open(self.file, "rb") as a, open(os.path.join(final, name), "wb") as b:
            b.write(a.read())
        with self.at(self.new, self.cfg_new), mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}):
            found = backup.find_backups()
        self.assertEqual({os.path.dirname(r["path"]) for r in found}, {self.bk, final})
        self.assertTrue(all(r["counts"]["notes"] == 2 for r in found))

    def test_a_damaged_backup_is_refused(self):
        bad = os.path.join(self.bk, "meeting-notes-20260101-000000.tar.gz")
        with open(self.file, "rb") as a, open(bad, "wb") as b:
            data = bytearray(a.read())
            data[len(data) // 2] ^= 0xFF
            b.write(bytes(data))
        with self.at(self.new, self.cfg_new):
            r = backup.restore(bad)
        self.assertFalse(r["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.new, "Inbox", "a.md")))

    def test_setup_api_restore(self):
        with self.at(self.new, self.cfg_new), mock.patch.object(setup_api.paths, "CONFIG", self.cfg_new):
            self.assertEqual(setup_api.restore({})[0], 400)
            self.assertEqual(setup_api.restore({"path": "/nope/x.tar.gz"})[0], 400)
            code, res = setup_api.restore({"path": self.file})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["settings_added"], ["llm_order", "me"])
        self.assertGreaterEqual(res["added"], 1)


if __name__ == "__main__":
    unittest.main()
