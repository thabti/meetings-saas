"""Child processes always start in a folder that exists (Windows: WinError 267 otherwise). No network, no AI.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import compat, jobs, paths  # noqa: E402


class WorkDirTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="meetings-workdir-")

    def test_default_and_existing(self):
        self.assertEqual(jobs.work_dir(), compat.TMP)
        self.assertEqual(jobs.work_dir(self.tmp), self.tmp)

    def test_our_missing_work_folder_is_created(self):
        with mock.patch.object(paths, "CACHE", self.tmp):
            got = jobs.work_dir(os.path.join(self.tmp, "llm-work"))
        self.assertTrue(os.path.isdir(got))
        self.assertTrue(got.endswith("llm-work"))

    def test_a_folder_that_is_not_ours_is_never_created(self):
        missing = os.path.join(self.tmp, "elsewhere", "x")
        with mock.patch.object(paths, "CACHE", os.path.join(self.tmp, "cache")), \
             mock.patch.object(paths, "APP_HOME", os.path.join(self.tmp, "home")):
            self.assertEqual(jobs.work_dir(missing), compat.TMP)
        self.assertFalse(os.path.exists(missing))
        self.assertTrue(os.path.isdir(jobs.work_dir("/no/such/posix/tmp")))

    def test_run_cli_starts_in_a_missing_folder(self):
        r = jobs.run_cli([sys.executable, "-c", "print('ok')"], cwd=os.path.join(self.tmp, "gone", "away"))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "ok")

    def test_no_hard_coded_posix_temp_folder(self):
        pkg = os.path.join(HERE, "src", "meetings")
        for root, _, files in os.walk(pkg):
            for f in files:
                if f.endswith(".py"):
                    with open(os.path.join(root, f), encoding="utf-8") as fh:
                        self.assertIsNone(re.search(r"""["']/tmp\b""", fh.read()), f"{f} uses /tmp")


if __name__ == "__main__":
    unittest.main()
