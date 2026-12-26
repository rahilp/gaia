PY ?= .venv/bin/python
.PHONY: venv test test-fast lint typecheck gen bench demo-data demo-local demo-delta practice demo-load-dev demo-drop-dev demo-reset-dev check jars wheel app-stage bundle-validate install install-resume install-check upgrade wheel-compiled fetch-release demo-prep-dev demo-prep-local demo-reset-button

venv:
	uv venv -p 3.11 .venv && uv pip install -p .venv -e ".[local,dev,databricks,app]"

DELTA_VERSION ?= 3.2.1
# Maven Central rate-limits shared CI addresses (429); the second is Google's mirror of it
MAVEN ?= https://repo1.maven.org/maven2/io/delta
MAVEN_MIRROR ?= https://maven-central.storage-download.googleapis.com/maven2/io/delta
jars:  ## Delta Lake jars for local Spark (contract tests run the Databricks state store on real Delta)
	mkdir -p .jars
	for a in delta-spark_2.12 delta-storage; do \
	  f=$$a-$(DELTA_VERSION).jar; p=$$a/$(DELTA_VERSION)/$$f; \
	  curl -fsSL --retry 2 -o .jars/$$f $(MAVEN)/$$p || \
	  curl -fsSL --retry 5 -o .jars/$$f $(MAVEN_MIRROR)/$$p || exit 1; \
	done

wheel:
	rm -rf dist && uv build --wheel -o dist .

app-stage:  ## wheel + gaia.yaml next to the app, before databricks bundle deploy
	$(PY) tools/stage_app.py

$(PY):
	$(MAKE) venv

# Customer install (D-154, docs/INSTALL_DATABRICKS.md). ANSWERS = your answers file (copy of
# platforms/databricks/config/install.example.yaml); ARGS = extra flags, e.g. ARGS="--run-grants".
install: $(PY)  ## make install ANSWERS=gaia-install.yaml [WAREHOUSE_ID=..] [PROFILE=..] [ARGS=..]
	$(PY) tools/install.py $(if $(ANSWERS),--answers "$(ANSWERS)") $(if $(WAREHOUSE_ID),--warehouse-id "$(WAREHOUSE_ID)") $(if $(PROFILE),--profile "$(PROFILE)") $(if $(WHEEL),--wheel "$(WHEEL)") $(ARGS)

install-resume: $(PY)  ## continue after your admin ran the grant files (or after a fixed failure)
	$(PY) tools/install.py --resume $(if $(ANSWERS),--answers "$(ANSWERS)") $(if $(WAREHOUSE_ID),--warehouse-id "$(WAREHOUSE_ID)") $(if $(PROFILE),--profile "$(PROFILE)") $(if $(WHEEL),--wheel "$(WHEEL)") $(ARGS)

install-check: $(PY)  ## preflight and plan only; changes nothing
	$(PY) tools/install.py --dry-run $(if $(ANSWERS),--answers "$(ANSWERS)") $(if $(WAREHOUSE_ID),--warehouse-id "$(WAREHOUSE_ID)") $(if $(PROFILE),--profile "$(PROFILE)") $(if $(WHEEL),--wheel "$(WHEEL)") $(ARGS)

upgrade: $(PY)  ## new GAIA version: reuses the saved answers; deploy, setup jobs, restart the app
	$(PY) tools/install.py --upgrade $(if $(WHEEL),--wheel "$(WHEEL)") $(ARGS)

wheel-compiled: $(PY)  ## Linux only: dist/gaia-*-cp311-*.whl with no readable source (D-156); releases use CI
	uv pip install -p .venv -q "cython>=3.0" setuptools
	$(PY) tools/build_compiled.py -o dist

# The release this checkout belongs to: its version is written in src/gaia/__init__.py and nowhere else.
VERSION ?= v$(shell sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' src/gaia/__init__.py)
fetch-release:  ## the compiled wheel of this checkout's version, from its GitHub release into releases/
	mkdir -p releases
	gh release download $(VERSION) --repo rahilp/gaia --pattern 'gaia-*-cp311-*.whl' --dir releases --clobber
	@ls -1 releases/gaia-*.whl

bundle-validate:  ## needs the databricks CLI and a configured profile
	for b in core quality mapping semantics pipelines governance; do (cd platforms/databricks/$$b && databricks bundle validate) || exit 1; done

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

practice:  ## make practice COMPANY=insurer|retailer|manufacturer: run GAIA on a practice company and score it
	$(PY) demo/practice.py $(COMPANY)

demo-delta:  ## the same demo with GAIA's state in Delta tables through the Databricks state store (slow)
	$(PY) demo/run_demo.py --store delta

bench:  ## DEV ONLY: GAIA's prompts against a real model endpoint (ENDPOINT=...; WHAT=cases|rules|flow|all; answers are cached, MAX_NEW caps new calls)
	$(PY) demo/bench.py $(or $(WHAT),cases) --endpoint "$(ENDPOINT)" --max-new-calls $(or $(MAX_NEW),25) $(BENCH_ARGS)

check: lint typecheck test

demo-load-dev:  ## DEV ONLY: deploy the separate gaia-demo bundle and load Crunchy Fit (needs WAREHOUSE_ID)
	$(MAKE) wheel
	cd platforms/databricks/demo && databricks bundle deploy -t dev --var="warehouse_id=$(WAREHOUSE_ID)" \
	  && databricks bundle run gaia_demo_load -t dev --params confirm=load-demo-data

demo-drop-dev:  ## DEV ONLY: drop the demo catalog (only if it carries the GAIA demo marker)
	cd platforms/databricks/demo && databricks bundle run gaia_demo_drop -t dev --params confirm=drop-demo-data

demo-reset-dev:  ## DEV ONLY: tear GAIA and the demo out of a test workspace and install both again (needs WAREHOUSE_ID; PREP=1 also preps)
	$(PY) tools/demo_reset.py --warehouse-id "$(WAREHOUSE_ID)" --confirm "$(CONFIRM)" \
	  $(if $(PREP),--prep) $(if $(ENGINEER),--engineer "$(ENGINEER)") $(if $(AUDITOR),--auditor "$(AUDITOR)")

GAIA_STATE ?= workspace.gaia
demo-reset-button:  ## DEV ONLY: deploy the job behind Settings, Demo, "Reset the demo"; runs nothing (needs WAREHOUSE_ID, APP_PRINCIPAL; D-195)
	$(MAKE) wheel
	cd platforms/databricks/demo_reset && databricks bundle deploy -t dev --var="warehouse_id=$(WAREHOUSE_ID)" \
	  --var="app_principal=$(APP_PRINCIPAL)" --var="catalog=$(firstword $(subst ., ,$(GAIA_STATE)))" \
	  --var="gaia_schema=$(lastword $(subst ., ,$(GAIA_STATE)))" $(if $(CHAT_ENDPOINT),--var="chat_endpoint=$(CHAT_ENDPOINT)")

demo-prep-dev:  ## DEV ONLY: run DEMO_SCRIPT 2.3/2.4 on the demo workspace as stand-ins (WAREHOUSE_ID, CONFIRM=prep-demo; D-153)
	$(MAKE) wheel
	cd platforms/databricks/demo && databricks bundle deploy -t dev --var="warehouse_id=$(WAREHOUSE_ID)" --var="gaia_state=$(GAIA_STATE)" \
	  && databricks bundle run gaia_demo_prep -t dev --var="warehouse_id=$(WAREHOUSE_ID)" --var="gaia_state=$(GAIA_STATE)" \
	  --params "confirm=$(CONFIRM),only=$(ONLY),skip=$(SKIP),from_step=$(FROM),retry=$(RETRY),engineer=$(ENGINEER),auditor=$(AUDITOR),audit_jobs=$(if $(AUDIT_JOBS),true,false),release_stand_ins=$(if $(RELEASE),true,false)"

LOCAL_G = $(PY) -m gaia.cli --config demo/gaia.local.yaml --data-dir demo/data --state .gaia/state.db
demo-prep-local:  ## the same prep on the local backup (Appendix D; after setup of every module)
	$(LOCAL_G) demo-mark-dev --confirm mark-dev
	$(LOCAL_G) demo-prep --confirm prep-demo --as gaia-admin@insightglobal.example \
	  $(if $(ENGINEER),--engineer "$(ENGINEER)") $(if $(AUDITOR),--auditor "$(AUDITOR)") \
	  $(if $(ONLY),--only "$(ONLY)") $(if $(SKIP),--skip "$(SKIP)") $(if $(FROM),--from-step "$(FROM)") $(if $(RETRY),--retry "$(RETRY)") $(if $(AUDIT_JOBS),--audit-jobs) $(if $(RELEASE),--release-stand-ins)
