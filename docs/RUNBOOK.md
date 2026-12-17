# GAIA runbook

## Core jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-core-setup` | Install and upgrade | Safe to re-run; migrations are additive and tracked per module in `gaia_install`. |
| `gaia-core-discover` | Daily / on demand | Check scope patterns in `gaia.yaml` and the service principal's `USE`/`SELECT` grants. |
| `gaia-core-profile` | After discover | Per-table errors are in `gaia_runs.stats_json.errors`; other tables continue. |
| `gaia-core-infer-meanings` | After profile | Columns the model couldn't answer are `ai_failed`; columns past the token budget are `pending_ai`. Both are retried on the next run. |
| `gaia-core-publish` | On approval and every 15 minutes | Failed writes keep the item `approved` with `publish_error` and retry next sweep. |
| `gaia-core-drift` | Daily | Each drift creates a proposal for the owner: keep the change (approve) or restore (reject). |

## Quality jobs

| Job | When | If it fails |
|---|---|---|
| `gaia-dq-draft` | After Core inference, and when tables change | Tables whose model call failed or ran out of budget still get baseline rules; see `gaia_runs.stats_json.errors`. AI rules that don't compile (unknown column, unsafe SQL) are dropped and listed there. |
| `gaia-dq-run` | After each load | Never calls a model. A rule that can't run (dropped column, bad params) gets a result with `passed = false` and the error in `samples_json`; the other rules still run. |
| `gaia-dq-monitor` | After each `gaia-dq-run` | Needs 3 runs of history before it flags anything. If the model can't explain an incident, it is still opened with a plain fallback summary. |

Pipeline hook: `gaia.quality.check(df, gaia=g, asset_id="cat.schema.table")` raises `DQCheckFailed` when an
error-severity rule fails. Incidents: `gaia dq-incidents`, then `gaia dq-incident <id> acknowledged|resolved|dismissed --as you@x`.

## Where to look

- `gaia_runs`: every job run, its stats and error.
- `gaia_llm_calls`: every model call, status (`ok`, `ok_after_retry`, `invalid`, `error`), tokens, cost.
- `gaia_audit_log`: every state change, with actor and before/after.
- `gaia_drift_events`: changes made outside GAIA.
- `gaia_dq_results`, `gaia_dq_scores`, `gaia_dq_incidents`: rule results (plus `stat:*` monitor rows), scores per asset per run, incidents.
- `gaia_v_review_queue`: everything waiting for a person.

## Budgets

`llm.max_tokens_per_run` and `llm.max_tokens_per_month` stop runs cleanly. Raise them in `gaia.yaml`
and re-run inference; `pending_ai` columns pick up where they stopped.
