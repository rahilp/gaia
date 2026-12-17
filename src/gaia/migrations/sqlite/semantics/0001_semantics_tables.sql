-- GENERATED from databricks/semantics/0001_semantics_tables.sql by tools/gen_sqlite_migrations.py
CREATE TABLE IF NOT EXISTS gaia_kpi_observations (
  obs_id TEXT, source_type TEXT, source_ref TEXT, raw_name TEXT, raw_expression TEXT,
  normalized_json TEXT, base_columns_json TEXT, filters_json TEXT, grain_json TEXT,
  usage_count INTEGER, first_seen TEXT, last_seen TEXT);

CREATE TABLE IF NOT EXISTS gaia_kpi_candidates (
  candidate_id TEXT, kpi_name TEXT, variants_json TEXT, diff_summary TEXT,
  proposed_definition TEXT, proposed_sql TEXT, proposed_dimensions_json TEXT,
  recommended_variant TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_kpis (
  kpi_id TEXT, name TEXT, business_definition TEXT, expression_sql TEXT,
  expression_dax TEXT, source_asset TEXT, dimensions_json TEXT, owner TEXT,
  certified_at TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_kpi_publications (
  kpi_id TEXT, kpi_version INTEGER, platform TEXT, object_type TEXT, object_ref TEXT,
  published_hash TEXT, published_at TEXT);
