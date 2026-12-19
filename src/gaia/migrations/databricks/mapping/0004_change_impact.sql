-- Change impact (spec 10.8 #17, D-084): the source columns a project was last proposed from, and the last
-- schema change found in them.
ALTER TABLE ${catalog}.${schema}.gaia_map_projects ADD COLUMNS (source_snapshot_json STRING, impact_json STRING);
