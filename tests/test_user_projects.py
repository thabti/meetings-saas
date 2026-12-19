"""Use isolated state logs and a mock brief writer. No live dashboard or jobs."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.store import user_projects as up  # noqa: E402


class UserProjects(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.multiple(up, STATE=tmp.name, LOG=os.path.join(tmp.name, "user_projects-test.jsonl"))
        state.start()
        self.addCleanup(state.stop)
        brief = patch.object(up.briefs, "set")
        self.brief = brief.start()
        self.addCleanup(brief.stop)
        self.body = dict(name="Sample", description="Initial", keywords=["alpha"], category="Product")

    def test_replay(self):
        up.write("create", self.body)
        self.brief.assert_called_once_with("Sample", "Initial")
        created = up.load()["sample"]["created"]
        up.write("edit", dict(name="sample", description="Updated"))
        up.write("edit", dict(name="Sample", keywords=["beta"]))
        self.brief.assert_called_with("Sample", "Updated")
        self.assertEqual(self.brief.call_count, 2)
        self.assertEqual(up.load()["sample"], dict(self.body, description="Updated", keywords=["beta"],
                                                   created=created, archived=False))
        up.write("archive", dict(name="Sample"))
        self.assertTrue(up.load()["sample"]["archived"])
        self.assertEqual(up.merge([dict(name="Sample")], up.load()), [])
        with self.assertRaises(ValueError):
            up.write("archive", dict(name="AI only"))

    def test_validation(self):
        for invalid in [dict(name="x"), dict(name="x"*81), dict(description="x"*4001),
                        dict(keywords=["x"]*13), dict(keywords=["x"*41]), dict(keywords="bad")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                up.write("create", {**self.body, **invalid})
        with self.assertRaises(ValueError):
            up.write("create", self.body, [dict(name="SAMPLE")])
        self.brief.assert_not_called()
        up.write("create", self.body)
        with self.assertRaises(ValueError):
            up.write("create", dict(name="sample"))

    def test_merge(self):
        up.write("create", self.body)
        user = up.load()
        stub, = up.merge([], user)
        self.assertTrue(stub["user_created"])
        self.assertEqual(stub["aliases"], ["alpha"])
        self.assertEqual(stub["meetings"], [])
        self.assertEqual(stub["summary"], "Initial")
        for name in ("SAMPLE", "Different"):
            ai = dict(name=name, aliases=["Sample", "Beta", "ALPHA"], meetings=["one"])
            merged, = up.merge([ai], user)
            self.assertTrue(merged["user_created"])
            self.assertEqual(merged["meetings"], ["one"])
            self.assertEqual(merged["aliases"], ai["aliases"])
            self.assertNotIn("user_created", ai)
        merged, = up.merge([dict(name="Sample", aliases=["Beta"])], user)
        self.assertEqual(merged["aliases"], ["Beta", "alpha"])
