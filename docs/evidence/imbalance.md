# Evidence: imbalance alerts

**All data here is simulated.** Written by `make evidence`, do not edit by hand.

Each scenario ran for 24 simulated hours (seed 1, model start 00:00 UTC) through the real
storage and alert code on TimescaleDB, with the default limits.

| Scenario | Simulated fault | Frames | Alerts | As expected |
|---|---|---|---|---|
| healthy | No fault | 544,320 | none | yes |
| drift | Cell 7 slowly falls | 544,320 | A1, cell 7, warning, opened 03:30:47, open, peak 96 mV | yes |
| high_resistance | Cell 5 sags only under load | 544,320 | A2, cell 5, critical, opened 10:02:00, resolved, peak 166 mV<br>A2, cell 5, critical, opened 18:02:00, resolved, peak 186 mV | yes |
| overtemp | Sensor 2 heats up | 544,320 | A4, cell -, critical, opened 00:09:10, open, peak - | yes |
| sensor_missing | Cell 12 reports 'not available' | 544,320 | none | yes |
| bus_silent | The BMS stops sending after 60 s | 378 | none | yes |

`bus_silent` raises A6 only on a running server, because A6 uses server time. That rule is tested
in `tests/integration/test_store.py`. The live path from CAN to the web page is tested in
`tests/e2e/test_drift.py`.

Git commit: `5c9ca1aaeed8faec0b7faf27019e4c1eee4090f8`, 2026-12-24 22:09 UTC
