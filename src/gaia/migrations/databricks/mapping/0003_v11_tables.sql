-- Mapping v1.1 (spec 10.8, 10.10). Additive only: v1 columns are unchanged.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_branches (
  branch_id STRING, project_id STRING, target_entity STRING, source_system STRING,
  driving_asset STRING, sources_json STRING, key_prefix STRING, grain STRING, grain_keys_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_filters (
  filter_id STRING, project_id STRING, target_entity STRING, branch_id STRING, asset_id STRING,
  filter_sql STRING, rule_id STRING, description STRING, rows_total BIGINT, rows_removed BIGINT,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_precedence (
  precedence_id STRING, project_id STRING, target_entity STRING, target_column STRING,
  strategy STRING, system_order_json STRING, recency_column STRING, rule_id STRING,
  conflicts BIGINT, keys_compared BIGINT,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_map_aggregations (
  aggregation_id STRING, project_id STRING, target_entity STRING, branch_id STRING,
  source_grain STRING, target_grain STRING, group_by_json STRING, aggregates_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_ref_tables (
  ref_table_id STRING, name STRING, description STRING, source_asset STRING, source_column STRING,
  default_value STRING, owner STRING, dq_rule_id STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_ref_values (
  ref_table_id STRING, ref_version INT, source_system STRING, source_code STRING, target_value STRING,
  effective_from TIMESTAMP, effective_to TIMESTAMP, observed_count BIGINT, origin STRING);

ALTER TABLE ${catalog}.${schema}.gaia_mappings ADD COLUMNS (
  branch_id STRING, rule_ids_json STRING, ref_table_id STRING, null_policy STRING, default_value STRING,
  checks_json STRING);

ALTER TABLE ${catalog}.${schema}.gaia_map_joins ADD COLUMNS (
  branch_id STRING, keys_json STRING, join_filter_sql STRING, row_impact_json STRING,
  fan_out BOOLEAN, fix_json STRING);

ALTER TABLE ${catalog}.${schema}.gaia_map_target_columns ADD COLUMNS (
  null_policy STRING, default_value STRING);
