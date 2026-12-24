"""Alert rules and their default limits.

These are project defaults for a demonstration, NOT battery manufacturer limits.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

CLEAR_RATIO = 0.8

Millivolts = Annotated[int, Field(ge=5, le=2000)]
Seconds = Annotated[int, Field(ge=5, le=86_400)]
Percent = Annotated[int, Field(ge=0, le=100)]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RestImbalance(_Params):
    limit_mv: Millivolts = 50
    duration_s: Seconds = 600
    max_current_a: Annotated[float, Field(gt=0, le=100)] = 2.0
    soc_min: Percent = 20
    soc_max: Percent = 90
    clear_after_s: Seconds = 600

    @model_validator(mode="after")
    def _ordered(self) -> "RestImbalance":
        if self.soc_min >= self.soc_max:
            raise ValueError("soc_min must be below soc_max")
        return self

    def is_rest(self, current_a: float | None, soc: int | None) -> bool:
        if current_a is None or soc is None:
            return False
        return abs(current_a) < self.max_current_a and self.soc_min <= soc <= self.soc_max


class StrongImbalance(_Params):
    limit_mv: Millivolts = 150
    duration_s: Seconds = 120
    clear_after_s: Seconds = 600


class GrowingImbalance(_Params):
    limit_mv: Millivolts = 15
    days: Annotated[int, Field(ge=1, le=60)] = 7


class OverTemperature(_Params):
    limit_c: Annotated[float, Field(ge=20, le=100)] = 50.0
    duration_s: Seconds = 60
    clear_after_s: Seconds = 600


class AlarmBit(_Params):
    clear_after_s: Seconds = 600


class SiteSilent(_Params):
    silent_s: Annotated[int, Field(ge=60, le=604_800)] = 900


@dataclass(frozen=True)
class Rule:
    code: str
    title: str
    severity: str
    model: type[_Params]
    explanation: str
    first_check: str


RULES: dict[str, Rule] = {
    r.code: r
    for r in (
        Rule(
            "A1", "Imbalance at rest", "warning", RestImbalance,
            "The highest and lowest cell differ by more than the limit while almost no current "
            "flows. At rest, internal resistance has no effect, so the cells really hold "
            "different charge.",
            "Check whether the BMS is balancing, then let the pack complete a full, slow charge "
            "and compare the cell again.",
        ),
        Rule(
            "A2", "Strong imbalance", "critical", StrongImbalance,
            "The cell difference is above the critical limit. If it appears only under load, "
            "suspect a high resistance: a loose busbar or an aged cell.",
            "Compare the cell at rest and under load. If it sags only under load, check the "
            "busbar and terminal torque of this cell first.",
        ),
        Rule(
            "A3", "Growing imbalance", "warning", GrowingImbalance,
            "The daily median difference at rest has grown within the comparison period. The pack "
            "still works, but one cell is moving away from the others.",
            "Plan a visit and look at the trend of this cell. Self-discharge or a balancing fault "
            "are the usual reasons.",
        ),
        Rule(
            "A4", "Cell over temperature", "critical", OverTemperature,
            "A temperature sensor stayed above the limit.",
            "Ask the customer to stop charging. Check ventilation and look for a hot connection "
            "near the sensor.",
        ),
        Rule(
            "A5", "BMS alarm bit", "critical", AlarmBit,
            "The battery management system itself reports an alarm.",
            "Look up the alarm bits in the manual of the BMS and follow its instructions.",
        ),
        Rule(
            "A6", "Site silent", "warning", SiteSilent,
            "The server has received no data from this site. The agent keeps recording on site "
            "and sends its buffer after it reconnects.",
            "Check the internet connection of the site. If the agent is online, check the CAN "
            "cable and run 'cellwatch-agent status'.",
        ),
    )
}  # fmt: skip


@dataclass(frozen=True)
class SiteParams:
    a1: RestImbalance = RestImbalance()
    a2: StrongImbalance = StrongImbalance()
    a3: GrowingImbalance = GrowingImbalance()
    a4: OverTemperature = OverTemperature()
    a5: AlarmBit = AlarmBit()
    a6: SiteSilent = SiteSilent()

    def for_rule(self, code: str) -> _Params:
        params: _Params = getattr(self, code.lower())
        return params


def site_params(overrides: Mapping[str, Mapping[str, Any]]) -> SiteParams:
    """Defaults plus the values stored for a site."""
    values = {
        code.lower(): rule.model.model_validate(overrides[code])
        for code, rule in RULES.items()
        if code in overrides
    }
    return SiteParams(**values)  # type: ignore[arg-type]
