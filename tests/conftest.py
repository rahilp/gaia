from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterator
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


@pytest.fixture(scope="module", autouse=True)
def work_of_its_own() -> None:
    """The app keeps what it works on for people while Gaia is built again; the next file is another app."""
    if (screens := sys.modules.get("gaia.ui.screens")) is not None:
        screens._desk.clear()


@pytest.fixture(scope="module", autouse=True)
def tables_of_its_own(request: pytest.FixtureRequest) -> None:
    """Every file starts without the tables an earlier one built. The Spark session and the demo data are shared,
    and Gaia refuses to build over a table it didn't build itself (D-254)."""
    from gaia.adapters.local import engine

    if engine._SPARK is None:
        return
    for db in engine._SPARK.catalog.listDatabases():
        if db.name != "default":
            engine._SPARK.sql(f"DROP DATABASE IF EXISTS `{db.name}` CASCADE")
    data = request.getfixturevalue("demo_data")
    ours = {t.split(".")[0] for t in json.loads((data / "manifest.json").read_text())["tables"]}
    for d in data.iterdir():
        if d.is_dir() and not d.name.startswith("_") and d.name not in ours:
            shutil.rmtree(d)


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


@pytest.fixture(autouse=True)
def _pages_as_they_were(request: pytest.FixtureRequest) -> Iterator[None]:
    """A page written in a unit test puts its own functions in place of the app's. The next test gets the real ones."""
    if "unit" not in request.path.parts:
        yield
        return
    was = {
        n: dict(vars(m)) for n, m in list(sys.modules.items()) if n.startswith("gaia.ui.") and m is not None
    }
    yield
    for name, before in was.items():
        now = vars(sys.modules[name]) if name in sys.modules else {}
        for k, v in before.items():
            if callable(v) and now.get(k) is not v:
                now[k] = v
