"""The sentence above the cell bars: which cell stands out and the likely reason."""

from datetime import UTC, datetime

import pytest

from cellwatch.alerts.rules import SiteParams, site_params
from cellwatch.api.cells import LEVEL_MV, Outlier, RestSample, find_outlier, offsets, summarise

PARAMS = SiteParams()
REST_AT = datetime(2026, 12, 26, 14, 2, tzinfo=UTC)


def pack(base: int = 3300, **cells: int | None) -> list[int | None]:
    """16 cells with 1 mV of spread. ``c5=3460`` sets cell 5."""
    values: list[int | None] = [base + index % 2 for index in range(16)]
    for name, mv in cells.items():
        values[int(name[1:]) - 1] = mv
    return values


LEVEL = RestSample(REST_AT, pack())


def test_offsets_are_measured_against_the_median() -> None:
    distances = offsets(pack(c5=3460))
    assert distances[5] in (159, 160)
    assert max(abs(mv) for cell, mv in distances.items() if cell != 5) <= 1


def test_healthy_pack_names_no_cell() -> None:
    assert find_outlier(pack()) is None
    summary = summarise(pack(), 16.0, PARAMS)
    assert summary is not None
    assert (summary.level, summary.headline) == ("ok", "No cell stands out")
    assert "All 16 cells are within 1 mV" in summary.reason


def test_noise_just_below_the_level_is_not_an_outlier() -> None:
    assert find_outlier(pack(c3=3300 + LEVEL_MV - 2)) is None
    assert find_outlier(pack(c3=3300 + LEVEL_MV + 2)) == Outlier(3, LEVEL_MV + 1)


def test_no_measurement_gives_no_summary() -> None:
    assert summarise([], None, PARAMS) is None
    assert summarise([None] * 16, 0.0, PARAMS) is None


@pytest.mark.parametrize(
    ("current", "mv", "side", "phase"),
    [(16.0, 3463, "above", "charging at 16.0 A"), (-18.0, 3119, "below", "discharging at 18.0 A")],
)
def test_resistance_shows_only_under_current(
    current: float, mv: int, side: str, phase: str
) -> None:
    summary = summarise(pack(c5=mv), current, PARAMS, LEVEL)
    assert summary is not None
    assert summary.level == "bad"  # above the strong-imbalance limit of 150 mV
    assert summary.headline.startswith("Cell 5 is ")
    assert summary.headline.endswith(f"mV {side} the other cells")
    assert phase in summary.reason
    assert "26 Dec, 14:02 UTC" in summary.reason
    assert "extra resistance in this cell or its connection" in summary.reason


def test_cell_that_was_already_low_at_rest_is_a_weak_cell() -> None:
    rest = RestSample(REST_AT, pack(c7=3212))
    summary = summarise(pack(c7=3209), -18.0, PARAMS, rest)
    assert summary is not None
    assert summary.level == "notice"
    assert "Cell 7 is 9" in summary.headline
    assert "already 88 mV below the others" in summary.reason
    assert "weak or drifting cell" in summary.reason
    assert "resistance" not in summary.reason


def test_low_cell_at_rest_needs_no_comparison() -> None:
    summary = summarise(pack(c12=3230), 0.4, PARAMS)
    assert summary is not None
    assert "The battery is resting" in summary.reason
    assert "holds less charge" in summary.reason


def test_high_cell_at_rest_means_out_of_balance() -> None:
    summary = summarise(pack(c2=3380), 0.0, PARAMS)
    assert summary is not None
    assert "above the other cells" in summary.headline
    assert "holds more charge" in summary.reason


def test_without_a_rest_sample_the_cause_stays_open() -> None:
    summary = summarise(pack(c5=3463), 16.0, PARAMS, None)
    assert summary is not None
    assert "cannot be told apart yet" in summary.reason
    assert "resistance in" not in summary.reason


def test_rest_sample_without_this_cell_counts_as_no_comparison() -> None:
    summary = summarise(pack(c5=3463), 16.0, PARAMS, RestSample(REST_AT, pack(c5=None)))
    assert summary is not None
    assert "cannot be told apart yet" in summary.reason


def test_deviation_against_the_current_is_not_called_resistance() -> None:
    summary = summarise(pack(c5=3463), -18.0, PARAMS, LEVEL)  # high while discharging
    assert summary is not None
    assert "The cause is unclear" in summary.reason


def test_unknown_current() -> None:
    summary = summarise(pack(c5=3463), None, PARAMS)
    assert summary is not None
    assert "current is unknown" in summary.reason


def test_two_cells_out_name_no_single_cell() -> None:
    summary = summarise(pack(c3=3240, c9=3362), 0.0, PARAMS)
    assert summary is not None
    assert summary.level == "notice"
    assert summary.headline == "The cells are spread over 122 mV"
    assert "Cell 3 is the lowest and cell 9 the highest" in summary.reason


def test_missing_sensor_is_named() -> None:
    summary = summarise(pack(c9=None), 5.0, PARAMS)
    assert summary is not None
    assert (summary.level, summary.headline) == ("notice", "Cell 9 sends no voltage")
    assert "The other 15 cells are within 1 mV" in summary.reason


def test_missing_sensor_is_added_to_an_outlier() -> None:
    summary = summarise(pack(c5=3120, c9=None, c10=None), 0.0, PARAMS)
    assert summary is not None
    assert summary.headline.startswith("Cell 5 is ")
    assert summary.reason.endswith("Cells 9 and 10 send no voltage.")


def test_site_limit_decides_the_level() -> None:
    strict = site_params({"A2": {"limit_mv": 60}})
    assert summarise(pack(c7=3212), 0.0, PARAMS).level == "notice"  # type: ignore[union-attr]
    assert summarise(pack(c7=3212), 0.0, strict).level == "bad"  # type: ignore[union-attr]
