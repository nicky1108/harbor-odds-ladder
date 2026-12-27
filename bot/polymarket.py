"""Read Gamma metadata and batched CLOB depth. Never send a venue credential."""

from dataclasses import dataclass
from decimal import Decimal as D
import hashlib
import json
import re
import time

from .config import LATEST, STALE_SECONDS, dec, epoch
from .http import CLOB, GAMMA, Http


def contract_symbol(slug: str, side: str, token: str) -> str:
    name = re.sub("[^A-Z0-9]+", "_", slug.upper()).strip("_")
    if side not in ("YES", "NO") or not name:
        raise ValueError("invalid market")
    suffix = "_" + side + ".POLYMARKET"
    limit = 64 - len(suffix)
    if len(name) > limit:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest().upper()
        name = name[:limit - 9].rstrip("_") + "_" + digest[:8]
    return name + suffix


@dataclass(frozen=True)
class Market:
    symbol: str
    token: str
    slug: str
    event: str
    group: str
    end: int
    volume: D
    event_slug: str = ""


@dataclass(frozen=True)
class Book:
    bid: D
    ask: D | None
    bid_depth: D
    ask_depth: D
    ask_qty: D
    at: int
    minimum: D = D(0)
    tick: D | None = None

    def fresh(self, now):
        return (self.ask is not None and 0 < self.bid < self.ask < 1
                and -5 <= now - self.at <= STALE_SECONDS)


def parse_book(row, now, *, keep_bid=False):
    """Keep quiet or bid-only snapshots for D1 without making them fresh."""
    def levels(side):
        totals = {}
        for level in row[side]:
            px, qty = dec(level["price"]), dec(level["size"])
            if 0 < px < 1 and qty > 0:
                totals[px] = totals.get(px, D(0)) + qty
        return sorted(totals.items(), reverse=side == "bids")[:3]

    bids, asks = levels("bids"), levels("asks")
    if not bids:
        return None
    stamp = int(row.get("timestamp") or now)
    if stamp > 10**11:
        stamp //= 1000
    bid = bids[0][0]
    ask, ask_qty = asks[0] if asks else (None, D(0))
    if stamp > now + 5 or (ask is not None and bid >= ask):
        return None
    book = Book(bid, ask, sum(p * q for p, q in bids),
                sum((p * q for p, q in asks), D(0)), ask_qty, stamp,
                dec(row.get("min_order_size") or 0),
                dec(row["tick_size"]) if row.get("tick_size") else None)
    return book if keep_bid or book.fresh(now) else None


def sides(m):
    if (m.get("active") is False or m.get("closed") or m.get("acceptingOrders") is False):
        return
    key = "positionIds" if m.get("version") == "v2" else "clobTokenIds"
    tokens = m[key]
    if isinstance(tokens, str):
        tokens = json.loads(tokens)
    if not isinstance(tokens, list) or len(tokens) != 2 or tokens[0] == tokens[1]:
        return
    slug = m["slug"]
    event = (m.get("events") or [{}])[0]
    eid = m.get("event_id") or event.get("id") or event.get("slug") or slug
    group = (m.get("neg_risk_group_id") or m.get("negRiskMarketID")
             or event.get("negRiskMarketID") or "")
    for side, raw in zip(("YES", "NO"), tokens):
        token = str(raw)
        if token.isdigit():
            yield Market(contract_symbol(slug, side, token), token, slug, str(eid),
                         str(group), epoch(m["endDate"]), dec(m.get("volume24hr") or 0),
                         event.get("slug") or "")


class Feed:
    def __init__(self, gamma=None, clob=None, clock=time.time):
        self.gamma = gamma or Http(GAMMA)
        self.clob = clob or Http(CLOB)
        self.clock = clock

    def markets(self, listed, now):
        matches, ambiguous, by_token = {}, set(), {}
        for offset in range(0, 1000, 100):
            rows = self.gamma.read("/markets?active=true&closed=false&order=volume24hr"
                                   f"&ascending=false&limit=100&offset={offset}")
            if not isinstance(rows, list):
                raise ValueError("invalid Gamma page")
            for row in rows:
                try:
                    for m in sides(row):
                        previous = by_token.setdefault(m.token, m.symbol)
                        if previous != m.symbol:
                            ambiguous.update((m.symbol, previous))
                        if listed is not None and m.symbol not in listed:
                            continue
                        if m.symbol in matches and matches[m.symbol].token != m.token:
                            ambiguous.add(m.symbol)
                        if now + 7200 <= m.end <= LATEST and m.volume >= 5000:
                            matches[m.symbol] = m
                except (ValueError, KeyError, AttributeError, TypeError):
                    continue
            if len(rows) < 100:
                break
        return {s: m for s, m in matches.items() if s not in ambiguous}

    def books(self, tokens):
        """Return available bids. Entries and rotations must also check Book.fresh()."""
        tokens = list(dict.fromkeys(tokens))
        found = {}
        for i in range(0, len(tokens), 100):
            batch = tokens[i:i + 100]
            rows = self.clob.read("/books", [{"token_id": t} for t in batch])
            if not isinstance(rows, list):
                raise ValueError("invalid CLOB reply")
            # An empty array is valid during settlement. Ignore individual bad
            # records, but do not treat a list of errors as an empty market.
            has_book_row = False
            for row in rows:
                if (not isinstance(row, dict) or not row.get("asset_id")
                        or not isinstance(row.get("bids"), list)
                        or not isinstance(row.get("asks"), list)):
                    continue
                has_book_row = True
                token = str(row["asset_id"])
                if token not in batch:
                    continue
                try:
                    book = parse_book(row, int(self.clock()), keep_bid=True)
                except (TypeError, ValueError, KeyError):
                    continue
                if book:
                    found[token] = book
            if rows and not has_book_row:
                raise ValueError("invalid CLOB batch")
        return found
