"""One-command customer installer for Databricks (D-154): ``tools/install.py`` / ``make install``.

Runs only the Databricks CLI (never the SDK), never grants itself data or Unity Catalog privileges, never destroys anything.
"""

APP_NAME = "gaia-review"
MODULES = [
    "quality",
    "mapping",
    "semantics",
    "pipelines",
    "governance",
]  # install order; Pipelines needs Mapping
