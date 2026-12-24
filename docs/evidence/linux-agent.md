# Evidence: agent as a systemd service on SocketCAN

Recorded by hand on 24 December 2026. **The battery is simulated** (`bms-sim --scenario healthy`).
The machine was a Debian VM (emulated with QEMU) with a real `vcan0`. It was installed with the steps
in the README and `deploy/systemd/cellwatch-agent.service`, and sent its data with TLS to the
Compose stack.

During the recording the agent was killed once (`systemctl kill -s KILL`), and the broker was
stopped and started. Then the simulator was stopped and the buffer was left to drain.

On the device:

```
agent:         running, version 1.0.0
last update:   0 s ago
CAN:           silent, 0.0 frames/s
server:        connected
buffer:        0 frames, 20 KiB
oldest unsent: -
dropped:       0 frames (buffer full)
rejected:      0 batches
clock synced:  yes

Restart=always
NRestarts=1
User=cellwatch
ProtectSystem=strict
NoNewPrivileges=yes
ActiveState=active

Debian GNU/Linux 13 (trixie), kernel 6.12.122+deb13-arm64
last sequence number on the device: 1942
```

In the server database (`raw_frames` of this device):

```
stored 1942, first 1, last 1942, streams 1
```

Every sequence number that the device assigned is in the database once. Frames that were on the bus
during the restart after the kill were never recorded, so they have no number.

`tests/integration/test_socketcan.py` also ran in this VM: 4 passed. It checks the message rates with
`candump`, the kernel filters, that the agent never transmits, `can_down` and recovery, and
`kill -9` while recording.
