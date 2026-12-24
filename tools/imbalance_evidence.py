"""Writes docs/evidence/imbalance.md: every scenario for 24 SIMULATED hours, on a real database.

The frames go through the offline path into the same storage and alert code as live data.
"""

import os
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from cellwatch.db import admin  # noqa: E402
from cellwatch.sim.bms import PackModel  # noqa: E402
from cellwatch.sim.offline import run_offline  # noqa: E402
from cellwatch.sim.scenarios import SCENARIOS  # noqa: E402
from conftest import ROLE_PASSWORDS, Database, Factory, wait_until  # noqa: E402

START = datetime(2026, 12, 1, tzinfo=UTC)
HOURS = 24
EXPECTED = {
    "healthy": [],
    "drift": [("A1", 7)],
    # Charging at noon and discharging in the evening: two load periods, cleared in between.
    "high_resistance": [("A2", 5), ("A2", 5)],
    "overtemp": [("A4", None)],
    "sensor_missing": [],
    "bus_silent": [],
}


def simulate(scenario: str, device: str, dsn: str) -> int:
    os.environ["CW_INGEST_DATABASE_URL"] = dsn
    model = PackModel(SCENARIOS[scenario], seed=1)
    return int(run_offline(model, device, START, HOURS * 3600)["frames"])


def main() -> None:
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer("timescale/timescaledb:2.32.1-pg17")
        .with_env("POSTGRES_PASSWORD", "test-admin")
        .with_env("POSTGRES_DB", "cellwatch")
        .with_env("TS_TUNE_MEMORY", "1GB")
        .with_exposed_ports(5432)
    )
    rows, failed = [], False
    with container, tempfile.TemporaryDirectory() as folder:
        db = Database(container.get_container_host_ip(), int(container.get_exposed_port(5432)))
        wait_until(lambda: ready(db), 60, "database did not start")
        admin.migrate(db.dsn(), ROLE_PASSWORDS)
        with db.connect() as conn, ProcessPoolExecutor(max_workers=4) as pool:
            factory = Factory(conn, Path(folder) / "passwd")
            companies = {name: factory.company() for name in SCENARIOS}
            jobs = {
                name: pool.submit(simulate, name, c.device_name, db.dsn("cw_ingest"))
                for name, c in companies.items()
            }
            for name, company in companies.items():
                frames = jobs[name].result()
                alerts = conn.execute(
                    "SELECT rule, cell, severity, opened_at, state, peak_mv FROM alerts "
                    "WHERE site_id = %s ORDER BY id", (company.site_id,),
                ).fetchall()  # fmt: skip
                correct = [(a[0], a[1]) for a in alerts] == EXPECTED[name]
                failed |= not correct
                found = "<br>".join(
                    f"{rule}, cell {cell or '-'}, {severity}, opened {opened:%H:%M:%S}, {state}, "
                    f"peak {f'{peak} mV' if peak else '-'}"
                    for rule, cell, severity, opened, state, peak in alerts
                )
                rows.append(f"| {name} | {SCENARIOS[name].description} | {frames:,} | "
                            f"{found or 'none'} | {'yes' if correct else '**NO**'} |")  # fmt: skip
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                            check=False).stdout.strip()  # fmt: skip
    text = f"""# Evidence: imbalance alerts

**All data here is simulated.** Written by `make evidence`, do not edit by hand.

Each scenario ran for {HOURS} simulated hours (seed 1, model start 00:00 UTC) through the real
storage and alert code on TimescaleDB, with the default limits.

| Scenario | Simulated fault | Frames | Alerts | As expected |
|---|---|---|---|---|
{chr(10).join(rows)}

`bus_silent` raises A6 only on a running server, because A6 uses server time. That rule is tested
in `tests/integration/test_store.py`. The live path from CAN to the web page is tested in
`tests/e2e/test_drift.py`.

Git commit: `{commit}`, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC
"""
    (ROOT / "docs/evidence/imbalance.md").write_text(text)
    print(text)
    sys.exit(1 if failed else 0)


def ready(db: Database) -> bool:
    from conftest import _accepts

    return _accepts(db)


if __name__ == "__main__":
    main()
