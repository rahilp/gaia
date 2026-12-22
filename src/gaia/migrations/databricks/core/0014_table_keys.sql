-- Primary keys and relationships (D-166): proposed from meanings, joins and row counts, reviewed, then declared
-- as informational Unity Catalog constraints. `checks_json` holds counts only, never a value.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_table_keys (
  key_id STRING, asset_id STRING, kind STRING, columns_json STRING, ref_asset STRING, ref_columns_json STRING,
  constraint_name STRING, checks_json STRING, not_null_set_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING
);
-- What the keys were last worked out from, so unchanged tables aren't counted again.
ALTER TABLE ${catalog}.${schema}.gaia_assets ADD COLUMNS (keys_signature STRING);
