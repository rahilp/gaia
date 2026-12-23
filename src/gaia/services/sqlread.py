"""Spark SQL read so that it is written back as it was typed.

GAIA runs SQL that people type and models draft: a column's expression, a rule, a KPI formula. Before it runs
the text is read into a tree, checked (``sqlsafe``) and written back, often with its column names changed.
The stock parser is made to translate between SQL dialects. It knows hundreds of functions by name and
writes each one the way it prefers, and that is not always what was typed: ``to_char(d, 'yyyyMMdd')`` came
back without its format, ``1.5BD`` as a cast that rounds to 2, ``a <=> b = c`` grouped another way.

Here nothing is translated. A call is a name and its arguments, whatever the name. A constant (text, a
number, a date, a length of time) and a type are kept as the words they were typed with, and so is the form
of every operator. ``same_words`` then compares what was typed with what is written back, word for word:
text GAIA can't write back as it was typed is refused, with how it was read, instead of run as something
else. What is written back differs from what was typed only in spacing, in the case of keywords, and in the
few spellings Spark reads as one (``same_words``).

This builds on the parser's internals (the methods named ``_parse_...``), so ``pyproject.toml`` pins the
sqlglot version it was written and tested against. ``BROKEN`` says why when the installed one reads SQL
another way; ``sqlsafe`` then refuses all SQL.
"""

from __future__ import annotations

import re
import typing as t
from functools import partial

import sqlglot
from sqlglot import exp
from sqlglot.dialects.spark import Spark
from sqlglot.errors import ErrorLevel, ParseError, SqlglotError
from sqlglot.tokens import Token, TokenType

# The classes this module builds on, whatever module of sqlglot they come from.
_BASE: t.Any = Spark.Parser
_WRITER: t.Any = Spark.Generator
_TEXTS = (TokenType.STRING, TokenType.RAW_STRING)
_WORD = re.compile(r"[A-Za-z_]\w*\Z")
# A number as Spark's lexer reads one. Anything else that starts with a digit (1e, 2a, 1_000) is a name there.
_NUMBER = re.compile(r"(?:\d+[LSY]|(?:\d+\.?\d*|\.\d+)(?:E[+-]?\d+)?(?:BD|[DF])?)\Z", re.IGNORECASE)
_PLAIN_NUMBER = re.compile(r"\d+\.?\d*\Z")
# A length of time: INTERVAL 1 DAY, INTERVAL '3' MONTHS, INTERVAL 1 YEAR 2 MONTHS, INTERVAL '1-2' YEAR TO MONTH.
SPAN_UNITS = frozenset({"YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND"})
_INTERVAL_UNITS = frozenset(
    {u + s for u in (*SPAN_UNITS, "WEEK", "MILLISECOND", "MICROSECOND", "NANOSECOND") for s in ("", "S")}
)
# DATE '2024-01-05': the words Spark reads a constant by when text follows.
_TYPED_TEXT = frozenset({"DATE", "TIMESTAMP", "TIMESTAMP_NTZ", "TIMESTAMP_LTZ"})
# TIMESTAMPADD(DAY, 1, d): written in full, with a unit of time first, Spark's parser reads these itself and
# the first word is the unit, also when a column has that name.
_UNITS = "YEAR QUARTER MONTH WEEK DAY DAYOFYEAR HOUR MINUTE SECOND MILLISECOND MICROSECOND"
UNITS = frozenset(_UNITS.split())
_UNIT_FIRST = "timestampadd dateadd date_add timestampdiff datediff date_diff timediff"
UNIT_FIRST = frozenset(_UNIT_FIRST.split())
# The types Spark SQL has. The parser reads those of other dialects too (TEXT, JSON, INT64).
_SPARK_TYPES = """
    BOOLEAN TINYINT BYTE SMALLINT SHORT INT INTEGER BIGINT LONG FLOAT REAL DOUBLE DECIMAL DEC NUMERIC STRING
    VARCHAR CHAR CHARACTER BINARY DATE TIMESTAMP TIMESTAMP_NTZ TIMESTAMP_LTZ INTERVAL ARRAY MAP STRUCT VOID
    VARIANT
"""
SPARK_TYPES = frozenset(_SPARK_TYPES.split())

# What a node keeps of how it was typed (``node.meta``).
TYPED = "typed"  # a type, text or a number: the words themselves
_INFIX = "infix"  # a NOT IN (...), a NOT BETWEEN x AND y: the NOT stands inside
_WORDS = "words"  # a IS NOT DISTINCT FROM b, which is also written a <=> b
_DCOLON = "dcolon"  # a::int, which is also written CAST(a AS INT)
KEYED = "keyed"  # SUBSTRING(a FROM 2 FOR 3): arguments set apart by words, not commas
_BARE = "bare"  # CURRENT_DATE without brackets, which is written with them
_NULLS = "nulls"  # ORDER BY a NULLS LAST: said or left out


class Kept(exp.Expression):
    """A constant kept as the words it was typed with: ``INTERVAL 1 DAY``, ``DATE '2024-01-05'``. It names
    no column and calls nothing; ``this`` is the text."""

    arg_types: t.ClassVar[dict[str, bool]] = {"this": True}


def _typed(parser: t.Any, start: int, end: int) -> str:
    """Tokens ``start`` up to ``end`` as they were typed, with one space wherever something stood between."""
    out: list[str] = []
    last: Token | None = None
    for tok in parser._tokens[start:end]:
        if last is not None:
            if tok.start <= last.end:
                continue  # the cast the tokenizer makes of a number's suffix stands where the number does
            if tok.start > last.end + 1:
                out.append(" ")
        out.append(parser.sql[tok.start : tok.end + 1])
        last = tok
    return "".join(out)


def _text(self: t.Any, token: Token) -> exp.Expr:
    """One text constant, also when it is written in pieces: ``'a' 'b'`` is ``'ab'`` to Spark."""
    start = self._index - 1
    value = token.text
    while self._curr and self._curr.token_type in _TEXTS:
        if self._is_connected():
            # 'it''s' is its to one Spark version and it's to another
            self.raise_error("Two texts with nothing between them: write \\' for a quote inside a text")
        self._advance()
        value += self._prev.text
    node = self.expression(exp.Literal(this=value, is_string=True), token)
    node.meta[TYPED] = (_typed(self, start, self._index), value)
    return t.cast(exp.Expr, node)


def _number(self: t.Any, token: Token, start: int | None = None) -> exp.Expr:
    """A number as it was typed, with its suffix: ``1.5BD`` is a decimal, not a cast of 1.5."""
    raw = self.sql[(token.start if start is None else start) : token.end + 1]
    nxt = self._curr
    if nxt is not None and nxt.token_type == TokenType.DCOLON and nxt.start == token.start:
        self._advance(2)  # the cast the tokenizer made of the suffix
    if not _NUMBER.match(raw):
        self.raise_error(f"{raw} isn't a number in Spark SQL", token)
    return t.cast(exp.Expr, self.expression(exp.Literal(this=raw, is_string=False), token))


def _hex(self: t.Any, token: Token) -> exp.Expr | None:
    if self.sql[token.start : token.start + 1] == "0":
        self.raise_error("0x... isn't a number in Spark SQL: write X'1F' for bytes", token)
    return t.cast("exp.Expr | None", _BASE.PRIMARY_PARSERS[TokenType.HEX_STRING](self, token))


def _bare(name: str) -> exp.Expr:
    node = exp.Anonymous(this=name)
    node.meta[_BARE] = True
    return node


def _dcolon(self: t.Any, this: exp.Expr | None, to: exp.Expr | None) -> exp.Expr:
    node = _BASE.COLUMN_OPERATORS[TokenType.DCOLON](self, this, to)
    node.meta[_DCOLON] = True
    return t.cast(exp.Expr, node)


def _word(self: t.Any, *words: str) -> exp.Expr:
    """The next token as a word of the syntax, which must be one of ``words``."""
    if not (self._curr and self._curr.text.upper() in words and self._curr.token_type not in _TEXTS):
        self.raise_error(f"Expected {' or '.join(words)}")
    self._advance()
    return exp.var(self._prev.text.upper())


def _extract(self: t.Any) -> list[exp.Expr]:
    """EXTRACT(field FROM source)"""
    if not (self._curr and _WORD.match(self._curr.text) and self._curr.token_type not in _TEXTS):
        self.raise_error("Expected what to extract, such as YEAR")
    self._advance()
    return [exp.var(self._prev.text.upper()), _word(self, "FROM"), self._parse_bitwise()]


def _substring(self: t.Any) -> list[exp.Expr]:
    """SUBSTRING(text FROM position [FOR length])"""
    parts = [self._parse_bitwise(), _word(self, "FROM"), self._parse_bitwise()]
    if self._curr and self._curr.text.upper() == "FOR":
        parts += [_word(self, "FOR"), self._parse_bitwise()]
    return parts


def _trim(self: t.Any) -> list[exp.Expr]:
    """TRIM([BOTH | LEADING | TRAILING] [characters] FROM text)"""
    parts: list[exp.Expr] = []
    if self._curr and self._curr.text.upper() in ("BOTH", "LEADING", "TRAILING"):
        parts.append(_word(self, "BOTH", "LEADING", "TRAILING"))
    if not (self._curr and self._curr.token_type == TokenType.FROM):
        parts.append(self._parse_bitwise())
    return [*parts, _word(self, "FROM"), self._parse_bitwise()]


def _overlay(self: t.Any) -> list[exp.Expr]:
    """OVERLAY(text PLACING other FROM position [FOR length])"""
    parts = [self._parse_bitwise(), _word(self, "PLACING"), self._parse_bitwise()]
    parts += [_word(self, "FROM"), self._parse_bitwise()]
    if self._curr and self._curr.text.upper() == "FOR":
        parts += [_word(self, "FOR"), self._parse_bitwise()]
    return parts


def _position(self: t.Any) -> list[exp.Expr]:
    """POSITION(part IN text)"""
    return [self._parse_bitwise(), _word(self, "IN"), self._parse_bitwise()]


def _keyed(
    shape: t.Callable[[t.Any], list[exp.Expr]], *, first: bool = False
) -> t.Callable[[t.Any], exp.Expr | None]:
    """A function Spark also reads with words between its arguments. Written with commas it is a call like
    any other; written with words, the words stay where they are. ``first``: try the words first."""

    def plain(self: t.Any, name: Token) -> exp.Expr | None:
        args = self._parse_function_args(alias=True)
        if not (self._curr and self._curr.token_type == TokenType.R_PAREN):
            return None
        return t.cast(exp.Expr, self.expression(exp.Anonymous(this=name.text, expressions=args), name))

    def worded(self: t.Any, name: Token) -> exp.Expr | None:
        parts = shape(self)
        if any(p is None for p in parts) or not (self._curr and self._curr.token_type == TokenType.R_PAREN):
            return None
        node = self.expression(exp.Anonymous(this=name.text, expressions=parts), name)
        node.meta[KEYED] = True
        return t.cast(exp.Expr, node)

    def parse(self: t.Any) -> exp.Expr | None:
        name: Token = self._tokens[self._index - 2]  # the name and the bracket are read already
        index = self._index
        ways = (worded, plain) if first else (plain, worded)
        failed: list[tuple[int, ParseError]] = []
        for way in ways:
            try:
                node = way(self, name)
            except ParseError as e:
                failed.append((self._index, e))
                node = None
            if node is not None:
                return node
            self._retreat(index)
        if failed:
            raise max(failed, key=lambda f: f[0])[1]  # the reason of the reading that got furthest
        self.raise_error(f"Can't read the arguments of {name.text.upper()}")
        return None

    return parse


class AsTyped(Spark):
    """Spark SQL, read and written without translating it."""

    class Parser(_BASE):
        # No function is known by name: NAME(args) is a call to NAME with those arguments.
        FUNCTIONS: t.ClassVar[dict] = {}
        # FROM a, b stays a comma, and a JOIN without ON gets no ON TRUE: both are written as they came.
        JOINS_HAVE_EQUAL_PRECEDENCE: t.ClassVar = False
        ADD_JOIN_ON_TRUE: t.ClassVar = False
        FUNCTION_PARSERS: t.ClassVar[dict] = {
            "CAST": _BASE.FUNCTION_PARSERS["CAST"],
            "TRY_CAST": _BASE.FUNCTION_PARSERS["TRY_CAST"],
            "EXTRACT": _keyed(_extract),
            "SUBSTRING": _keyed(_substring),
            "SUBSTR": _keyed(_substring),
            "TRIM": _keyed(_trim),
            "OVERLAY": _keyed(_overlay),
            "POSITION": _keyed(_position, first=True),
        }
        NO_PAREN_FUNCTION_PARSERS: t.ClassVar[dict] = {"CASE": _BASE.NO_PAREN_FUNCTION_PARSERS["CASE"]}
        NO_PAREN_FUNCTIONS: t.ClassVar[dict] = {
            TokenType.CURRENT_DATE: partial(_bare, "CURRENT_DATE"),
            TokenType.CURRENT_TIMESTAMP: partial(_bare, "CURRENT_TIMESTAMP"),
            TokenType.CURRENT_USER: partial(_bare, "CURRENT_USER"),
            TokenType.SESSION_USER: partial(_bare, "SESSION_USER"),
        }
        ARRAY_CONSTRUCTORS: t.ClassVar[dict] = {}  # array(1, 2)[0] is an element of a call's result
        EXTRACT_FUNCTIONS: t.ClassVar[dict] = {}
        # Operators of other dialects that the stock parser turns into Spark functions: a -> 'b', a @> b ...
        COLUMN_OPERATORS: t.ClassVar[dict] = {TokenType.DOT: None, TokenType.DCOLON: _dcolon}
        CAST_COLUMN_OPERATORS: t.ClassVar[set] = {TokenType.DCOLON}
        RANGE_PARSERS: t.ClassVar[dict] = {
            k: _BASE.RANGE_PARSERS[k]
            for k in (
                TokenType.BETWEEN,
                TokenType.IN,
                TokenType.IS,
                TokenType.LIKE,
                TokenType.ILIKE,
                TokenType.RLIKE,
            )
        }
        UNARY_PARSERS: t.ClassVar[dict] = {  # NOT is not one of them: ``_parse_equality``
            TokenType.PLUS: lambda self: self.expression(exp.Pos(this=self._parse_unary())),
            TokenType.TILDE: _BASE.UNARY_PARSERS[TokenType.TILDE],
            TokenType.DASH: _BASE.UNARY_PARSERS[TokenType.DASH],
        }
        FACTOR: t.ClassVar[dict] = {
            k: v
            for k, v in _BASE.FACTOR.items()
            if k in (TokenType.DIV, TokenType.MOD, TokenType.SLASH, TokenType.STAR)
        }
        PRIMARY_PARSERS: t.ClassVar[dict] = {
            **_BASE.PRIMARY_PARSERS,
            TokenType.STRING: _text,
            TokenType.RAW_STRING: _text,
            TokenType.NUMBER: _number,
            TokenType.HEX_STRING: _hex,
        }

        def _parse_equality(self, parse_is: bool = True) -> exp.Expr | None:
            """NOT stands before a whole condition, as in Spark's grammar: beside AND and OR, not after an
            operator. Spark reads ``a + NOT b`` as a column named not, and b as a new name for the sum."""
            if parse_is and self._match(TokenType.NOT):
                return t.cast("exp.Expr | None", self.expression(exp.Not(this=self._parse_equality())))
            return t.cast("exp.Expr | None", super()._parse_equality(parse_is=parse_is))

        def _parse_primary(self) -> exp.Expr | None:
            dot, num = self._curr, self._next
            if (
                dot is not None
                and num is not None
                and dot.token_type == TokenType.DOT
                and num.token_type == TokenType.NUMBER
                and dot.end + 1 == num.start
            ):
                self._advance(2)  # .5
                return _number(self, num, dot.start)
            return super()._parse_primary()

        def _parse_type(
            self, parse_interval: bool = True, fallback_to_identifier: bool = False
        ) -> exp.Expr | None:
            kind, text = self._curr, self._next
            if (
                not fallback_to_identifier
                and kind is not None
                and text is not None
                and kind.token_type != TokenType.IDENTIFIER
                and kind.text.upper() in _TYPED_TEXT
                and text.token_type in _TEXTS
            ):
                start = self._index
                self._advance(2)  # DATE '2024-01-05': one word and one text
                node = self.expression(Kept(this=_typed(self, start, self._index)), kind)
                return self._parse_column_ops(node)
            return super()._parse_type(
                parse_interval=parse_interval, fallback_to_identifier=fallback_to_identifier
            )

        def _parse_types(self, *args: t.Any, **kwargs: t.Any) -> exp.Expr | None:
            start = self._index
            node = super()._parse_types(*args, **kwargs)
            if isinstance(node, exp.DataType) and self._index > start:
                node.meta[TYPED] = _typed(self, start, self._index)
            return node

        def _parse_interval(
            self, require_interval: bool = True, parse_function_unit: bool = True
        ) -> exp.Expr | None:
            """A length of time as Spark's grammar has it: one or more of a value and a unit, each value a
            number or text with a sign if any, or one value with ``unit TO unit``, or text alone. It is kept
            as typed (``Kept``). Spark reads on for as long as a value and a unit follow, so
            ``INTERVAL 1 DAY - 2 HOURS`` is one length of time."""
            start = self._index
            if not (self._curr and self._curr.token_type == TokenType.INTERVAL):
                return None
            self._advance()
            count = 0
            while True:
                index = self._index
                signed = self._match_set((TokenType.PLUS, TokenType.DASH))
                value = self._curr
                if value is None:
                    self._retreat(index)
                    break
                is_text = value.token_type in _TEXTS
                raw = self.sql[value.start : value.end + 1]
                if not is_text and not (value.token_type == TokenType.NUMBER and _PLAIN_NUMBER.match(raw)):
                    self._retreat(index)
                    break
                self._advance()
                if is_text and self._curr and self._curr.token_type in _TEXTS:
                    self.raise_error("An INTERVAL takes one text, such as INTERVAL '3' DAY")
                unit = self._curr.text.upper() if self._curr else ""
                if unit not in _INTERVAL_UNITS or self._curr.token_type in _TEXTS:
                    if count == 0 and is_text and not signed:
                        count = 1  # INTERVAL '1 day 2 hours'
                    else:
                        self._retreat(index)
                    break
                self._advance()
                count += 1
                if self._curr and self._curr.text.upper() == "TO" and self._curr.token_type not in _TEXTS:
                    self._advance()
                    to = self._curr.text.upper() if self._curr else ""
                    if count > 1 or unit not in SPAN_UNITS or to not in SPAN_UNITS:
                        self.raise_error(
                            "An INTERVAL with TO takes one value, as in INTERVAL '1-2' YEAR TO MONTH"
                        )
                    self._advance()
                    break
            if count == 0:
                self._retreat(start)
                unit = self._tokens[start + 2] if start + 2 < len(self._tokens) else None
                if (
                    unit is not None
                    and unit.text.upper() in _INTERVAL_UNITS
                    and unit.token_type not in _TEXTS
                ):
                    # INTERVAL n DAY with a column: Spark reads a column named interval and stops at n
                    self.raise_error(
                        "An INTERVAL takes a number or text in quotes, such as INTERVAL 3 DAY",
                        self._tokens[start],
                    )
                return None
            return self.expression(Kept(this=_typed(self, start, self._index)), self._tokens[start])

        def _negate_range(self, this: exp.Expr | None = None) -> exp.Expr | None:
            if not this:
                return this
            inner = this.this if isinstance(this, exp.Escape) else this
            if isinstance(inner, exp.Like | exp.ILike):
                inner.set("negate", True)
                return this
            node = self.expression(exp.Not(this=this))
            node.meta[_INFIX] = True
            return node

        def _parse_is(self, this: exp.Expr | None) -> exp.Expr | None:
            """IS [NOT] NULL, TRUE, FALSE or UNKNOWN, and IS [NOT] DISTINCT FROM: all that Spark has."""
            negate = self._match(TokenType.NOT)
            if self._match_text_seq("DISTINCT", "FROM"):
                klass = exp.NullSafeEQ if negate else exp.NullSafeNEQ
                node = self._build_predicate(klass, this, self._parse_is_rhs(distinct=True))
                node.meta[_WORDS] = True
                return node
            what: exp.Expr | None
            if self._curr and self._curr.token_type == TokenType.UNKNOWN:
                self._advance()
                what = exp.var("UNKNOWN")
            else:
                what = self._parse_null() or self._parse_boolean()
            if what is None:
                self.raise_error("IS takes NULL, TRUE, FALSE, UNKNOWN or [NOT] DISTINCT FROM")
                return None
            return self._parse_column_ops(self._build_predicate(exp.Is, this, what, negate=bool(negate)))

        def _replace_lambda(self, node: exp.Expr | None, expressions: list[exp.Expr]) -> exp.Expr | None:
            """In ``x -> X + 1`` the X is the lambda's variable, not a column: Spark compares the two names
            the way it compares column names, whatever their case."""
            if node:
                names = {e.name.lower() for e in expressions}
                spelled = {c.parts[0].name for c in node.find_all(exp.Column)}
                extra = sorted(n for n in spelled if n.lower() in names)
                expressions = [*expressions, *(exp.to_identifier(n) for n in extra)]
            return super()._replace_lambda(node, expressions)

        def _parse_ordered(
            self, parse_method: t.Callable[[], exp.Expr | None] | None = None
        ) -> exp.Ordered | None:
            this = parse_method() if parse_method else self._parse_disjunction()
            if not this:
                return None
            asc = self._match(TokenType.ASC)
            desc: bool | None = True if self._match(TokenType.DESC) else (False if asc else None)
            first = self._match_text_seq("NULLS", "FIRST")
            last = not first and self._match_text_seq("NULLS", "LAST")
            # Spark's own order when nothing is said: nulls first going up, last going down
            node = self.expression(
                exp.Ordered(this=this, desc=desc, nulls_first=bool(first) or (not last and not desc))
            )
            node.meta[_NULLS] = "FIRST" if first else "LAST" if last else ""
            return node

    class Generator(_WRITER):
        # A WITH inside a subquery stays where it is: Spark reads it there.
        EXPRESSIONS_WITHOUT_NESTED_CTES: t.ClassVar[set] = set()
        TRANSFORMS: t.ClassVar[dict] = {
            **_WRITER.TRANSFORMS,
            Kept: lambda self, e: str(e.this),
            # The stock writer turns QUALIFY and a few more into what plain Spark has: here they stay.
            exp.Select: lambda self, e: self.select_sql(e),
            exp.BitwiseLeftShift: lambda self, e: self.binary(e, "<<"),
            exp.BitwiseRightShift: lambda self, e: self.binary(e, ">>"),
        }

        def literal_sql(self, expression: exp.Literal) -> str:
            value = expression.this or ""
            typed = expression.meta.get(TYPED)
            if typed and typed[1] == value:
                return str(typed[0])
            return text_literal(value) if expression.is_string else str(value)

        def datatype_sql(self, expression: exp.DataType) -> str:
            return str(expression.meta.get(TYPED) or super().datatype_sql(expression))

        def cast_sql(self, expression: exp.Cast, safe_prefix: str | None = None) -> str:
            this, to = self.sql(expression, "this"), self.sql(expression, "to")
            if expression.meta.get(_DCOLON):
                return f"{this}::{to}"
            return f"{safe_prefix or ''}CAST({this} AS {to})"

        def anonymous_sql(self, expression: exp.Anonymous) -> str:
            name = self.sql(expression, "this")
            if expression.meta.get(_BARE):
                # Without brackets Spark reads a column of this name if the table has one, unless ANSI mode
                # is on. With them it is the function everywhere, which is how it was read here.
                return f"{name}()"
            parent = expression.parent
            full_name = isinstance(parent, exp.Dot) and expression is parent.expression
            if not (full_name or isinstance(expression.this, exp.Identifier)):
                # a name in backticks and a full name (catalog.schema.function) stay as they were typed
                name = self.normalize_func(name)
            if expression.meta.get(KEYED):
                return f"{name}({' '.join(self.sql(e) for e in expression.expressions)})"
            return f"{name}({self.format_args(*expression.expressions)})"

        def _in(self, expression: exp.In, word: str) -> str:
            if expression.args.get("query"):
                values = self.sql(expression, "query")
            elif expression.args.get("field"):
                values = self.sql(expression, "field")
            else:
                values = f"({self.expressions(expression, flat=True)})"
            return f"{self.sql(expression, 'this')} {word} {values}"

        def in_sql(self, expression: exp.In) -> str:
            return self._in(expression, "IN")

        def _between(self, expression: exp.Between, word: str) -> str:
            low, high = self.sql(expression, "low"), self.sql(expression, "high")
            return f"{self.sql(expression, 'this')} {word} {low} AND {high}"

        def between_sql(self, expression: exp.Between) -> str:
            return self._between(expression, "BETWEEN")

        def not_sql(self, expression: exp.Not) -> str:
            inner = expression.this
            if expression.meta.get(_INFIX):
                if isinstance(inner, exp.In):
                    return self._in(inner, "NOT IN")
                if isinstance(inner, exp.Between):
                    return self._between(inner, "NOT BETWEEN")
                if isinstance(inner, exp.RegexpLike):
                    return self.binary(inner, "NOT RLIKE")
            return f"NOT {self.sql(expression, 'this')}"

        def nullsafeeq_sql(self, expression: exp.NullSafeEQ) -> str:
            return self.binary(expression, "IS NOT DISTINCT FROM" if expression.meta.get(_WORDS) else "<=>")

        def ordered_sql(self, expression: exp.Ordered) -> str:
            nulls = expression.meta.get(_NULLS)
            if nulls is None:
                return super().ordered_sql(expression)  # not read from text: built by code
            desc = expression.args.get("desc")
            order = " DESC" if desc else (" ASC" if desc is False else "")
            return f"{self.sql(expression, 'this')}{order}{f' NULLS {nulls}' if nulls else ''}"

        def windowspec_sql(self, expression: exp.WindowSpec) -> str:
            if (
                expression.args.get("end")
                or expression.args.get("end_side")
                or expression.args.get("exclude")
            ):
                return super().windowspec_sql(expression)
            # ROWS UNBOUNDED PRECEDING: the short form, which ends at the current row
            start = " ".join(
                s for s in (self.sql(expression, "start"), self.sql(expression, "start_side")) if s
            )
            return f"{self.sql(expression, 'kind')} {start}"


_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\\": "\\\\", "'": "\\'"}


def text_literal(value: object) -> str:
    """``value`` as a Spark SQL text constant that reads back as exactly ``value``. Backslash and quote are
    escaped the way Spark reads them, so a name with a quote in it stays text instead of ending the string.
    A control character is written as three octal digits: ``\\0`` right before a digit would read as another
    character. ``${`` is written ``$\\{``, which reads back as the same two characters: Spark replaces
    ``${name}`` in a statement's text with a setting's value."""
    out: list[str] = []
    for ch in str(value):
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\{ord(ch):03o}")
        else:
            out.append(ch)
    return "'" + "".join(out).replace("${", "$\\{") + "'"


def tokenize(sql: str) -> list[Token]:
    return list(sqlglot.tokenize(sql, read=AsTyped))


def parse(sql: str) -> list[exp.Expr]:
    """Every statement in ``sql``, each read without translating it. Raises the parser's own errors."""
    for tok in tokenize(sql):
        if tok.token_type == TokenType.VAR and "." in tok.text:
            # The tokenizer reads 1.5a as one name. Spark reads the number 1, a dot and the name 5a.
            raise ParseError(f"{tok.text} isn't a number or a name in Spark SQL")
    trees = [tree for tree in sqlglot.parse(sql, read=AsTyped) if tree is not None]
    for tree in trees:
        for call in tree.find_all(exp.Anonymous):
            unit = call.expressions[0] if len(call.expressions) == 3 else None
            if (
                isinstance(unit, exp.Column)
                and call.name.lower() in UNIT_FIRST
                and not isinstance(call.this, exp.Identifier)
                and not unit.table
                and not unit.this.quoted
                and unit.name.upper() in UNITS
            ):
                unit.replace(exp.var(unit.name))
    return trees


def write(tree: exp.Expr) -> str:
    """``tree`` as Spark SQL on one line, without comments. Raises when the tree holds something Spark SQL
    has no words for, instead of leaving it out."""
    return str(tree.sql(dialect=AsTyped, comments=False, unsupported_level=ErrorLevel.RAISE))


# Spellings Spark's grammar reads as one word. AS and a closing semicolon say nothing: ``a b`` names a
# column b the same as ``a AS b``, and where AS can't be left out the parser doesn't read the text at all.
_SAME = {"==": "=", "!=": "<>", "!": "not", "regexp": "rlike", "some": "any", "minus": "except"}
_SILENT = frozenset({"as", ";"})
_BARE_WORDS = frozenset(AsTyped.Parser.NO_PAREN_FUNCTIONS)  # CURRENT_DATE is CURRENT_DATE() here


def words(sql: str) -> list[tuple[str, str]]:
    """``sql`` as the words Spark reads, for comparing two texts: without spacing and comments, keywords and
    names in lower case, a text constant as its value (in pieces or in one, with ' or with "), one spelling
    for the few words that have two, and no AS."""
    out: list[tuple[str, str]] = []
    last: Token | None = None
    tokens = tokenize(sql)
    skip = 0
    for i, tok in enumerate(tokens):
        if skip:
            skip -= 1
            continue
        if last is not None and tok.start <= last.end:
            continue  # part of the number before it: 1.5BD
        last = tok
        if (
            tok.token_type in _BARE_WORDS
            and [x.token_type for x in tokens[i + 1 : i + 3]] == [TokenType.L_PAREN, TokenType.R_PAREN]
            and not (i and tokens[i - 1].token_type == TokenType.DOT)  # a.current_date() is its own function
        ):
            skip = 2  # CURRENT_DATE() is CURRENT_DATE
        if tok.token_type in _TEXTS:
            if out and out[-1][0] == "text":
                out[-1] = ("text", out[-1][1] + tok.text)
            else:
                out.append(("text", tok.text))
        elif tok.token_type == TokenType.IDENTIFIER:
            out.append(("name", tok.text))
        elif tok.token_type == TokenType.NUMBER:
            out.append(("number", sql[tok.start : tok.end + 1].lower()))
        else:
            out.extend(("word", _SAME.get(w, w)) for w in tok.text.lower().split() if w not in _SILENT)
    return out


def same_words(typed: str, written: str) -> bool:
    """Whether ``written`` is ``typed`` word for word (``words``), so Spark reads both the same way. An AS
    that was typed is still there: the parser drops one that no name follows, as in ``a as``, where Spark
    reads a column a that is renamed to "as"."""
    try:
        return words(typed) == words(written) and _renames(typed) <= _renames(written)
    except SqlglotError:
        return False


def _renames(sql: str) -> int:
    return sum(tok.token_type == TokenType.ALIAS for tok in tokenize(sql))


_SIMPLE_TYPE = re.compile(r"(\w+)(?:\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\))?\Z")
_NESTED_TYPE = re.compile(r"(?:ARRAY|MAP|STRUCT)\s*<", re.IGNORECASE)
_INTERVAL_TYPE = re.compile(r"INTERVAL\s+(\w+)(?:\s+TO\s+(\w+))?\Z", re.IGNORECASE)
_SIZED = frozenset({"CHAR", "CHARACTER", "VARCHAR"})  # Spark refuses these without a length


def sized_types(tree: exp.Expr) -> frozenset[str]:
    """The words of the types in ``tree`` that are written with a size, in lower case: ``varchar`` for
    VARCHAR(5). In the text such a type looks like a call."""
    found = set()
    for node in tree.find_all(exp.DataType):
        typed = str(node.meta.get(TYPED) or "")
        simple = _SIMPLE_TYPE.match(typed)
        if simple and "(" in typed:
            found.add(simple.group(1).lower())
    return frozenset(found)


def is_bare(node: exp.Expr | None) -> bool:
    """Whether ``node`` is a function called without brackets, such as CURRENT_DATE."""
    return isinstance(node, exp.Anonymous) and bool(node.meta.get(_BARE))


def bare_words(tree: exp.Expr) -> list[str]:
    """The functions ``tree`` calls without brackets. Text that has one is not written back exactly as it
    was typed: it gets its brackets. Spark reads such a word as a column where the table has one of that
    name, so a caller that knows the columns refuses the text then."""
    return [call.name for call in tree.find_all(exp.Anonymous) if is_bare(call)]


def type_error(node: exp.DataType) -> str | None:
    """Why ``node`` isn't a type as Spark SQL writes one, if it isn't: a word and its size, ``ARRAY<...>``,
    ``MAP<...>``, ``STRUCT<...>`` (whose parts are types of their own) or ``INTERVAL unit [TO unit]``. The
    parser reads the types of other dialects too (TEXT, INT64, DOUBLE PRECISION, TIMESTAMP WITH TIME ZONE)."""
    typed = str(node.meta.get(TYPED) or "")
    if not typed or _NESTED_TYPE.match(typed):
        return None
    interval = _INTERVAL_TYPE.match(typed)
    if interval:
        units = [u.upper() for u in interval.groups() if u]
        return None if all(u in SPAN_UNITS for u in units) else f"{typed} isn't a Spark SQL type"
    simple = _SIMPLE_TYPE.match(typed)
    if simple is None:
        return f"{typed} isn't a type as Spark SQL writes one"
    word = simple.group(1).upper()
    if word not in SPARK_TYPES:
        return f"{word} isn't a Spark SQL type"
    if word in _SIZED and "(" not in typed:
        return f"{word} needs a length, such as {word}(20)"
    return None


# Texts that must come back as they are. With the two lists after them they cover each thing this module
# changes in the parser, so a sqlglot that works another way is noticed before any SQL is checked.
_PROBES = (
    "TO_CHAR(d, 'yyyyMMdd')",
    "a + 1.5BD",
    "a IS NOT NULL AND b NOT IN (1, 2) AND c NOT BETWEEN 1 AND 2 AND d IS NOT TRUE",
    "a <=> b OR a IS NOT DISTINCT FROM b",
    "d - INTERVAL 1 YEAR 2 MONTHS >= DATE '2024-01-05'",
    "CAST(a AS DECIMAL(10, 2)) + b::INT",
    "SUBSTRING(a FROM 2 FOR 3) || TRIM(BOTH 'x' FROM a)",
    "ARRAY(1, 2)[0] + TRANSFORM(arr, x -> x + 1)[0]",
    "ROW_NUMBER() OVER (PARTITION BY a ORDER BY b DESC NULLS LAST, c)",
    "CASE WHEN a LIKE 'x%' THEN CURRENT_DATE() ELSE TIMESTAMPADD(DAY, 1, d) END",
)
# Texts that must not be read at all, and what must be written with brackets.
_NOT_SQL = ("a -> 'b'", "a + NOT b")
_BRACKETS = ("CURRENT_DATE", "CURRENT_DATE()")


def _self_check() -> str | None:
    try:
        for probe in _PROBES:
            trees = parse(probe)
            out = write(trees[0]) if len(trees) == 1 else ""
            if out != probe:
                return f"{probe} is written back as {out}"
        if write(parse(_BRACKETS[0])[0]) != _BRACKETS[1]:
            return f"{_BRACKETS[0]} is not written {_BRACKETS[1]}"
        for text in _NOT_SQL:
            try:
                parse(text)
            except SqlglotError:
                continue
            return f"{text} is read as SQL"
        return None
    except Exception as e:  # anything the parser trips over
        return f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"


_broken = _self_check()
BROKEN: str | None = (
    f"Gaia's SQL reader doesn't fit sqlglot {sqlglot.__version__} ({_broken}): install the sqlglot version "
    "pyproject.toml names"
    if _broken
    else None
)
