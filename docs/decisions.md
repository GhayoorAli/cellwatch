# Decisions

Points where the specification left something open, or where reality differed from it.

| # | Topic | Decision and reason |
|---|---|---|
| 1 | Phases | The working rules ask for a stop after every phase. The owner then asked for the whole project in one go, so all phases were built in order without stops. |
| 2 | Host without CAN | Docker Desktop's kernel is built without CAN (`CONFIG_CAN is not set`), so `vcan0` cannot exist there. The channel is configurable: `vcan0` or `can0` uses SocketCAN, `udp:GROUP` uses python-can's UDP multicast bus. The demo and drop test containers try `vcan0` first and say which bus they use. macOS blocks multicast between host processes, so there the multi-process recording test is skipped. |
| 3 | Rejected batches | An unreadable payload has no usable `last_seq`, so the normal ACK is impossible. The rejection ACK carries the SHA-256 of the payload, and the agent compares it with the batch in flight. |
| 4 | `dropped_before` | A running total per stream, not a difference per batch. A repeated batch would otherwise count the same gap twice. |
| 5 | "Complete" sample | Complete means that all four voltage frames arrived within 500 ms. A single cell that reports `0xFFFF` is left out of the delta, and the other 15 cells are still monitored. Otherwise one broken sense wire would switch off imbalance alerts for the whole pack. |
| 6 | Where a sample is assembled | From the stored raw frames around the new ones, not from memory. The result does not depend on batch borders, order or restarts, which is what the property test checks. |
| 7 | Alert timers | Saved in `alert_state` in the same transaction as the frames. This table is not in section 7. Without it, an ingest restart would reset a ten-minute timer. |
| 8 | Extra columns | `devices.counters` (frames, duplicates, unknown IDs, dropped), `cell_samples.clock_suspect` (section 11), `tenants.webhook_url` (F5). |
| 9 | "For 10 minutes" | The condition must hold in every sample. A hole of more than 60 s restarts the timer, because nothing is known about that time. |
| 10 | Named cell | The cell that was most often the farthest from the median during the window. A single noisy sample cannot decide it. |
| 11 | Clearing | Clearing resolves the alert automatically, with an audit entry without a user. A4 clears 5 °C below the limit, because 80 % of a temperature has no physical meaning. A3 is compared once per finished UTC day. |
| 12 | A4 source | Uses the four sensors of `BMS_Temperatures` (0.1 °C). `MaxTemp` is a whole number: 50.4 °C would arrive as 50 and look like "not above 50". |
| 13 | A6 after a server outage | Silence is counted from the later of "last data" and "ingest started listening". Otherwise every site would be reported silent after a server restart. |
| 14 | One device per site | A unique constraint. Alert timers belong to a device and alerts to a site, and two devices would mix them. |
| 15 | Broker reload | Mosquitto reads its password file only at start or on SIGHUP. A small entrypoint script watches the file, so registering a device does not disconnect other sites. |
| 16 | Settings routes | Section 8 has no routes for users, sites and webhook, but F5 asks for them. They are `POST /settings/...`, managers only, with isolation tests like all others. |
| 17 | Webhook | Best effort, sent once after the commit. The server connects to the address it checked, so a changing DNS answer cannot redirect it to an internal host. |
| 18 | Sessions | Signed cookie, no session table. The user is loaded on every request, so deactivation works at once. |
| 19 | Late data and the aggregate | The refresh policy covers 30 days, so data that arrives late still reaches `pack_minutes`. It appears there at the next refresh, which runs every minute. Until then, charts wider than about 33 hours do not show it. Shorter charts and alerts read the samples and are not affected. |
| 20 | Demo with 25 sites | The specification asks for 5 demo sites; the demo now has 25 in the same 2 companies, to show a realistic fleet. 25 full sites measured about 2 GB of memory and would add about 3.5 GB of data a day. So 5 sites stay exactly as specified (own container, simulator and agent as two processes, UDP multicast or vcan, 1 s period). The other 18 live sites run in one `fleet` process: the same agent code and MQTT upload per site, an in-process `virtual` CAN bus, and a simulated BMS that sends every 10 s. One site has history only, because its device is "switched off", and one has no device yet. The simulated households differ in charge current, start level and time of day; the reference day of the tests and the evidence is unchanged. The chart treats a pause as a gap only after 35 s instead of 10 s, so a 10 s BMS draws a line. |
