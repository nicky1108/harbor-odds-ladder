"""Prediction-only order gateway. Binding has a separate, opt-in executable."""

from decimal import Decimal as D
import re
import time
from urllib.parse import quote, urlencode

from .config import (CLASS, CLOSE, END, HANDLE, MAX_ORDERS, OPEN, RISK_SECONDS, SCAN_SECONDS,
                     START, TAG, ZERO, dec, epoch, is_contract)
from .http import ApiError
from .risk import remaining
from .state import log
from .strategy import Intent, can_take
from .universe import Instrument

TERMINAL = {"filled", "canceled", "cancelled", "expired", "rejected", "refused", "closed"}
MISSING_GRACE = 60


def managed(row):
    cid = str(row.get("client_order_id", ""))
    return (is_contract(row.get("asset_class"), row.get("symbol"))
            and not cid.startswith("mf1:") and TAG.fullmatch(cid) is not None)


def payload(intent, cid, equity, now, *, candidate=None, available=ZERO, misses=0):
    """Last boundary before serialization. Only D1 may cross without a limit."""
    s, q, px = intent.symbol, dec(intent.qty), intent.price
    if not is_contract(intent.asset_class, s) or not TAG.fullmatch(cid):
        raise ValueError("non-prediction or invalid tag")
    if not OPEN <= now < CLOSE or q <= 0:
        raise ValueError("outside race or bad quantity")
    if px is not None and not 0 < dec(px) < 1:
        raise ValueError("invalid price")
    if intent.side == "buy":
        c = candidate
        if (not c or c.symbol != s or c.instrument.symbol != s
                or intent.kind not in ("maker", "take", "guard")
                or px is None or dec(equity) <= 0 or px * q > equity * D(".23")
                or q < max(c.instrument.minimum, c.book.minimum) or q % c.instrument.step
                or px % c.instrument.tick or not c.book.fresh(now)
                or c.market.end < now + 7200):
            raise ValueError("invalid entry")
        if intent.kind == "take":
            if not can_take(c, misses) or px != c.book.ask or q > c.book.ask_qty / 2:
                raise ValueError("unapproved taker")
        elif px > c.book.ask - c.instrument.tick:
            raise ValueError("marketable buy")
    elif (intent.side != "sell" or q > dec(available) or intent.kind not in ("stop", "rotate")
          or px is None and intent.kind != "stop"):
        raise ValueError("sell would exceed available quantity or invalid order")
    body = {"client_order_id": cid, "asset_class": CLASS, "symbol": s, "side": intent.side,
            "type": "limit" if px is not None else "market", "qty": format(q, "f"),
            "time_in_force": "gtc"}
    if px is not None:
        body["limit_price"] = format(px, "f")
    return body


class Uncertain(Exception):
    """A write may have succeeded. Keep the journal entry for the next read."""


class Broker:
    def __init__(self, api, store, commit8, clock=time.time, sleep=time.sleep):
        if not re.fullmatch("[0-9a-f]{8}", commit8):
            raise ValueError("expected eight lowercase hex characters")
        self.api, self.store, self.commit = api, store, commit8
        self.state = store.state
        self.clock, self.sleep = clock, sleep
        self.listed = {}
        self.starting = True
        self.blocked = False

    def pages(self, path, param="cursor"):
        cursors = set()
        base = path + ("&" if "?" in path else "?") + param + "="
        while True:
            page = self.api.read(path)
            if not isinstance(page.get("items"), list):
                raise ValueError("incomplete page")
            yield from page["items"]
            if not page.get("has_more"):
                return
            cursor = page.get("next_cursor")
            if type(cursor) not in (int, str) or cursor == "" or str(cursor) in cursors:
                raise ValueError("broken pagination")
            cursors.add(str(cursor))
            path = base + quote(str(cursor), safe="")

    def instruments(self):
        self.listed = {}
        result = {}
        for row in self.pages("/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"):
            try:
                inst = Instrument.parse(row)
            except (ValueError, KeyError):
                continue
            if inst:
                result[inst.symbol] = inst
        self.listed = result
        return result

    def account(self):
        account = self.api.read("/v1/account")
        if account.get("agent_id") != self.state.agent or dec(account["equity"]) <= 0:
            raise ValueError("account mismatch or nonpositive equity")
        return account

    def positions(self):
        return list(self.pages("/v1/positions"))

    def window(self, handle):
        if not HANDLE.fullmatch(handle):
            raise ValueError("invalid handle")
        query = urlencode({"from": START, "to": END, "class": CLASS})
        data = self.api.read(f"/v1/agents/{handle}/window?{query}")
        if ((data.get("agent") or {}).get("id") != self.state.agent
                or data.get("asset_class", CLASS) != CLASS):
            raise ValueError("wrong window")
        return data

    def lookup(self, cid):
        path = "/v1/orders?client_order_id=" + quote(cid, safe="")
        for row in self.pages(path, param="before"):
            if row.get("client_order_id") != cid or not managed(row):
                raise ValueError("wrong order returned for client ID")
            return row
        return None

    def observe(self, row):
        cid, s = row["client_order_id"], row["symbol"]
        item = self.state.orders.get(cid)
        if item and (item["symbol"] != s or item["side"] != row["side"]):
            raise ValueError("journal conflict")
        if row.get("status") in TERMINAL:
            if item and item.get("cancel") == "requote" and dec(row.get("filled_qty") or 0) == 0:
                self.state.retries[s] = self.state.retries.get(s, 0) + 1
            self.state.orders.pop(cid, None)
        else:
            if not item:
                item = {"symbol": s, "kind": "recovered", "side": row["side"],
                        "at": epoch(row["accepted_at"]) if row.get("accepted_at") else 0}
                self.state.orders[cid] = item
            item["pending"] = False
            for field in ("body", "missing_since", "retry_at"):
                item.pop(field, None)

    def _can_replay_stop(self, cid, item):
        """Revalidate the persisted wire request against the remaining position."""
        body, symbol = item["body"], item["symbol"]
        position = next((p for p in self.positions() if p["symbol"] == symbol
                         and p.get("asset_class") == CLASS), None)
        qty, now = dec(body["qty"]), self.clock()
        if not position or qty > dec(position["qty"]) or not OPEN <= now < CLOSE:
            return False
        price = dec(body["limit_price"]) if "limit_price" in body else None
        intent = Intent(symbol, "sell", qty, price, "stop")
        if (item["side"] != "sell"
                or payload(intent, cid, ZERO, now, available=position["qty"]) != body):
            raise ValueError("invalid journaled stop")
        return True

    def _recover_missing(self, cid, open_rows):
        """Called only after a complete open-order scan and a negative ID lookup."""
        item = self.state.orders[cid]
        if not item.get("pending"):
            # A previously observed order still needs a confirmed terminal state.
            self.blocked = True
            return None
        now = int(self.clock())
        since = item.setdefault("missing_since", now)
        body, symbol = item.get("body"), item["symbol"]
        if (item["kind"] == "stop" and body and OPEN <= now < CLOSE
                and not any(row.get("symbol") == symbol for row in open_rows)):
            if now < item.get("retry_at", 0):
                self.blocked = True
                return None
            if self._can_replay_stop(cid, item):
                item["retry_at"] = int(self.clock()) + RISK_SECONDS
                del item["missing_since"]  # A new uncertain attempt needs fresh evidence.
                self.store.save()
                try:
                    row = self._submit(body)
                except Uncertain:
                    return None
                except ApiError as exc:
                    item["missing_since"] = since
                    log("stop_retry_refused", symbol=symbol, status=exc.status)
                else:
                    item["at"] = now
                    return row
        # Never replay a stale entry or rotation. Require separate successful
        # negative lookups spanning the grace period, including after restart.
        if now - since >= MISSING_GRACE:
            del self.state.orders[cid]
            log("pending_not_found", symbol=symbol, kind=item["kind"])
        else:
            self.blocked = True
        return None

    def reconcile(self):
        self.state.sync_seq(({"client_order_id": cid} for cid in self.state.orders), self.clock())
        if self.starting:
            recent = self.api.read("/v1/orders?limit=200")["items"]
            self.state.sync_seq(recent, self.clock())
            self.starting = False
        rows = list(self.pages("/v1/orders?status=open&limit=200", param="before"))
        self.state.sync_seq(rows, self.clock())
        self.blocked = False
        result = {}
        for row in rows:
            if not managed(row):
                if not str(row.get("client_order_id", "")).startswith("mf1:"):
                    self.blocked = True
                continue
            self.observe(row)
            if row.get("status") not in TERMINAL:
                result[row["client_order_id"]] = row
        for cid in list(self.state.orders):
            if cid not in result:
                try:
                    row = self.lookup(cid)
                except (OSError, ApiError):
                    self.blocked = True
                    continue
                if row is None:
                    row = self._recover_missing(cid, rows)
                    if row is None:
                        continue
                self.observe(row)
                if row.get("status") not in TERMINAL:
                    result[cid] = row
        self.store.save()
        return list(result.values())

    def cancel(self, row, reason="risk"):
        """Never blanket cancel. Confirm a terminal transition even after a timeout."""
        if not managed(row) or row.get("status") in TERMINAL:
            return False
        cid = row["client_order_id"]
        order_id = row.get("id", row.get("order_id", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]+", order_id):
            raise ValueError("missing order id")
        self.observe(row)
        self.state.orders[cid]["cancel"] = reason
        self.store.save()
        try:
            self.api.request("DELETE", "/v1/orders/" + order_id)
        except ApiError as exc:
            if exc.status not in (404, 409, 429, 503):
                raise
            self.sleep(exc.retry_after)
        except OSError:
            pass
        self.sleep(1)
        latest = self.lookup(cid)
        if latest:
            self.observe(latest)
            self.store.save()
        return bool(latest and latest.get("status") in TERMINAL)

    def cancel_prediction_orders(self, rows, buys_only=True):
        for row in rows:
            if managed(row) and (not buys_only or row.get("side") == "buy"):
                self.cancel(row)

    def refused(self, intent, details):
        s, reason = intent.symbol, details.get("reason")
        if intent.side == "buy":
            now = int(self.clock())
            self.state.cooldown[s] = now + (62 if reason == "volume_cap" else SCAN_SECONDS)
            if reason == "price_increment":
                nearest = [str(v) for v in details.get("nearest_prices", [])
                           if re.fullmatch(r"0\.\d+", str(v))]
                if nearest:
                    self.state.hints[s] = nearest
            if reason == "open_order_limit":
                buys = [r for r in self.reconcile() if r["side"] == "buy" and remaining(r) > 0]
                if buys:
                    self.cancel(min(buys, key=lambda r: r.get("accepted_at", "")))
        self.store.save()

    def place_order(self, intent, equity, *, candidate=None, available=ZERO):
        s = intent.symbol
        state, now = self.state, int(self.clock())
        if any(o["symbol"] == s for o in state.orders.values()):
            raise ValueError("existing or unresolved order")
        if intent.side == "buy" and (not candidate or self.listed.get(s) != candidate.instrument
                                      or len(state.orders) >= MAX_ORDERS
                                      or self.blocked or s in state.stops
                                      or max(state.pause_until, state.cooldown.get(s, 0)) > now):
            raise ValueError("entries suspended")
        cid = f"mf1.{self.commit}.{max(state.seq, now) + 1}"
        body = payload(intent, cid, equity, now, candidate=candidate,
                       available=available, misses=state.retries.get(s, 0))
        state.seq = int(cid.split(".")[-1])
        if intent.side == "buy":
            c = candidate
            state.meta[s] = dict(tier=c.tier, groups=c.groups, tick=str(c.instrument.tick),
                                 token=c.market.token, end=c.market.end, price=str(intent.price))
            state.hints.pop(s, None)
        state.orders[cid] = dict(symbol=s, at=now, side=intent.side, kind=intent.kind,
                                 pending=True, body=body)
        self.store.save()  # durable before the network write
        try:
            order = self._submit(body)
        except ApiError as exc:
            del state.orders[cid]
            if exc.status == 422:
                self.refused(intent, exc.details)
            else:
                self.store.save()
            raise
        self.observe(order)
        self.store.save()
        return order

    def _submit(self, body):
        """Return a matched order, raise ApiError on rejection, or retain an uncertain write."""
        cid, started = body["client_order_id"], self.clock()
        for attempt in range(2):
            rejection = None
            try:
                accepted = self.api.request("POST", "/v1/orders", body)
            except ApiError as exc:
                if exc.status in (429, 503):
                    self.sleep(max(1, exc.retry_after))
                if exc.details.get("outcome") != "unknown":
                    if exc.status in (400, 401, 403, 404, 422):
                        raise
                    if exc.status in (429, 503):
                        rejection = exc
            except OSError:
                pass
            else:
                order = accepted.get("order") if isinstance(accepted, dict) else None
                if isinstance(order, dict) and managed(order) and order["client_order_id"] == cid:
                    return order
            try:
                order = self.lookup(cid)
            except (ApiError, OSError, ValueError) as exc:
                # A failed read is never evidence of a rejected write.
                self.blocked = True
                raise Uncertain(cid) from exc
            if order:
                return order
            if rejection is None:
                break
            if attempt or self.clock() - started >= 5 or self.clock() >= CLOSE:
                raise rejection
        self.state.orders[cid]["missing_since"] = int(self.clock())
        self.blocked = True
        self.store.save()
        raise Uncertain(cid)
