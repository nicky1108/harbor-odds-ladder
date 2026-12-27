import hashlib
import json
import subprocess
import sys
import unittest

from bind import FIXED, bind_nonce, check_document
from bot.config import ROOT
from bot.receipt import canonical, verify_ed25519
from main import validate
from tests.helpers import scratch

AGENT = "ag_abcdefghijklmnopqrstuvwxyz"


def fixture():
    # Deliberately unsigned. This sample can only exercise structural checks.
    nonce = bind_nonce("abc", AGENT)
    request = dict(FIXED, client_order_id=nonce)
    order = dict(request, id="example", agent_id=AGENT, filled_qty="0")
    receipt = dict(client_order_id=nonce, version=1, order_id="example", agent_id=AGENT,
                   signature="unsigned-sandbox-fixture", body_hash=hashlib.sha256(canonical(request)).hexdigest())
    return dict(handle="offline", order=order, receipt=receipt)


class Entry(unittest.TestCase):
    def run_entry(self, directory, output):
        return subprocess.run([sys.executable, "-P", "-s", str(ROOT / "main.py")], cwd=directory,
                              env={"MAKEFUN_BOT_DIR": str(directory), "MAKEFUN_OUTPUT_DIR": str(output)},
                              capture_output=True, timeout=5)

    def test_twice_safe_path_0644(self):
        directory = scratch(self)
        raw = json.dumps(fixture(), indent=4).encode() + b"\r\n"
        (directory / "PREDICTED.json").write_bytes(raw)
        for index in ["a", "b"]:
            target = directory / index
            result = self.run_entry(directory, target)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual([f.name for f in target.iterdir()], ["PREDICTED.json"])
            file = target / "PREDICTED.json"
            self.assertEqual(file.stat().st_mode & 0o777, 0o644)
            self.assertEqual(file.read_bytes(), raw)

    def test_missing_no_output(self):
        directory = scratch(self)
        self.assertNotEqual(self.run_entry(directory, directory/"out").returncode, 0)
        self.assertFalse((directory / "out").exists())

    def test_invalid_and_oversized(self):
        valid = fixture()
        for data in [b"\xff", b"{}", b"[]", b"x"*16385,
                     b'{"handle":"ambiguous",' + canonical(valid)[1:],
                     b'{"other":NaN,' + canonical(valid)[1:],
                     canonical(dict(valid,handle=" ")),
                     canonical(dict(valid,order=dict(client_order_id="mf1.12345678.11"))),
                     canonical(dict(valid,receipt=dict(signature="")))]:
            with self.assertRaises((KeyError, TypeError, ValueError)):
                validate(data)
        self.assertEqual(validate(canonical(valid).ljust(16384)), valid)

    def test_nonce_and_hash(self):
        self.assertEqual(bind_nonce("abc",AGENT), "mf1:dpafavq4owrxtor43675qey3rctgrpvbdfgvukch")
        doc = fixture()
        self.assertEqual(check_document(canonical(doc), "abc"), doc)
        with self.assertRaises(ValueError):
            check_document(canonical(doc), "xyz")
        doc["order"]["side"] = "sell"
        with self.assertRaises(ValueError):
            check_document(canonical(doc))
        doc = fixture()
        doc["order"]["seq"] = 42
        self.assertEqual(check_document(canonical(doc)), doc)
        doc["receipt"]["body_hash"] = hashlib.sha256(canonical(doc["order"])).hexdigest()
        with self.assertRaises(ValueError):
            check_document(canonical(doc))

    def test_bind_hash_with_default_extended_hours(self):
        doc = fixture()
        doc["order"]["extended_hours"] = False
        request = dict(FIXED, client_order_id=doc["order"]["client_order_id"], extended_hours=False)
        doc["receipt"]["body_hash"] = hashlib.sha256(canonical(request)).hexdigest()
        self.assertEqual(check_document(canonical(doc), "abc"), doc)

        filled = dict(doc, order=dict(doc["order"], filled_qty="0.0001"))
        with self.assertRaises(ValueError):
            check_document(canonical(filled), "abc")

        request["extended_hours"] = True
        doc["receipt"]["body_hash"] = hashlib.sha256(canonical(request)).hexdigest()
        with self.assertRaises(ValueError):
            check_document(canonical(doc), "abc")

    def test_rfc8032_public_vector_1(self):
        public = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertTrue(verify_ed25519(public, b"", sig))
        self.assertFalse(verify_ed25519(public, b"x", sig))
        self.assertFalse(verify_ed25519(public, b"", sig[:-1]))
