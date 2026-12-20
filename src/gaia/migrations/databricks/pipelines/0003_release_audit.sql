-- Release audit (D-131): the update a deployment ran, the approval it used and its platform-write attempt.
ALTER TABLE ${catalog}.${schema}.gaia_pipeline_deployments ADD COLUMNS (
  update_id STRING, approval_ref STRING, attempt_id STRING);
