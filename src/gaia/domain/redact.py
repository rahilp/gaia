"""Customer values out of audit views and audit files (D-145).

The Audit screen, its downloads, ``gaia audit export`` and the evidence pack show who did what to which item,
never the data: one rule for every viewer, admins included, so everything they export is
``includes_values=False``. Sample-bearing keys are withheld at any depth, quoted literals in code are replaced,
and JSON held in text columns (before/after, parameters, fixes) is parsed and walked the same way.
"""

from __future__ import annotations

import json
from typing import Any

from gaia.domain.scrub import redact_code_literals

# Keys whose values are customer data (samples, profiles, code lists). A superset of items._SAMPLE_KEYS,
# items._NOT_AUDITED and the review page's raw value columns (tests keep it so).
VALUE_KEYS = frozenset(
    {
        "samples",
        "samples_json",
        "failing_rows",
        "top_values",
        "examples",
        "dryrun_samples_json",
        "variants_json",
        "evidence_json",
        "alternatives_json",
        "files_json",
        "diff_text",
        "accepted_values",
        "values",
        "codes",
        "min",
        "max",
        "quantiles",
        "precedence_examples",
        "filter_evidence",
        "platform_value",
        "gaia_value",
        "profile_json",
        "sample",
        # corrections (D-207): loaded and corrected values
        "preview",
        "preview_json",
        "leftover",
        "map",
    }
)
# Text columns that hold JSON: parsed and walked.
JSON_KEYS = frozenset(
    {"before_json", "after_json", "params_json", "fix_json", "detail_json", "manifest_json"}
)
CODE_SUFFIXES = ("sql", "expr", "expression", "filter", "code", "definition")


def _withheld(v: Any) -> str:
    if isinstance(v, list | tuple):
        return f"<{len(v)} values withheld>"
    if isinstance(v, str) and v.strip().startswith("["):
        try:
            parsed = json.loads(v)
        except ValueError:
            return "<withheld>"
        if isinstance(parsed, list):
            return f"<{len(parsed)} values withheld>"
    return "<withheld>"


def _is_code(key: str) -> bool:
    k = key.lower()
    return k == "params_json" or k.endswith(CODE_SUFFIXES)


def strip_values(obj: Any, *, key: str | None = None, code: bool = False) -> Any:
    """``obj`` with customer values withheld. Dicts and lists are copied; other values returned as is.
    ``code``: every string below is code (rule parameters), so its quoted literals are replaced."""
    k = (key or "").lower()
    if isinstance(obj, str) and k in JSON_KEYS:
        try:
            parsed = json.loads(obj)
        except ValueError:
            return redact_code_literals(obj)
        return strip_values(parsed, key=k.removesuffix("_json"), code=code or _is_code(k))
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for kk, v in obj.items():
            name = str(kk)
            if name.lower() in VALUE_KEYS and v not in (None, "", [], {}):
                out[name] = _withheld(v)
            else:
                out[name] = strip_values(v, key=name, code=code)
        return out
    if isinstance(obj, list | tuple):
        return [strip_values(x, key=key, code=code) for x in obj]
    if isinstance(obj, str) and (code or (k and _is_code(k))):
        return redact_code_literals(obj)
    return obj


def has_value(obj: Any, sentinel: str) -> bool:
    """Whether ``sentinel`` appears anywhere in ``obj`` (tests)."""
    return sentinel in json.dumps(obj, default=str)
