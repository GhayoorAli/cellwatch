"""Health of the agent: sent to the server and shown by ``cellwatch-agent status``."""

import ctypes
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from cellwatch import __version__
from cellwatch.agent.outbox import Outbox
from cellwatch.agent.reader import CanReader

TIME_ERROR = 5  # adjtimex(2): the clock is not synchronised


def clock_synchronised() -> bool | None:
    """Asks the kernel, so it works with timesyncd, chrony and ntpd. None means unknown."""
    if not sys.platform.startswith("linux"):
        return None
    # struct timex is about 208 bytes. All zero means "read only, change nothing".
    buffer = ctypes.create_string_buffer(512)
    state = ctypes.CDLL(None, use_errno=True).adjtimex(buffer)
    return None if state < 0 else state != TIME_ERROR


class HealthMonitor:
    def __init__(self, reader: CanReader, outbox: Outbox, status_path: Path) -> None:
        self._reader = reader
        self._outbox = outbox
        self._status_path = status_path
        self._last_count = 0
        self._last_time = time.monotonic()
        self._fps = 0.0
        self.mqtt_connected = False
        self.rejected_batches = 0

    def _update_rate(self) -> None:
        now, count = time.monotonic(), self._reader.received
        elapsed = now - self._last_time
        if elapsed >= 5:
            self._fps = round((count - self._last_count) / elapsed, 2)
            self._last_count, self._last_time = count, now

    def snapshot(self) -> dict[str, Any]:
        self._update_rate()
        stats = self._outbox.stats()
        return {
            "state": "online",
            "version": __version__,
            "ts_us": time.time_ns() // 1000,
            "can": self._reader.state,
            "buffer_frames": stats.frames,
            "buffer_bytes": stats.bytes,
            "oldest_unsent_ts_us": stats.oldest_ts_us,
            "dropped_frames": stats.dropped,
            "queue_overflow_frames": self._reader.overflowed,
            "frames_per_second": self._fps,
            "clock_synchronised": clock_synchronised(),
            "rejected_batches": self.rejected_batches,
        }

    def write_local(self) -> None:
        """Atomic replace, so a reader never sees half a file."""
        data = self.snapshot() | {
            "mqtt": "connected" if self.mqtt_connected else "disconnected",
            "stream_id": str(self._outbox.stream_id),
        }
        temporary = self._status_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2))
        os.replace(temporary, self._status_path)


def _age(ts_us: int | None) -> str:
    if ts_us is None:
        return "-"
    return f"{max(0.0, time.time() - ts_us / 1e6):.0f} s ago"


def format_status(status_path: Path) -> tuple[str, bool]:
    """Text for a technician, and whether the agent looks alive."""
    try:
        data = json.loads(status_path.read_text())
    except (OSError, ValueError):
        return f"no status at {status_path}: is the agent running?", False
    alive = time.time() - data["ts_us"] / 1e6 < 15
    clock = {True: "yes", False: "NO", None: "unknown"}[data["clock_synchronised"]]
    lines = [
        ("agent", ("running" if alive else "NOT RUNNING") + f", version {data['version']}"),
        ("last update", _age(data["ts_us"])),
        ("CAN", f"{data['can']}, {data['frames_per_second']} frames/s"),
        ("server", data["mqtt"]),
        ("buffer", f"{data['buffer_frames']} frames, {data['buffer_bytes'] / 1024:.0f} KiB"),
        ("oldest unsent", _age(data["oldest_unsent_ts_us"])),
        ("dropped", f"{data['dropped_frames']} frames (buffer full)"),
        ("rejected", f"{data['rejected_batches']} batches"),
        ("clock synced", clock),
    ]
    return "\n".join(f"{name + ':':<15}{value}" for name, value in lines), alive
