-- GENERATED from databricks/core/0001_core_tables.sql by tools/gen_sqlite_migrations.py
-- GAIA Core tables (spec Appendix B). Additive only.
CREATE TABLE IF NOT EXISTS gaia_install (
  module TEXT, version TEXT, status TEXT, config_json TEXT,
  installed_by TEXT, installed_at TEXT, migration_version INTEGER);

CREATE TABLE IF NOT EXISTS gaia_roles (
  principal TEXT, principal_type TEXT, role TEXT, scope_pattern TEXT,
  created_by TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_assets (
  asset_id TEXT, catalog_name TEXT, schema_name TEXT, table_name TEXT,
  owner TEXT, in_scope INTEGER, row_count_est INTEGER, schema_hash TEXT,
  last_profiled_at TEXT, last_seen_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_profiles (
  asset_id TEXT, column_name TEXT, data_type TEXT, profile_json TEXT,
  profiled_at TEXT, run_id TEXT);

CREATE TABLE IF NOT EXISTS gaia_column_meanings (
  meaning_id TEXT, asset_id TEXT, column_name TEXT, data_type TEXT,
  business_name TEXT, description TEXT, semantic_type TEXT, unit TEXT, pii TEXT,
  alternatives_json TEXT, question_for_owner TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_runs (
  run_id TEXT, module TEXT, job TEXT, status TEXT,
  started_at TEXT, ended_at TEXT, stats_json TEXT, error TEXT);

CREATE TABLE IF NOT EXISTS gaia_llm_calls (
  call_id TEXT, run_id TEXT, module TEXT, purpose TEXT, backend TEXT, model TEXT,
  prompt_template TEXT, prompt_version TEXT, prompt_hash TEXT,
  input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER, est_cost REAL,
  status TEXT, error TEXT, called_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_audit_log (
  event_id TEXT, event_at TEXT, actor TEXT, actor_type TEXT,
  entity_type TEXT, entity_id TEXT, action TEXT, before_json TEXT, after_json TEXT);

CREATE TABLE IF NOT EXISTS gaia_drift_events (
  drift_id TEXT, entity_type TEXT, entity_id TEXT, platform_value TEXT,
  gaia_value TEXT, changed_by TEXT, detected_at TEXT, status TEXT);
