-- GENERATED from databricks/pipelines/0001_pipeline_tables.sql by tools/gen_sqlite_migrations.py
-- Pipelines module (spec 12.12). Reviewable rows follow the review contract (8.4).
CREATE TABLE IF NOT EXISTS gaia_pipelines (
  pipeline_id TEXT, name TEXT, subject_area TEXT, project_ids_json TEXT, style TEXT,
  environments_json TEXT, schedule TEXT, timezone TEXT, run_as_json TEXT, deploy_mode TEXT,
  spec_json TEXT, spec_hash TEXT, code_hash TEXT, deployed_json TEXT, monthly_cost_alert REAL,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_sources (
  source_id TEXT, pipeline_id TEXT, asset_id TEXT, ingestion_path TEXT, connector_type TEXT,
  landing_table TEXT, reasons_json TEXT, gaps_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_datasets (
  pipeline_id TEXT, pipeline_version INTEGER, dataset TEXT, layer TEXT, kind TEXT, target_object TEXT,
  keys_json TEXT, sequence_by TEXT, scd_type INTEGER, upstreams_json TEXT, resettable INTEGER,
  created_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_expectations (
  expectation_id TEXT, pipeline_id TEXT, dataset TEXT, rule_id TEXT, rule_version INTEGER,
  expectation_name TEXT, expectation_sql TEXT, action TEXT, description TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_artifacts (
  artifact_id TEXT, pipeline_id TEXT, pipeline_version INTEGER, files_json TEXT, code_hash TEXT,
  diff_text TEXT, validation_report_json TEXT, cost_estimate_json TEXT, change_class TEXT,
  change_reasons_json TEXT, approvals_needed_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_deployments (
  deployment_id TEXT, pipeline_id TEXT, artifact_id TEXT, artifact_version INTEGER, env TEXT,
  platform_pipeline_id TEXT, job_id TEXT, code_hash TEXT, deployed_by TEXT, approved_by TEXT,
  deployed_at TEXT, result TEXT, error TEXT, pr_url TEXT, release_state TEXT);

CREATE TABLE IF NOT EXISTS gaia_pipeline_runs (
  run_id TEXT, pipeline_id TEXT, env TEXT, update_id TEXT, state TEXT,
  started_at TEXT, ended_at TEXT, duration_s REAL, full_refresh_json TEXT,
  datasets_json TEXT, rows_upserted INTEGER, rows_deleted INTEGER, rows_dropped INTEGER,
  rows_quarantined INTEGER, cost_estimate REAL, cost_measured INTEGER, error TEXT, harvested_at TEXT);
