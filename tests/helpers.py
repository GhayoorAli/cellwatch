"""Simulated frames for tests that need no CAN bus."""

from collections.abc import Iterable
from datetime import UTC, datetime
from itertools import batched
from typing import Any
from uuid import UUID, uuid4

import psycopg

from cellwatch.ingest import store
from cellwatch.protocol.messages import Batch
from cellwatch.sim.bms import PackModel
from cellwatch.sim.offline import WireFrame, wire_frames
from cellwatch.sim.scenarios import SCENARIOS

Conn = psycopg.Connection[Any]
START = datetime(2026, 12, 1, tzinfo=UTC)


def simulated(
    scenario: str, seconds: int, start: datetime = START, start_second: int = 0, seed: int = 1
) -> list[WireFrame]:
    return list(wire_frames(PackModel(SCENARIOS[scenario], seed), start, seconds, start_second))


def to_batches(
    frames: Iterable[WireFrame], size: int = 300, stream_id: UUID | None = None
) -> list[Batch]:
    stream_id = stream_id or uuid4()
    return [
        Batch(stream_id=stream_id, first_seq=g[0][0], last_seq=g[-1][0], frames=list(g))
        for g in batched(frames, size)
    ]


def store_all(conn: Conn, device: store.DeviceRow, batches: Iterable[Batch]) -> list[int]:
    return [a for b in batches for a in store.process_batch(conn, device, b).opened_alerts]


def stored_frames(conn: Conn, device_id: int) -> list[tuple[int, int, int, str]]:
    rows = conn.execute(
        "SELECT seq, ts, can_id, data FROM raw_frames WHERE device_id = %s ORDER BY stream_id, seq",
        (device_id,),
    )
    return [(seq, store.to_us(ts), can_id, bytes(data).hex()) for seq, ts, can_id, data in rows]


def stored_samples(conn: Conn, device_id: int) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT ts, cell_mv, delta_mv, min_cell, max_cell, current_a, soc, complete "
        "FROM cell_samples WHERE device_id = %s ORDER BY ts", (device_id,),
    ).fetchall()  # fmt: skip


def stored_temperatures(conn: Conn, device_id: int) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT ts, celsius, max_c, hottest, clock_suspect FROM temp_samples "
        "WHERE device_id = %s ORDER BY ts", (device_id,),
    ).fetchall()  # fmt: skip


def alerts(conn: Conn, site_id: int) -> list[tuple[str, int | None, str]]:
    return conn.execute(
        "SELECT rule, cell, state FROM alerts WHERE site_id = %s ORDER BY id", (site_id,)
    ).fetchall()
