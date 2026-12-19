-- GENERATED from databricks/pipelines/0002_pipeline_requests.sql by tools/gen_sqlite_migrations.py
-- Actions approved in the app and carried out by gaia-pipe-act (D-093).
CREATE TABLE IF NOT EXISTS gaia_pipeline_requests (
  request_id TEXT, pipeline_id TEXT, kind TEXT, params_json TEXT, requested_by TEXT,
  groups_json TEXT, requested_at TEXT, status TEXT, result TEXT, done_at TEXT);
