-- Corrections (D-207): a drafted fix for bad values, reviewed like any proposal. Approved ones are applied in a
-- view beside the loaded table; the loaded table and the system it came from are never changed.
-- `params_json` says what to correct (never values of a sensitive column); `preview_json` shows a few values
-- before and after, masked, and is kept out of the audit log.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_corrections (
  correction_id STRING, asset_id STRING, column_name STRING, data_type STRING, rule_id STRING, rule_version INT,
  kind STRING, title STRING, summary STRING, params_json STRING, preview_json STRING,
  rows_checked BIGINT, before_failed BIGINT, after_failed BIGINT, fix_hash STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

-- The corrected view of each table: what it is called and exactly what it was last built from.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_corrected (
  asset_id STRING, target_object STRING, definition_sql STRING, definition_hash STRING, schema_hash STRING,
  corrections_json STRING, written_at TIMESTAMP);

-- Where the bad values of a failing rule started, and why Gaia drafted no correction when it can't tell.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_origins (
  rule_id STRING, rule_version INT, asset_id STRING, run_id STRING, rows_failed BIGINT, signature STRING,
  verdict STRING, started_at_asset STRING, started_at_column STRING, summary STRING, detail_json STRING,
  no_draft_reason STRING, created_at TIMESTAMP);
