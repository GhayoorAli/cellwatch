"""The reader on python-can's in-process bus. test_socketcan.py repeats this on a real vcan0."""

import threading
import time
from pathlib import Path

import can

from cellwatch.agent import reader as reader_module
from cellwatch.agent.outbox import Outbox
from cellwatch.agent.reader import CanReader, FrameWriter
from cellwatch.canbus import open_bus


def wait_for(condition: object, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_records_known_ids_only_and_never_transmits(tmp_path: Path) -> None:
    stop = threading.Event()
    outbox = Outbox(tmp_path / "o.db", 10**7)
    reader = CanReader("virtual:reader-test", stop)
    threads = [threading.Thread(target=reader.run),
               threading.Thread(target=FrameWriter(reader, outbox, stop).run)]  # fmt: skip
    with open_bus("virtual:reader-test") as bus:
        for thread in threads:
            thread.start()
        wait_for(lambda: reader.state == "up")
        for can_id in (0x300, 0x310, 0x313, 0x314, 0x7FF, 0x3F0):
            bus.send(can.Message(arbitration_id=can_id, data=b"\x01\x02", is_extended_id=False))
        wait_for(lambda: outbox.stats().frames == 4)
        assert bus.recv(timeout=0.1) is None, "the agent must not write to the battery bus"
    stop.set()
    for thread in threads:
        thread.join()
    rows, _ = outbox.next_batch(10)
    assert [(r[2], r[3]) for r in rows] == [(i, b"\x01\x02") for i in (0x300, 0x310, 0x313, 0x3F0)]
    assert abs(rows[0][1] / 1e6 - time.time()) < 10


def test_interface_down_is_reported_and_retried(monkeypatch: object) -> None:
    attempts = []
    stop = threading.Event()

    def factory(channel: str, filters: object) -> can.BusABC:
        attempts.append(channel)
        if len(attempts) < 3:
            raise can.CanInitializationError("no such device")
        return open_bus(channel)

    reader_module.RETRY_MIN_S, saved = 0.05, reader_module.RETRY_MIN_S
    try:
        reader = CanReader("virtual:down-test", stop, factory)
        thread = threading.Thread(target=reader.run)
        assert reader.state == "can_down"
        thread.start()
        wait_for(lambda: reader.state == "up")
        assert len(attempts) == 3
    finally:
        stop.set()
        thread.join()
        reader_module.RETRY_MIN_S = saved
