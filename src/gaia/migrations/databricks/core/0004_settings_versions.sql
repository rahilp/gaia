-- Settings history (D-071): every change is a new version of its section, with a note; nothing is overwritten.
ALTER TABLE ${catalog}.${schema}.gaia_settings ADD COLUMNS (version INT, note STRING);
