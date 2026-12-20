-- GENERATED from databricks/pipelines/0003_release_audit.sql by tools/gen_sqlite_migrations.py
-- Release audit (D-131): the update a deployment ran, the approval it used and its platform-write attempt.
ALTER TABLE gaia_pipeline_deployments ADD COLUMN update_id TEXT;
ALTER TABLE gaia_pipeline_deployments ADD COLUMN approval_ref TEXT;
ALTER TABLE gaia_pipeline_deployments ADD COLUMN attempt_id TEXT;
