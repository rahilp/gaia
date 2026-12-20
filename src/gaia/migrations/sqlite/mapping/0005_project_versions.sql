-- GENERATED from databricks/mapping/0005_project_versions.sql by tools/gen_sqlite_migrations.py
-- Mapping project versions (D-136): every create or edit appends a version with what changed and who.
ALTER TABLE gaia_map_projects ADD COLUMN version INTEGER;
ALTER TABLE gaia_map_projects ADD COLUMN updated_by TEXT;
ALTER TABLE gaia_map_projects ADD COLUMN updated_at TEXT;
ALTER TABLE gaia_map_projects ADD COLUMN ai_call_id TEXT;
CREATE TABLE IF NOT EXISTS gaia_map_project_versions (
  project_id TEXT, version INTEGER, name TEXT, target_model_yaml TEXT, sources_json TEXT,
  target_columns_json TEXT, status TEXT, action TEXT, changed_by TEXT, changed_at TEXT,
  ai_call_id TEXT, note TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_map_project_versions_no_update BEFORE UPDATE ON gaia_map_project_versions
BEGIN SELECT RAISE(ABORT, 'gaia_map_project_versions is append-only: rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS gaia_map_project_versions_no_delete BEFORE DELETE ON gaia_map_project_versions
BEGIN SELECT RAISE(ABORT, 'gaia_map_project_versions is append-only: rows cannot be deleted'); END;
