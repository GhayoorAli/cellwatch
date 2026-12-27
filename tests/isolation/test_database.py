"""Tenant isolation in PostgreSQL itself, as role cw_api and never as superuser."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import errors

from cellwatch.db.models import Base
from cellwatch.ingest import store
from conftest import Company, Database, Factory
from helpers import Conn, simulated, store_all, to_batches

TELEMETRY_VIEWS = ("cell_samples_v", "pack_minutes_v", "temp_samples_v")
TENANT_TABLES = ("tenants", "users", "sites", "devices", "thresholds", "alerts", "alert_events")
NO_ACCESS = (
    "raw_frames", "cell_samples", "pack_minutes", "temp_samples", "rejected_batches", "alert_state",
)  # fmt: skip
OLD = datetime.now(UTC).replace(microsecond=0) - timedelta(days=20)


@dataclass
class World:
    a: Company
    b: Company


@pytest.fixture(scope="module")
def world(database: Database, auth_dir: object) -> World:
    """Two companies with rows in every table, old enough to live in the columnstore."""
    with database.connect() as conn, database.connect("cw_ingest") as ingest:
        make = Factory(conn, auth_dir / "passwd")  # type: ignore[operator]
        result = World(make.company(users=True), make.company(users=True))
        for company in (result.a, result.b):
            store_all(ingest, company.device, to_batches(simulated("healthy", 200, OLD)))
            store.open_alert(ingest, company.device, "A1", 7, OLD, 60, {})
            conn.execute("INSERT INTO thresholds VALUES(%s, 'A5', '{}')", (company.site_id,))
        for table in ("cell_samples", "temp_samples"):
            for (chunk,) in conn.execute(f"SELECT show_chunks('{table}')::text").fetchall():
                conn.execute(f"CALL convert_to_columnstore('{chunk}', if_not_columnstore => true)")
        conn.execute("CALL refresh_continuous_aggregate('pack_minutes', NULL, NULL)")
    return result


@pytest.fixture
def api(database: Database) -> Iterator[Conn]:
    with database.connect("cw_api") as conn:
        yield conn


def set_tenant(conn: Conn, tenant: object) -> None:
    conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant),))


def count(conn: Conn, table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row
    return int(row[0])


def test_samples_really_are_in_the_columnstore(world: World, database: Database) -> None:
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT is_compressed FROM timescaledb_information.chunks "
            "WHERE hypertable_name IN ('cell_samples', 'temp_samples') "
            "AND range_start <= %s AND range_end > %s",
            (OLD, OLD),
        ).fetchall()
    assert rows == [(True,), (True,)]


def test_api_role_has_no_special_rights(api: Conn) -> None:
    rows = api.execute(
        "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname LIKE 'cw_%'"
    ).fetchall()
    assert len(rows) == 4
    assert not any(is_super or bypass for _, is_super, bypass in rows)
    owned = api.execute(
        "SELECT count(*) FROM pg_class WHERE relkind = 'r' AND pg_get_userbyid(relowner) "
        "IN ('cw_view', 'cw_api', 'cw_auth', 'cw_ingest')"
    ).fetchone()
    assert owned == (0,)


def test_every_table_is_covered_here(database: Database) -> None:
    """A new table must be added to one of the lists above."""
    tables = set(Base.metadata.tables)
    assert tables <= {*TENANT_TABLES, *NO_ACCESS}
    with database.connect() as conn:
        forced = conn.execute(
            "SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity"
        ).fetchall()
    assert {name for (name,) in forced} == set(TENANT_TABLES)


@pytest.mark.parametrize("table", [*TENANT_TABLES, *TELEMETRY_VIEWS])
def test_no_tenant_means_no_rows(world: World, api: Conn, table: str) -> None:
    assert count(api, table) == 0
    with api.transaction():
        set_tenant(api, "")
        assert count(api, table) == 0


@pytest.mark.parametrize("table", [*TENANT_TABLES, *TELEMETRY_VIEWS])
def test_unknown_tenant_sees_nothing(world: World, api: Conn, table: str) -> None:
    with api.transaction():
        set_tenant(api, 999_999)
        assert count(api, table) == 0


@pytest.mark.parametrize("name", ["a", "b"])
def test_correct_tenant_sees_exactly_its_own_rows(world: World, api: Conn, name: str) -> None:
    company: Company = getattr(world, name)
    with api.transaction():
        set_tenant(api, company.tenant_id)
        assert {t: count(api, t) for t in TENANT_TABLES} == {
            "tenants": 1, "users": 2, "sites": 1, "devices": 1, "thresholds": 1, "alerts": 1,
            "alert_events": 1,
        }  # fmt: skip
        # 200 s of simulated data: one cell sample per second, one temperature frame every 5 s.
        expected = (("cell_samples_v", 200), ("pack_minutes_v", None), ("temp_samples_v", 40))
        for view, rows in expected:
            found = api.execute(f"SELECT device_id, count(*) FROM {view} GROUP BY 1").fetchall()
            assert [device for device, _ in found] == [company.device.id]
            assert rows is None or found[0][1] == rows


@pytest.mark.parametrize("view", TELEMETRY_VIEWS)
def test_naming_the_other_device_does_not_help(world: World, api: Conn, view: str) -> None:
    with api.transaction():
        set_tenant(api, world.a.tenant_id)
        query = f"SELECT count(*) FROM {view} WHERE device_id = %s OR device_id = %s + 0"
        other = world.b.device.id
        assert api.execute(query, (other, other)).fetchone() == (0,)


def test_a_leaky_function_sees_no_foreign_rows(world: World, api: Conn) -> None:
    """Without security_barrier, a cheap function in WHERE could run before the join filter."""
    with api.transaction():
        set_tenant(api, world.a.tenant_id)
        # Division by zero would be raised for a row of the other device.
        api.execute(
            "SELECT count(*) FROM cell_samples_v WHERE 1 / (device_id - %s) IS NOT NULL",
            (world.b.device.id,),
        )


@pytest.mark.parametrize("table", NO_ACCESS)
def test_api_cannot_read_telemetry_tables(world: World, api: Conn, table: str) -> None:
    with api.transaction():
        set_tenant(api, world.a.tenant_id)
        with pytest.raises(errors.InsufficientPrivilege), api.transaction():
            api.execute(f"SELECT 1 FROM {table}")


# TimescaleDB grants these two to everybody. They hold job statistics, no telemetry.
PUBLIC_BOOKKEEPING = {"bgw_job_stat", "bgw_policy_chunk_stats"}


def test_chunks_cannot_be_read_directly(world: World, api: Conn, database: Database) -> None:
    with database.connect() as conn:
        tables = conn.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = '_timescaledb_internal' AND c.relkind = 'r'"
        ).fetchall()
    names = {name for (name,) in tables}
    assert len(names - PUBLIC_BOOKKEEPING) >= 4, "raw, sample, compressed and aggregate chunks"
    for name in names - PUBLIC_BOOKKEEPING:
        with pytest.raises(errors.InsufficientPrivilege):
            api.execute(f"SELECT 1 FROM _timescaledb_internal.{name}")


def test_tenant_setting_ends_with_the_transaction(world: World, api: Conn) -> None:
    with api.transaction():
        set_tenant(api, world.a.tenant_id)
        assert count(api, "sites") == 1
    assert count(api, "sites") == 0


def test_writes_into_another_tenant_fail(world: World, api: Conn) -> None:
    a, b = world.a, world.b
    refused = [
        ("INSERT INTO sites(tenant_id, name, city) VALUES(%s, 'x', 'x')", b.tenant_id),
        ("INSERT INTO thresholds VALUES(%s, 'A1', '{}')", b.site_id),
        ("INSERT INTO users(tenant_id, email, password_hash, role) "
         "VALUES(%s, 'x@x.example', 'x', 'manager')", b.tenant_id),
        ("INSERT INTO alert_events(alert_id, new_state) "
         "SELECT id + 1, 'open' FROM alerts WHERE site_id <> %s", b.site_id),
    ]  # fmt: skip
    for statement, value in refused:
        with api.transaction(force_rollback=True):
            set_tenant(api, a.tenant_id)
            with pytest.raises(errors.InsufficientPrivilege), api.transaction():
                api.execute(statement, (value,))
    ignored = [
        ("UPDATE alerts SET state = 'resolved' WHERE site_id = %s", b.site_id),
        ("UPDATE users SET active = false WHERE tenant_id = %s", b.tenant_id),
        ("UPDATE thresholds SET params = '{}' WHERE site_id = %s", b.site_id),
        ("UPDATE tenants SET webhook_url = 'x' WHERE id = %s", b.tenant_id),
    ]
    with api.transaction(force_rollback=True):
        set_tenant(api, a.tenant_id)
        for statement, value in ignored:
            assert api.execute(statement, (value,)).rowcount == 0


def test_login_function_is_narrow(world: World, api: Conn, database: Database) -> None:
    query = "SELECT id, tenant_id FROM auth_lookup(%s)"
    rows = api.execute(query, (world.a.manager.upper(),)).fetchall()
    assert [tenant for _, tenant in rows] == [world.a.tenant_id]
    for pattern in ("%", "", None, "nobody@example.com"):
        assert api.execute(query, (pattern,)).fetchall() == []
    with database.connect("cw_ingest") as ingest, pytest.raises(psycopg.errors.Error):
        ingest.execute(query, (world.a.manager,))
