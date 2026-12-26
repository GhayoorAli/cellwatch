#!/bin/sh
# One simulated home: a BMS simulator and the real agent on the same bus.
set -eu
CHANNEL=$(sh /app/deploy/edge-bus.sh)
DEVICE=$(python -c 'import json, sys; print(next(s["device"] for s in json.load(open("/demo/sites.json")) if s["key"] == sys.argv[1]))' "$SITE")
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
# The demo's own entry point: it knows the household and fault of this site.
python -m cellwatch.sim.demo live "$SITE" "$CHANNEL" &
exec cellwatch-agent run
