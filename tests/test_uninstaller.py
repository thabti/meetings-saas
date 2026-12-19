"""`meetings uninstall` (uninstaller.py): what it may remove, and a full run with typed answers in temp folders.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import builtins
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import backup  # noqa: E402
from meetings.system import uninstaller  # noqa: E402


def touch(p, text="x"):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="meetings-uninstall-test-")
        j = lambda *a: os.path.join(self.tmp, *a)  # noqa: E731
        self.home, self.app, self.notes, self.bk = j("home"), j("home", "app"), j("home", "Documents", "Meetings"), j("home", "Backups")
        self.logs, self.cache = j("home", "logs"), j("home", "cache")
        touch(os.path.join(self.app, "config.json"), "{}")
        touch(os.path.join(self.notes, "Inbox", "a.md"), "---\ntitle: A\ndate: 2026-12-01\n---\nhi\n")
        touch(os.path.join(self.logs, "dashboard.log"))
        touch(os.path.join(self.cache, "x"))
        touch(os.path.join(self.bk, "meeting-notes-20261201-100000.tar.gz"))
        touch(os.path.join(self.bk, "my-own-file.txt"))
        touch(os.path.join(self.home, ".local", "bin", "meetings"), f"exec python {self.app}/app/meetings")
        self.p = [mock.patch.multiple(uninstaller.paths, HOME=self.home, APP_HOME=self.app, NOTES=self.notes, LOGS=self.logs,
                                      CACHE=self.cache, PLATFORM="linux"),
                  mock.patch.object(backup, "DEST", self.bk), mock.patch.object(backup, "ROOT", self.notes),
                  mock.patch.object(backup, "LOG", os.path.join(self.notes, "Digests", "state", "backups.jsonl")),
                  mock.patch.object(backup, "CONFIG", os.path.join(self.app, "config.json"))]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def run_with(self, answers, argv=()):
        it = iter(answers)
        out = io.StringIO()
        with mock.patch.object(builtins, "input", lambda q="": next(it, "")), \
                mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)):
            uninstaller.run(list(argv), out=lambda s="": out.write(s + "\n"))
        return out.getvalue()


class SafetyTests(Sandbox):
    def test_never_home_documents_or_roots(self):
        for p in (self.home, os.path.join(self.home, "Documents"), os.path.dirname(self.home), "/"):
            self.assertTrue(uninstaller.forbidden(p), p)
        self.assertFalse(uninstaller.forbidden(self.notes))

    def test_notes_folder_must_look_like_one(self):
        odd = os.path.join(self.home, "Pictures")
        os.makedirs(odd)
        self.assertFalse(uninstaller.safe_to_remove("notes", odd)[0])
        self.assertTrue(uninstaller.safe_to_remove("notes", self.notes)[0])

    def test_never_another_installs_command(self):
        other = os.path.join(self.home, ".local", "bin", "meetings")
        self.assertTrue(uninstaller.safe_to_remove("command", other)[0])
        touch(other, "exec python /somewhere/else/app/meetings")
        self.assertFalse(uninstaller.safe_to_remove("command", other)[0])

    def test_only_backup_files_from_the_backup_folder(self):
        inv = uninstaller.inventory()
        self.assertEqual([os.path.basename(p) for p in inv["backups"]["paths"]], ["meeting-notes-20261201-100000.tar.gz"])
        self.assertFalse(uninstaller.safe_to_remove("backups", os.path.join(self.bk, "my-own-file.txt"))[0])


class RunTests(Sandbox):
    def test_enter_everywhere_keeps_everything_but_offers_a_backup(self):
        out = self.run_with([""] * 10)   # every question answered with Enter (the backup question defaults to yes)
        for p in (self.app, self.notes, self.logs, self.cache):
            self.assertTrue(os.path.exists(p), p)
        self.assertIn("Saved and verified", out)
        self.assertEqual(len(uninstaller.backup_files(self.bk)), 2)   # the old one and a fresh one
        self.assertIn("Nothing removed", out)

    def test_removing_notes_needs_the_phrase_and_a_backup_first(self):
        # app? logs? command? -> no; notes -> phrase; backups -> keep; go ahead -> y
        out = self.run_with(["n", "n", "n", "delete my notes", "", "y"])
        self.assertFalse(os.path.exists(self.notes))
        self.assertTrue(os.path.exists(self.app))
        fresh = uninstaller.backup_files(self.bk)
        self.assertEqual(len(fresh), 2)
        self.assertTrue(backup.verify(fresh[-1])["ok"])
        self.assertIn("removed " + self.notes, out)
        self.assertTrue(os.path.exists(os.path.join(self.bk, "my-own-file.txt")))

    def test_removing_backups_too_puts_the_last_backup_elsewhere(self):
        os.makedirs(os.path.join(self.home, "Desktop"))
        self.run_with(["y", "y", "y", "delete my notes", "delete backups", "y"])
        self.assertFalse(os.path.exists(self.notes))
        self.assertEqual(uninstaller.backup_files(self.bk), [])
        self.assertTrue(os.path.exists(os.path.join(self.bk, "my-own-file.txt")))   # not ours: kept
        final = [d for d in os.listdir(os.path.join(self.home, "Desktop")) if d.startswith("Meetings final backup")]
        self.assertEqual(len(final), 1)
        self.assertEqual(len(uninstaller.backup_files(os.path.join(self.home, "Desktop", final[0]))), 1)
        self.assertFalse(os.path.exists(self.app))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "bin", "meetings")))

    def test_without_a_terminal_nothing_is_removed(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: False)):
            uninstaller.run([], out=lambda s="": out.write(s + "\n"))
        self.assertTrue(os.path.exists(self.notes) and os.path.exists(self.app))
        self.assertIn("Nothing was deleted", out.getvalue())

    def test_dry_run_changes_nothing(self):
        self.run_with(["y", "y", "y", "delete my notes", "delete backups", "y"], argv=["--dry-run"])
        for p in (self.app, self.notes, self.logs, os.path.join(self.bk, "meeting-notes-20261201-100000.tar.gz")):
            self.assertTrue(os.path.exists(p), p)


if __name__ == "__main__":
    unittest.main()
