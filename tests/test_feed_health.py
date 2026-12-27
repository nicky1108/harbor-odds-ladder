"""Exercise CLOB responses through the real feed, risk checks and cycle scheduler."""

from contextlib import redirect_stdout
import io
import unittest
from unittest.mock import Mock

from bot.config import GUARD, ORDER_TTL, REVIEW_SECONDS, RISK_SECONDS, SCAN_SECONDS, utc
from bot.http import ApiError
from bot.polymarket import Feed
from bot.runner import Engine
from tests.helpers import book_row, pick, setup_broker


class FeedHealth(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.b = setup_broker(self)
        self.api = self.b.api
        self.b.clock.now = GUARD - SCAN_SECONDS
        self.gamma, self.clob = Mock(), Mock()
        self.gamma.read.return_value = []
        self.depth = {}
        self.clob.read.side_effect = self.read_books
        self.engine = Engine(self.b, Feed(self.gamma, self.clob, self.b.clock), "offline")

        self.held = self.list_market("rain", "42")
        self.other = self.list_market("snow", "44")
        self.engine.cycle()
        self.fill(self.held)
        self.resting = self.order(self.other)
        self.b.clock.now = GUARD
        self.new = self.list_market("wind", "46")

    def list_market(self, slug, token, **prices):
        c = pick(slug, token=token, now=GUARD, end=GUARD + 100000, **prices)
        self.api.instrument_rows.append(dict(
            asset_class="prediction", symbol=c.symbol, tradable=True, close_only=False,
            resolution_status="open", price_increment=".001", min_qty="5", qty_increment="1"))
        self.gamma.read.return_value.append(dict(
            slug=slug, clobTokenIds=[str(int(token) - 1), token],
            endDate=utc(c.market.end), volume24hr="20000"))
        row = book_row(c)
        del row["timestamp"]  # Default to a current snapshot on each read.
        self.depth[token] = row
        return c

    def read_books(self, path, body):
        self.assertEqual(path, "/books")
        tokens = (item["token_id"] for item in body)
        return [{"timestamp": str(self.b.clock() * 1000), **self.depth[t]}
                for t in tokens if t in self.depth]

    def order(self, c, side="buy"):
        return next(r for r in self.api.rows.values()
                    if r["symbol"] == c.symbol and r["side"] == side)

    def fill(self, c):
        row = self.order(c)
        row.update(status="filled", filled_qty=row["qty"])
        self.api.fills += 1
        self.api.positions.append(dict(asset_class="prediction", symbol=c.symbol, qty=row["qty"],
                                       avg_entry_price=row["limit_price"], mark_price=".99"))

    def assert_trading_continues(self):
        maker = self.list_market("sun", "48", bid=".979", ask=".980")
        for elapsed in range(0, REVIEW_SECONDS + 1, RISK_SECONDS):
            self.b.clock.now = GUARD + elapsed
            self.engine.cycle()
            self.assertEqual(self.b.state.misses, 0)
            self.assertEqual(self.resting["status"], "accepted")
        self.assertEqual(self.gamma.read.call_count, 2)
        self.assertEqual(self.engine.review_due, GUARD + 2 * REVIEW_SECONDS)
        self.assertEqual(len(self.api.rows), 4)
        for c, kind in [(maker, "maker"), (self.new, "guard")]:
            row = self.order(c)
            self.assertEqual(row["status"], "accepted")
            self.assertEqual(self.b.state.orders[row["client_order_id"]]["kind"], kind)
        self.assertEqual(self.order(self.new)["qty"], "5")

    def test_bid_only_position_keeps_other_orders_and_entries(self):
        row = self.depth[self.held.market.token]
        row["bids"][0]["price"] = ".998"
        row["asks"] = []
        self.assert_trading_continues()

    def test_quiet_position_cannot_rotate_or_block_other_entries(self):
        row = self.depth[self.held.market.token]
        row["bids"][0]["price"] = ".996"
        row["asks"][0]["price"] = ".997"
        row["timestamp"] = str((GUARD - 393) * 1000)
        self.assert_trading_continues()

    def test_settling_position_absent_from_clob_and_listing(self):
        del self.depth[self.held.market.token]
        self.b.state.meta[self.held.symbol]["end"] = GUARD - 60
        self.api.instrument_rows[0]["resolution_status"] = "proposed"
        self.assert_trading_continues()

    def test_missing_token_allows_other_position_to_rotate(self):
        self.fill(self.other)
        del self.depth[self.held.market.token]
        row = self.depth[self.other.market.token]
        row["bids"][0]["price"] = ".996"
        row["asks"][0]["price"] = ".997"
        self.engine.cycle()
        sale = self.order(self.other, "sell")
        self.assertEqual(self.b.state.orders[sale["client_order_id"]]["kind"], "rotate")
        self.assertEqual(sale["limit_price"], "0.997")
        self.assertEqual(self.b.state.misses, 0)

    def test_missing_token_allows_due_requote(self):
        del self.depth[self.held.market.token]
        self.b.clock.now += ORDER_TTL - SCAN_SECONDS
        self.engine.cycle()
        orders = [r for r in self.api.rows.values() if r["symbol"] == self.other.symbol]
        self.assertEqual([r["status"] for r in orders], ["canceled", "accepted"])
        self.assertEqual(self.b.state.retries[self.other.symbol], 1)
        self.assertEqual(self.b.state.misses, 0)

    def test_quiet_and_bid_only_candidates_cannot_open(self):
        quiet = self.list_market("quiet", "48")
        one_sided = self.list_market("one-sided", "50")
        self.depth[quiet.market.token]["timestamp"] = str((GUARD - 91) * 1000)
        self.depth[one_sided.market.token]["asks"] = []
        self.engine.cycle()
        self.assertEqual({r["symbol"] for r in self.api.rows.values()},
                         {self.held.symbol, self.other.symbol, self.new.symbol})
        self.assertEqual(self.b.state.misses, 0)

    def test_empty_candidate_batch_is_a_successful_scan(self):
        self.fill(self.other)
        self.depth.clear()
        self.engine.cycle()
        self.assertEqual(self.b.state.misses, 0)
        self.assertEqual(self.engine.review_due, GUARD + REVIEW_SECONDS)
        self.assertEqual(len(self.api.rows), 2)

    def assert_stop(self, price):
        self.engine.cycle()
        self.assertIn(self.held.symbol, self.b.state.stops)
        sale = self.order(self.held, "sell")
        self.assertEqual(sale["limit_price"], price)
        self.assertEqual(sale["qty"], self.order(self.held)["qty"])
        self.assertEqual(self.b.state.misses, 0)
        self.assertEqual(self.resting["status"], "accepted")

    def test_bid_only_shock_precedes_venue_mark(self):
        row = self.depth[self.held.market.token]
        row["asks"] = []
        row["bids"] = [dict(price=p, size="10") for p in (".73", ".824", ".77")]
        self.assert_stop("0.824")

    def test_quiet_bid_shock_precedes_venue_mark(self):
        row = self.depth[self.held.market.token]
        row["timestamp"] = str((GUARD - 91) * 1000)
        row["bids"][0]["price"] = ".812"
        self.assert_stop("0.812")

    def test_empty_depth_still_uses_venue_mark(self):
        self.depth[self.held.market.token].update(bids=[], asks=[])
        self.api.positions[0]["mark_price"] = ".810"
        self.assert_stop("0.810")

    def test_venue_mark_can_trigger_stop_with_a_quiet_higher_bid(self):
        self.depth[self.held.market.token]["timestamp"] = str((GUARD - 91) * 1000)
        self.api.positions[0]["mark_price"] = ".810"
        self.assert_stop("0.988")

    def assert_outage_and_recovery(self, responses):
        self.clob.read.side_effect = responses
        for count in range(1, 4):
            self.engine.cycle()
            self.assertEqual(self.b.state.misses, count)
            self.assertEqual(self.resting["status"], "canceled" if count == 3 else "accepted")
            self.assertEqual(self.gamma.read.call_count, 1)
            self.b.clock.now += RISK_SECONDS
        self.clob.read.side_effect = self.read_books
        del self.depth[self.held.market.token]
        self.engine.cycle()
        self.assertEqual(self.b.state.misses, 0)
        self.assertEqual(self.order(self.new)["status"], "accepted")

    def test_network_failures_cancel_only_on_third_cycle_and_recover(self):
        self.assert_outage_and_recovery([TimeoutError(), ApiError(503), TimeoutError()])

    def test_invalid_batch_shapes_count_as_feed_failures(self):
        self.assert_outage_and_recovery([{"error": "bad batch"}, [None], [{"error": "bad row"}]])
