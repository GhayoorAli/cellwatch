"""Operator command line. Operator actions exist only here, never in the web interface."""

import argparse
import os
import secrets
import sys
from pathlib import Path

import psycopg

from cellwatch.db import admin


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"missing environment variable {name}")
    return value


def _password_file() -> Path:
    return Path(_env("CW_MQTT_PASSWORD_FILE"))


def _migrate(_: argparse.Namespace) -> None:
    passwords = {"cw_api": _env("CW_API_DB_PASSWORD"), "cw_ingest": _env("CW_INGEST_DB_PASSWORD")}
    admin.migrate(_env("CW_ADMIN_DATABASE_URL"), passwords)
    # The broker login of the ingest service lives in the same password file as the devices.
    admin.set_mqtt_password(_password_file(), "ingest", _env("CW_MQTT_PASSWORD"))
    print("database is up to date")


def _create_company(args: argparse.Namespace) -> None:
    password = new_password()
    with psycopg.connect(_env("CW_ADMIN_DATABASE_URL")) as conn:
        tenant_id = admin.create_tenant(conn, args.name)
        admin.create_user(conn, tenant_id, args.manager_email, password, "manager")
    print(f"company ID:       {tenant_id}")
    print(f"manager:          {args.manager_email}")
    print(f"password (once):  {password}")


def new_password() -> str:
    return secrets.token_urlsafe(12)


def _create_site(args: argparse.Namespace) -> None:
    with psycopg.connect(_env("CW_ADMIN_DATABASE_URL")) as conn:
        site_id = admin.create_site(conn, args.company, args.name, args.city)
    print(f"site ID: {site_id}")


def _register_device(args: argparse.Namespace) -> None:
    with psycopg.connect(_env("CW_ADMIN_DATABASE_URL")) as conn:
        device, password = admin.register_device(conn, args.site, _password_file())
    print(f"device ID:        {device}")
    print(f"password (once):  {password}")


def _devices(_: argparse.Namespace) -> None:
    with psycopg.connect(_env("CW_ADMIN_DATABASE_URL")) as conn:
        rows = conn.execute(
            "SELECT d.mqtt_username, t.name, s.id, s.name, d.last_seen_at, "
            "d.health->>'state', (SELECT count(*) FROM rejected_batches r WHERE r.device_id = d.id)"
            " FROM devices d JOIN sites s ON s.id = d.site_id JOIN tenants t ON t.id = d.tenant_id "
            "ORDER BY d.id"
        ).fetchall()
    for name, tenant, site_id, site, seen, state, rejected in rows:
        warning = f"  WARNING: {rejected} rejected batches" if rejected else ""
        print(f"{name}  {tenant} / {site} (site {site_id})  {state or 'never online'}  "
              f"last data {seen or '-'}{warning}")  # fmt: skip


def _seed_fleet(args: argparse.Namespace) -> None:
    from cellwatch.sim.fleet import seed_fleet

    seed_fleet(_env("CW_ADMIN_DATABASE_URL"), _password_file(), args.output)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cellwatch", description=__doc__)
    commands = parser.add_subparsers(required=True).add_parser(
        "admin", help="platform operator actions"
    ).add_subparsers(required=True)  # fmt: skip

    commands.add_parser("migrate", help="create or upgrade the database").set_defaults(run=_migrate)
    company = commands.add_parser("create-company", help="create an installer company")
    company.add_argument("--name", required=True)
    company.add_argument("--manager-email", required=True)
    company.set_defaults(run=_create_company)
    site = commands.add_parser("create-site", help="create a site for a company")
    site.add_argument("--company", type=int, required=True, metavar="ID")
    site.add_argument("--name", required=True)
    site.add_argument("--city", required=True, help="city only, never a full address")
    site.set_defaults(run=_create_site)
    device = commands.add_parser("register-device", help="create a device login for a site")
    device.add_argument("--site", type=int, required=True, metavar="ID")
    device.set_defaults(run=_register_device)
    commands.add_parser("devices", help="list devices and warnings").set_defaults(run=_devices)
    seed = commands.add_parser("seed-fleet", help="create SIMULATED companies and sites")
    seed.add_argument("--output", type=Path, required=True, help="directory for generated logins")
    seed.set_defaults(run=_seed_fleet)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        args.run(args)
    except (admin.AdminError, psycopg.Error) as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
