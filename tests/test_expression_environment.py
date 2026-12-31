"""An evaluation builds only the per-evaluation helpers its compiled code names.

The reference is the full environment (`bound=None`), which builds every
helper as every evaluation did before. Each case runs both ways on fresh
requests and must give the same value or the same failure, and leave the
request in the same state.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

import app.apim_expr as apim_expr
from app.apim_expr import build_expression_context, evaluate_apim_expression
from app.apim_expr_runtime import BOUND_HELPER_NAMES, build_environment, names_loaded
from app.apim_expr_translate import bound_helpers_used, compile_expression
from app.policy import PolicyRequest

_CASES = [
    '@(context.Request.Headers.GetValueOrDefault("x-n", "0"))',
    '@(int.TryParse(context.Request.Headers.GetValueOrDefault("x-n", ""), out var n) && n > 3)',
    '@(long.TryParse("12", out var big) ? big : 0)',
    "@{ var n = 0; return \"1,x,3\".Split(',').Count(s => int.TryParse(s, out n)); }",
    "@{ var n = 0; var seen = \"1,x,3\".Split(',').Where(s => int.TryParse(s, out n)).ToList(); return n + seen.Count; }",
    '@{ string v; if (context.Request.Headers.TryGetValue("x-n", out v)) { return v; } return "none"; }',
    '@{ Jwt jwt; var ok = context.Request.Headers.GetValueOrDefault("Authorization","").TryParseJwt(out jwt); return ok; }',
    '@(context.Variables.ContainsKey("count") ? context.Variables["count"] : "none")',
    '@($"n={context.Request.Headers.GetValueOrDefault("x-n", "")} {int.TryParse("4", out var four)}")',
    "@{ var total = 0; foreach (var s in \"1,2,x\".Split(',')) { int k; if (int.TryParse(s, out k)) { total += k; } } return total; }",
    '@(int.TryParse("x", out var _hidden))',
    "@(context.Request.Body.As<string>())",
    "@(Guid.NewGuid().ToString().Length)",
    "@(missing)",
]


def _request() -> PolicyRequest:
    return PolicyRequest(
        method="POST",
        path="/api/items",
        query={"page": "2"},
        headers={"x-n": "5", "Authorization": "Bearer x"},
        variables={},
        policy_variables={"count": "7"},
        body=b"payload",
    )


def _outcome(expression: str) -> tuple[Any, ...]:
    request = _request()
    try:
        value: Any = evaluate_apim_expression(expression, build_expression_context(request))
    except Exception as exc:  # noqa: BLE001 - the failure is the observable result
        value = (type(exc).__name__, str(exc))
    return value, request.body, dict(request.variables), dict(request.policy_variables)


def _full_environment(context: Any, scope: dict[str, Any], bound: Any = None) -> dict[str, object]:
    return build_environment(context, scope)


@pytest.mark.parametrize("expression", _CASES)
def test_selective_binding_gives_what_the_full_environment_gives(expression: str) -> None:
    selective = _outcome(expression)
    with patch.object(apim_expr, "build_environment", _full_environment):
        full = _outcome(expression)
    assert selective == full


@pytest.mark.parametrize(
    "expression",
    [
        'context.Request.Headers.GetValueOrDefault("x-n", "0")',
        "\"1,x\".Split(',').Count(s => int.TryParse(s, out n))",
        'context.Request.Headers.TryGetValue("x", out v) && long.TryParse(v, out m) && m.ToString().TryParseJwt(out j)',
    ],
)
def test_every_name_the_code_loads_resolves_as_in_the_full_environment(expression: str) -> None:
    names = frozenset({"n", "v", "m", "j"})
    code = compile_expression(expression, names)
    context = build_expression_context(_request())
    scope = {"n": 0, "v": "", "m": 0, "j": None}
    full = build_environment(context, dict(scope))
    selective = build_environment(context, dict(scope), bound_helpers_used(expression, names))
    for name in names_loaded(code):
        assert (name in full) == (name in selective), name
        if name in full and name not in BOUND_HELPER_NAMES:
            assert selective[name] is full[name], name
    assert selective["__builtins__"] == {}
    assert set(selective) <= set(full)


def test_helper_names_are_found_inside_lambdas() -> None:
    expression = "\"1,x\".Split(',').Count(s => int.TryParse(s, out n))"
    code = compile_expression(expression, frozenset({"n"}))
    assert "_try_parse_int32" not in code.co_names  # only the lambda's code names it
    assert bound_helpers_used(expression, frozenset({"n"})) == {"_try_parse_int32"}


def test_an_expression_without_out_helpers_builds_none() -> None:
    assert bound_helpers_used("context.Request.Method", frozenset()) == frozenset()
    environment = build_environment(build_expression_context(_request()), {}, frozenset())
    assert BOUND_HELPER_NAMES.isdisjoint(environment)


def test_the_base_environment_is_not_changed_by_an_evaluation() -> None:
    from app.apim_expr_runtime import _BASE_ENVIRONMENT

    before = dict(_BASE_ENVIRONMENT)
    evaluate_apim_expression(
        '@{ var n = 0; var ok = int.TryParse("3", out n); return n; }', build_expression_context(_request())
    )
    assert _BASE_ENVIRONMENT == before
    assert _BASE_ENVIRONMENT["context"] is None
