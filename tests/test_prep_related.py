"""prep.related: earlier meetings for an upcoming event. Words that many meeting titles share ("app", "web") must not
link unrelated meetings on their own (an E-Health meeting was picked for a checkout meeting that way)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from meetings.ai import prep  # noqa: E402


def note(i, title, date="2026-12-01", people=()):
    return {"id": i, "date": date, "meta": {"title": title, "participants": list(people)}}


class RelatedTests(unittest.TestCase):
    def setUp(self):
        fill = {f"f{n}": note(f"f{n}", t) for n, t in enumerate(
            ["Mobile App standup", "Web release", "App store review", "Super App planning", "Web analytics",
             "App crash triage", "Web SEO", "App design", "Web perf", "App KPIs"])}
        self.notes = {**fill,
                      "health": note("health", "Health care & Super App/Web"),
                      "kick": note("kick", "Checkout Web App Kick-off", "2026-12-14"),
                      "cart": note("cart", "#410783 Checkout & Cart Performance Enhancements", "2026-12-10")}
        self.event = {"title": "Automation on App and Web/Checkout", "date": "2026-12-15", "people": ["Me", "Team"]}

    def test_common_words_alone_do_not_relate(self):
        ids = [m["id"] for m in prep.related(self.event, self.notes)]
        self.assertNotIn("health", ids)
        self.assertEqual(ids[:2], ["kick", "cart"])

    def test_common_words(self):
        common = prep.common_words([m["meta"]["title"] for m in self.notes.values()])
        self.assertTrue({"app", "web"} <= common)
        self.assertNotIn("checkout", common)

    def test_same_title_still_relates(self):
        self.notes["same"] = note("same", "Automation on App and Web/Checkout", "2026-12-08")
        self.assertEqual(prep.related(self.event, self.notes)[0]["id"], "same")


if __name__ == "__main__":
    unittest.main()
