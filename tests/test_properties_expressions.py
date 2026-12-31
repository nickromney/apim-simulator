"""Properties of the policy expression engine, one per bug that was fixed in it.

Each test names the commit that fixed the bug it generalises. The example tests
written with each fix stay where they are; these state the rule the example was
an instance of and let Hypothesis look for other instances.
"""

from __future__ import annotations

import keyword
import math
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from hypothesis import Phase, assume, given, settings
from hypothesis import strategies as st

from app.apim_expr import (
    InvalidCastError,
    build_expression_context,
    evaluate_apim_condition,
    evaluate_apim_expression,
)
from app.apim_expr_runtime import ALLOWED_FUNCTIONS
from app.apim_expr_translate import translate
from app.policy import PolicyRequest


def _context(**overrides: Any):
    fields: dict[str, Any] = {"method": "GET", "path": "/api/items", "query": {}, "headers": {}, "variables": {}}
    fields.update(overrides)
    return build_expression_context(PolicyRequest(**fields))


def _evaluate(expression: str, **overrides: Any) -> Any:
    return evaluate_apim_expression(expression, _context(**overrides))


@contextmanager
def _must_finish(seconds: float = 1.0) -> Iterator[None]:
    """Turn a hang into a failure. The bug this guards was an infinite loop, which no assertion can see."""

    def _expired(signum: int, frame: Any) -> None:
        raise AssertionError(f"did not finish within {seconds}s")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


# --- fdb65da: a stray closing brace was parsed forever ----------------------------

# A hang costs a full timeout per example, so a failure is reported unshrunk.
_NO_SHRINK = settings(deadline=None, phases=[Phase.explicit, Phase.reuse, Phase.generate])

_BLOCK_TOKENS = st.sampled_from(
    ["{", "}", ";", "return a;", "var a = 1;", "a = 1;", "if (a)", "else", "foreach (var x in a)", "(", ")", '"', "a"]
)


@_NO_SHRINK
@given(st.lists(_BLOCK_TOKENS, max_size=10).map(" ".join))
def test_translating_any_block_text_finishes(body: str) -> None:
    with _must_finish():
        try:
            translate("@{" + body + "}")
        except (SyntaxError, ValueError):
            pass


_STATEMENTS = st.lists(
    st.sampled_from(["var a = 1;", "a = a + 1;", "if (true) { a = 2; }", "if (false) { return 0; } else { a = 3; }"]),
    max_size=4,
)


@_NO_SHRINK
@given(_STATEMENTS, st.data())
def test_a_closing_brace_with_nothing_open_is_refused_wherever_it_falls(
    statements: list[str], data: st.DataObject
) -> None:
    program = ["var a = 0;", *statements, "return a;"]
    assert isinstance(_evaluate("@{ " + " ".join(program) + " }"), int)

    position = data.draw(st.integers(min_value=0, max_value=len(program)))
    stray = [*program[:position], "}", *program[position:]]
    with _must_finish(), pytest.raises(SyntaxError, match="Unexpected '}' in multi-statement expression"):
        _evaluate("@{ " + " ".join(stray) + " }")


# --- fdb65da: return, if and else were recognised by prefix ------------------------

_CSHARP_KEYWORDS = {"return", "if", "else", "for", "foreach", "var", "in", "true", "false", "null", "new"}


@st.composite
def _keyword_prefixed_names(draw: st.DrawFn) -> str:
    prefix = draw(st.sampled_from(["return", "if", "else", "for", "foreach", "var"]))
    suffix = draw(st.text(alphabet="abcdxyzRV_019", min_size=1, max_size=5))
    name = prefix + suffix
    assume(name not in _CSHARP_KEYWORDS and name not in ALLOWED_FUNCTIONS and not keyword.iskeyword(name))
    return name


@given(_keyword_prefixed_names(), st.integers(-50, 50), st.integers(-50, 50), st.booleans())
def test_a_local_whose_name_starts_with_a_keyword_is_an_ordinary_local(
    name: str, start: int, step: int, branch: bool
) -> None:
    block = (
        f"@{{ var {name} = {start}; {name} = {name} + ({step}); "
        f"if ({str(branch).lower()}) {{ {name} = {name} + 1; }} else {{ {name} = {name} - 1; }} "
        f"return {name}; }}"
    )
    assert _evaluate(block) == start + step + (1 if branch else -1)


@given(_keyword_prefixed_names())
def test_assigning_a_local_named_like_return_does_not_count_as_returning(name: str) -> None:
    with pytest.raises(ValueError, match="must return on all code paths"):
        _evaluate(f"@{{ var {name} = 1; {name} = 2; }}")


# --- 923cb90: an expression opening with a negation raised IndentationError --------
#
# Rendered with C# precedence (! over == over && over ||) and compared with the
# value computed here.

_OR, _AND, _EQUALITY, _UNARY = 0, 1, 2, 3


def _wrap(operand: tuple[str, bool, int], needed: int) -> str:
    text, _, level = operand
    return text if level >= needed else f"({text})"


def _operand(operand: tuple[str, bool, int]) -> str:
    return _wrap(operand, _UNARY)


@st.composite
def _booleans(draw: st.DrawFn, depth: int = 3) -> tuple[str, bool, int]:
    if depth == 0 or draw(st.integers(0, 4)) == 0:
        value = draw(st.booleans())
        return str(value).lower(), value, _UNARY
    kind = draw(st.sampled_from(["not", "and", "or", "eq", "ne", "parens"]))
    left = draw(_booleans(depth=depth - 1))
    if kind == "not":
        return "!" + _operand(left), not left[1], _UNARY
    if kind == "parens":
        return f"({left[0]})", left[1], _UNARY
    right = draw(_booleans(depth=depth - 1))
    space = draw(st.sampled_from(["", " "]))
    if kind == "and":
        return f"{_wrap(left, _AND)}{space}&&{space}{_wrap(right, _AND)}", left[1] and right[1], _AND
    if kind == "or":
        return f"{_wrap(left, _OR)}{space}||{space}{_wrap(right, _OR)}", left[1] or right[1], _OR
    operator, value = ("==", left[1] == right[1]) if kind == "eq" else ("!=", left[1] != right[1])
    return f"{_wrap(left, _UNARY)}{space}{operator}{space}{_operand(right)}", value, _EQUALITY


@given(_booleans())
def test_boolean_expressions_have_their_csharp_value(expression: tuple[str, bool, int]) -> None:
    text, expected, _ = expression
    assert _evaluate(f"@({text})") is expected
    assert evaluate_apim_condition(f"@({text})", _context()) is expected


@given(_booleans(depth=2))
def test_an_expression_may_open_with_a_negation(expression: tuple[str, bool, int]) -> None:
    text, expected, _ = expression
    assert _evaluate(f"@(!({text}))") is (not expected)
    assert _evaluate(f"@{{ return !({text}); }}") is (not expected)


@pytest.mark.parametrize("expression", ["@(true != !true)", "@(true == !false)", "@(!!true)", "@(true==!false)"])
def test_a_negation_may_be_an_operand(expression: str) -> None:
    assert _evaluate(expression) is True


# --- f02e6ca: operators were rewritten inside string literals ----------------------

_LITERAL_TEXT = st.lists(
    st.sampled_from([*"ab &|!=<>?:.,;(){}[]+-*/%@$#' ", "true", "false", "null", "&&", "||", "!=", "??"]),
    max_size=12,
).map("".join)


@given(_LITERAL_TEXT)
def test_a_string_literal_is_returned_exactly_as_written(text: str) -> None:
    assert _evaluate(f'@("{text}")') == text


@given(_LITERAL_TEXT, _LITERAL_TEXT)
def test_operators_inside_string_operands_are_left_alone(left: str, right: str) -> None:
    assert _evaluate(f'@("{left}" + "{right}")') == left + right
    assert _evaluate(f'@("{left}" == "{right}")') is (left == right)


# Text a verbatim literal holds as written: backslashes are not escapes, and "" is one quote.
_VERBATIM_TEXT = st.lists(st.sampled_from([*"ab &|!=<>?:.,;(){}+-@' ", "\\", "\\n", '"']), max_size=10).map("".join)


@given(_VERBATIM_TEXT)
def test_a_verbatim_literal_is_returned_exactly_as_written(text: str) -> None:
    written = text.replace('"', '""')
    assert _evaluate(f'@(@"{written}")') == text
    assert _evaluate(f'@("a@" + @"{written}")') == "a@" + text


# --- f02e6ca: integer division did not truncate ------------------------------------


@given(st.integers(-10_000, 10_000), st.integers(-10_000, 10_000).filter(bool))
def test_integer_division_truncates_towards_zero(dividend: int, divisor: int) -> None:
    quotient = abs(dividend) // abs(divisor)
    expected = quotient if (dividend < 0) == (divisor < 0) else -quotient
    result = _evaluate(f"@(({dividend}) / ({divisor}))")
    assert result == expected
    assert isinstance(result, int)


_BIG = st.integers(-(10**30), 10**30)


@given(_BIG, _BIG.filter(bool))
def test_quotient_and_remainder_rebuild_the_dividend_and_the_remainder_takes_its_sign(
    dividend: int, divisor: int
) -> None:
    quotient = _evaluate(f"@(({dividend}) / ({divisor}))")
    remainder = _evaluate(f"@(({dividend}) % ({divisor}))")

    assert quotient * divisor + remainder == dividend
    assert abs(remainder) < abs(divisor)
    assert remainder == 0 or (remainder < 0) == (dividend < 0)


@given(st.integers(-1000, 1000), st.integers(-1000, 1000).filter(bool))
def test_a_remainder_of_doubles_takes_the_sign_of_the_dividend(dividend: int, divisor: int) -> None:
    value = float(f"{dividend}.5")

    remainder = _evaluate(f"@(({dividend}.5) % ({divisor}.0))")

    assert isinstance(remainder, float)
    assert abs(remainder) < abs(divisor)
    assert (remainder < 0) == (value < 0)
    assert math.isclose((value - remainder) / divisor, round((value - remainder) / divisor))


# --- f02e6ca: conditions accepted values that are not Boolean ----------------------


@given(st.one_of(st.integers(-5, 5).map(str), st.sampled_from(['"true"', '"false"', '""', "null", "1.5"])))
def test_a_condition_that_is_not_boolean_is_refused(literal: str) -> None:
    with pytest.raises(ValueError, match="condition must evaluate to Boolean"):
        evaluate_apim_condition(f"@({literal})", _context())
    with pytest.raises(ValueError, match="condition must evaluate to Boolean"):
        _evaluate(f"@{{ if ({literal}) {{ return 1; }} return 0; }}")


# --- f02e6ca: {{ and }} were not escapes in interpolated strings -------------------
# --- 923cb90: the scanner's guard against "{{" was dead code ------------------------

_INTERPOLATION_PIECES = st.lists(
    st.one_of(
        st.text(alphabet="ab {}", min_size=1, max_size=6).map(lambda text: ("text", text)),
        st.integers(0, 99).map(lambda number: ("hole", number)),
    ),
    max_size=6,
)


@given(_INTERPOLATION_PIECES)
def test_doubled_braces_in_an_interpolated_string_are_literal_braces(pieces: list[tuple[str, Any]]) -> None:
    source = "".join(
        value.replace("{", "{{").replace("}", "}}") if kind == "text" else f"{{{value} + 0}}" for kind, value in pieces
    )
    rendered = "".join(str(value) for _, value in pieces)
    assert _evaluate(f'@($"{source}")') == rendered


# --- 87d0363: a whole double printed with a fraction -------------------------------


@given(st.integers(-(10**12), 10**12))
def test_a_whole_double_prints_without_a_fraction(number: int) -> None:
    assert _evaluate(f"@((({number}.0)).ToString())") == str(number)


@given(st.integers(-(10**6), 10**6), st.sampled_from([0.5, 0.25, 0.125]))
def test_a_double_with_a_fraction_keeps_it(number: int, fraction: float) -> None:
    value = number + fraction
    assert _evaluate(f"@((({value!r})).ToString())") == repr(value)


# --- 87d0363: a typed variable lookup converted a value of another type ------------

_STORED = st.one_of(st.text(max_size=5), st.integers(-9, 9), st.booleans(), st.floats(-9, 9, allow_nan=False))
_TYPES: dict[str, tuple[type, Any]] = {
    "string": (str, None),
    "bool": (bool, False),
    "int": (int, 0),
    "double": (float, 0.0),
}


@given(_STORED, st.sampled_from(sorted(_TYPES)))
def test_a_typed_lookup_returns_only_a_value_of_that_type(stored: Any, type_name: str) -> None:
    expected_type, _ = _TYPES[type_name]
    expression = f'@(context.Variables.GetValueOrDefault<{type_name}>("v"))'
    if type(stored) is expected_type:
        result = _evaluate(expression, policy_variables={"v": stored})
        assert result == stored and type(result) is expected_type
    else:
        with pytest.raises(InvalidCastError, match="Unable to convert context variable `v`"):
            _evaluate(expression, policy_variables={"v": stored})


@given(_STORED)
def test_an_object_lookup_takes_any_stored_type(stored: Any) -> None:
    result = _evaluate('@(context.Variables.GetValueOrDefault<object>("v"))', policy_variables={"v": stored})
    assert result == stored and type(result) is type(stored)


@given(st.sampled_from(sorted(_TYPES)))
def test_a_lookup_with_no_default_gives_the_types_default(type_name: str) -> None:
    _, default = _TYPES[type_name]
    result = _evaluate(f'@(context.Variables.GetValueOrDefault<{type_name}>("missing"))')
    assert result == default and type(result) is type(default)


# --- d8a032e: compiled expressions are cached, and must not keep request data ------

_HEADER_VALUES = st.text(alphabet="abc123-", min_size=1, max_size=6)


@given(st.lists(st.one_of(st.none(), _HEADER_VALUES), min_size=1, max_size=6))
def test_a_cached_expression_reads_the_request_it_is_given(values: list[str | None]) -> None:
    expression = '@(context.Request.Headers.GetValueOrDefault("x-key", "missing"))'
    for value in values:
        headers = {} if value is None else {"x-key": value}
        assert _evaluate(expression, headers=headers) == (value or "missing")


@given(st.lists(st.integers(-99, 99), min_size=2, max_size=5))
def test_a_cached_block_starts_each_run_with_fresh_locals(starts: list[int]) -> None:
    for start in starts:
        block = '@{ var total = context.Variables.GetValueOrDefault<int>("start"); total = total + 1; return total; }'
        assert _evaluate(block, policy_variables={"start": start}) == start + 1
