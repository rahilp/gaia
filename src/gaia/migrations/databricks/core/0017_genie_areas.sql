-- A Genie space per schema when one space can't hold every approved table (D-192). `space_key` is `main` for
-- the space for everything and `schema:<catalog.schema>` for a schema's. `left_out` is how many tables with
-- approved work the space had no room for, so the app can say so.
-- Sharing from the app (D-193): `share_asked_json` (main row) is who people asked to share the spaces with,
-- group names and people's sign-in addresses; `also_shared_json` is who of them this space has been given to;
-- `share_error` (main row) is what the last share couldn't do.
ALTER TABLE ${catalog}.${schema}.gaia_genie_spaces ADD COLUMNS (
  left_out INT, also_shared_json STRING, share_asked_json STRING, share_error STRING
);
