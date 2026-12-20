-- GENERATED from databricks/core/0010_access_export_log.sql by tools/gen_sqlite_migrations.py
-- Access and export logs (D-123, D-124): who saw customer data values, and every file that left GAIA.
CREATE TABLE IF NOT EXISTS gaia_access_log (
  access_id TEXT, accessed_at TEXT, actor TEXT, actor_type TEXT,
  channel TEXT, auth_method TEXT, session_id TEXT, request_id TEXT, run_id TEXT,
  correlation_id TEXT, roles_json TEXT,
  purpose TEXT, entity_type TEXT, entity_id TEXT, entity_version INTEGER, asset_id TEXT,
  columns_json TEXT, masked INTEGER, masking_on INTEGER, row_count INTEGER, row_hash TEXT);

CREATE TABLE IF NOT EXISTS gaia_export_log (
  export_id TEXT, exported_at TEXT, actor TEXT, actor_type TEXT,
  channel TEXT, auth_method TEXT, session_id TEXT, request_id TEXT, run_id TEXT,
  correlation_id TEXT, roles_json TEXT,
  what TEXT, format TEXT, file_name TEXT, destination TEXT, items_json TEXT,
  sha256 TEXT, size_bytes INTEGER, includes_values INTEGER, row_hash TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_access_log_no_update BEFORE UPDATE ON gaia_access_log
BEGIN SELECT RAISE(ABORT, 'gaia_access_log is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_access_log_no_delete BEFORE DELETE ON gaia_access_log
BEGIN SELECT RAISE(ABORT, 'gaia_access_log is append-only: rows cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS gaia_export_log_no_update BEFORE UPDATE ON gaia_export_log
BEGIN SELECT RAISE(ABORT, 'gaia_export_log is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_export_log_no_delete BEFORE DELETE ON gaia_export_log
BEGIN SELECT RAISE(ABORT, 'gaia_export_log is append-only: rows cannot be deleted'); END;
