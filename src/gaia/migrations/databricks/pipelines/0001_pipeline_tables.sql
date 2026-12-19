-- Pipelines module (spec 12.12). Reviewable rows follow the review contract (8.4).
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipelines (
  pipeline_id STRING, name STRING, subject_area STRING, project_ids_json STRING, style STRING,
  environments_json STRING, schedule STRING, timezone STRING, run_as_json STRING, deploy_mode STRING,
  spec_json STRING, spec_hash STRING, code_hash STRING, deployed_json STRING, monthly_cost_alert DOUBLE,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_sources (
  source_id STRING, pipeline_id STRING, asset_id STRING, ingestion_path STRING, connector_type STRING,
  landing_table STRING, reasons_json STRING, gaps_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_datasets (
  pipeline_id STRING, pipeline_version INT, dataset STRING, layer STRING, kind STRING, target_object STRING,
  keys_json STRING, sequence_by STRING, scd_type INT, upstreams_json STRING, resettable BOOLEAN,
  created_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_expectations (
  expectation_id STRING, pipeline_id STRING, dataset STRING, rule_id STRING, rule_version INT,
  expectation_name STRING, expectation_sql STRING, action STRING, description STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_artifacts (
  artifact_id STRING, pipeline_id STRING, pipeline_version INT, files_json STRING, code_hash STRING,
  diff_text STRING, validation_report_json STRING, cost_estimate_json STRING, change_class STRING,
  change_reasons_json STRING, approvals_needed_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_deployments (
  deployment_id STRING, pipeline_id STRING, artifact_id STRING, artifact_version INT, env STRING,
  platform_pipeline_id STRING, job_id STRING, code_hash STRING, deployed_by STRING, approved_by STRING,
  deployed_at TIMESTAMP, result STRING, error STRING, pr_url STRING, release_state STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_runs (
  run_id STRING, pipeline_id STRING, env STRING, update_id STRING, state STRING,
  started_at TIMESTAMP, ended_at TIMESTAMP, duration_s DOUBLE, full_refresh_json STRING,
  datasets_json STRING, rows_upserted BIGINT, rows_deleted BIGINT, rows_dropped BIGINT,
  rows_quarantined BIGINT, cost_estimate DOUBLE, cost_measured BOOLEAN, error STRING, harvested_at TIMESTAMP);
