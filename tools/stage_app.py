"""Stage the review app for ``databricks bundle deploy``: build the wheel, copy it and gaia.yaml next to app.py,
and write requirements.txt. Run from the repo root: python tools/stage_app.py (or make app-stage)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "platforms" / "databricks" / "core" / "app"
CONFIG = ROOT / "platforms" / "databricks" / "config" / "gaia.yaml"
APP_DEPS = [
    "streamlit>=1.38",
    "pandas>=2",
    "databricks-sdk>=0.40",
    "databricks-sql-connector>=3.4",
    "openpyxl>=3.1",  # mapping document export (MIT)
]


def main() -> int:
    dist = ROOT / "dist"
    if dist.exists():
        shutil.rmtree(dist)
    if shutil.which("uv"):
        cmd = ["uv", "build", "--wheel", "-o", str(dist), str(ROOT)]
    else:
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(dist), str(ROOT)]
    # Each staged build gets its own local version (0.1.0+b<timestamp>). With a fixed version the app's
    # environment sees GAIA as already installed and keeps serving the old code after a redeploy.
    pyproject = ROOT / "pyproject.toml"
    original = pyproject.read_text()
    base = next(ln.split('"')[1] for ln in original.splitlines() if ln.startswith("version = "))
    stamped = original.replace(
        f'version = "{base}"', f'version = "{base}+b{time.strftime("%Y%m%d%H%M%S")}"', 1
    )
    try:
        pyproject.write_text(stamped)
        subprocess.run(cmd, check=True)
    finally:
        pyproject.write_text(original)
    wheels = sorted(dist.glob("gaia-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected one gaia wheel in dist/, found {wheels}")
    for old in APP.glob("gaia-*.whl"):
        old.unlink()
    shutil.copy2(wheels[0], APP / wheels[0].name)
    shutil.copy2(CONFIG, APP / "gaia.yaml")
    from gaia.ui.theme import config_toml

    (APP / ".streamlit").mkdir(exist_ok=True)
    (APP / ".streamlit" / "config.toml").write_text(config_toml())
    (APP / "requirements.txt").write_text("\n".join([f"./{wheels[0].name}", *APP_DEPS]) + "\n")
    print(f"staged {wheels[0].name} and gaia.yaml in {APP.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
