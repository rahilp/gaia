-- GENERATED from databricks/mapping/0001_mapping_tables.sql by tools/gen_sqlite_migrations.py
CREATE TABLE IF NOT EXISTS gaia_map_projects (
  project_id TEXT, name TEXT, target_model_yaml TEXT, sources_json TEXT,
  created_by TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_map_target_columns (
  project_id TEXT, target_entity TEXT, target_column TEXT, data_type TEXT,
  description TEXT, required INTEGER, is_business_key INTEGER);

CREATE TABLE IF NOT EXISTS gaia_map_joins (
  join_id TEXT, project_id TEXT, target_entity TEXT, left_asset TEXT, right_asset TEXT,
  join_type TEXT, condition_sql TEXT, expected_match_rate REAL,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_mappings (
  mapping_id TEXT, project_id TEXT, target_entity TEXT, target_column TEXT,
  source_refs_json TEXT, transform_type TEXT, transform_expr TEXT, question_for_owner TEXT,
  sample_null_rate REAL, sample_type_ok INTEGER, validation_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_map_artifacts (
  artifact_id TEXT, project_id TEXT, target_entity TEXT, language TEXT, code TEXT,
  write_mode TEXT, target_object TEXT, validation_status TEXT, validation_report_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);
