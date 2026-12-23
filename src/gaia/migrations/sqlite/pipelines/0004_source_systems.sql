-- GENERATED from databricks/pipelines/0004_source_systems.sql by tools/gen_sqlite_migrations.py
-- Systems to connect (D-207). Names only: no column holds a login.
CREATE TABLE IF NOT EXISTS gaia_source_systems (
  system_id TEXT, name TEXT, system TEXT, connector TEXT, connection_name TEXT, lands_in TEXT,
  request_json TEXT, landing_json TEXT, files_json TEXT, code_hash TEXT, steps_json TEXT,
  warnings_json TEXT, created_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);
