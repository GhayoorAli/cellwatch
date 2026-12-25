"""Agent and ingest as real processes, with a real broker. Section 5.2 and the crash tests."""

import zlib
from collections.abc import Callable
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.enums import CallbackAPIVersion, MQTTProtocolVersion

from cellwatch.agent.outbox import Outbox
from conftest import Broker, Company, Factory, Service, wait_until
from helpers import Conn, simulated, stored_frames

AgentFactory = Callable[[Company, str], Service]
FRAMES = simulated("healthy", 110)  # about 700 frames, so three batches


def fill_outbox(path: Path) -> Outbox:
    outbox = Outbox(path, 10**8)
    outbox.append([(ts, can_id, bytes.fromhex(data)) for _, ts, can_id, data in FRAMES])
    return outbox


CRASH_POINTS = [
    ("agent.before_publish", 1),
    ("agent.after_publish", 1),
    ("agent.after_ack", 1),
    ("agent.after_delete", 1),
    ("ingest.before_commit", 1),
    ("ingest.after_commit", 1),
    ("ingest.after_ack", 1),
]


@pytest.mark.parametrize(("point", "skip"), CRASH_POINTS)
def test_kill_9_at_every_step_loses_and_duplicates_nothing(
    point: str, skip: int, factory: Factory, ingest_conn: Conn, ingest_service: Service,
    agent_service: AgentFactory, tmp_path: Path,
) -> None:  # fmt: skip
    company = factory.company()
    outbox = fill_outbox(tmp_path / f"{company.device_name}.db")
    agent = agent_service(company, "virtual:none")
    crash = {"CW_TEST_CRASH_AT": point, "CW_TEST_CRASH_AFTER": str(skip)}
    ingest_service.start(**(crash if point.startswith("ingest") else {}))
    wait_until(lambda: "mqtt_connected" in ingest_service.log(), 15, "ingest did not connect")
    agent.start(**(crash if point.startswith("agent") else {}))

    victim = ingest_service if point.startswith("ingest") else agent
    assert victim.wait(20) == -9, "the process must have died at the crash point"
    victim.start()

    wait_until(lambda: outbox.stats().frames == 0, 30, f"outbox not empty: {agent.log()[-2000:]}")
    assert stored_frames(ingest_conn, company.device.id) == FRAMES


def test_malformed_batch_is_stored_acknowledged_and_does_not_block(
    factory: Factory, ingest_conn: Conn, ingest_service: Service, broker: Broker
) -> None:
    company = factory.company()
    ingest_service.start()
    wait_until(lambda: "mqtt_connected" in ingest_service.log(), 15, "ingest did not connect")
    replies: list[bytes] = []
    wait_for_login(broker, company)
    client = connect(broker, company.device_name, company.device_password)
    client.on_message = lambda _c, _d, message: replies.append(bytes(message.payload))
    client.subscribe(f"cw/v1/{company.device_name}/ack", qos=1)
    client.publish(f"cw/v1/{company.device_name}/up", zlib.compress(b'{"v": 9}'), qos=1)
    try:
        wait_until(lambda: replies, 10, "no answer")
    finally:
        client.disconnect()
        client.loop_stop()
    assert b"rejected_sha256" in replies[0]
    assert "operator_warning_batch_rejected" in ingest_service.log()
    row = factory.conn.execute(
        "SELECT reason, payload FROM rejected_batches WHERE device_id = %s",
        (company.device.id,),
    ).fetchone()
    assert row
    assert zlib.decompress(row[1]) == b'{"v": 9}'


def wait_for_login(broker: Broker, company: Company) -> None:
    """The broker reloads the password file within about a second. Until then a new device is
    refused, and a client that reconnects by itself would have lost its subscription."""

    def works() -> bool:
        results: list[object] = []
        client = connect(broker, company.device_name, company.device_password, results)
        client.disconnect()
        client.loop_stop()
        return not results[0].is_failure  # type: ignore[attr-defined]

    wait_until(works, 10, "device cannot log in")


def connect(
    broker: Broker, user: str, password: str, results: list[object] | None = None
) -> mqtt.Client:
    client = mqtt.Client(CallbackAPIVersion.VERSION2, protocol=MQTTProtocolVersion.MQTTv5)
    client.username_pw_set(user, password)
    client.tls_set(ca_certs=str(broker.ca_file))
    connected: list[object] = results if results is not None else []
    client.on_connect = lambda _c, _d, _f, reason, _p: connected.append(reason)
    client.connect(broker.host, broker.port)
    client.loop_start()
    wait_until(lambda: connected, 10, "no CONNACK")
    return client


class TestBrokerSecurity:
    @pytest.fixture
    def pair(self, factory: Factory, broker: Broker) -> tuple[Company, Company]:
        a, b = factory.company(), factory.company()

        wait_for_login(broker, a)
        wait_for_login(broker, b)
        return a, b

    def test_device_can_use_only_its_own_topics(
        self, pair: tuple[Company, Company], broker: Broker
    ) -> None:
        a, b = pair
        victim = connect(broker, b.device_name, b.device_password)
        attacker = connect(broker, a.device_name, a.device_password)
        codes: dict[int, int] = {}
        received: list[str] = []
        attacker.on_publish = lambda _c, _d, mid, reason, _p: codes.update({mid: reason.value})
        attacker.on_message = lambda _c, _d, message: received.append(message.topic)
        try:
            own = [attacker.publish(f"cw/v1/{a.device_name}/{t}", b"x", 1).mid
                   for t in ("up", "status")]  # fmt: skip
            foreign = [attacker.publish(topic, b"x", 1).mid for topic in (
                f"cw/v1/{b.device_name}/up", f"cw/v1/{b.device_name}/status",
                f"cw/v1/{b.device_name}/ack", f"cw/v1/{a.device_name}/ack",
            )]  # fmt: skip
            for topic in (f"cw/v1/{b.device_name}/#", "cw/v1/+/up", "#"):
                attacker.subscribe(topic, qos=1)
            wait_until(lambda: len(codes) == 6, 10, "missing PUBACK")
            # The victim's own traffic, and an ACK to it, must not reach the attacker.
            victim.publish(f"cw/v1/{b.device_name}/up", b"secret", 1).wait_for_publish(5)
            victim.publish(f"cw/v1/{b.device_name}/status", b"secret", 1).wait_for_publish(5)
            attacker.publish(f"cw/v1/{a.device_name}/up", b"x", 1).wait_for_publish(5)
        finally:
            for client in (attacker, victim):
                client.disconnect()
                client.loop_stop()
        not_authorised = 0x87
        assert all(codes[mid] < 0x80 for mid in own)
        assert [codes[mid] for mid in foreign] == [not_authorised] * 4
        assert not [topic for topic in received if a.device_name not in topic]

    def test_wrong_password_and_anonymous_are_refused(
        self, pair: tuple[Company, Company], broker: Broker
    ) -> None:
        for user, password in ((pair[0].device_name, "wrong"), ("nobody", "x"), ("", "")):
            results: list[object] = []
            client = connect(broker, user, password, results)
            client.loop_stop()
            assert results[0].is_failure  # type: ignore[attr-defined]

    def test_unknown_certificate_authority_is_refused(self, broker: Broker) -> None:
        client = mqtt.Client(CallbackAPIVersion.VERSION2)
        client.tls_set()
        with pytest.raises(OSError, match="certificate verify failed"):
            client.connect(broker.host, broker.port)
