-- Matching the same thing across systems (D-211). Additive only.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_match_things (
  thing_id STRING, name STRING, description STRING, tables_json STRING, outcome STRING, reason STRING,
  set_id STRING, inputs_hash STRING, added_by STRING, tries INT, updated_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_match_sets (
  set_id STRING, thing_id STRING, asset_id STRING, name STRING, description STRING,
  plan_json STRING, target_object STRING, checks_json STRING, question_for_owner STRING,
  status STRING, confidence DOUBLE, evidence_json STRING, rationale STRING,
  proposed_by STRING, proposed_at TIMESTAMP, assigned_role STRING, assigned_to STRING,
  reviewer STRING, reviewed_at TIMESTAMP, review_note STRING,
  version INT, is_current BOOLEAN, published_at TIMESTAMP, published_hash STRING, publish_error STRING,
  written_at TIMESTAMP, written_json STRING);

-- One row for each two records a person may have to decide on. Hashes, scores and verdicts only, no values.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_match_pairs (
  pair_id STRING, set_id STRING, kind STRING, status STRING,
  left_asset STRING, left_rid STRING, right_asset STRING, right_rid STRING,
  reason STRING, score DOUBLE, verdicts_json STRING, found_at TIMESTAMP,
  decided_by STRING, decided_at TIMESTAMP, note STRING);
