-- GENERATED from databricks/semantics/0004_publish_fix.sql by tools/gen_sqlite_migrations.py
-- The fix Gaia found for a KPI that failed to publish, waiting for its owner (D-163).
ALTER TABLE gaia_kpis ADD COLUMN publish_fix_json TEXT;
