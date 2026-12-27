"""Small fixed-origin HTTPS transport. No redirects, proxies or response body logs."""

from datetime import datetime, UTC
from email.utils import parsedate_to_datetime
from http.client import HTTPSConnection, HTTPException
import json
import time

from .receipt import canonical

VENUE = "api.predicted.gg"
GAMMA = "gamma-api.polymarket.com"
CLOB = "clob.polymarket.com"
BOARD = "make.fun"
MAX_BODY = 16 << 20


class ApiError(Exception):
    def __init__(self, status, details=None, retry_after=0):
        self.status = status
        self.details = details or {}
        self.retry_after = retry_after
        super().__init__(f"HTTP {status}")


def retry_seconds(header):
    try:
        return max(0, int(header))
    except (TypeError, ValueError):
        try:
            return max(0, (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


class Http:
    def __init__(self, host, key=None, sleep=time.sleep):
        if host not in {VENUE, GAMMA, CLOB, BOARD} or (key is not None and host != VENUE):
            raise ValueError("invalid origin")
        self._host, self._key, self.sleep = host, key, sleep

    def request(self, method, path, body=None):
        headers = {"Accept": "application/json", "User-Agent": "Week01Ladder/1.0"}
        if self._key is not None:
            headers["Authorization"] = "Bearer " + self._key
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = canonical(body)
        conn = HTTPSConnection(self._host, timeout=15)
        try:
            conn.request(method, path, body, headers)
            reply = conn.getresponse()
            raw = reply.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise OSError("oversize response")
            if not 200 <= reply.status < 300:
                info = {}
                try:
                    obj = json.loads(raw)
                    error = obj.get("error")
                    info = obj.get("details") or {}
                    if isinstance(error, dict):
                        info = error.get("details") or info
                except (AttributeError, ValueError):
                    pass
                raise ApiError(reply.status, info if isinstance(info, dict) else {},
                               retry_seconds(reply.getheader("Retry-After")))
            return json.loads(raw, parse_float=str) if raw else {}
        except (HTTPException, ValueError) as exc:
            raise OSError("invalid HTTP reply") from exc
        finally:
            conn.close()

    def read(self, path, body=None, attempts=3):
        # The only retriable POST reads public order books.
        if body is not None and (self._host, path) != (CLOB, "/books"):
            raise ValueError("non-idempotent request")
        for i in range(attempts):
            try:
                return self.request("GET" if body is None else "POST", path, body)
            except (OSError, ApiError) as exc:
                if i + 1 == attempts or isinstance(exc, ApiError) and exc.status not in (429, 502, 503, 504):
                    raise
                self.sleep(max(2 ** i, getattr(exc, "retry_after", 0)))
