-- GENERATED from databricks/core/0010_audit_context.sql by tools/gen_sqlite_migrations.py
-- Audit context and lineage (D-110..D-116): channel, auth method, session/request/run/correlation ids, roles and
-- reason on every audit row; who started each run and with what; append-only role history.
ALTER TABLE gaia_audit_log ADD COLUMN channel TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN auth_method TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN session_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN request_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN run_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN correlation_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN roles_json TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN reason TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN outcome TEXT;
ALTER TABLE gaia_run_events ADD COLUMN channel TEXT;
ALTER TABLE gaia_run_events ADD COLUMN auth_method TEXT;
ALTER TABLE gaia_run_events ADD COLUMN request_id TEXT;
ALTER TABLE gaia_run_events ADD COLUMN correlation_id TEXT;
ALTER TABLE gaia_run_events ADD COLUMN requested_by TEXT;
ALTER TABLE gaia_run_events ADD COLUMN platform_run_id TEXT;
ALTER TABLE gaia_runs ADD COLUMN requested_by TEXT;
ALTER TABLE gaia_runs ADD COLUMN channel TEXT;
ALTER TABLE gaia_runs ADD COLUMN correlation_id TEXT;
ALTER TABLE gaia_runs ADD COLUMN parameters_json TEXT;
ALTER TABLE gaia_runs ADD COLUMN platform_run_id TEXT;
ALTER TABLE gaia_runs ADD COLUMN config_hash TEXT;
ALTER TABLE gaia_runs ADD COLUMN settings_version TEXT;

CREATE TABLE IF NOT EXISTS gaia_role_history (
  event_id TEXT, recorded_at TEXT, change_kind TEXT, principal TEXT, principal_type TEXT,
  role TEXT, scope_pattern TEXT, valid_from TEXT, valid_to TEXT,
  granted_by TEXT, changed_by TEXT, reason TEXT, source TEXT,
  channel TEXT, request_id TEXT, correlation_id TEXT, row_hash TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_role_history_no_update BEFORE UPDATE ON gaia_role_history
BEGIN SELECT RAISE(ABORT, 'gaia_role_history is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_role_history_no_delete BEFORE DELETE ON gaia_role_history
BEGIN SELECT RAISE(ABORT, 'gaia_role_history is append-only: rows cannot be deleted'); END;
