"""One sentence above the cell bars: which cell stands out, and the likely reason.

The offset is measured. The reason is a hint from one comparison (the same cell at the last rest),
not a diagnosis, and the page says so.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import median

from cellwatch.alerts.rules import SiteParams

# Below this a cell is level with the others. Healthy packs show 2 to 5 mV of noise, and 15 mV is
# also the default step that the growing-imbalance rule treats as a real change.
LEVEL_MV = 15
# One cell is "the" cause only if it is clearly further out than the next one.
CLEARLY = 2

Cells = Sequence[int | None]


@dataclass(frozen=True)
class Outlier:
    cell: int
    offset_mv: int  # against the median of the pack; negative means below


@dataclass(frozen=True)
class RestSample:
    ts: datetime
    cell_mv: Cells


@dataclass(frozen=True)
class CellSummary:
    level: str  # "ok", "notice" or "bad"
    headline: str
    reason: str


def offsets(cell_mv: Cells) -> dict[int, int]:
    """Distance of every measured cell from the median, by cell number."""
    known = {index + 1: mv for index, mv in enumerate(cell_mv) if mv is not None}
    if not known:
        return {}
    middle = median(known.values())
    return {cell: round(mv - middle) for cell, mv in known.items()}


def find_outlier(cell_mv: Cells) -> Outlier | None:
    """The single cell that is away from the pack, or None if there is no such cell."""
    ranked = sorted(offsets(cell_mv).items(), key=lambda item: abs(item[1]), reverse=True)
    if len(ranked) < 3:
        return None
    (cell, offset), (_, runner_up) = ranked[0], ranked[1]
    if abs(offset) < LEVEL_MV or abs(offset) < CLEARLY * abs(runner_up):
        return None
    return Outlier(cell, offset)


def under_load(current_a: float | None, params: SiteParams) -> bool:
    return current_a is not None and abs(current_a) >= params.a1.max_current_a


def _missing(cell_mv: Cells) -> str:
    cells = [str(index + 1) for index, mv in enumerate(cell_mv) if mv is None]
    if not cells:
        return ""
    if len(cells) == 1:
        return f"Cell {cells[0]} sends no voltage"
    return f"Cells {', '.join(cells[:-1])} and {cells[-1]} send no voltage"


def _side(offset_mv: int) -> str:
    return "above" if offset_mv > 0 else "below"


def _at_rest(offset_mv: int) -> str:
    if offset_mv < 0:
        return "this cell itself holds less charge: a weak or drifting cell"
    return "this cell itself holds more charge: the pack is out of balance"


def _under_load(found: Outlier, current_a: float, rest: RestSample | None) -> str:
    charging = current_a > 0
    phase = f"The battery is {'charging' if charging else 'discharging'} at {abs(current_a):.1f} A."
    before = offsets(rest.cell_mv).get(found.cell) if rest else None
    if rest is None or before is None:
        return (
            f"{phase} There is no resting measurement of this cell in the last 24 hours, so a "
            "weak cell and a poor connection cannot be told apart yet."
        )
    when = rest.ts.astimezone(UTC).strftime("%d %b, %H:%M UTC")
    if abs(before) >= LEVEL_MV:
        return (
            f"{phase} At the last rest ({when}) it was already {abs(before)} mV {_side(before)} "
            f"the others, so {_at_rest(before)}."
        )
    if charging == (found.offset_mv > 0):
        return (
            f"{phase} At the last rest ({when}) it was level with the others, so the deviation "
            "appears only while current flows: extra resistance in this cell or its connection."
        )
    return (
        f"{phase} At the last rest ({when}) it was level with the others, but the deviation is "
        "not in the direction that extra resistance would cause. The cause is unclear."
    )


def _reason(
    found: Outlier, current_a: float | None, params: SiteParams, rest: RestSample | None
) -> str:
    if current_a is None:
        return "The current is unknown, so the cause cannot be narrowed down."
    if not under_load(current_a, params):
        cause = _at_rest(found.offset_mv)
        return f"The battery is resting, so no current distorts the reading: {cause}."
    return _under_load(found, current_a, rest)


def summarise(
    cell_mv: Cells, current_a: float | None, params: SiteParams, rest: RestSample | None = None
) -> CellSummary | None:
    """``rest`` is the last sample without current. It is only needed for an outlier under load."""
    distances = offsets(cell_mv)
    if not distances:
        return None
    missing = _missing(cell_mv)
    found = find_outlier(cell_mv)
    if found is not None:
        level = "bad" if abs(found.offset_mv) >= params.a2.limit_mv else "notice"
        side = _side(found.offset_mv)
        headline = f"Cell {found.cell} is {abs(found.offset_mv)} mV {side} the other cells"
        reason = _reason(found, current_a, params, rest)
        return CellSummary(level, headline, f"{reason} {missing}.".strip() if missing else reason)
    known = [mv for mv in cell_mv if mv is not None]
    spread = max(known) - min(known)  # not from the offsets: they are rounded
    if missing:
        return CellSummary(
            "notice", missing,
            f"The other {len(distances)} cells are within {spread} mV of each other. A missing "
            "value comes from the sensor or its wire, not from the cell.",
        )  # fmt: skip
    if spread < LEVEL_MV:
        return CellSummary(
            "ok", "No cell stands out",
            f"All {len(distances)} cells are within {spread} mV of each other.",
        )  # fmt: skip
    low = min(distances, key=lambda cell: distances[cell])
    high = max(distances, key=lambda cell: distances[cell])
    return CellSummary(
        "notice", f"The cells are spread over {spread} mV",
        f"No single cell is responsible. Cell {low} is the lowest and cell {high} the highest.",
    )  # fmt: skip
