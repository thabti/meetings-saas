"""Pinned project colours (overrides.py "color"): unique among pinned projects, validated, append-only.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.store import overrides  # noqa: E402


class ProjectColorTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.p = [mock.patch.object(overrides, "STATE", d), mock.patch.object(overrides, "LOG", os.path.join(d, "projects.jsonl"))]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_free_color_skips_used(self):
        overrides.set("A", "pinned", "yes")
        overrides.set("A", "color", overrides.free_color(except_project="A"))
        overrides.set("B", "pinned", "yes")
        self.assertEqual(overrides.load()["a"]["color"]["value"], overrides.PALETTE[0])
        self.assertEqual(overrides.free_color(except_project="B"), overrides.PALETTE[1])

    def test_duplicate_and_bad_values_refused(self):
        overrides.set("A", "pinned", "yes")
        overrides.set("A", "color", "#c4645a")
        overrides.set("B", "pinned", "yes")
        with self.assertRaises(ValueError):
            overrides.set("B", "color", "#C4645A")   # case-insensitive clash
        with self.assertRaises(ValueError):
            overrides.set("B", "color", "red")
        overrides.set("A", "color", "#c4645a")       # re-saving your own colour is fine
        overrides.set("B", "color", "#123ABC")
        self.assertEqual(overrides.load()["b"]["color"]["value"], "#123abc")

    def test_unpinned_colour_is_free_again(self):
        overrides.set("A", "pinned", "yes")
        overrides.set("A", "color", "#c4645a")
        overrides.set("A", "pinned", "")
        overrides.set("B", "pinned", "yes")
        overrides.set("B", "color", "#c4645a")
        self.assertEqual(overrides.load()["b"]["color"]["value"], "#c4645a")

    def test_apply_puts_colour_on_the_project(self):
        overrides.set("Payments", "color", "#c4645a")
        ps = overrides.apply([{"name": "Payments"}])
        self.assertEqual(ps[0]["color"], "#c4645a")

    def test_pin_limit_from_settings(self):
        for n in "ABC":
            overrides.set(n, "pinned", "yes")
        with self.assertRaises(ValueError):
            overrides.set("D", "pinned", "yes")                # default limit 3
        overrides.set("D", "pinned", "yes", max_pins=5)        # Settings → Pinned projects: 5
        with self.assertRaises(ValueError):
            overrides.set("E", "pinned", "yes", max_pins=4)


if __name__ == "__main__":
    unittest.main()
