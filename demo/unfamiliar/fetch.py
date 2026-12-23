"""Download the public datasets Gaia has never seen and write them the way Databricks would land them.

Usage: python demo/unfamiliar/fetch.py OUT_DIR     (needs the network; about 90 MB; nothing is committed)

Every table is read with Spark's own CSV and JSON type inference and otherwise left alone: no renames, no
cleaning, no comments. Names, blanks written as "NA", and nested JSON are exactly what the publisher ships.
Sources and licenses are in README.md.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src")]

RAW = "https://raw.githubusercontent.com"
CATALOG = "unseen"
FILES = {
    **{f"baseball/{t.lower()}.csv": f"cbwinslow/baseballdatabank/master/core/{t}.csv" for t in ("People", "Teams", "Batting", "Pitching")},
    **{f"flights/{t}.csv": f"tidyverse/nycflights13/main/data-raw/{t}.csv" for t in ("airlines", "airports", "planes", "weather")},
    "museum/artist.csv": "tategallery/collection/master/artist_data.csv",
    "museum/artwork.csv": "tategallery/collection/master/artwork_data.csv",
    "epidemic/confirmed_global.csv": "CSSEGISandData/COVID-19/master/csse_covid_19_data/csse_covid_19_time_series/time_series_covid19_confirmed_global.csv",
    "energy/owid_energy.csv": "owid/energy-data/master/owid-energy-data.csv",
    "italia/regioni.csv": "pcm-dpc/COVID-19/master/dati-regioni/dpc-covid19-ita-regioni.csv",
    "routes/routes.dat": "jpatokal/openflights/master/data/routes.dat",
    "routes/airports.dat": "jpatokal/openflights/master/data/airports.dat",
    "routes/airlines.dat": "jpatokal/openflights/master/data/airlines.dat",
    "world/countries.json": "mledoze/countries/master/countries.json",
    "tokyo/data.json": "tokyo-metropolitan-gov/covid19/development/data/data.json",
}  # fmt: skip
CVES = [f"CVEProject/cvelistV5/main/cves/2024/0xxx/CVE-2024-{i:04d}.json" for i in range(1, 121)]
PYPI = {"nycflights13": "0.0.3", "statsmodels": None}


def _get(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            return bytes(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _pypi(name: str, version: str | None, suffix: str) -> bytes:
    meta = json.loads(_get(f"https://pypi.org/pypi/{name}/json") or b"{}")
    files = meta["releases"][version or meta["info"]["version"]]
    url = next(f["url"] for f in files if f["filename"].endswith(suffix))
    return _get(url) or b""


def download(raw: Path) -> None:
    def one(item: tuple[str, str]) -> None:
        path = raw / item[0]
        if not path.exists():
            body = _get(f"{RAW}/{item[1]}")
            if body is None:
                raise SystemExit(f"{item[1]} has moved")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(one, FILES.items()))
        if not (raw / "security/cve.json").exists():
            found = [b for b in pool.map(lambda p: _get(f"{RAW}/{p}"), CVES) if b]
            (raw / "security").mkdir(parents=True, exist_ok=True)
            (raw / "security/cve.json").write_text("\n".join(json.dumps(json.loads(b)) for b in found))
    if not (raw / "flights/flights.csv").exists():
        import tarfile

        with tarfile.open(fileobj=io.BytesIO(_pypi("nycflights13", PYPI["nycflights13"], ".tar.gz"))) as t:
            member = t.extractfile("nycflights13-0.0.3/nycflights13/data/flights.csv.zip")
            assert member is not None
            with zipfile.ZipFile(io.BytesIO(member.read())) as z:
                csv = next(n for n in z.namelist() if n.endswith("flights.csv") and "__MACOSX" not in n)
                (raw / "flights/flights.csv").write_bytes(z.read(csv))
    if not (raw / "health/randhie.csv").exists():
        wheel = _pypi("statsmodels", None, "x86_64.whl")
        with zipfile.ZipFile(io.BytesIO(wheel)) as z:
            (raw / "health").mkdir(parents=True, exist_ok=True)
            (raw / "health/randhie.csv").write_bytes(z.read("statsmodels/datasets/randhie/src/randhie.csv"))


def land(raw: Path, out: Path) -> dict[str, Any]:
    from gaia.adapters.local.engine import get_spark

    spark = get_spark()

    def save(df: Any, name: str) -> None:
        path = out / f"{name}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        df.coalesce(1).write.mode("overwrite").parquet(str(path))

    for rel in [*FILES, "flights/flights.csv", "health/randhie.csv"]:
        name, ext = rel.rsplit(".", 1)
        if ext == "json":
            continue
        header = ext == "csv"  # the .dat files have no header row: Spark calls their columns _c0, _c1, ...
        save(
            spark.read.csv(str(raw / rel), header=header, inferSchema=True, multiLine=True, escape='"'), name
        )
    save(spark.read.json(str(raw / "world/countries.json"), multiLine=True), "world/countries")
    save(spark.read.json(str(raw / "security/cve.json")), "security/cve_records")
    tokyo = json.loads((raw / "tokyo/data.json").read_text())
    for table, key in (("contacts", "contacts"), ("querents", "querents")):
        lines = [json.dumps(r, ensure_ascii=False) for r in tokyo[key]["data"]]
        save(spark.read.json(spark.sparkContext.parallelize(lines)), f"tokyo/{table}")
    manifest = {"catalog": CATALOG}
    (out / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def main(out_dir: str) -> None:
    out = Path(out_dir)
    raw = out / "_raw"  # a leading underscore: not a schema to the local engine
    raw.mkdir(parents=True, exist_ok=True)
    download(raw)
    land(raw, out)


if __name__ == "__main__":
    main(sys.argv[1])
