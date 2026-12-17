-- Cache key for meaning inference: schema_hash + profile signature (spec 8.6 caching). DECISIONS D-006.
ALTER TABLE ${catalog}.${schema}.gaia_assets ADD COLUMNS (meaning_signature STRING, profile_signature STRING);
