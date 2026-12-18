-- GENERATED from databricks/mapping/0002_project_status.sql by tools/gen_sqlite_migrations.py
-- Mapping projects can be archived and restored from the app (D-075); NULL means active.
ALTER TABLE gaia_map_projects ADD COLUMN status TEXT;
