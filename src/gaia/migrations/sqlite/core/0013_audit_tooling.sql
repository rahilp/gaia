-- GENERATED from databricks/core/0013_audit_tooling.sql by tools/gen_sqlite_migrations.py
-- Slice 5 (D-144..D-152): auditor tooling, app logs, the daily archive and masking-off windows. Additive only.
ALTER TABLE gaia_access_log ADD COLUMN detail_json TEXT;
ALTER TABLE gaia_access_log ADD COLUMN masking_off_id TEXT;

-- Structured app logs (D-148): gaia.* log records shipped in batches.
CREATE TABLE IF NOT EXISTS gaia_app_logs (
  log_id TEXT, logged_at TEXT, level TEXT, logger TEXT, message TEXT, exc_text TEXT,
  process TEXT, channel TEXT, actor TEXT, session_id TEXT, request_id TEXT, run_id TEXT,
  correlation_id TEXT, platform_run_id TEXT, row_hash TEXT);

-- Daily archive (D-151): one row per table per batch written to the archive volume.
CREATE TABLE IF NOT EXISTS gaia_archive_log (
  archive_id TEXT, archived_at TEXT, batch_id TEXT, table_name TEXT,
  from_at TEXT, to_at TEXT, row_count INTEGER, file_path TEXT, file_sha256 TEXT,
  size_bytes INTEGER, manifest_path TEXT, manifest_sha256 TEXT, seal_id TEXT, seal_hash TEXT,
  status TEXT, error TEXT, actor TEXT, run_id TEXT, correlation_id TEXT, row_hash TEXT);

-- Masking-off windows (D-150): an 'off' row and the 'on' row that ends it.
CREATE TABLE IF NOT EXISTS gaia_masking_windows (
  window_id TEXT, recorded_at TEXT, masking_off_id TEXT, state TEXT, reason TEXT,
  starts_at TEXT, expires_at TEXT, ended_reason TEXT, actor TEXT, channel TEXT,
  auth_method TEXT, session_id TEXT, request_id TEXT, correlation_id TEXT, row_hash TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_app_logs_no_update BEFORE UPDATE ON gaia_app_logs
BEGIN SELECT RAISE(ABORT, 'gaia_app_logs is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_app_logs_no_delete BEFORE DELETE ON gaia_app_logs
BEGIN SELECT RAISE(ABORT, 'gaia_app_logs is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_archive_log_no_update BEFORE UPDATE ON gaia_archive_log
BEGIN SELECT RAISE(ABORT, 'gaia_archive_log is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_archive_log_no_delete BEFORE DELETE ON gaia_archive_log
BEGIN SELECT RAISE(ABORT, 'gaia_archive_log is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_masking_windows_no_update BEFORE UPDATE ON gaia_masking_windows
BEGIN SELECT RAISE(ABORT, 'gaia_masking_windows is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_masking_windows_no_delete BEFORE DELETE ON gaia_masking_windows
BEGIN SELECT RAISE(ABORT, 'gaia_masking_windows is append-only: rows cannot be deleted'); END;
