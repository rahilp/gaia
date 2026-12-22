-- A Genie space per schema when one space can't hold every approved table (D-192). `space_key` is `main` for
-- the space for everything and `schema:<catalog.schema>` for a schema's. `left_out` is how many tables with
-- approved work the space had no room for, so the app can say so.
ALTER TABLE ${catalog}.${schema}.gaia_genie_spaces ADD COLUMNS (left_out INT);
