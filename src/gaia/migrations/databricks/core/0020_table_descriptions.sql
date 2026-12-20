-- Table descriptions (D-140): drafted after the column meanings, reviewed, then written as the Unity Catalog
-- table comment when the setting allows. Numbered 0020 to leave room for other core migrations (D-141).
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_table_descriptions (
  description_id STRING, asset_id STRING, description STRING, grain STRING, key_columns_json STRING,
  source_system STRING, status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING,
  comment_before STRING
);
