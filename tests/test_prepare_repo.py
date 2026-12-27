import unittest

from bot.config import ROOT
from prepare_repo import set_badges, public_address


class Repository(unittest.TestCase):
    def test_badges_idempotent(self):
        source = (ROOT/"README.md").read_text()
        rendered = set_badges(source, "example/weekly")
        self.assertEqual(set_badges(rendered, "example/weekly"), rendered)
        self.assertEqual(rendered.count("https://make.fun/badge/"), 3)
        self.assertIn("example/weekly/rank.svg", rendered)
        self.assertIn("example/weekly/reward.svg", rendered)
        with self.assertRaises(ValueError):
            set_badges(source, "example/..")

    def test_public_address_format(self):
        self.assertEqual(public_address("1"*32),"1"*32)
        for invalid in ("0"*32, "A"*88, ""):
            with self.assertRaises(ValueError):
                public_address(invalid)
