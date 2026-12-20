-- GENERATED from databricks/core/0007_table_meanings.sql by tools/gen_sqlite_migrations.py
-- Table business names (D-101): drafted with the column meanings, reviewed like them. Kept in Gaia only.
CREATE TABLE IF NOT EXISTS gaia_table_meanings (
  table_meaning_id TEXT, asset_id TEXT, business_name TEXT, description TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT
);
