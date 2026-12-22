# Databricks bundles

One Declarative Automation Bundle per module (`core`, `quality`, `mapping`, `semantics`, `pipelines`, `governance`), each sharing
the `gaia` wheel. Built in Phase C / milestone M1 after checking the current bundle reference; see
`docs/INSTALL_DATABRICKS.md` and spec Section 14.2.

`demo/` is **not** an install bundle. It loads the Crunchy Fit demo dataset into a dev workspace, has only
a `dev` target, and its jobs refuse to run without an explicit confirmation. See
`docs/INSTALL_DATABRICKS.md` Section 8 and decision D-054.

`demo_reset/` isn't one either. It holds the single job behind **Settings → Demo → Reset the demo** (D-195), also
`dev` only and unscheduled.

## How the review app starts jobs

The app (Core bundle) starts GAIA's jobs as its own service principal (D-046, D-058, D-063):

- **Core jobs** are app resources. Their ids reach the app through `value_from` as `GAIA_JOB_GAIA_CORE_*`.
- **Module jobs** belong to their module's bundle, which grants the app `CAN_MANAGE_RUN` through
  `app_principal`. `value_from` can't reach across bundles, so the app looks these jobs up by name; a
  `[dev <user>]` prefix from `-t dev` is matched too. To pin an id instead, deploy Core with
  `--var="map_propose_job_id=<id>"` (it becomes `GAIA_JOB_GAIA_MAP_PROPOSE`).
- `gaia-map-propose` takes a `project` job parameter. The app sets it when someone creates a mapping project,
  so only that project is proposed; empty (the schedule, or Run) means every project. The job is queued, so a
  second project waits for the first.
- The Pipelines jobs `gaia-pipe-validate`, `-deploy`, `-release` and `-act` take a `pipeline` parameter, which
  the Pipelines screen sets. Actions that change a deployed pipeline are approved in the app, stored in
  `gaia_pipeline_requests`, and carried out by `gaia-pipe-act`; the app holds no rights on pipelines or Git
  (D-093).
