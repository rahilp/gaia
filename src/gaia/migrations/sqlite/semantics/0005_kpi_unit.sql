-- GENERATED from databricks/semantics/0005_kpi_unit.sql by tools/gen_sqlite_migrations.py
-- What a KPI's number is counted in: minutes, USD, %, orders. Gaia drafts it, and a person can change it.
ALTER TABLE gaia_kpis ADD COLUMN unit TEXT;
