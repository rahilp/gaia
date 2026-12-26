"""What GAIA refuses inside SQL it did not write itself.

Model drafts and typed expressions run on real data before anyone approves them, as the app's or the job's own
identity. So every check of such SQL goes through here: one statement only, no function but the built-in ones
that only compute on their arguments (``sql_builtins``), and, for a whole query, no table but the one the rule
is about. A function someone created in the workspace can run any code, so it is refused unless ``gaia.yaml``
names it (``sql.extra_functions``). Callers run the SQL that ``render`` returns, never the text they were
given: comments are gone and what runs is exactly what was checked.

The text is read without translating it (``sqlread``), so what ``render`` writes is what was typed, word for
word. Text that can't be written back that way is refused in ``parse_one``, with how it was read: GAIA
doesn't run something else in its place.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

import sqlglot
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

from gaia.services import sqlread
from gaia.services.sql_builtins import AGGREGATES, BUILTINS, MANY_ROWS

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
# What Spark's parser reads as syntax when it is written in full, with a unit of time first: no function is
# looked up by these names then, and Spark 3.5 has none.
_UNIT_SYNTAX = ("timestampadd", "timestampdiff")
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
# What one value expression is made of. The parser can build far more (a clause, a parameter, a script to
# run), and text that is one expression to it is put inside a SELECT, where it must still be one value:
# TRANSFORM(a) USING 'command' parses as one expression and makes Spark run the command. So every part of
# the tree must be one of these, whatever the text looked like.
_VALUE = (
    *_classes(
        "Anonymous",
        "Cast",
        "TryCast",
        "Case",
        "If",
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
        "Bracket",
        "Tuple",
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
        "Interval",
        "IntervalSpan",
    ),
    sqlread.Kept,
)
# Parts of a value that only belong inside certain others. The parser also reads them elsewhere, where
# Spark reads something else: ``array<date> > 1`` is a type to the parser and two columns to Spark, and
# ``parse_json(a ORDER BY b)`` is a call to the parser and nothing Spark can read.
_UNDER: dict[type, tuple[tuple[type, ...], str]] = {
    exp.DataType: ((exp.Cast, exp.DataType, exp.ColumnDef), "has a type where a value belongs"),
    exp.DataTypeParam: ((exp.DataType,), "has a type where a value belongs"),
    exp.ColumnDef: ((exp.DataType,), "has a type where a value belongs"),
    exp.Interval: ((exp.DataType,), "has a type where a value belongs"),
    exp.IntervalSpan: ((exp.Interval,), "has a type where a value belongs"),
    exp.Order: ((exp.Window, exp.WithinGroup, exp.Select), "can't use ORDER BY inside a function's brackets"),
    exp.Limit: ((exp.Select,), "can't use LIMIT inside a function's brackets"),
    exp.Offset: ((exp.Select,), "can't use OFFSET inside a function's brackets"),
    exp.Lambda: ((exp.Anonymous,), "can only use x -> ... as an argument of a function"),
    exp.Kwarg: ((exp.Anonymous,), "can only use name => value as an argument of a function"),
}
# Where a name names something (a column, a table, a field, a new name) instead of standing for a value.
_NAME_PLACES: dict[type, frozenset[str]] = {
    exp.Column: frozenset({"this", "table", "db", "catalog"}),
    exp.Table: frozenset({"this", "db", "catalog"}),
    exp.Alias: frozenset({"alias"}),
    exp.TableAlias: frozenset({"this", "columns"}),
    exp.Lambda: frozenset({"expressions"}),
    exp.ColumnDef: frozenset({"this"}),
    exp.Dot: frozenset({"expression"}),
    exp.Join: frozenset({"using"}),
    exp.Window: frozenset({"alias"}),
    exp.Anonymous: frozenset({"this"}),
}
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
    "Kwarg",
    "PropertyEQ",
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


def parse_one(sql: str) -> exp.Expr:
    """The one statement in ``sql``, read so that ``render`` writes it back word for word; text that can't
    be kept that way is refused. ``sqlglot.parse_one`` returns the first of several statements and drops the
    rest, which would then be checked but not what runs."""
    if sqlread.BROKEN:
        raise UnsafeSQL(sqlread.BROKEN)
    if "${" in sql:
        # Spark replaces ${env:NAME}, ${system:name} and ${a.setting} in the text of a statement with the
        # value, before it reads the SQL and also inside a string.
        raise UnsafeSQL(
            "can't hold ${ : Spark would put a setting's value there. Write '$' || '{' for the text"
        )
    try:
        trees = [t for t in sqlread.parse(sql) if not isinstance(t, _EMPTY)]
    except Exception as e:  # the parser's own errors, and the few inputs it trips over instead
        raise UnsafeSQL(f"does not parse: {(str(e).splitlines() or [type(e).__name__])[0]}") from e
    if len(trees) != 1:
        raise UnsafeSQL("must be exactly one statement" if trees else "is empty")
    if isinstance(trees[0], exp.Command) and _WORD.match(sql.strip()):
        return exp.column(sql.strip())  # one bare word is a column's name, also COMMENT or SHOW
    written = render(trees[0])
    if not sqlread.same_words(sql, written):
        # The parser grouped, completed or translated something. What it wrote may not be what was meant,
        # so it is shown instead of run.
        shown = written if len(written) <= 200 else written[:200] + " ..."
        raise UnsafeSQL(
            f"can't be kept as it is written. Gaia reads it as: {shown} . Write it that way if that is "
            "what you mean"
        )
    return trees[0]


def is_plain(sql: str) -> bool:
    """Whether ``sql`` holds no comment and no semicolon, so its text can stand inside a larger statement.
    A line comment would cut off whatever is written after it."""
    try:
        tokens = sqlread.tokenize(sql)
    except sqlglot.errors.SqlglotError:
        return False
    return not any(t.comments or t.token_type == TokenType.SEMICOLON for t in tokens)


def embeddable(sql: str) -> str:
    """``sql`` as it can stand inside a larger statement and run as it is written: unchanged, or as
    ``render`` writes it when it holds a comment, a semicolon or CURRENT_DATE without brackets. The two say
    the same word for word (``parse_one``). Text that doesn't parse, or can't be kept as written, comes back
    as it is; the check that follows says why it can't be used."""
    try:
        tree = parse_one(sql)
        written = render(tree)
    except UnsafeSQL:
        return sql
    return sql if is_plain(sql) and not sqlread.bare_words(tree) else written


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
    ``render`` writes it: the names in the text itself must be allowed as well. For text that is put into a
    statement as it is stored."""
    tree = parse_one(sql)
    check_expression(tree, refs)
    _check_names(sql, types=sqlread.sized_types(tree), refs=refs)


def check_loose(sql: str) -> None:
    """For text that may be an expression or only a name with a note, the way people and models write a KPI
    dimension ("Order date", "C_O_D (order date)"). Raises ``UnsafeSQL`` when it reads as one expression that
    isn't safe. Text that doesn't parse, or can't be kept as it is written, is not SQL anyone runs: whoever
    uses it resolves it to a column or leaves it out (``decide._dimension``)."""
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


text_literal = sqlread.text_literal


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
        if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Anonymous):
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
        if not isinstance(node, exp.Anonymous) or id(node) in by_full_name or _is_ref(node, refs):
            continue  # a call is a name and its arguments (``sqlread``); CAST and CASE are syntax
        name = node.name.lower()
        if _denied(name):
            raise UnsafeSQL(f"the function {name}() isn't allowed here")
        if _allowed(name):
            continue
        args = node.expressions
        if name in _UNIT_SYNTAX and len(args) == 3 and isinstance(args[0], exp.Var):
            continue  # TIMESTAMPDIFF(DAY, a, b): Spark's parser reads it itself, not looked up by name
        raise UnsafeSQL(f"the function {name}() isn't one of the built-in functions Gaia allows here")
    _check_names(
        render(tree),
        _column_lists(tree),
        types=sqlread.sized_types(tree),
        query=isinstance(tree, exp.Query),
        refs=refs,
    )


def same_named_column(tree: exp.Expr, columns: Iterable[str]) -> str | None:
    """Why ``tree`` can't be used over ``columns``, when it calls a function without brackets and a column has
    that name: Spark reads the column on some engines and the function on others. ``render`` writes the
    function, so the text is refused where the two differ."""
    names = {c.lower() for c in columns}
    for word in sqlread.bare_words(tree):
        if word.lower() in names:
            return (
                f"{word} is both a function and a column here. Write {word}() for the function, "
                f"or `{word.lower()}` for the column"
            )
    return None


def has_aggregate(tree: exp.Expr) -> bool:
    """Whether ``tree`` calls a built-in that makes one value of many rows (SUM, COUNT, AVG ...)."""
    return any(call.name.lower() in AGGREGATES for call in tree.find_all(exp.Anonymous))


def row_wise(tree: exp.Expr) -> bool:
    """Whether ``tree`` gives each row one value from that row alone: no aggregate, no OVER and no function
    that makes several rows of one. Only such an expression can also stand in another ORDER BY."""
    if tree.find(exp.Window) is not None:
        return False
    return not any(call.name.lower() in AGGREGATES | MANY_ROWS for call in tree.find_all(exp.Anonymous))


def adds_up(tree: exp.Expr) -> bool:
    """Whether ``tree`` works its value out over a group of rows, as SUM(a) does and SUM(a) OVER (...) does not."""
    return tree.find(exp.Window) is None and any(
        call.name.lower() in AGGREGATES for call in tree.find_all(exp.Anonymous)
    )


def _column_lists(tree: exp.Expr) -> frozenset[str]:
    """Names of query parts that are written with a column list, ``t(a, b)``, which looks like a call."""
    return frozenset(a.name.lower() for a in tree.find_all(exp.TableAlias) if a.columns)


def _check_names(
    sql: str,
    not_calls: frozenset[str] = frozenset(),
    *,
    types: frozenset[str] = frozenset(),
    query: bool = False,
    refs: Collection[str] = (),
) -> None:
    """Every word written right before ``(`` in ``sql``, where Spark would read a call, is an allowed
    function. This reads the text that runs, so it also holds for a call the checks above did not see as one:
    the parser reads ``over(a)`` as a name and ``interval(a)`` as a length of time, Spark reads both as calls.
    ``types``: the words the tree has as a type with a size (``sqlread.sized_types``), which pass when a size
    follows them."""
    try:
        tokens: list[Token] = sqlread.tokenize(sql)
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
        if name in types and _size_follows(tokens, i + 2):
            continue  # a type inside ARRAY<...>, MAP<...> or STRUCT<...>: VARCHAR(5), NUMERIC(10, 2)
        if tok.token_type in _NAMES:
            if name in not_calls or (name == "placing" and before in _ENDS_A_VALUE):
                continue
            if name == "group" and _within_group(tokens, i):
                continue  # PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY a)
            if name == "try_cast" or (name in _UNIT_SYNTAX and tokens[i + 2].text.upper() in sqlread.UNITS):
                continue  # TRY_CAST(x AS type), TIMESTAMPDIFF(DAY, a, b): Spark's parser reads these itself
        elif before in _ENDS_A_VALUE or before in _SYNTAX.get(name, ()):
            continue
        elif name == "where" and i >= 2 and tokens[i - 2].token_type == TokenType.FILTER:
            continue  # SUM(a) FILTER (WHERE (b))
        elif query and before in _QUERY_SYNTAX.get(name, ()):
            continue
        raise UnsafeSQL(f"the function {name}() isn't one of the built-in functions Gaia allows here")


def _size_follows(tokens: list[Token], i: int) -> bool:
    """``tokens[i:]`` starts with one or two whole numbers and the closing bracket: ``5)``, ``10, 2)``."""
    kinds = [tok.token_type for tok in tokens[i : i + 4]]
    number, comma, close = TokenType.NUMBER, TokenType.COMMA, TokenType.R_PAREN
    return kinds[:2] == [number, close] or kinds == [number, comma, number, close]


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
        if not _is_count(star.parent):  # COUNT(*) reads no column
            raise UnsafeSQL("* isn't allowed: name the columns")
    if isinstance(tree, _NOT_ALONE):
        raise UnsafeSQL("must be a single expression")
    check_functions(tree, refs)
    _check_parts(tree, query=False)


def _is_count(node: exp.Expr | None) -> bool:
    """``node`` is COUNT(*): the built-in count with the star as its one argument."""
    return (
        isinstance(node, exp.Anonymous)
        and not isinstance(node.this, exp.Identifier)
        and node.name.lower() == "count"
        and len(node.expressions) == 1
    )


def check_query(tree: exp.Expr, table: str | Collection[str]) -> None:
    """``tree`` is one SELECT that reads only ``table`` (the engine's name for it, or several) and the parts it
    names itself with WITH, at its start, and so is what ``render`` writes for it."""
    _check_select(tree, table)
    out = render(tree)
    try:
        again = parse_one(out)
    except UnsafeSQL as e:
        raise UnsafeSQL(f"can't be written as one Spark SQL query: it would run as {out[:60]}") from e
    _check_select(again, table)


def _check_select(tree: exp.Expr, table: str | Collection[str]) -> None:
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
    allowed = [table] if isinstance(table, str) else table
    own = {_parts(exp.to_table(t, dialect="spark")) for t in allowed}
    for t in tree.find_all(exp.Table):
        if not isinstance(t.this, exp.Identifier):
            raise UnsafeSQL("table functions aren't allowed: read the rule's own table")
        if _parts(t) in own:
            continue
        inside = t.find_ancestor(exp.CTE)
        known = named[: named.index(str(inside.alias).lower())] if inside is not None else named
        if not t.db and not t.catalog and t.name.lower() in known:
            continue
        raise UnsafeSQL(f"may only read its own table, not {render(t)[:80]}")
    check_functions(tree)


def _parts(t: exp.Table) -> tuple[str, str, str]:
    return (t.catalog.lower(), t.db.lower(), t.name.lower())


def _plain(name: str) -> str:
    """What a parser class or one of its parts is called on the screen."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name.strip("_"))
    return _PLAIN.get(name) or words.upper().replace("_", " ")


# A condition that follows a value: a IS NULL, a BETWEEN 1 AND 2, a IN (1, 2), a LIKE 'x%'.
_FIRST_CONDITION = _classes("Is", "Between", "In", "Like", "ILike", "RLike", "Escape")
_CONDITIONS = _classes("Is", "Between", "In", "Like", "ILike", "RLike", "NullSafeEQ", "NullSafeNEQ")
_NULLS_INSIDE = frozenset({"first", "last", "any_value"})  # FIRST(a IGNORE NULLS)
_NO_ARGUMENTS = frozenset({"current_date", "current_timestamp", "current_user", "session_user", "user"})


def _check_parts(tree: exp.Expr, *, query: bool) -> None:
    """``tree`` is made only of values and, in a rule's query, the listed parts of a query, each with only
    its listed parts filled in. The parser reads more than Gaia needs, and some of it Spark reads another
    way: after ``TIMESTAMP AS OF`` it takes ``HAVING (1)`` for a function call."""
    where = "a rule's query" if query else "an expression"
    for node in tree.walk():
        parts = _PARTS.get(type(node))
        if not isinstance(node, _VALUE) and (parts is None or not query):
            raise UnsafeSQL(f"can't use {_plain(type(node).__name__)} in {where}")
        under, why = _UNDER.get(type(node), ((), ""))
        if under and not isinstance(node.parent, under):
            raise UnsafeSQL(why)
        if (reason := _misplaced(node)) is not None:
            raise UnsafeSQL(reason)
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


def _misplaced(node: exp.Expr) -> str | None:
    """Why ``node`` can't stand where it does, for the parts whose meaning depends on their place: the tree
    must show every column Spark will read as a column, and nothing else as one."""
    parent = node.parent
    if isinstance(node, exp.Identifier):
        if not (_is_name(node) or _lambda_variable(node)):
            return f"has the name {node.name} where a value belongs"
    elif isinstance(node, exp.Var):
        if not _syntax_word(node):
            return f"can't use the word {node.name} there"
    elif isinstance(node, exp.DataType):
        if isinstance(parent, exp.Cast) and node.arg_key != "to":
            return "has a type where a value belongs"
        return sqlread.type_error(node)
    elif isinstance(node, exp.DataTypeParam):
        size = node.this
        if node.args.get("expression") is not None or not (
            isinstance(size, exp.Literal) and not size.is_string and size.name.isdigit()
        ):
            return "has a type whose size isn't a whole number"
    elif isinstance(node, exp.ColumnDef):
        if any(v not in (None, False, "", [], ()) for k, v in node.args.items() if k not in ("this", "kind")):
            return "has a STRUCT type with more than a name and a type for a field"
    elif isinstance(node, exp.In) and node.args.get("field") is not None:
        return "IN takes a list in brackets, such as a IN (1, 2)"
    return _read_another_way(node)


def _read_another_way(node: exp.Expr) -> str | None:
    """Why ``node`` can't be used, for the forms Spark reads another way than the tree shows. It stops at
    some of them, and in the others it reads a column the tree doesn't have."""
    parent = node.parent
    if isinstance(node, exp.Dot):
        if sqlread.is_bare(node.this):
            word = node.this.name
            return f"reads {word} as the function, which has no fields. A column of that name is `{word.lower()}`"
        if isinstance(node.this, exp.Paren) and isinstance(node.this.unnest(), exp.Column):
            # Spark reads (a).f as a.f, which is column f of a table a where there is one.
            return "has a name in brackets before a dot. Write a.f, not (a).f"
    elif isinstance(node, _CONDITIONS):
        if isinstance(node.this, _FIRST_CONDITION):  # Spark's grammar has one such condition after a value
            return "has one condition right after another. Put the first one in brackets"
    elif isinstance(node, exp.Tuple):
        if not node.expressions:
            return "has empty brackets where a value belongs"
    elif isinstance(node, exp.Distinct):
        # Spark reads a column named distinct in both: f(distinct), and STRUCT(distinct a) with a as its name.
        if isinstance(parent, exp.Anonymous) and not node.expressions:
            return "has DISTINCT with nothing after it"
        if isinstance(parent, exp.Anonymous) and parent.name.lower() == "struct":
            return "can't use DISTINCT in STRUCT(...)"
    elif isinstance(node, exp.IgnoreNulls | exp.RespectNulls):
        if isinstance(parent, exp.Anonymous) and not (
            isinstance(node, exp.IgnoreNulls)
            and parent.name.lower() in _NULLS_INSIDE
            and len(parent.expressions) == 1
        ):
            return "has IGNORE NULLS or RESPECT NULLS inside a function's brackets. Write it after them"
    elif isinstance(node, exp.Anonymous):
        full_name = isinstance(parent, exp.Dot) and node.arg_key == "expression"
        if node.expressions and node.name.lower() in _NO_ARGUMENTS and not full_name:
            # Spark reads CURRENT_DATE (a) as CURRENT_DATE with the new name a, where a name can follow.
            return f"{node.name.upper()} takes nothing in its brackets"
    return None


def _is_name(node: exp.Identifier) -> bool:
    """``node`` names something where it stands: a column, a table, a field, a function, a new name."""
    parent = node.parent
    if node.arg_key in _NAME_PLACES.get(type(parent), ()):
        return True
    if isinstance(parent, exp.Window) and node.arg_key == "this":
        return parent.arg_key == "windows"  # WINDOW w AS (...)
    top: exp.Expr = node
    while isinstance(top.parent, exp.Dot) and top.arg_key == "this":
        top = top.parent
    # catalog.schema.function(...): ``check_functions`` decides about the function
    return top is not node and isinstance(top.expression, exp.Anonymous)


def _lambda_variable(node: exp.Identifier) -> bool:
    """``node`` is the variable of a lambda it stands in: the x of ``x -> x + 1``."""
    name = node.name.lower()
    scope = node.find_ancestor(exp.Lambda)
    while scope is not None:
        if any(v.name.lower() == name for v in scope.expressions):
            return True
        scope = scope.find_ancestor(exp.Lambda)
    return False


def _syntax_word(node: exp.Var) -> bool:
    """``node`` is a word of the syntax where it stands, as Spark reads it too, and not a column."""
    parent, word = node.parent, node.name.upper()
    if isinstance(parent, exp.Anonymous) and node.arg_key == "expressions":
        if parent.meta.get(sqlread.KEYED):
            return True  # SUBSTRING(a FROM 2 FOR 3), EXTRACT(YEAR FROM d)
        args = parent.expressions
        return (  # TIMESTAMPADD(DAY, 1, d)
            len(args) == 3
            and args[0] is node
            and word in sqlread.UNITS
            and parent.name.lower() in sqlread.UNIT_FIRST
            and not isinstance(parent.this, exp.Identifier)
        )
    if isinstance(parent, exp.Is):
        return node.arg_key == "expression" and word == "UNKNOWN"
    if isinstance(parent, exp.Kwarg):
        return node.arg_key == "this"  # name => value
    if isinstance(parent, exp.Collate):
        return node.arg_key == "expression"
    if isinstance(parent, exp.Interval | exp.IntervalSpan):
        return word in sqlread.SPAN_UNITS  # CAST(a AS INTERVAL DAY TO HOUR)
    return False


def render(tree: exp.Expr) -> str:
    """The checked SQL as it runs: Spark SQL on one line, comments removed, each word as it was typed."""
    try:
        out = sqlread.write(tree)
    except Exception as e:  # a tree the parser built and can't write again
        raise UnsafeSQL(
            f"can't be written as Spark SQL: {(str(e).splitlines() or [type(e).__name__])[0]}"
        ) from e
    if "${" in out:  # the parser writes @name as ${name}, which Spark replaces with a setting's value
        raise UnsafeSQL("can't hold a parameter such as @name")
    return str(out)
