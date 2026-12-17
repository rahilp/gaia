# GAIA review app (Databricks App)

Deployed by the Core bundle (`resources.apps.gaia_app`). Before `databricks bundle deploy`, run
`make app-stage` from the repo root: it builds the `gaia` wheel, copies it here, writes `requirements.txt`
pointing at it, and copies `platforms/databricks/config/gaia.yaml` here as `gaia.yaml`. Those staged files are
not committed.

The app runs as its own service principal (reads and writes GAIA's schema through the SQL warehouse) and
attributes every decision to the signed-in user from the `X-Forwarded-Email` header. Approvals start the
`gaia-core-publish` job, which writes to Unity Catalog as GAIA's job principal.
