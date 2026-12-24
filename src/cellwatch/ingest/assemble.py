"""Builds one cell sample from the four voltage frames of a measurement."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import median

from cellwatch.dbc import CELL_COUNT
from cellwatch.ingest.decode import CellVoltages, Decoded, PackStatus

SAMPLE_WINDOW_US = 500_000
STATUS_BEFORE_US = 1_500_000
STATUS_AFTER_US = 500_000


@dataclass(frozen=True)
class CellSample:
    ts_us: int  # time of the first voltage frame
    cell_mv: tuple[int | None, ...]
    complete: bool
    current_a: float | None = None
    soc: int | None = None

    @property
    def available(self) -> dict[int, int]:
        """Cell number (1 to 16) to mV."""
        return {i + 1: mv for i, mv in enumerate(self.cell_mv) if mv is not None}

    @property
    def min_cell(self) -> int | None:
        cells = self.available
        return min(cells, key=lambda c: cells[c]) if cells else None

    @property
    def max_cell(self) -> int | None:
        cells = self.available
        return max(cells, key=lambda c: cells[c]) if cells else None

    @property
    def delta_mv(self) -> int | None:
        cells = self.available.values()
        return max(cells) - min(cells) if len(cells) >= 2 else None

    @property
    def outlier_cell(self) -> int | None:
        """The cell farthest from the pack median."""
        cells = self.available
        if not cells:
            return None
        middle = median(cells.values())
        return max(cells, key=lambda c: abs(cells[c] - middle))


def _nearest_status(ts_us: int, statuses: Sequence[PackStatus]) -> PackStatus | None:
    candidates = [
        s for s in statuses if ts_us - STATUS_BEFORE_US <= s.ts_us <= ts_us + STATUS_AFTER_US
    ]
    return min(candidates, key=lambda s: (abs(s.ts_us - ts_us), s.ts_us), default=None)


def _build(group: dict[int, CellVoltages], statuses: Sequence[PackStatus]) -> CellSample:
    cells: list[int | None] = [None] * CELL_COUNT
    for block, voltages in group.items():
        cells[block * 4 : block * 4 + 4] = voltages.cells
    ts_us = min(v.ts_us for v in group.values())
    status = _nearest_status(ts_us, statuses)
    return CellSample(
        ts_us=ts_us,
        cell_mv=tuple(cells),
        complete=len(group) == 4,
        current_a=status.current_a if status else None,
        soc=status.soc if status else None,
    )


def assemble(decoded: Iterable[Decoded]) -> list[CellSample]:
    """Groups voltage frames. ``decoded`` must be sorted by time.

    A new sample starts when a block repeats or when 500 ms have passed since the first frame.
    """
    items = list(decoded)
    statuses = [d for d in items if isinstance(d, PackStatus)]
    samples: list[CellSample] = []
    group: dict[int, CellVoltages] = {}
    started = 0
    low = 0  # statuses are sorted too, so the search window only moves forward

    def finish() -> None:
        nonlocal low
        while low < len(statuses) and statuses[low].ts_us < started - STATUS_BEFORE_US:
            low += 1
        samples.append(_build(group, statuses[low : low + 8]))

    for item in items:
        if not isinstance(item, CellVoltages):
            continue
        if group and (item.block in group or item.ts_us - started > SAMPLE_WINDOW_US):
            finish()
            group = {}
        if not group:
            started = item.ts_us
        group[item.block] = item
    if group:
        finish()
    return samples
