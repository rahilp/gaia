-- GENERATED from databricks/core/0012_slice4_lineage_writes.sql by tools/gen_sqlite_migrations.py
-- Slice 4 (D-128..D-139): approval context and AI lineage on audit rows, the AI call manifest, drift
-- attribution, tag drift and profile history. Additive only; NULL fields are not hashed, so old rows verify.
ALTER TABLE gaia_audit_log ADD COLUMN approval_kind TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN acting_for TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN on_behalf_method TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN on_behalf_reason TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN evidence_ref TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN is_override TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN override_of TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN sod_exception TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN ai_call_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN ai_run_id TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN ai_model TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN ai_endpoint TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN prompt_template TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN prompt_version TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN prompt_hash TEXT;
ALTER TABLE gaia_audit_log ADD COLUMN derived_from TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN call_kind TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN endpoint TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN attempt INTEGER;
ALTER TABLE gaia_llm_calls ADD COLUMN retry_of TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN actor TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN requested_by TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN channel TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN auth_method TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN session_id TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN request_id TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN correlation_id TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN platform_run_id TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN tables_json TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN columns_json TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN sample_values_sent INTEGER;
ALTER TABLE gaia_llm_calls ADD COLUMN masked_columns_json TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN manifest_json TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN privacy_fingerprint TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN privacy_version TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN response_hash TEXT;
ALTER TABLE gaia_llm_calls ADD COLUMN input_count INTEGER;
ALTER TABLE gaia_drift_events ADD COLUMN drift_kind TEXT;
ALTER TABLE gaia_drift_events ADD COLUMN changed_at TEXT;
ALTER TABLE gaia_drift_events ADD COLUMN changed_by_source TEXT;
ALTER TABLE gaia_drift_events ADD COLUMN resolved_by TEXT;
ALTER TABLE gaia_drift_events ADD COLUMN resolved_at TEXT;
ALTER TABLE gaia_drift_events ADD COLUMN resolution TEXT;
ALTER TABLE gaia_column_meanings ADD COLUMN published_tags_json TEXT;
ALTER TABLE gaia_profiles ADD COLUMN snapshot_id TEXT;
ALTER TABLE gaia_goals ADD COLUMN ai_call_id TEXT;

-- Profile history (D-138): every profile run appended; gaia_profiles stays the latest.
CREATE TABLE IF NOT EXISTS gaia_profile_history (
  snapshot_id TEXT, asset_id TEXT, column_name TEXT, data_type TEXT, profile_json TEXT,
  taken_at TEXT, run_id TEXT, schema_hash TEXT, recorded_at TEXT, remasked_at TEXT);

CREATE TRIGGER IF NOT EXISTS gaia_drift_events_fixed_v2
BEFORE UPDATE OF drift_kind, changed_at, changed_by_source ON gaia_drift_events
BEGIN SELECT RAISE(ABORT, 'gaia_drift_events: who changed the platform value is fixed'); END;
