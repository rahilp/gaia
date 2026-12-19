-- GENERATED from databricks/core/0006_goals.sql by tools/gen_sqlite_migrations.py
-- Intent box goals (D-094): what people want done, shared with every app user. Not a review item.
CREATE TABLE IF NOT EXISTS gaia_goals (
  goal_id TEXT, owner TEXT, title TEXT, text TEXT, goal_type TEXT,
  objects_json TEXT, interpretation_json TEXT, status TEXT,
  created_at TEXT, updated_at TEXT, last_focused_at TEXT
);
