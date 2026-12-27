"""Faults before and after acceptance, including restarts from the on-disk journal."""

from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
import io
import unittest
from unittest.mock import patch

from bot.broker import Broker, Uncertain
from bot.config import CLOSE
from bot.http import ApiError
from bot.state import Store
from bot.strategy import Intent
from tests.helpers import NOW, pick, setup_broker


class Recovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.c = pick()
        self.buy = Intent(self.c.symbol, "buy", D(10), self.c.price, "maker")
        self.stop = Intent(self.c.symbol, "sell", D("9.125"), D(".81"), "stop")

    def prepare(self, *failures):
        self.b = setup_broker(self)
        self.api, self.clock = self.b.api, self.b.clock
        self.b.listed[self.c.symbol] = self.c.instrument
        self.attempts = []
        remaining = list(failures)
        original = self.api.request

        def request(method, path, body):
            self.assertEqual((method, path), ("POST", "/v1/orders"))
            self.attempts.append(body.copy())
            pending = self.disk().state.orders[body["client_order_id"]]
            self.assertTrue(pending["pending"])
            self.assertEqual(pending["body"], body)
            if remaining:
                raise remaining.pop(0)
            return original(method, path, body)
        self.api.request = request

    def disk(self):
        return Store(self.b.store.path.parent, "agent")

    def restart(self):
        self.b = Broker(self.api, self.disk(), "1234abcd", self.clock, self.clock.sleep)
        self.b.listed[self.c.symbol] = self.c.instrument

    def place(self, intent):
        if intent.side == "sell":
            self.api.positions = [dict(asset_class="prediction", symbol=intent.symbol, qty=str(intent.qty))]
        return self.b.place_order(intent, D(100000), candidate=self.c, available=intent.qty)

    def test_transient_503_reuses_the_exact_request(self):
        for intent in (self.buy, self.stop):
            with self.subTest(kind=intent.kind):
                self.prepare(ApiError(503, {"reason": "service_unavailable"}, retry_after=2))
                self.place(intent)
                self.assertEqual(self.clock.waits, [2])
                self.assertEqual(len(self.attempts), 2)
                self.assertEqual(*self.attempts)
                self.assertEqual(len(self.api.rows), 1)
                self.assertFalse(self.b.blocked)

    def test_definite_503_exhaustion_leaves_no_ghost(self):
        for intent in (self.buy, self.stop):
            with self.subTest(kind=intent.kind):
                self.prepare(ApiError(503), ApiError(503, {"reason": "signing_unavailable"}))
                with self.assertRaises(ApiError):
                    self.place(intent)
                self.assertEqual(len(self.attempts), 2)
                self.assertEqual(*self.attempts)
                self.assertFalse(self.disk().state.orders)
                self.restart()
                self.assertFalse(self.b.reconcile())
                self.assertFalse(self.b.blocked)
                accepted = self.place(intent)
                self.assertNotEqual(accepted["client_order_id"], self.attempts[0]["client_order_id"])

    def test_unknown_entry_expires_only_after_repeated_absence(self):
        for exc in (TimeoutError(), ApiError(503, {"outcome": "unknown"})):
            with self.subTest(error=exc):
                self.prepare(exc)
                with self.assertRaises(Uncertain):
                    self.place(self.buy)
                self.assertTrue(self.b.blocked)
                self.clock.now += 59
                self.restart()
                self.assertFalse(self.b.reconcile())
                self.assertTrue(self.b.blocked)
                with self.assertRaises(ValueError):
                    self.place(self.buy)
                self.clock.now += 1
                self.assertFalse(self.b.reconcile())
                self.assertFalse(self.b.blocked)
                self.assertFalse(self.disk().state.orders)
                self.assertEqual(len(self.attempts), 1)
                self.place(self.buy)
                self.assertNotEqual(self.attempts[0]["client_order_id"], self.attempts[1]["client_order_id"])

    def test_failed_lookups_never_count_as_negative(self):
        self.prepare(TimeoutError())
        with patch.object(self.b, "lookup", side_effect=ApiError(503)):
            with self.assertRaises(Uncertain):
                self.place(self.buy)
            self.clock.now += 90
            self.b.reconcile()
            self.assertTrue(self.b.blocked)
        self.b.reconcile()
        self.assertTrue(self.b.blocked)
        self.clock.now += 60
        with patch.object(self.b, "lookup", side_effect=TimeoutError()):
            self.b.reconcile()
            self.assertTrue(self.b.blocked)
        self.b.reconcile()
        self.assertFalse(self.b.blocked)
        self.assertEqual(len(self.attempts), 1)

    def test_confirmed_order_requires_terminal_confirmation(self):
        self.prepare()
        self.place(self.buy)
        self.api.rows.clear()
        for _ in range(2):
            self.clock.now += 90
            self.b.reconcile()
        self.assertTrue(self.b.blocked)
        self.assertTrue(self.disk().state.orders)

    def test_unknown_stop_replays_same_id_after_restart(self):
        for exc, intent in ((TimeoutError(), self.stop), (ApiError(503, {"outcome": "unknown"}), self.stop),
                            (TimeoutError(), replace(self.stop, price=None))):
            with self.subTest(error=exc):
                self.prepare(exc)
                with self.assertRaises(Uncertain):
                    self.place(intent)
                self.assertEqual(len(self.attempts), 1)
                self.restart()
                self.clock.now += 30
                rows = self.b.reconcile()
                self.assertEqual(len(rows), 1)
                self.assertEqual(len(self.attempts), 2)
                self.assertEqual(*self.attempts)
                self.assertIn("/v1/orders?client_order_id=" + rows[0]["client_order_id"], self.api.reads)
                self.assertFalse(self.b.blocked)
                self.assertEqual(self.b.reconcile(), rows)
                self.assertEqual(len(self.api.rows), 1)

    def test_legacy_pending_without_body_waits_for_negative_lookups(self):
        self.prepare()
        self.b.state.orders["mf1.1234abcd.1"] = dict(symbol=self.c.symbol, kind="stop",
                                                     side="sell", at=NOW-120, pending=True)
        self.b.store.save()
        self.restart()
        self.b.reconcile()
        self.assertTrue(self.b.blocked)
        self.clock.now += 60
        self.b.reconcile()
        self.assertFalse(self.b.blocked)
        self.assertFalse(self.b.state.orders)
        self.assertFalse(self.attempts)
        self.place(self.stop)
        self.assertEqual(len(self.attempts), 1)

    def test_delayed_fill_found_by_id_prevents_stop_replay(self):
        self.prepare(TimeoutError())
        with self.assertRaises(Uncertain):
            self.place(self.stop)
        self.api.rows["earlier"] = dict(self.attempts[0], status="filled", filled_qty="9.125")
        self.clock.now += 30
        self.assertFalse(self.b.reconcile())
        self.assertFalse(self.disk().state.orders)
        self.assertFalse(self.b.blocked)
        self.assertEqual(len(self.attempts), 1)

    def test_never_replay_excess_or_out_of_window_quantity(self):
        for qty, now in (("7", NOW + 60), ("0", NOW + 60), ("9.125", CLOSE)):
            with self.subTest(qty=qty, now=now):
                self.prepare(TimeoutError())
                with self.assertRaises(Uncertain):
                    self.place(self.stop)
                self.api.positions[0]["qty"] = qty
                self.clock.now = now
                self.b.reconcile()
                self.assertFalse(self.b.blocked)
                self.assertFalse(self.disk().state.orders)
                self.assertEqual(len(self.attempts), 1)

    def test_journal_cannot_turn_replay_into_different_order(self):
        self.prepare(TimeoutError())
        with self.assertRaises(Uncertain):
            self.place(self.stop)
        pending = next(iter(self.b.state.orders.values()))
        pending["body"]["asset_class"] = "crypto"
        self.clock.now += 30
        with self.assertRaises(ValueError):
            self.b.reconcile()
        self.assertEqual(len(self.attempts), 1)
