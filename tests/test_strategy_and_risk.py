from dataclasses import replace
from decimal import Decimal as D
import unittest

from bot.config import FINALE, GUARD, TIERS
from bot.risk import Position, controls, exposure, holdings, rotate, shock, stop
from bot.runner import thresholds
from bot.simulator import Tick, replay_buy, stress
from bot.state import State
from bot.strategy import Ledger, fee, mode_at, permits, plan
from bot.universe import maker_price
from tests.helpers import NOW, pick


class Strategy(unittest.TestCase):
    def setUp(self):
        self.state = State("unit")
        self.ledger = Ledger(D(100000), D(100000))

    def orders(self, rows, fills=0, mode="normal"):
        return [o for c, o in plan(rows, self.ledger, self.state, NOW, mode, fills)]

    def test_each_tick(self):
        for tick in (D(".001"), D(".01"), D(".0025")):
            for n in range(1, 9):
                bid = D(".900")
                ask = bid + tick * n
                px = maker_price(bid, ask, tick)
                self.assertEqual(px % tick, 0)
                self.assertEqual(px, bid + tick * (n - 1 if n < 4 else n // 2))
                self.assertLessEqual(px, ask - tick)
        with self.assertRaises(ValueError):
            maker_price(D(".99"), D(".991"), D(".01"))

    def test_taker_conditions(self):
        c = pick()
        second = pick("ice", ".971", ".969")
        self.state.retries = {c.symbol: 2, second.symbol: 3}
        first, other = self.orders([second, c])
        self.assertEqual((first.kind, first.qty, first.price), ("take", D(150), D(".990")))
        self.assertEqual(other.kind, "maker")
        self.state.retries[pick("hot").symbol] = 4
        self.assertFalse(self.orders([pick("hot")]))

    def test_exposure_includes_partial_resting_and_reserve(self):
        c = pick()
        self.state.meta[c.symbol] = dict(tier=1, groups=c.groups)
        rows = [dict(asset_class="prediction", symbol=c.symbol, qty="100", avg_entry_price=".975",
                     mark_price=".99")]
        positions = holdings(rows, self.state, NOW)
        orders = [dict(side="buy", symbol=c.symbol, limit_price=".98", qty="500", filled_qty="100")]
        self.ledger = exposure(dict(equity="10000", cash="2250"), positions, orders, self.state)
        self.assertEqual(self.ledger.resting, D("392.392"))
        self.assertEqual(self.ledger.used, D("489.892"))
        self.assertEqual(self.ledger.budget(c), 0)
        self.assertEqual(self.ledger.budget(pick("ice")), D("57.608"))
        self.assertLess(self.orders([pick("ice")])[0].qty, 60)

    def test_tier_and_portfolio_ceiling(self):
        rows = [pick("m-"+str(i), ask, bid) for i, (ask, bid) in
                enumerate([(".990",".989"),(".95",".94"),(".9",".89")]*20)]
        self.orders(rows)
        self.assertLessEqual(self.ledger.used, 82000)
        self.assertLessEqual(self.ledger.used, 80770)
        self.assertGreater(self.ledger.used, 80769)
        for (_, tier), amount in self.ledger.cost.items():
            self.assertLessEqual(amount, TIERS[tier].single * 98500)
        for t, x in self.ledger.tiers.items():
            self.assertLessEqual(x, TIERS[t].total * 98500)
        self.assertLessEqual(self.ledger.count, 30)

    def test_filled_cluster_or_tier_drift_only_blocks_that_allocation(self):
        self.ledger = Ledger(D(99500), D(50000))
        for i in range(2):
            c = pick(f"cuba-{i}")
            self.ledger.charge(c.symbol, 1, c.groups, D(3000))
        self.assertFalse(self.ledger.over_budget())
        self.assertEqual(self.ledger.budget(pick("cuba-new")), 0)
        self.assertGreater(self.ledger.budget(pick("ice")), 0)
        for i in range(10):
            c = pick(f"market-{i}")
            self.ledger.charge(c.symbol, 1, c.groups, D(4400))
        self.assertFalse(self.ledger.over_budget())
        self.assertEqual(self.ledger.budget(pick("ice")), 0)
        self.assertGreater(self.ledger.budget(pick("snow", ".95", ".94")), 0)

    def test_excess_reservations_are_selective_and_still_charged(self):
        first, related = pick("cuba-1"), pick("cuba-2")
        conflict, other = pick("snow", event="cuba-1"), pick("ice")
        orders = []
        for i, c in enumerate((first, related, conflict, other)):
            self.state.meta[c.symbol] = dict(tier=1, groups=c.groups)
            orders.append(dict(symbol=c.symbol, side="buy", qty="4000", limit_price=".98", seq=i))
        ledger = exposure(dict(equity="100000", cash="100000"), {}, orders[::-1], self.state)
        self.assertEqual(ledger.excess_buys, [orders[1], orders[2]])
        self.assertEqual(ledger.count, 4)
        self.assertEqual(ledger.resting, D("15695.68"))
        self.assertEqual(ledger.used, ledger.resting)

    def test_partial_buy_shares_its_event_and_hard_gross_limit(self):
        c = pick()
        self.state.meta[c.symbol] = dict(tier=1, groups=c.groups)
        position = Position(c.symbol, D(1000), D(".98"), D(".98"), 1, NOW)
        row = dict(symbol=c.symbol, side="buy", qty="4000", filled_qty="1000", limit_price=".98")
        positions = {c.symbol: position}
        account = dict(equity="100000", cash="23000")
        ledger = exposure(account, positions, [row], self.state)
        self.assertFalse(ledger.excess_buys)
        self.assertEqual(ledger.used, D("3922.94"))
        for i in range(18):
            held = pick(f"held-{i}")
            positions[held.symbol] = replace(position, symbol=held.symbol, qty=D(4500))
            self.state.meta[held.symbol] = dict(tier=1 if i < 10 else 2, groups=held.groups)
        ledger = exposure(account, positions, [row], self.state)
        self.assertGreater(ledger.used, 82000)
        self.assertEqual(ledger.excess_buys, [row])

    def test_guard_latches_through_fourteen(self):
        for t, fills, expected in [(GUARD-1,2,False), (GUARD,11,True),
                                    (GUARD+30,12,True), (GUARD+60,14,False)]:
            controls(self.state,t,D(100),[],fills)
            self.assertEqual(self.state.guard_active, expected)
            if fills == 12:
                orders = self.orders([pick("m"+str(i), step="2") for i in range(5)], fills=12)
                self.assertEqual([o.qty for o in orders if o.kind == "guard"], [6,6])

    def test_circuit_persists_after_bounce(self):
        splits = [dict(day="2026-12-27", open_equity="100000")]
        self.assertTrue(controls(self.state, NOW, D(98500), splits, 10))
        self.assertTrue(controls(self.state, NOW+21599, D(99999), [], 10))
        self.assertFalse(controls(self.state, NOW+21600, D(99999), [], 10))

    def test_stop_on_either_source(self):
        p = Position(pick().symbol, D("5.123"), D(".946"), D(".82"), 2, NOW)
        self.assertTrue(shock(p, pick().book))
        self.assertTrue(shock(p, None))
        self.assertFalse(shock(replace(p, mark=D(".84")), None))
        self.assertTrue(shock(replace(p, mark=D(".88"),tier=1), None))
        self.assertEqual(stop(p, None, D(".01")).qty, p.qty)

    def test_rotation_needs_replacement(self):
        p = Position(pick().symbol, D(20), D(".981"), D(".996"), 1, NOW)
        b = replace(pick().book, bid=D(".996"), ask=D(".997"))
        meta = dict(end=NOW+100000, tick=".001")
        self.assertIsNone(rotate(p,b,meta,NOW,[],self.ledger))
        sale = rotate(p,b,meta,NOW,[pick("ice")],self.ledger)
        self.assertEqual((sale.qty,sale.price,sale.side),(D(20),D(".997"),"sell"))

    def test_endgame(self):
        self.assertEqual(mode_at(FINALE-1, 1, 12), "normal")
        self.assertEqual(mode_at(FINALE, 15, 12), "lock")
        self.assertEqual(mode_at(FINALE, None, 2), "lock")
        self.assertEqual(mode_at(FINALE, 23, 5), "sprint")
        self.assertFalse(permits("sprint", 3, D(".91")))
        self.assertFalse(permits("lock", 1, D(".987")))
        self.assertEqual(thresholds({"rows":[{"mppm_gamma10":i} for i in range(30)]}, 21.5),
                         (9,20,5))

    def test_unscored_entries_do_not_poison_ranking(self):
        entries = [dict(values={"mppm_gamma10": str(i), "valid": "1.0"}) for i in range(24)]
        entries.append(dict(values=[24, None, None, None, None, None, 1]))
        entries.extend([None, {}, dict(values=None), dict(values="pending"), dict(values=[]),
                        dict(values=[90, 0, 0, 0, 0, 0, "bad"]), dict(values={"valid": None}),
                        dict(values={"mppm_gamma10": "NaN"}), dict(values={"mppm_gamma10": "bad"}),
                        dict(values={"mppm_gamma10": "99", "valid": "0.0"})])
        self.assertEqual(thresholds(dict(entries=entries), 20.5), (5, 15, 0))
        self.assertEqual(thresholds(dict(entries=entries[1:]), 20.5), (None, None, None))

    def test_fee_and_delayed_book_replay(self):
        self.assertEqual(fee(D(".95"), D(1000), False), D("2.375"))
        self.assertEqual(fee(D(".95"), D(1000), True), 0)
        ticks = [Tick(ms,D(px),D(2)) for ms,px in
                 [(100,".95"), (500,".97"), (800,".95"), (1000,".95")]]
        fills = replay_buy(D(".96"),D(5),ticks,cancel_ms=500)
        self.assertEqual(fills,[("quote_cross",D(".96"),D(2),0)])
        fills = replay_buy(D(".96"),D(2),ticks[2:])
        self.assertEqual(fills[0][0],"marketable_limit")
        self.assertGreater(fills[0][-1],0)
        trades = [ticks[1], Tick(900,D(".97"),D(2),D(".959"))]
        self.assertEqual(replay_buy(D(".96"), D(2), trades)[0][0], "trade_through")

    def test_seeded_plans(self):
        self.assertEqual(stress(50)["violations"], 0)
