"""bms-sim drift -> CAN -> agent -> MQTT with TLS -> ingest -> database -> web interface.

The bus is python-can's in-process one, so this runs on every machine. The drop test and
test_socketcan.py cover separate processes and a real vcan0.
"""

import threading
from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient

from cellwatch.agent.config import load_config
from cellwatch.agent.main import run
from cellwatch.canbus import open_bus
from cellwatch.sim.bms import HOUR, PackModel, run_live
from cellwatch.sim.scenarios import SCENARIOS
from conftest import Broker, Factory, Service, wait_until
from helpers import Conn, alerts, stored_frames

CHANNEL = "virtual:e2e"


def test_drift_shows_an_alert_for_cell_7_in_the_web_interface(
    factory: Factory, broker: Broker, ingest_service: Service, ingest_conn: Conn,
    login: Callable[[str, str], TestClient], tmp_path: Path,
) -> None:  # fmt: skip
    company, other = factory.company(users=True), factory.company(users=True)
    manager = login(company.manager, company.password)
    # Ten minutes become five seconds, through the same form a manager uses.
    form = {"A1.limit_mv": "50", "A1.duration_s": "5"}
    assert manager.put(f"/sites/{company.site_id}/thresholds", data=form).status_code == 200
    ingest_service.start()

    config = load_config(None, {
        "CELLWATCH_AGENT_CAN_CHANNEL": CHANNEL,
        "CELLWATCH_AGENT_MQTT_HOST": broker.host,
        "CELLWATCH_AGENT_MQTT_PORT": str(broker.port),
        "CELLWATCH_AGENT_MQTT_DEVICE_ID": company.device_name,
        "CELLWATCH_AGENT_MQTT_PASSWORD": company.device_password,
        "CELLWATCH_AGENT_MQTT_CA_FILE": str(broker.ca_file),
        "CELLWATCH_AGENT_BUFFER_PATH": str(tmp_path / "outbox.db"),
        "CELLWATCH_AGENT_UPLOAD_BATCH_AGE_S": "1",
    })  # fmt: skip
    stop = threading.Event()
    agent = threading.Thread(target=run, args=(config, stop))
    model = PackModel(SCENARIOS["drift"], seed=1)
    with open_bus(CHANNEL) as bus:
        simulator = threading.Thread(target=run_live, args=(bus, model, 1.0, stop, 22 * HOUR))
        agent.start()
        simulator.start()
        try:
            wait_until(lambda: alerts(ingest_conn, company.site_id), 40, ingest_service.log())
        finally:
            stop.set()
            simulator.join()
            agent.join()

    assert alerts(ingest_conn, company.site_id) == [("A1", 7, "open")]
    page = manager.get("/alerts").text
    assert "Imbalance at rest" in page
    assert '<td data-label="Cell">7</td>' in page
    site = manager.get(f"/sites/{company.site_id}").text
    assert "Warning" in site
    assert "lowest cell 7" in site
    assert "Imbalance at rest" not in login(other.manager, other.password).get("/alerts").text
    seqs = [row[0] for row in stored_frames(ingest_conn, company.device.id)]
    assert seqs == list(range(1, len(seqs) + 1))
