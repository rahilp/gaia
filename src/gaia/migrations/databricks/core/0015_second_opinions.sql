-- Second opinions (D-187): another model's check of a draft Gaia is sure about. One row per check of one
-- draft; `draft_hash` is the hash of the words that were checked, so an edited draft is checked again and an
-- unchanged one never is. `reason` is the checker's one sentence: it names a clue, never a value.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_second_opinions (
  opinion_id STRING, item_type STRING, item_id STRING, item_version INT, draft_hash STRING, asset_id STRING,
  verdict STRING, reason STRING, model STRING, endpoint STRING, prompt_template STRING,
  call_id STRING, run_id STRING, checked_at TIMESTAMP
);
