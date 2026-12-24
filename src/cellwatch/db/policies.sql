-- Tenant isolation. PostgreSQL enforces it, so a bug in the Python code cannot leak rows.
--
--   cw_api     the web application. No rights on telemetry tables.
--   cw_ingest  the ingest service. Works for all tenants.
--   cw_view    owns the telemetry views. No login, owns no tables, cannot bypass row security.
--   cw_auth    owns the login lookup function. No login.

ALTER TABLE tenants      ENABLE ROW LEVEL SECURITY; ALTER TABLE tenants      FORCE ROW LEVEL SECURITY;
ALTER TABLE users        ENABLE ROW LEVEL SECURITY; ALTER TABLE users        FORCE ROW LEVEL SECURITY;
ALTER TABLE sites        ENABLE ROW LEVEL SECURITY; ALTER TABLE sites        FORCE ROW LEVEL SECURITY;
ALTER TABLE devices      ENABLE ROW LEVEL SECURITY; ALTER TABLE devices      FORCE ROW LEVEL SECURITY;
ALTER TABLE thresholds   ENABLE ROW LEVEL SECURITY; ALTER TABLE thresholds   FORCE ROW LEVEL SECURITY;
ALTER TABLE alerts       ENABLE ROW LEVEL SECURITY; ALTER TABLE alerts       FORCE ROW LEVEL SECURITY;
ALTER TABLE alert_events ENABLE ROW LEVEL SECURITY; ALTER TABLE alert_events FORCE ROW LEVEL SECURITY;

-- An unset or empty setting becomes NULL, and "tenant_id = NULL" matches no row.
CREATE POLICY tenant ON tenants TO cw_api
  USING (id = nullif(current_setting('app.tenant_id', true), '')::int);
CREATE POLICY tenant ON users TO cw_api
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::int);
CREATE POLICY tenant ON sites TO cw_api
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::int);
CREATE POLICY tenant ON devices TO cw_api, cw_view
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::int);
CREATE POLICY tenant ON alerts TO cw_api
  USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::int);
-- These tables have no tenant column. The inner query is itself filtered by the parent's policy.
CREATE POLICY tenant ON thresholds TO cw_api
  USING (EXISTS (SELECT 1 FROM sites s WHERE s.id = site_id));
CREATE POLICY tenant ON alert_events TO cw_api
  USING (EXISTS (SELECT 1 FROM alerts a WHERE a.id = alert_id));

CREATE POLICY ingest ON tenants      FOR SELECT TO cw_ingest USING (true);
CREATE POLICY ingest ON sites        FOR SELECT TO cw_ingest USING (true);
CREATE POLICY ingest ON thresholds   FOR SELECT TO cw_ingest USING (true);
CREATE POLICY ingest ON devices      TO cw_ingest USING (true);
CREATE POLICY ingest ON alerts       TO cw_ingest USING (true);
CREATE POLICY ingest ON alert_events TO cw_ingest USING (true);
CREATE POLICY login  ON users        FOR SELECT TO cw_auth USING (true);

GRANT USAGE ON SCHEMA public TO cw_api, cw_ingest, cw_view, cw_auth;

GRANT SELECT ON tenants, users, sites, devices, thresholds, alerts, alert_events TO cw_api;
GRANT UPDATE (webhook_url) ON tenants TO cw_api;
GRANT INSERT (tenant_id, email, password_hash, role), UPDATE (active) ON users TO cw_api;
GRANT INSERT (tenant_id, name, city, commissioned_on) ON sites TO cw_api;
GRANT INSERT, UPDATE ON thresholds TO cw_api;
GRANT UPDATE (state) ON alerts TO cw_api;
GRANT INSERT ON alert_events TO cw_api;
GRANT USAGE ON SEQUENCE users_id_seq, sites_id_seq, alert_events_id_seq TO cw_api;

GRANT SELECT ON tenants, sites, thresholds TO cw_ingest;
GRANT SELECT, UPDATE (last_seen_at, health, counters) ON devices TO cw_ingest;
GRANT SELECT, INSERT, UPDATE (state, cleared_at, peak_mv) ON alerts TO cw_ingest;
GRANT SELECT, INSERT ON alert_events TO cw_ingest;
GRANT INSERT ON rejected_batches TO cw_ingest;
GRANT SELECT, INSERT, UPDATE ON alert_state TO cw_ingest;
GRANT SELECT, INSERT ON raw_frames TO cw_ingest;
GRANT SELECT, INSERT, DELETE ON cell_samples TO cw_ingest;
GRANT USAGE ON SEQUENCE alerts_id_seq, alert_events_id_seq, rejected_batches_id_seq TO cw_ingest;

GRANT SELECT ON devices, cell_samples, pack_minutes TO cw_view;

-- The columnstore does not support row security, so telemetry is reached only through views.
-- Each view runs with the rights of cw_view, and the policy on devices filters the join.
CREATE VIEW cell_samples_v WITH (security_barrier = true) AS
  SELECT t.* FROM cell_samples t JOIN devices d ON d.id = t.device_id;
ALTER VIEW cell_samples_v OWNER TO cw_view;
GRANT SELECT ON cell_samples_v TO cw_api;

CREATE VIEW pack_minutes_v WITH (security_barrier = true) AS
  SELECT t.* FROM pack_minutes t JOIN devices d ON d.id = t.device_id;
ALTER VIEW pack_minutes_v OWNER TO cw_view;
GRANT SELECT ON pack_minutes_v TO cw_api;

-- Login happens before a tenant is known. This function returns one row for one exact address.
CREATE FUNCTION auth_lookup(p_email text)
  RETURNS TABLE(id int, tenant_id int, password_hash text)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
  AS $$ SELECT u.id, u.tenant_id, u.password_hash FROM public.users u
        WHERE u.email = lower(p_email) AND u.active $$;
GRANT SELECT ON users TO cw_auth;
ALTER FUNCTION auth_lookup(text) OWNER TO cw_auth;
REVOKE ALL ON FUNCTION auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_lookup(text) TO cw_api;
