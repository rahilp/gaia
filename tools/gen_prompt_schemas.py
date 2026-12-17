"""Write ``llm/prompts/<purpose>.v<N>.schema.json`` from the pydantic output models.

Run: python tools/gen_prompt_schemas.py [--check]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gaia.llm.templates import PROMPTS_DIR, REGISTRY, schema_for


def main() -> int:
    check = "--check" in sys.argv
    stale = []
    for purpose, (version, _model) in REGISTRY.items():
        path = PROMPTS_DIR / f"{purpose}.v{version}.schema.json"
        text = json.dumps(schema_for(purpose), indent=2, sort_keys=True) + "\n"
        if check:
            if not path.exists() or path.read_text() != text:
                stale.append(path.name)
        else:
            path.write_text(text)
    if stale:
        print("stale prompt schemas:", ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
