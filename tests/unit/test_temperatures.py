"""Temperature frames become rows without touching the cell samples."""

from datetime import UTC, datetime, timedelta

import pytest

from cellwatch.dbc import PACK_STATUS_ID, TEMPERATURES_ID, load_dbc
from cellwatch.ingest.decode import Temperatures
from cellwatch.ingest.temperatures import decode_temperatures, to_row

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
NOW_US = int(NOW.timestamp()) * 1_000_000


def frame(*celsius: float) -> bytes:
    values = {f"Temp{index + 1}": value for index, value in enumerate(celsius)}
    return bytes(load_dbc().encode_message(TEMPERATURES_ID, values))


def test_only_complete_temperature_frames_are_decoded() -> None:
    frames = [
        (NOW_US, TEMPERATURES_ID, frame(24.1, 24.3, 54.0, 23.9)),
        (NOW_US + 1, PACK_STATUS_ID, bytes(8)),  # another message
        (NOW_US + 2, TEMPERATURES_ID, b"\x01\x02"),  # too short for the message
    ]
    (decoded,) = decode_temperatures(frames)
    assert decoded.ts_us == NOW_US
    # 0.1 degree steps are not exact in binary: 23.9 arrives as 23.900000000000002.
    assert decoded.celsius == pytest.approx((24.1, 24.3, 54.0, 23.9))


def test_row_names_the_hottest_sensor() -> None:
    row = to_row(7, Temperatures(NOW_US, (24.1, 24.3, 54.0, 23.9)), NOW)
    assert row == (7, NOW, [24.1, 24.3, 54.0, 23.9], 54.0, 3, False)


def test_equally_hot_sensors_name_the_first_like_the_alert_does() -> None:
    assert to_row(7, Temperatures(NOW_US, (30.0, 30.0, 20.0, 20.0)), NOW)[4] == 1


def test_negative_temperatures_survive() -> None:
    (temps,) = decode_temperatures([(NOW_US, TEMPERATURES_ID, frame(-12.5, -3.0, 0.0, -20.1))])
    assert to_row(1, temps, NOW)[3:5] == (0.0, 3)


def test_a_clock_that_runs_ahead_is_flagged() -> None:
    ahead = NOW_US + int(timedelta(minutes=6).total_seconds()) * 1_000_000
    barely = NOW_US + int(timedelta(minutes=4).total_seconds()) * 1_000_000
    assert to_row(1, Temperatures(ahead, (20.0,) * 4), NOW)[5] is True
    assert to_row(1, Temperatures(barely, (20.0,) * 4), NOW)[5] is False
