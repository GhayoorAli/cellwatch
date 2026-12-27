"""Template environment and formatting."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.templating import Jinja2Templates

from cellwatch.alerts.rules import RULES
from cellwatch.api.cells import find_outlier

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def ago(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = int((datetime.now(UTC) - value).total_seconds())
    if seconds < 5:
        return "now"
    for size, unit in ((86_400, "d"), (3600, "h"), (60, "min")):
        if seconds >= 2 * size:
            return f"{seconds // size} {unit} ago"
    return f"{seconds} s ago"


def utc(value: datetime | None) -> str:
    return "" if value is None else value.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")


BAR_HEIGHT = 120


def cell_bars(site: Any) -> list[dict[str, Any]]:
    """Geometry of the 16 bars. The axis is zoomed around the pack, or 10 mV would be invisible."""
    values = [mv for mv in site.cell_mv if mv is not None]
    if not values:
        return []
    low, high = min(values), max(values)
    margin = max(20, (high - low) // 2)
    floor, top = low - margin, high + margin
    # Colour says health, not rank: "highest" is not "best". Same rule as the summary above.
    found = find_outlier(site.cell_mv)
    issue = found.cell if found else None
    bars = []
    for index, mv in enumerate(site.cell_mv):
        cell = index + 1
        height = 0 if mv is None else round((mv - floor) / (top - floor) * BAR_HEIGHT, 1)
        kind = "low" if cell == site.min_cell else "high" if cell == site.max_cell else ""
        bars.append({"cell": cell, "mv": mv, "height": height, "y": BAR_HEIGHT - height,
                     "kind": kind, "issue": cell == issue})  # fmt: skip
    return bars


PARAM_LABELS = {
    "limit_mv": "Limit (mV)",
    "limit_c": "Limit (°C)",
    "duration_s": "Must last (s)",
    "max_current_a": "Rest means below (A)",
    "soc_min": "SoC from (%)",
    "soc_max": "SoC to (%)",
    "clear_after_s": "Clears after (s)",
    "days": "Compared with (days ago)",
    "silent_s": "No data for (s)",
    "sensor": "Sensor",
    "celsius": "Temperature (°C)",
    "alarm_bits": "Alarm bits",
    "median_mv": "Median that day (mV)",
    "earlier_median_mv": "Earlier median (mV)",
    "last_seen_at": "Last contact",
}

templates.env.filters["ago"] = ago
templates.env.filters["utc"] = utc
templates.env.globals["RULES"] = RULES
templates.env.globals["PARAM_LABELS"] = PARAM_LABELS
templates.env.globals["cell_bars"] = cell_bars
