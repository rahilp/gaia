-- GENERATED from databricks/mapping/0004_change_impact.sql by tools/gen_sqlite_migrations.py
-- Change impact (spec 10.8 #17, D-084): the source columns a project was last proposed from, and the last
-- schema change found in them.
ALTER TABLE gaia_map_projects ADD COLUMN source_snapshot_json TEXT;
ALTER TABLE gaia_map_projects ADD COLUMN impact_json TEXT;
