# Learning notes

The hardest part of each phase, in plain language.

## Phase 0: where can CAN run?
SocketCAN is part of the Linux kernel, not a library. A container shares the kernel of its host, so
a container cannot bring its own `vcan` module. Docker Desktop runs a small Linux VM whose kernel
was built without CAN. That is why one string selects the bus and the rest of the code does not care.

## Phase 1: one seed, the same voltages
Random numbers come from a generator created for each model second (`seed:second`), not from one
long sequence. Second 5000 is therefore the same whether you start there or at 0. This lets the
simulator start in the middle of a day.

## Phase 2: what a power cut can take
SQLite in WAL mode with `synchronous=FULL` flushes the log to disk at every commit. A committed
frame is safe. Frames are committed in groups every 200 ms, so at most the last 200 ms are lost.
`AUTOINCREMENT` keeps the last number in a table inside the same transaction. That is why numbers
continue without a gap after `kill -9`, even if the buffer was empty.

## Phase 3: why QoS 1 is not enough
The QoS 1 acknowledgement comes from the broker. It means "the broker has it", not "the database
has it". If ingest crashes in between, the data is gone and the device has already deleted it. So
ingest sends its own ACK after the commit, and only that ACK deletes frames.

An ACK can get lost after the commit. The device then sends the batch again. The unique key
`(device, stream, seq, ts)` with `ON CONFLICT DO NOTHING` turns the repeat into nothing. At least
once sending plus an idempotent insert gives an exactly once result. The time is in the key only
because TimescaleDB requires the partition column in every unique index, so the device must never
change a stored timestamp.

## Phase 4: alerts that survive outages and crashes
The alert engine never asks what time it is. It uses only the time in the frames, so ten hours of
buffered data give the same alerts as live data. Its timers are saved in the same transaction as the
frames. After a crash both are rolled back together, and the repeated batch is evaluated once.

A bug worth remembering: the engine keeps a mark "evaluated up to here". The first version moved it
to "now + 5 min" when a device with a fast clock sent data. After the clock was fixed, five minutes
of good data counted as already evaluated. A test for a wrong clock found it.

A fixed voltage limit is a poor test for LFP because the voltage curve is flat in the middle and
steep at the ends, and because current adds a voltage drop in each cell. Hence the rest condition
and the charge window.

## Phase 5: how the database keeps installers apart
The compressed telemetry tables cannot have row-level security. The API role has no rights on them
at all. It reads a view that belongs to another role, `cw_view`. The view joins `devices`, and
`devices` does have a policy. So the join only finds the devices of the current tenant. Without a
tenant the comparison is with NULL and nothing matches. `security_barrier` stops PostgreSQL from
running a user's function on rows before the join has filtered them.

## Phase 6: 404 instead of 403
"Forbidden" would confirm that the site exists. The query simply finds nothing for another
tenant, so a foreign site and a missing site give the same answer.

## Phase 7: proving "no loss"
Counting rows is not proof. The drop test keeps two independent records: the simulator's log, and a
trigger that copies every row the agent commits. It then compares number, time, ID and bytes with
the server. Frames that never reached SQLite, for example while the agent was killed, are counted
separately. Those are real losses, but not network losses.

## After release: a simulated fleet of 25 sites
Five sites were cheap; 25 were not. Measured, each site container needs about 80 MiB, because the
simulator and the agent are two Python processes, and 25 sites at one message set per second add
about 3.5 GB of raw frames a day. The answer keeps the honest part and shrinks the rest: five sites
run exactly as specified, and the other 18 live sites share one process, where each still runs
the real agent code and uploads over MQTT, but reads an in-process CAN bus from a simulated BMS
that sends every 10 s. The households also differ in charge current, start level and time of day,
through a `Profile` whose defaults are the old fixed day, so no test or evidence number moved.

## After release: saying which cell is the problem
The bars show a highest and a lowest cell, but in a healthy pack those labels jump around with
1 mV of noise, and "highest" sounds like "best". The summary instead measures every cell against
the median of the pack: 15 cells agree, so the one far from the median is the odd one out. A single
sample cannot say why. A loose connection and a weak cell both look low while discharging. The
difference shows at rest: without current, resistance causes no voltage drop, so a cell that is
level at rest and off under load has a resistance problem, and a cell that is off at rest too
holds a different charge. The page therefore reads one more sample, the newest one without current,
and only when a cell is out under load. The cause is worded as a hint, because it is one comparison
and not a measurement of resistance.

## After release: where is the temperature?
The over-temperature alert worked, but the page showed cell voltages, current and charge, and
the temperature only in a table at the bottom. The cause was in the data model: temperatures were
decoded for the alert and then thrown away, so nothing could be drawn. The first idea was a column
in `cell_samples`. That fails on timing: the BMS sends temperatures every 5 s and cells every
second, so a sample would need a frame up to 5 s away, while ingest rebuilds samples from frames
only 2 s around the new ones. The stored result would then depend on where a batch was cut, which
is exactly what the property test forbids. A table with one row per temperature frame has no such
coupling: each frame becomes one row, a repeated frame is ignored by its key, and old data is
filled in from the raw frames by the migration. The chart then joins both kinds of data by time
bucket, and holds a temperature reading until the next one arrives.
