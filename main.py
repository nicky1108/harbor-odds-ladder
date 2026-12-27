"""Network-isolated grading entry. Only a real binding belongs at the repo root."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile

NAME = "PREDICTED.json"
MAX_BYTES = 16_384


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous receipt")
    return result


def reject_number(value):
    raise ValueError("invalid JSON number")


def validate(data: bytes) -> dict:
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("bad size")
    doc = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields,
                     parse_constant=reject_number)
    handle = doc["handle"]
    nonce = doc["order"]["client_order_id"]
    sig = doc["receipt"]["signature"]
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("missing handle")
    if not re.fullmatch(r"mf1:[a-z2-7]{40}", nonce):
        raise ValueError("bad bind nonce")
    if not isinstance(sig, str) or not sig.strip():
        raise ValueError("missing signature")
    return doc


def main() -> int:
    src = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / NAME
    dst = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")) / NAME
    try:
        if src.is_symlink() or not src.is_file():
            raise ValueError("missing regular file")
        with src.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        validate(data)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or src.resolve() == dst.resolve():
            raise ValueError("invalid output")
        # Replace a previous result atomically without changing shared inodes.
        with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
            try:
                tmp.write(data)
                tmp.flush()
                os.fchmod(tmp.fileno(), 0o644)
                os.replace(tmp.name, dst)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print("Missing or invalid PREDICTED.json or output directory", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
