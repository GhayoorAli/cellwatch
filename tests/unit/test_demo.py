"""The SIMULATED demo fleet: 25 sites that are plausible and different from each other."""

from collections import Counter
from dataclasses import asdict

import pytest

from cellwatch.dbc import CELL_NOT_AVAILABLE
from cellwatch.sim.bms import DAY, HOUR, REFERENCE, PackModel, Profile, _soc_at, household_current
from cellwatch.sim.demo import COMPANIES, SITES, DemoSite, _entry, build_model
from cellwatch.sim.scenarios import SCENARIOS

WITH_DEVICE = [site for site in SITES if site.device]


def test_fleet_has_25_sites_in_two_companies() -> None:
    assert len(SITES) == 25
    assert len({site.key for site in SITES}) == len({site.name for site in SITES}) == 25
    assert set(Counter(site.company for site in SITES)) == set(COMPANIES)
    assert [site.key for site in SITES if not site.device] == ["site17"]


def test_five_sites_send_every_second_like_the_protocol_says() -> None:
    assert [site.key for site in SITES if site.profile == REFERENCE and site.device] == [
        "site1", "site2", "site3", "site4", "site5",
    ]  # fmt: skip
    assert {site.profile.period_s for site in WITH_DEVICE if site.profile != REFERENCE} == {10}


@pytest.mark.parametrize("site", WITH_DEVICE, ids=lambda site: site.key)
def test_every_household_stays_in_a_plausible_range(site: DemoSite) -> None:
    socs = [_soc_at(second, site.profile) for second in range(0, DAY, 60)]
    assert min(socs) >= 15
    assert max(socs) <= 97
    # The midnight recalibration is the same small step as in the reference day.
    end = DAY + site.profile.shift_s  # this household's own midnight
    step = _soc_at(end - 1, site.profile) - _soc_at(end, site.profile)
    assert step == pytest.approx(_soc_at(DAY - 1) - _soc_at(DAY), abs=0.05)


@pytest.mark.parametrize("site", WITH_DEVICE, ids=lambda site: site.key)
def test_every_site_builds_a_model_from_its_stored_entry(site: DemoSite) -> None:
    entry = _entry(site, "dev-x", now_s=30 * HOUR)
    model = build_model(entry, drift_start_s=0)
    assert model.profile == site.profile
    frames = model.frames(0)
    assert len(frames) == 8
    cells = [mv for mv in model.cell_mv(12 * HOUR) if mv != CELL_NOT_AVAILABLE]
    assert all(2800 <= mv <= 3600 for mv in cells)


def test_changes_do_not_touch_the_named_scenarios() -> None:
    entry = _entry(next(s for s in SITES if s.key == "site21"), "dev-x", 0)
    assert build_model(entry, 0).scenario.drift_cell == 3
    assert SCENARIOS["drift"].drift_cell == 7


def test_silent_site_stops_three_hours_before_the_demo_starts() -> None:
    site = next(s for s in SITES if s.silent_hours_ago)
    now_s = 40 * HOUR
    model = build_model(_entry(site, "dev-x", now_s), 0)
    assert model.frames(now_s - 3 * HOUR - 10)
    assert not model.frames(now_s - 3 * HOUR)


def test_offline_site_has_history_but_no_agent() -> None:
    site = next(s for s in SITES if s.offline_hours_ago)
    entry = _entry(site, "dev-x", 40 * HOUR)
    assert not entry["agent"]
    assert build_model(entry, 0).frames(40 * HOUR - 6 * HOUR)
    assert not build_model(entry, 0).frames(40 * HOUR - 4 * HOUR)
    assert all(_entry(s, "dev-x", 0)["agent"] for s in WITH_DEVICE if s is not site)


def test_slow_bms_sends_only_every_tenth_second() -> None:
    model = PackModel(SCENARIOS["healthy"], 1, profile=Profile(period_s=10))
    assert [second for second in range(30) if model.frames(second)] == [0, 10, 20]


def test_shift_moves_the_day() -> None:
    late = Profile(shift_s=HOUR)
    assert household_current(10 * HOUR + 60) > 0 > household_current(10 * HOUR + 60, late) * 100
    assert household_current(11 * HOUR + 60, late) == household_current(10 * HOUR + 60)
    assert _soc_at(15 * HOUR, late) == _soc_at(14 * HOUR)


def test_reference_profile_is_the_old_fixed_day() -> None:
    assert asdict(REFERENCE) == {
        "charge_a": 16.0, "discharge_a": -18.0, "start_soc": 30.0, "shift_s": 0, "period_s": 1,
    }  # fmt: skip
