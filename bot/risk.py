"""D1-D4 controls use the same UTC clock as contest scoring."""

from dataclasses import dataclass
from decimal import Decimal as D

from .config import GUARD, ZERO, dec, epoch, floor_to, is_contract, utc
from .strategy import Intent, Ledger, fee


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: D
    entry: D
    mark: D | None
    tier: int
    since: int


def holdings(rows, state, now):
    positions = {}
    for row in rows:
        symbol, qty = row["symbol"], dec(row["qty"])
        if not qty:
            continue
        if not is_contract(row.get("asset_class"), symbol) or qty < 0 or symbol in positions:
            raise ValueError("unexpected position")
        meta = state.meta.setdefault(symbol, {})
        basis = next((row[k] for k in ("avg_entry_price", "average_entry_price", "avg_entry", "avg_price",
                                       "entry_price", "average_price", "avg_cost")
                      if row.get(k) is not None), None)
        if basis is None and row.get("cost_basis") is not None:
            basis = dec(row["cost_basis"]) / qty
        if basis is None:
            # A limit is a conservative basis if the venue omits average execution price.
            basis = meta.get("entry", meta.get("price", 1))
        entry = dec(basis)
        if not 0 < entry <= 1:
            raise ValueError("bad entry basis")
        mark = dec(row["mark_price"]) if row.get("mark_price") is not None else None
        if mark is not None and not 0 <= mark <= 1:
            raise ValueError("invalid mark")
        tier = meta.get("tier", 1 if entry >= D(".975") else 2 if entry >= D(".93") else 3)
        meta.update(entry=str(entry), qty=str(qty))
        meta.setdefault("since", epoch(row["opened_at"]) if row.get("opened_at") else now)
        positions[symbol] = Position(symbol, qty, entry, mark, tier, meta["since"])
    return positions


def remaining(row):
    total, filled = dec(row["qty"]), dec(row.get("filled_qty") or 0)
    if not 0 <= filled <= total:
        raise ValueError("invalid order quantity")
    return total - filled


def exposure(account, positions, orders, state):
    equity = dec(account["equity"])
    invested = sum((p.qty * p.entry for p in positions.values()), ZERO)
    cash = dec(account.get("cash", account.get("cash_balance", equity - invested)))
    buys = [row for row in orders if row["side"] == "buy"]
    ledger = Ledger(equity, cash, len(orders) - len(buys))
    for s, p in positions.items():
        meta = state.meta[s]
        ledger.charge(s, meta["tier"], meta["groups"], p.qty * p.entry)
    # Keep older reservations first. An oversized order must not cause unrelated
    # orders to be selected for cancellation as well.
    deferred = []
    for row in sorted(buys, key=lambda r: (r.get("accepted_at", ""), r.get("seq", 0))):
        s = row["symbol"]
        meta, px, qty = state.meta[s], dec(row["limit_price"]), remaining(row)
        amount = px * qty + fee(px, qty, False)
        allocation = (s, meta["tier"], meta["groups"])
        if amount > ledger.capacity(*allocation, resting=True):
            ledger.excess_buys.append(row)
            deferred.append((*allocation, amount))
        else:
            ledger.charge(*allocation, amount, resting=True)
            ledger.count += 1
    # Until cancellation is confirmed the full cost and order count are at risk.
    for allocation in deferred:
        ledger.charge(*allocation, resting=True)
        ledger.count += 1
    return ledger


def controls(state, now, equity, splits, fills):
    day = utc(now)[:10]
    today = next((r for r in splits if r["day"] == day), None)
    if day != state.day:
        state.day = day
        state.opening = str(splits[-1]["close_equity"] if splits and not today else equity)
    if today:
        state.opening = str(today["open_equity"])
    opening = dec(state.opening)
    if opening <= 0:
        raise ValueError("missing baseline")
    if equity <= opening * D(".985") and now >= state.pause_until:
        state.pause_until = now + 21600
    if now >= GUARD and fills < 12:
        state.guard_active = True
    if fills >= 14:
        state.guard_active = False
    return state.pause_until > now


def shock(p, book):
    prices = [x for x in (p.mark, book.bid if book else None) if x is not None]
    if not prices:
        return False
    bid = min(prices)
    if p.tier == 1:
        return bid <= D(".88")
    return bid <= p.entry - D(".12") or bid < p.entry * D(".86") or bid < D(".76")


def stop(p, book, tick):
    bid = book.bid if book else p.mark
    price = floor_to(bid, tick) if bid and tick else ZERO
    return Intent(p.symbol, "sell", p.qty, price or None, "stop")


def rotate(p, book, meta, now, candidates, ledger):
    if (not book or not book.fresh(now) or book.bid < D(".996")
            or meta.get("end", 0) <= now + 86400 or not meta.get("tick")):
        return None
    daily = (1 - book.bid) / book.bid * 86400 / (meta["end"] - now)
    if not any(c.tier == p.tier and c.daily > daily and c.symbol not in ledger.symbols
               and not ledger.events.intersection(c.groups) for c in candidates):
        return None
    tick = dec(meta["tick"])
    px = floor_to(min(D(".998"), book.ask), tick)
    if px > book.bid and px >= D(".997"):
        return Intent(p.symbol, "sell", p.qty, px, "rotate")
    return None
