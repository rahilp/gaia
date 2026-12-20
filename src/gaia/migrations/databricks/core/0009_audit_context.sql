-- Audit context and lineage (D-110..D-116): channel, auth method, session/request/run/correlation ids, roles and
-- reason on every audit row; who started each run and with what; append-only role history.
ALTER TABLE ${catalog}.${schema}.gaia_audit_log ADD COLUMNS (
  channel STRING, auth_method STRING, session_id STRING, request_id STRING, run_id STRING,
  correlation_id STRING, roles_json STRING, reason STRING, outcome STRING);
ALTER TABLE ${catalog}.${schema}.gaia_run_events ADD COLUMNS (
  channel STRING, auth_method STRING, request_id STRING, correlation_id STRING,
  requested_by STRING, platform_run_id STRING);
ALTER TABLE ${catalog}.${schema}.gaia_runs ADD COLUMNS (
  requested_by STRING, channel STRING, correlation_id STRING, parameters_json STRING,
  platform_run_id STRING, config_hash STRING, settings_version STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_role_history (
  event_id STRING, recorded_at TIMESTAMP, change_kind STRING, principal STRING, principal_type STRING,
  role STRING, scope_pattern STRING, valid_from TIMESTAMP, valid_to TIMESTAMP,
  granted_by STRING, changed_by STRING, reason STRING, source STRING,
  channel STRING, request_id STRING, correlation_id STRING, row_hash STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_role_history SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_role_history_no_update BEFORE UPDATE ON gaia_role_history
-- BEGIN SELECT RAISE(ABORT, 'gaia_role_history is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_role_history_no_delete BEFORE DELETE ON gaia_role_history
-- BEGIN SELECT RAISE(ABORT, 'gaia_role_history is append-only: rows cannot be deleted'); END;
-- end sqlite-only
