-- GENERATED from databricks/core/0015_second_opinions.sql by tools/gen_sqlite_migrations.py
-- Second opinions (D-187): another model's check of a draft Gaia is sure about. One row per check of one
-- draft; `draft_hash` is the hash of the words that were checked, so an edited draft is checked again and an
-- unchanged one never is. `reason` is the checker's one sentence: it names a clue, never a value.
CREATE TABLE IF NOT EXISTS gaia_second_opinions (
  opinion_id TEXT, item_type TEXT, item_id TEXT, item_version INTEGER, draft_hash TEXT, asset_id TEXT,
  verdict TEXT, reason TEXT, model TEXT, endpoint TEXT, prompt_template TEXT,
  call_id TEXT, run_id TEXT, checked_at TEXT
);
