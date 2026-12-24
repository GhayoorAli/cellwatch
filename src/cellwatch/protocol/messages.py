"""The upload protocol: batches from device to server, ACKs back. See spec section 5.2."""

import hashlib
import itertools
import json
import zlib
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

PROTOCOL_VERSION = 1
MAX_FRAMES = 300
MAX_PAYLOAD_BYTES = 256 * 1024
# 300 frames of JSON are about 15 KB. The limit stops a zlib bomb.
MAX_INFLATED_BYTES = 1024 * 1024
MAX_TS_US = 4_102_444_800_000_000  # 2100-01-01, keeps timestamps inside the database range

Seq = Annotated[int, Field(ge=1, le=2**63 - 1)]
TsUs = Annotated[int, Field(ge=0, le=MAX_TS_US)]
CanId = Annotated[int, Field(ge=0, le=0x1FFFFFFF)]
HexData = Annotated[str, Field(pattern=r"^([0-9a-f]{2}){0,8}$")]


class MalformedBatch(ValueError):
    """The payload can never be stored, however often it is sent."""


def topic_up(device: str) -> str:
    return f"cw/v1/{device}/up"


def topic_ack(device: str) -> str:
    return f"cw/v1/{device}/ack"


def topic_status(device: str) -> str:
    return f"cw/v1/{device}/status"


def device_from_topic(topic: str, kind: str) -> str | None:
    parts = topic.split("/")
    if len(parts) == 4 and parts[:2] == ["cw", "v1"] and parts[3] == kind and parts[2]:
        return parts[2]
    return None


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    v: Literal[1] = 1
    stream_id: Annotated[UUID, Field(strict=False)]
    first_seq: Seq
    last_seq: Seq
    # Total frames this stream has deleted unsent because the buffer was full. A running total
    # stays correct when a batch is repeated; a per-batch difference would be counted twice.
    dropped_before: Annotated[int, Field(ge=0, le=2**63 - 1)] = 0
    frames: Annotated[
        list[Annotated[tuple[Seq, TsUs, CanId, HexData], Field(strict=False)]],
        Field(min_length=1, max_length=MAX_FRAMES),
    ]

    @model_validator(mode="after")
    def _check_sequence(self) -> Self:
        seqs = [frame[0] for frame in self.frames]
        if seqs[0] != self.first_seq or seqs[-1] != self.last_seq:
            raise ValueError("first_seq and last_seq do not match the frames")
        if any(b <= a for a, b in itertools.pairwise(seqs)):
            raise ValueError("sequence numbers must increase")
        return self

    def encode(self) -> bytes:
        return zlib.compress(self.model_dump_json().encode())


def decode_batch(payload: bytes) -> Batch:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise MalformedBatch("payload too large")
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(payload, MAX_INFLATED_BYTES)
    except zlib.error as error:
        raise MalformedBatch(f"not zlib data: {error}") from error
    if not inflater.eof:
        raise MalformedBatch("truncated or too large when inflated")
    try:
        return Batch.model_validate_json(raw)
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        raise MalformedBatch(f"{where or 'batch'}: {first['msg']}") from error


def payload_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class Ack(BaseModel):
    """``{"stream_id", "last_seq"}`` after a commit.

    A payload that cannot be parsed has no usable stream or sequence, so a rejection names the
    payload by its hash instead. Without that, one bad batch would block the device forever.
    """

    model_config = ConfigDict(extra="ignore")

    stream_id: UUID | None = None
    last_seq: int | None = None
    rejected_sha256: str | None = None

    def encode(self) -> bytes:
        return self.model_dump_json(exclude_none=True).encode()


def decode_ack(payload: bytes) -> Ack | None:
    try:
        return Ack.model_validate(json.loads(payload))
    except (ValueError, ValidationError):
        return None
