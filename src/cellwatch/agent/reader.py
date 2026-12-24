"""Reads the CAN bus and records frames. This module never transmits."""

import logging
import queue
import threading
import time
from collections.abc import Callable

import can
from can.typechecking import CanFilter

from cellwatch.agent.outbox import Outbox, RawFrame
from cellwatch.canbus import open_bus
from cellwatch.logs import log

logger = logging.getLogger("agent.reader")

COMMIT_INTERVAL_S = 0.2
RETRY_MIN_S, RETRY_MAX_S = 1.0, 10.0
SILENT_AFTER_S = 15.0
QUEUE_FRAMES = 50_000

# Exact match on 11-bit IDs, except 0x310 to 0x313, which share the upper nine bits.
CAN_FILTERS: list[CanFilter] = [
    {"can_id": 0x300, "can_mask": 0x7FF, "extended": False},
    {"can_id": 0x310, "can_mask": 0x7FC, "extended": False},
    {"can_id": 0x320, "can_mask": 0x7FF, "extended": False},
    {"can_id": 0x330, "can_mask": 0x7FF, "extended": False},
    {"can_id": 0x3F0, "can_mask": 0x7FF, "extended": False},
]


class CanReader:
    def __init__(
        self,
        channel: str,
        stop: threading.Event,
        bus_factory: Callable[[str, list[CanFilter] | None], can.BusABC] = open_bus,
    ) -> None:
        self._channel = channel
        self._stop = stop
        self._bus_factory = bus_factory
        self.frames: queue.Queue[RawFrame] = queue.Queue(maxsize=QUEUE_FRAMES)
        self.received = 0
        self.overflowed = 0
        self._connected = False
        self._last_frame = time.monotonic()

    @property
    def state(self) -> str:
        if not self._connected:
            return "can_down"
        silent = time.monotonic() - self._last_frame > SILENT_AFTER_S
        return "silent" if silent else "up"

    def run(self) -> None:
        delay = RETRY_MIN_S
        while not self._stop.is_set():
            try:
                with self._bus_factory(self._channel, CAN_FILTERS) as bus:
                    self._read(bus)
            except (can.CanError, OSError) as error:
                was_connected, self._connected = self._connected, False
                delay = RETRY_MIN_S if was_connected else min(RETRY_MAX_S, delay * 2)
                log(logger, logging.ERROR, "can_down",
                    channel=self._channel, error=str(error), retry_in_s=delay)  # fmt: skip
                self._stop.wait(delay)

    def _read(self, bus: can.BusABC) -> None:
        opened = time.monotonic()
        while not self._stop.is_set():
            message = bus.recv(timeout=0.5)
            # A socket on a downed interface opens without error and fails on the first read.
            if not self._connected and (message or time.monotonic() - opened > 0.4):
                self._connected = True
                self._last_frame = time.monotonic()
                log(logger, logging.INFO, "can_up", channel=self._channel)
            if message is None or message.is_error_frame or message.is_remote_frame:
                continue
            self._last_frame = time.monotonic()
            self.received += 1
            frame = (round(message.timestamp * 1e6), message.arbitration_id, bytes(message.data))
            try:
                self.frames.put_nowait(frame)
            except queue.Full:
                self.overflowed += 1


class FrameWriter:
    """Moves frames from the reader into the outbox, one commit every 200 ms."""

    def __init__(self, reader: CanReader, outbox: Outbox, stop: threading.Event) -> None:
        self._reader = reader
        self._outbox = outbox
        self._stop = stop

    def run(self) -> None:
        pending: list[RawFrame] = []
        while not self._stop.wait(COMMIT_INTERVAL_S):
            pending = self._flush(pending)
        # The reader may still hold one frame when the stop signal arrives.
        time.sleep(0.05)
        self._flush(pending)

    def _flush(self, pending: list[RawFrame]) -> list[RawFrame]:
        while True:
            try:
                pending.append(self._reader.frames.get_nowait())
            except queue.Empty:
                break
        if not pending:
            return pending
        try:
            dropped = self._outbox.append(pending)
        except Exception as error:
            # Keep the frames and try again: a full disk may become free.
            log(logger, logging.ERROR, "outbox_write_failed",
                error=str(error), waiting=len(pending))  # fmt: skip
            overflow = len(pending) - QUEUE_FRAMES
            if overflow > 0:
                self._reader.overflowed += overflow
                return pending[overflow:]
            return pending
        if dropped:
            log(logger, logging.ERROR, "buffer_full_dropped_oldest", frames=dropped)
        return []
