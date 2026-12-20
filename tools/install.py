"""Install or upgrade GAIA in a customer's Databricks workspace with one command (D-153).

  .venv/bin/python tools/install.py --answers gaia-install.yaml     (or: make install ANSWERS=...)

See docs/INSTALL_DATABRICKS.md. The logic lives in src/gaia/install.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gaia.install.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
