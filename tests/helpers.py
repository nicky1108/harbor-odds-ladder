from decimal import Decimal as D
from pathlib import Path
import tempfile

from bot.broker import Broker
from bot.config import OPEN, utc
from bot.polymarket import Book, Market, contract_symbol
from bot.state import Store
from bot.universe import Instrument, candidate

NOW = OPEN + 86400


def pick(slug="snow", ask=".990", bid=".988", side="NO", token="42", event=None,
         group="", end=NOW + 100000, tick=".001", volume=20000, now=NOW, step="1"):
    symbol = contract_symbol(slug, side, token)
    inst = Instrument(symbol, D(tick), D(step), D("5"))
    market = Market(symbol, token, slug, event or slug, group, end, D(volume))
    b = Book(D(bid), D(ask), D("1000"), D("500"), D("300"), now, tick=D(tick))
    return candidate(market, inst, b, now)


def book_row(c):
    return {"asset_id": c.market.token, "bids": [{"price": str(c.book.bid), "size": "1000"}],
            "asks": [{"price": str(c.book.ask), "size": "1000"}], "timestamp": str(c.book.at * 1000)}


def scratch(test):
    tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name)


class Clock:
    def __init__(self, now=NOW):
        self.now = now
        self.waits = []

    def __call__(self):
        return self.now

    def sleep(self, n):
        self.waits.append(n)
        self.now += n


class Venue:
    def __init__(self, clock):
        self.clock = clock
        self.rows = {}
        self.positions = []
        self.writes = []
        self.buys = []
        self.reads = []
        self.instrument_rows = []
        self.equity = "100000"
        self.cash = None
        self.fills = 0
        self.agent = dict(id="agent", status="active")
        self.cancel_pending = False
        self.on_post = None

    def read(self, path):
        self.reads.append(path)
        if path == "/v1/account":
            return dict(equity=self.equity, cash=self.cash if self.cash is not None else self.equity,
                        agent_id="agent")
        if path.startswith("/v1/instruments"):
            return dict(items=self.instrument_rows)
        if path.startswith("/v1/positions"):
            return dict(items=[r.copy() for r in self.positions])
        if "/window?" in path:
            return dict(agent=self.agent, asset_class="prediction",
                        gates=dict(window_fills=self.fills, orders_accepted=len(self.buys),
                                   tagged_orders=len(self.buys), liquidations=0,
                                   pre_window_fills=0, out_of_class_fills=0),
                        splits=[{"day": utc(self.clock())[:10], "open_equity": "100000",
                                 "close_equity": self.equity, "return": "0", "rf": "0"}])
        if path.startswith("/v1/orders?"):
            rows = list(self.rows.values())
            if "status=open" in path:
                rows = [r for r in rows if r["status"] in ("accepted", "partially_filled")]
            if "client_order_id=" in path:
                rows = [r for r in rows if r["client_order_id"] == path.split("=")[1]]
            return dict(items=[r.copy() for r in rows])
        raise AssertionError(path)

    def request(self, method, path, body=None):
        self.writes.append((method, path, body))
        if method == "DELETE":
            row = self.rows[path.rsplit("/", 1)[-1]]
            if not self.cancel_pending:
                row["status"] = "canceled"
            return {}
        if (method, path) != ("POST", "/v1/orders"):
            raise AssertionError(path)
        self.buys.append(body)
        oid = f"ord_{len(self.buys)}"
        row = dict(body, id=oid, status="accepted", filled_qty="0", accepted_at=utc(self.clock()))
        self.rows[oid] = row
        if self.on_post:
            self.on_post(row)
        return {"order": row.copy()}


def setup_broker(test):
    clock = Clock()
    api = Venue(clock)
    store = Store(scratch(test), "agent")
    return Broker(api, store, "1234abcd", clock, clock.sleep)
