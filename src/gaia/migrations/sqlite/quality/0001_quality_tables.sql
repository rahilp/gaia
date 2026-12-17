-- GENERATED from databricks/quality/0001_quality_tables.sql by tools/gen_sqlite_migrations.py
CREATE TABLE IF NOT EXISTS gaia_dq_rules (
  rule_id TEXT, asset_id TEXT, column_name TEXT, rule_type TEXT, params_json TEXT,
  severity TEXT, description TEXT, origin TEXT,
  dryrun_rows_checked INTEGER, dryrun_rows_failed INTEGER, dryrun_fail_rate REAL, dryrun_samples_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_dq_results (
  run_id TEXT, rule_id TEXT, rule_version INTEGER, asset_id TEXT, evaluated_at TEXT,
  rows_checked INTEGER, rows_failed INTEGER, fail_rate REAL, passed INTEGER,
  metric_value REAL, samples_json TEXT);

CREATE TABLE IF NOT EXISTS gaia_dq_scores (
  run_id TEXT, asset_id TEXT, scored_at TEXT,
  completeness REAL, validity REAL, uniqueness REAL, consistency REAL,
  timeliness REAL, overall REAL);

CREATE TABLE IF NOT EXISTS gaia_dq_incidents (
  incident_id TEXT, run_id TEXT, asset_id TEXT, rule_id TEXT, kind TEXT,
  detected_value REAL, baseline_value REAL, z_score REAL,
  summary TEXT, likely_cause TEXT, suggested_action TEXT,
  status TEXT, assignee TEXT, opened_at TEXT, closed_at TEXT);
