"""Stores every temperature frame as one row, so that temperature can be drawn as a chart."""

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from cellwatch.dbc import TEMPERATURES_ID
from cellwatch.ingest.decode import Temperatures, decode_frame

Connection = psycopg.Connection[Any]

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
FUTURE_TOLERANCE = timedelta(minutes=5)
BACKFILL_SQL = "SELECT ts, data FROM raw_frames WHERE device_id = %s AND can_id = %s ORDER BY ts"
COPY_SQL = "COPY temp_samples(device_id, ts, celsius, max_c, hottest, clock_suspect) FROM STDIN"
Row = tuple[int, datetime, list[float], float, int, bool]


def decode_temperatures(frames: Iterable[tuple[int, int, bytes]]) -> Iterator[Temperatures]:
    """``frames`` are (ts_us, can_id, data). Other IDs and frames that are too short are skipped."""
    for ts_us, can_id, data in frames:
        if can_id != TEMPERATURES_ID:
            continue
        decoded = decode_frame(ts_us, can_id, data)
        if isinstance(decoded, Temperatures):
            yield decoded


def to_row(device_id: int, temps: Temperatures, now: datetime) -> Row:
    at = EPOCH + timedelta(microseconds=temps.ts_us)
    hottest = max(temps.celsius)
    # The same sensor as in the alert: the first one, if two are equally hot.
    sensor = temps.celsius.index(hottest) + 1
    return (device_id, at, list(temps.celsius), hottest, sensor, at > now + FUTURE_TOLERANCE)


def store_temperatures(
    conn: Connection, device_id: int, temps: Iterable[Temperatures], now: datetime
) -> None:
    """A repeated frame changes nothing: the time of a frame is unique per device."""
    rows = [to_row(device_id, item, now) for item in temps]
    if not rows:
        return
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO temp_samples(device_id, ts, celsius, max_c, hottest, clock_suspect) "
            "VALUES(%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            rows,
        )


def backfill(conn: Connection, now: datetime | None = None) -> int:
    """Fills temp_samples from the raw frames that are still kept. Returns the number of rows.

    For installations that stored frames before this table existed. Raw frames are kept for
    7 days, so that is how far back it reaches.
    """
    now = now or datetime.now(UTC)
    count = 0
    devices = [row[0] for row in conn.execute("SELECT id FROM devices ORDER BY id")]
    for device_id in devices:
        # One device at a time: a week of temperature frames of one device fits in memory.
        frames = conn.execute(BACKFILL_SQL, (device_id, TEMPERATURES_ID)).fetchall()
        times = (((ts - EPOCH) // timedelta(microseconds=1), bytes(data)) for ts, data in frames)
        # The same frame can be stored twice, from two streams. Its time is the key here.
        unique = dict(times)
        decoded = decode_temperatures(
            (ts_us, TEMPERATURES_ID, data) for ts_us, data in unique.items()
        )
        with conn.cursor() as writer, writer.copy(COPY_SQL) as copy:
            for temps in decoded:
                copy.write_row(to_row(device_id, temps, now))
                count += 1
    return count
