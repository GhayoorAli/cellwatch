"""The ingest service: MQTT in, database, then ACK. The order of these steps is the guarantee."""

import json
import logging
import os
import queue
import signal
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import paho.mqtt.client as mqtt
import psycopg
from paho.mqtt.enums import CallbackAPIVersion, MQTTProtocolVersion

from cellwatch.alerts.rules import RULES
from cellwatch.ingest import store
from cellwatch.ingest.webhook import WebhookSender
from cellwatch.logs import log, setup_logging
from cellwatch.protocol.messages import (
    Ack,
    MalformedBatch,
    decode_batch,
    device_from_topic,
    payload_digest,
    topic_ack,
)
from cellwatch.testhooks import crash_point, pause_point

logger = logging.getLogger("ingest")

QUEUE_MESSAGES = 1000
SILENT_CHECK_INTERVAL_S = 30.0
MAX_HEALTH_BYTES = 8192


@dataclass(frozen=True)
class IngestConfig:
    database_url: str
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str
    mqtt_password: str
    mqtt_ca_file: str

    @classmethod
    def from_environment(cls) -> "IngestConfig":
        try:
            return cls(
                database_url=os.environ["CW_INGEST_DATABASE_URL"],
                mqtt_host=os.environ["CW_MQTT_HOST"],
                mqtt_port=int(os.environ.get("CW_MQTT_PORT", "8883")),
                mqtt_username=os.environ.get("CW_MQTT_USERNAME", "ingest"),
                mqtt_password=os.environ["CW_MQTT_PASSWORD"],
                mqtt_ca_file=os.environ["CW_MQTT_CA_FILE"],
            )
        except KeyError as error:
            sys.exit(f"missing environment variable {error}")


class Ingest:
    def __init__(self, config: IngestConfig) -> None:
        self._config = config
        self._stop = threading.Event()
        self._messages: queue.Queue[mqtt.MQTTMessage] = queue.Queue(maxsize=QUEUE_MESSAGES)
        self._listening_since: datetime | None = None
        self._webhooks = WebhookSender()
        self._client = self._new_client()
        self._next_silent_check = 0.0

    def _new_client(self) -> mqtt.Client:
        config = self._config
        client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=config.mqtt_username,
            protocol=MQTTProtocolVersion.MQTTv5,
        )
        client.username_pw_set(config.mqtt_username, config.mqtt_password)
        client.tls_set(ca_certs=config.mqtt_ca_file, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        client.reconnect_delay_set(1, 10)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    def _on_connect(
        self, client: mqtt.Client, _data: Any, _flags: Any, reason: Any, _props: Any
    ) -> None:
        if reason.is_failure:
            log(logger, logging.ERROR, "mqtt_login_refused", reason=str(reason))
            return
        client.subscribe([("cw/v1/+/up", 1), ("cw/v1/+/status", 1)])
        self._listening_since = datetime.now(UTC)
        log(logger, logging.INFO, "mqtt_connected", host=self._config.mqtt_host)

    def _on_disconnect(self, *_: Any) -> None:
        self._listening_since = None
        log(logger, logging.WARNING, "mqtt_disconnected")

    def _on_message(self, _client: mqtt.Client, _data: Any, message: mqtt.MQTTMessage) -> None:
        try:
            self._messages.put_nowait(message)
        except queue.Full:
            # Safe to lose: without an ACK the device sends the batch again.
            log(logger, logging.WARNING, "queue_full", topic=message.topic)

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        self._client.connect_async(self._config.mqtt_host, self._config.mqtt_port)
        self._client.loop_start()
        while not self._stop.is_set():
            try:
                with psycopg.connect(self._config.database_url, autocommit=True) as conn:
                    log(logger, logging.INFO, "database_connected")
                    self._work(conn)
            except psycopg.Error as error:
                # The message in hand is lost here, but it was not acknowledged either.
                log(logger, logging.ERROR, "database_error", error=str(error))
                self._stop.wait(2)
        self._client.disconnect()
        self._client.loop_stop()

    def _work(self, conn: store.Connection) -> None:
        while not self._stop.is_set():
            self._check_silent(conn)
            try:
                message = self._messages.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._handle(conn, message)
            except psycopg.Error:
                raise
            except Exception:
                # A bug triggered by one device must not stop the others. No ACK was sent, so
                # its data stays in its buffer until the bug is fixed.
                logger.exception("message_failed", extra={"fields": {"topic": message.topic}})

    def _handle(self, conn: store.Connection, message: mqtt.MQTTMessage) -> None:
        if device := device_from_topic(message.topic, "up"):
            self.handle_batch(conn, device, bytes(message.payload))
        elif device := device_from_topic(message.topic, "status"):
            self._handle_status(conn, device, bytes(message.payload))

    def handle_batch(self, conn: store.Connection, name: str, payload: bytes) -> None:
        # The broker's ACL ties the topic to the login, so only the topic proves who sent this.
        device = store.find_device(conn, name)
        if device is None:
            log(logger, logging.ERROR, "unknown_device", device=name)
            return
        try:
            batch = decode_batch(payload)
        except MalformedBatch as error:
            store.reject_batch(conn, device, str(error), payload)
            log(logger, logging.ERROR, "operator_warning_batch_rejected",
                device=name, reason=str(error))  # fmt: skip
            self._acknowledge(name, Ack(rejected_sha256=payload_digest(payload)))
            return
        result = store.process_batch(conn, device, batch)
        # From here on the frames are durable. Everything before must not send an ACK.
        crash_point("ingest.after_commit")
        pause_point("ingest.after_commit")
        self._acknowledge(name, Ack(stream_id=batch.stream_id, last_seq=batch.last_seq))
        crash_point("ingest.after_ack")
        log(logger, logging.INFO, "batch_stored", device=name, last_seq=batch.last_seq,
            inserted=result.inserted, duplicates=result.duplicates)  # fmt: skip
        self._announce(conn, result.opened_alerts)

    def _acknowledge(self, device: str, ack: Ack) -> None:
        self._client.publish(topic_ack(device), ack.encode(), qos=1)

    def _handle_status(self, conn: store.Connection, name: str, payload: bytes) -> None:
        device = store.find_device(conn, name)
        try:
            health = json.loads(payload) if len(payload) <= MAX_HEALTH_BYTES else None
        except ValueError:
            health = None
        if device is None or not isinstance(health, dict):
            log(logger, logging.WARNING, "bad_status", device=name)
            return
        try:
            store.store_health(conn, device, health)
        except psycopg.DataError as error:
            log(logger, logging.WARNING, "bad_status", device=name, error=str(error))

    def _check_silent(self, conn: store.Connection) -> None:
        since = self._listening_since
        if since is None or time.monotonic() < self._next_silent_check:
            return
        self._next_silent_check = time.monotonic() + SILENT_CHECK_INTERVAL_S
        self._announce(conn, store.check_silent_sites(conn, datetime.now(UTC), since))

    def _announce(self, conn: store.Connection, alert_ids: list[int]) -> None:
        for alert_id in alert_ids:
            row = conn.execute(
                "SELECT a.rule, a.cell, a.severity, a.opened_at, a.peak_mv, s.id, s.name, "
                "t.webhook_url FROM alerts a JOIN sites s ON s.id = a.site_id "
                "JOIN tenants t ON t.id = a.tenant_id WHERE a.id = %s",
                (alert_id,),
            ).fetchone()
            assert row
            rule, cell, severity, opened_at, peak_mv, site_id, site_name, url = row
            log(logger, logging.WARNING, "alert_opened",
                alert=alert_id, rule=rule, cell=cell, site=site_id)  # fmt: skip
            if url:
                self._webhooks.enqueue(url, {
                    "alert_id": alert_id, "rule": rule, "title": RULES[rule].title, "cell": cell,
                    "severity": severity, "opened_at": opened_at.isoformat(), "peak_mv": peak_mv,
                    "site_id": site_id, "site": site_name,
                })  # fmt: skip


def main() -> None:
    setup_logging(os.environ.get("CW_LOG_LEVEL", "INFO"))
    ingest = Ingest(IngestConfig.from_environment())
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: ingest.stop())
    ingest.run()


if __name__ == "__main__":
    main()
