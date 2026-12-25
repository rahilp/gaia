"""A pattern in SQL keeps its backslashes (D-238): Spark drops a lone one, and "no spaces" became "no letter s"."""

import pytest

from gaia.domain.contracts import KPIDraftResponse, RuleSpec
from gaia.domain.sql_patterns import keep_escapes


@pytest.mark.parametrize(
    ("written", "meant"),
    [
        (r"C RLIKE '^[^@\s]+@[^@\s]+\.[a-z]+$'", r"C RLIKE '^[^@\\s]+@[^@\\s]+\\.[a-z]+$'"),
        (r"C RLIKE '^\\d+$'", r"C RLIKE '^\\d+$'"),  # written the way Spark needs it already
        (r"C RLIKE r'^\d+$'", r"C RLIKE r'^\d+$'"),  # a raw constant keeps its backslashes
        (r"NOT c REGEXP '\w'", r"NOT c REGEXP '\\w'"),
        (r"regexp_replace(c, '\D', '\n')", r"regexp_replace(c, '\\D', '\n')"),  # only the pattern
        (
            r"regexp_replace(upper(concat(a, 'x\d')), '\s+', ' ')",
            r"regexp_replace(upper(concat(a, 'x\d')), '\\s+', ' ')",
        ),
        (r"c = 'a\sb' AND c LIKE '10\%'", r"c = 'a\sb' AND c LIKE '10\%'"),
        (r"split(c, '\|')[0] = 'it\'s'", r"split(c, '\\|')[0] = 'it\'s'"),
        ("a > 1", "a > 1"),
    ],
)
def test_only_a_lone_backslash_in_a_pattern_is_doubled(written, meant):
    assert keep_escapes(written) == meant
    assert keep_escapes(meant) == meant


def test_what_the_model_and_people_write_is_repaired_where_it_comes_in():
    rule = RuleSpec(id="x", type="custom_sql", params={"row_condition": r"e RLIKE '^\S+$'", "columns": ["e"]})
    assert rule.params == {"row_condition": r"e RLIKE '^\\S+$'", "columns": ["e"]}
    sql = KPIDraftResponse.model_validate(
        {"expression_sql": r"count_if(c RLIKE '\d')", "definition": "d"}
    ).expression_sql
    assert sql == r"count_if(c RLIKE '\\d')"
