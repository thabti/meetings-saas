"""Category replay and model result validation with isolated state and no AI calls."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.store import categories  # noqa: E402


class CategoryLog(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.log = os.path.join(tmp, "categories-test.jsonl")
        self.enterContext(patch.multiple(categories, STATE=tmp, LOG=self.log))
        self.enterContext(patch.dict(categories.config.CFG, project_groups=["Commerce", "commerce", "product"]))

    def test_order_and_source(self):
        categories.write("add", "  Logistics  ")
        categories.write("add", "Payments")
        categories.write("rename", "comMerce", "Store")
        catalog = categories.load()
        self.assertEqual(catalog.names()[:5], ["Store", "product", "Logistics", "Payments", "Platform & Architecture"])
        self.assertEqual(catalog.config_names(), ["Store", "product"])
        self.assertEqual(catalog.display("PRODUCT"), "product")

    def test_replay_across_instances(self):
        prefix = os.path.join(os.path.dirname(self.log), "categories.jsonl")
        with open(prefix, "a", encoding="utf-8") as f:
            f.write(json.dumps({"op": "add", "name": "Web", "by": "test", "ts": "2020-01-01T00:00:00+00:00"}) + "\n")
            f.write("{invalid\n")
        categories.write("rename", "Web", "Web Apps")
        categories.write("rename", "Web Apps", "Digital")
        self.assertEqual(categories.rename_map(), {"web": "Digital", "web apps": "Digital"})
        self.assertEqual(categories.load().display("WEB"), "Digital")
        categories.write("remove", "Digital")
        categories.write("remove", "Operations")
        catalog = categories.load()
        self.assertNotIn("Digital", catalog.names())
        self.assertNotIn("Operations", catalog.names())
        self.assertEqual(catalog.display("Web"), "Other")
        self.assertEqual(catalog.display("Operations"), "Other")
        self.assertEqual(catalog.display("Legacy Free Text"), "Legacy Free Text")
        self.assertEqual(categories.rename_map(), {})
        with open(self.log, encoding="utf-8") as f:
            self.assertEqual([json.loads(line)["op"] for line in f], ["rename", "rename", "remove", "remove"])

    def test_validation_and_case_only_rename(self):
        for args in [("add", None), ("add", "x"), ("add", "x" * 41), ("add", "bad\nname"),
                     ("add", "PRODUCT"), ("rename", "Commerce", "Product"),
                     ("rename", "Missing", "Target"), ("remove", "Missing"), ("bad", "Commerce")]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                categories.write(*args)
        self.assertFalse(os.path.exists(self.log))
        categories.write("rename", "Commerce", "COMMERCE")
        self.assertEqual(categories.rename_map(), {"commerce": "COMMERCE"})
        categories.write("remove", "COMMERCE")
        categories.write("add", "Commerce")
        self.assertEqual(categories.all()[:3], ["product", "Commerce", "Platform & Architecture"])


class SuggestionResult(unittest.TestCase):
    def test_proposed_and_known_categories(self):
        clean = categories.suggestion_result
        names = ["Product", "Other"]
        answer = {"category": " Finance ", "is_new": True, "closest_existing": "product", "reason": "Budget work"}
        self.assertEqual(clean(answer, names), dict(category="Finance", is_new=True, closest_existing="Product",
                                                   reason="Budget work"))
        self.assertEqual(clean({**answer, "category": " PRODUCT "}, names)["category"], "Product")
        self.assertFalse(clean({**answer, "category": "Product"}, names)["is_new"])
        self.assertFalse(clean({**answer, "is_new": False}, names)["is_new"])

    def test_invalid_output_uses_closest_or_other(self):
        clean = categories.suggestion_result
        names = ["Integration"]
        for raw in [{"category": "x", "is_new": True, "reason": "x"},
                    {"category": "Finance", "is_new": "true", "reason": "x"},
                    {"category": "Finance", "is_new": True, "reason": []}]:
            with self.subTest(raw=raw):
                result = clean({**raw, "closest_existing": "integration"}, names)
                self.assertFalse(result["is_new"])
                self.assertEqual(result["category"], "Integration")
        self.assertEqual(clean(["unexpected"], names)["category"], "Other")
        self.assertEqual(clean({"category": "<unknown>", "is_new": False}, names)["category"], "Other")
