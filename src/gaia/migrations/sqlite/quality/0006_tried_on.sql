-- GENERATED from databricks/quality/0006_tried_on.sql by tools/gen_sqlite_migrations.py
-- When a drafted rule was last tried, and on which version of its table: a table that was loaded again since
-- can give another answer.
ALTER TABLE gaia_dq_rules ADD COLUMN dryrun_at TEXT;
ALTER TABLE gaia_dq_rules ADD COLUMN dryrun_table TEXT;
