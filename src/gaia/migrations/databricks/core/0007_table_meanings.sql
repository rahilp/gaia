-- Table business names (D-101): drafted with the column meanings, reviewed like them. Kept in Gaia only.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_table_meanings (
  table_meaning_id STRING, asset_id STRING, business_name STRING, description STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING
);
