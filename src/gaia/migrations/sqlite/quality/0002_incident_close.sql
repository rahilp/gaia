-- GENERATED from databricks/quality/0002_incident_close.sql by tools/gen_sqlite_migrations.py
-- Incident close reason (D-136): resolving or dismissing an incident records why and by whom.
ALTER TABLE gaia_dq_incidents ADD COLUMN close_reason TEXT;
ALTER TABLE gaia_dq_incidents ADD COLUMN closed_by TEXT;
