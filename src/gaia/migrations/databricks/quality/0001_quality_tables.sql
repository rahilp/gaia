CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_rules (
  rule_id STRING, asset_id STRING, column_name STRING, rule_type STRING, params_json STRING,
  severity STRING, description STRING, origin STRING,
  dryrun_rows_checked BIGINT, dryrun_rows_failed BIGINT, dryrun_fail_rate DOUBLE, dryrun_samples_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_results (
  run_id STRING, rule_id STRING, rule_version INT, asset_id STRING, evaluated_at TIMESTAMP,
  rows_checked BIGINT, rows_failed BIGINT, fail_rate DOUBLE, passed BOOLEAN,
  metric_value DOUBLE, samples_json STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_scores (
  run_id STRING, asset_id STRING, scored_at TIMESTAMP,
  completeness DOUBLE, validity DOUBLE, uniqueness DOUBLE, consistency DOUBLE,
  timeliness DOUBLE, overall DOUBLE);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_incidents (
  incident_id STRING, run_id STRING, asset_id STRING, rule_id STRING, kind STRING,
  detected_value DOUBLE, baseline_value DOUBLE, z_score DOUBLE,
  summary STRING, likely_cause STRING, suggested_action STRING,
  status STRING, assignee STRING, opened_at TIMESTAMP, closed_at TIMESTAMP);
