-- GENERATED from databricks/mapping/0003_v11_tables.sql by tools/gen_sqlite_migrations.py
-- Mapping v1.1 (spec 10.8, 10.10). Additive only: v1 columns are unchanged.
CREATE TABLE IF NOT EXISTS gaia_map_branches (
  branch_id TEXT, project_id TEXT, target_entity TEXT, source_system TEXT,
  driving_asset TEXT, sources_json TEXT, key_prefix TEXT, grain TEXT, grain_keys_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_map_filters (
  filter_id TEXT, project_id TEXT, target_entity TEXT, branch_id TEXT, asset_id TEXT,
  filter_sql TEXT, rule_id TEXT, description TEXT, rows_total INTEGER, rows_removed INTEGER,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_map_precedence (
  precedence_id TEXT, project_id TEXT, target_entity TEXT, target_column TEXT,
  strategy TEXT, system_order_json TEXT, recency_column TEXT, rule_id TEXT,
  conflicts INTEGER, keys_compared INTEGER,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_map_aggregations (
  aggregation_id TEXT, project_id TEXT, target_entity TEXT, branch_id TEXT,
  source_grain TEXT, target_grain TEXT, group_by_json TEXT, aggregates_json TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_ref_tables (
  ref_table_id TEXT, name TEXT, description TEXT, source_asset TEXT, source_column TEXT,
  default_value TEXT, owner TEXT, dq_rule_id TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_ref_values (
  ref_table_id TEXT, ref_version INTEGER, source_system TEXT, source_code TEXT, target_value TEXT,
  effective_from TEXT, effective_to TEXT, observed_count INTEGER, origin TEXT);

ALTER TABLE gaia_mappings ADD COLUMN branch_id TEXT;
ALTER TABLE gaia_mappings ADD COLUMN rule_ids_json TEXT;
ALTER TABLE gaia_mappings ADD COLUMN ref_table_id TEXT;
ALTER TABLE gaia_mappings ADD COLUMN null_policy TEXT;
ALTER TABLE gaia_mappings ADD COLUMN default_value TEXT;
ALTER TABLE gaia_mappings ADD COLUMN checks_json TEXT;

ALTER TABLE gaia_map_joins ADD COLUMN branch_id TEXT;
ALTER TABLE gaia_map_joins ADD COLUMN keys_json TEXT;
ALTER TABLE gaia_map_joins ADD COLUMN join_filter_sql TEXT;
ALTER TABLE gaia_map_joins ADD COLUMN row_impact_json TEXT;
ALTER TABLE gaia_map_joins ADD COLUMN fan_out INTEGER;
ALTER TABLE gaia_map_joins ADD COLUMN fix_json TEXT;

ALTER TABLE gaia_map_target_columns ADD COLUMN null_policy TEXT;
ALTER TABLE gaia_map_target_columns ADD COLUMN default_value TEXT;
