-- GENERATED from databricks/quality/0004_corrections.sql by tools/gen_sqlite_migrations.py
-- Corrections (D-209): a drafted fix for bad values, reviewed like any proposal. Approved ones are applied in a
-- view beside the loaded table; the loaded table and the system it came from are never changed.
-- `params_json` says what to correct (never values of a sensitive column); `preview_json` shows a few values
-- before and after, masked, and is kept out of the audit log.
CREATE TABLE IF NOT EXISTS gaia_dq_corrections (
  correction_id TEXT, asset_id TEXT, column_name TEXT, data_type TEXT, rule_id TEXT, rule_version INTEGER,
  kind TEXT, title TEXT, summary TEXT, params_json TEXT, preview_json TEXT,
  rows_checked INTEGER, before_failed INTEGER, after_failed INTEGER, fix_hash TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

-- The corrected view of each table: what it is called and exactly what it was last built from.
CREATE TABLE IF NOT EXISTS gaia_dq_corrected (
  asset_id TEXT, target_object TEXT, definition_sql TEXT, definition_hash TEXT, schema_hash TEXT,
  corrections_json TEXT, written_at TEXT);

-- Where the bad values of a failing rule started, and why Gaia drafted no correction when it can't tell.
CREATE TABLE IF NOT EXISTS gaia_dq_origins (
  rule_id TEXT, rule_version INTEGER, asset_id TEXT, run_id TEXT, rows_failed INTEGER, signature TEXT,
  verdict TEXT, started_at_asset TEXT, started_at_column TEXT, summary TEXT, detail_json TEXT,
  no_draft_reason TEXT, created_at TEXT);
