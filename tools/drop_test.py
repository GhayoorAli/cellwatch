"""The network drop test of spec section 5.3. Run it with ``make drop-test``.

Agent, broker, ingest and database run in containers. Toxiproxy sits between agent and broker.
The simulator sends at normal speed. The test never uses the offline path.

Three independent records are compared:
  sent      the simulator's own log of every frame it sent
  recorded  every row the agent committed to SQLite, copied by a trigger in the same transaction
  stored    the raw_frames table on the server
"""

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).parents[1]
WORK = ROOT / ".droptest"
HOOK = WORK / "hooks" / "ingest.after_commit"
PROXY_API = "http://127.0.0.1:18474"
DB_PORT = 15499
AGENT_KILLS = 3
MIN_DROP_S, MAX_DROP_S = 1.0, 20.0

PREPARE_OUTBOX = """
import sqlite3
from pathlib import Path
from cellwatch.agent.outbox import Outbox
Outbox(Path('/outbox/outbox.db'), 500 * 1024 * 1024).close()
db = sqlite3.connect('/outbox/outbox.db')
db.execute('CREATE TABLE audit(seq INTEGER PRIMARY KEY, ts_us, can_id, data)')
db.execute('CREATE TRIGGER audit AFTER INSERT ON frames BEGIN '
           'INSERT INTO audit VALUES(new.seq, new.ts_us, new.can_id, new.data); END')
db.commit()
"""
READ_AUDIT = """
import json, sqlite3
db = sqlite3.connect('/outbox/outbox.db')
stream = db.execute("SELECT value FROM meta WHERE key = 'stream_id'").fetchone()[0]
rows = db.execute('SELECT seq, ts_us, can_id, hex(data) FROM audit ORDER BY seq').fetchall()
print(json.dumps({'stream_id': stream, 'rows': rows}))
"""
COUNT_WAITING = (
    "import sqlite3; print(sqlite3.connect('/outbox/outbox.db')"
    ".execute('SELECT count(*) FROM frames').fetchone()[0])"
)

Row = tuple[int, int, int, str]


def say(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {message}", flush=True)


class Stack:
    def __init__(self) -> None:
        self.env = os.environ | {
            "CW_DROPTEST_DIR": str(WORK),
            "CW_DROPTEST_DB_PORT": str(DB_PORT),
        }
        self.password = ""
        for line in (ROOT / ".env").read_text().splitlines():
            if line.startswith("CW_DB_ADMIN_PASSWORD="):
                self.password = line.partition("=")[2]

    def compose(self, *args: str, quiet: bool = True) -> str:
        command = ["docker", "compose", "-p", "cellwatch-droptest", "-f", "compose.yaml", "-f",
                   "compose.droptest.yaml", *args]  # fmt: skip
        result = subprocess.run(
            command, cwd=ROOT, env=self.env, text=True, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE if quiet else None,
        )  # fmt: skip
        if result.returncode:
            raise RuntimeError(f"{' '.join(args[:3])} failed: {result.stderr}")
        return result.stdout

    def python_in_agent(self, code: str) -> str:
        return self.compose("run", "--rm", "--no-deps", "-T", "agent", "python", "-c", code)

    def frames_waiting(self) -> int:
        return int(self.compose("exec", "-T", "agent", "python", "-c", COUNT_WAITING))

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(
            host="127.0.0.1", port=DB_PORT, user="postgres", password=self.password,
            dbname="cellwatch", autocommit=True,
        )  # fmt: skip

    def start(self) -> None:
        """Brings up the server, registers a device and starts simulator and agent."""
        for folder in ("hooks", "data"):
            (WORK / folder).mkdir(parents=True)
        self.compose("up", "-d", "--build", "--wait", "timescaledb", "mosquitto", quiet=False)
        self.compose("up", "-d", "ingest", "toxiproxy", "bus")
        wait_for(lambda: self._proxy_ready(), 30, "Toxiproxy did not start")
        with self.connect() as conn:
            conn.execute("INSERT INTO tenants(name) VALUES('Drop test (simulated)')")
            conn.execute("INSERT INTO sites(tenant_id, name, city) VALUES(1, 'Drop test', '-')")
        output = self.compose("run", "--rm", "-T", "admin", "register-device", "--site", "1")
        device = re.search(r"device ID:\s+(\S+)", output)
        password = re.search(r"password \(once\):\s+(\S+)", output)
        assert device
        assert password
        self.env |= {"CW_DROPTEST_DEVICE": device[1], "CW_DROPTEST_PASSWORD": password[1]}
        self.python_in_agent(PREPARE_OUTBOX)
        self.compose("up", "-d", "agent", "sim")

    def _proxy_ready(self) -> bool:
        try:
            proxy("POST", "/proxies", {"name": "mqtt", "listen": "0.0.0.0:8883",
                                       "upstream": "mosquitto:8883", "enabled": True})  # fmt: skip
        except OSError:
            return False
        return True

    def stop(self) -> None:
        self.compose("--profile", "tools", "down", "-v", "--remove-orphans")


def proxy(method: str, path: str, body: dict[str, Any]) -> None:
    request = urllib.request.Request(
        PROXY_API + path, json.dumps(body).encode(), {"Content-Type": "application/json"},
        method=method,
    )  # fmt: skip
    urllib.request.urlopen(request, timeout=5).close()


def set_link(up: bool) -> None:
    """Disabling the proxy closes the open connection and refuses new ones."""
    proxy("POST", "/proxies/mqtt", {"enabled": up})


def wait_for(check: Callable[[], object], timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise RuntimeError(message)
        time.sleep(0.05)


@dataclass
class Record:
    drops: int = 0
    drops_after_commit: int = 0
    drop_seconds: list[float] = field(default_factory=list)
    kills: int = 0


def batches_received(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute("SELECT coalesce((counters->>'batches')::int, 0) FROM devices").fetchone()
    assert row
    return int(row[0])


def cut_after_commit() -> None:
    """Holds ingest after its commit, cuts the link, then lets it send an ACK into the void."""
    armed, reached, release = (
        HOOK.with_name(HOOK.name + s) for s in (".arm", ".reached", ".release")
    )
    armed.touch()
    wait_for(reached.exists, 90, "ingest did not reach the hook")
    set_link(up=False)
    # The broker must notice the closed connection, otherwise it could still deliver the ACK.
    time.sleep(0.3)
    reached.unlink()
    release.touch()
    wait_for(lambda: not release.exists(), 10, "ingest did not continue")


def run_drops(stack: Stack, drops: int, rng: random.Random) -> Record:
    record = Record()
    # At least 15 of 50, and the same share for shorter runs. A few more for safety.
    targeted = set(rng.sample(range(drops), k=max(1, -(-drops * 18 // 50))))
    kills = set(rng.sample(range(drops), k=min(AGENT_KILLS, drops)))
    with stack.connect() as conn:
        for number in range(drops):
            # A cut counts only if a connection existed. A stored batch proves that.
            before = batches_received(conn)
            wait_for(lambda b=before: batches_received(conn) > b, 150, "no batch arrived")  # type: ignore[misc]
            if number in targeted:
                cut_after_commit()
                record.drops_after_commit += 1
            else:
                time.sleep(rng.uniform(0, 8))
                set_link(up=False)
            seconds = rng.uniform(MIN_DROP_S, MAX_DROP_S)
            record.drops += 1
            record.drop_seconds.append(round(seconds, 1))
            say(f"drop {record.drops}/{drops}: {seconds:4.1f} s"
                f"{', after commit and before ACK' if number in targeted else ''}")  # fmt: skip
            if number in kills:
                time.sleep(seconds / 2)
                stack.compose("kill", "-s", "SIGKILL", "agent")
                stack.compose("start", "agent")
                record.kills += 1
                say(f"agent killed and restarted ({record.kills}/{AGENT_KILLS})")
                time.sleep(seconds / 2)
            else:
                time.sleep(seconds)
            set_link(up=True)
    return record


def compare(recorded: list[Row], stored: list[Row]) -> dict[str, int]:
    recorded_by_seq = {row[0]: row for row in recorded}
    stored_by_seq = {row[0]: row for row in stored}
    seqs = sorted(recorded_by_seq)
    return {
        "missing": len(recorded_by_seq.keys() - stored_by_seq.keys()),
        "unexpected": len(stored_by_seq.keys() - recorded_by_seq.keys()),
        "duplicate_rows": len(stored) - len(stored_by_seq),
        "different_content": sum(
            stored_by_seq[s] != recorded_by_seq[s] for s in stored_by_seq.keys() & seqs
        ),
        "sequence_gaps": (seqs[-1] - seqs[0] + 1 - len(seqs)) if seqs else 0,
    }


def lost_before_sqlite(sent: list[tuple[int, int, str]], recorded: list[Row]) -> list[int]:
    """Send times of simulator frames that the agent never committed.

    Frames are matched by ID, bytes and order, and must be received within two seconds.
    """
    waiting: dict[tuple[int, str], list[int]] = defaultdict(list)
    for _, ts_us, can_id, data in reversed(recorded):
        waiting[can_id, data].append(ts_us)
    lost = []
    for ts_us, can_id, data in sent:
        candidates = waiting[can_id, data]
        # Allow a small negative difference: the log time is taken just before sending.
        while candidates and candidates[-1] < ts_us - 5_000:
            candidates.pop()
        if candidates and candidates[-1] - ts_us < 2_000_000:
            candidates.pop()
        else:
            lost.append(ts_us)
    return lost


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          check=False).stdout.strip()  # fmt: skip


def evaluate(
    stack: Stack, record: Record, started: float, seed: int, commit: str
) -> dict[str, Any]:
    audit = json.loads(stack.python_in_agent(READ_AUDIT))
    recorded: list[Row] = [(s, ts, can, data.lower()) for s, ts, can, data in audit["rows"]]
    sent = [
        (ts, can, data)
        for ts, can, data in map(json.loads, (WORK / "data/sent.jsonl").read_text().splitlines())
    ]
    with stack.connect() as conn:
        rows = conn.execute(
            "SELECT seq, (extract(epoch FROM ts) * 1000000)::bigint, can_id, encode(data, 'hex') "
            "FROM raw_frames WHERE stream_id = %s ORDER BY seq", (audit["stream_id"],),
        ).fetchall()  # fmt: skip
        other = conn.execute("SELECT count(*) FROM raw_frames WHERE stream_id <> %s",
                             (audit["stream_id"],)).fetchone()  # fmt: skip
        counters = conn.execute("SELECT counters FROM devices").fetchone()
    assert other
    assert counters
    stored: list[Row] = [(int(a), int(b), int(c), str(d)) for a, b, c, d in rows]
    result = compare(recorded, stored)
    lost = lost_before_sqlite(sent, recorded)
    channel = (WORK / "data/channel").read_text().strip()
    passed = not any(result.values()) and other[0] == 0
    return {
        "passed": passed,
        "simulated": "BMS simulator and Toxiproxy network faults, real agent, broker, ingest, DB",
        "can_bus": "SocketCAN vcan0" if channel == "vcan0" else "python-can UDP multicast",
        "drops": record.drops,
        "drops_after_commit_before_ack": record.drops_after_commit,
        "drop_seconds_total": round(sum(record.drop_seconds), 1),
        "drop_seconds": record.drop_seconds,
        "agent_kills": record.kills,
        "frames_sent_by_simulator": len(sent),
        "frames_recorded_in_buffer": len(recorded),
        "frames_stored_in_database": len(stored),
        "duplicates_received_and_ignored": counters[0]["duplicates"],
        **result,
        "frames_of_other_streams": other[0],
        "frames_lost_before_reaching_sqlite": len(lost),
        "duration_s": round(time.monotonic() - started),
        "seed": seed,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": commit,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drops", type=int, default=50)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--output", type=Path, help="default: docs/evidence for 50 drops")
    parser.add_argument("--keep", action="store_true", help="leave the containers running")
    args = parser.parse_args()
    if args.drops < 1:
        parser.error("--drops must be positive")
    output = args.output or (
        ROOT / "docs/evidence/drop-test.json" if args.drops >= 50 else WORK / "drop-test.json"
    )
    # The commit at the start: this is the code that was built.
    commit = git("rev-parse", "HEAD") + (" (modified)" if git("status", "--porcelain") else "")
    stack = Stack()
    stack.stop()
    shutil.rmtree(WORK, ignore_errors=True)
    started = time.monotonic()
    try:
        stack.start()
        say(f"stack is running, {args.drops} drops follow")
        record = run_drops(stack, args.drops, random.Random(args.seed))
        stack.compose("stop", "sim")
        say("simulator stopped, waiting for the buffer to become empty")
        wait_for(lambda: stack.frames_waiting() == 0, 180, "the buffer did not become empty")
        # A clean stop also flushes frames that were still in memory.
        stack.compose("stop", "agent")
        report = evaluate(stack, record, started, args.seed, commit)
    finally:
        if not args.keep:
            stack.stop()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "drop_seconds"}, indent=2))
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
