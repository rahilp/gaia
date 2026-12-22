-- Genie spaces Gaia keeps in step with approved work (D-188): one row per space. `content_hash` is the hash of
-- what Gaia last wrote, so a space is only written again when approved work changed. The check columns hold the
-- last benchmark run: counts, and per question the verdict and Genie's SQL. Never a result value. `tried_hash` is
-- the content a refused write was for, so the same content isn't sent again for a while.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_genie_spaces (
  space_key STRING, space_id STRING, title STRING, url STRING, content_hash STRING,
  tables INT, kpis INT, benchmarks INT, created_at TIMESTAMP, updated_at TIMESTAMP,
  check_run_id STRING, check_status STRING, check_hash STRING, checked_at TIMESTAMP,
  check_questions INT, check_correct INT, check_needs_review INT, check_results_json STRING,
  shared_json STRING, tried_hash STRING, error STRING
);
