-- GENERATED from databricks/quality/0005_corrected_use.sql by tools/gen_sqlite_migrations.py
-- What reads a table's corrected copy instead of the table as it was loaded (D-218). A person decides for
-- each reader (`reads` is "corrected" or "loaded"): a mapping project (`reader_id` is the project), or the KPIs of a table (`reader_id` is the table).
CREATE TABLE IF NOT EXISTS gaia_dq_corrected_use (
  reader_type TEXT, reader_id TEXT, asset_id TEXT, reads TEXT, set_by TEXT, set_at TEXT);
