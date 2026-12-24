"""Demo data: two installer companies and five sites. All of it is SIMULATED."""

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from cellwatch.cli import new_password
from cellwatch.db import admin
from cellwatch.sim.bms import HOUR, PackModel
from cellwatch.sim.offline import run_offline
from cellwatch.sim.scenarios import SCENARIOS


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
    model_clock(output)
    marker.write_text(json.dumps(sites, indent=2))
    print("\n".join(lines))


HISTORY_HOURS = 26
CAUGHT_UP_S = 10


# The chart then shows the healthy pack, the falling cell and the moment of the alert.
DRIFT_AFTER_S = 5 * HOUR


def model_clock(output: Path) -> tuple[datetime, int]:
    """Model second 0 of the demo (midnight UTC before the history starts) and the drift start.

    History and live simulators share both, so the model's day follows the clock and a restarted
    container continues at the right place.
    """
    file = output / "clock.json"
    if not file.exists():
        start = datetime.now(UTC) - timedelta(hours=HISTORY_HOURS)
        midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
        drift_start_s = int((start - midnight).total_seconds()) + DRIFT_AFTER_S
        file.write_text(json.dumps([midnight.isoformat(), drift_start_s]))
    epoch, drift_start_s = json.loads(file.read_text())
    return datetime.fromisoformat(epoch), drift_start_s


def write_history(key: str, output: Path) -> None:
    """The last 26 hours for one site, in rounds until it has caught up with the clock."""
    done = output / f"{key}.done"
    if done.exists():
        return
    site = next(s for s in json.loads((output / "sites.json").read_text()) if s["key"] == key)
    epoch, drift_start_s = model_clock(output)
    model = PackModel(SCENARIOS[site["scenario"]], site["seed"], drift_start_s)
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=HISTORY_HOURS)
    while (seconds := int((datetime.now(UTC) - start).total_seconds())) > CAUGHT_UP_S:
        first = int((start - epoch).total_seconds())
        print(json.dumps(run_offline(model, site["device"], start, seconds, first)))
        start += timedelta(seconds=seconds)
    done.touch()


if __name__ == "__main__":
    write_history(sys.argv[1], Path("/demo"))
