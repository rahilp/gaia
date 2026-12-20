-- Slice 5 (D-144..D-152): auditor tooling, app logs, the daily archive and masking-off windows. Additive only.
ALTER TABLE ${catalog}.${schema}.gaia_access_log ADD COLUMNS (detail_json STRING, masking_off_id STRING);

-- Structured app logs (D-148): gaia.* log records shipped in batches.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_app_logs (
  log_id STRING, logged_at TIMESTAMP, level STRING, logger STRING, message STRING, exc_text STRING,
  process STRING, channel STRING, actor STRING, session_id STRING, request_id STRING, run_id STRING,
  correlation_id STRING, platform_run_id STRING, row_hash STRING);

-- Daily archive (D-151): one row per table per batch written to the archive volume.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_archive_log (
  archive_id STRING, archived_at TIMESTAMP, batch_id STRING, table_name STRING,
  from_at TIMESTAMP, to_at TIMESTAMP, row_count BIGINT, file_path STRING, file_sha256 STRING,
  size_bytes BIGINT, manifest_path STRING, manifest_sha256 STRING, seal_id STRING, seal_hash STRING,
  status STRING, error STRING, actor STRING, run_id STRING, correlation_id STRING, row_hash STRING);

-- Masking-off windows (D-150): an 'off' row and the 'on' row that ends it.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_masking_windows (
  window_id STRING, recorded_at TIMESTAMP, masking_off_id STRING, state STRING, reason STRING,
  starts_at TIMESTAMP, expires_at TIMESTAMP, ended_reason STRING, actor STRING, channel STRING,
  auth_method STRING, session_id STRING, request_id STRING, correlation_id STRING, row_hash STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_app_logs SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_archive_log SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_masking_windows SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_app_logs_no_update BEFORE UPDATE ON gaia_app_logs
-- BEGIN SELECT RAISE(ABORT, 'gaia_app_logs is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_app_logs_no_delete BEFORE DELETE ON gaia_app_logs
-- BEGIN SELECT RAISE(ABORT, 'gaia_app_logs is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_archive_log_no_update BEFORE UPDATE ON gaia_archive_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_archive_log is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_archive_log_no_delete BEFORE DELETE ON gaia_archive_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_archive_log is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_masking_windows_no_update BEFORE UPDATE ON gaia_masking_windows
-- BEGIN SELECT RAISE(ABORT, 'gaia_masking_windows is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_masking_windows_no_delete BEFORE DELETE ON gaia_masking_windows
-- BEGIN SELECT RAISE(ABORT, 'gaia_masking_windows is append-only: rows cannot be deleted'); END;
-- end sqlite-only
