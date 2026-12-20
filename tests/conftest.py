from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# GAIA_TEST_INSTALLED=1: test the installed gaia (the compiled release wheel, D-156), not src/
sys.path[:0] = [*([] if os.environ.get("GAIA_TEST_INSTALLED") else [str(ROOT / "src")]), str(ROOT / "demo")]
os.environ.setdefault("PYSPARK_PYTHON", sys.executable)

DEMO_CONFIG = ROOT / "demo" / "gaia.local.yaml"


@pytest.fixture(scope="session")
def demo_data(tmp_path_factory: pytest.TempPathFactory) -> Path:
    import generate_demo_data as gen

    out = tmp_path_factory.mktemp("demo_data")
    as_of = date.today()
    gen.write(gen.build(as_of, 42), out, as_of, 42)
    return out


@pytest.fixture()
def cfg():
    from gaia.domain import load_config

    return load_config(DEMO_CONFIG)


@pytest.fixture()
def gaia_local(cfg, demo_data):
    """A fresh local GAIA (in-memory state and catalog) over the shared demo data and Spark session."""
    from gaia.factory import build_local

    return build_local(cfg, demo_data)


@pytest.fixture()
def store():
    from gaia.adapters.local.state import SQLiteStateStore
    from gaia.migrations import apply_migrations
    from gaia.services.items import refresh_queue_view

    s = SQLiteStateStore()
    for m in ("core", "quality", "mapping", "semantics", "pipelines"):
        apply_migrations(s, m)
    refresh_queue_view(s, ["core", "quality", "mapping", "semantics", "pipelines"])
    return s
