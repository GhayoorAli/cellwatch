"""BMS simulator: a simple LFP pack model that sends the project's CAN messages.

Everything this module produces is SIMULATED data.
"""

import argparse
import itertools
import json
import logging
import random
import signal
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

import can

from cellwatch.canbus import open_bus
from cellwatch.dbc import CELL_COUNT, CELL_IDS, CELL_NOT_AVAILABLE, load_dbc
from cellwatch.logs import log, setup_logging
from cellwatch.sim.scenarios import SCENARIOS, Scenario

logger = logging.getLogger("bms-sim")

# Open-circuit voltage of a generic LFP cell in mV: flat in the middle, steep at both ends.
OCV_CURVE = (
    (0.0, 2800.0), (5.0, 3100.0), (10.0, 3200.0), (20.0, 3250.0), (40.0, 3290.0),
    (60.0, 3305.0), (80.0, 3330.0), (90.0, 3340.0), (95.0, 3360.0), (100.0, 3500.0),
)  # fmt: skip

CAPACITY_AH = 100.0
BASE_RESISTANCE_MOHM = 0.8
STANDBY_A = -0.4
CHARGE_A = 16.0
DISCHARGE_A = -18.0
START_SOC = 30.0
HOUR = 3600
DAY = 24 * HOUR

STATE_IDLE, STATE_CHARGING, STATE_DISCHARGING = 0, 1, 2


def open_circuit_mv(soc: float) -> float:
    soc = min(100.0, max(0.0, soc))
    for (s0, v0), (s1, v1) in itertools.pairwise(OCV_CURVE):
        if soc <= s1:
            return v0 + (v1 - v0) * (soc - s0) / (s1 - s0)
    return OCV_CURVE[-1][1]


@dataclass(frozen=True)
class Profile:
    """How one simulated household uses its battery. The defaults are the reference day that the
    tests and the evidence use; the simulated fleet varies them so that its sites do not look
    identical."""

    charge_a: float = CHARGE_A
    discharge_a: float = DISCHARGE_A
    start_soc: float = START_SOC
    shift_s: int = 0  # this household's day runs this much later
    period_s: int = 1  # the BMS sends its messages every this many seconds


REFERENCE = Profile()


def household_current(second: int, profile: Profile = REFERENCE) -> float:
    """Solar charging late morning, evening discharge, standby otherwise."""
    hour = ((second - profile.shift_s) % DAY) / HOUR
    if 10 <= hour < 14:
        return profile.charge_a
    if 18 <= hour < 21:
        return profile.discharge_a
    return STANDBY_A


def _soc_at(second: int, profile: Profile = REFERENCE) -> float:
    """State of charge at a model second, so a simulation can start in the middle of a day."""
    day_s = (second - profile.shift_s) % DAY
    charge = max(0, min(day_s, 14 * HOUR) - 10 * HOUR)
    discharge = max(0, min(day_s, 21 * HOUR) - 18 * HOUR)
    standby = day_s - charge - discharge
    amp_seconds = charge * profile.charge_a + discharge * profile.discharge_a + standby * STANDBY_A
    # Each day starts at start_soc: the household profile is almost balanced and a simulated
    # BMS recalibrates at midnight. This keeps long runs inside a realistic range.
    return profile.start_soc + amp_seconds / HOUR / CAPACITY_AH * 100


@dataclass(frozen=True)
class Frame:
    offset_us: int  # position inside the one-second tick
    can_id: int
    data: bytes


class PackModel:
    """16 cells in series. The output depends only on seed, scenario and the model second."""

    def __init__(
        self, scenario: Scenario, seed: int, drift_start_s: int = 0, profile: Profile = REFERENCE
    ) -> None:
        self.scenario = scenario
        self.profile = profile
        self.seed = seed
        self.drift_start_s = drift_start_s
        rng = random.Random(seed)
        self.soc_offset = [rng.gauss(0, 0.3) for _ in range(CELL_COUNT)]
        self.resistance = [BASE_RESISTANCE_MOHM * rng.gauss(1, 0.05) for _ in range(CELL_COUNT)]
        if scenario.resistive_cell:
            self.resistance[scenario.resistive_cell - 1] += scenario.extra_resistance_mohm
        self.serial = rng.getrandbits(32)

    def cell_mv(self, second: int) -> list[int]:
        rng = random.Random(f"{self.seed}:{second}:cells")
        soc, current = _soc_at(second, self.profile), household_current(second, self.profile)
        cells = []
        for index in range(CELL_COUNT):
            mv = open_circuit_mv(soc + self.soc_offset[index])
            mv += current * self.resistance[index] + rng.gauss(0, 0.7)
            mv -= self._drift(index + 1, second)
            cells.append(round(mv))
        if self.scenario.missing_cell:
            cells[self.scenario.missing_cell - 1] = CELL_NOT_AVAILABLE
        return cells

    def _drift(self, cell: int, second: int) -> float:
        if cell != self.scenario.drift_cell:
            return 0.0
        return min(
            self.scenario.drift_max_mv,
            self.scenario.drift_mv_per_hour * max(0, second - self.drift_start_s) / HOUR,
        )

    def temperatures(self, second: int) -> list[float]:
        rng = random.Random(f"{self.seed}:{second}:temps")
        base = 24.0 + abs(household_current(second, self.profile)) * 0.15
        temps = [round(base + rng.gauss(0, 0.2), 1) for _ in range(4)]
        if self.scenario.hot_sensor:
            heat = min(1.0, second / 600) * (self.scenario.hot_peak_c - base)
            temps[self.scenario.hot_sensor - 1] = round(base + heat, 1)
        return temps

    def frames(self, second: int) -> list[Frame]:
        """All frames of one model second, in sending order."""
        silent_after = self.scenario.silent_after_s
        if silent_after is not None and second >= silent_after:
            return []
        if second % self.profile.period_s:
            return []
        payloads = list(self._payloads(second))
        return [Frame(i * 2000, can_id, data) for i, (can_id, data) in enumerate(payloads)]

    def _payloads(self, second: int) -> Iterator[tuple[int, bytes]]:
        dbc = load_dbc()
        cells = self.cell_mv(second)
        current = household_current(second, self.profile)
        available = [mv for mv in cells if mv != CELL_NOT_AVAILABLE]
        pack_mv = sum(available) / len(available) * CELL_COUNT
        state = STATE_IDLE
        if abs(current) >= 1:
            state = STATE_CHARGING if current > 0 else STATE_DISCHARGING
        yield (
            0x300,
            dbc.encode_message(
                0x300,
                {
                    "PackVoltage": round(pack_mv / 1000, 2),
                    "PackCurrent": current,
                    "SoC": round(_soc_at(second, self.profile)),
                    "SoH": 98,
                    "MaxTemp": round(max(self.temperatures(second))),
                    "State": state,
                },
            ),
        )
        for block, can_id in enumerate(CELL_IDS):
            first = block * 4
            signals = {f"Cell{first + i + 1:02d}": cells[first + i] for i in range(4)}
            yield can_id, dbc.encode_message(can_id, signals)
        yield 0x330, dbc.encode_message(0x330, {"AlarmBits": 0, "BalancingCells": 0})
        if second % 5 == 0:
            temps = self.temperatures(second)
            yield 0x320, dbc.encode_message(0x320, {f"Temp{i + 1}": temps[i] for i in range(4)})
        if second % 10 == 0:
            info = {"Serial": self.serial, "Firmware": 0x0100, "CellCount": CELL_COUNT}
            yield 0x3F0, dbc.encode_message(0x3F0, info)


def _write_log(log_file: TextIO, ts_us: int, frame: Frame) -> None:
    log_file.write(json.dumps([ts_us, frame.can_id, frame.data.hex()]) + "\n")


def run_live(
    bus: can.BusABC,
    model: PackModel,
    speed: float,
    stop: threading.Event,
    start_second: int = 0,
    duration_s: int | None = None,
    log_file: TextIO | None = None,
) -> int:
    """Sends frames in real time until stopped. Returns the number of frames sent."""
    sent = 0
    tick = 0
    started = time.monotonic()
    while not stop.is_set() and (duration_s is None or tick < duration_s):
        for frame in model.frames(start_second + tick):
            message = can.Message(
                arbitration_id=frame.can_id, data=frame.data, is_extended_id=False
            )
            ts_us = time.time_ns() // 1000
            try:
                bus.send(message, timeout=0.5)
            except (can.CanError, OSError) as error:
                log(logger, logging.WARNING, "send_failed", error=str(error))
                continue
            sent += 1
            if log_file:
                _write_log(log_file, ts_us, frame)
        if log_file:
            log_file.flush()
        tick += 1
        # Absolute deadlines, so that small delays do not add up.
        stop.wait(max(0.0, started + tick / speed - time.monotonic()))
    return sent


def _run_offline(args: argparse.Namespace, model: PackModel, start_second: int) -> None:
    # Imported here: a device running only the simulator needs no database driver.
    from cellwatch.sim.offline import run_offline

    if not args.device or not args.duration:
        raise SystemExit("--offline needs --device and --duration")
    default_start = datetime.now(UTC) - timedelta(seconds=args.duration)
    start = datetime.fromisoformat(args.start) if args.start else default_start
    if start.tzinfo is None:
        raise SystemExit("--start needs a time zone, for example 2026-12-01T00:00:00+00:00")
    result = run_offline(model, args.device, start, args.duration, start_second)
    print(json.dumps(result))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bms-sim", description=__doc__)
    parser.add_argument("--interface", default="vcan0", help="vcan0, or udp:GROUP[:PORT]")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="healthy")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--speed", type=float, default=1.0, help="model seconds per real second")
    parser.add_argument("--duration", type=int, help="stop after this many model seconds")
    parser.add_argument("--start-offset", type=float, default=0.0, metavar="HOURS",
                        help="start the model this many hours after midnight of day 0")  # fmt: skip
    parser.add_argument("--drift-start", type=float, default=0.0, metavar="HOURS",
                        help="model time at which a drifting cell begins to fall")  # fmt: skip
    parser.add_argument("--log-file", type=Path, help="append every sent frame as a JSON line")
    parser.add_argument("--offline", action="store_true",
                        help="write timestamped frames straight into the ingest path")  # fmt: skip
    parser.add_argument("--device", help="offline: device ID")
    parser.add_argument("--start", help="offline: ISO time of the first frame")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.speed <= 0:
        raise SystemExit("--speed must be positive")
    setup_logging()
    model = PackModel(SCENARIOS[args.scenario], args.seed, round(args.drift_start * HOUR))
    start_second = round(args.start_offset * HOUR)
    if args.offline:
        _run_offline(args, model, start_second)
        return
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    log_file = args.log_file.open("a") if args.log_file else None
    log(logger, logging.INFO, "started_simulated_bms",
        interface=args.interface, scenario=args.scenario, seed=args.seed)  # fmt: skip
    try:
        with open_bus(args.interface) as bus:
            sent = run_live(bus, model, args.speed, stop, start_second, args.duration, log_file)
    except (can.CanError, OSError) as error:
        sys.exit(f"cannot use CAN interface {args.interface}: {error}")
    finally:
        if log_file:
            log_file.close()
    log(logger, logging.INFO, "stopped", frames_sent=sent)


if __name__ == "__main__":
    main()
