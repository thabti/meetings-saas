"""Web research links: safe http(s) URLs only (jobs.safe_url), no repeats (URL or title), low relevance dropped, high first, capped."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.ai import research  # noqa: E402


class CleanLinks(unittest.TestCase):
    def test_filter_order_and_cap(self):
        raw = [
            {"title": "Payload installation", "url": "https://payloadcms.com/docs/install", "relevance": "low"},
            {"title": "Stripe webhooks", "url": "https://docs.stripe.com/webhooks", "relevance": "medium"},
            {"title": "Stripe Webhooks!", "url": "https://docs.stripe.com/webhooks?x=1", "relevance": "high"},   # same title
            {"title": "Cron jobs", "url": "https://docs.example.dev/cron", "relevance": "high"},
            {"title": "Script link", "url": "javascript:alert(1)", "relevance": "high"},
            {"title": "Same URL", "url": "https://docs.example.dev/cron", "relevance": "high"},
            {"title": "No level", "url": "https://example.com/y"},
        ]
        out = research.clean_links(raw)
        self.assertEqual([l["title"] for l in out], ["Cron jobs", "Stripe webhooks", "No level"])
        self.assertEqual(out[-1]["relevance"], "medium")
        many = [{"title": f"t{i}", "url": f"https://e.com/{i}", "relevance": "medium"} for i in range(20)]
        self.assertEqual(len(research.clean_links(many)), research.MAX_LINKS)


if __name__ == "__main__":
    unittest.main()
