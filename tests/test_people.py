"""people.py: one canonical name per person across attendees, owners and AI stakeholders."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from meetings.core import people  # noqa: E402


class People(unittest.TestCase):
    def test_spellings_fold_into_one_person(self):
        reg = people.registry([("Priya Nair", 5), ("Priya R Nair", 1), ("Priya R Nair (Ops/EU2)", 1),
                               ("Lena Van Dyk", 4), ("Lena Vandyk", 1), ("marco.rossi@example.com", 1), ("Marco Rossi", 3),
                               ("Marco", 2), ("the team", 9), ("Everyone", 3)])
        self.assertEqual([p["name"] for p in reg], ["Priya Nair", "Marco Rossi", "Lena Van Dyk"])   # most mentioned first
        c = people.resolver(reg)
        self.assertEqual(c("Priya R Nair"), "Priya Nair")
        self.assertEqual(c("lena vandyk"), "Lena Van Dyk")
        self.assertEqual(c("Marco"), "Marco Rossi")
        self.assertEqual(c("Priya"), "Priya Nair")          # unique first name
        self.assertEqual(c("Finance team"), "Finance team")      # unknown: unchanged

    def test_shared_first_name_stays_ambiguous(self):
        c = people.resolver(people.registry([("Sam Lee", 2), ("Sam Park", 2)]))
        self.assertEqual(c("Sam"), "Sam")

    def test_config_aliases_win(self):
        reg = people.registry([("Jonathan Ellis", 2), ("Jonathon", 1)], {"Jonathan Ellis": ["Jonathon"]})
        self.assertEqual(people.resolver(reg)("Jonathon"), "Jonathan Ellis")
        self.assertEqual(len(reg), 1)

    def test_email_style_initial_and_last_name(self):
        self.assertEqual(people.resolver(people.registry([("Dana Whitfield", 2)]))("Dwhitfield"), "Dana Whitfield")
        reg = people.registry([("Dana Whitfield", 2), ("Dwhitfield", 1)])     # also when the AI wrote it that way
        self.assertEqual([p["name"] for p in reg], ["Dana Whitfield"])

    def test_a_full_name_is_never_shortened(self):
        self.assertEqual(people.resolver(people.registry([("dwhitfield@example.com", 3)]))("Dana Whitfield"), "Dana Whitfield")

    def test_split_names(self):
        self.assertEqual(people.split_names("Marco, Alex & Lena and Jo"), ["Marco", "Alex", "Lena", "Jo"])


if __name__ == "__main__":
    unittest.main()
