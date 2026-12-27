from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from bot.broker import Broker, Uncertain, managed, payload
from bot.config import CLOSE, OPEN, ROOT, TAG, outside, read_key
from bot.http import ApiError, Http, VENUE, GAMMA
from bot.state import Store, lock, log
from bot.strategy import Intent
from tests.helpers import NOW, pick, scratch, setup_broker


class Boundary(unittest.TestCase):
    def setUp(self):
        self.b = setup_broker(self)
        self.c = pick()
        self.i = Intent(self.c.symbol, "buy", D("1E+1"), self.c.price, "maker")
        self.cid = "mf1.abcdef12.123"

    def place(self):
        self.b.listed[self.c.symbol] = self.c.instrument
        return self.b.place_order(self.i, D(100000), candidate=self.c)

    def test_body_and_tag(self):
        row = self.place()
        self.assertRegex(row["client_order_id"], TAG)
        self.assertEqual(row["qty"], "10")
        self.assertEqual(row["asset_class"], "prediction")
        self.assertEqual(row["time_in_force"], "gtc")
        self.assertNotIn("notional", row)
        self.assertEqual(set(self.b.api.buys[0]),
                         {"client_order_id","symbol","asset_class","qty","limit_price",
                          "type","side","time_in_force"})

    def test_bad_intents_never_reach_transport(self):
        with self.assertRaises(ValueError):
            self.b.place_order(self.i, D(100000), candidate=self.c)
        self.b.listed[self.c.symbol] = self.c.instrument
        for change in [dict(asset_class="crypto"), dict(symbol="BTC-USD"), dict(price=None),
                       dict(price=self.c.book.ask), dict(price=D(".9815")), dict(qty=D(".3")),
                       dict(qty=D("30000")), dict(side="sell"), dict(kind="take")]:
            with self.assertRaises(ValueError):
                self.b.place_order(replace(self.i, **change),D(100000),candidate=self.c)
        self.assertFalse(self.b.api.writes)

    def test_bad_tag_and_time(self):
        for cid in ("mf1:abc","mf1.ABCDef12.1","mf1.12345678.0","mf1.12345678.01","",self.cid+"\n"):
            with self.assertRaises(ValueError):
                payload(self.i,cid,D(100000),NOW,candidate=self.c)
        for now in [OPEN-1, CLOSE, CLOSE+1, NOW+91]:
            with self.assertRaises(ValueError):
                payload(self.i,self.cid,D(100000),now,candidate=self.c)

    def test_quantity_only_sales_without_open_listing(self):
        i = Intent(self.c.symbol,"sell",D("6.123456"),D(".813"),"stop")
        body = payload(i,self.cid,D(1),NOW,available=i.qty)
        self.assertEqual(body["qty"],"6.123456")
        self.assertNotIn("notional", body)
        with self.assertRaises(ValueError):
            payload(i,self.cid,D(1),NOW,available=i.qty-D(".000001"))

    def test_no_binding_or_foreign_cancellations(self):
        row = dict(symbol="BTC-USD",asset_class="crypto",side="buy",client_order_id="mf1:"+"a"*40)
        other = dict(row,symbol=self.c.symbol,asset_class="prediction")
        for r in [row, other, dict(row,client_order_id=self.cid), dict(other,client_order_id="external")]:
            self.assertFalse(managed(r))
            self.assertFalse(self.b.cancel(r))
        self.b.cancel_prediction_orders([row, other])
        self.assertFalse(self.b.api.writes)

    def test_remote_sequence_newer_than_disk(self):
        self.b.api.rows["prior"] = dict(asset_class="prediction", symbol=self.c.symbol, side="buy",
                                        client_order_id=f"mf1.00112233.{NOW+120}", status="filled")
        self.b.reconcile()
        self.assertEqual(self.place()["client_order_id"],f"mf1.1234abcd.{NOW+121}")

    def test_restart_before_post_outcome(self):
        def crash(_):
            raise SystemExit
        self.b.api.on_post = crash
        with self.assertRaises(SystemExit):
            self.place()
        store = Store(self.b.store.path.parent, "agent")
        self.assertTrue(next(iter(store.state.orders.values()))["pending"])
        self.b = Broker(self.b.api, store, "1234abcd", self.b.clock, self.b.clock.sleep)
        self.assertEqual(len(self.b.reconcile()),1)
        with self.assertRaises(ValueError):
            self.place()
        self.assertEqual(len(self.b.api.buys),1)

    def test_ambiguous_write_recovered_by_original_id(self):
        for err in [ApiError(503, {"outcome":"unknown"},7), TimeoutError(), ApiError(409)]:
            b = self.b = setup_broker(self)
            def timeout(_):
                raise err
            b.api.on_post = timeout
            row = self.place()
            self.assertIn("/v1/orders?client_order_id="+row["client_order_id"],b.api.reads)
            if getattr(err, "status", None) == 503:
                self.assertIn(7,b.clock.waits)
            self.assertEqual(len(b.api.buys),1)

    def test_unknown_missing_never_regenerates(self):
        def disconnect(row):
            self.b.api.rows.clear()
            raise TimeoutError
        self.b.api.on_post = disconnect
        with self.assertRaises(Uncertain):
            self.place()
        self.assertFalse(self.b.reconcile())
        self.assertTrue(self.b.blocked)
        with self.assertRaises(ValueError):
            self.place()
        self.assertEqual(len(self.b.api.buys),1)

    def test_cancel_confirmation_and_partial_fill(self):
        row = self.place()
        self.b.api.cancel_pending = True
        self.assertFalse(self.b.cancel(row, "requote"))
        with self.assertRaises(ValueError):
            self.place()
        self.b.api.cancel_pending = False
        self.b.api.rows[row["id"]]["filled_qty"] = "2"
        self.assertTrue(self.b.cancel(row,"requote"))
        self.assertNotIn(self.c.symbol,self.b.state.retries)
        self.assertFalse(self.b.state.orders)

    def test_refusal_cooldowns(self):
        for reason, wait in [("market_disputed",900),("volume_cap",62),("price_increment",900)]:
            self.b = setup_broker(self)
            def reject(row):
                self.b.api.rows.clear()
                raise ApiError(422, dict(reason=reason, max_qty="4", nearest_prices=["0.988","0.99"]))
            self.b.api.on_post = reject
            with self.assertRaises(ApiError):
                self.place()
            self.assertEqual(self.b.state.cooldown[self.c.symbol], NOW+wait)
            if reason == "price_increment":
                self.assertEqual(self.b.state.hints[self.c.symbol], ["0.988","0.99"])
            self.assertFalse(self.b.state.orders)

    def test_open_order_limit_releases_one(self):
        self.place()
        c = pick("another")
        self.b.listed[c.symbol] = c.instrument
        def cap(row):
            del self.b.api.rows[row["id"]]
            raise ApiError(422, dict(reason="open_order_limit"))
        self.b.api.on_post = cap
        with self.assertRaises(ApiError):
            self.b.place_order(replace(self.i,symbol=c.symbol), D(100000), candidate=c)
        self.assertEqual(self.b.api.writes[-1][:2], ("DELETE","/v1/orders/ord_1"))

    def test_instrument_cursor(self):
        self.b.api.read = Mock(side_effect=[dict(items=[],has_more=True,next_cursor="/page 2"),
                                            dict(items=[],has_more=False)])
        self.assertEqual(self.b.instruments(), {})
        self.assertTrue(self.b.api.read.call_args.args[0].endswith("&cursor=%2Fpage%202"))

    def test_integer_order_cursors_across_short_and_empty_pages(self):
        first = self.place()
        last = dict(first, symbol=pick("ice").symbol, client_order_id=self.cid)
        self.b.api.read = Mock(side_effect=[
            dict(items=[first]),  # startup high-water mark
            dict(items=[first], has_more=True, next_cursor=2**53 + 1),
            dict(items=[], has_more=True, next_cursor=21),
            dict(items=[last], has_more=False)])
        self.assertEqual(self.b.reconcile(), [first, last])
        path = "/v1/orders?status=open&limit=200"
        self.assertEqual([call.args[0] for call in self.b.api.read.call_args_list],
                         ["/v1/orders?limit=200", path, path + "&before=9007199254740993",
                          path + "&before=21"])

    def test_lookup_requires_complete_pagination(self):
        for cursor in (None, "", False, 42):
            with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                self.b.api.read = Mock(return_value=dict(items=[], has_more=True, next_cursor=cursor))
                self.b.lookup(self.cid)
        self.b.api.read = Mock(return_value={})
        with self.assertRaises(ValueError):
            self.b.lookup(self.cid)

    def test_transport_backoff_and_no_credential_to_public_feeds(self):
        waits = []
        http = Http(VENUE, sleep=waits.append)
        http.request = Mock(side_effect=[ApiError(429,retry_after=8),ApiError(503), {}])
        self.assertEqual(http.read("/v1/account"),{})
        self.assertEqual(waits,[8,2])
        with self.assertRaises(ValueError):
            Http(GAMMA, object())
        with self.assertRaises(ValueError):
            http.read("/v1/orders",{})

    def test_rate_limit_retry_same_body_and_id(self):
        def rate_limit(row):
            del self.b.api.rows[row["id"]]
            self.b.api.on_post = None
            raise ApiError(429, retry_after=2)
        self.b.api.on_post = rate_limit
        self.place()
        self.assertEqual(self.b.clock.waits,[2])
        self.assertEqual(len(self.b.api.buys), 2)
        self.assertEqual(*self.b.api.buys)
        self.assertEqual(len(self.b.api.rows), 1)

    def test_no_read_under_repo(self):
        with patch("bot.config.os.open",side_effect=AssertionError):
            with self.assertRaises(ValueError):
                read_key(ROOT / "no-file")
            with self.assertRaises(ValueError):
                outside(Path("relative"))
            with self.assertRaises(ValueError):
                outside(ROOT / "state")

    def test_lock_and_agent_separation(self):
        directory = scratch(self)
        with lock(directory):
            with self.assertRaises(OSError):
                lock(directory)
        self.b.store.save()
        with self.assertRaises(ValueError):
            Store(self.b.store.path.parent, "different")

    def test_log_redaction(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            log("test", one="ct_"+"sk_"+"sample", two="Bearer "+"sample", three="af_"+"sample")
        self.assertNotIn("sample",stream.getvalue())
        self.assertEqual(json.loads(stream.getvalue())["one"],"[redacted]")
