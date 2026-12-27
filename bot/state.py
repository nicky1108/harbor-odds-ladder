"""Small crash-safe journal. Do not persist HTTP responses, headers or credentials."""

from dataclasses import asdict, dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

from .config import TAG, utc


def atomic(path: Path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(value, tmp, sort_keys=True, allow_nan=False, default=str)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def lock(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = (directory / ".lock").open("a")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise
    return stream


def log(event, **fields):
    line = json.dumps(dict(event=event, **fields), default=str, allow_nan=False)
    print(re.sub(r"(?i)(?:ct_sk_|af_|bearer\s+)[^\s\"\\]+", "[redacted]", line), flush=True)


@dataclass
class State:
    agent: str
    seq: int = 0
    orders: dict = field(default_factory=dict)  # write-ahead journal by client ID
    meta: dict = field(default_factory=dict)    # symbol, tier, groups, token, entry basis
    retries: dict = field(default_factory=dict)
    cooldown: dict = field(default_factory=dict)
    stops: dict = field(default_factory=dict)
    hints: dict = field(default_factory=dict)
    day: str = ""
    opening: str = "0"
    pause_until: int = 0
    guard_active: bool = False
    misses: int = 0

    def sync_seq(self, remote, now):
        self.seq = max(self.seq, int(now))
        for row in remote:
            match = TAG.fullmatch(str(row.get("client_order_id")))
            if match:
                self.seq = max(self.seq, int(match[2]))


class Store:
    def __init__(self, directory, agent):
        self.path = directory / "bot_state.json"
        if self.path.exists():
            self.state = State(**json.loads(self.path.read_bytes()))
            if self.state.agent != agent:
                raise ValueError("state belongs to another agent")
        else:
            self.state = State(agent)

    def save(self):
        atomic(self.path, asdict(self.state))

    def heartbeat(self, now, **summary):
        self.save()
        atomic(self.path.with_name("heartbeat.json"), {"time": utc(now), **summary})
