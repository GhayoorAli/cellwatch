# CellWatch Edge Agent

Monitoring service for home battery installers that flags cell imbalance from BMS data on CAN.

> **This is a monitoring tool, not a safety system. Do not rely on it for battery safety.**
> The BMS protocol, the battery model, the companies, the sites and all data are simulated. The alert
> limits are project defaults, not limits of a battery manufacturer.

A small Linux agent at the home records raw CAN frames in SQLite and uploads them over MQTT. The
server stores each frame exactly once, decodes it, watches the 16 cell voltages and alerts the
installer. It keeps working when the home internet connection does not.

## Try it

Needs Docker with Compose, [uv](https://docs.astral.sh/uv/), `make` and `openssl`.

```sh
make run
```

This builds the image, creates two installer companies with 25 sites, writes 26 hours of simulated
history and starts the simulated homes. It takes about three minutes and prints the logins. Open
<http://localhost:8480>. `make down` stops it and `make clean` also deletes its data.

The simulated fleet shows the states an installer meets: healthy packs, three drifting cells, two
loose connections, a hot pack, a missing sensor, a BMS that fell silent, a device that went offline and a site that
still waits for its device. Five sites send every second and each runs in its own container. The other 18 live sites send
every 10 s and share one process with an in-process CAN bus, so the fleet needs about 1 GB of memory
and its database grows by about 1 GB a day while it runs ([decision 20](docs/decisions.md)).

| Command | What it does |
|---|---|
| `make check` | ruff, mypy and all tests, in parallel. Needs Docker, starts its own databases. |
| `make drop-test DROPS=5` | Cuts the network and compares every frame. The default is 50 cuts, about 25 minutes. |
| `make evidence` | Runs every fault scenario for 24 simulated hours. |
| `make vcan` | Creates `vcan0` on Linux. |

## How it works

```
HOME SITE (Linux)                                SERVER (Docker Compose)
 BMS or bms-sim                                   Mosquitto (TLS, one login and ACL per device)
   | CAN 500 kbit/s                                 |
 cellwatch-agent                  MQTT QoS 1        v
   reader -> SQLite outbox   ------------------>  ingest: dedupe, decode, store, evaluate alerts
          -> uploader        <------------------    |
   delete only after app ACK  ACK after commit    TimescaleDB <- API and web (role cw_api)
```

- **No loss, no duplicates.** The agent deletes frames only after an ACK that ingest sends after its
  database commit. A repeated batch inserts nothing, because of a unique key and `ON CONFLICT DO NOTHING`.
- **Raw frames.** Decoding happens on the server, so a corrected DBC file needs no update on site.
- **Alerts use frame time.** Data that arrives hours late gives the same alerts as live data.
- **Tenant isolation is in PostgreSQL.** The API role has no rights on telemetry tables and reads
  them through views that are filtered by row-level security.
- **Temperature is stored and drawn.** Every temperature frame becomes a row, so the site and alert
  pages show the hottest sensor as a value and as a chart with its limit ([decision 23](docs/decisions.md)).
- **The site page names the cell.** Above the cell bars it says which cell is away from the others
  and gives a likely cause, by comparing that cell with the last sample at rest. This is a hint, not
  an alert ([decision 21](docs/decisions.md)).

The reasons are in [docs/decisions.md](docs/decisions.md), and a plain-language explanation is in
[docs/learning-notes.md](docs/learning-notes.md).

## Evidence

| Claim | Proof |
|---|---|
| Flags cell imbalance from BMS data on CAN | [docs/evidence/imbalance.md](docs/evidence/imbalance.md) |
| Linux agents stream BMS frames | [tests/e2e](tests/e2e), [test_socketcan.py](tests/integration/test_socketcan.py), [docs/evidence/linux-agent.md](docs/evidence/linux-agent.md) |
| Each installer sees only its own sites | [tests/isolation](tests/isolation), in the database and at every endpoint |
| No loss across 50 simulated network drops | [docs/evidence/drop-test.json](docs/evidence/drop-test.json) |

`missing` in `drop-test.json` counts frames that were in the agent's buffer and did not arrive.
`frames_lost_before_reaching_sqlite` is separate: these were sent on the bus while the agent
process was killed, so no buffer could hold them.

## What can still be lost

- A power cut can lose the last 200 ms, because frames are committed in groups.
- Nothing is recorded while the agent is not running. systemd restarts it after two seconds.
- When the 500 MB buffer is full, the oldest frames are deleted. They are counted and the site page
  shows the gap. At the fleet's rate the buffer lasts for weeks.
- A batch that the server cannot parse is kept in `rejected_batches` and does not become samples.

## Other limits

- **The BMS is simulated.** Real BMS protocols differ, and many do not publish cell voltages. A next
  step would be an adapter for one real protocol.
- **SocketCAN needs Linux with the `vcan` module.** Docker Desktop has no CAN support, so there the
  simulated sites and the drop test use python-can's UDP multicast bus. `drop-test.json` names the bus it used.
- **CI** loads `vcan` on the runner. If that fails, the SocketCAN tests are shown as skipped and
  must be run locally: `make vcan`, then `uv run pytest -m socketcan`.
- Certificates from `deploy/gen-dev-certs.sh` are for development only.

## Install the agent on a Linux box

An operator creates the company, the site and the device login on the server. The password is shown once.

```sh
docker compose run --rm admin create-company --name "Example Solar" --manager-email chef@example.com
docker compose run --rm admin create-site --company 1 --name "Haus 1" --city Kiel
docker compose run --rm admin register-device --site 1
```

On the box, with this repository in `/opt/cellwatch`:

```sh
sudo useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin cellwatch
cd /opt/cellwatch
# A Python inside /opt, because the service user cannot read the home directory of root
sudo env UV_PYTHON_INSTALL_DIR=/opt/cellwatch/python UV_PYTHON_PREFERENCE=only-managed uv sync --frozen --no-dev
sudo install -D -m 644 deploy/agent.example.toml /etc/cellwatch/agent.toml   # then edit it
sudo install -m 640 -g cellwatch mqtt.password /etc/cellwatch/mqtt.password
sudo install -m 644 ca.crt /etc/cellwatch/ca.crt
sudo install -m 644 deploy/systemd/cellwatch-agent.service /etc/systemd/system/
sudo systemctl enable --now cellwatch-agent
sudo -u cellwatch /opt/cellwatch/.venv/bin/cellwatch-agent status
```

## Three-minute walkthrough

1. Open "Haus Birkenweg". Cell 7 falls, and the chart shows when it crossed the limit.
2. Cut the connection to the server: `docker compose stop mosquitto`
3. Watch the buffer grow: `docker compose exec site1 cellwatch-agent status`
4. Reconnect: `docker compose start mosquitto`. The buffer empties within a minute, depending on the
   backoff, and the chart has no gap.
5. Log in as the second company. The site is not in the list, and its address gives "Not found".
