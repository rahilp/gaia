-- GENERATED from databricks/core/0009_audit_integrity.sql by tools/gen_sqlite_migrations.py
-- Audit integrity (D-102..D-105): row hashes, run events, seals; 6-year retention; append-only evidence.
ALTER TABLE gaia_audit_log ADD COLUMN row_hash TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN row_hash TEXT;
ALTER TABLE gaia_settings ADD COLUMN row_hash TEXT;

CREATE TABLE IF NOT EXISTS gaia_run_events (
  event_id TEXT, event_at TEXT, run_id TEXT, module TEXT, job TEXT,
  status TEXT, actor TEXT, detail_json TEXT, row_hash TEXT);

CREATE TABLE IF NOT EXISTS gaia_audit_seals (
  seal_id TEXT, seq INTEGER, sealed_at TEXT, sealed_by TEXT,
  from_at TEXT, to_at TEXT, row_count INTEGER, counts_json TEXT,
  chain_hash TEXT, prev_seal_hash TEXT, seal_hash TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_audit_log_no_update BEFORE UPDATE ON gaia_audit_log
BEGIN SELECT RAISE(ABORT, 'gaia_audit_log is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_audit_log_no_delete BEFORE DELETE ON gaia_audit_log
BEGIN SELECT RAISE(ABORT, 'gaia_audit_log is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_llm_calls_no_update BEFORE UPDATE ON gaia_llm_calls
BEGIN SELECT RAISE(ABORT, 'gaia_llm_calls is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_llm_calls_no_delete BEFORE DELETE ON gaia_llm_calls
BEGIN SELECT RAISE(ABORT, 'gaia_llm_calls is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_settings_no_update BEFORE UPDATE ON gaia_settings
BEGIN SELECT RAISE(ABORT, 'gaia_settings is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_settings_no_delete BEFORE DELETE ON gaia_settings
BEGIN SELECT RAISE(ABORT, 'gaia_settings is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_run_events_no_update BEFORE UPDATE ON gaia_run_events
BEGIN SELECT RAISE(ABORT, 'gaia_run_events is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_run_events_no_delete BEFORE DELETE ON gaia_run_events
BEGIN SELECT RAISE(ABORT, 'gaia_run_events is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_audit_seals_no_update BEFORE UPDATE ON gaia_audit_seals
BEGIN SELECT RAISE(ABORT, 'gaia_audit_seals is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_audit_seals_no_delete BEFORE DELETE ON gaia_audit_seals
BEGIN SELECT RAISE(ABORT, 'gaia_audit_seals is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_drift_events_no_delete BEFORE DELETE ON gaia_drift_events
BEGIN SELECT RAISE(ABORT, 'gaia_drift_events keeps history: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_drift_events_fixed
BEFORE UPDATE OF drift_id, entity_type, entity_id, platform_value, gaia_value, detected_at ON gaia_drift_events
BEGIN SELECT RAISE(ABORT, 'gaia_drift_events: only status and changed_by can change'); END;
