-- GENERATED from databricks/core/0005_business_rules.sql by tools/gen_sqlite_migrations.py
-- Business rules library (spec 10.9): one versioned rule, used by reference from every module (D-076).
CREATE TABLE IF NOT EXISTS gaia_business_rules (
  rule_id TEXT, name TEXT, statement TEXT, rule_type TEXT, expression_sql TEXT,
  inputs_json TEXT, asset_id TEXT, owner TEXT, effective_from TEXT, effective_to TEXT,
  origin TEXT, origin_ref TEXT,
  statement_approved_by TEXT, statement_approved_at TEXT,
  sql_approved_by TEXT, sql_approved_at TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT);

CREATE TABLE IF NOT EXISTS gaia_rule_usage (
  usage_id TEXT, rule_id TEXT, rule_version INTEGER, used_by_type TEXT, used_by_id TEXT,
  module TEXT, state TEXT, template_sql TEXT, added_by TEXT, added_at TEXT, changed_at TEXT);
