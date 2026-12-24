from collections import Counter
from statistics import median

import pytest

from cellwatch.dbc import CELL_NOT_AVAILABLE, load_dbc
from cellwatch.sim.bms import HOUR, PackModel, household_current, open_circuit_mv
from cellwatch.sim.scenarios import SCENARIOS

LOAD_SECOND = 19 * HOUR
REST_SECOND = 23 * HOUR


def model(scenario: str, seed: int = 1) -> PackModel:
    return PackModel(SCENARIOS[scenario], seed)


def test_same_seed_gives_same_frames_and_other_seed_does_not() -> None:
    def frames(seed: int) -> list[bytes]:
        pack = model("drift", seed)
        return [f.data for second in range(300) for f in pack.frames(second)]

    assert frames(1) == frames(1)
    assert frames(1) != frames(2)


def test_message_rates_over_one_minute() -> None:
    counts = Counter(f.can_id for s in range(60) for f in model("healthy").frames(s))
    assert counts == {0x300: 60, 0x310: 60, 0x311: 60, 0x312: 60, 0x313: 60,
                      0x320: 12, 0x330: 60, 0x3F0: 6}  # fmt: skip


@pytest.mark.parametrize("hour", range(24))
def test_healthy_pack_stays_balanced(hour: int) -> None:
    cells = model("healthy").cell_mv(hour * HOUR)
    assert max(cells) - min(cells) < 40


def test_drift_lowers_cell_7_slowly_up_to_the_cap() -> None:
    pack = model("drift")
    assert max(pack.cell_mv(0)) - pack.cell_mv(0)[6] < 20
    after = pack.cell_mv(REST_SECOND)
    assert after.index(min(after)) == 6
    assert 80 < median(after) - after[6] < 100


def test_high_resistance_shows_only_under_load() -> None:
    pack = model("high_resistance")
    loaded, rest = pack.cell_mv(LOAD_SECOND), pack.cell_mv(REST_SECOND)
    assert loaded.index(min(loaded)) == 4
    assert max(loaded) - min(loaded) > 150
    assert max(rest) - min(rest) < 50


def test_overtemp_reaches_56_degrees() -> None:
    assert model("overtemp").temperatures(10)[1] < 30
    assert model("overtemp").temperatures(1200)[1] == 56.0


def test_missing_cell_is_sent_as_ffff() -> None:
    frame = next(f for f in model("sensor_missing").frames(1) if f.can_id == 0x312)
    assert load_dbc().decode_message(0x312, frame.data)["Cell12"] == CELL_NOT_AVAILABLE


def test_bus_silent_stops_after_a_minute() -> None:
    assert model("bus_silent").frames(59)
    assert not model("bus_silent").frames(60)


def test_current_is_positive_when_charging() -> None:
    assert household_current(12 * HOUR) > 0 > household_current(19 * HOUR)


def test_voltage_curve_is_monotonic() -> None:
    curve = [open_circuit_mv(soc) for soc in range(101)]
    assert curve == sorted(curve)


def test_drift_can_start_later() -> None:
    pack = PackModel(SCENARIOS["drift"], 1, drift_start_s=REST_SECOND)
    healthy = model("healthy")
    assert pack.cell_mv(REST_SECOND) == healthy.cell_mv(REST_SECOND)
    assert healthy.cell_mv(REST_SECOND + HOUR)[6] - pack.cell_mv(REST_SECOND + HOUR)[6] == 15
