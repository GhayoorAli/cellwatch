"""Turns raw CAN frames into values, using the DBC file."""

from dataclasses import dataclass
from functools import cache
from typing import Any

from cellwatch.dbc import (
    ALARMS_ID,
    CELL_IDS,
    CELL_NOT_AVAILABLE,
    KNOWN_IDS,
    PACK_STATUS_ID,
    TEMPERATURES_ID,
    load_dbc,
)


@dataclass(frozen=True)
class CellVoltages:
    ts_us: int
    block: int  # 0 to 3
    cells: tuple[int | None, ...]


@dataclass(frozen=True)
class PackStatus:
    ts_us: int
    current_a: float
    soc: int


@dataclass(frozen=True)
class Temperatures:
    ts_us: int
    celsius: tuple[float, ...]


@dataclass(frozen=True)
class Alarms:
    ts_us: int
    bits: int


Decoded = CellVoltages | PackStatus | Temperatures | Alarms


@cache
def _signal_names(can_id: int) -> tuple[str, ...]:
    signals = load_dbc().get_message_by_frame_id(can_id).signals
    return tuple(s.name for s in sorted(signals, key=lambda s: s.start))


def is_known(can_id: int) -> bool:
    return can_id in KNOWN_IDS


def decode_frame(ts_us: int, can_id: int, data: bytes) -> Decoded | None:
    """None for IDs without monitoring data and for frames too short for their message."""
    if can_id not in KNOWN_IDS:
        return None
    message = load_dbc().get_message_by_frame_id(can_id)
    if len(data) < message.length:
        return None
    values: Any = message.decode(data, decode_choices=False)
    if can_id in CELL_IDS:
        cells = tuple(
            None if values[name] == CELL_NOT_AVAILABLE else int(values[name])
            for name in _signal_names(can_id)
        )
        return CellVoltages(ts_us, CELL_IDS.index(can_id), cells)
    if can_id == PACK_STATUS_ID:
        return PackStatus(ts_us, float(values["PackCurrent"]), int(values["SoC"]))
    if can_id == TEMPERATURES_ID:
        return Temperatures(ts_us, tuple(float(values[n]) for n in _signal_names(can_id)))
    if can_id == ALARMS_ID:
        return Alarms(ts_us, int(values["AlarmBits"]))
    return None
