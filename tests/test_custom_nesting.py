"""Sub-actions of your own actions: parent ids are validated, and a removed parent or a loop makes them top-level again."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.web import server  # noqa: E402


class CustomNesting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(server, "CUSTOM_LOG", os.path.join(self.tmp.name, "state", "custom_actions.jsonl"))
        p.start(); self.addCleanup(p.stop)

    def by_id(self):
        return {a["id"]: a for a in server.custom_actions()}

    def test_parent_add_edit_and_orphans(self):
        a, = server.custom_action_op({"op": "add", "tasks": [{"task": "Hire IT PM", "topic": "Hiring"}]})
        b, c = server.custom_action_op({"op": "add", "tasks": [{"task": "Write JD", "parent": a}, {"task": "Bad", "parent": "x; rm"}]})
        got = self.by_id()
        self.assertEqual(got[b]["parent"], a)
        self.assertEqual(got[c]["parent"], "")                      # not an id: top level
        server.custom_action_op({"op": "edit", "id": a, "parent": a})  # never its own parent
        self.assertEqual(self.by_id()[a]["parent"], "")
        server.custom_action_op({"op": "edit", "id": a, "parent": b})  # a -> b -> a: a loop
        got = self.by_id()
        self.assertFalse(got[a]["parent"] and got[b]["parent"])        # the loop is broken
        server.custom_action_op({"op": "edit", "id": a, "parent": ""})
        server.custom_action_op({"op": "hide", "id": a})
        self.assertEqual(self.by_id()[b]["parent"], "")               # parent removed: top level


if __name__ == "__main__":
    unittest.main()
