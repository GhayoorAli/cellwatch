"""Stores batches. One batch is one transaction: frames, samples, alerts and timers together."""

import itertools
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from cellwatch.alerts.engine import Cleared, Engine, EngineState, OpenAlert, Opened
from cellwatch.alerts.rules import RULES, SiteParams, site_params
from cellwatch.ingest.assemble import CellSample, assemble
from cellwatch.ingest.decode import Alarms, Decoded, Temperatures, decode_frame, is_known
from cellwatch.ingest.temperatures import decode_temperatures, store_temperatures
from cellwatch.protocol.messages import Batch
from cellwatch.testhooks import crash_point

Connection = psycopg.Connection[Any]

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)
FUTURE_TOLERANCE = timedelta(minutes=5)

# Samples starting this close to a new frame are built again, because a late frame can complete
# them. Reading twice as far guarantees that the first rebuilt sample is grouped correctly.
REBUILD_US = 2_000_000
READ_US = 4_000_000
# A sample is final once frames 500 ms after its start have been seen.
SETTLE_US = 500_000
# A device clock can jump by years when it synchronises. Never read the range in between.
CLUSTER_GAP_US = 60_000_000
A3_MIN_SAMPLES = 600


def to_datetime(ts_us: int) -> datetime:
    return EPOCH + ts_us * MICROSECOND


def to_us(value: datetime) -> int:
    return (value - EPOCH) // MICROSECOND


@dataclass(frozen=True)
class DeviceRow:
    id: int
    tenant_id: int
    site_id: int


@dataclass
class BatchResult:
    inserted: int
    duplicates: int
    unknown_ids: int = 0
    opened_alerts: list[int] = field(default_factory=list)


def find_device(conn: Connection, mqtt_username: str) -> DeviceRow | None:
    row = conn.execute(
        "SELECT id, tenant_id, site_id FROM devices WHERE mqtt_username = %s", (mqtt_username,)
    ).fetchone()
    return DeviceRow(*row) if row else None


def process_batch(
    conn: Connection, device: DeviceRow, batch: Batch, now: datetime | None = None
) -> BatchResult:
    """Idempotent: a repeated batch inserts nothing and changes nothing but the counters."""
    now = now or datetime.now(UTC)
    with conn.transaction():
        # Serialises batches of one device, for example when two ingest processes overlap.
        conn.execute("SELECT 1 FROM devices WHERE id = %s FOR UPDATE", (device.id,))
        result = _insert_frames(conn, device, batch)
        _update_device(conn, device, batch, result, now)
        _resolve_silent(conn, device, now)
        if result.inserted:
            frames = (
                (ts_us, can_id, bytes.fromhex(data)) for _, ts_us, can_id, data in batch.frames
            )
            store_temperatures(conn, device.id, decode_temperatures(frames), now)
            times = sorted(frame[1] for frame in batch.frames)
            for first_us, last_us in _clusters(times):
                _derive(conn, device, first_us, last_us, now, result)
        crash_point("ingest.before_commit")
    return result


def _insert_frames(conn: Connection, device: DeviceRow, batch: Batch) -> BatchResult:
    seqs, times, ids, data = zip(*batch.frames, strict=True)
    cursor = conn.execute(
        "INSERT INTO raw_frames(device_id, stream_id, seq, ts, can_id, data) "
        "SELECT %s, %s, u.* FROM unnest(%s::bigint[], %s::timestamptz[], %s::int[], %s::bytea[]) u "
        "ON CONFLICT DO NOTHING",
        (device.id, batch.stream_id, list(seqs), [to_datetime(t) for t in times], list(ids),
         [bytes.fromhex(d) for d in data]),
    )  # fmt: skip
    inserted = cursor.rowcount
    unknown = sum(not is_known(can_id) for can_id in ids) if inserted else 0
    return BatchResult(inserted, len(seqs) - inserted, unknown)


def _update_device(
    conn: Connection, device: DeviceRow, batch: Batch, result: BatchResult, now: datetime
) -> None:
    row = conn.execute("SELECT counters FROM devices WHERE id = %s", (device.id,)).fetchone()
    assert row
    counters: dict[str, Any] = row[0]
    for name, value in (
        ("frames", result.inserted),
        ("duplicates", result.duplicates),
        ("unknown_ids", result.unknown_ids),
        ("batches", 1),
    ):
        counters[name] = counters.get(name, 0) + value
    dropped = counters.setdefault("dropped_by_stream", {})
    stream = str(batch.stream_id)
    if batch.dropped_before > dropped.get(stream, 0):
        dropped[stream] = batch.dropped_before
    conn.execute(
        "UPDATE devices SET last_seen_at = greatest(last_seen_at, %s), counters = %s WHERE id = %s",
        (now, Jsonb(counters), device.id),
    )


def _clusters(times: Sequence[int]) -> list[tuple[int, int]]:
    clusters = [(times[0], times[0])]
    for previous, current in itertools.pairwise(times):
        if current - previous > CLUSTER_GAP_US:
            clusters.append((current, current))
        else:
            clusters[-1] = (clusters[-1][0], current)
    return clusters


def _derive(
    conn: Connection, device: DeviceRow, first_us: int, last_us: int, now: datetime,
    result: BatchResult,
) -> None:  # fmt: skip
    """Rebuilds the samples around the new frames from the stored frames.

    Reading back from the table, instead of keeping frames in memory, makes the result
    independent of batch borders, order and restarts.
    """
    decoded = _load_decoded(conn, device, first_us - READ_US, last_us + READ_US)
    samples = [
        s for s in assemble(decoded) if first_us - REBUILD_US <= s.ts_us <= last_us + REBUILD_US
    ]
    _replace_samples(conn, device, samples, first_us - REBUILD_US, last_us + REBUILD_US, now)
    _evaluate(conn, device, decoded, samples, last_us, now, result)


def _load_decoded(conn: Connection, device: DeviceRow, low_us: int, high_us: int) -> list[Decoded]:
    rows = conn.execute(
        "SELECT ts, can_id, data FROM raw_frames WHERE device_id = %s AND ts BETWEEN %s AND %s "
        "ORDER BY ts, stream_id, seq",
        (device.id, to_datetime(max(0, low_us)), to_datetime(high_us)),
    )
    decoded = (decode_frame(to_us(ts), can_id, bytes(data)) for ts, can_id, data in rows)
    return [item for item in decoded if item is not None]


def _replace_samples(
    conn: Connection, device: DeviceRow, samples: Iterable[CellSample], low_us: int, high_us: int,
    now: datetime,
) -> None:  # fmt: skip
    conn.execute(
        "DELETE FROM cell_samples WHERE device_id = %s AND ts BETWEEN %s AND %s",
        (device.id, to_datetime(max(0, low_us)), to_datetime(high_us)),
    )
    limit_us = to_us(now + FUTURE_TOLERANCE)
    with (
        conn.cursor() as cursor,
        cursor.copy(
            "COPY cell_samples(device_id, ts, cell_mv, delta_mv, min_cell, max_cell, current_a, "
            "soc, complete, clock_suspect) FROM STDIN"
        ) as copy,
    ):
        for s in samples:
            copy.write_row(
                (device.id, to_datetime(s.ts_us), list(s.cell_mv), s.delta_mv, s.min_cell,
                 s.max_cell, s.current_a, s.soc, s.complete, s.ts_us > limit_us)
            )  # fmt: skip


def load_params(conn: Connection, site_id: int) -> SiteParams:
    rows = conn.execute("SELECT rule, params FROM thresholds WHERE site_id = %s", (site_id,))
    return site_params(dict(rows.fetchall()))


def _evaluate(
    conn: Connection, device: DeviceRow, decoded: Sequence[Decoded],
    samples: Sequence[CellSample], last_us: int, now: datetime, result: BatchResult,
) -> None:  # fmt: skip
    row = conn.execute(
        "SELECT state FROM alert_state WHERE device_id = %s", (device.id,)
    ).fetchone()
    state = EngineState.model_validate(row[0]) if row else EngineState()
    # Frames from a clock that runs ahead must not move the mark, or the correct frames that
    # follow after the clock is fixed would count as already evaluated.
    limit_us = min(last_us, to_us(now + FUTURE_TOLERANCE))
    until_us = max((d.ts_us for d in decoded if d.ts_us <= limit_us), default=0) - SETTLE_US
    if until_us <= state.evaluated_until_us:
        return
    engine = Engine(load_params(conn, device.site_id), state, _load_unresolved(conn, device))
    known_peaks = {a.id: a.peak_mv for a in engine.unresolved}

    others = [d for d in decoded if isinstance(d, Temperatures | Alarms)]
    timeline: list[CellSample | Temperatures | Alarms] = sorted(
        (*samples, *others), key=lambda item: item.ts_us
    )
    for item in timeline:
        if not state.evaluated_until_us < item.ts_us <= until_us:
            continue
        _check_day_change(conn, device, engine, to_datetime(item.ts_us).date())
        if isinstance(item, CellSample):
            engine.observe_sample(item)
        elif isinstance(item, Temperatures):
            engine.observe_temperatures(item)
        else:
            engine.observe_alarms(item)
    state.evaluated_until_us = until_us

    result.opened_alerts += _apply_events(conn, device, engine.events)
    for alert in engine.unresolved:
        if alert.id in known_peaks and alert.peak_mv != known_peaks[alert.id]:
            conn.execute("UPDATE alerts SET peak_mv = %s WHERE id = %s", (alert.peak_mv, alert.id))
    conn.execute(
        "INSERT INTO alert_state(device_id, state) VALUES(%s, %s) "
        "ON CONFLICT (device_id) DO UPDATE SET state = excluded.state",
        (device.id, Jsonb(state.model_dump(mode="json"))),
    )


def _load_unresolved(conn: Connection, device: DeviceRow) -> list[OpenAlert]:
    rows = conn.execute(
        "SELECT id, rule, cell, peak_mv FROM alerts WHERE site_id = %s AND state <> 'resolved'",
        (device.site_id,),
    )
    return [OpenAlert(*row) for row in rows]


def _check_day_change(conn: Connection, device: DeviceRow, engine: Engine, day: date) -> None:
    previous = engine.state.day
    if previous is None or day > previous:
        engine.state.day = day
    if previous is None or day <= previous:
        return
    a3 = engine.params.a3
    median_mv, cell = _daily_rest(conn, device, engine.params, previous)
    earlier_mv, _ = _daily_rest(conn, device, engine.params, previous - timedelta(days=a3.days))
    engine.observe_day(previous, median_mv, earlier_mv, cell)


def _daily_rest(
    conn: Connection, device: DeviceRow, params: SiteParams, day: date
) -> tuple[float | None, int | None]:
    """Median rest delta of a UTC day and the cell farthest from the pack. None: too little data."""
    start = datetime.combine(day, datetime.min.time(), UTC)
    a1 = params.a1
    rows = conn.execute(
        "SELECT cell_mv, delta_mv FROM cell_samples WHERE device_id = %s AND ts >= %s AND ts < %s "
        "AND complete AND NOT clock_suspect AND delta_mv IS NOT NULL "
        "AND abs(current_a) < %s AND soc BETWEEN %s AND %s ORDER BY delta_mv",
        (device.id, start, start + timedelta(days=1), a1.max_current_a, a1.soc_min, a1.soc_max),
    ).fetchall()
    if len(rows) < A3_MIN_SAMPLES:
        return None, None
    middle = len(rows) // 2
    around_median = rows[max(0, middle - 50) : middle + 50]
    outliers = Counter(CellSample(0, tuple(row[0]), True).outlier_cell for row in around_median)
    return float(rows[middle][1]), outliers.most_common(1)[0][0]


def _apply_events(
    conn: Connection, device: DeviceRow, events: Sequence[Opened | Cleared]
) -> list[int]:
    opened = []
    for event in events:
        if isinstance(event, Opened):
            event.alert.id = open_alert(
                conn, device, event.alert.rule, event.alert.cell, to_datetime(event.at_us),
                event.alert.peak_mv, event.params,
            )  # fmt: skip
            if event.alert.id is not None:
                opened.append(event.alert.id)
        elif event.alert.id is not None:
            clear_alert(conn, event.alert.id, to_datetime(event.at_us), "Condition cleared")
    return opened


def open_alert(
    conn: Connection, device: DeviceRow, rule: str, cell: int | None, at: datetime,
    peak_mv: int | None, params: dict[str, Any],
) -> int | None:  # fmt: skip
    """None when the partial unique index already holds an unresolved alert."""
    row = conn.execute(
        "INSERT INTO alerts(tenant_id, site_id, rule, cell, severity, opened_at, peak_mv, params) "
        "VALUES(%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
        (device.tenant_id, device.site_id, rule, cell, RULES[rule].severity, at, peak_mv,
         Jsonb(params)),
    ).fetchone()  # fmt: skip
    if row is None:
        return None
    conn.execute(
        "INSERT INTO alert_events(alert_id, new_state, comment, at) VALUES(%s, 'open', %s, %s)",
        (row[0], "Raised by CellWatch", at),
    )
    return int(row[0])


def clear_alert(conn: Connection, alert_id: int, at: datetime, comment: str) -> None:
    conn.execute(
        "WITH old AS (SELECT id, state FROM alerts WHERE id = %(id)s AND state <> 'resolved' "
        "             FOR UPDATE), "
        "changed AS (UPDATE alerts a SET state = 'resolved', cleared_at = %(at)s FROM old "
        "            WHERE a.id = old.id) "
        "INSERT INTO alert_events(alert_id, old_state, new_state, comment, at) "
        "SELECT id, state, 'resolved', %(comment)s, %(at)s FROM old",
        {"id": alert_id, "at": at, "comment": comment},
    )


def _resolve_silent(conn: Connection, device: DeviceRow, now: datetime) -> None:
    rows = conn.execute(
        "SELECT id FROM alerts WHERE site_id = %s AND rule = 'A6' AND state <> 'resolved'",
        (device.site_id,),
    ).fetchall()
    for (alert_id,) in rows:
        clear_alert(conn, alert_id, now, "Data arrived again")


def check_silent_sites(conn: Connection, now: datetime, listening_since: datetime) -> list[int]:
    """A6 uses server time: a wrong device clock must neither cause nor hide it.

    ``listening_since`` prevents false alerts right after the server itself was down.
    """
    opened = []
    with conn.transaction():
        rows = conn.execute(
            "SELECT id, tenant_id, site_id, last_seen_at FROM devices "
            "WHERE last_seen_at < %s ORDER BY id FOR UPDATE",
            (now - timedelta(seconds=60),),
        ).fetchall()
        for device_id, tenant_id, site_id, last_seen in rows:
            limit = timedelta(seconds=load_params(conn, site_id).a6.silent_s)
            if now - max(last_seen, listening_since) < limit:
                continue
            device = DeviceRow(device_id, tenant_id, site_id)
            params = {"silent_s": int(limit.total_seconds()), "last_seen_at": last_seen.isoformat()}
            alert_id = open_alert(conn, device, "A6", None, now, None, params)
            if alert_id is not None:
                opened.append(alert_id)
    return opened


def reject_batch(conn: Connection, device: DeviceRow, reason: str, payload: bytes) -> None:
    with conn.transaction():
        conn.execute(
            "INSERT INTO rejected_batches(device_id, reason, payload) VALUES(%s, %s, %s)",
            (device.id, reason[:500], payload),
        )


def store_health(conn: Connection, device: DeviceRow, health: dict[str, Any]) -> None:
    """Merges, so that the last will ("offline") does not erase the last known values."""
    conn.execute(
        "UPDATE devices SET health = health || %s WHERE id = %s", (Jsonb(health), device.id)
    )
