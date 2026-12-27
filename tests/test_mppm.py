import unittest

from bot.mppm import rank_key, required_return, score


class Scoring(unittest.TestCase):
    def setUp(self):
        self.rows = [{"return": "0", "rf": .00011726 * minutes / 1440}
                     for minutes in [13] + [1440] * 6 + [1427]]

    def test_partial_days(self):
        self.assertAlmostEqual(score(self.rows), -.03745014131574054, places=10)
        self.rows[6]["return"] = ".001"
        self.assertAlmostEqual(score(self.rows), .0080, delta=.00006)

    def test_no_excess_and_flat(self):
        self.assertIsNone(score([]))
        self.assertEqual(score([{"return": ".03", "rf": ".03"}]), 0)

    def test_floor(self):
        for row in ({"return": -1}, {"return": 0, "close_equity": 0}, {"return": -.99}):
            self.assertEqual(score([dict(row, rf="0")]), -100)
        self.assertEqual(score(self.rows, liquidations=1), -100)

    def test_inverse(self):
        r = required_return(self.rows[:-1], 1, self.rows[-1]["rf"])
        self.rows[-1]["return"] = r
        self.assertAlmostEqual(score(self.rows), 1, places=10)
        self.assertIsNone(required_return(self.rows, 100, .001))

    def test_exact_ties(self):
        self.assertLess(rank_key(1, .05, 99), rank_key(1, .1, 88))
        self.assertLess(rank_key(1, .1, 88), rank_key(1, .1, 99))
        self.assertLess(rank_key(1.000001, .1, 88), rank_key(1, 0, 1))
