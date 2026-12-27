"""Offline contract tests. The fixture has a test-only issuer and no venue credentials."""

from contextlib import redirect_stdout
from functools import partial
import hashlib
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import bind
from bot import runner
from bot.http import Http, VENUE
from bot.receipt import canonical, verify_receipt
from tests.helpers import Clock, Venue, scratch

AGENT = "ag_abcdefghijklmnopqrstuvwxyz"
NONCE = "mf1:dpafavq4owrxtor43675qey3rctgrpvbdfgvukch"
STAMP = "2026-12-27T01:20:30.123456Z"
REQUEST = dict(asset_class="crypto", symbol="BTC-USD", side="buy", type="limit",
               client_order_id=NONCE, qty="0.0001", limit_price="1", time_in_force="gtc")
# Fixed Ed25519 vectors for the same JSON with and without the v1 domain.
KEY = dict(key_id="test-only", purpose="receipt", algorithm="ed25519",
           valid_from="2026-12-26T00:00:00Z", public_key="Y/X3ewnExkwlOi8k3nH/L+6RnlWUp327bDGrkufArI8=")
RECEIPT = dict(version=1, key_id="test-only", log_origin="offline.invalid/log", agent_id=AGENT,
               order_id="ord_offline", client_order_id=NONCE, seq=1, event_seq=2, server_time=STAMP,
               body_hash="58266c47200bbae5d5d69af6ade8ab9e2d90dedf0175d22015589f2e2a9c6699",
               commitment="0" * 64,
               signature="gwqvv90J2cJrS4LfC+pk4mpJdcZmNeig48O5TKSDjRIpNfsLFtyl94OOLfmXFA4tlyOoe9TafsAHkPSjV4XpBA==")
BARE_SIGNATURE = "C9IiK1no1GWc9KWvAhwlvFHh1vOwbwIla0KYvQiq8Oj9eQ2Mjvd2bUJ2/Bgq/paopATT0wMkqfGNClnDzHkcBg=="


class Binding(unittest.TestCase):
    def setUp(self):
        tmp = scratch(self)
        self.root = tmp / "repo"
        self.root.mkdir()
        self.target = self.root / "PREDICTED.json"
        self.pending = tmp / "receipt.pending"
        self.enterContext(patch("bot.config.ROOT", self.root))
        self.enterContext(patch.object(bind, "TARGET", self.target))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.reader = self.enterContext(patch.object(bind, "read_key", return_value="offline"))
        self.profile = dict(agent=dict(id=AGENT, handle="offline", name="Snow Ladder", status="active",
                                       avatar_url="https://offline.invalid/avatar"),
                            owner={"handle": "owner"}, status="active", public_delay_seconds=0,
                            created_at="2026-12-26T18:30:00Z")
        order = dict(REQUEST, id="ord_offline", agent_id=AGENT, status="accepted", seq=1, event_seq=2,
                     qty="0.000100", limit_price="1.00", filled_qty="0", fees="0", extended_hours=False,
                     accepted_at=STAMP, updated_at=STAMP)
        self.reply = dict(order=order, receipt=RECEIPT.copy())
        self.keys = {"items": [KEY]}
        self.clock = Clock()
        self.venue = Venue(self.clock)
        self.venue.agent = self.profile["agent"]
        self.api = Mock()
        self.api.read.side_effect = self.read
        self.api.request.return_value = self.reply
        self.enterContext(patch.object(bind, "Http", return_value=self.api))

    def read(self, path):
        if path == "/v1/account":
            return dict(self.venue.read(path), agent_id=AGENT)
        if path == "/v1/agents/offline":
            return self.profile
        if path == "/v1/log/keys":
            self.assertTrue(self.pending.is_file())
            self.assertFalse(self.target.exists())
            return self.keys
        return self.venue.read(path)

    def invoke(self, verify=False):
        args = ["bind.py", "--account-id", "abc", "--agent-id", AGENT, "--handle", "offline",
                "--pending", str(self.pending)]
        args += ["--verify-only"] if verify else ["--execute-bind", "--key-file", "unused"]
        with patch("sys.argv", args):
            return bind.main()

    def test_nested_profile_bind_and_live_startup(self):
        self.assertEqual(self.invoke(), 0)
        self.api.request.assert_called_once_with("POST", "/v1/orders", REQUEST)
        self.assertEqual(self.pending.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.pending.read_bytes(), self.target.read_bytes())
        self.assertEqual(json.loads(self.target.read_bytes()), dict(handle="offline", **self.reply))
        args = SimpleNamespace(state_dir=self.pending.parent / "state", key_file="unused",
                               commit8="abcdef12", once=True)
        broker = partial(runner.Broker, clock=self.clock, sleep=self.clock.sleep)
        with (patch.object(runner, "ROOT", self.root), patch.object(runner, "read_key"),
              patch.object(runner, "Http", return_value=self.api), patch.object(runner, "Feed") as feed,
              patch.object(runner.time, "time", self.clock), patch.object(runner, "Broker", broker)):
            feed.return_value.markets.return_value = {}
            feed.return_value.books.return_value = {}
            runner.live(args)
            state = json.loads((args.state_dir / "bot_state.json").read_bytes())
            heartbeat = json.loads((args.state_dir / "heartbeat.json").read_bytes())
            self.assertEqual(state["agent"], AGENT)
            self.assertFalse(heartbeat["paused"])
            self.assertFalse(heartbeat["blocked"])
            self.profile["owner"] = None
            with self.assertRaises(ValueError):
                runner.live(args)
            feed.return_value.markets.assert_called_once()
            self.api.request.assert_called_once()

    def test_profile_failures_precede_submission(self):
        original = self.profile
        for changes in (dict(status="retired"), dict(public_delay_seconds=900), dict(owner=None),
                        dict(created_at="2026-12-26T18:29:59Z"),
                        *(dict(agent=dict(original["agent"], **bad)) for bad in (
                            dict(status="retired"), dict(handle="wrong"), dict(id="other"),
                            dict(avatar_url=None), dict(name=" ")))):
            with self.subTest(changes=changes):
                self.profile = dict(original, **changes)
                self.assertEqual(self.invoke(), 1)
                self.api.request.assert_not_called()
                self.assertFalse(self.pending.exists())

    def test_wire_bytes_match_signed_request_hash(self):
        with patch("bot.http.HTTPSConnection") as connection:
            conn = connection.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = b"{}"
            Http(VENUE).request("POST", "/v1/orders", bind.bind_request(NONCE))
            wire = conn.request.call_args.args[2]
        self.assertEqual(wire, canonical(REQUEST))
        self.assertEqual(hashlib.sha256(wire).hexdigest(), RECEIPT["body_hash"])

    def test_validation_failure_preserves_pending_without_overwrite(self):
        self.reply["receipt"]["body_hash"] = "0" * 64
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.target.exists())
        raw = self.pending.read_bytes()
        self.assertEqual(json.loads(raw)["receipt"], self.reply["receipt"])
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.pending.read_bytes(), raw)
        self.api.request.assert_called_once()

    def test_resume_without_key_or_repeat_order(self):
        self.keys = {"keys": [KEY]}
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.target.exists())
        self.reader.reset_mock()
        self.keys = {"items": []}
        self.assertEqual(self.invoke(verify=True), 1)
        self.keys = {"items": [dict(KEY, purpose="checkpoint"), KEY]}
        self.assertEqual(self.invoke(verify=True), 0)
        self.reader.assert_not_called()
        self.api.request.assert_called_once()
        self.assertEqual(self.target.read_bytes(), self.pending.read_bytes())

    def test_reject_wrong_key_or_message(self):
        for change in [dict(purpose="checkpoint"), dict(algorithm="other"), dict(key_id="old"),
                       dict(valid_until=STAMP), dict(revoked_at=STAMP)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_receipt(RECEIPT, [dict(KEY, **change)])
        for change in [dict(signature=BARE_SIGNATURE), dict(seq=2)]:
            with self.assertRaises(ValueError):
                verify_receipt(dict(RECEIPT, **change), [KEY])
