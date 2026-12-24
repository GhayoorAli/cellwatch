"""Demo data: two installer companies and five sites. All of it is SIMULATED."""

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from cellwatch.cli import new_password
from cellwatch.db import admin


@dataclass(frozen=True)
class DemoSite:
    key: str
    company: str
    name: str
    city: str
    scenario: str
    seed: int


COMPANIES = {
    "Nordlicht Solar (demo)": "nordlicht",
    "Sonnenhof Energie (demo)": "sonnenhof",
}
SITES = (
    DemoSite("site1", "Nordlicht Solar (demo)", "Haus Birkenweg", "Kiel", "drift", 1),
    DemoSite("site2", "Nordlicht Solar (demo)", "Haus Seeblick", "Lübeck", "healthy", 2),
    DemoSite("site3", "Nordlicht Solar (demo)", "Haus Deichstraße", "Husum", "high_resistance", 3),
    DemoSite("site4", "Sonnenhof Energie (demo)", "Haus Weinberg", "Freiburg", "healthy", 4),
    DemoSite("site5", "Sonnenhof Energie (demo)", "Haus Rosengarten", "Ulm", "sensor_missing", 5),
)


def seed_demo(dsn: str, password_file: Path, output: Path) -> None:
    """Creates companies, users, sites and devices once. A second run changes nothing."""
    marker = output / "sites.json"
    if marker.exists():
        print("demo data already exists")
        return
    output.mkdir(parents=True, exist_ok=True)
    lines = ["CellWatch demo logins (generated, simulated data)", ""]
    sites = []
    with psycopg.connect(dsn) as conn:
        tenants = {}
        for company, slug in COMPANIES.items():
            tenants[company] = admin.create_tenant(conn, company)
            for role in ("manager", "technician"):
                email, password = f"{role}@{slug}.example", new_password()
                admin.create_user(conn, tenants[company], email, password, role)
                lines.append(f"{company:<26} {email:<32} {password}")
        for site in SITES:
            site_id = admin.create_site(conn, tenants[site.company], site.name, site.city)
            device, password = admin.register_device(conn, site_id, password_file)
            (output / f"{site.key}.password").write_text(password + "\n")
            sites.append({"key": site.key, "device": device, "scenario": site.scenario,
                          "seed": site.seed})  # fmt: skip
    (output / "logins.txt").write_text("\n".join(lines) + "\n")
    marker.write_text(json.dumps(sites, indent=2))
    print("\n".join(lines))


HISTORY_HOURS = 26


def write_history(key: str, output: Path) -> None:
    """26 hours up to now for one site. The live simulator continues at the same model time."""
    from cellwatch.sim.bms import HOUR, PackModel
    from cellwatch.sim.offline import run_offline
    from cellwatch.sim.scenarios import SCENARIOS

    offset_file = output / f"{key}.offset"
    if offset_file.exists():
        return
    site = next(s for s in json.loads((output / "sites.json").read_text()) if s["key"] == key)
    now = datetime.now(UTC).replace(microsecond=0)
    start = now - timedelta(hours=HISTORY_HOURS)
    # The model's day follows the clock, so the solar peak is at noon UTC.
    start_second = start.hour * HOUR + start.minute * 60 + start.second
    model = PackModel(SCENARIOS[site["scenario"]], site["seed"])
    result = run_offline(model, site["device"], start, HISTORY_HOURS * HOUR, start_second)
    offset_file.write_text(str(start_second / HOUR + HISTORY_HOURS))
    print(json.dumps(result))


if __name__ == "__main__":
    write_history(sys.argv[1], Path("/demo"))
