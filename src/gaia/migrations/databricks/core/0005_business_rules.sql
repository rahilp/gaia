-- Business rules library (spec 10.9): one versioned rule, used by reference from every module (D-076).
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_business_rules (
  rule_id STRING, name STRING, statement STRING, rule_type STRING, expression_sql STRING,
  inputs_json STRING, asset_id STRING, owner STRING, effective_from TIMESTAMP, effective_to TIMESTAMP,
  origin STRING, origin_ref STRING,
  statement_approved_by STRING, statement_approved_at TIMESTAMP,
  sql_approved_by STRING, sql_approved_at TIMESTAMP,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_rule_usage (
  usage_id STRING, rule_id STRING, rule_version INT, used_by_type STRING, used_by_id STRING,
  module STRING, state STRING, template_sql STRING, added_by STRING, added_at TIMESTAMP, changed_at TIMESTAMP);
