-- GENERATED from databricks/quality/0003_fix_suggestions.sql by tools/gen_sqlite_migrations.py
-- Tested suggestions for failing rules (D-189): a corrected rule a person applies with one click, or the SQL
-- that corrects the data for whoever loads the table. Derived from the latest check; `detail_json` holds the
-- values behind a suggestion with their row counts, never for a sensitive column.
CREATE TABLE IF NOT EXISTS gaia_dq_fixes (
  fix_id TEXT, rule_id TEXT, rule_version INTEGER, asset_id TEXT, run_id TEXT, kind TEXT,
  summary TEXT, detail_json TEXT, edits_json TEXT, sql_text TEXT,
  rows_checked INTEGER, before_failed INTEGER, after_failed INTEGER, fix_hash TEXT,
  status TEXT, decided_by TEXT, decided_at TEXT, created_at TEXT
);
