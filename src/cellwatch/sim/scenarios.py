"""Simulated fault scenarios. All numbers are invented for the demonstration."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    drift_cell: int | None = None
    drift_mv_per_hour: float = 0.0
    # The cap keeps the drift scenario a pure rest imbalance (A1) that never grows into A2.
    drift_max_mv: float = 0.0
    resistive_cell: int | None = None
    extra_resistance_mohm: float = 0.0
    hot_sensor: int | None = None
    hot_peak_c: float = 0.0
    missing_cell: int | None = None
    silent_after_s: int | None = None


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in (
        Scenario("healthy", "No fault"),
        Scenario(
            "drift",
            "Cell 7 slowly falls",
            drift_cell=7,
            drift_mv_per_hour=15.0,
            drift_max_mv=90.0,
        ),
        Scenario(
            "high_resistance",
            "Cell 5 sags only under load",
            resistive_cell=5,
            extra_resistance_mohm=10.0,
        ),
        Scenario("overtemp", "Sensor 2 heats up", hot_sensor=2, hot_peak_c=56.0),
        Scenario("sensor_missing", "Cell 12 reports 'not available'", missing_cell=12),
        Scenario("bus_silent", "The BMS stops sending after 60 s", silent_after_s=60),
    )
}
