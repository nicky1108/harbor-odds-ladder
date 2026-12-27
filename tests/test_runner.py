from contextlib import redirect_stdout
from concurrent.futures import Future
from dataclasses import replace
import io
import json
import unittest
from unittest.mock import Mock, patch

from bot.config import CLOSE, OPEN, ORDER_TTL
from bot.http import ApiError
from bot.runner import Engine, main
from tests.helpers import pick, setup_broker


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.b = b = setup_broker(self)
        self.api = b.api
        self.pick = c = pick()
        self.feed = Mock()
        self.feed.markets.return_value = {c.symbol: c.market}
        self.feed.books.side_effect = lambda _:{c.market.token:replace(c.book,at=b.clock())}
        self.api.instrument_rows.append(dict(asset_class="prediction",symbol=c.symbol,tradable=True,
                                             close_only=False,resolution_status="open",price_increment=".001",
                                             min_qty="5",qty_increment="1"))
        self.engine = Engine(b,self.feed,"offline")
        self.stdout = io.StringIO()
        cm = redirect_stdout(self.stdout)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None,None,None)

    def cycle(self, seconds=0):
        self.b.clock.now += seconds
        self.engine.cycle()

    def fill(self, qty="10", mark=".99"):
        self.api.rows["ord_1"].update(status="filled",filled_qty=qty)
        self.api.positions = [dict(asset_class="prediction", symbol=self.pick.symbol,
                                   avg_entry_price=".989", mark_price=mark, qty=qty)]

    def test_window_query_and_heartbeat(self):
        self.cycle()
        self.cycle(30)
        self.assertEqual(self.feed.markets.call_count,1)
        self.assertEqual(len(self.api.buys),1)
        url = next(r for r in self.api.reads if "window?" in r)
        self.assertIn("class=prediction",url)
        self.assertIn("from=2026-12-26T23",url)
        self.assertIn("to=2027-01-02T23",url)
        path = self.b.store.path.with_name("heartbeat.json")
        self.assertEqual(json.loads(path.read_text())["open_orders"],1)

    def test_outside_race(self):
        for self.b.clock.now in (OPEN-1,CLOSE,CLOSE+1):
            self.cycle()
        self.assertFalse(self.api.writes)
        self.assertFalse(self.api.reads)

    def test_three_requotes_then_no_more(self):
        self.cycle()
        for _ in range(5):
            self.cycle(ORDER_TTL)
        buys = self.api.buys
        self.assertEqual([r["limit_price"] for r in buys],["0.989","0.989","0.990","0.990"])
        self.assertEqual(len({x["client_order_id"] for x in buys}),4)
        self.assertEqual(buys[-1]["qty"], "150")

    def test_unconfirmed_cancel_no_requote(self):
        self.cycle()
        self.api.cancel_pending = True
        self.cycle(ORDER_TTL)
        self.assertEqual(len(self.api.buys),1)

    def test_partial_cancel_no_reopen(self):
        self.cycle()
        self.fill()
        self.api.rows["ord_1"].update(status="partially_filled")
        self.cycle(ORDER_TTL)
        self.assertEqual(len(self.api.buys),1)
        self.assertEqual(self.api.rows["ord_1"]["status"], "canceled")

    def test_day_loss_cancels_buys(self):
        self.cycle()
        self.api.equity = "98499"
        self.cycle(30)
        self.assertEqual(self.api.rows["ord_1"]["status"],"canceled")
        self.api.equity = "100001"
        self.cycle(1000)
        self.assertEqual(len(self.api.buys),1)

    def test_equity_recheck_without_circuit_breaker(self):
        self.cycle()
        self.api.equity = "99500"
        self.cycle(30)
        self.assertEqual(self.api.rows["ord_1"]["status"],"canceled")
        self.assertEqual(self.b.state.pause_until,0)

    def test_unclassified_recovery(self):
        self.api.positions = [dict(asset_class="prediction",symbol=self.pick.symbol,qty="10",
                                   avg_entry_price=".989",mark_price=".99")]
        self.cycle()
        self.assertFalse(self.api.buys)
        meta = self.b.state.meta[self.pick.symbol]
        self.assertEqual(meta["token"],self.pick.market.token)
        self.assertEqual(meta["groups"],self.pick.groups)
        self.assertEqual(meta["entry"],"0.989")

    def test_background_discovery_waits_for_fresh_listing(self):
        future = Future()
        pool = self.engine.pool = Mock()
        pool.submit.return_value = future
        self.cycle()
        self.cycle(30)
        self.assertFalse(self.api.buys)
        self.assertEqual(pool.submit.call_count,1)
        future.set_result({self.pick.symbol:self.pick.market})
        self.cycle(30)
        self.assertEqual(len(self.api.buys),1)
        self.assertEqual(self.b.state.misses,0)

    def test_deadline_cleanup(self):
        self.cycle()
        self.b.clock.now = CLOSE-30
        self.cycle()
        self.assertEqual(self.api.rows["ord_1"]["status"],"canceled")
        self.assertEqual(len(self.api.buys),1)

    def test_no_exposure_when_disputed(self):
        self.cycle()
        self.api.instrument_rows[0]["resolution_status"]="disputed"
        self.cycle(120)
        self.assertEqual(self.api.rows["ord_1"]["status"],"canceled")
        self.assertEqual(len(self.api.buys),1)

    def test_stop_after_fill_sell_exact_residual_only(self):
        self.cycle()
        self.fill("11.12345",".82")
        self.api.instrument_rows.clear()
        self.feed.books.side_effect = OSError()
        def partial(row):
            if row["type"] == "limit":
                row.update(status="partially_filled",filled_qty="7")
                self.api.positions[0]["qty"] = "4.12345"
        self.api.on_post = partial
        self.cycle(30)
        self.assertEqual([p["qty"] for p in self.api.buys[1:]], ["11.12345","4.12345"])
        self.assertEqual([p["type"] for p in self.api.buys[1:]], ["limit","market"])
        self.assertTrue(all(p["side"]=="sell" and "notional" not in p for p in self.api.buys[1:]))
        self.assertIn(3,self.b.clock.waits)
        self.assertEqual(self.api.rows["ord_2"]["status"], "canceled")

    def test_feed_downtime(self):
        self.cycle()
        self.feed.books.side_effect = TimeoutError()
        for sec in [120,30,30]:
            self.cycle(sec)
        self.assertEqual(self.api.rows["ord_1"]["status"], "canceled")
        self.assertEqual(self.b.state.misses,3)
        self.assertEqual(len(self.api.buys),1)

    def test_changed_tick_does_not_loop_on_stale_exit_limit(self):
        self.cycle()
        self.fill("9.5", ".80")
        def reject_limit(row):
            if row["type"] == "limit":
                del self.api.rows[row["id"]]
                self.api.positions[0]["qty"] = "8.25"
                raise ApiError(422, {"reason":"price_increment"})
        self.api.on_post = reject_limit
        self.cycle(30)
        self.assertEqual(self.api.buys[-1]["type"],"market")
        self.assertEqual(self.api.buys[-1]["qty"],"8.25")

    def test_stop_still_works_in_final_minute(self):
        self.cycle()
        self.fill("9.5", ".81")
        self.b.clock.now = CLOSE-4
        self.cycle()
        self.assertEqual(self.api.buys[-1]["type"],"market")
        self.assertEqual(self.api.buys[-1]["side"],"sell")

    def test_public_scan_cannot_load_key(self):
        with patch("bot.runner.Feed",return_value=self.feed), patch("bot.runner.read_key") as read:
            with patch("bot.runner.time.time",self.b.clock), patch("sys.argv",["runner","--dry-run"]):
                self.assertEqual(main(),0)
            read.assert_not_called()
        self.assertFalse(self.api.writes)
