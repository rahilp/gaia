-- GENERATED from databricks/semantics/0002_glossary.sql by tools/gen_sqlite_migrations.py
-- Imported business glossary (spec 11.5): known facts for inference, and part of gaia_v_glossary.
CREATE TABLE IF NOT EXISTS gaia_glossary_terms (
  term TEXT, definition TEXT, synonyms_json TEXT, owner TEXT, source TEXT, imported_at TEXT);

-- The table a KPI candidate is measured on: routes it to that table's owner (review queue `asset`).
ALTER TABLE gaia_kpi_candidates ADD COLUMN source_asset TEXT;
