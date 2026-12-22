-- GENERATED from databricks/core/0014_table_keys.sql by tools/gen_sqlite_migrations.py
-- Primary keys and relationships (D-166): proposed from meanings, joins and row counts, reviewed, then declared
-- as informational Unity Catalog constraints. `checks_json` holds counts only, never a value.
CREATE TABLE IF NOT EXISTS gaia_table_keys (
  key_id TEXT, asset_id TEXT, kind TEXT, columns_json TEXT, ref_asset TEXT, ref_columns_json TEXT,
  constraint_name TEXT, checks_json TEXT, not_null_set_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT
);
-- What the keys were last worked out from, so unchanged tables aren't counted again.
ALTER TABLE gaia_assets ADD COLUMN keys_signature TEXT;
