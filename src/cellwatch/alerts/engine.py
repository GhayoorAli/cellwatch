"""The alert engine: a pure state machine over frame time.

It has no clock and no database. The same frames give the same alerts, whether they arrive live
or hours later after an outage. The caller stores ``EngineState`` in the same transaction as the
frames, so a crash can neither skip nor repeat an evaluation.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pydantic import BaseModel

from cellwatch.alerts.rules import CLEAR_RATIO, RULES, SiteParams
from cellwatch.ingest.assemble import CellSample
from cellwatch.ingest.decode import Alarms, Temperatures

# A condition is "continuous" only while data arrives. Across a longer hole the timers restart.
MAX_GAP_US = 60_000_000
# Temperature has no meaningful zero, so 80 % of the limit makes no sense. Use a fixed margin.
CLEAR_MARGIN_C = 5.0


class Pending(BaseModel):
    since_us: int
    last_us: int
    cells: dict[int, int] = {}
    peak_mv: int | None = None


class Clearing(BaseModel):
    since_us: int
    last_us: int


class EngineState(BaseModel):
    evaluated_until_us: int = 0
    day: date | None = None
    pending: dict[str, Pending] = {}
    clearing: dict[str, Clearing] = {}


@dataclass
class OpenAlert:
    id: int | None
    rule: str
    cell: int | None
    peak_mv: int | None = None


@dataclass
class Opened:
    alert: OpenAlert
    severity: str
    at_us: int
    params: dict[str, Any]


@dataclass
class Cleared:
    alert: OpenAlert
    at_us: int


@dataclass
class Engine:
    params: SiteParams
    state: EngineState
    unresolved: list[OpenAlert]
    events: list[Opened | Cleared] = field(default_factory=list)

    def observe_sample(self, sample: CellSample) -> None:
        delta = sample.delta_mv
        if not sample.complete or delta is None:
            return
        cell = sample.outlier_cell
        a1, a2 = self.params.a1, self.params.a2
        self._observe(
            "A1", sample.ts_us, a1.duration_s, a1.clear_after_s,
            active=a1.is_rest(sample.current_a, sample.soc) and delta > a1.limit_mv,
            below=delta < CLEAR_RATIO * a1.limit_mv, cell=cell, peak_mv=delta,
        )  # fmt: skip
        self._observe(
            "A2", sample.ts_us, a2.duration_s, a2.clear_after_s, active=delta > a2.limit_mv,
            below=delta < CLEAR_RATIO * a2.limit_mv, cell=cell, peak_mv=delta,
        )  # fmt: skip

    def observe_temperatures(self, temps: Temperatures) -> None:
        a4 = self.params.a4
        hottest = max(temps.celsius)
        self._observe(
            "A4", temps.ts_us, a4.duration_s, a4.clear_after_s, active=hottest > a4.limit_c,
            below=hottest < a4.limit_c - CLEAR_MARGIN_C,
            detail={"sensor": temps.celsius.index(hottest) + 1, "celsius": hottest},
        )  # fmt: skip

    def observe_alarms(self, alarms: Alarms) -> None:
        self._observe(
            "A5", alarms.ts_us, 0, self.params.a5.clear_after_s, active=alarms.bits != 0,
            below=alarms.bits == 0, detail={"alarm_bits": f"0x{alarms.bits:08X}"},
        )  # fmt: skip

    def observe_day(
        self, day: date, median_mv: float | None, earlier_mv: float | None, cell: int | None
    ) -> None:
        """A3 compares the median rest delta of a finished day with the day N days before."""
        if median_mv is None or earlier_mv is None:
            return
        limit = self.params.a3.limit_mv
        growth = median_mv - earlier_mv
        end_of_day = datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC)
        at_us = int(end_of_day.timestamp()) * 1_000_000
        if growth > limit and not self._open_for("A3"):
            detail = {"median_mv": round(median_mv, 1), "earlier_median_mv": round(earlier_mv, 1)}
            self._open("A3", cell, round(median_mv), at_us, detail)
        elif growth < CLEAR_RATIO * limit:
            self._clear("A3", at_us)

    def _open_for(self, rule: str) -> list[OpenAlert]:
        return [a for a in self.unresolved if a.rule == rule]

    def _observe(
        self,
        rule: str,
        ts_us: int,
        duration_s: int,
        clear_after_s: int,
        *,
        active: bool,
        below: bool,
        cell: int | None = None,
        peak_mv: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        for alert in self._open_for(rule):
            if peak_mv is not None:
                alert.peak_mv = max(alert.peak_mv or 0, peak_mv)
        self._track_pending(rule, ts_us, duration_s, active, cell, peak_mv, detail or {})
        self._track_clearing(rule, ts_us, clear_after_s, below)

    def _track_pending(
        self, rule: str, ts_us: int, duration_s: int, active: bool,
        cell: int | None, peak_mv: int | None, detail: dict[str, Any],
    ) -> None:  # fmt: skip
        if not active:
            self.state.pending.pop(rule, None)
            return
        pending = self.state.pending.get(rule)
        if pending is None or ts_us - pending.last_us > MAX_GAP_US:
            pending = Pending(since_us=ts_us, last_us=ts_us)
            self.state.pending[rule] = pending
        pending.last_us = ts_us
        if cell is not None:
            pending.cells[cell] = pending.cells.get(cell, 0) + 1
        if peak_mv is not None:
            pending.peak_mv = max(pending.peak_mv or 0, peak_mv)
        if ts_us - pending.since_us < duration_s * 1_000_000:
            return
        # One noisy sample must not decide which cell a technician checks: take the most frequent.
        named = Counter(pending.cells).most_common(1)[0][0] if pending.cells else None
        if all(alert.cell != named for alert in self._open_for(rule)):
            self._open(rule, named, pending.peak_mv, ts_us, detail)
        # A new window starts, so a second cell that takes over later gets its own alert.
        del self.state.pending[rule]

    def _track_clearing(self, rule: str, ts_us: int, clear_after_s: int, below: bool) -> None:
        if not below or not self._open_for(rule):
            self.state.clearing.pop(rule, None)
            return
        clearing = self.state.clearing.get(rule)
        if clearing is None or ts_us - clearing.last_us > MAX_GAP_US:
            clearing = Clearing(since_us=ts_us, last_us=ts_us)
            self.state.clearing[rule] = clearing
        clearing.last_us = ts_us
        if ts_us - clearing.since_us >= clear_after_s * 1_000_000:
            self._clear(rule, ts_us)
            del self.state.clearing[rule]

    def _open(
        self, rule: str, cell: int | None, peak_mv: int | None, at_us: int, detail: dict[str, Any]
    ) -> None:
        alert = OpenAlert(None, rule, cell, peak_mv)
        self.unresolved.append(alert)
        params = self.params.for_rule(rule).model_dump() | detail
        self.events.append(Opened(alert, RULES[rule].severity, at_us, params))

    def _clear(self, rule: str, at_us: int) -> None:
        for alert in self._open_for(rule):
            self.unresolved.remove(alert)
            self.events.append(Cleared(alert, at_us))
