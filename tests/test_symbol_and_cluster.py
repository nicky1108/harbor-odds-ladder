from dataclasses import replace
from decimal import Decimal as D
import unittest
from unittest.mock import Mock

from bot.config import LATEST, utc
from bot.polymarket import Feed, contract_symbol, parse_book, sides
from bot.state import State
from bot.strategy import Ledger, plan
from bot.universe import Instrument, candidate, select
from tests.helpers import NOW, book_row, pick


class Universe(unittest.TestCase):
    def test_symbols(self):
        self.assertEqual(contract_symbol("Rain--or // shine?", "YES", "1"), "RAIN_OR_SHINE_YES.POLYMARKET")
        self.assertEqual(contract_symbol("sports-" * 14, "NO", "98765"),
                         "SPORTS_SPORTS_SPORTS_SPORTS_SPORTS_SPORTS_A972FBED_NO.POLYMARKET")
        for side in ("YES", "NO"):
            self.assertEqual(len(contract_symbol("m" * 100, side, "11")), 64)
            self.assertNotEqual(contract_symbol("m" * 101, side, "11"),
                                contract_symbol("m" * 101, side, "12"))

    def test_pagination_and_intersection(self):
        row = dict(slug="snow", clobTokenIds='["41","42"]', endDate=utc(NOW + 80000),
                   events=[dict(id=123)], volume24hr="30000")
        self.assertEqual([x.token for x in sides(dict(row, version="v2", positionIds=["4","5"]))],
                         ["4","5"])
        gamma = Mock()
        gamma.read.side_effect = [[{}] * 100, [row]]
        clob = Mock()
        clob.read.return_value = [book_row(pick())]
        feed = Feed(gamma, clob, lambda: NOW)
        result = feed.markets({pick().symbol}, NOW)
        self.assertEqual([x.token for x in result.values()], ["42"])
        self.assertEqual(result[pick().symbol].event, "123")
        self.assertEqual(feed.books(["42", "42"])["42"].bid, D(".988"))
        clob.read.assert_called_once_with("/books", [{"token_id": "42"}])

    def test_order_book_depth_and_age(self):
        row = book_row(pick())
        row["bids"] += [{"price": str(p), "size":"100"} for p in (".5", ".982", ".983", ".984")]
        row["asks"] += [{"price": ".989", "size": "2"}]
        b = parse_book(row, NOW)
        self.assertEqual(b.bid_depth, D("1184.7"))
        self.assertEqual(b.ask_qty, 2)
        self.assertIsNone(parse_book(row, NOW + 91))
        self.assertIsNone(parse_book(dict(row, asks=[]), NOW))
        self.assertIsNone(parse_book(dict(row, asks=row["bids"]), NOW))

    def test_listing_defaults_closed(self):
        row = dict(asset_class="prediction", symbol=pick().symbol, tradable=True, close_only=False,
                   resolution_status="open", min_qty="5", price_increment=".001", qty_increment="1")
        self.assertEqual(Instrument.parse(row).tick, D(".001"))
        for change in [dict(tradable=False), dict(close_only=True), dict(asset_class="crypto"),
                       dict(resolution_status="proposed"), dict(resolution_status="disputed"),
                       dict(symbol="BTC-USD"), dict(price_increment=0)]:
            self.assertIsNone(Instrument.parse({**row, **change}))

    def test_expiry_liquidity_and_tiers(self):
        self.assertEqual(pick(end=NOW + 7200).tier, 1)
        self.assertEqual(pick(ask=".930", bid=".925").tier, 2)
        self.assertEqual(pick(ask=".890", bid=".880").tier, 3)
        for bad in [pick(ask=".996"), pick(ask=".98", bid=".970"),
                    pick(end=NOW + 7199), pick(end=LATEST+1), pick(volume=14999),
                    pick(ask=".891", bid=".889", end=NOW + 172801)]:
            self.assertIsNone(bad)
        c = pick()
        for b in [replace(c.book, ask_depth=199), replace(c.book, bid_depth=499)]:
            self.assertIsNone(candidate(c.market, c.instrument, b, NOW))

    def test_low_volume_reserve_only_tier_one(self):
        rows = [pick(), pick("other", ".960", ".958", token="84")]
        result = select({c.symbol: replace(c.market, volume=D(5000)) for c in rows},
                        {c.symbol: c.instrument for c in rows},
                        {c.market.token: c.book for c in rows}, NOW)
        self.assertEqual([c.symbol for c in result], [rows[0].symbol])

    def test_conflicting_tokens_excluded(self):
        row = dict(slug="rain", clobTokenIds=["41","42"], endDate=utc(NOW+9000),
                   volume24hr="20000")
        gamma = Mock()
        gamma.read.return_value = [row, dict(row, slug="snow")]
        self.assertEqual(Feed(gamma=gamma).markets(None, NOW), {})

    def test_topics(self):
        for slug, expected in [("bitcoin-dip", "BTC_DOWN"), ("btc-over-10", "BTC_UP"),
                               ("ai-model","AI_MODEL_2026"), ("iran", "IRAN_ISRAEL"),
                               ("israel","IRAN_ISRAEL"), ("ukraine","RUSSIA_UKRAINE"),
                               ("fed-rate","FED_RATE"), ("venezuela","VENEZUELA")]:
            self.assertIn(expected, pick(slug, side="YES").groups)
        c = pick("nba-lal-uta-2026-12-30-spread", event="42", group="7")
        self.assertIn("game:nba lal uta 2026 12 30", c.groups)
        self.assertIn("risk:7", c.groups)
        self.assertIn("event:42", c.groups)

    def test_bitcoin_direction_includes_contract_side(self):
        long = [pick("bitcoin-above-46k", side="YES"), pick("will-bitcoin-dip-to-44k", side="NO")]
        short = [pick("btc-reach-48k", side="NO"), pick("btc-below-45k", side="YES")]
        for c in long + short:
            self.assertEqual({"BTC_UP", "BTC_DOWN"}.intersection(c.groups),
                             {"BTC_UP" if c in long else "BTC_DOWN"})
        for side in ("YES", "NO"):
            self.assertTrue({"BTC_UP", "BTC_DOWN"}.issubset(pick("btc-up-or-down", side=side).groups))
        ledger = Ledger(D(100000), D(100000))
        orders = list(plan(long + short, ledger, State("a"), NOW, "normal", 0))
        self.assertEqual(len(orders), 4)
        for group in ("BTC_UP", "BTC_DOWN"):
            self.assertLessEqual(ledger.groups[group], 6000)
            self.assertGreater(ledger.groups[group], 5900)

    def test_overlapping_caps_and_dedup(self):
        ledger = Ledger(D(100000), D(100000))
        rows = [pick("cuba-"+str(i), ".950", ".946", group="g") for i in range(6)]
        rows += [pick("cuba-new", event="cuba-0"), pick("else", group="g")]
        list(plan(rows, ledger, State("a"), NOW, "normal", 0))
        self.assertLessEqual(ledger.groups["risk:g"], 6000)
        self.assertLessEqual(ledger.risky["CUBA"], 3500)
        self.assertGreater(ledger.groups["risk:g"], 5900)
        ledger = Ledger(D(100000), D(100000))
        rows = [pick(), pick(side="YES"), pick("rain",event="snow")]
        self.assertEqual(len(list(plan(rows, ledger, State("a"), NOW, "normal", 0))), 1)
