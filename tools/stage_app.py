"""Stage the review app for ``databricks bundle deploy``: build the wheel, copy it and gaia.yaml next to app.py,
and write requirements.txt. Run from the repo root: python tools/stage_app.py (or make app-stage)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "platforms" / "databricks" / "core" / "app"
CONFIG = ROOT / "platforms" / "databricks" / "config" / "gaia.yaml"
APP_DEPS = [
    "streamlit>=1.51",
    "pandas>=2",
    "databricks-sdk>=0.40",
    "databricks-sql-connector>=3.4",
    "openpyxl>=3.1",  # mapping document export (MIT)
]


def main() -> int:
    prebuilt = os.environ.get("GAIA_WHEEL", "")  # the compiled release wheel (D-156): the app gets no source
    if prebuilt:
        return _stage(Path(prebuilt))
    # A temp folder, not dist/: the job bundles install dist/*.whl, and pip would prefer this stamped wheel
    # over their fresh 0.1.0 one even when it is older.
    dist = Path(tempfile.mkdtemp(prefix="gaia-app-wheel-"))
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
    try:
        return _stage(wheels[0])
    finally:
        shutil.rmtree(dist, ignore_errors=True)


def _stage(wheel: Path) -> int:
    if not wheel.is_file():
        raise SystemExit(f"GAIA_WHEEL {wheel} doesn't exist")
    for old in APP.glob("gaia-*.whl"):
        old.unlink()
    shutil.copy2(wheel, APP / wheel.name)
    wheels = [wheel]
    shutil.copy2(CONFIG, APP / "gaia.yaml")
    from gaia.ui.theme import config_toml

    (APP / ".streamlit").mkdir(exist_ok=True)
    (APP / ".streamlit" / "config.toml").write_text(config_toml())
    (APP / "requirements.txt").write_text("\n".join([f"./{wheels[0].name}", *APP_DEPS]) + "\n")
    print(f"staged {wheels[0].name} and gaia.yaml in {APP.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
