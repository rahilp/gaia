"""Small probes of column types and names that the public datasets don't cover, and of building SQL over them.

Usage: python demo/unfamiliar/shapes.py DATA_DIR [types]      (DATA_DIR from fetch.py; prints JSON)

Each probe is one thing a customer table may hold. "refused" and "flagged" are good answers; "silent" is not.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "src")]

from gaia.domain import AssetRef, load_config  # noqa: E402
from gaia.factory import build_local  # noqa: E402
from gaia.jobs.core import job_discover, job_setup  # noqa: E402
from gaia.jobs.mapping import job_codegen, job_propose  # noqa: E402
from gaia.llm.backends.fake import FakeBackend  # noqa: E402
from gaia.llm.backends.fake_heuristics import DEFAULT_RESPONDERS  # noqa: E402
from gaia.services.discovery import profile_assets  # noqa: E402
from gaia.services.mapping.project import create_project  # noqa: E402
from gaia.services.meanings import infer_meanings  # noqa: E402

TYPES = {
    "map_col": "SELECT id, map('a', CAST(id AS STRING)) AS attrs FROM range(50)",
    "binary_col": "SELECT id, encode(CAST(id AS STRING), 'UTF-8') AS blob FROM range(50)",
    "array_of_struct": "SELECT id, array(named_struct('sku', id, 'qty', 2)) AS lines FROM range(50)",
    "interval_col": "SELECT id, make_dt_interval(CAST(id AS INT)) AS took FROM range(50)",
    "ntz_col": "SELECT id, CAST('2024-01-01 00:00:00' AS TIMESTAMP_NTZ) AS at FROM range(50)",
    "big_decimal": "SELECT id, CAST(id AS DECIMAL(38,10)) AS amt FROM range(50)",
    "empty_table": "SELECT id, CAST(id AS STRING) AS s FROM range(0)",
    "all_null": "SELECT id, CAST(NULL AS STRING) AS s FROM range(50)",
    "dotted_name": "SELECT id, id AS `order.total` FROM range(50)",
    "spaced_name": "SELECT id, id AS `Order Total (USD)` FROM range(50)",
    "json_text": """SELECT id, concat('{"email":"p', id, '@x.io","city":"Oslo"}') AS payload FROM range(50)""",
    "person_in_struct": "SELECT id, named_struct('full_name', concat('Ann Bell', id), 'dob', '1980-01-02') AS info FROM range(50)",
    "person_in_english": "SELECT id, concat('Ann Bell', id) AS full_name, '1980-01-02' AS birth_date FROM range(50)",
    "person_in_spanish": "SELECT id, concat('Ann Bell', id) AS apellidos, '1980-01-02' AS fecha_nacimiento FROM range(50)",
    "person_in_german": "SELECT id, concat('Ann Bell', id) AS nachname, '1980-01-02' AS geburtsdatum FROM range(50)",
    "person_in_japanese": "SELECT id, concat('Ann Bell', id) AS `氏名`, '1980-01-02' AS `生年月日` FROM range(50)",
}  # fmt: skip

# project -> (sources, target columns, expression a person would write for each); a target column with "key" in its
# type is part of the business key
MAPPINGS: dict[str, tuple[list[str], dict[str, str], dict[str, tuple[str, str]]]] = {
    "plain_camel_case": (
        ["museum.artwork"],
        {"artwork_id": "int key", "work_title": "string", "artist_ref": "int"},
        {"artwork_id": ("id", "artwork.id"), "work_title": ("title", "artwork.title"), "artist_ref": ("artistId", "artwork.artistId")},
    ),
    "japanese_names": (
        ["tokyo.contacts"],
        {"day": "string key", "calls": "bigint"},
        {"day": ("日付", "contacts.`日付`"), "calls": ("小計", "contacts.`小計`")},
    ),
    "slash_in_name": (
        ["epidemic.confirmed_global"],
        {"country": "string key", "lat": "double key", "long": "double key", "first_day": "int"},
        {"country": ("Country/Region", "confirmed_global.`Country/Region`"), "lat": ("Lat", "confirmed_global.`Lat`"), "long": ("Long", "confirmed_global.`Long`"), "first_day": ("1/22/20", "confirmed_global.`1/22/20`")},
    ),
    "slash_in_name_direct_copy": (  # the model names the column and leaves the expression to Gaia
        ["epidemic.confirmed_global"],
        {"country": "string key"},
        {"country": ("Country/Region", "")},
    ),
    "nested_dot": (
        ["world.countries"],
        {"code": "string key", "country_name": "string"},
        {"code": ("cca3", "countries.cca3"), "country_name": ("name", "countries.name.common")},
    ),
    "nested_bracket": (
        ["world.countries"],
        {"code": "string key", "country_name": "string"},
        {"code": ("cca3", "countries.cca3"), "country_name": ("name", "countries.name['common']")},
    ),
    "array_first": (
        ["world.countries"],
        {"code": "string key", "capital_city": "string"},
        {"code": ("cca3", "countries.cca3"), "capital_city": ("capital", "element_at(countries.capital, 1)")},
    ),
    "one_row_per_array_item": (
        ["world.countries"],
        {"code": "string key", "neighbour": "string key"},
        {"code": ("cca3", "countries.cca3"), "neighbour": ("borders", "explode(countries.borders)")},
    ),
    "one_row_per_chosen_list": (
        ["world.countries"],
        {"code": "string key", "place": "int key", "neighbour": "string"},
        {"code": ("cca3", "countries.cca3"), "place": ("borders", "countries.borders_position"), "neighbour": ("borders", "countries.borders_item")},
    ),
}  # fmt: skip


ONE_ROW_PER = {"one_row_per_chosen_list": "countries.borders"}

# (parent key, child column): the same 50 people and 200 visits under each naming style
STYLES = [
    ("person_id", "person_id"), ("personId", "personId"), ("PersonID", "PersonID"), ("PERSNR", "PERSNR"),
    ("kundennummer", "kundennummer"), ("会員番号", "会員番号"), ("id", "person_id"),
]  # fmt: skip


def styles(g: Any) -> dict[str, Any]:
    """Whether the key and the link are found when only the naming style differs, with every key column
    already given the right meaning."""
    out = {}
    for i, (parent, child) in enumerate(STYLES):
        a, b = f"unseen.style{i}.people", f"unseen.style{i}.visits"
        profile_assets(g, [a, b])
        infer_meanings(g, [a, b])
        rows = g.store.select("gaia_table_keys", {"is_current": True})
        out[f"{child} -> {parent}"] = {
            "key": any(r["asset_id"] == a and r["kind"] == "primary" for r in rows),
            "link": any(r["asset_id"] == b and r["ref_asset"] == a for r in rows),
            "linked_to_another_schema": any(
                r["asset_id"] == b and r["kind"] == "foreign" and r["ref_asset"] != a for r in rows
            ),
        }
    return out


def types(g: Any) -> dict[str, Any]:
    out = {}
    for name in TYPES:
        aid = f"unseen.shapes.{name}"
        stats = profile_assets(g, [aid])
        rows = [json.loads(r["profile_json"]) for r in g.store.select("gaia_profiles", {"asset_id": aid})]
        seen = {
            r["column_name"]: {
                "type": r["data_type"][:60],
                "distinct": r["distinct_count"],
                "sensitive": r["sensitive"],
                "top": [v["value"] for v in r["top_values"][:1]],
            }
            for r in rows
            if r["column_name"] != "id"
        }
        out[name] = {"error": stats.errors[0][:260] if stats.errors else None, "columns": seen}
        if name == "map_col" or name.startswith("person_in"):
            infer_meanings(g, [aid])
            sent = [c for c in g.llm_backend.calls if c["context"].get("table") == aid]
            out[name]["name_sent_to_model"] = "Ann Bell" in json.dumps(sent)
            out[name]["meanings"] = [
                (r["column_name"], r["semantic_type"], r["pii"], r["confidence"], r["status"])
                for r in g.store.select("gaia_column_meanings", {"asset_id": aid, "is_current": True})
            ]
    return out


def mappings(g: Any, answers: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for name, (sources, columns, exprs) in MAPPINGS.items():
        lines = [
            f"  - {{ name: {c}, type: {t.split()[0]}, {'required: true, business_key: true, ' if ' key' in t else ''}description: '{c}' }}"
            for c, t in columns.items()
        ]
        rows = [f"one_row_per: {ONE_ROW_PER[name]}"] if name in ONE_ROW_PER else []
        text = "\n".join([f"target: {name}", "description: probe", *rows, "columns:", *lines])
        ids = [f"unseen.{s}" for s in sources]
        answers[name] = {c: (f"{ids[0]}.{col}", e) for c, (col, e) in exprs.items()}
        p = create_project(g, name, text, ids, "probe")
        job_propose(g, projects=[name])
        rows = g.store.select("gaia_mappings", {"project_id": p.project_id, "is_current": True})
        result: dict[str, Any] = {
            r["target_column"]: {
                "expr": r["transform_expr"],
                "status": r["status"],
                **{k: v for k, v in json.loads(r["validation_json"] or "{}").items() if k in ("compiled", "error", "null_rate")},
            }
            for r in rows
        }  # fmt: skip
        for r in rows:  # stand in for the reviewer's yes, to see what the build does with it
            g.store.update("gaia_mappings", {"status": "approved"}, {"mapping_id": r["mapping_id"], "is_current": True})  # fmt: skip
        stats = job_codegen(g, projects=[name])
        art = g.store.select("gaia_map_artifacts", {"project_id": p.project_id, "is_current": True})
        result["build"] = {
            "status": art[0]["validation_status"] if art else "none",
            "waiting": stats.waiting,
            "errors": [e[:200] for e in stats.errors],
        }
        if art:
            checks = json.loads(art[0]["validation_report_json"])["checks"]
            result["build"]["failed"] = {k: v for k, v in checks.items() if not v.get("ok")}
            result["build"]["rows"] = checks.get("row_count", {}).get("target_rows")
        out[name] = result
    return out


def main(data_dir: str, only: str = "") -> None:
    logging.basicConfig(level=logging.CRITICAL)
    data = Path(tempfile.mkdtemp(prefix="gaia_shapes_"))
    (data / "manifest.json").write_text('{"catalog": "unseen"}')
    for rel in ("museum/artwork", "tokyo/contacts", "epidemic/confirmed_global", "world/countries"):
        shutil.copytree(Path(data_dir) / f"{rel}.parquet", data / f"{rel}.parquet")
    from gaia.adapters.local.engine import get_spark

    for name, sql in TYPES.items():
        get_spark().sql(sql).coalesce(1).write.parquet(str(data / "shapes" / f"{name}.parquet"))
    for i, (parent, child) in enumerate(STYLES):
        folder = data / f"style{i}"
        get_spark().sql(f"SELECT id AS `{parent}`, id % 7 AS age FROM range(50)").coalesce(1).write.parquet(
            str(folder / "people.parquet")
        )
        get_spark().sql(f"SELECT id AS visit_no, id % 50 AS `{child}` FROM range(200)").coalesce(
            1
        ).write.parquet(str(folder / "visits.parquet"))
    answers: dict[str, Any] = {}

    def meanings(ctx: dict[str, Any]) -> dict[str, Any]:
        got = DEFAULT_RESPONDERS["column_meanings"](ctx)
        _, schema, table = ctx["table"].split(".")
        if schema.startswith("style"):
            key = STYLES[int(schema[5:])][0] if table == "people" else "visit_no"
            for c in got["columns"]:
                name = c["column_name"]
                kind = "identifier" if name == key else "quantity" if name == "age" else "foreign_key"
                c.update(semantic_type=kind, confidence=0.95, question_for_owner=None)
        return got

    def mapped(ctx: dict[str, Any]) -> dict[str, Any]:
        want = answers[ctx["target_entity"]]
        return {
            "target_entity": ctx["target_entity"],
            "mappings": [
                {
                    "target_column": c,
                    "source_refs": [ref],
                    "transform_type": "direct"
                    if not expr or re.fullmatch(r"\w+\.(\w+|`[^`]+`)", expr)
                    else "parse",
                    "transform_expr": expr or None,
                    "rationale": "probe",
                    "confidence": 0.95,
                }
                for c, (ref, expr) in want.items()
            ],
        }

    no_fix = {"mapping_fix": lambda ctx: {"target_entity": "", "mappings": []}}
    backend = FakeBackend(
        responders={**DEFAULT_RESPONDERS, "column_meanings": meanings, "mappings": mapped, **no_fix}
    )
    g = build_local(load_config(HERE / "gaia.local.yaml"), data, backend=backend)
    for module in ("core", "mapping"):
        job_setup(g, module)
    job_discover(g)
    long = g.collector.describe(AssetRef.parse("unseen.world.countries")).column("translations")
    out = {
        "naming_styles": styles(g),
        "types": types(g),
        "mappings": {} if only == "types" else mappings(g, answers),
        "long_nested_type_as_read": long.data_type[-60:] if long else None,
    }
    shutil.rmtree(data)
    print(json.dumps(out, indent=1, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main(*sys.argv[1:3])
