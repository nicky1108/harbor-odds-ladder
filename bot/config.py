"""Contest constants, numeric conventions and the sole runtime credential reader."""

from dataclasses import dataclass
from datetime import datetime, UTC
from decimal import Decimal as D, InvalidOperation
import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).resolve().parents[1]
SLUG = "predicted-predictions-week-01"
START = "2026-12-26T23:47:00Z"
END = "2027-01-02T23:47:00Z"
GENESIS = "2026-12-26T18:30:00Z"
TAG = re.compile(r"mf1\.([0-9a-f]{8})\.([1-9][0-9]*)")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_]*_(YES|NO)\.POLYMARKET")
HANDLE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
CLASS = "prediction"
RISK_SECONDS = 30
REVIEW_SECONDS = 120
SCAN_SECONDS = 900
STALE_SECONDS = 90
ORDER_TTL = 1200
MAX_REQUOTES = 3
MAX_ORDERS = 30
RESERVE = D(".18")
CLUSTER = D(".06")
RISKY_CLUSTER = D(".035")
ZERO = D(0)


def epoch(iso: str) -> int:
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        raise ValueError("UTC offset required")
    return int(dt.timestamp())


def utc(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


OPEN = epoch(START)
CLOSE = epoch(END)
LATEST = epoch("2027-01-02T14:00:00Z")
GUARD = epoch("2026-12-30T12:00:00Z")
FINALE = epoch("2027-01-01T12:00:00Z")


@dataclass(frozen=True)
class Tier:
    min_ask: D
    min_bid: D
    spread: D
    single: D
    total: D


TIERS = {
    1: Tier(D(".975"), D(".970"), D(".006"), D(".045"), D(".50")),
    2: Tier(D(".930"), D(".920"), D(".015"), D(".025"), D(".28")),
    3: Tier(D(".890"), D(".880"), D(".015"), D(".015"), D(".10")),
}


def dec(value) -> D:
    try:
        x = D(str(value))
    except InvalidOperation:
        raise ValueError("invalid decimal") from None
    if not x.is_finite() or abs(x.as_tuple().exponent) > 40 or abs(x.adjusted()) > 40:
        raise ValueError("decimal out of range")
    return x


def floor_to(x: D, step: D) -> D:
    if step <= 0 or x < 0:
        raise ValueError("invalid step or amount")
    return (x // step) * step


def is_contract(asset_class, symbol) -> bool:
    return (asset_class == CLASS and isinstance(symbol, str) and len(symbol) <= 64
            and SYMBOL.fullmatch(symbol) is not None)


def outside(path: Path) -> Path:
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("expected absolute non-symlink path")
    resolved = path.resolve()
    if resolved.is_relative_to(ROOT) or resolved != path:
        raise ValueError("use canonical paths outside the repository")
    return resolved


def read_key(path: Path) -> str:
    """Read just one key, never a shell fragment or a process variable."""
    path = outside(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as src:
        st = os.fstat(src.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) not in (0o400, 0o600)
                or st.st_size > 4096):
            raise ValueError("expected private key file (0400 or 0600)")
        raw = src.read(4097).rstrip(b"\r\n")
    if not re.fullmatch(rb"[A-Za-z0-9._-]{8,4096}", raw):
        raise ValueError("expected a single key")
    return raw.decode("ascii")
