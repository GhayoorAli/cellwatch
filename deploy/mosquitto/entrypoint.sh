#!/bin/sh
# Starts Mosquitto and reloads it when the password file changes, because registering a
# device must not need a broker restart (a restart would disconnect every site).
set -eu
mkdir -p /mosquitto/run
cp /certs/server.crt /certs/server.key /mosquitto/run/
touch /mosquitto/auth/passwd
chown -R mosquitto:mosquitto /mosquitto/run /mosquitto/auth /mosquitto/data
chmod 600 /mosquitto/run/server.key /mosquitto/auth/passwd

mosquitto -c /mosquitto/config/mosquitto.conf &
broker=$!
trap 'kill -TERM $broker; wait $broker; exit 0' TERM INT

checksum() { md5sum < /mosquitto/auth/passwd; }
known=$(checksum)
while kill -0 "$broker" 2>/dev/null; do
  sleep 1
  current=$(checksum)
  if [ "$current" != "$known" ]; then
    known=$current
    chown mosquitto:mosquitto /mosquitto/auth/passwd
    kill -HUP "$broker"
  fi
done
wait "$broker"
