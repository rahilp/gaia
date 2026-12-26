-- What a KPI's number is counted in: minutes, USD, %, orders. Gaia drafts it, and a person can change it.
ALTER TABLE ${catalog}.${schema}.gaia_kpis ADD COLUMNS (unit STRING);
