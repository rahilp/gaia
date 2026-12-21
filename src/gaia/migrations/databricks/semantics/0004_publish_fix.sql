-- The fix Gaia found for a KPI that failed to publish, waiting for its owner (D-163).
ALTER TABLE ${catalog}.${schema}.gaia_kpis ADD COLUMNS (publish_fix_json STRING);
