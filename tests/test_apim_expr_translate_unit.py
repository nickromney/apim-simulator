"""Unit tests for the C#-to-Python expression translator, one case per rule or refusal.

Accepted equivalents (mutmut keys under `app.apim_expr_translate.`):

- `x__interpolation_end__mutmut_3`, `x__top_level_tokens__mutmut_9`,
  `x__translate_nested_groups__mutmut_4`, `x__balanced_end__mutmut_3`,
  `x__simple_statement_end__mutmut_8`, `x__assignment_split__mutmut_8` and
  `x__last_index_start__mutmut_8` start the open-quote marker as `None` instead
  of `""`. It is only tested for truth until a quote character replaces it.
- `x__rewrite_outside_strings__mutmut_2`, `x__split_top_level__mutmut_3` and
  `x__mask_strings__mutmut_19` slice from `None` instead of 0, which is the same place.
- `x__rewrite_outside_strings__mutmut_19` looks for the `@` from the start of the
  text. Only the character before the quote matters, and right after a literal
  that is a closing quote, never an `@`.
- `x__closing__mutmut_8` counts depth downwards instead of upwards. The only
  question asked of the depth is whether it is zero.
- `x__rewrite_one_initialiser__mutmut_8` and `_9` rename the "anonymous" kind,
  which is never compared: it is what is left after "sized", "array" and "list".
- `x__translate_code_fragment__mutmut_171`, `_172`, `_184` and `_198` change the
  case of a pattern compiled with `re.IGNORECASE`.
- `x_interpolation_parts__mutmut_9` never reuses the split it made, so the text is
  split again, lazily, into the same pieces.
"""

from __future__ import annotations

import ast

import pytest
from node_ids import plain

from app import apim_expr_translate as translator
from app.apim_expr_translate import (
    Block,
    Declare,
    Effect,
    For,
    Foreach,
    If,
    LocalTarget,
    Return,
    Update,
)


def _statement(text: str):
    return translator._parse_statement(text, 0)[0]


def _tree(python: str) -> str:
    """The parsed form, so spacing the translator leaves behind does not matter."""
    return ast.dump(ast.parse(python, mode="eval"))


def _refusal(error: type[Exception], call, *args: object) -> str:
    with pytest.raises(error) as caught:
        call(*args)
    return str(caught.value)


def test_unclosed_verbatim_string_is_refused() -> None:
    assert _refusal(ValueError, translator._verbatim_end, "abc", 0) == "Unclosed verbatim string"


@pytest.mark.parametrize("type_name", ["string", "byte[]"])
def test_a_typed_get_value_or_default_keeps_its_method(type_name: str) -> None:
    source = f'claims.GetValueOrDefault<{type_name}>("k")'
    assert translator._translate_code_fragment(source) == 'claims.GetValueOrDefault("k")'


@pytest.mark.parametrize("literal", ["'!'", "'&'", "'\"'"], ids=["not", "and", "double quote"])
def test_operators_inside_a_character_literal_are_text(literal: str) -> None:
    translated = translator._translate_expression(f"a.Replace({literal}, b) && c")
    assert _tree(translated) == _tree(f"a.Replace({literal}, b) and c")


def test_unclosed_bracket_is_named_in_the_refusal() -> None:
    assert _refusal(SyntaxError, translator._closing, "[1", 0, "[", "]") == "Unclosed '[' in expression"


def test_anonymous_member_value_may_contain_a_comparison() -> None:
    assert translator._anonymous_members("a = x == y") == '("a", x == y)'


def test_empty_anonymous_member_is_skipped_and_later_ones_kept() -> None:
    assert translator._anonymous_members("a = 1,, b = 2") == '("a", 1), ("b", 2)'


def test_anonymous_member_name_may_start_with_a_capital() -> None:
    assert translator._anonymous_members("Name = 1") == '("Name", 1)'


@pytest.mark.parametrize("member", ["a.b = 1", "x"])
def test_anonymous_member_without_a_plain_name_and_value_is_refused(member: str) -> None:
    assert _refusal(SyntaxError, translator._anonymous_members, member) == "Unsupported anonymous type member"


def test_an_implicitly_typed_array_has_no_element_type() -> None:
    assert translator._rewrite_initialisers("new[] {1}") == '_new_array("", [1])'


@pytest.mark.parametrize("source", ["foreach(var x in items) y = x;", "foreach (var x in items) y = x;"])
def test_foreach_header_may_follow_the_keyword_directly(source: str) -> None:
    statement = _statement(source)
    assert isinstance(statement, Foreach)
    assert (statement.variable, statement.iterable) == ("x", "items")


def test_for_with_an_empty_header_loops_on_true_with_no_initializer_or_update() -> None:
    assert _statement("for(;;) return 1;") == For(None, "true", None, Block((Return("1"),)))


@pytest.mark.parametrize("source", ["for", "foreach", "for x)"])
def test_loop_without_a_parenthesised_header_is_refused(source: str) -> None:
    assert _refusal(SyntaxError, _statement, source) == "loop requires a header in parentheses"


def test_for_header_with_a_missing_part_is_refused() -> None:
    message = _refusal(SyntaxError, _statement, "for(;) return 1;")
    assert message == "for loop requires an initializer, a condition and an update"


def test_if_and_else_need_no_spaces() -> None:
    assert _statement("if(a)return 1;else{return 2;}") == If("a", Block((Return("1"),)), Block((Return("2"),)))


def test_if_without_else_has_no_alternative() -> None:
    assert _statement("if (a) { return 1; }") == If("a", Block((Return("1"),)), None)


@pytest.mark.parametrize("source", ["if", "if a"])
def test_if_without_a_condition_is_refused(source: str) -> None:
    assert _refusal(SyntaxError, _statement, source) == "if statement requires a condition"


def test_block_keeps_its_first_statement() -> None:
    assert _statement("{return 1;}") == Block((Return("1"),))


def test_semicolon_in_a_character_literal_does_not_end_the_statement() -> None:
    assert _statement("return ';';") == Return("';'")


def test_closing_brace_ends_a_statement_without_a_semicolon() -> None:
    assert translator._simple_statement_end("x}", 0) == 1


@pytest.mark.parametrize(
    ("source", "call"),
    [("throw x", "_throw(x)"), ("throw(x)", "_throw((x))")],
)
def test_throw_is_a_call_run_for_its_effect(source: str, call: str) -> None:
    assert translator._simple(source) == Effect(call, None, None, True)


def test_a_declaration_is_not_mistaken_for_throw() -> None:
    assert translator._simple("var x = 1") == Declare("x", "1")


@pytest.mark.parametrize(("source", "expression"), [("n++", "n + 1"), ("n --", "n - 1")])
def test_increment_and_decrement_compute_the_new_value(source: str, expression: str) -> None:
    assert translator._update(source) == Update("n", expression)


def test_mixed_step_operator_is_not_an_update() -> None:
    assert translator._update("n+-") is None


def test_a_local_name_may_start_with_a_capital() -> None:
    assert translator._target("Name") == LocalTarget("Name")


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("a=b", ("a", "b")),
        ("X=1", ("X", "1")),
        ("a=X", ("a", "X")),
        ("(a).b = 1", ("(a).b", "1")),
        ('"a=b" = 1', ('"a=b"', "1")),
        ("'a=b' = 1", ("'a=b'", "1")),
        ("a[k = 1] = 2", ("a[k = 1]", "2")),
    ],
)
def test_assignment_splits_at_the_first_top_level_single_equals(text: str, parts: tuple[str, str]) -> None:
    assert translator._assignment_split(text) == parts


@pytest.mark.parametrize("text", ["a == b", "= x", "a ="])
def test_text_without_an_assignment_is_not_split(text: str) -> None:
    assert translator._assignment_split(text) is None


@pytest.mark.parametrize(
    ("target", "start"),
    [
        ("a", -1),
        ("(a)[0]", 3),
        ("f(x)[0]", 4),
        ("({})[0]", 4),
        ('x["["][0]', 6),
        ("x['['][0]", 6),
        ("a[b[0]]", 1),
    ],
)
def test_last_index_start_finds_the_final_top_level_bracket(target: str, start: int) -> None:
    assert translator._last_index_start(target) == start


def test_return_in_only_the_else_branch_does_not_cover_all_paths() -> None:
    source = "@{ if (a) { var x = 1; } else { return 2; } }"
    message = _refusal(ValueError, translator.translate, source)
    assert message == "Multi-statement expression must return on all code paths."


def test_a_throw_ends_its_path_as_a_return_does() -> None:
    program = translator.translate("@{ if (a) { return 1; } else throw x; }")
    assert program.statements == (If("a", Block((Return("1"),)), Block((Effect("_throw(x)", None, None, True),))),)


def test_an_else_block_directly_after_its_keyword_keeps_its_brace() -> None:
    program = translator.translate("@{ if (a) { return 1; } else{ return 2; } }")
    assert program.statements == (If("a", Block((Return("1"),)), Block((Return("2"),))),)


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("a ? 1 : 2", "(1 if a else 2)"),
        ("a ? b ? 1 : 2 : 3", "((1 if b else 2) if a else 3)"),
        ("a ? b ? c ? 1 : 2 : 3 : 4", "(((1 if c else 2) if b else 3) if a else 4)"),
        ("a ? 1 : b ? 2 : 3", "(1 if a else (2 if b else 3))"),
        ("a ?? b ?? c", "_csharp_coalesce(a, _csharp_coalesce(b, c))"),
        ("x[a ? 1 : 2]", "x[(1 if a else 2)]"),
        ("f(b, a ? 1 : 2)", "f(b, (1 if a else 2))"),
        ("f(a ? ')' : 2)", "f((')' if a else 2))"),
        ("f(a ? \")\" : '\\'')", "f((\")\" if a else '\\''))"),
        ("X => X ? 1 : 2", "lambda X: (1 if X else 2)"),
        ("(X) => X ? 1 : 2", "lambda X: (1 if X else 2)"),
        ("(A, B) => A ? 1 : B", "lambda A, B: (1 if A else B)"),
        ("a != b", "a != b"),
        ("a==!b", "a==~b"),
        ("1M", '_decimal("1")'),
        ("1m", '_decimal("1")'),
        ("1D", '_double("1")'),
        ("5L", "_long(5)"),
        ("5l", "_long(5)"),
        ("5.ToString()", "(5).ToString()"),
        ('int.Parse("5")', '_parse_int("5")'),
        ('long.Parse("5")', '_parse_long("5")'),
        ('System.Int64.Parse("5")', '_parse_long("5")'),
        ("System.Net.WebUtility.UrlEncode(a)", "WebUtility.UrlEncode(a)"),
        ("System.Text.RegularExpressions.Regex.Escape(a)", "Regex.Escape(a)"),
        ("body.AsString(preserveContent: true)", "body.AsString(True)"),
        ("body.AsString(PreserveContent: True)", "body.AsString(True)"),
        ("a.Split(b)", "a.__renamed_split(b)"),
        ("new Dictionary<string, int>()", "_new_dict()"),
        ("a+'b'+C.D", "a+'b'+C.D"),
        ('@"a\\"', "'a\\\\'"),
        ('new [] {"}", @"\\", \'}\', "{"}', '_new_array("", ["}", \'\\\\\', \'}\', "{"])'),
    ],
    ids=plain,
)
def test_an_operator_or_member_is_rewritten_for_python(source: str, translated: str) -> None:
    assert _tree(translator._translate_expression(source)) == _tree(translated)


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        ("a'{'b", "a' 'b"),
        ('"{""}"', '" "" "'),
        ('"\\"{"}', '"   "}'),
        ('@"{\\"}', '@"  "}'),
        ('f(@"\\", "}")', 'f(@" ", " ")'),
        ("@'\\''}", "@'  '}"),
        ('a"\\"}"', 'a"   "'),
        ('"{', '"{'),
    ],
    ids=["character", "adjacent", "escaped quote", "verbatim", "verbatim argument", "at sign", "later", "unclosed"],
)
def test_the_content_of_a_literal_is_blanked_and_its_quotes_kept(text: str, masked: str) -> None:
    assert translator._mask_strings(text) == masked


def test_an_unclosed_literal_ends_at_the_last_character() -> None:
    assert translator._string_end('"abc', 0) == 3


def test_a_backslash_carries_the_next_character_with_it() -> None:
    assert translator._advance_quoted('\\""', 0, '"') == (2, '"')


def test_brackets_and_what_they_hold_are_not_top_level() -> None:
    assert list(translator._top_level_tokens("a(b)[c]d")) == [(0, "a"), (7, "d")]


def test_a_conditional_without_its_colon_is_refused() -> None:
    message = _refusal(SyntaxError, translator._translate_expression, "a ? b")
    assert message == "Conditional operator is missing ':'"


def test_an_expression_may_hold_199_initialisers() -> None:
    accepted = ",".join(["new[] {1}"] * 199)

    assert translator._rewrite_initialisers(accepted).count("_new_array") == 199
    message = _refusal(SyntaxError, translator._rewrite_initialisers, accepted + ",new[] {1}")
    assert message == "Too many initialisers in one expression"


@pytest.mark.parametrize("bracket", ["(", "(a"])
def test_an_unclosed_group_names_its_bracket(bracket: str) -> None:
    message = _refusal(SyntaxError, translator._balanced_end, bracket, 0, "(", ")")
    assert message == "Unclosed '(' in multi-statement expression"


def test_a_stray_closing_brace_is_refused() -> None:
    message = _refusal(SyntaxError, translator.translate, "@{ return 1; } }")
    assert message == "Unexpected '}' in multi-statement expression"


@pytest.mark.parametrize(
    "source",
    ["lambda: 1", "lambda a, b, c: 1", "lambda a, /: 1", "lambda a, *, b: 1", "lambda a, *b: 1", "lambda a, **b: 1"]
    + ["lambda a=1: 1"],
)
def test_a_python_lambda_that_csharp_cannot_write_is_refused(source: str) -> None:
    message = _refusal(ValueError, translator._validate_ast, source)
    assert message == "Unsupported lambda: use a single parameter, as in x => x.Length > 0"


def test_a_lambda_parameter_cannot_be_private() -> None:
    message = _refusal(ValueError, translator._validate_ast, "lambda _a: 1")
    assert message == "Lambda parameters cannot start with an underscore"


def test_pythons_power_operator_is_refused() -> None:
    assert _refusal(ValueError, translator._validate_ast, "2 ** 3") == "Unsupported expression syntax: Pow"


def test_the_pieces_before_an_unclosed_hole_are_handed_over_first() -> None:
    pieces = iter(translator.interpolation_parts('$"a{b}{"') or ())

    assert [next(pieces), next(pieces)] == [("a", False), ("b", True)]
    assert _refusal(ValueError, next, pieces) == "Unclosed interpolation expression"
