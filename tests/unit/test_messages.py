import json
import zlib
from uuid import uuid4

import pytest

from cellwatch.protocol.messages import (
    MAX_INFLATED_BYTES,
    Ack,
    MalformedBatch,
    decode_ack,
    decode_batch,
    device_from_topic,
)

GOOD = {
    "v": 1,
    "stream_id": str(uuid4()),
    "first_seq": 1001,
    "last_seq": 1002,
    "dropped_before": 0,
    "frames": [
        [1001, 1798146000123456, 784, "e40ce50ce30ce60c"],
        [1002, 1798146000123999, 816, ""],
    ],
}


BOMB = zlib.compress(b" " * MAX_INFLATED_BYTES * 2)


def packed(**changes: object) -> bytes:
    return zlib.compress(json.dumps(GOOD | changes).encode())


def test_round_trip() -> None:
    batch = decode_batch(packed())
    assert decode_batch(batch.encode()) == batch
    assert batch.frames[0] == (1001, 1798146000123456, 784, "e40ce50ce30ce60c")


@pytest.mark.parametrize(
    "changes",
    [
        {"v": 2},
        {"stream_id": "nonsense"},
        {"first_seq": 1000},
        {"last_seq": 1003},
        {"frames": []},
        {"frames": [[1002, 1, 1, ""], [1001, 1, 1, ""]], "first_seq": 1002, "last_seq": 1001},
        {"frames": [[1001, -1, 784, "00"]], "last_seq": 1001},
        {"frames": [[1001, 10**17, 784, "00"]], "last_seq": 1001},
        {"frames": [[1001, 1, 784, "xx"]], "last_seq": 1001},
        {"frames": [[1001, 1, 784, "00" * 9]], "last_seq": 1001},
        {"frames": [[1001, 1, 784]], "last_seq": 1001},
        {"frames": [[i, 1, 1, ""] for i in range(1, 302)], "first_seq": 1, "last_seq": 301},
        {"device_id": "someone-else"},
    ],
)
def test_malformed_batches(changes: dict[str, object]) -> None:
    with pytest.raises(MalformedBatch):
        decode_batch(packed(**changes))


@pytest.mark.parametrize(
    "payload",
    [b"", b"plain", zlib.compress(b"{"), packed()[:-5], BOMB,
     b"x" * (256 * 1024 + 1)],
)  # fmt: skip
def test_malformed_payloads(payload: bytes) -> None:
    with pytest.raises(MalformedBatch):
        decode_batch(payload)


def test_ack_has_the_documented_shape() -> None:
    stream = uuid4()
    encoded = Ack(stream_id=stream, last_seq=1300).encode()
    assert json.loads(encoded) == {"stream_id": str(stream), "last_seq": 1300}
    assert decode_ack(encoded) == Ack(stream_id=stream, last_seq=1300)
    assert decode_ack(b"\xff") is None


def test_device_comes_from_the_topic() -> None:
    assert device_from_topic("cw/v1/dev-1/up", "up") == "dev-1"
    assert device_from_topic("cw/v1/dev-1/status", "up") is None
    assert device_from_topic("cw/v1//up", "up") is None
