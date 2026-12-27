"""Local execution only. The sandbox never imports this module."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import time

from .broker import Broker, Uncertain
from .config import (CLOSE, FINALE, MAX_ORDERS, OPEN, ORDER_TTL, REVIEW_SECONDS, RISK_SECONDS,
                     ROOT, SCAN_SECONDS, SLUG, dec, outside, read_key, utc)
from .http import ApiError, BOARD, VENUE, Http
from .mppm import score
from .polymarket import Feed
from .risk import controls, exposure, holdings, rotate, shock, stop
from .state import Store, lock, log
from .strategy import mode_at, permits, plan
from .universe import Instrument, clusters, refresh_btc_groups, select

DATA_ERRORS = (OSError, ApiError, AttributeError, KeyError, TypeError, ValueError, ArithmeticError)


def thresholds(board, own):
    """Estimate place from valid public scores, counting exact ties conservatively."""
    scores = []
    for row in board.get("rows", board.get("entries", [])):
        if not isinstance(row, dict):
            continue
        values = row.get("scores", row.get("values", row.get("metrics", row)))
        if isinstance(values, list):
            if len(values) < 7:
                continue
            value, valid = values[0], values[6]
        elif isinstance(values, dict):
            valid = values.get("valid", row.get("valid", 1))
            value = values.get("mppm_gamma10", row.get("score"))
        else:
            continue
        try:
            if valid is True or dec(valid) == 1:
                scores.append(float(dec(value)))
        except ValueError:
            continue
    scores.sort(reverse=True)
    if len(scores) < 25 or own is None:
        return None, None, None
    return 1 + sum(x >= own for x in scores), scores[9], scores[24]


class Engine:
    def __init__(self, broker, feed, handle, board=None, pool=None):
        self.broker, self.feed, self.handle = broker, feed, handle
        self.board = board or Http(BOARD)
        self.state = broker.state
        refresh_btc_groups(self.state.meta)
        self.scan_due = self.review_due = self.board_due = 0
        self.markets, self.instruments = {}, {}
        self.rank = self.top10 = self.top25 = None
        self.pool, self.discovery = pool, None
        self.discovery_start = 0

    def now(self):
        return int(self.broker.clock())

    def positions(self):
        return holdings(self.broker.positions(), self.state, self.now())

    def protect(self, positions, orders, books, equity):
        """Cancel conflicting orders first, then re-read actual quantities after each wait."""
        b, state = self.broker, self.state
        for s, original in positions.items():
            meta = state.meta[s]
            book = books.get(meta.get("token"))
            if not shock(original, book) and s not in state.stops:
                continue
            state.stops.setdefault(s, self.now())
            b.store.save()
            if self.now() >= CLOSE:
                return
            current = original
            conflicts = [r for r in orders if r["symbol"] == s]
            market_exit = False
            for row in conflicts:
                info = state.orders.get(row["client_order_id"], {})
                if info.get("kind") == "stop":
                    if row["type"] == "market" or self.now() < info["at"] + 3:
                        break
                    market_exit = True
                if not b.cancel(row):
                    break
            else:
                if conflicts:
                    current = self.positions().get(s)
                if not current or any(o["symbol"] == s for o in state.orders.values()):
                    continue
                intent = stop(current, book, dec(meta.get("tick", 0)))
                if market_exit or self.now() >= CLOSE - 5:
                    intent = replace(intent, price=None)
                try:
                    try:
                        placed = b.place_order(intent, equity, available=current.qty)
                    except ApiError as exc:
                        # A changed tick can invalidate the stored limit on a close-only
                        # contract. A definite refusal reserves no quantity.
                        if (exc.status != 422 or exc.details.get("reason") != "price_increment"
                                or intent.price is None):
                            raise
                        residual = self.positions().get(s)
                        if residual and self.now() < CLOSE:
                            b.place_order(replace(intent, price=None, qty=residual.qty),
                                          equity, available=residual.qty)
                        continue
                    log("stop", symbol=s, qty=current.qty, price=intent.price)
                    if intent.price is None or placed.get("status") == "filled":
                        continue
                    b.sleep(3)
                    latest = b.lookup(placed["client_order_id"])
                    if latest is None:
                        continue
                    b.observe(latest)
                    if latest["client_order_id"] in state.orders and not b.cancel(latest):
                        continue
                    residual = self.positions().get(s)
                    if residual and self.now() < CLOSE:
                        b.place_order(replace(intent, price=None, qty=residual.qty),
                                      equity, available=residual.qty)
                except (ApiError, Uncertain) as exc:
                    log("stop_pending", symbol=s, reason=type(exc).__name__)

    def ranking(self, now, mppm):
        if now >= FINALE and now >= self.board_due:
            try:
                board = self.board.read(f"/api/competitions/{SLUG}/leaderboard?rows=all")
                self.rank, self.top10, self.top25 = thresholds(board, mppm)
                self.board_due = now + SCAN_SECONDS
            except DATA_ERRORS:
                self.rank = self.top10 = self.top25 = None
                self.board_due = now + REVIEW_SECONDS
                log("board_unavailable")

    def review(self, rows, candidates, mode, now):
        valid = {c.symbol: c for c in candidates}
        for row in rows:
            cid, s = row["client_order_id"], row["symbol"]
            item = self.state.orders.get(cid)
            if not item:
                continue
            age = now - item["at"]
            if row["side"] == "sell":
                if item["kind"] != "stop" and age >= ORDER_TTL:
                    self.broker.cancel(row)
                continue
            c = valid.get(s)
            if (not c or not permits(mode, c.tier, c.book.ask) or s in self.state.stops
                    or self.state.meta.get(s, {}).get("tier") != c.tier):
                self.broker.cancel(row)
            elif (age >= ORDER_TTL
                  or c.book.bid - dec(row["limit_price"]) > 2 * c.instrument.tick):
                self.broker.cancel(row, "requote")

    def scan(self, now, full):
        # Discover in the background so ten slow Gamma pages don't suspend D1.
        if full and self.pool:
            if self.discovery is None:
                self.discovery = self.pool.submit(self.feed.markets, None, now)
                self.discovery_start = now
            if not self.discovery.done():
                return None
            future, self.discovery = self.discovery, None
            discovered = future.result()
        self.instruments = self.broker.instruments()
        if full:
            if self.pool:
                self.markets = {s: m for s, m in discovered.items() if s in self.instruments}
            else:
                self.markets = self.feed.markets(self.instruments, now)
        books = self.feed.books(m.token for m in self.markets.values())
        if self.markets and not books:
            raise ValueError("no fresh candidate books")
        if full:
            self.scan_due = now + SCAN_SECONDS
        return select(self.markets, self.instruments, books, self.now())

    def restore_metadata(self, positions):
        # Rebuild lost classifications only with an unambiguous listed market.
        for s, p in positions.items():
            meta = self.state.meta[s]
            if "groups" in meta or s not in self.instruments or s not in self.markets:
                continue
            m = self.markets[s]
            tier = 1 if p.entry >= D(".975") else 2 if p.entry >= D(".93") else 3
            meta.update(tier=tier, token=m.token, tick=str(self.instruments[s].tick),
                        end=m.end, groups=clusters(m))

    def deploy(self, candidates, books, mode, fills, full):
        b = self.broker
        # Cancellations, fills, and resolutions may all have happened during a scan.
        orders = b.reconcile()
        positions, account = self.positions(), b.account()
        if b.blocked:
            return
        self.restore_metadata(positions)
        try:
            ledger = exposure(account, positions, orders, self.state)
        except (KeyError, ValueError):
            log("unclassified_exposure")
            return
        if controls(self.state, self.now(), ledger.equity, [], fills):
            b.cancel_prediction_orders(orders)
            return
        if ledger.excess_buys:
            b.cancel_prediction_orders(ledger.excess_buys)
            return
        if full:
            for s, p in positions.items():
                if (s in self.state.stops or any(r["symbol"] == s for r in orders)
                        or ledger.count >= MAX_ORDERS):
                    continue
                meta = self.state.meta[s]
                book = books.get(meta.get("token"))
                if book and book.fresh(self.now()):
                    exit_order = rotate(p, book, meta, self.now(), candidates, ledger)
                    if exit_order:
                        try:
                            b.place_order(exit_order, ledger.equity, available=p.qty)
                        except ApiError as exc:
                            log("rotation_refused", symbol=s, status=exc.status)
                            if exc.status != 422:
                                return
                            continue
                        except Uncertain:
                            log("rotation_pending", symbol=s)
                            return
                        ledger.count += 1
        if not full:
            candidates = [c for c in candidates if c.symbol in self.state.retries]
        for c, order in plan(candidates, ledger, self.state, self.now(), mode, fills):
            if b.blocked or self.now() >= CLOSE - 60:
                break
            if not c.book.fresh(self.now()) or c.market.end < self.now() + 7200:
                continue
            try:
                accepted = b.place_order(order, ledger.equity, candidate=c)
                log("accepted", symbol=c.symbol, kind=order.kind, tier=c.tier,
                    cid=accepted["client_order_id"], qty=order.qty, price=order.price)
            except ApiError as exc:
                log("refused", symbol=c.symbol, status=exc.status)
                if exc.status != 422 or exc.details.get("reason") == "open_order_limit":
                    break
            except Uncertain:
                log("await_reconciliation", symbol=c.symbol)
                break

    def cycle(self):
        b, state, now = self.broker, self.state, self.now()
        if not OPEN <= now < CLOSE:
            return
        account = b.account()
        equity = dec(account["equity"])
        orders = b.reconcile()
        positions = self.positions()
        if now >= CLOSE - 60:
            closing = [r for r in orders if state.orders[r["client_order_id"]]["kind"] != "stop"]
            b.cancel_prediction_orders(closing, buys_only=False)
            orders = b.reconcile()
            positions = self.positions()
        tokens = {state.meta[s]["token"] for s in positions if state.meta[s].get("token")}
        try:
            books = self.feed.books(tokens) if tokens else {}
            healthy = tokens.issubset(books)
        except DATA_ERRORS:
            books, healthy = {}, False
        self.protect(positions, orders, books, equity)
        if self.now() >= CLOSE - 60:
            b.store.save()
            return
        if any(s in state.stops for s in positions):
            orders = b.reconcile()
            positions = self.positions()
        try:
            window = b.window(self.handle)
            gates, splits = window["gates"], window["splits"]
            fills = int(gates["window_fills"])
            accepted, tagged = int(gates["orders_accepted"]), int(gates["tagged_orders"])
            ratio = tagged / accepted if accepted else None
            mppm = score(splits, int(gates["liquidations"]))
            paused = controls(state, now, equity, splits, fills)
            paused |= bool(int(gates["pre_window_fills"]) or int(gates["out_of_class_fills"])
                           or int(gates["liquidations"]) or window["agent"].get("status") != "active")
        except DATA_ERRORS:
            b.cancel_prediction_orders(orders)
            raise
        excess = []
        if not paused and any(row["side"] == "buy" for row in orders):
            try:
                excess = exposure(account, positions, orders, state).excess_buys
            except (KeyError, ValueError):
                paused = True
        if not paused:
            self.ranking(now, mppm)
        mode = mode_at(now, self.rank, fills)
        full = now >= self.scan_due
        if paused:
            b.store.save()
            b.cancel_prediction_orders(orders)
        elif excess:
            b.cancel_prediction_orders(excess)
        elif healthy and (full or now >= self.review_due):
            try:
                candidates = self.scan(now, full)
            except DATA_ERRORS as exc:
                log("scan_failed", reason=type(exc).__name__)
                healthy = False
            else:
                if candidates is not None:
                    self.review(orders, candidates, mode, self.now())
                    self.deploy(candidates, books, mode, fills, full)
                    self.review_due = now + REVIEW_SECONDS
        if self.discovery and now - self.discovery_start >= RISK_SECONDS:
            healthy = False
        if healthy and self.discovery is None:
            state.misses = 0
        elif not healthy:
            state.misses += 1
            if state.misses >= 3:
                b.cancel_prediction_orders(orders)
        summary = dict(equity=str(equity), open_orders=len(state.orders), fills=fills,
                       tagged_share=ratio, mppm=mppm, mode=mode, rank_estimate=self.rank,
                       tenth=self.top10, twenty_fifth=self.top25, paused=paused,
                       feed_failures=state.misses, blocked=b.blocked)
        b.store.heartbeat(self.now(), **summary)
        log("heartbeat", time=utc(now), **summary)


def public_scan():
    """Public price inspection alone cannot establish predicted.gg tradability."""
    feed, now = Feed(), int(time.time())
    markets = feed.markets(None, now)
    books = feed.books(m.token for m in markets.values())
    instruments = {}
    for m in markets.values():
        book = books.get(m.token)
        if book and book.tick and book.tick > 0:
            instruments[m.symbol] = Instrument(m.symbol, book.tick, D("1"), book.minimum or D(5))
    matches = select(markets, instruments, books, int(time.time()))
    log("public_only", markets=len(markets), candidates=len(matches), ticks="clob")
    for c in matches:
        log("indicative", symbol=c.symbol, tier=c.tier, clusters=c.groups, price=c.price,
            end=utc(c.market.end), conditional_daily_carry=c.daily)


def live(args):
    from bind import check_document, check_profile
    doc = check_document((ROOT / "PREDICTED.json").read_bytes())
    agent, handle = doc["receipt"]["agent_id"], doc["handle"]
    directory = outside(args.state_dir)
    with lock(directory), ThreadPoolExecutor(max_workers=1) as pool:
        api = Http(VENUE, read_key(args.key_file))
        check_profile(api.read("/v1/agents/" + handle), agent, handle)
        broker = Broker(api, Store(directory, agent), args.commit8)
        engine = Engine(broker, Feed(), handle, pool=None if args.once else pool)
        while OPEN <= time.time() < CLOSE:
            started = time.monotonic()
            try:
                engine.cycle()
            except DATA_ERRORS + (Uncertain,) as exc:
                broker.starting = True
                log("cycle_failed", reason=type(exc).__name__, status=getattr(exc, "status", None))
                if args.once:
                    raise
            if args.once:
                break
            time.sleep(max(1, RISK_SECONDS - (time.monotonic() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="enable paper orders")
    mode.add_argument("--dry-run", action="store_true", help="read public data only")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--commit8")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        if args.dry_run:
            public_scan()
        elif not (args.key_file and args.state_dir and args.commit8):
            parser.error("live requires --key-file --state-dir --commit8")
        elif not OPEN <= time.time() < CLOSE:
            parser.error("race not open")
        else:
            live(args)
    except DATA_ERRORS + (Uncertain,) as exc:
        log("startup_failed", reason=type(exc).__name__, status=getattr(exc, "status", None))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
