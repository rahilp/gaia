-- Imported business glossary (spec 11.5): known facts for inference, and part of gaia_v_glossary.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_glossary_terms (
  term STRING, definition STRING, synonyms_json STRING, owner STRING, source STRING, imported_at TIMESTAMP);

-- The table a KPI candidate is measured on: routes it to that table's owner (review queue `asset`).
ALTER TABLE ${catalog}.${schema}.gaia_kpi_candidates ADD COLUMNS (source_asset STRING);
