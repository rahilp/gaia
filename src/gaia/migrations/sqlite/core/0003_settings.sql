-- GENERATED from databricks/core/0003_settings.sql by tools/gen_sqlite_migrations.py
-- Settings changed in the review app (D-059). One row per config section; merged over gaia.yaml at startup.
CREATE TABLE IF NOT EXISTS gaia_settings (
  section TEXT, value_json TEXT, updated_by TEXT, updated_at TEXT);
