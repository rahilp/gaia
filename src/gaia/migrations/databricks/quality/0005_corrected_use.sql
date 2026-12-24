-- What reads a table's corrected copy instead of the table as it was loaded (D-218). A person decides for
-- each reader (`reads` is "corrected" or "loaded"): a mapping project (`reader_id` is the project), or the KPIs of a table (`reader_id` is the table).
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_corrected_use (
  reader_type STRING, reader_id STRING, asset_id STRING, reads STRING, set_by STRING, set_at TIMESTAMP);
