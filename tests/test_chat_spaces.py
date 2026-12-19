"""Google Chat spaces linked to projects: the links log and the "needs you" / "waiting on" rules (no network)."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.google import chat_spaces as c  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=3))
NOW = dt.datetime(2026, 12, 12, 20, 0, tzinfo=TZ)
ME, AL, BO = "users/1", "users/2", "users/3"


def m(i, uid, day, hour, text="", thread=None, flat=True, mentions=(), quote_from=""):
    ts = dt.datetime(2026, 12, day, hour, 0, tzinfo=TZ).isoformat(timespec="minutes")
    return {"id": f"s/m/{i}", "thread": thread or f"t{i}", "flat": flat, "uid": uid, "from": uid, "ts": ts, "text": text,
            "files": [], "quote_from": quote_from, "quote": "", "mentions": list(mentions)}


class Links(unittest.TestCase):
    def test_link_unlink_last_wins(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(c, "LOG", os.path.join(d, "s", "chat_spaces.jsonl")):
            c.link("GKE", "spaces/AAQAaTHG6Ww", "Group SRE")
            c.link("GKE", "spaces/AAQAbbbbbbb", "Other")
            c.link("GKE", "spaces/AAQAbbbbbbb", "Other", on=False)
            self.assertEqual(c.links(), {"GKE": [{"space": "spaces/AAQAaTHG6Ww", "name": "Group SRE"}]})
            with self.assertRaises(ValueError):
                c.link("GKE", "https://evil/x")


class Flags(unittest.TestCase):
    def test_rules(self):
        msgs = [
            m(1, ME, 8, 10, "@Al can you share the DR plan?", mentions=[AL]),           # Al never answers -> waiting
            m(2, AL, 10, 9, "@Me please approve the budget", mentions=[ME]),            # ask, unanswered (my 12:00 is to Bo)
            m(3, ME, 10, 12, "@Bo how is k8s going?", mentions=[BO]),
            m(4, BO, 10, 13, "@Me going well, dev in 2 days", mentions=[ME]),           # answers my question
            m(5, AL, 11, 9, "@Me thoughts?", mentions=[ME]),
            m(6, ME, 11, 10, "looks good"),                                              # flat reply within a day
            m(7, BO, 1, 9, "@Me old ping", mentions=[ME]),                               # older than 14 days? no: 11 days
            m(8, AL, 12, 8, "re your note", quote_from="Me Person"),                    # quoted me -> ask
            m(9, ME, 12, 12, "@Bo are we ready?", mentions=[BO]),                       # less than a day old -> not waiting
        ]
        needs, waiting = c.flags(msgs, ME, "Me Person", NOW)
        kinds = {x["id"]: x["kind"] for x in needs}
        self.assertEqual(kinds.get("s/m/2"), "ask")
        self.assertEqual(kinds.get("s/m/4"), "answer")
        self.assertNotIn("s/m/5", kinds)        # you answered (flat, within a day)
        self.assertEqual(kinds.get("s/m/8"), "ask")
        self.assertIn("s/m/7", kinds)
        self.assertEqual([(x["id"], x["on"]) for x in waiting], [("s/m/1", [AL])])
        old = [m(1, BO, 1, 9, "@Me ping", mentions=[ME])]
        self.assertEqual(c.flags(old, ME, "Me", NOW + dt.timedelta(days=10))[0], [])   # older than 14 days: history

    def test_clean_resolves_mentions(self):
        raw = [{"messageId": "spaces/x/messages/a", "threadId": "spaces/x/threads/a", "createTime": "2026-12-10T09:00:00Z",
                "plaintextBody": 'Hi <chat-user data-user="users/1"></chat-user> yes\\!', "sender": {"userId": "users/2", "displayName": "Al"}}]
        out = c.clean(raw, {"users/1": {"name": "Me Person", "email": ""}}, "users/1")
        self.assertEqual(out[0]["text"], "Hi @Me Person yes!")
        self.assertEqual(out[0]["mentions"], ["users/1"])
        self.assertEqual(c.thread_url("spaces/x", "spaces/x/threads/a"), "https://chat.google.com/room/x/a")


if __name__ == "__main__":
    unittest.main()
