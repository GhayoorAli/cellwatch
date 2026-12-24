#!/bin/sh
# One simulated home: a BMS simulator and the real agent on the same bus.
set -eu
CHANNEL=$(sh /app/deploy/edge-bus.sh)
# OFFSET is the model time now, in hours, so that live data continues the simulated history.
eval "$(python - <<EOF
import json
from datetime import UTC, datetime
site = next(s for s in json.load(open("/demo/sites.json")) if s["key"] == "$SITE")
epoch, drift_start_s = json.load(open("/demo/clock.json"))
hours = (datetime.now(UTC) - datetime.fromisoformat(epoch)).total_seconds() / 3600
print(f"DEVICE={site['device']} SCENARIO={site['scenario']} SEED={site['seed']} OFFSET={hours:.5f} DRIFT_START={drift_start_s / 3600:.5f}")
EOF
)"
# A file, as on a real device, so that "cellwatch-agent status" works in this container too.
mkdir -p /etc/cellwatch
cat > /etc/cellwatch/agent.toml <<EOF
[can]
channel = "$CHANNEL"
[mqtt]
host = "mosquitto"
device_id = "$DEVICE"
password_file = "/demo/$SITE.password"
ca_file = "/certs/ca.crt"
[buffer]
path = "/tmp/outbox.db"
EOF
bms-sim --interface "$CHANNEL" --scenario "$SCENARIO" --seed "$SEED" \
  --start-offset "$OFFSET" --drift-start "$DRIFT_START" &
exec cellwatch-agent run
