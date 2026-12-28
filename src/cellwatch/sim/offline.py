"""Simulated time: writes timestamped frames straight into the ingest path.

For alert tests and fleet history only. The drop test must never use this, because it skips
the CAN bus, the agent and MQTT.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING, Any

import psycopg

from cellwatch.ingest import store
from cellwatch.protocol.messages import MAX_FRAMES, Batch

if TYPE_CHECKING:
    from cellwatch.sim.bms import PackModel

WireFrame = tuple[int, int, int, str]


def wire_frames(
    model: "PackModel", start: datetime, duration_s: int, start_second: int = 0
) -> Iterator[WireFrame]:
    base_us = store.to_us(start)
    seq = 0
    for second in range(duration_s):
        for frame in model.frames(start_second + second):
            seq += 1
            ts_us = base_us + second * 1_000_000 + frame.offset_us
            yield (seq, ts_us, frame.can_id, frame.data.hex())


def run_offline(
    model: "PackModel", device_name: str, start: datetime, duration_s: int, start_second: int = 0
) -> dict[str, Any]:
    dsn = os.environ.get("CW_INGEST_DATABASE_URL")
    if not dsn:
        raise SystemExit("--offline needs CW_INGEST_DATABASE_URL")
    stream_id = uuid.uuid4()
    frames = alerts = 0
    with psycopg.connect(dsn, autocommit=True) as conn:
        # Speed only: a power cut may lose the last simulated batches, never corrupt the data.
        conn.execute("SET synchronous_commit = off")
        device = store.find_device(conn, device_name)
        if device is None:
            raise SystemExit(f"unknown device {device_name}")
        for group in batched(wire_frames(model, start, duration_s, start_second), MAX_FRAMES):
            batch = Batch(
                stream_id=stream_id,
                first_seq=group[0][0],
                last_seq=group[-1][0],
                frames=list(group),
            )
            result = store.process_batch(conn, device, batch)
            frames += result.inserted
            alerts += len(result.opened_alerts)
    return {"simulated": True, "device": device_name, "frames": frames, "alerts_opened": alerts}
