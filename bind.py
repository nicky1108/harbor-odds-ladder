"""One-time administrative binding. Never imported by the grading entry."""

import argparse
import base64
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import tempfile

from bot.config import GENESIS, HANDLE, ROOT, SLUG, dec, epoch, outside, read_key
from bot.http import ApiError, Http, VENUE
from bot.receipt import RECEIPT_DOMAIN, canonical, verify_receipt
from main import validate

TARGET = ROOT / "PREDICTED.json"
FIXED = dict(asset_class="crypto", symbol="BTC-USD", side="buy", type="limit",
             qty="0.0001", limit_price="1", time_in_force="gtc")


def bind_nonce(account_id, agent_id):
    lines = "\n".join(("makefun predicted bind v1", SLUG, account_id, agent_id))
    digest = hashlib.sha256(lines.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower()[:40]


def check_profile(profile, agent_id, handle):
    agent = profile["agent"]
    if (agent.get("id") != agent_id or agent.get("handle") != handle
            or agent.get("status") != "active" or profile.get("status") != "active"
            or epoch(profile["created_at"]) < epoch(GENESIS)
            or profile.get("public_delay_seconds") != 0
            or not (profile.get("owner") or {}).get("handle")
            or not agent.get("avatar_url") or not 1 <= len(agent["name"].strip()) <= 40):
        raise ValueError("agent profile not ready")


def bind_request(nonce):
    return dict(FIXED, client_order_id=nonce)


def check_document(data, account_id=None):
    doc = validate(data)
    order, receipt = doc["order"], doc["receipt"]
    agent = receipt["agent_id"]
    nonce = order["client_order_id"]
    if (set(doc) != {"order", "receipt", "handle"} or not HANDLE.fullmatch(doc["handle"])
            or not re.fullmatch(r"[a-z]{2,3}_[a-z2-7]{26}", agent)
            or order["agent_id"] != agent or receipt["order_id"] != order["id"]
            or nonce != receipt["client_order_id"] or receipt["version"] != 1
            or account_id is not None and nonce != bind_nonce(account_id, agent)):
        raise ValueError("binding identity mismatch")
    for k, v in FIXED.items():
        if k in ("qty", "limit_price"):
            if dec(order[k]) != dec(v):
                raise ValueError("wrong bind size or price")
        elif order[k] != v:
            raise ValueError("wrong bind order")
    request = bind_request(nonce)
    # The venue may include its extended_hours default when hashing the request.
    digests = (
        hashlib.sha256(canonical(request)).hexdigest(),
        hashlib.sha256(canonical(dict(request, extended_hours=False))).hexdigest(),
    )
    if dec(order["filled_qty"]) or receipt["body_hash"] not in digests:
        raise ValueError("unexpected fill or order hash")
    if re.search(rb"(?i)(ct_sk_|af_|bearer |api_key|claim_code|private_key)", data):
        raise ValueError("unexpected data in response")
    return doc


@contextmanager
def new_document(path):
    """Stage in the same directory and atomically publish without overwriting."""
    if path.exists():
        raise FileExistsError(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            yield tmp
            tmp.flush()
            os.fsync(tmp.fileno())
            os.link(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_pending(args, pending):
    if pending.exists() or not args.key_file:
        raise ValueError("pending document exists or missing key path")
    api = Http(VENUE, read_key(args.key_file))
    account = api.read("/v1/account")
    if account["agent_id"] != args.agent_id:
        raise ValueError("invalid agent")
    check_profile(api.read("/v1/agents/" + args.handle), args.agent_id, args.handle)
    body = bind_request(bind_nonce(args.account_id, args.agent_id))
    # Open the private staging file before submitting. Verification can resume
    # from the durable response even if a validation step or key lookup fails.
    with new_document(pending) as output:
        accepted = api.request("POST", "/v1/orders", body)
        doc = dict(handle=args.handle, order=accepted.get("order"), receipt=accepted.get("receipt"))
        output.write(canonical(doc) + b"\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    actions = p.add_mutually_exclusive_group(required=True)
    actions.add_argument("--execute-bind", action="store_true", help="submit the one official bind order")
    actions.add_argument("--verify-only", action="store_true", help="resume verification without ordering")
    p.add_argument("--account-id", required=True)
    p.add_argument("--agent-id", required=True)
    p.add_argument("--handle", required=True)
    p.add_argument("--key-file", type=Path)
    p.add_argument("--pending", type=Path, required=True, help="absolute receipt path outside repo")
    p.add_argument("--domain", default=RECEIPT_DOMAIN, choices=[RECEIPT_DOMAIN])
    args = p.parse_args()
    if not HANDLE.fullmatch(args.handle) or not re.fullmatch(r"[a-z]{2,3}_[a-z2-7]{26}", args.agent_id):
        p.error("invalid handle or agent ID")
    if TARGET.exists() or not re.fullmatch(r"[\w-]+", args.account_id):
        p.error("existing PREDICTED.json or invalid account ID")
    try:
        pending = outside(args.pending)
        if args.execute_bind:
            create_pending(args, pending)
        data = pending.read_bytes()
        doc = check_document(data, args.account_id)
        if doc["handle"] != args.handle or doc["receipt"]["agent_id"] != args.agent_id:
            raise ValueError("wrong identity")
        keys = Http(VENUE).read("/v1/log/keys")
        verify_receipt(doc["receipt"], keys.get("items"), args.domain)
        with new_document(TARGET) as output:
            output.write(data)
        print("Verified and saved PREDICTED.json")
    except (ApiError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Binding incomplete ({type(exc).__name__}). Reconcile before any retry.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
