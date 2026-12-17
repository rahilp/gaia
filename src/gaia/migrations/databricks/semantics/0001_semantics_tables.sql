CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_observations (
  obs_id STRING, source_type STRING, source_ref STRING, raw_name STRING, raw_expression STRING,
  normalized_json STRING, base_columns_json STRING, filters_json STRING, grain_json STRING,
  usage_count BIGINT, first_seen TIMESTAMP, last_seen TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_candidates (
  candidate_id STRING, kpi_name STRING, variants_json STRING, diff_summary STRING,
  proposed_definition STRING, proposed_sql STRING, proposed_dimensions_json STRING,
  recommended_variant STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpis (
  kpi_id STRING, name STRING, business_definition STRING, expression_sql STRING,
  expression_dax STRING, source_asset STRING, dimensions_json STRING, owner STRING,
  certified_at TIMESTAMP,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_publications (
  kpi_id STRING, kpi_version INT, platform STRING, object_type STRING, object_ref STRING,
  published_hash STRING, published_at TIMESTAMP);
