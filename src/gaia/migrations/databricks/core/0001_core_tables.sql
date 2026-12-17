-- GAIA Core tables (spec Appendix B). Additive only.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_install (
  module STRING, version STRING, status STRING, config_json STRING,
  installed_by STRING, installed_at TIMESTAMP, migration_version INT);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_roles (
  principal STRING, principal_type STRING, role STRING, scope_pattern STRING,
  created_by STRING, created_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_assets (
  asset_id STRING, catalog_name STRING, schema_name STRING, table_name STRING,
  owner STRING, in_scope BOOLEAN, row_count_est BIGINT, schema_hash STRING,
  last_profiled_at TIMESTAMP, last_seen_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_profiles (
  asset_id STRING, column_name STRING, data_type STRING, profile_json STRING,
  profiled_at TIMESTAMP, run_id STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_column_meanings (
  meaning_id STRING, asset_id STRING, column_name STRING, data_type STRING,
  business_name STRING, description STRING, semantic_type STRING, unit STRING, pii STRING,
  alternatives_json STRING, question_for_owner STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_runs (
  run_id STRING, module STRING, job STRING, status STRING,
  started_at TIMESTAMP, ended_at TIMESTAMP, stats_json STRING, error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_llm_calls (
  call_id STRING, run_id STRING, module STRING, purpose STRING, backend STRING, model STRING,
  prompt_template STRING, prompt_version STRING, prompt_hash STRING,
  input_tokens INT, output_tokens INT, latency_ms INT, est_cost DOUBLE,
  status STRING, error STRING, called_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_audit_log (
  event_id STRING, event_at TIMESTAMP, actor STRING, actor_type STRING,
  entity_type STRING, entity_id STRING, action STRING, before_json STRING, after_json STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_drift_events (
  drift_id STRING, entity_type STRING, entity_id STRING, platform_value STRING,
  gaia_value STRING, changed_by STRING, detected_at TIMESTAMP, status STRING);
