"""Phase 2: kill -9 while recording. UDP multicast here, vcan0 in test_socketcan.py."""

import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import certifi
import pytest

CHANNEL = "udp:239.74.163.201:43201"


def agent_environment(tmp_path: Path, channel: str) -> dict[str, str]:
    return os.environ | {
        "CELLWATCH_AGENT_CAN_CHANNEL": channel,
        "CELLWATCH_AGENT_MQTT_HOST": "127.0.0.1",
        "CELLWATCH_AGENT_MQTT_PORT": "1",  # nothing listens here: the agent is offline
        "CELLWATCH_AGENT_MQTT_DEVICE_ID": "dev-test",
        "CELLWATCH_AGENT_MQTT_PASSWORD": "x",
        "CELLWATCH_AGENT_MQTT_CA_FILE": _any_ca_file(),
        "CELLWATCH_AGENT_BUFFER_PATH": str(tmp_path / "outbox.db"),
    }


def _any_ca_file() -> str:
    return certifi.where()


def record_and_kill(channel: str, tmp_path: Path, rounds: int) -> None:
    simulator = subprocess.Popen(
        [sys.executable, "-m", "cellwatch.sim.bms", "--interface", channel, "--speed", "60"],
        stderr=subprocess.DEVNULL,
    )
    database = tmp_path / "outbox.db"
    rng = random.Random(7)
    last = 0
    try:
        for _ in range(rounds):
            agent = subprocess.Popen(
                [sys.executable, "-m", "cellwatch.agent.main", "run"],
                env=agent_environment(tmp_path, channel), stderr=subprocess.DEVNULL,
            )  # fmt: skip
            deadline = time.monotonic() + 20
            while _count(database) <= last and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(rng.uniform(0.3, 1.0))
            agent.kill()
            agent.wait()
            with sqlite3.connect(database) as db:
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                low, high, count = db.execute(
                    "SELECT min(seq), max(seq), count(*) FROM frames"
                ).fetchone()
            assert (low, high) == (1, count), "sequence numbers must have no gap"
            assert count > last, "the agent must record again after every kill"
            last = count
    finally:
        simulator.kill()
        simulator.wait()


def _count(database: Path) -> int:
    if not database.exists():
        return 0
    try:
        with sqlite3.connect(database) as db:
            return int(db.execute("SELECT count(*) FROM frames").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS blocks multicast between processes")
def test_kill_9_during_recording(tmp_path: Path) -> None:
    record_and_kill(CHANNEL, tmp_path, rounds=4)


@pytest.mark.parametrize("arguments", [["status"], ["check-config"]])
def test_command_line(tmp_path: Path, arguments: list[str]) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "cellwatch.agent.main", *arguments],
        env=agent_environment(tmp_path, CHANNEL), capture_output=True, text=True, check=False,
    )  # fmt: skip
    if arguments == ["status"]:
        assert result.returncode == 1
        assert "is the agent running?" in result.stdout
    else:
        assert result.stdout == "configuration ok\n"
