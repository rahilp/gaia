-- GENERATED from databricks/mapping/0006_match_records.sql by tools/gen_sqlite_migrations.py
-- Matching the same thing across systems (D-211). Additive only.
CREATE TABLE IF NOT EXISTS gaia_match_things (
  thing_id TEXT, name TEXT, description TEXT, tables_json TEXT, outcome TEXT, reason TEXT,
  set_id TEXT, inputs_hash TEXT, added_by TEXT, tries INTEGER, updated_at TEXT);

CREATE TABLE IF NOT EXISTS gaia_match_sets (
  set_id TEXT, thing_id TEXT, asset_id TEXT, name TEXT, description TEXT,
  plan_json TEXT, target_object TEXT, checks_json TEXT, question_for_owner TEXT,
  status TEXT, confidence REAL, evidence_json TEXT, rationale TEXT,
  proposed_by TEXT, proposed_at TEXT, assigned_role TEXT, assigned_to TEXT,
  reviewer TEXT, reviewed_at TEXT, review_note TEXT,
  version INTEGER, is_current INTEGER, published_at TEXT, published_hash TEXT, publish_error TEXT,
  written_at TEXT, written_json TEXT);

-- One row for each two records a person may have to decide on. Hashes, scores and verdicts only, no values.
CREATE TABLE IF NOT EXISTS gaia_match_pairs (
  pair_id TEXT, set_id TEXT, kind TEXT, status TEXT,
  left_asset TEXT, left_rid TEXT, right_asset TEXT, right_rid TEXT,
  reason TEXT, score REAL, verdicts_json TEXT, found_at TEXT,
  decided_by TEXT, decided_at TEXT, note TEXT);
