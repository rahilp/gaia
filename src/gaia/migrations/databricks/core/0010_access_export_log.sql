-- Access and export logs (D-123, D-124): who saw customer data values, and every file that left GAIA.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_access_log (
  access_id STRING, accessed_at TIMESTAMP, actor STRING, actor_type STRING,
  channel STRING, auth_method STRING, session_id STRING, request_id STRING, run_id STRING,
  correlation_id STRING, roles_json STRING,
  purpose STRING, entity_type STRING, entity_id STRING, entity_version INT, asset_id STRING,
  columns_json STRING, masked BOOLEAN, masking_on BOOLEAN, row_count BIGINT, row_hash STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_export_log (
  export_id STRING, exported_at TIMESTAMP, actor STRING, actor_type STRING,
  channel STRING, auth_method STRING, session_id STRING, request_id STRING, run_id STRING,
  correlation_id STRING, roles_json STRING,
  what STRING, format STRING, file_name STRING, destination STRING, items_json STRING,
  sha256 STRING, size_bytes BIGINT, includes_values BOOLEAN, row_hash STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_access_log SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
ALTER TABLE ${catalog}.${schema}.gaia_export_log SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_access_log_no_update BEFORE UPDATE ON gaia_access_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_access_log is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_access_log_no_delete BEFORE DELETE ON gaia_access_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_access_log is append-only: rows cannot be deleted'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_export_log_no_update BEFORE UPDATE ON gaia_export_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_export_log is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_export_log_no_delete BEFORE DELETE ON gaia_export_log
-- BEGIN SELECT RAISE(ABORT, 'gaia_export_log is append-only: rows cannot be deleted'); END;
-- end sqlite-only
