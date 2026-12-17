CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_projects (
  project_id STRING, name STRING, target_model_yaml STRING, sources_json STRING,
  created_by STRING, created_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_target_columns (
  project_id STRING, target_entity STRING, target_column STRING, data_type STRING,
  description STRING, required BOOLEAN, is_business_key BOOLEAN);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_joins (
  join_id STRING, project_id STRING, target_entity STRING, left_asset STRING, right_asset STRING,
  join_type STRING, condition_sql STRING, expected_match_rate DOUBLE,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_mappings (
  mapping_id STRING, project_id STRING, target_entity STRING, target_column STRING,
  source_refs_json STRING, transform_type STRING, transform_expr STRING, question_for_owner STRING,
  sample_null_rate DOUBLE, sample_type_ok BOOLEAN, validation_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_artifacts (
  artifact_id STRING, project_id STRING, target_entity STRING, language STRING, code STRING,
  write_mode STRING, target_object STRING, validation_status STRING, validation_report_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);
