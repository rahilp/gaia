"""Error text without data values (D-121).

Platform and validation errors quote the values that failed (``CAST_INVALID_INPUT: 'John Smith'``, pydantic's
``input_value=...``). Error text is stored (runs, AI calls, items) and shown, so values are replaced first.
Backticked identifiers and traceback file lines are kept: they name code, not data. So are the names in a refusal
(who may not do what, on which schema): without them nobody can tell which permission is missing.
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
# "Gaia's jobs": an apostrophe inside a word opens no quote. Two letters before it, so b'..' and r'..' still do.
_APOSTROPHE = re.compile(r"(?<=[A-Za-z]{2})'(?:s|t|re|ve|ll|d|m)\b(?!')")
_LONG_NUMBER = re.compile(r"(?<![\w-])\d{6,}(?![\w-])")
_REFUSED = re.compile(r"PERMISSION_DENIED|INSUFFICIENT_PERMISSIONS|INSUFFICIENT_PRIVILEGES")
# Only in a refusal, only where Databricks puts a name, and only what can be one: no spaces or other text on a schema
_REFUSED_NAMES = re.compile(
    r"\b(?:Service principal|Principal|User|Group) (?:'[^'\n]{1,200}'|\"[^\"\n]{1,200}\"|[^\s'\"<>]+@[^\s'\"<>]+)"
    r"(?= (?:does not have|doesn't have|is not|lacks|cannot)\b)"
    r"|\bon (?:Catalog|Schema|Table|View|Materialized View|Streaming Table|Volume|Function|Metastore|Connection"
    r"|External Location|Storage Credential|Warehouse|Endpoint) (?:'[\w.$`-]{1,300}'|\"[\w.$`-]{1,300}\")",
    re.IGNORECASE,
)
_WHO_SIGNED_IN = re.compile(r"\bgroup lookup failed for \S+@\S+(?=: )")  # Gaia's own words (ui/session.py)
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
    text = _WHO_SIGNED_IN.sub(protect, text)
    if _REFUSED.search(text):
        text = _REFUSED_NAMES.sub(protect, text)
    text = _INPUT_VALUE.sub("input_value=<value>", text)
    text = _APOSTROPHE.sub(protect, text)
    text = _QUOTED.sub(lambda m: m.group(0) if _SQL_TYPE.match(m.group(0)) else "'<value>'", text)
    for p in SENSITIVE_VALUE_PATTERNS.values():
        text = p.sub("<value>", text)
    text = _LONG_NUMBER.sub("<n>", text)
    text = re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], text)
    return text[:limit] if limit is not None else text


# What Spark and Databricks put around what went wrong: its code, how to look it up, where in the SQL Gaia wrote
_ERROR_CODE = re.compile(r"^\s*(?:\w+(?:Error|Exception):\s*)?\[[A-Z][A-Z0-9_.]+\]\s*")
_ERROR_TAIL = re.compile(
    r"\s*(?:Verify the spelling and correctness|Search path:|JVM stacktrace:|To tolerate the error|SQLSTATE:|;?\s*line \d+,? pos \d+).*",
    re.S,
)

_MAKE_SCHEMA = (  # Gaia never makes a schema for what it writes, so its error alone is a dead end (D-264)
    "If Gaia should write there, an admin runs the script in Settings, Grants, which makes the schema. "
    "Then try again."
)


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
    name, error codes or a link to pydantic's website. One from Spark keeps the sentence that says what is wrong
    and loses its code, search path, position and stack trace (D-227)."""
    if not isinstance(e, ValidationError):
        whole = scrub_error(e)  # before anything is cut, so no quote loses its other end
        said = _ERROR_TAIL.sub("", _ERROR_CODE.sub("", whole)).strip() or whole
        return f"{said} {_MAKE_SCHEMA}" if "SCHEMA_NOT_FOUND" in whole and _MAKE_SCHEMA not in said else said
    out = []
    for err in e.errors(include_url=False, include_input=False):
        if err["type"] == "value_error":  # our own validators already say it in words
            msg = err["msg"].removeprefix("Value error, ")
        else:
            where = " ".join(str(p) for p in err["loc"] if not isinstance(p, int)).replace("_", " ")
            msg = f"{where}: {err['msg']}" if where else err["msg"]
        out.append(msg[:1].upper() + msg[1:].rstrip(".") + ".")
    return scrub_error(" ".join(dict.fromkeys(out)))


_RAISED = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception): ", re.M)


def error_of_trace(trace: str) -> str:
    """What went wrong, for people, from the traceback a failed run keeps: the last error's own words. Its last
    line alone can be Spark's advice instead ("To tolerate the error on drop use ...")."""
    raised = list(_RAISED.finditer(trace))
    if raised:
        return plain_error(trace[raised[-1].end() :])
    return plain_error("".join(trace.strip().splitlines()[-1:]))


_CODE_LITERAL = re.compile(r"'(?:[^'\\\n]|\\.|'')*'|\"(?:[^\"\\\n]|\\.)*\"")


_SAID_QUOTED = re.compile(r"(?<!\w)(['\"])(.+?)\1(?!\w)")


def readable_question(said: str, *own: str) -> str:
    """A model's question to a person, as a sentence. What it quotes from ``own`` (what this person typed, the names
    of the columns) stays readable: in plain quotes it looks like a data value, which errors never show. Any other
    quote can be a value of the data, so it is said to be hidden."""
    known = {w.lower() for text in own for w in re.findall(r"\w+", text)}

    def one(m: re.Match[str]) -> str:
        words = {w.lower() for w in re.findall(r"\w+", m[2])}
        personal = any(p.search(m[2]) for p in SENSITIVE_VALUE_PATTERNS.values())
        return f"“{m[2]}”" if words and words <= known and not personal else "(a value Gaia hides here)"

    return _SAID_QUOTED.sub(one, said)


def redact_code_literals(code: str) -> str:
    """Generated code with its quoted values (CODE_MAP CASE lists, accepted-values IN lists) replaced, for
    people who may not see customer values (D-125). Structure, names and numbers stay."""
    return _CODE_LITERAL.sub(lambda m: m.group(0)[0] + "<value>" + m.group(0)[0], code or "")


def has_code_literals(code: str) -> bool:
    return bool(_CODE_LITERAL.search(code or ""))
