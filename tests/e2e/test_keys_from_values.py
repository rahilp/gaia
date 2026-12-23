"""D-213: keys and links are found from the values when names say nothing, and a link that can't be used says why."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from gaia.domain.keys import approval_problem, generic_key, key_name
from gaia.jobs.core import job_discover, job_infer, job_setup
from gaia.services.discovery import profile_assets
from gaia.services.key_evidence import names_agree
from gaia.services.mapping.joins import candidate_edges
from gaia.services.mapping.project import Project

S = "uv.uf"


def _tables() -> dict[str, pd.DataFrame]:
    rnd = random.Random(7)
    clubs = rnd.sample(range(100, 9000), 60)
    makers = rnd.sample(range(1000, 90000), 50)
    n = 900
    near = rnd.sample(range(50000, 50400), 300)
    near[10:14] = near[100:104]
    days = pd.date_range("2024-01-01", periods=30).strftime("%Y-%m-%d")
    return {
        # no column says anything by name; the ids are scattered numbers
        "zz_c": pd.DataFrame({"_c0": clubs, "_c1": [f"Club {i}" for i in range(60)]}),
        "zz_g": pd.DataFrame(
            {
                "_c0": [rnd.choice(clubs) for _ in range(n)],
                "_c1": [rnd.choice(clubs) for _ in range(n)],
                "_c2": [rnd.randint(1, 5) for _ in range(n)],
                "_c3": [rnd.choice(["NA", "x", "y"]) for _ in range(n)],
            }
        ),
        "steps": pd.DataFrame({"id": range(1, 41), "label": [f"step {i}" for i in range(40)]}),  # 1..40
        "maker": pd.DataFrame({"id": makers, "title": [f"maker {i}" for i in range(50)]}),
        "work": pd.DataFrame(
            {"id": range(1, n + 1), "makerId": [rnd.choice(makers) for _ in range(n)], "size": [i % 7 for i in range(n)]}
        ),
        "sketch": pd.DataFrame({"id": range(1, 301), "makerId": [str(rnd.choice(makers)) for _ in range(300)]}),
        "loan": pd.DataFrame(
            {"id": range(1, 301), "makerId": [rnd.choice(makers) if i % 3 else 95000 + i for i in range(300)]}
        ),
        # nothing here is a link to steps (1..40): counts, with one odd value, and thirty more columns before a real one
        "wide_t": pd.DataFrame(
            {
                **{f"menge{chr(97 + i % 26)}{i}": [rnd.randint(1, 40) for _ in range(299)] + [9999] for i in range(30)},
                "tenths": [rnd.randint(1, 4) * 10 for _ in range(300)],
                "seen": [rnd.choice(days) for _ in range(299)] + ["0000-00-00"],
                "zuletzt": [rnd.choice(clubs) for _ in range(300)],
            }
        ),
        "kalender": pd.DataFrame({"tag": days, "wort": [f"tag {i}" for i in range(30)]}),
        # one for almost every order: order_no points to orders, and isn't a key someone has to clean up
        "orders": pd.DataFrame({"order_no": range(50000, 50400), "week": [i % 52 for i in range(400)]}),
        **{
            t: pd.DataFrame({ref: [f"{ref}-{i * 7919 % 100003}" for i in range(300)], "order_no": near})
            for t, ref in (("payments", "beleg"), ("shipments", "sendung"))
        },
        "daily": pd.DataFrame(
            [(d, r, rnd.random()) for d in days for r in ("north", "south", "west", "east")],
            columns=["tag", "bezirk", "wert"],
        ),
    }  # fmt: skip


@pytest.fixture(scope="module")
def g(tmp_path_factory: pytest.TempPathFactory) -> Any:
    from gaia.domain import load_config
    from gaia.factory import build_local
    from gaia.llm.backends.fake import FakeBackend

    root = tmp_path_factory.mktemp("uf")
    (root / "uf").mkdir()
    (root / "manifest.json").write_text(json.dumps({"catalog": "uv"}))
    for name, df in _tables().items():
        df.to_parquet(root / "uf" / f"{name}.parquet")
    cfg = load_config(Path(__file__).parents[2] / "demo" / "unfamiliar" / "gaia.local.yaml")
    cfg.scope.include = ["uv.uf.*"]
    got = build_local(cfg, root, backend=FakeBackend())
    for m in ("core", "quality", "mapping"):
        job_setup(got, m)
    job_discover(got)
    assert not profile_assets(got).errors
    stats = job_infer(got)
    assert not stats.errors, stats.errors
    yield got
    got.engine.spark.sql("DROP DATABASE uf CASCADE")  # the session is shared with other tests


def _rows(g: Any, kind: str) -> list[dict[str, Any]]:
    return g.store.select("gaia_table_keys", {"kind": kind, "is_current": True})


def test_keys(g: Any) -> None:
    got = {r["asset_id"].split(".")[-1]: r for r in _rows(g, "primary")}
    cols = {k: json.loads(r["columns_json"]) for k, r in got.items()}
    assert cols["zz_c"] == ["_c0"] and cols["maker"] == ["id"] and cols["daily"] == ["tag", "bezirk"]
    assert cols["payments"] == ["beleg"] and cols["shipments"] == ["sendung"]
    assert "zz_g" not in cols  # nothing identifies its rows
    for t in ("zz_c", "daily"):
        assert float(got[t]["confidence"]) <= 0.6 and "Found from the values" in got[t]["evidence_json"]
        assert got[t]["rationale"] is None  # clean, so a person can approve it


def test_links(g: Any) -> None:
    got = {
        (r["asset_id"].split(".")[-1], json.loads(r["columns_json"])[0], r["ref_asset"].split(".")[-1]): r
        for r in _rows(g, "foreign")
    }
    fine = {k for k, r in got.items() if approval_problem(r) is None}
    assert fine == {("zz_g", "_c0", "zz_c"), ("zz_g", "_c1", "zz_c"), ("work", "makerId", "maker"),
                    ("wide_t", "zuletzt", "zz_c"), ("payments", "order_no", "orders"),
                    ("shipments", "order_no", "orders")}  # fmt: skip
    # daily.tag and kalender.tag are both 30 days in a row, as any two tables with daily data are
    assert all(float(got[k]["confidence"]) <= 0.6 for k in fine if k[0] in ("zz_g", "wide_t"))
    # expected by name, not usable, and it says why
    assert "different kinds of value" in got[("sketch", "makerId", "maker")]["rationale"]
    assert "no match in maker" in got[("loan", "makerId", "maker")]["rationale"]
    assert set(got) == fine | {("sketch", "makerId", "maker"), ("loan", "makerId", "maker")}


def _edges(g: Any, *tables: str) -> set[tuple[str, str]]:
    p = Project("p", "p", None, [f"{S}.{t}" for t in tables], "me")  # type: ignore[arg-type]
    return {(e.left_column, e.right_column) for e in candidate_edges(g, p)}


def test_mapping_uses_the_links_and_not_two_ids(g: Any) -> None:
    assert _edges(g, "work", "maker") == {("makerId", "id")}
    assert _edges(g, "zz_g", "zz_c") == {("_c0", "_c0"), ("_c1", "_c0")}
    assert _edges(g, "work", "steps") == set() and _edges(g, "sketch", "maker") == set()


def test_names() -> None:
    assert all(map(key_name, ("MBR_ID", "artistId", "playerID", "Order No", "customer_code")))
    assert not any(map(key_name, ("paid", "valid", "GRID", "Zip", "tailnum")))
    assert all(map(generic_key, ("id", "ID", "key", "row_id"))) and not generic_key("artistId")
    assert names_agree("artistId", "c.s.artists", "id") and names_agree("MBR_ID", "c.s.x", "MBR_ID")
    assert not names_agree("id", "c.s.artist", "id") and not names_agree("title", "c.s.artist", "id")
