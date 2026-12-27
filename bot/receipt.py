"""Offline verification of public Ed25519 signatures. No signing or private operations.

Use the Edwards equation from RFC 8032 with canonical encodings and prime-order
public inputs. Arithmetic here is variable-time and is only for public data.
"""

from base64 import b64decode
import hashlib
import json
import re

from .config import epoch

RECEIPT_DOMAIN = "copytrade-receipt-v1"
P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, -1, P) % P
IDENTITY = (0, 1)


def decode_point(raw):
    encoded = int.from_bytes(raw, "little")
    sign, y = divmod(encoded, 1 << 255)
    if len(raw) != 32 or y >= P:
        raise ValueError("bad point")
    xx = (y*y - 1) * pow(1 + D*y*y, -1, P) % P
    x = pow(xx, (P + 3) // 8, P)
    if x*x % P != xx:
        x = x * pow(2, (P - 1) // 4, P) % P
    if x*x % P != xx or (not x and sign):
        raise ValueError("invalid point")
    return (x if x % 2 == sign else P - x), y


def add(a, b):
    x, y = a
    u, v = b
    k = D*x*u*y*v % P
    return ((x*v + y*u) * pow(1 + k, -1, P) % P,
            (y*v + x*u) * pow(1 - k, -1, P) % P)


def multiply(n, point):
    result = IDENTITY
    while n:
        if n & 1:
            result = add(result, point)
        point = add(point, point)
        n >>= 1
    return result


def verify_ed25519(public, message, signature):
    if len(signature) != 64 or len(public) != 32:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= L:
        return False
    try:
        r, a = decode_point(signature[:32]), decode_point(public)
    except ValueError:
        return False
    if any(q == IDENTITY or multiply(L, q) != IDENTITY for q in (r, a)):
        return False
    base = decode_point(b"\x58" + b"\x66" * 31)
    digest = hashlib.sha512(signature[:32] + public + message).digest()
    h = int.from_bytes(digest, "little") % L
    return multiply(s, base) == add(r, multiply(h, a))


def binary(value, size):
    if re.fullmatch(r"[0-9a-fA-F]+", value) and len(value) == size * 2:
        return bytes.fromhex(value)
    return b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode()


def verify_receipt(receipt, keys, domain=RECEIPT_DOMAIN):
    """Verify the domain-separated v1 receipt with a key valid at server_time."""
    if domain != RECEIPT_DOMAIN or not isinstance(keys, list) or not keys:
        raise ValueError("invalid receipt domain or signing key list")
    signed = dict(receipt)
    signature = binary(signed.pop("signature"), 64)
    when = epoch(signed["server_time"])
    message = (domain + "\n").encode() + canonical(signed)
    for key in keys:
        if (not isinstance(key, dict) or key.get("key_id") != signed["key_id"]
                or key.get("purpose") not in (None, "receipt")
                or key.get("algorithm") not in (None, "ed25519")):
            continue
        start = key.get("valid_from") or key.get("not_before")
        end = key.get("valid_until") or key.get("not_after") or key.get("valid_to")
        if not start or when < epoch(start) or (end and when >= epoch(end)):
            continue
        if key.get("revoked_at") and when >= epoch(key["revoked_at"]):
            continue
        public = binary(key["public_key"], 32)
        if verify_ed25519(public, message, signature):
            return
    raise ValueError("no verified signature for this key and time")
