"""Migrations and operator actions. These run with the database owner's rights, CLI only."""

import base64
import hashlib
import os
import secrets
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine

LOGIN_ROLES = ("cw_api", "cw_ingest")
GROUP_ROLES = ("cw_view", "cw_auth")
MOSQUITTO_ITERATIONS = 210_000


class AdminError(Exception):
    pass


def sqlalchemy_url(dsn: str) -> str:
    return dsn.replace("postgresql://", "postgresql+psycopg://", 1)


def migrate(dsn: str, passwords: dict[str, str]) -> None:
    """Creates the roles, then upgrades the schema. Safe to run again."""
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        # Roles belong to the whole server, not to one database.
        conn.execute("SELECT pg_advisory_xact_lock(4242)")
        existing = {row[0] for row in conn.execute("SELECT rolname FROM pg_roles")}
        for role in (*LOGIN_ROLES, *GROUP_ROLES):
            if role not in existing:
                conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        for role in LOGIN_ROLES:
            conn.execute(
                sql.SQL("ALTER ROLE {} LOGIN NOBYPASSRLS PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(passwords[role])
                )
            )
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    engine = create_engine(sqlalchemy_url(dsn))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()


def create_tenant(conn: psycopg.Connection[Any], name: str) -> int:
    row = conn.execute("INSERT INTO tenants(name) VALUES(%s) RETURNING id", (name,)).fetchone()
    assert row
    return int(row[0])


def create_site(conn: psycopg.Connection[Any], tenant_id: int, name: str, city: str) -> int:
    row = conn.execute(
        "INSERT INTO sites(tenant_id, name, city, commissioned_on) "
        "VALUES(%s, %s, %s, current_date) RETURNING id",
        (tenant_id, name, city),
    ).fetchone()
    assert row
    return int(row[0])


def create_user(
    conn: psycopg.Connection[Any], tenant_id: int, email: str, password: str, role: str
) -> int:
    from cellwatch.api.auth import hash_password

    row = conn.execute(
        "INSERT INTO users(tenant_id, email, password_hash, role) "
        "VALUES(%s, lower(%s), %s, %s) RETURNING id",
        (tenant_id, email, hash_password(password), role),
    ).fetchone()
    assert row
    return int(row[0])


def mosquitto_hash(password: str) -> str:
    """Mosquitto's ``$7$`` format: PBKDF2 with SHA-512."""
    salt = os.urandom(12)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, MOSQUITTO_ITERATIONS)
    fields = ("7", str(MOSQUITTO_ITERATIONS), base64.b64encode(salt), base64.b64encode(digest))
    return "$" + "$".join(f if isinstance(f, str) else f.decode() for f in fields)


def set_mqtt_password(password_file: Path, username: str, password: str) -> None:
    """Replaces the file atomically. The broker container notices the change and reloads."""
    lines = password_file.read_text().splitlines() if password_file.exists() else []
    lines = [line for line in lines if line and not line.startswith(f"{username}:")]
    lines.append(f"{username}:{mosquitto_hash(password)}")
    temporary = password_file.with_name(password_file.name + ".new")
    temporary.touch(mode=0o600)
    temporary.write_text("\n".join(lines) + "\n")
    if password_file.exists() and os.geteuid() == 0:
        owner = password_file.stat()
        os.chown(temporary, owner.st_uid, owner.st_gid)
    os.replace(temporary, password_file)


def register_device(
    conn: psycopg.Connection[Any], site_id: int, password_file: Path
) -> tuple[str, str]:
    """Returns device ID and password. The password is stored only as a hash."""
    device, password = f"dev-{secrets.token_hex(6)}", secrets.token_urlsafe(24)
    with conn.transaction():
        site = conn.execute("SELECT tenant_id FROM sites WHERE id = %s", (site_id,)).fetchone()
        if site is None:
            raise AdminError(f"site {site_id} does not exist")
        inserted = conn.execute(
            "INSERT INTO devices(tenant_id, site_id, mqtt_username) VALUES(%s, %s, %s) "
            "ON CONFLICT (site_id) DO NOTHING RETURNING id",
            (site[0], site_id, device),
        ).fetchone()
        if inserted is None:
            raise AdminError(f"site {site_id} already has a device")
        set_mqtt_password(password_file, device, password)
    return device, password
