-- Tested suggestions for failing rules (D-189): a corrected rule a person applies with one click, or the SQL
-- that corrects the data for whoever loads the table. Derived from the latest check; `detail_json` holds the
-- values behind a suggestion with their row counts, never for a sensitive column.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_dq_fixes (
  fix_id STRING, rule_id STRING, rule_version INT, asset_id STRING, run_id STRING, kind STRING,
  summary STRING, detail_json STRING, edits_json STRING, sql_text STRING,
  rows_checked BIGINT, before_failed BIGINT, after_failed BIGINT, fix_hash STRING,
  status STRING, decided_by STRING, decided_at TIMESTAMP, created_at TIMESTAMP
);
