-- Incident close reason (D-136): resolving or dismissing an incident records why and by whom.
ALTER TABLE ${catalog}.${schema}.gaia_dq_incidents ADD COLUMNS (close_reason STRING, closed_by STRING);
