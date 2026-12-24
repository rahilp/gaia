"""Error text without data values (D-121).

Platform and validation errors quote the values that failed (``CAST_INVALID_INPUT: 'John Smith'``, pydantic's
``input_value=...``). Error text is stored (runs, AI calls, items) and shown, so values are replaced first.
Backticked identifiers and traceback file lines are kept: they name code, not data.
"""

from __future__ import annotations

import re

from pydantic import ValidationError

from gaia.domain.sensitivity import SENSITIVE_VALUE_PATTERNS

_TRACE = re.compile(r'File "[^"\n]*", line \d+')
_INPUT_VALUE = re.compile(r"input_value=.*?(?=, input_type=|\]|$)", re.DOTALL)
_QUOTED = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"")
_SQL_TYPE = re.compile(  # Spark quotes type names: "STRING", "DECIMAL(10,2)"
    r'^"(?:STRING|INT|INTEGER|BIGINT|SMALLINT|TINYINT|DOUBLE|FLOAT|DECIMAL|DATE|TIMESTAMP|TIMESTAMP_NTZ|BOOLEAN'
    r'|BINARY|VOID|ARRAY|MAP|STRUCT|INTERVAL|VARIANT)(?:\(\d+(?:,\s*\d+)?\))?"$'
)
_LONG_NUMBER = re.compile(r"(?<![\w-])\d{6,}(?![\w-])")
_PLACEHOLDER = "\x00{}\x00"


def scrub_error(e: BaseException | str | None, limit: int | None = None) -> str:
    if e is None:
        return ""
    text = str(e) if not isinstance(e, str) else e
    kept: list[str] = []

    def protect(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return _PLACEHOLDER.format(len(kept) - 1)

    text = _TRACE.sub(protect, text)
    text = _INPUT_VALUE.sub("input_value=<value>", text)
    text = _QUOTED.sub(lambda m: m.group(0) if _SQL_TYPE.match(m.group(0)) else "'<value>'", text)
    for p in SENSITIVE_VALUE_PATTERNS.values():
        text = p.sub("<value>", text)
    text = _LONG_NUMBER.sub("<n>", text)
    text = re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], text)
    return text[:limit] if limit is not None else text


_REFUSED = re.compile(r"PERMISSION_DENIED|INSUFFICIENT_PERMISSIONS|INSUFFICIENT_PRIVILEGES")


def no_access(e: BaseException | str | None) -> str | None:
    """What to do when Databricks refuses a read, instead of its own text. None for any other error (D-226)."""
    if not _REFUSED.search(str(e or "")):
        return None
    return (
        "Gaia has no access to a table or schema this needs. An admin finds the script that gives access in "
        "Settings, Grants. Then try again."
    )


def plain_error(e: BaseException | str | None) -> str:
    """``scrub_error`` for people: a pydantic error reads as what is wrong with each field, without the model's
    name, error codes or a link to pydantic's website."""
    if not isinstance(e, ValidationError):
        return scrub_error(e)
    out = []
    for err in e.errors(include_url=False, include_input=False):
        if err["type"] == "value_error":  # our own validators already say it in words
            msg = err["msg"].removeprefix("Value error, ")
        else:
            where = " ".join(str(p) for p in err["loc"] if not isinstance(p, int)).replace("_", " ")
            msg = f"{where}: {err['msg']}" if where else err["msg"]
        out.append(msg[:1].upper() + msg[1:].rstrip(".") + ".")
    return scrub_error(" ".join(dict.fromkeys(out)))


_CODE_LITERAL = re.compile(r"'(?:[^'\\\n]|\\.|'')*'|\"(?:[^\"\\\n]|\\.)*\"")


def redact_code_literals(code: str) -> str:
    """Generated code with its quoted values (CODE_MAP CASE lists, accepted-values IN lists) replaced, for
    people who may not see customer values (D-125). Structure, names and numbers stay."""
    return _CODE_LITERAL.sub(lambda m: m.group(0)[0] + "<value>" + m.group(0)[0], code or "")


def has_code_literals(code: str) -> bool:
    return bool(_CODE_LITERAL.search(code or ""))
