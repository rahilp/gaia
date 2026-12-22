-- GENERATED from databricks/core/0017_genie_areas.sql by tools/gen_sqlite_migrations.py
-- A Genie space per schema when one space can't hold every approved table (D-192). `space_key` is `main` for
-- the space for everything and `schema:<catalog.schema>` for a schema's. `left_out` is how many tables with
-- approved work the space had no room for, so the app can say so.
ALTER TABLE gaia_genie_spaces ADD COLUMN left_out INTEGER;
