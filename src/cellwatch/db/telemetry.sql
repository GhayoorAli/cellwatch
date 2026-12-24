-- Hypertables and their lifecycle.

CREATE TABLE raw_frames(
  device_id int         NOT NULL,
  stream_id uuid        NOT NULL,
  seq       bigint      NOT NULL,
  ts        timestamptz NOT NULL,
  can_id    int         NOT NULL,
  data      bytea       NOT NULL,
  -- A unique index on a hypertable must contain the time column.
  UNIQUE (device_id, stream_id, seq, ts)
);
SELECT create_hypertable('raw_frames', by_range('ts', INTERVAL '1 day'), create_default_indexes => false);
CREATE INDEX ix_raw_frames_device_ts ON raw_frames(device_id, ts);
SELECT add_retention_policy('raw_frames', INTERVAL '7 days');

CREATE TABLE cell_samples(
  device_id     int         NOT NULL,
  ts            timestamptz NOT NULL,
  cell_mv       int[]       NOT NULL,  -- 16 entries, NULL means not available
  delta_mv      int,
  min_cell      smallint,
  max_cell      smallint,
  current_a     real,
  soc           smallint,
  complete      boolean     NOT NULL,  -- all four voltage frames arrived within 500 ms
  clock_suspect boolean     NOT NULL DEFAULT false,  -- more than 5 min ahead of the server
  UNIQUE (device_id, ts)
);
SELECT create_hypertable('cell_samples', by_range('ts', INTERVAL '7 days'), create_default_indexes => false);
ALTER TABLE cell_samples SET (
  timescaledb.enable_columnstore = true,
  timescaledb.segmentby = 'device_id',
  timescaledb.orderby = 'ts DESC'
);
CALL add_columnstore_policy('cell_samples', after => INTERVAL '7 days', if_not_exists => true);
SELECT add_retention_policy('cell_samples', INTERVAL '1 year');

CREATE MATERIALIZED VIEW pack_minutes
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT device_id,
       time_bucket(INTERVAL '1 minute', ts) AS minute,
       min(delta_mv)  FILTER (WHERE complete) AS delta_min,
       max(delta_mv)  FILTER (WHERE complete) AS delta_max,
       avg(delta_mv)  FILTER (WHERE complete) AS delta_avg,
       min(current_a) AS current_min, max(current_a) AS current_max, avg(current_a) AS current_avg,
       min(soc)       AS soc_min,     max(soc)       AS soc_max,     avg(soc)       AS soc_avg
FROM cell_samples
WHERE NOT clock_suspect
GROUP BY device_id, minute
WITH NO DATA;
-- The window covers 30 days, so data that arrives late after a long outage is still aggregated.
SELECT add_continuous_aggregate_policy('pack_minutes',
  start_offset => INTERVAL '30 days', end_offset => INTERVAL '2 minutes',
  schedule_interval => INTERVAL '1 minute');
