-- GENERATED from databricks/core/0004_settings_versions.sql by tools/gen_sqlite_migrations.py
-- Settings history (D-071): every change is a new version of its section, with a note; nothing is overwritten.
ALTER TABLE gaia_settings ADD COLUMN version INTEGER;
ALTER TABLE gaia_settings ADD COLUMN note TEXT;
