#!/bin/sh
# One simulated home: a BMS simulator and the real agent on the same bus.
set -eu
CELLWATCH_AGENT_CAN_CHANNEL=$(sh /app/deploy/edge-bus.sh)
CELLWATCH_AGENT_MQTT_DEVICE_ID=$(python -c "import json;print(next(s['device'] for s in json.load(open('/demo/sites.json')) if s['key']=='$SITE'))")
export CELLWATCH_AGENT_CAN_CHANNEL CELLWATCH_AGENT_MQTT_DEVICE_ID
export CELLWATCH_AGENT_MQTT_PASSWORD_FILE="/demo/$SITE.password"
eval "$(python -c "import json;s=next(s for s in json.load(open('/demo/sites.json')) if s['key']=='$SITE');print(f\"SCENARIO={s['scenario']} SEED={s['seed']}\")")"
# The live model continues where the simulated history ends.
offset=$(cat "/demo/$SITE.offset" 2>/dev/null || echo 0)
bms-sim --interface "$CELLWATCH_AGENT_CAN_CHANNEL" --scenario "$SCENARIO" --seed "$SEED" --start-offset "$offset" &
exec cellwatch-agent run
