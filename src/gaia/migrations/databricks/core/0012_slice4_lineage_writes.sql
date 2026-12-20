-- Slice 4 (D-128..D-139): approval context and AI lineage on audit rows, the AI call manifest, drift
-- attribution, tag drift and profile history. Additive only; NULL fields are not hashed, so old rows verify.
ALTER TABLE ${catalog}.${schema}.gaia_audit_log ADD COLUMNS (
  approval_kind STRING, acting_for STRING, on_behalf_method STRING, on_behalf_reason STRING, evidence_ref STRING,
  is_override STRING, override_of STRING, sod_exception STRING,
  ai_call_id STRING, ai_run_id STRING, ai_model STRING, ai_endpoint STRING,
  prompt_template STRING, prompt_version STRING, prompt_hash STRING, derived_from STRING);
ALTER TABLE ${catalog}.${schema}.gaia_llm_calls ADD COLUMNS (
  call_kind STRING, endpoint STRING, attempt INT, retry_of STRING,
  actor STRING, requested_by STRING, channel STRING, auth_method STRING, session_id STRING, request_id STRING,
  correlation_id STRING, platform_run_id STRING,
  tables_json STRING, columns_json STRING, sample_values_sent INT, masked_columns_json STRING,
  manifest_json STRING, privacy_fingerprint STRING, privacy_version STRING, response_hash STRING, input_count INT);
ALTER TABLE ${catalog}.${schema}.gaia_drift_events ADD COLUMNS (
  drift_kind STRING, changed_at TIMESTAMP, changed_by_source STRING,
  resolved_by STRING, resolved_at TIMESTAMP, resolution STRING);
ALTER TABLE ${catalog}.${schema}.gaia_column_meanings ADD COLUMNS (published_tags_json STRING);
ALTER TABLE ${catalog}.${schema}.gaia_profiles ADD COLUMNS (snapshot_id STRING);
ALTER TABLE ${catalog}.${schema}.gaia_goals ADD COLUMNS (ai_call_id STRING);

-- Profile history (D-138): every profile run appended; gaia_profiles stays the latest.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_profile_history (
  snapshot_id STRING, asset_id STRING, column_name STRING, data_type STRING, profile_json STRING,
  taken_at TIMESTAMP, run_id STRING, schema_hash STRING, recorded_at TIMESTAMP, remasked_at TIMESTAMP);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_profile_history SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
-- sqlite-only
-- CREATE TRIGGER IF NOT EXISTS gaia_drift_events_fixed_v2
-- BEFORE UPDATE OF drift_kind, changed_at, changed_by_source ON gaia_drift_events
-- BEGIN SELECT RAISE(ABORT, 'gaia_drift_events: who changed the platform value is fixed'); END;
-- end sqlite-only
