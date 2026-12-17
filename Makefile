PY ?= .venv/bin/python
.PHONY: venv test test-fast lint typecheck gen demo-data demo-local check

venv:
	uv venv -p 3.11 .venv && uv pip install -p .venv -e ".[local,dev]"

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

check: lint typecheck test
