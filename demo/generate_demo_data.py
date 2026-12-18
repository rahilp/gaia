"""Generate the "Crunchy Fit" demo dataset locally (spec Section 15).

The generator lives in the ``gaia`` package (``gaia.demo.generator``) so the dev-only Databricks loader
can use it from the wheel. This script keeps the old command and import path working.

Usage: python demo/generate_demo_data.py --out demo/data [--as-of 2026-12-17] [--seed 42]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gaia.demo.generator import *  # noqa: F403
from gaia.demo.generator import main

if __name__ == "__main__":
    main()
