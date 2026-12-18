-- Settings changed in the review app (D-059). One row per config section; merged over gaia.yaml at startup.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_settings (
  section STRING, value_json STRING, updated_by STRING, updated_at TIMESTAMP);
