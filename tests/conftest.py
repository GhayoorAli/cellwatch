"""Shared fixtures: one TimescaleDB and one Mosquitto container per test run."""

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from cellwatch.db import admin
from cellwatch.ingest.store import DeviceRow

ROOT = Path(__file__).parents[1]
DB_IMAGE = "timescale/timescaledb:2.32.1-pg17"
MQTT_IMAGE = "eclipse-mosquitto:2.1.2-alpine"
ROLE_PASSWORDS = {"cw_api": "test-api", "cw_ingest": "test-ingest"}
INGEST_MQTT_PASSWORD = "test-ingest-mqtt"


@dataclass(frozen=True)
class Database:
    host: str
    port: int

    def dsn(self, role: str = "postgres") -> str:
        password = ROLE_PASSWORDS.get(role, "test-admin")
        return f"postgresql://{role}:{password}@{self.host}:{self.port}/cellwatch"

    def connect(self, role: str = "postgres") -> psycopg.Connection[Any]:
        return psycopg.connect(self.dsn(role), autocommit=True)


@pytest.fixture(scope="session")
def database(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Database]:
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer(DB_IMAGE)
        .with_env("POSTGRES_PASSWORD", "test-admin")
        .with_env("POSTGRES_DB", "cellwatch")
        .with_env("TS_TUNE_MEMORY", "1GB")
        .with_env("TIMESCALEDB_TELEMETRY", "off")
        .with_exposed_ports(5432)
    )
    with container:
        db = Database(container.get_container_host_ip(), int(container.get_exposed_port(5432)))
        wait_until(lambda: _accepts(db), 60, "database did not start")
        admin.migrate(db.dsn(), ROLE_PASSWORDS)
        yield db


def _accepts(db: Database) -> bool:
    try:
        with db.connect() as conn:
            # The image restarts the server once after its setup scripts.
            started = conn.execute("SELECT now() - pg_postmaster_start_time()").fetchone()
            assert started
            return bool(started[0].total_seconds() > 1.5)
    except psycopg.OperationalError:
        return False


def wait_until(check: Callable[[], object], timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        time.sleep(0.1)


@dataclass
class Company:
    """One tenant with a site, a device and two users."""

    tenant_id: int
    site_id: int
    device: DeviceRow
    device_name: str
    device_password: str
    manager: str
    technician: str
    password: str = field(default="correct horse battery", repr=False)


class Factory:
    def __init__(self, conn: psycopg.Connection[Any], password_file: Path) -> None:
        self.conn = conn
        self.password_file = password_file

    def company(self, *, users: bool = False) -> Company:
        row = self.conn.execute("SELECT coalesce(max(id), 0) + 1 FROM tenants").fetchone()
        assert row
        number = row[0]
        tenant_id = admin.create_tenant(self.conn, f"Company {number}")
        site_id = admin.create_site(self.conn, tenant_id, f"Site of {number}", "Kiel")
        name, password = admin.register_device(self.conn, site_id, self.password_file)
        found = self.conn.execute(
            "SELECT id FROM devices WHERE mqtt_username = %s", (name,)
        ).fetchone()
        assert found
        company = Company(
            tenant_id, site_id, DeviceRow(found[0], tenant_id, site_id), name, password,
            f"manager@{number}.example", f"technician@{number}.example",
        )  # fmt: skip
        if users:
            for email, role in ((company.manager, "manager"), (company.technician, "technician")):
                admin.create_user(self.conn, tenant_id, email, company.password, role)
        return company


@pytest.fixture(scope="session")
def auth_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("auth")
    admin.set_mqtt_password(path / "passwd", "ingest", INGEST_MQTT_PASSWORD)
    return path


@pytest.fixture
def factory(database: Database, auth_dir: Path) -> Iterator[Factory]:
    with database.connect() as conn:
        yield Factory(conn, auth_dir / "passwd")


@pytest.fixture
def ingest_conn(database: Database) -> Iterator[psycopg.Connection[Any]]:
    """As cw_ingest, not as superuser, so missing grants are noticed."""
    with database.connect("cw_ingest") as conn:
        yield conn


@dataclass(frozen=True)
class Broker:
    host: str
    port: int
    ca_file: Path


@pytest.fixture(scope="session")
def broker(auth_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Broker]:
    """The production configuration: TLS, logins and ACL."""
    from testcontainers.core.container import DockerContainer

    certs = tmp_path_factory.mktemp("certs")
    subprocess.run(["sh", ROOT / "deploy/gen-dev-certs.sh", certs], check=True, capture_output=True)
    config = ROOT / "deploy/mosquitto"
    container = (
        DockerContainer(MQTT_IMAGE)
        .with_kwargs(entrypoint=["sh", "/entrypoint.sh"])
        .with_volume_mapping(str(config / "entrypoint.sh"), "/entrypoint.sh", "ro")
        .with_volume_mapping(
            str(config / "mosquitto.conf"), "/mosquitto/config/mosquitto.conf", "ro"
        )
        .with_volume_mapping(str(config / "acl"), "/mosquitto/config/acl", "ro")
        .with_volume_mapping(str(certs), "/certs", "ro")
        .with_volume_mapping(str(auth_dir), "/mosquitto/auth", "rw")
        .with_exposed_ports(8883)
    )
    with container:
        host = "127.0.0.1"
        port = int(container.get_exposed_port(8883))
        wait_until(lambda: b"running" in b"".join(container.get_logs()), 30, "broker did not start")
        yield Broker(host, port, certs / "ca.crt")


@dataclass
class Service:
    """A real child process, so that tests can kill it like a power cut would."""

    args: list[str]
    env: dict[str, str]
    log_path: Path
    process: subprocess.Popen[bytes] | None = None

    def start(self, **extra: str) -> "Service":
        with self.log_path.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", *self.args], env=os.environ | self.env | extra,
                stdout=log, stderr=log,
            )  # fmt: skip
        return self

    def wait(self, timeout: float) -> int:
        assert self.process
        return self.process.wait(timeout)

    def kill(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()

    def log(self) -> str:
        return self.log_path.read_text() if self.log_path.exists() else ""


@pytest.fixture
def ingest_service(database: Database, broker: Broker, tmp_path: Path) -> Iterator[Service]:
    env = {
        "CW_INGEST_DATABASE_URL": database.dsn("cw_ingest"),
        "CW_MQTT_HOST": broker.host,
        "CW_MQTT_PORT": str(broker.port),
        "CW_MQTT_PASSWORD": INGEST_MQTT_PASSWORD,
        "CW_MQTT_CA_FILE": str(broker.ca_file),
    }
    service = Service(["cellwatch.ingest.main"], env, tmp_path / "ingest.log")
    yield service
    service.kill()


@pytest.fixture
def agent_service(broker: Broker, tmp_path: Path) -> Iterator[Callable[[Company, str], Service]]:
    services: list[Service] = []

    def create(company: Company, channel: str) -> Service:
        env = {
            "CELLWATCH_AGENT_CAN_CHANNEL": channel,
            "CELLWATCH_AGENT_MQTT_HOST": broker.host,
            "CELLWATCH_AGENT_MQTT_PORT": str(broker.port),
            "CELLWATCH_AGENT_MQTT_DEVICE_ID": company.device_name,
            "CELLWATCH_AGENT_MQTT_PASSWORD": company.device_password,
            "CELLWATCH_AGENT_MQTT_CA_FILE": str(broker.ca_file),
            "CELLWATCH_AGENT_BUFFER_PATH": str(tmp_path / f"{company.device_name}.db"),
            "CELLWATCH_AGENT_UPLOAD_BATCH_AGE_S": "0.5",
            "CELLWATCH_AGENT_UPLOAD_ACK_TIMEOUT_S": "2",
        }
        log_path = tmp_path / f"{company.device_name}.log"
        service = Service(["cellwatch.agent.main", "run"], env, log_path)
        services.append(service)
        return service

    yield create
    for service in services:
        service.kill()


@pytest.fixture(scope="session")
def web(database: Database) -> Iterator[Any]:
    """The application, connected as cw_api. It is never given another login."""
    from cellwatch.api.app import Settings, create_app

    app = create_app(Settings(database.dsn("cw_api"), "test-secret-" * 4, cookie_secure=False))
    app.state.throttle = type(app.state.throttle)(limit=5)
    yield app


@pytest.fixture
def login(web: Any) -> Callable[[str, str], TestClient]:
    def sign_in(email: str, password: str) -> TestClient:
        client = TestClient(web, follow_redirects=False)
        token = csrf(client.get("/login").text)
        form = {"email": email, "password": password, "csrf_token": token}
        response = client.post("/login", data=form)
        assert response.status_code == 303, response.text
        client.headers["X-CSRF-Token"] = csrf(client.get("/sites").text)
        return client

    return sign_in


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match[1]
