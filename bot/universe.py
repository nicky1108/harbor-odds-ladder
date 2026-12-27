"""Trade eligibility and overlapping event, negative-risk and subject limits."""

from dataclasses import dataclass
from decimal import Decimal as D
import re

from .config import LATEST, TIERS, dec, floor_to, is_contract
from .polymarket import Book, Market


@dataclass(frozen=True)
class Instrument:
    symbol: str
    tick: D
    step: D
    minimum: D

    @classmethod
    def parse(cls, row):
        if not (is_contract(row.get("asset_class"), row.get("symbol"))
                and row.get("tradable") is True and row.get("close_only") is False
                and row.get("resolution_status") == "open"):
            return None
        obj = cls(row["symbol"], dec(row["price_increment"]),
                  dec(row["qty_increment"]), dec(row["min_qty"]))
        if 0 < obj.tick < 1 and obj.step > 0 and obj.minimum > 0:
            return obj
        return None


TOPICS = {
    "CUBA": r"cuba|cuban",
    "IRAN_ISRAEL": r"iran|iranian|israel|israeli|tehran",
    "RUSSIA_UKRAINE": r"russia|russian|ukraine|ukrainian|kyiv|putin",
    "AI_MODEL_2026": r"openai|chatgpt|gpt|gemini|anthropic|claude|ai model|deepseek",
    "FED_RATE": r"fed|fomc|federal reserve|powell",
    "VENEZUELA": r"venezuela|venezuelan|maduro",
}
BTC_GROUPS = {"BTC_UP", "BTC_DOWN"}


def market_words(*slugs):
    return re.sub("[^a-z0-9]+", " ", " ".join(slugs).lower()).strip()


def btc_directions(symbol, words):
    down = bool(re.search(r"\b(?:below|under|dip|down|fall|drop|lower|less)\b", words))
    up = bool(re.search(r"\b(?:above|over|up|exceed|higher|rise|reach)\b", words))
    if up == down:
        return BTC_GROUPS
    if symbol.endswith("_NO.POLYMARKET"):
        down = not down
    return {"BTC_DOWN" if down else "BTC_UP"}


def refresh_btc_groups(metadata):
    """Reclassify saved BTC exposure from the original slugs, even after delisting."""
    for symbol, meta in metadata.items():
        groups = set(meta.get("groups", ()))
        if groups.isdisjoint(BTC_GROUPS):
            continue
        slugs = [g.split(":", 1)[1] for g in groups if g.startswith(("market:", "series:"))]
        directions = btc_directions(symbol, market_words(*slugs))
        meta["groups"] = tuple(sorted((groups - BTC_GROUPS) | directions))


def clusters(m: Market) -> tuple[str, ...]:
    groups = {"event:" + m.event, "market:" + m.slug}
    if m.group:
        groups.add("risk:" + m.group)
    words = market_words(m.slug, m.event_slug)
    for topic, pattern in TOPICS.items():
        if re.search(r"\b(?:" + pattern + r")\b", words):
            groups.add(topic)
    if re.search(r"\b(?:btc|bitcoin)\b", words):
        groups.update(btc_directions(m.symbol, words))
    if m.event_slug:
        groups.add("series:" + m.event_slug.lower())
    # Same game with separate moneyline, spread and total markets.
    game = re.search(r"\b((?:nba|nhl|mlb|nfl|epl|soccer|ncaa\w*) \w+ \w+ 20\d\d \d\d \d\d)\b", words)
    if game:
        groups.add("game:" + game[1])
    return tuple(sorted(groups))


def maker_price(bid: D, ask: D, tick: D) -> D:
    if not 0 < tick <= ask - bid or not 0 < bid < ask < 1:
        raise ValueError("crossed or too narrow")
    steps = (ask - bid) // tick
    if steps >= 4:
        raw = bid + (steps // 2) * tick
    elif steps >= 2:
        raw = ask - tick
    else:
        raw = bid
    px = floor_to(raw, tick)
    if not 0 < px <= ask - tick:
        raise ValueError("unsafe maker price")
    return px


@dataclass(frozen=True)
class Candidate:
    market: Market
    instrument: Instrument
    book: Book
    tier: int
    groups: tuple[str, ...]
    price: D
    daily: D

    @property
    def symbol(self):
        return self.market.symbol


def candidate(m, inst, b, now, min_volume=15000):
    if (not inst or inst.symbol != m.symbol or not b or not b.fresh(now)
            or not now + 7200 <= m.end <= LATEST or b.ask > D(".995")
            or m.volume < min_volume or b.bid_depth < 500 or b.ask_depth < 200):
        return None
    tier = next((i for i, t in TIERS.items() if b.ask >= t.min_ask), None)
    if tier is None or tier == 3 and m.end - now > 48 * 3600:
        return None
    t = TIERS[tier]
    if b.bid < t.min_bid or b.ask - b.bid > t.spread or b.ask - b.bid < inst.tick:
        return None
    price = maker_price(b.bid, b.ask, inst.tick)
    carry = (1 - price) / price
    daily = carry * 86400 / (m.end - now)
    if carry < D(".0035") or daily < D(".0012"):
        return None
    return Candidate(m, inst, b, tier, clusters(m), price, daily)


def select(markets, instruments, books, now):
    strict, reserve = [], []
    for m in markets.values():
        c = candidate(m, instruments.get(m.symbol), books.get(m.token), now, 5000)
        if c and m.volume >= 15000:
            strict.append(c)
        elif c and c.tier == 1:
            reserve.append(c)
    if len({c.market.event for c in strict}) < 12:
        strict.extend(reserve)
    return strict
