-- Intent box goals (D-094): what people want done, shared with every app user. Not a review item.
CREATE TABLE IF NOT EXISTS ${catalog}.${schema}.gaia_goals (
  goal_id STRING, owner STRING, title STRING, text STRING, goal_type STRING,
  objects_json STRING, interpretation_json STRING, status STRING,
  created_at TIMESTAMP, updated_at TIMESTAMP, last_focused_at TIMESTAMP
);
