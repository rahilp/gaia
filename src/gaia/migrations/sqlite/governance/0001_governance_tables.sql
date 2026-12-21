-- GENERATED from databricks/governance/0001_governance_tables.sql by tools/gen_sqlite_migrations.py
CREATE TABLE IF NOT EXISTS gaia_gov_controls (
  control_id TEXT, kind TEXT, operation TEXT, asset_id TEXT, column_name TEXT,
  title TEXT, summary TEXT, params_json TEXT, statements_json TEXT, before_json TEXT,
  impact_json TEXT, applied_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);
