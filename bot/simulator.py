"""Synthetic, deterministic offline checks. No historical prices or profit forecast."""

import argparse
from dataclasses import dataclass
from decimal import Decimal as D
import json
import random

from .config import CLUSTER, MAX_ORDERS, OPEN, RESERVE, RISKY_CLUSTER, TIERS
from .polymarket import Book, Market, contract_symbol
from .state import State
from .strategy import Ledger, fee, plan
from .universe import Instrument, candidate


@dataclass(frozen=True)
class Tick:
    ms: int
    ask: D
    size: D
    trade: D | None = None


def replay_buy(limit, qty, ticks, cancel_ms=None):
    """Simplified FIFO-free model. Only observed size can execute after the delay."""
    resting, fills = False, []
    for tick in ticks:
        if tick.ms < 500:
            continue
        if qty == 0 or cancel_ms is not None and tick.ms >= cancel_ms + 500:
            break
        if tick.ask <= limit:
            price = limit if resting else tick.ask
            rule = "quote_cross" if resting else "marketable_limit"
        elif resting and tick.trade is not None and tick.trade < limit:
            price, rule = limit, "trade_through"
        else:
            resting = True
            continue
        size = min(tick.size, qty)
        if size > 0:
            fills.append((rule, price, size, fee(price, size, resting)))
            qty -= size
    return fills


def synthetic(now):
    rows = []
    for i in range(90):
        slug = "cuba-" + str(i) if i % 5 == 0 else "example-" + str(i)
        symbol = contract_symbol(slug, "YES" if i % 2 else "NO", str(i))
        m = Market(symbol, str(i), slug, str(i // 2), str(i % 23),
                   now + (12 + i % 5 * 8) * 3600, D(25000))
        inst = Instrument(symbol, D(".001"), D("1"), D(5))
        ask = D((".990", ".960", ".910")[i % 3])
        b = Book(ask - D(".002"), ask, D(820), D(640), D(500), now)
        rows.append(candidate(m, inst, b, now))
    return rows


def stress(rounds=1000, seed=71):
    """Monte Carlo over cash, equity, eligibility and past maker misses."""
    now = OPEN + 86400
    rng = random.Random(seed)
    universe = synthetic(now)
    count = takes = 0
    peak = D(0)
    for _ in range(rounds):
        state = State("offline")
        equity = D(rng.randint(30000, 130000))
        cash = equity * rng.randint(18, 100) / 100
        ledger = Ledger(equity, cash)
        rows = rng.sample(universe, rng.randint(5, len(universe)))
        state.retries = {c.symbol: rng.randrange(5) for c in rows}
        events = set()
        for c, order in plan(rows, ledger, state, now, "normal", 0):
            count += 1
            takes += order.kind == "take"
            if (c.market.event in events or order.qty * order.price > equity * TIERS[c.tier].single
                    or order.kind == "maker" and order.price > c.book.ask - c.instrument.tick):
                raise AssertionError("entry invariant")
            events.add(c.market.event)
        if (ledger.used > min(equity, cash) - equity * RESERVE or ledger.count > MAX_ORDERS
                or any(cost > equity * TIERS[i].total for i, cost in ledger.tiers.items())
                or max(ledger.groups.values(), default=0) > equity * CLUSTER
                or max(ledger.risky.values(), default=0) > equity * RISKY_CLUSTER):
            raise AssertionError("portfolio invariant")
        peak = max(peak, ledger.used / equity)
    return dict(synthetic=True, seed=seed, rounds=rounds, planned=count, taker_limits=takes,
                peak_fraction=str(peak), violations=0)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", type=int, default=1000)
    p.add_argument("--seed", type=int, default=71)
    args = p.parse_args()
    if args.rounds < 1:
        p.error("rounds must be positive")
    result = stress(args.rounds, args.seed)
    ticks = [Tick(i, D(p), D(5)) for i, p in [(0, ".98"), (500, ".99"), (900, ".98")]]
    result["delayed_replay"] = replay_buy(D(".989"), D(5), ticks)
    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()
