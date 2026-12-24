from collections.abc import Iterable
from datetime import date

import pytest

from cellwatch.alerts.engine import Cleared, Engine, EngineState, OpenAlert, Opened
from cellwatch.alerts.rules import RestImbalance, SiteParams, site_params
from cellwatch.ingest.assemble import CellSample
from cellwatch.ingest.decode import Alarms, Temperatures

S = 1_000_000


def engine(*unresolved: OpenAlert, params: SiteParams | None = None) -> Engine:
    return Engine(params or SiteParams(), EngineState(), list(unresolved))


def sample(
    second: float, delta: int, *, cell: int = 7, current: float | None = 0.0, soc: int = 50,
    complete: bool = True,
) -> CellSample:  # fmt: skip
    cells = [3300] * 16
    cells[cell - 1] -= delta
    return CellSample(round(second * S), tuple(cells), complete, current, soc)


def feed(e: Engine, samples: Iterable[CellSample]) -> list[tuple[str, str, int | None, int]]:
    e.events.clear()
    for item in samples:
        e.observe_sample(item)
    return [
        ("open" if isinstance(x, Opened) else "clear", x.alert.rule, x.alert.cell, x.at_us // S)
        for x in e.events
    ]


def steady(start: int, end: int, delta: int, **kwargs: object) -> list[CellSample]:
    return [sample(t, delta, **kwargs) for t in range(start, end + 1)]  # type: ignore[arg-type]


# A1


def test_a1_below_and_at_the_limit_is_quiet() -> None:
    assert feed(engine(), steady(0, 2000, 49)) == []
    assert feed(engine(), steady(0, 2000, 50)) == []


def test_a1_above_the_limit_opens_after_exactly_ten_minutes_with_the_cell() -> None:
    assert feed(engine(), steady(0, 599, 51)) == []
    assert feed(engine(), steady(0, 600, 51)) == [("open", "A1", 7, 600)]


def test_a1_opens_once() -> None:
    assert len(feed(engine(), steady(0, 5000, 60))) == 1


@pytest.mark.parametrize(
    ("condition", "opens"),
    [
        ({"current": 1.9}, True), ({"current": 2.0}, False), ({"current": -1.9}, True),
        ({"current": -2.0}, False), ({"current": None}, False),
        ({"soc": 19}, False), ({"soc": 20}, True), ({"soc": 90}, True), ({"soc": 91}, False),
        ({"complete": False}, False),
    ],
)  # fmt: skip
def test_a1_rest_condition(condition: dict[str, object], opens: bool) -> None:
    assert bool(feed(engine(), steady(0, 700, 60, **condition))) == opens


def test_a1_short_load_restarts_the_timer() -> None:
    samples = [*steady(0, 500, 60), sample(501, 60, current=10), *steady(502, 1101, 60)]
    assert feed(engine(), samples) == []
    assert feed(engine(), [*samples, sample(1102, 60)]) == [("open", "A1", 7, 1102)]


def test_a_data_hole_restarts_the_timer() -> None:
    assert feed(engine(), [*steady(0, 300, 60), *steady(361, 900, 60)]) == []
    joined = [*steady(0, 300, 60), *steady(360, 900, 60)]
    assert feed(engine(), joined) == [("open", "A1", 7, 600)]


def test_the_most_frequent_cell_is_named() -> None:
    noisy = [sample(t, 60, cell=3 if t % 10 == 0 else 7) for t in range(601)]
    assert feed(engine(), noisy) == [("open", "A1", 7, 600)]


def test_a_second_cell_gets_its_own_alert() -> None:
    events = feed(engine(), [*steady(0, 700, 60), *steady(701, 2500, 60, cell=9)])
    assert [(kind, cell) for kind, _, cell, _ in events] == [("open", 7), ("open", 9)]


# Clearing


def test_clears_after_ten_minutes_below_80_percent() -> None:
    alert = OpenAlert(1, "A1", 7, 60)
    assert feed(engine(alert), steady(0, 2000, 40)) == []  # 40 is exactly 80 %
    alert = OpenAlert(1, "A1", 7, 60)
    assert feed(engine(alert), steady(0, 599, 39)) == []
    assert feed(engine(alert), steady(0, 600, 39)) == [("clear", "A1", 7, 600)]


def test_no_flapping_around_the_limit() -> None:
    wave = [sample(t, 60 if t % 900 < 700 else 45) for t in range(20_000)]
    assert len(feed(engine(), wave)) == 1


def test_clearing_restarts_when_the_delta_rises_again() -> None:
    alert = OpenAlert(1, "A1", 7, 60)
    samples = [*steady(0, 500, 10), sample(501, 45), *steady(502, 1101, 10)]
    assert feed(engine(alert), samples) == []


def test_alert_can_open_again_after_it_cleared() -> None:
    kinds = feed(engine(), [*steady(0, 700, 60), *steady(701, 1400, 5), *steady(1401, 2100, 60)])
    assert [k[0] for k in kinds] == ["open", "clear", "open"]


def test_peak_is_tracked() -> None:
    e = engine()
    feed(e, [*steady(0, 700, 60), sample(701, 88), sample(702, 60)])
    assert e.unresolved[0].peak_mv == 88


# A2


def test_a2_needs_more_than_150_mv_for_two_minutes_under_any_load() -> None:
    assert feed(engine(), steady(0, 1000, 150, current=30)) == []
    assert feed(engine(), steady(0, 119, 151, current=30)) == []
    assert feed(engine(), steady(0, 120, 151, current=30)) == [("open", "A2", 7, 120)]


# A3


@pytest.mark.parametrize(("today", "opens"), [(24.9, False), (25.0, False), (25.1, True)])
def test_a3_limit(today: float, opens: bool) -> None:
    e = engine()
    e.observe_day(date(2026, 12, 8), today, 10.0, 7)
    assert bool(e.events) == opens


def test_a3_needs_both_days_and_clears_below_80_percent() -> None:
    e = engine()
    e.observe_day(date(2026, 12, 8), 40.0, None, 7)
    assert not e.events
    e.observe_day(date(2026, 12, 8), 40.0, 10.0, 7)
    e.observe_day(date(2026, 12, 9), 22.0, 10.0, 7)  # growth 12 is exactly 80 %
    assert len(e.events) == 1
    e.observe_day(date(2026, 12, 10), 21.9, 10.0, 7)
    assert isinstance(e.events[-1], Cleared)


# A4 and A5


def temperatures(e: Engine, start: int, end: int, celsius: float) -> int:
    for t in range(start, end + 1, 5):
        e.observe_temperatures(Temperatures(t * S, (25.0, celsius, 25.0, 25.0)))
    return len(e.events)


def test_a4_limit_duration_and_sensor() -> None:
    assert temperatures(engine(), 0, 600, 50.0) == 0
    assert temperatures(engine(), 0, 55, 50.1) == 0
    e = engine()
    assert temperatures(e, 0, 60, 50.1) == 1
    opened = e.events[0]
    assert isinstance(opened, Opened)
    assert (opened.params["sensor"], opened.severity) == (2, "critical")
    assert temperatures(e, 65, 1000, 45.0) == 1, "45 is not below the clearing margin"
    assert temperatures(e, 1005, 1605, 44.9) == 2


def test_a5_opens_at_once_and_clears_after_ten_minutes() -> None:
    e = engine()
    e.observe_alarms(Alarms(0, 0))
    assert not e.events
    e.observe_alarms(Alarms(S, 0x8))
    opened = e.events[0]
    assert isinstance(opened, Opened)
    assert opened.params["alarm_bits"] == "0x00000008"
    for t in range(2, 603):
        e.observe_alarms(Alarms(t * S, 0))
    assert isinstance(e.events[-1], Cleared)


# State and parameters


def test_restart_at_any_point_changes_nothing() -> None:
    samples = [*steady(0, 700, 60), *steady(701, 1500, 5)]
    expected = feed(engine(), samples)
    e, seen = engine(), []
    for item in samples:
        seen += feed(e, [item])
        e = Engine(e.params, EngineState.model_validate_json(e.state.model_dump_json()),
                   e.unresolved)  # fmt: skip
    assert seen == expected


def test_site_thresholds_replace_defaults_and_are_stored_with_the_alert() -> None:
    params = site_params({"A1": RestImbalance(limit_mv=20, duration_s=30).model_dump()})
    e = engine(params=params)
    assert feed(e, steady(0, 30, 21)) == [("open", "A1", 7, 30)]
    opened = e.events[0]
    assert isinstance(opened, Opened)
    assert (opened.params["limit_mv"], opened.params["duration_s"]) == (20, 30)
