CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_gov_controls (
  control_id STRING, kind STRING, operation STRING, asset_id STRING, column_name STRING,
  title STRING, summary STRING, params_json STRING, statements_json STRING, before_json STRING,
  impact_json STRING, applied_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);
