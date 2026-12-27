-- Temperature sensors report every 5 s and cells every second, so they get their own table.
-- One row per BMS_Temperatures frame: nothing has to be matched to a cell sample.

CREATE TABLE temp_samples(
  device_id     int         NOT NULL,
  ts            timestamptz NOT NULL,
  celsius       real[]      NOT NULL,  -- one entry per sensor
  max_c         real        NOT NULL,
  hottest       smallint    NOT NULL,  -- number of the sensor that measured max_c, from 1
  clock_suspect boolean     NOT NULL DEFAULT false,  -- more than 5 min ahead of the server
  UNIQUE (device_id, ts)
);
SELECT create_hypertable('temp_samples', by_range('ts', INTERVAL '7 days'), create_default_indexes => false);
ALTER TABLE temp_samples SET (
  timescaledb.enable_columnstore = true,
  timescaledb.segmentby = 'device_id',
  timescaledb.orderby = 'ts DESC'
);
CALL add_columnstore_policy('temp_samples', after => INTERVAL '7 days', if_not_exists => true);
SELECT add_retention_policy('temp_samples', INTERVAL '1 year');

GRANT SELECT, INSERT ON temp_samples TO cw_ingest;
GRANT SELECT ON temp_samples TO cw_view;

-- Like the other telemetry: cw_api reads only through a view that the policy on devices filters.
CREATE VIEW temp_samples_v WITH (security_barrier = true) AS
  SELECT t.* FROM temp_samples t JOIN devices d ON d.id = t.device_id;
ALTER VIEW temp_samples_v OWNER TO cw_view;
GRANT SELECT ON temp_samples_v TO cw_api;
