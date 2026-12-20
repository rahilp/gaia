-- GENERATED from databricks/core/0020_table_descriptions.sql by tools/gen_sqlite_migrations.py
-- Table descriptions (D-140): drafted after the column meanings, reviewed, then written as the Unity Catalog
-- table comment when the setting allows. Numbered 0020 to leave room for other core migrations (D-141).
CREATE TABLE IF NOT EXISTS gaia_table_descriptions (
  description_id TEXT, asset_id TEXT, description TEXT, grain TEXT, key_columns_json TEXT,
  source_system TEXT, status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT,
  comment_before TEXT
);
