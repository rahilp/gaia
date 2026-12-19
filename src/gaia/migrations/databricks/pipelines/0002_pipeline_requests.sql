-- Actions approved in the app and carried out by gaia-pipe-act (D-093).
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_pipeline_requests (
  request_id STRING, pipeline_id STRING, kind STRING, params_json STRING, requested_by STRING,
  groups_json STRING, requested_at TIMESTAMP, status STRING, result STRING, done_at TIMESTAMP);
