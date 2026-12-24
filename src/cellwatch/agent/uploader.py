"""Sends batches to the server and deletes them only after the application ACK.

One thread owns the MQTT client and drives its network loop. There is therefore no
callback concurrency, and "one batch in flight" is an ordinary variable.
"""

import json
import logging
import random
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode, MQTTProtocolVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from cellwatch.agent.config import AgentConfig
from cellwatch.agent.health import HealthMonitor
from cellwatch.agent.outbox import Outbox
from cellwatch.logs import log
from cellwatch.protocol.messages import (
    MAX_FRAMES,
    Batch,
    decode_ack,
    payload_digest,
    topic_ack,
    topic_status,
    topic_up,
)
from cellwatch.testhooks import crash_point

logger = logging.getLogger("agent.uploader")

KEEPALIVE_S = 30
CONNECT_TIMEOUT_S = 10.0
LOCAL_STATUS_INTERVAL_S = 2.0
WILL = b'{"state":"offline"}'


def backoff_delay(attempt: int, minimum: float, maximum: float, jitter: float) -> float:
    """Exponential from ``minimum`` to ``maximum``. ``jitter`` in 0..1 spreads the devices out,
    so that they do not all return in the same second after a server outage."""
    ceiling = min(maximum, minimum * 2.0 ** min(attempt, 30))
    return max(minimum, ceiling * (0.5 + 0.5 * jitter))


@dataclass
class InFlight:
    last_seq: int
    digest: str
    sent_at: float


class BatchSender:
    """The delivery state machine, without any network code."""

    def __init__(
        self,
        outbox: Outbox,
        publish: Callable[[bytes], bool],
        batch_age_s: float,
        ack_timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._outbox = outbox
        self._publish = publish
        self._batch_age_s = batch_age_s
        self._ack_timeout_s = ack_timeout_s
        self._clock = clock
        self._waiting_since: float | None = None
        self.in_flight: InFlight | None = None
        self.timeouts = 0
        self.rejected = 0

    def reset_connection(self) -> None:
        """After a reconnect the old batch may or may not have arrived: send it again."""
        self.in_flight = None
        self.timeouts = 0
        # Do not wait for the batch to age again.
        self._waiting_since = float("-inf")

    def tick(self) -> None:
        now = self._clock()
        if self.in_flight:
            if now - self.in_flight.sent_at < self._ack_timeout_s:
                return
            log(logger, logging.WARNING, "ack_timeout", last_seq=self.in_flight.last_seq)
            self.in_flight = None
            self.timeouts += 1
            self._send(now)
        elif self._batch_ready(now):
            self._send(now)

    def _batch_ready(self, now: float) -> bool:
        count = self._outbox.count_up_to(MAX_FRAMES)
        if count == 0:
            self._waiting_since = None
            return False
        if self._waiting_since is None:
            self._waiting_since = now
        return count >= MAX_FRAMES or now - self._waiting_since >= self._batch_age_s

    def _send(self, now: float) -> None:
        rows, dropped = self._outbox.next_batch(MAX_FRAMES)
        if not rows:
            return
        batch = Batch(
            stream_id=self._outbox.stream_id,
            first_seq=rows[0][0],
            last_seq=rows[-1][0],
            dropped_before=dropped,
            frames=[(seq, ts, can_id, data.hex()) for seq, ts, can_id, data in rows],
        )
        payload = batch.encode()
        crash_point("agent.before_publish")
        if self._publish(payload):
            self.in_flight = InFlight(batch.last_seq, payload_digest(payload), now)

    def on_ack(self, payload: bytes) -> bool:
        """Deletes the confirmed frames. An ACK for anything but the batch in flight is ignored."""
        ack = decode_ack(payload)
        if ack is None or self.in_flight is None:
            return False
        rejected = ack.rejected_sha256 == self.in_flight.digest
        confirmed = (
            ack.stream_id == self._outbox.stream_id and ack.last_seq == self.in_flight.last_seq
        )
        if not (rejected or confirmed):
            return False
        crash_point("agent.after_ack")
        self._outbox.delete_through(self.in_flight.last_seq)
        crash_point("agent.after_delete")
        if rejected:
            self.rejected += 1
            log(logger, logging.ERROR, "batch_rejected", last_seq=self.in_flight.last_seq)
        self.in_flight = None
        self.timeouts = 0
        self._waiting_since = None
        return True


class Uploader:
    def __init__(
        self, config: AgentConfig, outbox: Outbox, health: HealthMonitor, stop: threading.Event
    ) -> None:
        self._config = config
        self._health = health
        self._stop = stop
        self._device = config.mqtt.device_id
        self._client: mqtt.Client | None = None
        self._ready = False
        self._failed = False
        self._attempt = 0
        self._next_health = 0.0
        self._next_local = 0.0
        self.sender = BatchSender(
            outbox, self._publish_batch, config.upload.batch_age_s, config.upload.ack_timeout_s
        )

    def run(self) -> None:
        while not self._stop.is_set():
            self._session()
            self._health.mqtt_connected = False
            if self._stop.is_set():
                break
            upload = self._config.upload
            delay = backoff_delay(
                self._attempt,
                upload.backoff_min_s,
                upload.backoff_max_s,
                random.random(),  # noqa: S311
            )
            self._attempt += 1
            log(logger, logging.WARNING, "disconnected", retry_in_s=round(delay, 1))
            self._wait(delay)
        self._write_local_status()

    def _wait(self, delay: float) -> None:
        deadline = time.monotonic() + delay
        while (left := deadline - time.monotonic()) > 0 and not self._stop.is_set():
            self._write_local_status()
            self._stop.wait(min(left, 0.5))

    def _new_client(self) -> mqtt.Client:
        # A fresh client per connection: paho would otherwise resend its own queue as well.
        client = mqtt.Client(
            CallbackAPIVersion.VERSION2, client_id=self._device, protocol=MQTTProtocolVersion.MQTTv5
        )
        client.username_pw_set(self._device, self._config.mqtt.read_password())
        client.tls_set(ca_certs=str(self._config.mqtt.ca_file), tls_version=ssl.PROTOCOL_TLS_CLIENT)
        client.will_set(topic_status(self._device), WILL, qos=1, retain=True)
        client.connect_timeout = CONNECT_TIMEOUT_S
        client.on_connect = self._on_connect
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        return client

    def _session(self) -> None:
        """One connection, from connect to disconnect."""
        self._ready = self._failed = False
        self.sender.reset_connection()
        try:
            self._client = client = self._new_client()
            client.connect(self._config.mqtt.host, self._config.mqtt.port, KEEPALIVE_S)
        except (OSError, ValueError) as error:
            log(logger, logging.WARNING, "connect_failed", error=str(error))
            return
        deadline = time.monotonic() + CONNECT_TIMEOUT_S
        while not self._stop.is_set() and not self._failed:
            if client.loop(timeout=0.1) != MQTTErrorCode.MQTT_ERR_SUCCESS:
                return
            self._write_local_status()
            if self._ready:
                self.sender.tick()
                self._publish_health()
                if self.sender.timeouts >= 3:
                    # TCP can look alive long after the path is dead.
                    log(logger, logging.WARNING, "no_ack_reconnecting")
                    break
            elif time.monotonic() > deadline:
                log(logger, logging.WARNING, "handshake_timeout")
                break
        if self._stop.is_set():
            self._say_goodbye(client)
        else:
            client.disconnect()

    def _say_goodbye(self, client: mqtt.Client) -> None:
        # Leave with "disconnect with will", so the server still learns that we are offline.
        client.disconnect(ReasonCode(PacketTypes.DISCONNECT, identifier=4))
        client.loop(timeout=0.2)

    def _on_connect(
        self, client: mqtt.Client, _data: Any, _flags: Any, reason: Any, _props: Properties | None
    ) -> None:
        if reason.is_failure:
            log(logger, logging.ERROR, "login_refused", reason=str(reason))
            self._failed = True
            return
        client.subscribe(topic_ack(self._device), qos=1)

    def _on_subscribe(
        self, _client: mqtt.Client, _data: Any, _mid: int, reasons: list[Any], _props: Any
    ) -> None:
        if any(reason.is_failure for reason in reasons):
            log(logger, logging.ERROR, "subscribe_refused", reasons=[str(r) for r in reasons])
            self._failed = True
            return
        # Only now can an ACK reach us, so only now is it useful to send.
        self._ready = True
        self._health.mqtt_connected = True
        self._next_health = 0.0
        log(logger, logging.INFO, "connected", host=self._config.mqtt.host)

    def _on_message(self, _client: mqtt.Client, _data: Any, message: mqtt.MQTTMessage) -> None:
        if message.topic == topic_ack(self._device) and self.sender.on_ack(bytes(message.payload)):
            self._attempt = 0
            self._health.rejected_batches = self.sender.rejected

    def _publish_batch(self, payload: bytes) -> bool:
        assert self._client is not None
        info = self._client.publish(topic_up(self._device), payload, qos=1)
        crash_point("agent.after_publish")
        return info.rc == MQTTErrorCode.MQTT_ERR_SUCCESS

    def _publish_health(self) -> None:
        now = time.monotonic()
        if now < self._next_health or self._client is None:
            return
        self._next_health = now + self._config.upload.health_interval_s
        payload = json.dumps(self._health.snapshot())
        self._client.publish(topic_status(self._device), payload, qos=1, retain=True)

    def _write_local_status(self) -> None:
        now = time.monotonic()
        if now < self._next_local:
            return
        self._next_local = now + LOCAL_STATUS_INTERVAL_S
        try:
            self._health.write_local()
        except OSError as error:
            log(logger, logging.WARNING, "status_file_failed", error=str(error))
