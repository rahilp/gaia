# Installing GAIA on Databricks

> **Status: draft for milestone M1.** The bundles under `platforms/databricks/` are built in Phase C,
> after checking every command and key below against the current Databricks documentation. Don't
> follow this on a customer workspace yet.

## Prerequisites (platform admin)

- Unity Catalog enabled; a catalog for GAIA's state (default `main`, schema `gaia`).
- Serverless jobs (or job compute) and Databricks Apps enabled.
- System schemas `system.access` and `system.query` enabled.
- A SQL warehouse for the review app.
- One chat and one embedding model serving endpoint the customer approves.
- A service principal for GAIA's jobs and app.

## Grants

GAIA never grants permissions outside its own schema. The Core setup job prints a grant script for the
customer's admin to review and run (spec 13.1): read on in-scope schemas, read on `system.access` and
`system.query`, all privileges on the GAIA schema, permission to set comments (and tags, if enabled) on
in-scope tables, `CAN QUERY` on the endpoints, `CAN USE` on the warehouse.

## Install sequence

```bash
databricks bundle deploy -t customer --var=catalog=<cat> --var=gaia_schema=gaia \
  --var=warehouse_id=<id> --var=chat_endpoint=<name> --var=embed_endpoint=<name>    # in platforms/databricks/core
databricks bundle run gaia_core_setup -t customer
```

Then the same for each module you need (`quality`, `mapping`, `semantics`). Each module's setup job
creates its own tables and registers itself in `gaia_install`.
