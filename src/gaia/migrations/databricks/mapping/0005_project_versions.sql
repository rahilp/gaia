-- Mapping project versions (D-136): every create or edit appends a version with what changed and who.
ALTER TABLE ${catalog}.${schema}.gaia_map_projects ADD COLUMNS (
  version INT, updated_by STRING, updated_at TIMESTAMP, ai_call_id STRING);
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_project_versions (
  project_id STRING, version INT, name STRING, target_model_yaml STRING, sources_json STRING,
  target_columns_json STRING, status STRING, action STRING, changed_by STRING, changed_at TIMESTAMP,
  ai_call_id STRING, note STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_map_project_versions SET TBLPROPERTIES ('delta.appendOnly' = 'true', 'delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_map_project_versions_no_update BEFORE UPDATE ON gaia_map_project_versions
-- BEGIN SELECT RAISE(ABORT, 'gaia_map_project_versions is append-only: rows cannot be changed'); END;
-- CREATE TRIGGER IF NOT EXISTS gaia_map_project_versions_no_delete BEFORE DELETE ON gaia_map_project_versions
-- BEGIN SELECT RAISE(ABORT, 'gaia_map_project_versions is append-only: rows cannot be deleted'); END;
-- end sqlite-only
