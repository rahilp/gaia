-- Audit integrity (D-102..D-105): row hashes, run events, seals; 6-year retention; append-only evidence.
ALTER TABLE ${catalog}.${schema}.gaia_audit_log ADD COLUMNS (row_hash STRING);
ALTER TABLE ${catalog}.${schema}.gaia_llm_calls ADD COLUMNS (row_hash STRING);
ALTER TABLE ${catalog}.${schema}.gaia_settings ADD COLUMNS (row_hash STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_run_events (
  event_id STRING, event_at TIMESTAMP, run_id STRING, module STRING, job STRING,
  status STRING, actor STRING, detail_json STRING, row_hash STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_audit_seals (
  seal_id STRING, seq INT, sealed_at TIMESTAMP, sealed_by STRING,
  from_at TIMESTAMP, to_at TIMESTAMP, row_count BIGINT, counts_json STRING,
  chain_hash STRING, prev_seal_hash STRING, seal_hash STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_audit_log SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_llm_calls SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_settings SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_run_events SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_audit_seals SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_runs SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_drift_events SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_audit_log_no_update BEFORE UPDATE ON gaia_audit_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_audit_log is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_audit_log_no_delete BEFORE DELETE ON gaia_audit_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_audit_log is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_llm_calls_no_update BEFORE UPDATE ON gaia_llm_calls
-- BEGIN SELECT RAISE(ABORT, 'gaia_llm_calls is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_llm_calls_no_delete BEFORE DELETE ON gaia_llm_calls
-- BEGIN SELECT RAISE(ABORT, 'gaia_llm_calls is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_settings_no_update BEFORE UPDATE ON gaia_settings
-- BEGIN SELECT RAISE(ABORT, 'gaia_settings is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_settings_no_delete BEFORE DELETE ON gaia_settings
-- BEGIN SELECT RAISE(ABORT, 'gaia_settings is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_run_events_no_update BEFORE UPDATE ON gaia_run_events
-- BEGIN SELECT RAISE(ABORT, 'gaia_run_events is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_run_events_no_delete BEFORE DELETE ON gaia_run_events
-- BEGIN SELECT RAISE(ABORT, 'gaia_run_events is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_audit_seals_no_update BEFORE UPDATE ON gaia_audit_seals
-- BEGIN SELECT RAISE(ABORT, 'gaia_audit_seals is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_audit_seals_no_delete BEFORE DELETE ON gaia_audit_seals
-- BEGIN SELECT RAISE(ABORT, 'gaia_audit_seals is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_drift_events_no_delete BEFORE DELETE ON gaia_drift_events
-- BEGIN SELECT RAISE(ABORT, 'gaia_drift_events keeps history: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_drift_events_fixed
-- BEFORE UPDATE OF drift_id, entity_type, entity_id, platform_value, gaia_value, detected_at ON gaia_drift_events
-- BEGIN SELECT RAISE(ABORT, 'gaia_drift_events: only status and changed_by can change'); END;
-- end sqlite-only
