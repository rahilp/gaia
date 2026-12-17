PY ?= .venv/bin/python
.PHONY: venv test test-fast lint typecheck gen demo-data demo-local demo-delta check jars wheel app-stage bundle-validate

venv:
	uv venv -p 3.11 .venv && uv pip install -p .venv -e ".[local,dev,databricks,app]"

DELTA_VERSION ?= 3.2.1
MAVEN ?= https://repo1.maven.org/maven2/io/delta
jars:  ## Delta Lake jars for local Spark (contract tests run the Databricks state store on real Delta)
	mkdir -p .jars
	curl -fsSL -o .jars/delta-spark_2.12-$(DELTA_VERSION).jar $(MAVEN)/delta-spark_2.12/$(DELTA_VERSION)/delta-spark_2.12-$(DELTA_VERSION).jar
	curl -fsSL -o .jars/delta-storage-$(DELTA_VERSION).jar $(MAVEN)/delta-storage/$(DELTA_VERSION)/delta-storage-$(DELTA_VERSION).jar

wheel:
	rm -rf dist && uv build --wheel -o dist .

app-stage:  ## wheel + gaia.yaml next to the app, before databricks bundle deploy
	$(PY) tools/stage_app.py

bundle-validate:  ## needs the databricks CLI and a configured profile
	for b in core quality mapping semantics; do (cd platforms/databricks/$$b && databricks bundle validate) || exit 1; done

test:
	$(PY) -m pytest

test-fast:  ## unit + contract tests that don't need Spark
	$(PY) -m pytest tests/unit tests/contract -k "not local_platform"

lint:
	$(PY) -m ruff check . && $(PY) -m ruff format --check .

typecheck:
	$(PY) -m mypy

gen:  ## regenerate SQLite migrations and prompt JSON schemas
	$(PY) tools/gen_sqlite_migrations.py && $(PY) tools/gen_prompt_schemas.py

demo-data:
	$(PY) demo/generate_demo_data.py --out demo/data

demo-local:
	$(PY) demo/run_demo.py

demo-delta:  ## the same demo with GAIA's state in Delta tables through the Databricks state store (slow)
	$(PY) demo/run_demo.py --store delta

check: lint typecheck test
