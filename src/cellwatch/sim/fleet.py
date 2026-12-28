"""Fleet data: two installer companies and 25 sites. All of it is SIMULATED.

Five sites send every second, like the protocol table says, and each has its own container.
The other simulated BMS send every 10 s and share one "fleet" process, so that 25 sites fill
neither the disk nor the memory of a laptop (decision 20).
"""

import json
import os
import signal
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import psycopg

from cellwatch.agent.config import AgentConfig
from cellwatch.agent.main import run as run_agent
from cellwatch.canbus import open_bus
from cellwatch.cli import new_password
from cellwatch.db import admin
from cellwatch.logs import setup_logging
from cellwatch.sim.bms import HOUR, REFERENCE, PackModel, Profile, run_live
from cellwatch.sim.offline import run_offline
from cellwatch.sim.scenarios import SCENARIOS

NORTH, SOUTH = "Nordlicht Solar", "Sonnenhof Energie"
COMPANIES = {NORTH: "nordlicht", SOUTH: "sonnenhof"}
SLOW_PERIOD_S = 10
STANDBY_AH_PER_DAY = 6.8  # 17 h at 0.4 A
DAILY_SURPLUS_AH = 3.2  # as in the reference day, so the midnight recalibration stays small


def household(charge_a: float, start_soc: float, shift_min: int, period_s: int) -> Profile:
    """A day that ends about where it started: the evening takes what the sun brought."""
    discharge_a = -(charge_a * 4 - STANDBY_AH_PER_DAY - DAILY_SURPLUS_AH) / 3
    return Profile(charge_a, round(discharge_a, 2), start_soc, shift_min * 60, period_s)


@dataclass(frozen=True)
class FleetSite:
    key: str
    company: str
    name: str
    city: str
    scenario: str = "healthy"
    seed: int = 0
    profile: Profile = REFERENCE
    # Changes to the named scenario, for example another cell.
    changes: dict[str, Any] = field(default_factory=dict)
    silent_hours_ago: float | None = None  # the BMS stopped sending this long before the start
    offline_hours_ago: float | None = None  # the whole device went off: no agent runs either
    device: bool = True  # False: a new site that still waits for its device


def _slow(charge_a: float, start_soc: float, shift_min: int) -> Profile:
    return household(charge_a, start_soc, shift_min, SLOW_PERIOD_S)


SITES = (
    FleetSite("site1", NORTH, "Haus Birkenweg", "Kiel", "drift", 1),
    FleetSite("site2", NORTH, "Haus Seeblick", "Lübeck", "healthy", 2),
    FleetSite("site3", NORTH, "Haus Deichstraße", "Husum", "high_resistance", 3),
    FleetSite("site4", SOUTH, "Haus Weinberg", "Freiburg", "healthy", 4),
    FleetSite("site5", SOUTH, "Haus Rosengarten", "Ulm", "sensor_missing", 5),
    FleetSite("site6", NORTH, "Haus Fördeblick", "Flensburg", "healthy", 6, _slow(14, 34, 20)),
    FleetSite("site7", NORTH, "Haus Lindenhof", "Rendsburg", "healthy", 7, _slow(12, 38, -35)),
    FleetSite("site8", NORTH, "Haus Am Hafen", "Eckernförde", "healthy", 8, _slow(15, 28, 45)),
    FleetSite("site9", NORTH, "Haus Möwenweg", "Büsum", "overtemp", 9, _slow(16, 30, 10),
             {"hot_sensor": 3, "hot_peak_c": 54.0}),
    FleetSite("site10", NORTH, "Haus Heidekamp", "Neumünster", "healthy", 10, _slow(13, 36, -15)),
    FleetSite("site11", NORTH, "Haus Kastanienallee", "Schleswig", "drift", 11, _slow(15, 32, 5),
             {"drift_cell": 12, "drift_mv_per_hour": 6.0, "drift_max_mv": 70.0}),
    FleetSite("site12", NORTH, "Haus Dünenblick", "Sankt Peter-Ording", "healthy", 12,
             _slow(11, 40, 60)),
    FleetSite("site13", NORTH, "Haus Schleiblick", "Kappeln", "healthy", 13, _slow(15, 30, -50)),
    FleetSite("site14", NORTH, "Haus Marschland", "Heide", "healthy", 14, _slow(14, 32, 0),
             silent_hours_ago=3),
    FleetSite("site15", NORTH, "Haus Wiesengrund", "Bad Segeberg", "healthy", 15,
             _slow(14, 32, 30)),
    FleetSite("site16", NORTH, "Haus Eichenhain", "Plön", "healthy", 16, _slow(16, 26, -20)),
    FleetSite("site17", NORTH, "Haus Nordstrand", "Fehmarn", device=False),
    FleetSite("site18", SOUTH, "Haus Schlossberg", "Heidelberg", "healthy", 18, _slow(15, 31, 15)),
    FleetSite("site19", SOUTH, "Haus Neckarblick", "Tübingen", "high_resistance", 19,
             _slow(16, 30, 25), {"resistive_cell": 11, "extra_resistance_mohm": 9.0}),
    FleetSite("site20", SOUTH, "Haus Am Kirschgarten", "Offenburg", "healthy", 20,
             _slow(13, 37, -25)),
    FleetSite("site21", SOUTH, "Haus Rebenhang", "Konstanz", "drift", 21, _slow(14, 33, -10),
             {"drift_cell": 3}),
    FleetSite("site22", SOUTH, "Haus Lerchenfeld", "Augsburg", "healthy", 22, _slow(12, 39, 40)),
    FleetSite("site23", SOUTH, "Haus Sonnenhalde", "Ravensburg", "healthy", 23, _slow(16, 27, 0)),
    FleetSite("site24", SOUTH, "Haus Illerblick", "Kempten", "healthy", 24, _slow(15, 29, -40),
             offline_hours_ago=5),
    FleetSite("site25", SOUTH, "Haus Mühlbach", "Reutlingen", "healthy", 25, _slow(11, 41, 55)),
)  # fmt: skip


def seed_fleet(dsn: str, password_file: Path, output: Path) -> None:
    """Creates companies, users, sites and devices once. A second run changes nothing."""
    marker = output / "sites.json"
    if marker.exists():
        print("fleet data already exists")
        return
    output.mkdir(parents=True, exist_ok=True)
    epoch, _ = model_clock(output)
    now_s = int((datetime.now(UTC) - epoch).total_seconds())
    lines = ["CellWatch logins (generated, simulated data)", ""]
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
            if not site.device:
                continue
            device, password = admin.register_device(conn, site_id, password_file)
            (output / f"{site.key}.password").write_text(password + "\n")
            sites.append(_entry(site, device, now_s))
    (output / "logins.txt").write_text("\n".join(lines) + "\n")
    marker.write_text(json.dumps(sites, indent=2))
    print("\n".join(lines))


def _entry(site: FleetSite, device: str, now_s: int) -> dict[str, Any]:
    changes = dict(site.changes)
    stopped = site.silent_hours_ago or site.offline_hours_ago
    if stopped is not None:
        changes["silent_after_s"] = now_s - round(stopped * HOUR)
    return {"key": site.key, "device": device, "scenario": site.scenario, "seed": site.seed,
            "profile": asdict(site.profile), "changes": changes,
            "agent": site.offline_hours_ago is None}  # fmt: skip


def build_model(entry: dict[str, Any], drift_start_s: int) -> PackModel:
    scenario = replace(SCENARIOS[entry["scenario"]], **entry["changes"])
    return PackModel(scenario, entry["seed"], drift_start_s, Profile(**entry["profile"]))


HISTORY_HOURS = 26
CAUGHT_UP_S = 10
HISTORY_WORKERS = 5


# The chart then shows the healthy pack, the falling cell and the moment of the alert.
DRIFT_AFTER_S = 5 * HOUR


def model_clock(output: Path) -> tuple[datetime, int]:
    """Model second 0 of the fleet (midnight UTC before the history starts) and the drift start.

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


def _entries(output: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = json.loads((output / "sites.json").read_text())
    return entries


def _model_of(key: str, output: Path) -> tuple[dict[str, Any], PackModel, datetime]:
    entry = next(s for s in _entries(output) if s["key"] == key)
    epoch, drift_start_s = model_clock(output)
    return entry, build_model(entry, drift_start_s), epoch


def write_history(key: str, output: Path) -> None:
    """One site's history, from 26 hours ago or from where the last call stopped, up to now."""
    entry, model, epoch = _model_of(key, output)
    mark = output / f"{key}.until"
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=HISTORY_HOURS)
    if mark.exists():
        start = datetime.fromisoformat(mark.read_text())
    while (seconds := int((datetime.now(UTC) - start).total_seconds())) > CAUGHT_UP_S:
        first = int((start - epoch).total_seconds())
        print(json.dumps(run_offline(model, entry["device"], start, seconds, first)), flush=True)
        start += timedelta(seconds=seconds)
        mark.write_text(start.isoformat())


def write_all_history(output: Path) -> None:
    """A few sites at a time. The second pass closes the minutes that the first one took, so
    every chart ends close to the moment at which the live simulators start."""
    keys = [entry["key"] for entry in _entries(output)]
    for _ in range(2):
        with ProcessPoolExecutor(HISTORY_WORKERS) as pool:
            list(pool.map(partial(write_history, output=output), keys))


def _stop_on_signal() -> threading.Event:
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    return stop


def _simulate(model: PackModel, channel: str, epoch: datetime, stop: threading.Event) -> None:
    """A live simulated BMS. It continues the history at the right model second."""
    start_second = int((datetime.now(UTC) - epoch).total_seconds())
    with open_bus(channel) as bus:
        run_live(bus, model, 1.0, stop, start_second)


def run_site(key: str, channel: str, output: Path) -> None:
    """The simulated BMS of one simulated site that has its own container and agent process."""
    _, model, epoch = _model_of(key, output)
    _simulate(model, channel, epoch, _stop_on_signal())


def run_fleet(output: Path) -> None:
    """Every slow simulated site in this one process: a simulated BMS and the real agent code per
    site, joined by an in-process CAN bus. A process pair per site costs about 80 MiB."""
    setup_logging()
    stop = _stop_on_signal()
    buffers = Path(os.environ.get("CW_FLEET_DIR", "/var/lib/cellwatch/fleet"))
    threads = []
    for entry in _entries(output):
        if entry["profile"]["period_s"] == 1 or not entry["agent"]:
            continue
        key = entry["key"]
        _, model, epoch = _model_of(key, output)
        channel = f"virtual:{key}"
        config = AgentConfig.model_validate({
            "can": {"channel": channel},
            "mqtt": {
                "host": os.environ["CELLWATCH_AGENT_MQTT_HOST"],
                "port": os.environ.get("CELLWATCH_AGENT_MQTT_PORT", 8883),
                "device_id": entry["device"],
                "password_file": output / f"{key}.password",
                "ca_file": os.environ["CELLWATCH_AGENT_MQTT_CA_FILE"],
            },
            "buffer": {"path": buffers / f"{key}.db"},
        })  # fmt: skip
        threads.append(threading.Thread(target=run_agent, args=(config, stop), name=key))
        threads.append(threading.Thread(target=_simulate, args=(model, channel, epoch, stop)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def main(argv: list[str]) -> None:
    output = Path(os.environ.get("CW_SITES_DIR", "/fleet"))
    match argv:
        case ["history"]:
            write_all_history(output)
        case ["live", key, channel]:
            run_site(key, channel, output)
        case ["fleet"]:
            run_fleet(output)
        case _:
            sys.exit("usage: python -m cellwatch.sim.fleet history | live SITE CHANNEL | fleet")


if __name__ == "__main__":
    main(sys.argv[1:])
