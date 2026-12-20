"""Generate SQLite migrations from the Databricks ones (types and ALTER syntax differ).

Run: python tools/gen_sqlite_migrations.py [--check]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src" / "gaia" / "migrations"
TYPE_MAP = {
    "STRING": "TEXT",
    "TIMESTAMP": "TEXT",
    "BOOLEAN": "INTEGER",
    "BIGINT": "INTEGER",
    "INT": "INTEGER",
    "DOUBLE": "REAL",
}
_TYPE_RE = re.compile(r"\b(" + "|".join(TYPE_MAP) + r")\b")
_ADD_COLS_RE = re.compile(r"ALTER TABLE (\S+) ADD COLUMNS \(([^)]*)\);", re.IGNORECASE | re.DOTALL)
# Dialect-only blocks (D-102): Databricks-only SQL is dropped; SQLite-only SQL sits commented out in the
# Databricks file (its runner skips `--` lines) and is uncommented here.
_DBX_ONLY = re.compile(r"^-- databricks-only\n.*?^-- end databricks-only\n", re.M | re.S)
_SQLITE_ONLY = re.compile(r"^-- sqlite-only\n(.*?)^-- end sqlite-only\n", re.M | re.S)


def translate(sql: str) -> str:
    def add_cols(m: re.Match[str]) -> str:
        table, cols = m.group(1), m.group(2)
        parts = [c.strip() for c in cols.split(",") if c.strip()]
        return "\n".join(f"ALTER TABLE {table} ADD COLUMN {p};" for p in parts)

    sql = _DBX_ONLY.sub("", sql)
    sql = _SQLITE_ONLY.sub(lambda m: re.sub(r"^-- ?", "", m.group(1), flags=re.M), sql)
    sql = _ADD_COLS_RE.sub(add_cols, sql)
    sql = sql.replace("${catalog}.${schema}.", "")
    return _TYPE_RE.sub(lambda m: TYPE_MAP[m.group(1)], sql)


def main() -> int:
    check = "--check" in sys.argv
    stale = []
    for src in sorted((ROOT / "databricks").rglob("*.sql")):
        rel = src.relative_to(ROOT / "databricks")
        dst = ROOT / "sqlite" / rel
        out = (
            "-- GENERATED from databricks/"
            + str(rel)
            + " by tools/gen_sqlite_migrations.py\n"
            + translate(src.read_text())
        )
        if check:
            if not dst.exists() or dst.read_text() != out:
                stale.append(str(rel))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(out)
    if stale:
        print("stale sqlite migrations:", ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
