"""updates: the page's "a new version is out" card. No network: the GitHub call is replaced."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from meetings.system import updates  # noqa: E402

REL = {"tag": "v9.0.1", "version": "9.0.1", "url": "https://github.com/x/y/releases/tag/v9.0.1", "notes": "", "published": ""}


class UpdateTests(unittest.TestCase):
    def setUp(self):
        updates._cache.update(at=0.0, ok=False, release=None, error="")

    def test_versions(self):
        self.assertEqual(updates.parse("v1.2.10"), (1, 2, 10))
        self.assertEqual(updates.parse("main"), ())
        self.assertTrue(updates.newer("1.2.10", "1.2.9"))      # numbers, not text
        self.assertFalse(updates.newer("1.2.7", "1.2.7"))
        self.assertFalse(updates.newer("1.3.0", "dev"))         # a checkout is never offered an update

    def test_check_is_cached(self):
        calls = []

        def fetch(repo):
            calls.append(repo)
            return REL
        with mock.patch.object(updates, "source", return_value={"repo": "x/y"}):
            self.assertEqual(updates.check(fetch=fetch)[0], REL)
            self.assertEqual(updates.check(fetch=fetch)[0], REL)
        self.assertEqual(calls, ["x/y"])

    def test_failure_keeps_the_last_release(self):
        updates.check(fetch=lambda repo: REL)

        def boom(repo):
            raise OSError("offline")
        rel, err = updates.check(force=True, fetch=boom)
        self.assertEqual(rel, REL)
        self.assertIn("offline", err)

    def test_status(self):
        with mock.patch.object(updates, "enabled", return_value=True), \
             mock.patch.object(updates.paths, "app_version", return_value="1.2.7"), \
             mock.patch.object(updates, "check", return_value=(REL, "")):
            s = updates.status()
        self.assertTrue(s["available"])
        self.assertEqual((s["current"], s["latest"]), ("1.2.7", "9.0.1"))

    def test_checkout_is_not_offered_updates(self):
        with mock.patch.object(updates, "source", return_value={"source": "local:/src/meetings"}):
            self.assertFalse(updates.enabled())
            self.assertFalse(updates.start()["ok"])

    def test_bad_repo_is_refused(self):
        with self.assertRaises(ValueError):
            updates.latest_release("x/y/../../evil")

    def test_command_pins_the_tag(self):
        cmd, env, _ = updates.command("v9.0.1")
        self.assertEqual(env["MEETINGS_REF"], "v9.0.1")
        self.assertEqual(cmd[-1], "upgrade")


if __name__ == "__main__":
    unittest.main()
