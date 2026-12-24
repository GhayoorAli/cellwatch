from pathlib import Path
from uuid import uuid4

import pytest

from cellwatch.agent.outbox import Outbox
from cellwatch.agent.uploader import BatchSender, backoff_delay
from cellwatch.protocol.messages import Ack, Batch, decode_batch, payload_digest


class Harness:
    def __init__(self, path: Path) -> None:
        self.now = 0.0
        self.sent: list[bytes] = []
        self.outbox = Outbox(path / "o.db", 10**7)
        self.sender = BatchSender(self.outbox, self._publish, 10, 15, clock=lambda: self.now)

    def _publish(self, payload: bytes) -> bool:
        self.sent.append(payload)
        return True

    def record(self, count: int) -> None:
        self.outbox.append([(i, 0x300, b"\x01") for i in range(count)])

    def last(self) -> Batch:
        return decode_batch(self.sent[-1])

    def ack(self, last_seq: int) -> bool:
        return self.sender.on_ack(Ack(stream_id=self.outbox.stream_id, last_seq=last_seq).encode())


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_full_batch_is_sent_at_once_and_only_one_is_in_flight(h: Harness) -> None:
    h.record(700)
    h.sender.tick()
    h.sender.tick()
    assert len(h.sent) == 1
    assert (h.last().first_seq, h.last().last_seq) == (1, 300)
    assert h.ack(300)
    h.sender.tick()
    assert (h.last().first_seq, h.last().last_seq) == (301, 600)


def test_small_batch_waits_ten_seconds(h: Harness) -> None:
    h.record(5)
    h.sender.tick()
    h.now = 9.9
    h.sender.tick()
    assert not h.sent
    h.now = 10
    h.sender.tick()
    assert h.last().last_seq == 5


def test_nothing_is_deleted_without_a_matching_ack(h: Harness) -> None:
    h.record(300)
    assert not h.ack(300), "no batch is in flight"
    h.sender.tick()
    assert not h.ack(299)
    assert not h.ack(10**9)
    assert not h.sender.on_ack(Ack(stream_id=uuid4(), last_seq=300).encode())
    assert not h.sender.on_ack(b"garbage")
    assert h.outbox.stats().frames == 300
    assert h.ack(300)
    assert h.outbox.stats().frames == 0


def test_resend_after_15_seconds_is_identical(h: Harness) -> None:
    h.record(300)
    h.sender.tick()
    h.now = 14.9
    h.sender.tick()
    assert len(h.sent) == 1
    h.now = 15
    h.sender.tick()
    assert h.sent[0] == h.sent[1]


def test_reconnect_resends_without_waiting(h: Harness) -> None:
    h.record(300)
    h.sender.tick()
    h.sender.reset_connection()
    h.sender.tick()
    assert h.sent[0] == h.sent[1]


def test_rejected_batch_does_not_block_the_device(h: Harness) -> None:
    h.record(600)
    h.sender.tick()
    assert not h.sender.on_ack(Ack(rejected_sha256="0" * 64).encode())
    assert h.sender.on_ack(Ack(rejected_sha256=payload_digest(h.sent[0])).encode())
    h.sender.tick()
    assert h.last().first_seq == 301


def test_backoff_grows_from_1_to_60_seconds_with_jitter() -> None:
    assert [backoff_delay(n, 1, 60, 1.0) for n in range(8)] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert backoff_delay(6, 1, 60, 0.0) == 30
    assert backoff_delay(10_000, 1, 60, 0.5) == 45
    assert backoff_delay(0, 1, 60, 0.0) == 1
