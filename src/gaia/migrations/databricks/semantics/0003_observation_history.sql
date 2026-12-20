-- KPI observation history (D-138), the AI call that translated a BI measure (D-132) and who certified a KPI (D-134).
ALTER TABLE ${catalog}.${schema}.gaia_kpi_observations ADD COLUMNS (snapshot_id STRING, run_id STRING, taken_at TIMESTAMP, ai_call_id STRING);
ALTER TABLE ${catalog}.${schema}.gaia_kpis ADD COLUMNS (certified_by STRING);
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_kpi_observation_history (
  snapshot_id STRING, obs_id STRING, source_type STRING, source_ref STRING, raw_name STRING, raw_expression STRING,
  normalized_json STRING, base_columns_json STRING, filters_json STRING, grain_json STRING,
  usage_count BIGINT, first_seen TIMESTAMP, last_seen TIMESTAMP, taken_at TIMESTAMP, run_id STRING,
  recorded_at TIMESTAMP, ai_call_id STRING);

-- databricks-only
ALTER TABLE ${catalog}.${schema}.gaia_kpi_observation_history SET TBLPROPERTIES ('delta.logRetentionDuration' = 'interval 2190 days', 'delta.deletedFileRetentionDuration' = 'interval 2190 days');
-- end databricks-only
