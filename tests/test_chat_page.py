"""Questions asked on the Actions page keep their own history; they still show on the Ask page (no meeting/project)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.ask import chat  # noqa: E402


class ChatPage(unittest.TestCase):
    def test_history_by_page(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(chat, "CHAT_DIR", d):
            with open(os.path.join(d, "chat.jsonl"), "w", encoding="utf-8") as f:
                for i, (page, mid) in enumerate([("actions", ""), ("", ""), ("", "m1")]):
                    f.write(json.dumps({"id": str(i), "ts": f"2026-12-1{i}", "q": "q", "page": page, "meeting_id": mid}) + "\n")
            self.assertEqual([r["id"] for r in chat.history(page="actions")], ["0"])
            self.assertEqual([r["id"] for r in chat.history(meeting_id="m1")], ["2"])
            self.assertEqual(len(chat.history()), 3)


if __name__ == "__main__":
    unittest.main()
