-- Mapping projects can be archived and restored from the app (D-075); NULL means active.
ALTER TABLE ${catalog}.${schema}.gaia_map_projects ADD COLUMNS (status STRING);
