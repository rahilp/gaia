-- GENERATED from databricks/semantics/0003_observation_history.sql by tools/gen_sqlite_migrations.py
-- KPI observation history (D-138), the AI call that translated a BI measure (D-132) and who certified a KPI (D-134).
ALTER TABLE gaia_kpi_observations ADD COLUMN snapshot_id TEXT;
ALTER TABLE gaia_kpi_observations ADD COLUMN run_id TEXT;
ALTER TABLE gaia_kpi_observations ADD COLUMN taken_at TEXT;
ALTER TABLE gaia_kpi_observations ADD COLUMN ai_call_id TEXT;
ALTER TABLE gaia_kpis ADD COLUMN certified_by TEXT;
CREATE TABLE IF NOT EXISTS gaia_kpi_observation_history (
  snapshot_id TEXT, obs_id TEXT, source_type TEXT, source_ref TEXT, raw_name TEXT, raw_expression TEXT,
  normalized_json TEXT, base_columns_json TEXT, filters_json TEXT, grain_json TEXT,
  usage_count INTEGER, first_seen TEXT, last_seen TEXT, taken_at TEXT, run_id TEXT,
  recorded_at TEXT, ai_call_id TEXT);

