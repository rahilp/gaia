-- GENERATED from databricks/core/0002_asset_inference_signature.sql by tools/gen_sqlite_migrations.py
-- Cache key for meaning inference: schema_hash + profile signature (spec 8.6 caching). DECISIONS D-006.
ALTER TABLE gaia_assets ADD COLUMN meaning_signature TEXT;
ALTER TABLE gaia_assets ADD COLUMN profile_signature TEXT;
