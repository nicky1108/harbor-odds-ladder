"""A single exposure ledger covers held, resting, and just-planned purchases."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_CEILING

from .config import (CLASS, CLUSTER, FINALE, MAX_ORDERS, MAX_REQUOTES, RESERVE,
                     RISKY_CLUSTER, TIERS, ZERO, dec, floor_to)


@dataclass(frozen=True)
class Intent:
    symbol: str
    side: str
    qty: D
    price: D | None
    kind: str
    asset_class: str = CLASS


def fee(price, qty, maker):
    return ZERO if maker else D(".05") * qty * price * (1 - price)


def can_take(c, misses):
    ask = c.book.ask
    net = (1 - ask - fee(ask, D(1), False)) / ask
    return (misses >= 2 and c.tier == 1 and ask >= D(".975")
            and ask % c.instrument.tick == 0
            and net >= D(".0045") and net > 3 * (ask - c.book.bid))


def mode_at(now, rank, fills):
    if now < FINALE:
        return "normal"
    if rank is None or rank <= 15 and fills >= 12:
        return "lock"
    if 20 <= rank <= 40:
        return "sprint"
    return "normal"


def permits(mode, tier, ask):
    return (mode == "normal" or mode == "sprint" and tier <= 2
            or mode == "lock" and tier == 1 and ask >= D(".988"))


def guard_pick(c):
    return (D(".985") <= c.book.ask <= D(".995")
            and c.book.ask - c.book.bid <= D(".002"))


class Ledger:
    def __init__(self, equity, cash, open_count=0):
        # cash is total cash, including reserved buy cash. Do not double count.
        self.equity, self.cash, self.count = equity, cash, open_count
        self.used = self.resting = ZERO
        self.symbols, self.events = set(), set()
        self.tiers, self.groups, self.risky = (defaultdict(D) for _ in range(3))
        self.cost = defaultdict(D)
        self.event_symbols = defaultdict(set)

    def charge(self, symbol, tier, groups, amount, resting=False):
        if amount < 0 or tier not in TIERS or not groups:
            raise ValueError("unknown exposure")
        self.used += amount
        if resting:
            self.resting += amount
        self.symbols.add(symbol)
        self.cost[symbol, tier] += amount
        self.tiers[tier] += amount
        for group in groups:
            self.groups[group] += amount
            if group.startswith(("market:", "event:")):
                self.events.add(group)
                self.event_symbols[group].add(symbol)
            if tier != 1:
                self.risky[group] += amount

    def over_budget(self):
        eq = self.equity
        return (self.count > MAX_ORDERS
                or self.used > eq * (1 - RESERVE) or self.cash - self.resting < eq * RESERVE
                or any(len(names) > 1 for names in self.event_symbols.values())
                or any(x > eq * TIERS[t].single for (_, t), x in self.cost.items())
                or any(x > eq * TIERS[t].total for t, x in self.tiers.items())
                or any(x > eq * CLUSTER for x in self.groups.values())
                or any(x > eq * RISKY_CLUSTER for x in self.risky.values()))

    def budget(self, c):
        if (self.count >= MAX_ORDERS or c.symbol in self.symbols
                or self.events.intersection(c.groups)):
            return ZERO
        eq, tier = self.equity, TIERS[c.tier]
        caps = [eq * tier.single, eq * tier.total - self.tiers[c.tier],
                eq * (1 - RESERVE) - self.used, self.cash - self.resting - eq * RESERVE]
        for group in c.groups:
            caps.append(eq * CLUSTER - self.groups[group])
            if c.tier != 1:
                caps.append(eq * RISKY_CLUSTER - self.risky[group])
        return max(ZERO, min(caps))


def ladder(candidates):
    """Visit each UTC maturity before taking a second contract for that day."""
    counts = defaultdict(int)
    rows = []
    for c in sorted(candidates, key=lambda x: (x.tier, -x.daily, x.symbol)):
        day = c.market.end // 86400
        rows.append((counts[day], day, c))
        counts[day] += 1
    return [row[2] for row in sorted(rows, key=lambda row: row[:2])]


def plan(candidates, ledger, state, now, mode, fills):
    guard_slots = min(4, 14 - fills) if state.guard_active else 0
    guard_slots -= sum(o["kind"] == "guard" for o in state.orders.values())
    ordered = ladder(candidates)
    if guard_slots > 0:
        ordered.sort(key=lambda c: not guard_pick(c))
    for c in ordered:
        s, inst = c.symbol, c.instrument
        misses = state.retries.get(s, 0)
        if (state.pause_until > now or state.cooldown.get(s, 0) > now
                or s in state.stops or misses > MAX_REQUOTES
                or not permits(mode, c.tier, c.book.ask)):
            continue
        budget = ledger.budget(c)
        if not budget:
            continue
        guard = guard_slots > 0 and guard_pick(c)
        take = not guard and mode != "lock" and can_take(c, misses)
        price = c.book.ask if take else c.price
        if s in state.hints:
            prices = [dec(p) for p in state.hints[s]]
            valid = [p for p in prices if c.book.bid <= p <= c.price and p % inst.tick == 0]
            if not valid:
                continue
            price, take = max(valid), False
        # Include plausible fees in every reservation, even if the quote moves in flight.
        unit = price + fee(price, D(1), False)
        qty = floor_to(budget / unit, inst.step)
        if take:
            qty = min(qty, floor_to(c.book.ask_qty / 2, inst.step))
        minimum = max(inst.minimum, c.book.minimum)
        if qty < minimum:
            continue
        if guard:
            qty = (minimum / inst.step).to_integral_value(rounding=ROUND_CEILING) * inst.step
            guard_slots -= 1
        ledger.charge(s, c.tier, c.groups, qty * unit, True)
        ledger.count += 1
        kind = "guard" if guard else "take" if take else "maker"
        yield c, Intent(s, "buy", qty, price, kind)
