-- Systems to connect (D-207). Names only: no column holds a login.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_source_systems (
  system_id STRING, name STRING, system STRING, connector STRING, connection_name STRING, lands_in STRING,
  request_json STRING, landing_json STRING, files_json STRING, code_hash STRING, steps_json STRING,
  warnings_json STRING, created_json STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);
