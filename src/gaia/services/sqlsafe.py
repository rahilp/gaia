"""What GAIA refuses inside SQL it did not write itself.

Model drafts and typed expressions run on real data before anyone approves them, as the app's or the job's own
identity. So every check of such SQL goes through here: one statement only, no function but the built-in ones
that only compute on their arguments (``sql_builtins``), and, for a whole query, no table but the one the rule
is about. A function someone created in the workspace can run any code, so it is refused unless ``gaia.yaml``
names it (``sql.extra_functions``). Callers run the SQL that ``render`` returns, never the text they were
given: comments are gone and what runs is exactly what was checked.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

import sqlglot
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

from gaia.services.sql_builtins import BUILTINS

# Built-in functions that do more than compute on their arguments: they read secrets, call a model or a URL,
# run JVM code, read or write files, streams, logs or another system, resolve a name at run time, or stop the
# statement. None is in ``BUILTINS``; they are named here for a clearer message, and so that nothing in
# gaia.yaml can allow them. Lower case, as written in SQL.
_DENIED = """
    secret try_secret list_secrets reflect try_reflect java_method http_request remote_query vector_search
    read_files read_kafka read_kinesis read_pubsub read_pulsar read_sqs read_state_metadata read_statestore
    read_streaming_checkpoint cloud_files cloud_files_state copy_file try_copy_file create_file to_file
    try_to_file list_files parquet_metadata parquet_page_metadata table_files table_changes
    table_changes_by_path event_log python_worker_logs export_to_ossie ingestion_describe_table
    ingestion_list_catalogs ingestion_list_schemas ingestion_list_tables ingestion_read_data from_avro to_avro
    schema_of_avro from_protobuf to_protobuf identifier raise_error assert_true
"""
DENIED_FUNCTIONS = frozenset(_DENIED.split())
DENIED_PREFIXES = ("ai_",)  # ai_query, ai_gen, ai_classify ...: they spend the model budget and send data out
# What Spark's parser reads as syntax when it is written in full, so no function is looked up by these names.
_UNITS = "YEAR|QUARTER|MONTH|WEEK|DAY|DAYOFYEAR|HOUR|MINUTE|SECOND|MILLISECOND|MICROSECOND"
_TIMESTAMP_MATH = re.compile(rf"^TIMESTAMP(?:ADD|DIFF)\((?:{_UNITS})\s*,", re.IGNORECASE)
_UNIT = re.compile(rf"(?:{_UNITS})\Z", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z_]\w*\Z")
_NAMES = frozenset({TokenType.VAR, TokenType.IDENTIFIER})
_TEXT = frozenset(
    {
        TokenType.STRING,
        TokenType.RAW_STRING,
        TokenType.HEX_STRING,
        TokenType.BIT_STRING,
        TokenType.BYTE_STRING,
        TokenType.NATIONAL_STRING,
        TokenType.IDENTIFIER,
    }
)
# After one of these a value has ended, and Spark never starts a call there: a word before "(" is then part
# of the syntax (OVER, THEN, ELSE, FROM, FOR, ON ...). Anywhere else Spark reads word( as a call to a function
# of that name, whatever the word: SELECT, INTERVAL and DISTINCT too.
_ENDS_A_VALUE = (
    _NAMES
    | _TEXT
    | {
        TokenType.R_PAREN,
        TokenType.R_BRACKET,
        TokenType.NUMBER,
        TokenType.END,
        TokenType.NULL,
        TokenType.TRUE,
        TokenType.FALSE,
    }
)
_JOIN_KINDS = frozenset(
    {
        TokenType.LEFT,
        TokenType.RIGHT,
        TokenType.FULL,
        TokenType.INNER,
        TokenType.OUTER,
        TokenType.CROSS,
        TokenType.SEMI,
        TokenType.ANTI,
        TokenType.NATURAL,
    }
)
_SET_WORDS = frozenset({TokenType.UNION, TokenType.EXCEPT, TokenType.INTERSECT})
# The few places where Spark reads a word before "(" as syntax although no value came before it: the word,
# and what stands right before it. The second set is for a whole query only.
_SYNTAX: dict[str, frozenset[TokenType]] = {
    "distinct": frozenset({TokenType.L_PAREN}),  # COUNT(DISTINCT (a))
    "from": frozenset({TokenType.DISTINCT}),  # a IS DISTINCT FROM (b)
    "all": frozenset({TokenType.LIKE, TokenType.ILIKE}),  # a LIKE ALL ('x%', '%y')
}
_QUERY_SYNTAX: dict[str, frozenset[TokenType | None]] = {
    "select": frozenset({None, TokenType.L_PAREN, TokenType.ALL, TokenType.DISTINCT, *_SET_WORDS}),
    "distinct": frozenset({TokenType.SELECT, TokenType.L_PAREN}),
    "all": frozenset({TokenType.SELECT, *_SET_WORDS}),
    "from": frozenset({TokenType.DISTINCT, TokenType.STAR}),  # SELECT * FROM (SELECT ...)
    "join": frozenset(_JOIN_KINDS),
    "rollup": frozenset({TokenType.GROUP_BY}),
    "cube": frozenset({TokenType.GROUP_BY}),
}

# GAIA's own references inside a mapping expression, and how each is written. They are not functions: the
# mapping code replaces RULE('id') with an approved business rule and CODE_MAP('id', value) with an approved
# code table before anything runs, and it reads them only in this form. So they pass only where the caller
# says it replaces them (``refs``); anywhere else Spark would look for a function of that name.
REFERENCES = {"rule": "RULE('rule-id')", "code_map": "CODE_MAP('code-table', value)"}
RULE_REFS = ("rule",)  # a row filter
MAPPING_REFS = ("rule", "code_map")  # a column's expression
_REF_ARGS = {"rule": 1, "code_map": 2}
_REF_NAME = re.compile(r"[^'\\]+\Z")

_extra: frozenset[str] = frozenset()


def allow_functions(names: Iterable[str]) -> None:
    """Set the functions ``gaia.yaml`` allows besides the built-in ones (``sql.extra_functions``): a built-in
    by its name, or a function of the customer's own by its full name, ``catalog.schema.function``. It
    replaces what was set before; ``Gaia`` calls it with its config."""
    global _extra
    _extra = frozenset(str(n).replace("`", "").strip().lower() for n in names if str(n).strip())


def _classes(*names: str) -> tuple[type, ...]:
    return tuple(c for c in (getattr(exp, n, None) for n in names) if isinstance(c, type))


# Anything that is a statement rather than a value.
_STATEMENTS = _classes(
    "DDL",
    "DML",
    "Drop",
    "Command",
    "Alter",
    "Set",
    "Use",
    "TruncateTable",
    "Describe",
    "Show",
    "Transaction",
    "Commit",
    "Rollback",
    "Grant",
    "Revoke",
    "Cache",
    "Uncache",
    "Refresh",
    "LoadData",
    "Analyze",
    "Comment",
    "Pragma",
    "Kill",
    "Execute",
    "Declare",
    "Into",
)
# In a single expression a query or a table reference is never needed.
_QUERIES = _classes("Query", "Table", "Values")
_EMPTY = _classes("Semicolon")  # what a trailing "; -- note" parses to
_CALL = re.compile(r"^([A-Za-z_]\w*)\s*\(")
# What one value expression is made of. The parser can build far more (a clause, a parameter, a script to
# run), and text that is one expression to it is put inside a SELECT, where it must still be one value:
# TRANSFORM(a) USING 'command' parses as one expression and makes Spark run the command. So every part of
# the tree must be one of these, whatever the text looked like.
_VALUE = _classes(
    "Func",
    "Binary",
    "Unary",
    "Predicate",
    "Column",
    "Identifier",
    "Literal",
    "Null",
    "Boolean",
    "Var",
    "Star",
    "HexString",
    "RawString",
    "BitString",
    "ByteString",
    "National",
    "Bracket",
    "Tuple",
    "Interval",
    "IntervalSpan",
    "DataType",
    "DataTypeParam",
    "ColumnDef",
    "Window",
    "WindowSpec",
    "Order",
    "Ordered",
    "Filter",
    "Where",
    "Distinct",
    "IgnoreNulls",
    "RespectNulls",
    "WithinGroup",
    "Lambda",
    "Alias",
    "AtTimeZone",
    "FromTimeZone",
    "JSONPath",
    "JSONPathPart",
)
# Parts of a value that are not a value alone.
_NOT_ALONE = _classes(
    "Alias",
    "Lambda",
    "Order",
    "Ordered",
    "Where",
    "Distinct",
    "WindowSpec",
    "DataType",
    "DataTypeParam",
    "ColumnDef",
    "Var",
    "Identifier",
    "IntervalSpan",
    "Kwarg",
    "PropertyEQ",
    "JSONPath",
    "JSONPathPart",
)
# What a rule's query is made of besides values, and for each the only parts that may be filled in. A
# hint, a sample, a pivot, another table's version or anything the parser adds later is not on the list.
_QUERY_PARTS: dict[str, str] = {
    "Select": "with_ expressions distinct from_ laterals joins where group having qualify windows order limit offset",
    "Subquery": "this alias",
    "Union": "this expression distinct",
    "Except": "this expression distinct",
    "Intersect": "this expression distinct",
    "With": "expressions",
    "CTE": "this alias",
    "From": "this",
    "Join": "this on side kind using",
    "Table": "this db catalog alias version laterals joins",
    "TableAlias": "this columns",
    "Lateral": "this view outer alias",
    "Version": "this kind expression",
    "Where": "this",
    "Group": "expressions grouping_sets cube rollup all",
    "Rollup": "expressions",
    "Cube": "expressions",
    "GroupingSets": "expressions",
    "Having": "this",
    "Qualify": "this",
    "Order": "this expressions",
    "Ordered": "this desc nulls_first",
    "Limit": "this expression",
    "Offset": "this expression",
    "Distinct": "expressions",
}
_QUERY = _classes(*_QUERY_PARTS)
_PARTS = {c: frozenset(_QUERY_PARTS[c.__name__].split()) for c in _QUERY}
_SOURCES = _classes("Table", "Subquery")  # what FROM and JOIN may read
# Plain words for what is refused most often; anything else is named as the parser names it.
_PLAIN = {
    "QueryTransform": "TRANSFORM ... USING, which runs a script",
    "Parameter": "a parameter such as @name",
    "Placeholder": "a parameter such as :name or ?",
    "SessionParameter": "a session parameter",
    "Hint": "a hint",
    "hint": "a hint",
    "hints": "a hint",
    "Pivot": "PIVOT",
    "pivots": "PIVOT",
    "TableSample": "TABLESAMPLE",
    "sample": "TABLESAMPLE",
    "Values": "VALUES",
    "into": "INTO",
    "locks": "FOR UPDATE",
    "cluster": "CLUSTER BY",
    "distribute": "DISTRIBUTE BY",
    "sort": "SORT BY",
    "recursive": "WITH RECURSIVE",
    "method": "NATURAL JOIN",
}


class UnsafeSQL(ValueError):
    """SQL GAIA won't run: more than one statement, or something that reaches outside the data."""


def parse_one(sql: str, *, dialect: str = "spark") -> exp.Expr:
    """The one statement in ``sql``. ``sqlglot.parse_one`` returns the first of several and drops the rest,
    which would then be checked but not what runs."""
    if "${" in sql:
        # Spark replaces ${env:NAME}, ${system:name} and ${a.setting} in the text of a statement with the
        # value, before it reads the SQL and also inside a string.
        raise UnsafeSQL(
            "can't hold ${ : Spark would put a setting's value there. Write '$' || '{' for the text"
        )
    try:
        trees = [t for t in sqlglot.parse(sql, read=dialect) if t is not None and not isinstance(t, _EMPTY)]
    except Exception as e:  # the parser's own errors, and the few inputs it trips over instead
        raise UnsafeSQL(f"does not parse: {(str(e).splitlines() or [type(e).__name__])[0]}") from e
    if len(trees) != 1:
        raise UnsafeSQL("must be exactly one statement" if trees else "is empty")
    if isinstance(trees[0], exp.Command) and _WORD.match(sql.strip()):
        return exp.column(sql.strip())  # one bare word is a column's name, also COMMENT or SHOW
    return trees[0]


def is_plain(sql: str, *, dialect: str = "spark") -> bool:
    """Whether ``sql`` holds no comment and no semicolon, so its text can stand inside a larger statement.
    A line comment would cut off whatever is written after it."""
    try:
        tokens = sqlglot.tokenize(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    return not any(t.comments or t.token_type == TokenType.SEMICOLON for t in tokens)


def embeddable(sql: str, *, dialect: str = "spark") -> str:
    """``sql`` as it can stand inside a larger statement and run as it is written: unchanged when it is, word
    for word, what ``render`` writes for it (case and spacing aside), else as ``render`` writes it. So a
    comment or a semicolon is gone, and a function the parser knows from another SQL dialect is stored under
    the name Spark runs it by, not the name it was typed with. Text that doesn't parse comes back as it is;
    the check that follows says why it can't be used."""
    try:
        written = render(parse_one(sql, dialect=dialect))
    except UnsafeSQL:
        return sql
    return sql if is_plain(sql, dialect=dialect) and _same_words(sql, written, dialect) else written


def _same_words(a: str, b: str, dialect: str) -> bool:
    def words(sql: str) -> list[tuple[TokenType, str]]:
        return [
            (t.token_type, t.text if t.token_type in _TEXT else t.text.lower())
            for t in sqlglot.tokenize(sql, read=dialect)
        ]

    try:
        return words(a) == words(b)
    except sqlglot.errors.SqlglotError:
        return False


def checked_expression(sql: str, refs: Collection[str] = ()) -> str:
    """``sql`` if it is one safe value expression, as it is stored: without comments. For a formula that is
    kept and later run as it is written. Raises ``UnsafeSQL``. Column names are not checked here; the engine
    or ``qualify_expr`` does that. ``refs`` names GAIA's own references the caller replaces before the text
    runs (``REFERENCES``); text that holds one is stored as ``render`` writes it, the one spelling the code
    that replaces it reads."""
    tree = parse_one(sql)
    check_expression(tree, refs)  # what was typed, for the clearest reason when it is refused
    text = render(tree) if any(_is_ref(n, refs) for n in tree.find_all(exp.Anonymous)) else embeddable(sql)
    check_as_written(text, refs)
    return text


def check_as_written(sql: str, refs: Collection[str] = ()) -> None:
    """``sql`` is one safe value expression (``check_expression``) and may run as it is written, not only as
    ``render`` writes it. The parser knows functions of other SQL dialects and writes them the Spark way, so
    a name can pass as what it becomes; here the names in the text itself must be allowed as well."""
    check_expression(parse_one(sql), refs)
    _check_names(sql, refs=refs)


def check_loose(sql: str) -> None:
    """For text that may be an expression or only a name with a note, the way people and models write a KPI
    dimension ("Order date", "C_O_D (order date)"). Raises ``UnsafeSQL`` when it reads as one expression that
    isn't safe. Text that doesn't parse is not SQL anyone runs: whoever uses it resolves it to a column or
    leaves it out."""
    try:
        tree = parse_one(sql)
    except UnsafeSQL:
        return
    check_expression(tree.this if isinstance(tree, exp.Alias) else tree)


def standalone(sql: str) -> str:
    """``sql`` as one safe expression that reads nothing, written again: a constant such as ``'unknown'``,
    ``0`` or ``DATE '2024-01-01'``, or a function of constants such as ``current_date()``. A column, a
    subquery, a table or a function that reaches outside the data raises ``UnsafeSQL``. For values that are
    put into generated SQL as they are (a target column's default)."""
    tree = parse_one(sql)
    check_expression(tree)
    if tree.find(exp.Column) is not None:
        raise UnsafeSQL("must be a value that reads no column, such as 'unknown', 0 or current_date()")
    return render(tree)


def text_literal(value: object) -> str:
    """``value`` as a Spark SQL string constant. Backslash and quote are escaped the way Spark reads them, so
    a name with a quote in it stays text instead of ending the string. ``${`` is written ``$\\{``, which reads
    back as the same two characters: Spark replaces ``${name}`` in a statement's text with a setting's value."""
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return "'" + text.replace("${", "$\\{") + "'"


def comment_text(note: object) -> str:
    """``note`` as it can stand after ``--`` in generated SQL: on one line, and without ``${``, which Spark
    would replace with a setting's value there too."""
    return " ".join(str(note or "").split()).replace("${", "$ {")


def _denied(name: str) -> bool:
    return name in DENIED_FUNCTIONS or name.startswith(DENIED_PREFIXES)


def _allowed(name: str) -> bool:
    return not _denied(name) and (name in BUILTINS or name in _extra)


def _full_name(node: exp.Dot) -> str | None:
    """``catalog.schema.function`` for a call written with its full name, lower case."""
    parts = [node.expression.name]
    left = node.this
    while isinstance(left, exp.Dot) and isinstance(left.expression, exp.Identifier):
        parts.append(left.expression.name)
        left = left.this
    if not isinstance(left, exp.Identifier):
        return None
    return ".".join(reversed([*parts, left.name])).lower()


def _is_ref(node: exp.Expr, refs: Collection[str]) -> bool:
    """``node`` is one of GAIA's own references the caller replaces. Raises ``UnsafeSQL`` when it is written
    another way than the code that replaces it reads, since it would then be left in the SQL as a call."""
    if not isinstance(node, exp.Anonymous) or node.name.lower() not in refs:
        return False
    name = node.name.lower()
    args = node.expressions
    first = args[0] if args else None
    if (
        len(args) != _REF_ARGS[name]
        or isinstance(node.this, exp.Identifier)  # `rule`('id'): a name in backticks is not replaced
        or not isinstance(first, exp.Literal)
        or not first.is_string
        or not _REF_NAME.match(first.name)
    ):
        raise UnsafeSQL(f"{name.upper()} is written {REFERENCES[name]}, with the name in quotes")
    return True


def check_functions(tree: exp.Expr, refs: Collection[str] = ()) -> None:
    """Every function ``tree`` calls is an allowed built-in, or one ``gaia.yaml`` allows by name. Spark looks
    a short name up among its built-ins first and in the session's schema second, so a short name that is not
    a built-in could be anyone's function. ``refs``: GAIA's own references the caller replaces."""
    by_full_name: set[int] = set()
    for node in tree.walk():  # parents first
        if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Func):
            # catalog.schema.fn(...): a function someone created, which can run anything
            full = _full_name(node)
            if (
                full is None
                or full.count(".") != 2
                or full not in _extra
                or _denied(node.expression.name.lower())
            ):
                shown = full or render(node)[:60]
                raise UnsafeSQL(
                    f"the function {shown}() isn't built in, and gaia.yaml doesn't allow it (sql.extra_functions)"
                )
            by_full_name.add(id(node.expression))
            continue
        if not isinstance(node, exp.Func) or id(node) in by_full_name or _is_ref(node, refs):
            continue
        sql = render(node)
        name: str | None
        if isinstance(node, exp.Anonymous):
            name = node.name.lower()
            names = {name}
        else:  # the parser's own name for it, and the name it is written under for Spark
            m = _CALL.match(sql)
            name = m.group(1).lower() if m else None
            if name in refs:  # RULE('id') AND ...: the text starts with a reference, which is checked itself
                name = None
            names = {node.sql_name().lower()} | ({name} if name else set())
        for n in sorted(names):
            if _denied(n):
                raise UnsafeSQL(f"the function {n}() isn't allowed here")
        if name is None or _allowed(name):
            continue
        if isinstance(node, exp.TryCast) or _TIMESTAMP_MATH.match(sql):
            continue  # TRY_CAST(x AS type), TIMESTAMPDIFF(DAY, a, b): the parser's own, not looked up by name
        raise UnsafeSQL(f"the function {name}() isn't one of the built-in functions Gaia allows here")
    _check_names(render(tree), _column_lists(tree), query=isinstance(tree, exp.Query), refs=refs)


def _column_lists(tree: exp.Expr) -> frozenset[str]:
    """Names of query parts that are written with a column list, ``t(a, b)``, which looks like a call."""
    return frozenset(a.name.lower() for a in tree.find_all(exp.TableAlias) if a.columns)


def _check_names(
    sql: str,
    not_calls: frozenset[str] = frozenset(),
    *,
    query: bool = False,
    refs: Collection[str] = (),
) -> None:
    """Every word written right before ``(`` in ``sql``, where Spark would read a call, is an allowed
    function. This reads the text that runs, so it also holds for a call the checks above did not see as one:
    the parser reads ``over(a)`` as a name and ``interval(a)`` as a length of time, Spark reads both as calls."""
    try:
        tokens: list[Token] = sqlglot.tokenize(sql, read="spark")
    except sqlglot.errors.SqlglotError as e:
        raise UnsafeSQL(f"does not parse: {str(e).splitlines()[0]}") from e
    for i, tok in enumerate(tokens[:-1]):
        if tokens[i + 1].token_type != TokenType.L_PAREN:
            continue
        name = tok.text.lower()
        before = tokens[i - 1].token_type if i else None
        if tok.token_type not in _NAMES and not _WORD.match(tok.text):
            continue  # an operator, or two words such as ORDER BY
        if before == TokenType.DOT:  # catalog.schema.fn(
            parts = [name]
            j = i
            while j >= 2 and tokens[j - 1].token_type == TokenType.DOT:
                parts.append(tokens[j - 2].text.lower())
                j -= 2
            full = ".".join(reversed(parts))
            if len(parts) == 3 and full in _extra and not _denied(name):
                continue
            raise UnsafeSQL(
                f"the function {full}() isn't built in, and gaia.yaml doesn't allow it (sql.extra_functions)"
            )
        if _denied(name):
            raise UnsafeSQL(f"the function {name}() isn't allowed here")
        if name in refs and tok.token_type == TokenType.VAR:
            if _ref_tokens(tokens, i, name):
                continue
            raise UnsafeSQL(f"{name.upper()} is written {REFERENCES[name]}, with the name in quotes")
        if _allowed(name) or before == TokenType.ALIAS:  # after AS: a type such as VARCHAR(10), or a name
            continue
        if tok.token_type in _NAMES:
            if name in not_calls or (name == "placing" and before in _ENDS_A_VALUE):
                continue
            if name == "group" and _within_group(tokens, i):
                continue  # PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY a)
            if name == "try_cast" or (
                name in ("timestampadd", "timestampdiff") and _UNIT.match(tokens[i + 2].text)
            ):
                continue  # TRY_CAST(x AS type), TIMESTAMPDIFF(DAY, a, b): Spark's parser reads these itself
        elif before in _ENDS_A_VALUE or before in _SYNTAX.get(name, ()):
            continue
        elif name == "where" and i >= 2 and tokens[i - 2].token_type == TokenType.FILTER:
            continue  # SUM(a) FILTER (WHERE (b))
        elif query and before in _QUERY_SYNTAX.get(name, ()):
            continue
        raise UnsafeSQL(f"the function {name}() isn't one of the built-in functions Gaia allows here")


def _ref_tokens(tokens: list[Token], i: int, name: str) -> bool:
    """``tokens[i]`` starts one of GAIA's own references as the code that replaces it reads it: the name in
    quotes right after the bracket, then the bracket closes (RULE) or a comma follows (CODE_MAP)."""
    after = TokenType.R_PAREN if _REF_ARGS[name] == 1 else TokenType.COMMA
    return (
        i + 3 < len(tokens)
        and tokens[i + 2].token_type == TokenType.STRING
        and bool(_REF_NAME.match(tokens[i + 2].text))
        and tokens[i + 3].token_type == after
    )


def _within_group(tokens: list[Token], i: int) -> bool:
    """``tokens[i]`` is the GROUP of ``f(...) WITHIN GROUP (ORDER BY ...)``, written after a call."""
    return (
        i >= 2
        and tokens[i - 1].text.lower() == "within"
        and tokens[i - 2].token_type == TokenType.R_PAREN
        and i + 2 < len(tokens)
        and tokens[i + 2].token_type == TokenType.ORDER_BY
    )


def check_expression(tree: exp.Expr, refs: Collection[str] = ()) -> None:
    """``tree`` is one value expression over columns: no statement, subquery, table, ``*`` or function that
    isn't an allowed built-in, and so is what ``render`` writes for it. ``refs``: GAIA's own references the
    caller replaces before the SQL runs."""
    _check_value(tree, refs)
    # The writer leaves out what Spark has no word for, and what is left can be something else:
    # JSON_PARSE(DISTINCT a) is written DISTINCT a, which turns the SELECT it is put in into SELECT DISTINCT.
    out = render(tree)
    try:
        again = parse_one(out)
    except UnsafeSQL as e:
        raise UnsafeSQL(f"can't be written as one Spark SQL expression: it would run as {out[:60]}") from e
    _check_value(again, refs)


def _check_value(tree: exp.Expr, refs: Collection[str]) -> None:
    if isinstance(tree, exp.Alias) or tree.find(exp.Aliases) is not None:
        # name (a, b) is read as "name AS (a, b)" by the parser and as a call to name() by Spark
        raise UnsafeSQL("must be a single expression, without AS")
    banned = (*_STATEMENTS, *_QUERIES)
    if isinstance(tree, banned) or any(tree.find_all(*banned)):
        raise UnsafeSQL("must be a single expression without subqueries or statements")
    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):  # COUNT(*) reads no column
            raise UnsafeSQL("* isn't allowed: name the columns")
    if isinstance(tree, _NOT_ALONE):
        raise UnsafeSQL("must be a single expression")
    check_functions(tree, refs)
    _check_parts(tree, query=False)


def check_query(tree: exp.Expr, table: str) -> None:
    """``tree`` is one SELECT that reads only ``table`` (the engine's name for it) and the parts it names
    itself with WITH, at its start, and so is what ``render`` writes for it."""
    _check_select(tree, table)
    out = render(tree)
    try:
        again = parse_one(out)
    except UnsafeSQL as e:
        raise UnsafeSQL(f"can't be written as one Spark SQL query: it would run as {out[:60]}") from e
    _check_select(again, table)


def _check_select(tree: exp.Expr, table: str) -> None:
    if not isinstance(tree, exp.Select):
        raise UnsafeSQL("must be a single SELECT")
    if any(tree.find_all(*_STATEMENTS)):
        raise UnsafeSQL("must be a single SELECT, without statements that change anything")
    _check_parts(tree, query=True)
    top = tree.args.get("with_")
    if any(w is not top for w in tree.find_all(exp.With)) or (top is not None and top.args.get("recursive")):
        # A name is only known inside the query that defines it. With every WITH at the start, each name is
        # known from its own line on, and a table can't hide behind a name used somewhere it isn't defined.
        raise UnsafeSQL("WITH must be at the start of the query, and not RECURSIVE")
    named = [str(c.alias).lower() for c in top.expressions] if top is not None else []
    own = _parts(exp.to_table(table, dialect="spark"))
    for t in tree.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            raise UnsafeSQL("table functions aren't allowed: read the rule's own table")
        if _parts(t) == own:
            continue
        inside = t.find_ancestor(exp.CTE)
        known = named[: named.index(str(inside.alias).lower())] if inside is not None else named
        if not t.db and not t.catalog and t.name.lower() in known:
            continue
        raise UnsafeSQL(f"may only read its own table, not {t.sql(dialect='spark')[:80]}")
    check_functions(tree)


def _parts(t: exp.Table) -> tuple[str, str, str]:
    return (t.catalog.lower(), t.db.lower(), t.name.lower())


def _plain(name: str) -> str:
    """What a parser class or one of its parts is called on the screen."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name.strip("_"))
    return _PLAIN.get(name) or words.upper().replace("_", " ")


def _check_parts(tree: exp.Expr, *, query: bool) -> None:
    """``tree`` is made only of values and, in a rule's query, the listed parts of a query, each with only
    its listed parts filled in. The parser reads more than Gaia needs, and some of it Spark reads another
    way: after ``TIMESTAMP AS OF`` it takes ``HAVING (1)`` for a function call."""
    where = "a rule's query" if query else "an expression"
    for node in tree.walk():
        parts = _PARTS.get(type(node))
        if not isinstance(node, _VALUE) and (parts is None or not query):
            raise UnsafeSQL(f"can't use {_plain(type(node).__name__)} in {where}")
        if isinstance(node, exp.Interval) and not isinstance(node.this, exp.Literal):
            # Spark reads INTERVAL limit DAY as a column named interval and then a LIMIT clause
            raise UnsafeSQL("an INTERVAL takes a number or text in quotes, such as INTERVAL 3 DAY")
        if parts is None:
            continue
        for key, value in node.args.items():
            if key not in parts and value not in (None, False, "", [], ()):
                raise UnsafeSQL(f"can't use {_plain(key)} in {where}")
        if isinstance(node, exp.Select) and not node.expressions:
            raise UnsafeSQL("has a SELECT that selects nothing")
        if isinstance(node, exp.From | exp.Join) and not isinstance(node.this, _SOURCES):
            raise UnsafeSQL("may only read its own table, or a query over it in brackets")
        if isinstance(node, exp.Lateral) and not (node.args.get("view") and isinstance(node.this, exp.Func)):
            raise UnsafeSQL("can't use LATERAL, except as LATERAL VIEW with a function such as explode()")
        if isinstance(node, exp.Version) and not isinstance(node.expression, exp.Literal):
            raise UnsafeSQL("can only go back to a version or time given as a number or text in quotes")


def render(tree: exp.Expr) -> str:
    """The checked SQL as it runs: Spark SQL, comments removed."""
    try:
        out = tree.sql(dialect="spark", comments=False)
    except Exception as e:  # a tree the parser built and can't write again
        raise UnsafeSQL(
            f"can't be written as Spark SQL: {(str(e).splitlines() or [type(e).__name__])[0]}"
        ) from e
    if "${" in out:  # the parser writes @name as ${name}, which Spark replaces with a setting's value
        raise UnsafeSQL("can't hold a parameter such as @name")
    return str(out)
