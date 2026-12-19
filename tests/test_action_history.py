import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.web import server


class ActionHistory(unittest.TestCase):
    def test_latest_live_completion(self):
        early, late = "2026-12-06T09:00:00+04:00", "2026-12-13T10:00:00+04:00"
        ticks, times = server.replay_actions([
            (late, 1, 1, "custom::1", True, False),
            (early, 0, 1, "custom::1", True, False),
            (late, 0, 2, "custom::1", False, False),
            (early, 0, 3, "m::2", True, False),
            (early, 0, 4, "m::2", False, False),
            ("", 0, 5, "m::3", True, False),
            (late, 0, 6, "m::4", True, True),
        ])
        self.assertEqual(ticks, {"custom::1": True, "m::2": False, "m::3": True, "m::4": True})
        self.assertEqual(times, {"custom::1": late})
