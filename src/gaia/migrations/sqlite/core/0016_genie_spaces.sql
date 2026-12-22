-- GENERATED from databricks/core/0016_genie_spaces.sql by tools/gen_sqlite_migrations.py
-- Genie spaces Gaia keeps in step with approved work (D-188): one row per space. `content_hash` is the hash of
-- what Gaia last wrote, so a space is only written again when approved work changed. The check columns hold the
-- last benchmark run: counts, and per question the verdict and Genie's SQL. Never a result value. `tried_hash` is
-- the content a refused write was for, so the same content isn't sent again for a while.
CREATE TABLE IF NOT EXISTS gaia_genie_spaces (
  space_key TEXT, space_id TEXT, title TEXT, url TEXT, content_hash TEXT,
  tables INTEGER, kpis INTEGER, benchmarks INTEGER, created_at TEXT, updated_at TEXT,
  check_run_id TEXT, check_status TEXT, check_hash TEXT, checked_at TEXT,
  check_questions INTEGER, check_correct INTEGER, check_needs_review INTEGER, check_results_json TEXT,
  shared_json TEXT, tried_hash TEXT, error TEXT
);
