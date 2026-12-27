"""Storage and alerts on a real TimescaleDB, as role cw_ingest."""

import random
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cellwatch.dbc import TEMPERATURES_ID
from cellwatch.ingest import store
from cellwatch.ingest.temperatures import backfill
from cellwatch.protocol.messages import Batch
from cellwatch.sim.bms import HOUR
from conftest import Database, Factory
from helpers import (
    START,
    Conn,
    alerts,
    simulated,
    store_all,
    stored_frames,
    stored_samples,
    stored_temperatures,
    to_batches,
)

FRAMES = simulated("healthy", 40)
BATCHES = to_batches(FRAMES, 25)


@pytest.fixture(scope="module")
def reference(database: Database, auth_dir: object) -> list[tuple[object, ...]]:
    with database.connect() as admin_conn, database.connect("cw_ingest") as conn:
        device = Factory(admin_conn, auth_dir / "passwd").company().device  # type: ignore[operator]
        store_all(conn, device, BATCHES)
        assert stored_frames(conn, device.id) == FRAMES
        return stored_samples(conn, device.id)


def test_reference_is_complete(reference: list[tuple[object, ...]]) -> None:
    assert len(reference) == 40
    assert all(row[-1] and row[5] is not None for row in reference)


@settings(
    max_examples=25, deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)  # fmt: skip
@given(data=st.data())
def test_any_mix_of_lost_repeated_and_reordered_batches_gives_the_same_tables(
    factory: Factory, ingest_conn: Conn, reference: list[tuple[object, ...]], data: st.DataObject
) -> None:
    """A lost batch is one that arrives only in the last round, after the device resent it."""
    device = factory.company().device
    noise = data.draw(st.lists(st.sampled_from(range(len(BATCHES))), max_size=15))
    final = data.draw(st.permutations(range(len(BATCHES))))
    store_all(ingest_conn, device, [BATCHES[i] for i in [*noise, *final]])
    assert stored_frames(ingest_conn, device.id) == FRAMES
    assert stored_samples(ingest_conn, device.id) == reference
    # The simulated BMS sends its temperatures every 5 s: 8 frames in 40 s, each stored once.
    temperatures = stored_temperatures(ingest_conn, device.id)
    sent = [store.to_datetime(ts) for _, ts, can_id, _ in FRAMES if can_id == TEMPERATURES_ID]
    assert len(sent) == 8
    assert [row[0] for row in temperatures] == sent


def test_temperatures_keep_every_sensor_and_name_the_hottest(
    factory: Factory, ingest_conn: Conn
) -> None:
    device = factory.company().device
    # The simulated fault heats sensor 2 within ten minutes. Start after that.
    store_all(ingest_conn, device, to_batches(simulated("overtemp", 10, start_second=900)))
    rows = stored_temperatures(ingest_conn, device.id)
    assert len(rows) == 2
    for _, celsius, max_c, hottest, clock_suspect in rows:
        assert len(celsius) == 4
        assert (hottest, clock_suspect) == (2, False)
        assert max_c == pytest.approx(max(celsius)) == pytest.approx(56.0, abs=0.01)


def test_temperatures_from_a_fast_clock_are_flagged(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    ahead = datetime.now(UTC) + timedelta(hours=2)
    store_all(ingest_conn, device, to_batches(simulated("healthy", 10, ahead)))
    assert {row[-1] for row in stored_temperatures(ingest_conn, device.id)} == {True}


def test_backfill_gives_the_same_rows_as_live_ingest(factory: Factory, ingest_conn: Conn) -> None:
    """An installation that stored frames before the table existed gets the same temperatures."""
    device = factory.company().device
    store_all(ingest_conn, device, to_batches(FRAMES))
    live = stored_temperatures(ingest_conn, device.id)
    assert len(live) == 8
    # The same temperature frames again under another stream: the backfill must not store a
    # temperature twice, because its key is the time of the frame.
    factory.conn.execute(
        "INSERT INTO raw_frames SELECT device_id, %s, seq, ts, can_id, data FROM raw_frames "
        "WHERE device_id = %s AND can_id = %s",
        (uuid4(), device.id, TEMPERATURES_ID),
    )
    factory.conn.execute("DELETE FROM temp_samples")
    assert backfill(factory.conn) >= 8
    assert stored_temperatures(factory.conn, device.id) == live


def test_repeated_batch_only_changes_counters(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    first = store.process_batch(ingest_conn, device, BATCHES[0])
    again = store.process_batch(ingest_conn, device, BATCHES[0])
    assert (first.inserted, first.duplicates) == (25, 0)
    assert (again.inserted, again.duplicates) == (0, 25)
    counters = _counters(ingest_conn, device.id)
    assert (counters["frames"], counters["duplicates"], counters["batches"]) == (25, 25, 2)


def _counters(conn: Conn, device_id: int) -> dict[str, int]:
    row = conn.execute("SELECT counters FROM devices WHERE id = %s", (device_id,)).fetchone()
    assert row
    result: dict[str, int] = row[0]
    return result


def test_two_streams_may_use_the_same_numbers(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    later = simulated("healthy", 10, START + timedelta(hours=1))
    store_all(ingest_conn, device, [*to_batches(FRAMES[:50]), *to_batches(later)])
    assert len(stored_frames(ingest_conn, device.id)) == 50 + len(later)


def test_unknown_ids_are_stored_raw_and_counted(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    us = store.to_us(START)
    (batch,) = to_batches([(1, us, 0x555, "0102"), (2, us + 1, 0x310, "e40ce50ce30ce60c")])
    store.process_batch(ingest_conn, device, batch)
    store.process_batch(ingest_conn, device, batch)
    assert len(stored_frames(ingest_conn, device.id)) == 2
    assert _counters(ingest_conn, device.id)["unknown_ids"] == 1


def test_dropped_frames_are_a_running_total(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    batch = BATCHES[0].model_copy(update={"dropped_before": 120})
    store.process_batch(ingest_conn, device, batch)
    store.process_batch(ingest_conn, device, batch)
    total = _counters(ingest_conn, device.id)["dropped_by_stream"]
    assert total == {str(batch.stream_id): 120}


def test_samples_from_a_fast_clock_are_flagged_and_not_evaluated(
    factory: Factory, ingest_conn: Conn
) -> None:
    device = factory.company().device
    now = START + timedelta(hours=8)
    future = simulated("drift", 700, now + timedelta(minutes=6), 22 * HOUR)
    for batch in to_batches(future):
        store.process_batch(ingest_conn, device, batch, now)
    flags = ingest_conn.execute(
        "SELECT DISTINCT clock_suspect FROM cell_samples WHERE device_id = %s", (device.id,)
    ).fetchall()
    assert flags == [(True,)]
    # After the clock is corrected, monitoring continues at once.
    good = simulated("drift", 700, now - timedelta(seconds=700), 22 * HOUR)
    for batch in to_batches(good):
        store.process_batch(ingest_conn, device, batch, now)
    assert alerts(ingest_conn, device.site_id) == [("A1", 7, "open")]


def test_clock_jump_inside_one_batch(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    old = simulated("healthy", 3, datetime(1970, 1, 1, tzinfo=UTC))
    new = [(seq + len(old), *rest) for seq, *rest in simulated("healthy", 3)]
    store_all(ingest_conn, device, to_batches([*old, *new]))  # type: ignore[list-item]
    assert len(stored_samples(ingest_conn, device.id)) == 6


@pytest.mark.parametrize("batch_size", [7, 300])
def test_drift_gives_one_alert_for_cell_7_at_the_frame_time(
    factory: Factory, ingest_conn: Conn, batch_size: int
) -> None:
    device = factory.company().device
    # Delivered "now", long after the frames were recorded, like after an outage.
    frames = simulated("drift", 1200 if batch_size == 7 else 2400, start_second=22 * HOUR)
    assert len(store_all(ingest_conn, device, to_batches(frames, batch_size))) == 1
    row = ingest_conn.execute(
        "SELECT rule, cell, severity, state, opened_at, peak_mv, params FROM alerts "
        "WHERE site_id = %s", (device.site_id,),
    ).fetchall()  # fmt: skip
    assert len(row) == 1
    rule, cell, severity, state, opened_at, peak_mv, params = row[0]
    assert (rule, cell, severity, state) == ("A1", 7, "warning", "open")
    assert opened_at - START == pytest.approx(timedelta(seconds=600), abs=timedelta(seconds=1))
    assert 80 < peak_mv < 110
    assert params["limit_mv"] == 50


def test_no_second_unresolved_alert_even_if_the_engine_asks(
    factory: Factory, ingest_conn: Conn
) -> None:
    device = factory.company().device
    for cell in (7, None):
        first = store.open_alert(ingest_conn, device, "A1", cell, START, 60, {})
        second = store.open_alert(ingest_conn, device, "A1", cell, START, 60, {})
        assert first is not None
        assert second is None


def test_a3_growing_imbalance(factory: Factory, ingest_conn: Conn, database: Database) -> None:
    device = factory.company().device
    day8 = START + timedelta(days=7)
    with database.connect() as conn:
        for start, drop in ((START, 5), (day8, 25)):
            conn.execute(
                "INSERT INTO cell_samples(device_id, ts, cell_mv, delta_mv, min_cell, max_cell, "
                "current_a, soc, complete) SELECT %s, %s + n * interval '1 minute', "
                "array_fill(3300, ARRAY[8]) || (3300 - %s) || array_fill(3300, ARRAY[7]), %s, 9, "
                "1, 0, 50, true FROM generate_series(0, 1400) n",
                (device.id, start, drop, drop),
            )
    store_all(ingest_conn, device, to_batches(simulated("healthy", 5, day8 + timedelta(hours=23))))
    assert alerts(ingest_conn, device.site_id) == []
    next_day = [(s + 1000, *r) for s, *r in simulated("healthy", 5, day8 + timedelta(days=1))]
    store_all(ingest_conn, device, to_batches(next_day))  # type: ignore[arg-type]
    assert alerts(ingest_conn, device.site_id) == [("A3", 9, "open")]


def test_a6_uses_server_time_and_resolves_on_late_data(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    contact = datetime.now(UTC)
    store.process_batch(ingest_conn, device, BATCHES[0], contact)
    long_ago = contact - timedelta(days=1)

    def check(minutes: float, since: datetime = long_ago) -> list[int]:
        opened = store.check_silent_sites(ingest_conn, contact + timedelta(minutes=minutes), since)
        rows = ingest_conn.execute(
            "SELECT id FROM alerts WHERE site_id = %s AND id = ANY(%s)", (device.site_id, opened)
        )
        return [r[0] for r in rows]

    assert check(14.9) == []
    assert check(15.1, since=contact + timedelta(minutes=10)) == [], "the server was down itself"
    assert len(check(15.1)) == 1
    assert check(16) == [], "only one unresolved alert"
    # The frames of this batch are old. The site is still no longer silent.
    store.process_batch(ingest_conn, device, BATCHES[1], contact + timedelta(minutes=17))
    assert alerts(ingest_conn, device.site_id) == [("A6", None, "resolved")]


def test_site_that_never_reported_is_not_silent(factory: Factory, ingest_conn: Conn) -> None:
    device = factory.company().device
    store.check_silent_sites(ingest_conn, datetime.now(UTC), START)
    assert alerts(ingest_conn, device.site_id) == []


def test_crash_before_commit_keeps_the_timers(factory: Factory, ingest_conn: Conn) -> None:
    """A rolled back batch must be evaluated again, exactly once."""
    device = factory.company().device
    batches: list[Batch] = to_batches(simulated("drift", 900, start_second=22 * HOUR), 100)
    rng = random.Random(1)
    for batch in batches:
        while rng.random() < 0.3:
            with pytest.raises(ZeroDivisionError), ingest_conn.transaction():
                store.process_batch(ingest_conn, device, batch)
                raise ZeroDivisionError
        store.process_batch(ingest_conn, device, batch)
    assert alerts(ingest_conn, device.site_id) == [("A1", 7, "open")]
