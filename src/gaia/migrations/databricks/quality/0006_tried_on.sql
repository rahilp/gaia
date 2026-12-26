-- When a drafted rule was last tried, and on which version of its table: a table that was loaded again since
-- can give another answer.
ALTER TABLE ${catalog}.${schema}.gaia_dq_rules ADD COLUMNS (dryrun_at TIMESTAMP, dryrun_table STRING);
