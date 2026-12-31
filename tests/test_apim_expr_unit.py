"""Unit tests for the APIM expression evaluator.

The gateway reaches `app.apim_expr` through policy documents, which exercises
the translation table only where some policy happens to use it. These drive the
module directly: one case per translation rule, per validation refusal, and per
branch of the request normaliser.

Accepted equivalents (mutmut keys under `app.apim_expr.`):

- `xǁCalloutBodyǁ__init____mutmut_4` starts the consumed flag as `None`, which is
  as false as `False`.
- `xǁ_ExpressionApiǁof__mutmut_13` passes `None` as the fallback host. Neither it
  nor `""` replaces the URL's own host.
- `x__backend_path__mutmut_29` gives an API without a path the prefix "XXXX". A
  request path starts with "/", so it matches no more than `""` does.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest

from app import apim_expr
from app.apim_expr import (
    _GATEWAY_FACTS,
    CalloutBody,
    CalloutResponse,
    ExpressionMap,
    JwtValue,
    _compile_expression,
    _dotnet_failure,
    _strip_outer_expression,
    build_expression_context,
    evaluate_apim_expression,
    is_apim_expression,
    split_last,
)
from app.policy import PolicyRequest


def _of_the_gateway(name: str) -> bool:
    return name.startswith("_") or name in _GATEWAY_FACTS


def _request(**overrides: object) -> PolicyRequest:
    fields: dict[str, object] = {
        "method": "GET",
        "path": "/api/items",
        "query": {"mode": "debug"},
        "headers": {"x-key": "demo"},
        "variables": {},
    }
    fields.update(overrides)
    # The tables below write both kinds together: what the gateway knows of the call, and what a policy set.
    written: dict[str, object] = fields["variables"]  # type: ignore[assignment]
    by_policy = {name: written[name] for name in written if not _of_the_gateway(name)}
    if by_policy:
        fields["policy_variables"] = by_policy
        fields["variables"] = {name: written[name] for name in written if _of_the_gateway(name)}
    return PolicyRequest(**fields)  # type: ignore[arg-type]


def _context(**overrides: object):
    return build_expression_context(_request(**overrides))


def _evaluate(expression: str, **overrides: object):
    return evaluate_apim_expression(expression, _context(**overrides))


def test_compiled_expression_reads_each_requests_current_values() -> None:
    expression = '@(context.Request.Headers.GetValueOrDefault("x-key", "missing"))'
    assert _evaluate(expression, headers={"x-key": "first"}) == "first"
    assert _evaluate(expression, headers={"x-key": "second"}) == "second"
    assert _evaluate(expression, headers={}) == "missing"


def test_compiled_expression_keeps_local_validation_scoped_to_each_evaluation() -> None:
    assert _evaluate("@{ var scoped = 7; return scoped; }") == 7
    with pytest.raises(ValueError, match="Unsupported expression name: scoped"):
        _evaluate("@(scoped)")
    with pytest.raises(ValueError, match="Unsupported expression name: scoped"):
        _evaluate("@{ var other = 8; return scoped; }")
    assert _evaluate("@{ var scoped = 11; return scoped; }") == 11


def test_compiled_expression_repeats_runtime_effects() -> None:
    first, second = uuid.UUID(int=1), uuid.UUID(int=2)
    context = _context()
    with patch("app.apim_expr.uuid.uuid4", side_effect=[first, second]):
        assert evaluate_apim_expression("@(Guid.NewGuid().ToString())", context) == str(first)
        assert evaluate_apim_expression("@(Guid.NewGuid().ToString())", context) == str(second)
    request = _request(body=b"first")
    expression = "@(context.Request.Body.As<string>())"
    context = build_expression_context(request)
    assert evaluate_apim_expression(expression, context) == "first"
    assert request.body == b""
    # A live gateway (2026-12-11): a body read without preserveContent cannot be read again.
    with pytest.raises(ValueError, match="Object reference not set to an instance of an object."):
        evaluate_apim_expression(expression, context)
    request.body = b"second"
    assert evaluate_apim_expression(expression, build_expression_context(request)) == "second"


def test_expression_cache_is_bounded_and_evicted_expressions_still_evaluate() -> None:
    _compile_expression.cache_clear()
    try:
        for value in range(1100):
            assert _evaluate(f"@({value})") == value
        assert _compile_expression.cache_info().currsize == 1024
        assert _evaluate("@(0)") == 0
        assert _compile_expression.cache_info().currsize == 1024
    finally:
        _compile_expression.cache_clear()


# --- ExpressionMap ---------------------------------------------------------


def test_expression_map_matches_a_key_regardless_of_case() -> None:
    headers = ExpressionMap({"Cache-Control": "public"})
    assert headers["cache-control"] == "public"
    assert headers["CACHE-CONTROL"] == "public"
    assert headers["Cache-Control"] == "public"


def test_expression_map_stringifies_keys_it_is_built_from() -> None:
    assert ExpressionMap({1: "one"})["1"] == "one"


def test_expression_map_raises_for_a_key_it_does_not_hold() -> None:
    with pytest.raises(KeyError) as raised:
        ExpressionMap({"a": 1})["b"]
    assert raised.value.args[0] == "b"


def test_expression_map_get_falls_back_to_the_default() -> None:
    headers = ExpressionMap({"a": 1})
    assert headers.get("missing") is None
    assert headers.get("missing", "fallback") == "fallback"
    # One argument: a missing header is null, as a live gateway returned it (2026-12-11).
    assert headers.GetValueOrDefault("missing") is None
    assert headers.GetValueOrDefault("missing", "fallback") == "fallback"
    assert headers.GetValueOrDefault("A") == 1


# --- callout response ------------------------------------------------------


def test_callout_body_reads_a_json_object() -> None:
    assert CalloutBody(b'{"a": 1}').AsJObject() == {"a": 1}


def test_callout_body_that_is_not_a_json_object_raises() -> None:
    """IMessageBody.As<JObject> rejects invalid JSON.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    with pytest.raises(ValueError, match="body is not a valid JSON"):
        CalloutBody(b"not json").AsJObject()
    with pytest.raises(ValueError, match=r"^The body is not valid JSON\.$"):
        CalloutBody(b"[1, 2]").AsJObject()
    with pytest.raises(ValueError, match="body is not a valid JSON"):
        CalloutBody(b"\xff\xfe").AsJObject()


def test_callout_body_reads_as_string_and_replaces_undecodable_bytes() -> None:
    assert CalloutBody(b"hello").AsString() == "hello"
    assert CalloutBody(b"\xff").AsString() == "�"


def test_callout_response_exposes_status_headers_and_reason() -> None:
    response = CalloutResponse(status_code=201, headers={"X-A": "1"}, content=b'{"b": 2}')
    assert response.StatusCode == 201
    assert response.Headers.GetValueOrDefault("x-a") == "1"
    assert response.Body.AsJObject() == {"b": 2}
    assert response.ReasonPhrase == ""
    assert CalloutResponse(status_code=404, headers={}, content=b"", reason="Not Found").ReasonPhrase == "Not Found"


# --- JwtValue --------------------------------------------------------------


def test_jwt_value_exposes_claims_as_lists_of_strings() -> None:
    jwt = JwtValue({"sub": "user-1", "iss": "https://issuer", "roles": ["a", "b"], "n": 7}, "raw-token")
    assert jwt.Raw == "raw-token"
    assert jwt.Subject == "user-1"
    assert jwt.Issuer == "https://issuer"
    assert jwt.Claims["roles"] == ["a", "b"]
    assert jwt.Claims["n"] == ["7"]


def test_jwt_value_drops_null_claims() -> None:
    assert JwtValue({"sub": "s", "empty": None}, "t").Claims.get("empty") is None


def test_jwt_value_normalises_every_shape_of_audience() -> None:
    assert JwtValue({"aud": ["a", "b"]}, "t").Audiences == ["a", "b"]
    assert JwtValue({"aud": "a"}, "t").Audiences == ["a"]
    assert JwtValue({}, "t").Audiences == []


def test_jwt_value_without_subject_or_issuer_reads_as_empty_strings() -> None:
    jwt = JwtValue({}, "t")
    assert jwt.Subject == ""
    assert jwt.Issuer == ""


# --- request normalisation -------------------------------------------------


def test_forwarded_host_wins_over_incoming_host() -> None:
    context = _context(variables={"forwarded_host": "fwd.example", "incoming_host": "in.example"})
    assert context.request.original_host == "fwd.example"


def test_incoming_host_is_used_when_no_forwarded_host_is_set() -> None:
    assert _context(variables={"incoming_host": "in.example"}).request.original_host == "in.example"


def test_original_host_takes_the_first_forwarded_entry_and_strips_the_port() -> None:
    context = _context(variables={"forwarded_host": " first.example:8443 , second.example:80 , third.example "})
    assert context.request.original_host == "first.example"


def test_only_the_last_colon_of_a_host_is_treated_as_the_port() -> None:
    assert _context(variables={"incoming_host": "a:b:8080"}).request.original_host == "a:b"


def test_a_bracketed_ipv6_host_keeps_its_colons() -> None:
    assert _context(variables={"incoming_host": "[::1]"}).request.original_host == "[::1]"


def test_no_host_variable_reads_as_an_empty_host() -> None:
    assert _context().request.original_host == ""


def test_headers_and_query_fall_back_to_the_request_when_no_override_is_set() -> None:
    context = _context()
    assert context.request.headers_get("X-Key") == "demo"
    assert context.request.query_get("Mode") == "debug"


def test_a_non_dict_header_override_falls_back_to_the_request_headers() -> None:
    context = _context(variables={"_request_headers": "not a dict", "_request_query": ["not a dict"]})
    assert context.request.headers_get("x-key") == "demo"
    assert context.request.query_get("mode") == "debug"


def test_header_and_query_overrides_are_preferred_when_they_are_dicts() -> None:
    context = _context(variables={"_request_headers": {"x-key": "override"}, "_request_query": {"mode": "override"}})
    assert context.request.headers_get("x-key") == "override"
    assert context.request.query_get("mode") == "override"


def test_request_collections_expose_arrays_and_joined_lookup_values() -> None:
    """APIM exposes request headers/query values as arrays and joins lookups with commas.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    context = _context(
        variables={
            "_request_headers": {"X-Test": ["one", "two"]},
            "_request_query": {"item": ["a", "b"]},
        }
    )
    assert context.request.headers["x-test"] == ["one", "two"]
    assert context.request.headers_get("X-Test", "missing") == "one,two"
    assert context.request.query["ITEM"] == ["a", "b"]
    assert context.request.query_get("item", "missing") == "a,b"


def test_request_body_as_string_consumes_unless_preserved() -> None:
    """IMessageBody.As uses the original stream unless preserveContent is true.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    request = _request(body=b"hello")
    context = build_expression_context(request)
    assert evaluate_apim_expression("@(context.Request.Body.As<string>())", context) == "hello"
    assert request.body == b""
    context = build_expression_context(request)
    assert context.request.body is None


def test_request_body_as_json_preserves_when_requested() -> None:
    """IMessageBody.As<JObject>(true) reads a copy and leaves the body available.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    request = _request(body=b'{"ok": true}')
    context = build_expression_context(request)
    assert evaluate_apim_expression('@(context.Request.Body.As<JObject>(true)["ok"])', context) is True
    assert request.body == b'{"ok": true}'


def test_response_body_has_the_same_preserve_content_semantics() -> None:
    """Response IMessageBody.As follows the same consuming-stream rule.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    request = _request(response_body=b'{"ok": true}')
    context = build_expression_context(request)
    assert evaluate_apim_expression('@(context.Response.Body.As<JObject>(true)["ok"])', context) is True
    assert request.response_body == b'{"ok": true}'
    context = build_expression_context(request)
    assert evaluate_apim_expression("@(context.Response.Body.As<string>())", context) == '{"ok": true}'
    assert request.response_body == b""


def test_missing_header_and_query_keys_read_as_the_default() -> None:
    context = _context()
    assert context.request.headers_get("absent") is None
    assert context.request.headers_get("absent", "fallback") == "fallback"
    assert context.request.query_get("absent") is None
    assert context.request.query_get("absent", "fallback") == "fallback"


def test_context_carries_method_path_ip_and_subscription() -> None:
    context = _context(variables={"client_ip": "10.1.2.3", "subscription_id": "sub-1"})
    assert context.request.method == "GET"
    assert context.request.path == "/api/items"
    assert context.request.ip_address == "10.1.2.3"
    assert context.Subscription.Id == "sub-1"


def test_request_url_path_includes_a_segment_version_from_the_public_url() -> None:
    """Path-based APIM versioning includes the version identifier in the request URL.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-versions
    """
    context = _context(variables={"_request_path": "/products/v2/items"})
    assert context.request.OriginalUrl.Path == "/products/v2/items"


def test_an_absent_ip_or_subscription_reads_as_an_empty_string() -> None:
    context = _context()
    assert context.request.ip_address == ""
    assert context.Subscription is None


def test_response_status_defaults_to_zero_and_headers_default_to_empty() -> None:
    context = _context()
    assert context.response.status_code == 0
    assert context.response.headers_get("any") is None


def test_response_headers_come_from_the_variable_when_the_request_has_none() -> None:
    context = _context(variables={"_response_headers": {"cache-control": "public"}})
    assert context.response.headers_get("Cache-Control") == "public"


def test_response_headers_on_the_request_win_over_the_variable() -> None:
    context = _context(
        response_headers={"cache-control": "private"},
        variables={"_response_headers": {"cache-control": "public"}},
    )
    assert context.response.headers_get("cache-control") == "private"


def test_variables_are_readable_by_name_and_by_lookup() -> None:
    context = _context(variables={"tier": "gold"})
    assert context.variables["tier"] == "gold"
    assert context.variables_get("tier") == "gold"
    assert context.variables_get("absent") is None
    assert context.variables_get("absent", "fallback") == "fallback"


# --- split_last ------------------------------------------------------------


def test_split_last_returns_the_final_segment() -> None:
    assert split_last("a/b/c", "/") == "c"
    assert split_last("nosep", "/") == "nosep"
    assert split_last(123, "/") == "123"


# --- expression envelope ---------------------------------------------------


def test_is_apim_expression_only_matches_the_two_apim_envelopes() -> None:
    assert is_apim_expression("@(1)") is True
    assert is_apim_expression("  @{1}  ") is True
    assert is_apim_expression("@1") is False
    assert is_apim_expression("plain") is False
    assert is_apim_expression("(1)") is False


def test_both_envelopes_and_a_bare_expression_evaluate_the_same() -> None:
    assert _evaluate("@(1 + 1)") == 2
    assert _evaluate("@{1 + 1}") == 2
    assert _evaluate("  @( 1 + 1 )  ") == 2
    assert _evaluate("1 + 1") == 2


# --- translation table -----------------------------------------------------


def test_casts_are_dropped() -> None:
    assert _evaluate('@((string)"x")') == "x"
    assert _evaluate("@((bool)True)") is True


def test_dotnet_booleans_translate_in_any_case() -> None:
    assert _evaluate("@(true)") is True
    assert _evaluate("@(TRUE)") is True
    assert _evaluate("@(false)") is False
    assert _evaluate("@(FALSE)") is False


def test_logical_operators_translate() -> None:
    assert _evaluate("@(true && false)") is False
    assert _evaluate("@(true || false)") is True
    assert _evaluate("@(!false)") is True
    assert _evaluate('@("a" != "b")') is True
    assert _evaluate('@("a" == "a")') is True


def test_operator_translation_does_not_rewrite_string_literals() -> None:
    """C# operators are syntax, not replacements inside string literals.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    assert _evaluate('@("true")') == "true"
    assert _evaluate('@("a && b || !c != d")') == "a && b || !c != d"


def test_multi_statement_expression_supports_declaration_assignment_and_return() -> None:
    """C# policy expressions support local declarations, assignment, and return.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    assert _evaluate('@{ string value = "a"; value = value + "b"; return value; }') == "ab"


def test_multi_statement_expression_supports_if_else() -> None:
    """C# if/else statements select one Boolean-controlled branch.

    https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/statements/selection-statements
    """
    assert _evaluate('@{ var value = 2; if (value > 1) { return "yes"; } else { return "no"; } }') == "yes"


def test_csharp_string_methods_and_ternary_are_supported() -> None:
    """C# string members and the conditional operator follow documented semantics.

    https://learn.microsoft.com/en-us/dotnet/api/system.string.contains
    https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/operators/conditional-operator
    """
    assert _evaluate('@("Abc".Contains("b"))') is True
    assert _evaluate('@("Abc".Contains("B"))') is False
    assert _evaluate('@("Abc".Equals("Abc"))') is True
    assert _evaluate('@("Abc".Length)') == 3
    assert _evaluate('@("abc".StartsWith("a") ? "yes" : "no")') == "yes"
    assert _evaluate('@("abc".EndsWith("c"))') is True
    assert _evaluate('@("abc".ToUpper())') == "ABC"
    assert _evaluate('@("ABC".ToLower())') == "abc"
    assert _evaluate('@("  abc  ".Trim())') == "abc"


def test_dictionary_contains_key_and_generic_calls_are_supported() -> None:
    """Allowed dictionary and generic context members remain callable.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    https://learn.microsoft.com/en-us/dotnet/api/system.collections.generic.dictionary-2.containskey
    """
    assert (
        _evaluate(
            '@(context.Variables.ContainsKey("tier") ? '
            'context.Variables.GetValueOrDefault<string>("tier", "fallback") : "missing")',
            variables={"tier": "gold"},
        )
        == "gold"
    )
    context = _context()
    context.variables["resp"] = CalloutResponse(status_code=200, headers={}, content=b'{"a": 1}')
    assert evaluate_apim_expression('@(context.Variables["resp"].Body.As<JObject>()["a"])', context) == 1


def test_csharp_integer_division_and_to_string_are_preserved() -> None:
    """C# integer division truncates toward zero and ToString returns text.

    https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/operators/arithmetic-operators
    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    assert _evaluate("@(5 / 2)") == 2
    assert _evaluate("@(-5 / 2)") == -2
    assert _evaluate("@(5.ToString())") == "5"


def test_request_accessors_translate() -> None:
    variables = {"client_ip": "10.1.2.3", "incoming_host": "api.example:443"}
    assert _evaluate('@(context.Request.Headers.GetValueOrDefault("X-Key",""))', variables=variables) == "demo"
    assert _evaluate('@(context.Request.Url.Query.GetValueOrDefault("mode",""))', variables=variables) == "debug"
    assert _evaluate("@(context.Request.OriginalUrl.Host)", variables=variables) == "api.example"
    assert _evaluate("@(context.Request.IpAddress)", variables=variables) == "10.1.2.3"
    assert _evaluate("@(context.Request.Url.Path)", variables=variables) == "/api/items"
    assert _evaluate("@(context.Request.Method)", variables=variables) == "GET"


def test_response_and_subscription_accessors_translate() -> None:
    assert (
        _evaluate(
            '@(context.Response.Headers.GetValueOrDefault("Cache-Control",""))',
            response_headers={"cache-control": "public"},
        )
        == "public"
    )
    assert _evaluate("@(context.Response.StatusCode)", response_status_code=202) == 202
    assert _evaluate("@(context.Subscription.Id)", variables={"subscription_id": "sub-1"}) == "sub-1"


def test_variable_accessors_translate() -> None:
    assert _evaluate('@(context.Variables.GetValueOrDefault("tier",""))', variables={"tier": "gold"}) == "gold"
    assert _evaluate('@(context.Variables["tier"])', variables={"tier": "gold"}) == "gold"


def test_string_methods_translate() -> None:
    assert _evaluate('@("a,b".Split(",").Last())') == "b"
    assert _evaluate('@("abc".StartsWith("a"))') is True
    assert _evaluate('@("  x  ".Trim())') == "x"
    assert _evaluate("@((1).ToString())") == "1"


def test_body_accessors_translate() -> None:
    """Body reads consume unless preserveContent is requested.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-policy-expressions
    """
    context = _context()
    body = CalloutResponse(status_code=200, headers={}, content=b'{"a": 1}')
    context.variables["resp"] = body
    assert evaluate_apim_expression('@(context.Variables["resp"].Body.As<JObject>(true)["a"])', context) == 1
    assert evaluate_apim_expression('@(context.Variables["resp"].Body.As<string>())', context) == '{"a": 1}'


def test_split_last_is_callable_from_an_expression() -> None:
    assert _evaluate('@(split_last("a/b/c", "/"))') == "c"
    assert _evaluate('@(len("abc"))') == 3
    assert _evaluate("@(str(1))") == "1"


# --- interpolated strings --------------------------------------------------


def test_an_interpolated_string_renders_each_expression() -> None:
    assert _evaluate('@($"a{1 + 1}b{2 + 2}c")') == "a2b4c"


def test_an_interpolated_string_with_no_expression_is_returned_as_is() -> None:
    assert _evaluate('@($"plain")') == "plain"


def test_interpolated_strings_unescape_double_braces() -> None:
    """C# interpolated strings use doubled braces for literal braces.

    https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/tokens/interpolated
    """
    assert _evaluate('@($"{{value}}={1 + 1}")') == "{value}=2"


def test_an_interpolated_string_handles_a_nested_brace() -> None:
    assert _evaluate('@($"{ {"a": 1}["a"] }")') == "1"


def test_an_interpolation_escapes_each_double_brace() -> None:
    assert _evaluate('@($"{{{{")') == "{{"


def test_an_unclosed_interpolation_is_an_error() -> None:
    with pytest.raises(ValueError, match=r"^Unclosed interpolation expression$"):
        _evaluate('@($"a{1 + 1")')


# --- validation ------------------------------------------------------------


def test_an_unsupported_node_is_refused_and_names_the_node() -> None:
    with pytest.raises(ValueError, match=r"^Unsupported expression syntax: ListComp$"):
        _evaluate("@([x for x in [1]])")


def test_an_unknown_name_is_refused_and_names_the_name() -> None:
    with pytest.raises(ValueError, match=r"^Unsupported expression name: os$"):
        _evaluate("@(os)")


# --- envelope stripping ----------------------------------------------------


def test_an_envelope_is_only_stripped_when_both_ends_are_present() -> None:
    assert _strip_outer_expression("@(1 + 1)") == "1 + 1"
    assert _strip_outer_expression("@{1 + 1}") == "1 + 1"
    assert _strip_outer_expression("@(1 + 1") == "(1 + 1"
    assert _strip_outer_expression("@1 + 1)") == "1 + 1)"
    assert _strip_outer_expression("@{1 + 1") == "{1 + 1"
    assert _strip_outer_expression("@1 + 1}") == "1 + 1}"


def test_the_allowed_names_are_not_refused() -> None:
    assert _evaluate("@(context.Request.Method)") == "GET"
    assert _evaluate("@(True)") is True
    assert _evaluate("@(False)") is False


# Constructs the core reusable fragments rely on (examples/policy-fragments).
_USAGE_BODY = b'{"usage": {"input_tokens": 3, "output_tokens": 4}}'


@pytest.mark.parametrize(
    ("expression", "variables", "expected"),
    [
        ('@(context.Variables.GetValueOrDefault("missing") ?? "fallback")', {}, "fallback"),
        ('@(context.Variables.GetValueOrDefault("set") ?? "fallback")', {"set": "value"}, "value"),
        (
            '@((string)context.Variables.GetValueOrDefault("a") ?? (string)context.Variables.GetValueOrDefault("b") ?? "c")',
            {},
            "c",
        ),
        (
            '@(context.Variables.GetValueOrDefault("k", context.Variables.GetValueOrDefault("x") ?? "inner"))',
            {},
            "inner",
        ),
        ("@(Math.Max(1, true ? 5 : 2))", {}, 5),
        ("@(true ? (false ? 1 : 2) : 3)", {}, 2),
        ('@((int)context.Variables["n"] + 1)', {"n": 5}, 6),
        ('@(((int)context.Variables["n"]).ToString())', {"n": 5}, "5"),
        ('@(Convert.ToInt32(context.Variables["n"]))', {"n": "7"}, 7),
        ('@(Convert.ToInt32(context.Variables.GetValueOrDefault("missing")))', {}, 0),
        ('@(Convert.ToString(context.Variables["n"]))', {"n": 7}, "7"),
        ('@(Convert.ToBoolean(context.Variables["flag"]))', {"flag": "True"}, True),
        ("@(Math.Min(10, 3) + Math.Abs(-2))", {}, 5),
        ('@("MiXed".Equals("mixed", StringComparison.OrdinalIgnoreCase))', {}, True),
        ('@("MiXed".Equals("mixed"))', {}, False),
    ],
)
def test_fragment_expression_constructs(expression: str, variables: dict[str, object], expected: object) -> None:
    assert _evaluate(expression, variables=variables) == expected


def test_jobject_indexer_returns_null_for_absent_properties() -> None:
    body = '@(context.Response.Body.As<JObject>(preserveContent: true)["usage"]'
    assert _evaluate(body + '["total_tokens"] == null)', response_body=_USAGE_BODY) is True
    assert _evaluate(body + '["input_tokens"].Value<int>())', response_body=_USAGE_BODY) == 3
    assert _evaluate(body + '["total_tokens"]?.Value<int>() ?? 0)', response_body=_USAGE_BODY) == 0


def test_subscription_is_null_without_a_subscription() -> None:
    expression = "@(context.Subscription?.Id ?? context.Request.IpAddress)"
    assert _evaluate(expression, variables={"client_ip": "203.0.113.9"}) == "203.0.113.9"
    assert _evaluate(expression, variables={"subscription_id": "sub-1", "client_ip": "203.0.113.9"}) == "sub-1"
    assert _evaluate("@(context.Subscription == null)") is True


@pytest.mark.parametrize(
    ("expression", "variables", "expected"),
    [
        ('@(context.Product?.Name ?? "none")', {}, "none"),
        ("@(context.Product?.Name)", {"_expression_product": {"Id": "gold", "Name": "Gold Tier"}}, "Gold Tier"),
        ('@(context.User?.Email ?? "anonymous")', {}, "anonymous"),
        ("@(context.Workspace?.Id == null)", {}, True),
        ("@(context.Variables.GetValueOrDefault(\"csv\")?.Split(',')[1])", {"csv": "a,b"}, "b"),
        ('@(context.Variables.GetValueOrDefault("missing")?.ToUpper() ?? "none")', {}, "none"),
        ('@(context.Variables.GetValueOrDefault("name")?.Length)', {"name": "abcd"}, 4),
        ('@(context.Variables.GetValueOrDefault("missing")?.Length ?? -1)', {}, -1),
        ("@(context.Deployment?.Region)", {}, "local"),
    ],
)
def test_null_conditional_access_yields_null_for_a_null_receiver(
    expression: str, variables: dict[str, object], expected: object
) -> None:
    """C# ?. returns null instead of throwing when the receiver is null.

    https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/operators/member-access-operators#null-conditional-operators--and-
    """
    assert _evaluate(expression, variables=variables) == expected


def test_null_conditional_member_cannot_reach_private_attributes() -> None:
    # The marker only matches public names, so ?._secret is refused before it runs.
    with pytest.raises((ValueError, SyntaxError)):
        _compile_expression("@(context.Product?._secret)", frozenset())


def test_datetime_formats_with_csharp_custom_specifiers() -> None:
    from datetime import UTC, datetime

    fixed = datetime(2026, 3, 4, 5, 6, 7, 890000, tzinfo=UTC)
    with patch("app.apim_expr._DateTimeNamespace.UtcNow", new=fixed):
        assert _evaluate('@(DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss.fff"))') == "2026-03-04T05:06:07.890"
        assert _evaluate("@(DateTime.UtcNow.ToString(\"yy'w'MM\"))") == "26w03"


def test_multi_line_declarations_and_json_construction() -> None:
    expression = """@{
        var items = ((string)context.Variables["list"]).Split(',');
        var payload = items.Length > 1
            ? new JObject(new JProperty("items", new JArray(items)))
            : new JObject();
        return payload.ToString() + ":" + ((JArray)payload["items"]).Count;
    }"""
    assert _evaluate(expression, variables={"list": "a,b"}) == '{\r\n  "items": [\r\n    "a",\r\n    "b"\r\n  ]\r\n}:2'


# Patterns from real Terraform-managed APIM policies that previously failed to evaluate.

_UUID = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


@pytest.mark.parametrize("prefix", ["", "System.Text.RegularExpressions."])
def test_regex_is_match_accepts_short_and_fully_qualified_names(prefix: str) -> None:
    expression = f'@({prefix}Regex.IsMatch(context.Request.Headers.GetValueOrDefault("x-key", ""), "{_UUID}"))'
    assert _evaluate(expression, headers={"x-key": "11111111-2222-3333-4444-555555555555"}) is True
    assert _evaluate(expression, headers={"x-key": "not-a-uuid"}) is False


def test_regex_is_match_negation_and_verbatim_inline_options() -> None:
    assert _evaluate(f'@(!Regex.IsMatch("abc", "{_UUID}"))') is True
    assert _evaluate('@(Regex.IsMatch("Bearer abcdefghij", @"(?i)(password|bearer\\s+[a-z0-9._-]{8,})"))') is True


def test_regex_is_match_honours_regex_options_ignore_case() -> None:
    assert _evaluate('@(Regex.IsMatch("ABC", "^abc$", RegexOptions.IgnoreCase))') is True
    assert _evaluate('@(Regex.IsMatch("ABC", "^abc$"))') is False


@pytest.mark.parametrize("prefix", ["", "System."])
def test_uri_escape_data_string_percent_encodes_reserved_characters(prefix: str) -> None:
    assert _evaluate(f'@({prefix}Uri.EscapeDataString("/conversations/a b?c=d&e"))') == (
        "%2Fconversations%2Fa%20b%3Fc%3Dd%26e"
    )
    assert _evaluate('@(Uri.UnescapeDataString("%2Fa%20b"))') == "/a b"


def test_original_url_exposes_incoming_path_query_and_scheme() -> None:
    variables = {"original_request_url": "https://gw.example.test:8443/conversations-ui/static/app.js?v=2"}
    assert (
        _evaluate('@(context.Request.OriginalUrl.Path.Substring("/conversations-ui".Length))', variables=variables)
        == "/static/app.js"
    )
    assert _evaluate("@(context.Request.OriginalUrl.Scheme)", variables=variables) == "https"
    assert _evaluate("@(context.Request.OriginalUrl.Port)", variables=variables) == 8443
    assert _evaluate('@(context.Request.OriginalUrl.Query.GetValueOrDefault("v", ""))', variables=variables) == "2"
    assert (
        _evaluate("@(context.Request.OriginalUrl.ToString())", variables=variables) == variables["original_request_url"]
    )


def test_original_url_falls_back_to_the_request_path_without_a_recorded_url() -> None:
    assert _evaluate("@(context.Request.OriginalUrl.Path)") == "/api/items"


def test_substring_with_start_and_length() -> None:
    assert _evaluate('@("abcdef".Substring(2))') == "cdef"
    assert _evaluate('@("abcdef".Substring(1, 3))') == "bcd"


def test_query_keys_any_with_lambda_predicate() -> None:
    expression = '@(context.Request.Url.Query.Keys.Any(key => key != "cursor" && key != "page_size"))'
    assert _evaluate(expression, query={"cursor": "1", "page_size": "5"}) is False
    assert _evaluate(expression, query={"cursor": "1", "q": "x"}) is True
    assert _evaluate(expression, query={}) is False


def test_linq_all_and_parenthesised_lambda_parameter() -> None:
    assert _evaluate('@(context.Request.Url.Query.Keys.All((k) => k.StartsWith("x")))', query={"xa": "1"}) is True
    assert _evaluate("@(context.Request.Url.Query.Keys.Any())", query={"a": "1"}) is True


def test_lambda_body_may_hold_a_conditional_operator() -> None:
    expression = '@(context.Request.Url.Query.Keys.Any(k => k == "a" ? true : false))'
    assert _evaluate(expression, query={"a": "1"}) is True


def test_lambda_parameters_cannot_shadow_private_names() -> None:
    with pytest.raises(ValueError):
        _evaluate("@(context.Request.Url.Query.Keys.Any(_x => true))")


@pytest.mark.parametrize(
    ("raw", "parsed", "value"),
    [("20971521", True, 20971521), (" 42 ", True, 42), ("-7", True, -7), ("1e3", False, 0), ("", False, 0)],
)
def test_int64_try_parse_sets_out_variable(raw: str, parsed: bool, value: int) -> None:
    body = '@{ long size; var ok = Int64.TryParse(context.Request.Headers.GetValueOrDefault("Content-Length", ""), out size); return ok + ":" + size; }'
    assert _evaluate(body, headers={"Content-Length": raw}) == f"{parsed}:{value}"


def test_int32_try_parse_rejects_values_outside_int_range() -> None:
    assert _evaluate('@{ int n; return int.TryParse("2147483648", out n) ? "yes" : "no"; }') == "no"
    assert _evaluate('@{ long n; return long.TryParse("2147483648", out n) ? "yes" : "no"; }') == "yes"


def test_report_size_guard_from_reader_policy() -> None:
    body = (
        '@{ long size; return Int64.TryParse(context.Request.Headers.GetValueOrDefault("Content-Length", "0"), '
        "out size) && size > 20971520; }"
    )
    assert _evaluate(body, headers={"Content-Length": "20971521"}) is True
    assert _evaluate(body, headers={"Content-Length": "10"}) is False


def test_out_variables_cannot_target_private_names() -> None:
    with pytest.raises(ValueError, match="underscore"):
        _evaluate('@{ long __builtins__; return Int64.TryParse("1", out __builtins__); }')


# Statements and JSON members the core-pii fragments rely on: loops, lists, and writing text back into a JObject.

_JSON_BODY = b'{"model": "m", "messages": [{"role": "user", "content": "hi"}, {"role": "user", "content": ["x"]}]}'


def test_foreach_iterates_a_list_and_accumulates() -> None:
    expression = "@{ var total = 0; foreach (var n in \"1,2,3\".Split(',')) { total = total + Convert.ToInt32(n); } return total; }"
    assert _evaluate(expression) == 6


def test_for_loop_counts_with_increment_and_indexes_a_list() -> None:
    expression = """@{
        var items = "a,b,c".Split(',');
        var joined = "";
        for (var i = 0; i < items.Length; i++) { joined = joined + items[i] + Convert.ToString(i); }
        return joined;
    }"""
    assert _evaluate(expression) == "a0b1c2"


def test_loop_without_braces_and_nested_loops() -> None:
    expression = """@{
        var pairs = 0;
        foreach (var a in "x,y".Split(','))
            foreach (var b in "1,2,3".Split(','))
                pairs++;
        return pairs;
    }"""
    assert _evaluate(expression) == 6


def test_new_list_supports_add_count_and_a_typed_cast() -> None:
    expression = """@{
        var names = new List<string>();
        names.Add("a");
        names.Add("b");
        var same = (List<string>)names;
        return same.Count + ":" + same[1];
    }"""
    assert _evaluate(expression) == "2:b"


def test_new_jarray_supports_add() -> None:
    assert _evaluate('@{ var items = new JArray(); items.Add("x"); items.Add("y"); return items.Count; }') == 2


def test_compound_assignment_and_increment() -> None:
    assert _evaluate('@{ var s = "a"; s += "b"; var n = 1; n += 2; n++; return s + n; }') == "ab4"


def test_a_loop_body_cannot_see_names_that_were_never_declared() -> None:
    with pytest.raises(ValueError, match="Unsupported expression name: ghost"):
        _evaluate("@{ var n = 0; foreach (var x in \"a\".Split(',')) { n = ghost; } return n; }")


def test_jtoken_type_names_each_json_kind() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        var kinds = body["model"].Type == JTokenType.String ? "S" : "-";
        kinds += body["messages"].Type == JTokenType.Array ? "A" : "-";
        kinds += ((JArray)body["messages"])[0].Type == JTokenType.Object ? "O" : "-";
        kinds += body["messages"][0]["content"].Type == JTokenType.Array ? "A" : "-";
        return kinds;
    }"""
    assert _evaluate(expression, body=_JSON_BODY) == "SAO-"


def test_jtoken_type_distinguishes_numbers_booleans_and_null() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        return body["i"].Type == JTokenType.Integer && body["f"].Type == JTokenType.Float
            && body["b"].Type == JTokenType.Boolean && body["n"].Type == JTokenType.Null;
    }"""
    assert _evaluate(expression, body=b'{"i": 1, "f": 1.5, "b": true, "n": null}') is True


def test_jobject_property_reads_name_and_value_and_is_null_when_absent() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        var model = body.Property("model");
        return model.Name + "=" + (string)model.Value + ":" + (body.Property("nope") == null);
    }"""
    assert _evaluate(expression, body=_JSON_BODY) == "model=m:True"


def test_assigning_a_property_value_changes_the_parsed_object() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        var slots = new List<JProperty>();
        slots.Add(body.Property("model"));
        slots.Add(((JObject)body["messages"][0]).Property("content"));
        for (var i = 0; i < slots.Count; i++) { slots[i].Value = "new" + Convert.ToString(i); }
        return body.ToString();
    }"""
    assert json.loads(_evaluate(expression, body=_JSON_BODY)) == {
        "model": "new0",
        "messages": [{"role": "user", "content": "new1"}, {"role": "user", "content": ["x"]}],
    }


def test_indexer_assignment_sets_an_object_key_and_an_array_item() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        body["model"] = "other";
        body["messages"][0]["role"] = "system";
        return body.ToString();
    }"""
    changed = json.loads(_evaluate(expression, body=_JSON_BODY))
    assert changed["model"] == "other"
    assert changed["messages"][0]["role"] == "system"


def test_jobject_to_string_is_json_for_parsed_and_constructed_objects() -> None:
    parsed = _evaluate("@(context.Request.Body.As<JObject>(preserveContent: true).ToString())", body=_JSON_BODY)
    assert json.loads(parsed)["messages"][0] == {"role": "user", "content": "hi"}
    assert _evaluate('@(new JObject(new JProperty("a", 1)).ToString())') == '{\r\n  "a": 1\r\n}'


def test_non_ascii_text_survives_to_string_unescaped() -> None:
    body = b'{"t": "\\u00e9\\ud83d\\ude00 \\"q\\" \\\\ \\n"}'
    text = _evaluate("@(context.Request.Body.As<JObject>(preserveContent: true).ToString())", body=body)
    assert json.loads(text) == {"t": 'é😀 "q" \\ \n'}


def test_string_char_escapes_and_split_on_a_private_use_character() -> None:
    assert _evaluate("@(\"a\\uE000b\\uE000c\".Split('\\uE000').Length)") == 3
    assert _evaluate('@("a\\uE000b".Contains("\\uE000"))') is True


def test_expression_statements_other_than_calls_are_refused() -> None:
    with pytest.raises(SyntaxError):
        _evaluate("@{ var n = 1; n; return n; }")


def test_a_runaway_loop_is_stopped() -> None:
    with pytest.raises(ValueError, match="iteration limit"):
        _evaluate("@{ var n = 0; for (var i = 0; true; i++) { n = n + 1; } return n; }")


def test_assigning_to_context_variables_or_unknown_members_is_refused() -> None:
    with pytest.raises(ValueError, match="set-variable"):
        _evaluate('@{ context.Variables["x"] = 1; return 1; }')
    with pytest.raises(ValueError, match="Value of a JProperty"):
        _evaluate("@{ var items = new JArray(); items.Count = 3; return 1; }")
    with pytest.raises(SyntaxError, match="undeclared"):
        _evaluate("@{ undeclared = 1; return 1; }")


def test_return_from_inside_a_loop_ends_the_expression() -> None:
    expression = """@{
        foreach (var item in "a,b,c".Split(',')) { if (item == "b") { return "found " + item; } }
        return "none";
    }"""
    assert _evaluate(expression) == "found b"
    assert _evaluate("@{ for (var i = 0; i < 3; i++) { if (i == 1) return i; } return -1; }") == 1


def test_a_loop_alone_does_not_satisfy_the_return_on_all_paths_rule() -> None:
    with pytest.raises(ValueError, match="must return on all code paths"):
        _evaluate("@{ foreach (var x in \"a\".Split(',')) { return x; } }")


def test_a_property_serialises_as_json_for_the_policy_trace() -> None:
    expression = """@{
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        var slots = new List<JProperty>();
        slots.Add(body.Property("model"));
        slots[0].Value = "changed";
        return slots;
    }"""
    slots = _evaluate(expression, body=_JSON_BODY)
    assert json.dumps(slots) == '[{"model": "changed"}]'


def test_static_string_equals_compares_like_the_instance_form() -> None:
    assert _evaluate('@(string.Equals("Tools/List", "tools/list", StringComparison.OrdinalIgnoreCase))') is True
    assert _evaluate('@(String.Equals("Tools/List", "tools/list"))') is False
    assert _evaluate('@(string.Equals("a", "a"))') is True


def test_null_conditional_indexer_yields_null_for_a_null_receiver() -> None:
    read_name = '@((string)context.Request.Body.As<JObject>(preserveContent: true)["params"]?["name"] ?? "none")'
    assert _evaluate(read_name, body=b'{"method": "tools/list"}') == "none"
    assert _evaluate(read_name, body=b'{"method": "tools/call", "params": {"name": "uppercase"}}') == "uppercase"
    assert _evaluate(read_name, body=b'{"method": "tools/call", "params": {}}') == "none"


def test_string_replace_substitutes_every_occurrence() -> None:
    assert _evaluate('@("a, b, c".Replace(" ", "").Split(\',\').Length)') == 3
    assert _evaluate('@("a, b".Replace(", ", "-"))') == "a-b"


def test_regex_replace_is_not_mistaken_for_string_replace() -> None:
    assert _evaluate('@(Regex.Replace("a1b22", "[0-9]+", "#"))') == "a#b#"


def test_expression_map_get_matches_keys_case_insensitively_and_by_text() -> None:
    values = ExpressionMap({"Content-Type": "json", "1": "one"})

    assert values.get("content-type") == "json"
    assert values.get(1) == "one"
    assert values.get("missing", "fallback") == "fallback"
    assert values.get(None) is None


# --- Characterisation: values and errors pinned across the translate/run split


@pytest.mark.parametrize(
    ("expression", "variables", "expected"),
    [
        ('@(1 > 2 ? "a" : 2 > 1 ? "b" : "c")', {}, "b"),
        ('@(string.Equals(true ? "x" : "y", "X", StringComparison.OrdinalIgnoreCase))', {}, True),
        ('@(string.Equals("x", "X"))', {}, False),
        ('@(context.Variables.GetValueOrDefault("missing")?["k"] ?? "none")', {}, "none"),
        ('@(context.Variables.GetValueOrDefault("o")?["k"] ?? "none")', {"o": {"k": "v"}}, "v"),
        ('@(context.Variables.GetValueOrDefault("a") ?? context.Variables.GetValueOrDefault("b") ?? "z")', {}, "z"),
        (
            '@(context.Variables.GetValueOrDefault("a") ?? context.Variables.GetValueOrDefault("b") ?? "z")',
            {"b": "second"},
            "second",
        ),
        ('@(context.Variables["o"]["k"].Type == JTokenType.String)', {"o": {"k": "v"}}, True),
        ('@(context.Variables["o"]["k"].Type)', {"o": {"k": [1]}}, "Array"),
        # The ASGI server lower-cases names; an unknown header is listed as X-Key.
        ('@(context.Request.Headers.Keys.Any(k => k == "X-Key"))', {}, True),
        ("@(context.Request.Headers.Keys.All(k => k.Length > 5))", {}, False),
        ("@(context.Request.Headers.Keys.Any())", {}, True),
        ('@(string.Join(",", context.Request.Headers.Keys.Where(k => k.Length > 1)))', {}, "X-Key"),
        ('@(string.Join(",", context.Request.Headers.Keys.Select(k => k.Length)))', {}, "5"),
        ("@{ context.Request.Method }", {}, "GET"),
        ("@{ return 5 }", {}, 5),
        ("@{ return(1 + 2); }", {}, 3),
        ('@{ var n = 2; return $"n={n + 1} {{ok}}"; }', {}, "n=3 {ok}"),
        ('@{ if (context.Request.Method == "GET") { return "early"; } return "late"; }', {}, "early"),
        (
            '@{ var m = context.Request.Method; if (m == "PUT") return 1; else if (m == "GET") return 2; else return 3; }',
            {},
            2,
        ),
        ("@{ if (true) { var a = 1; } return a; }", {}, 1),
        ("@{ var t = 0; for (var i = 0; i < 4; i++) { t += i; } t *= 2; t -= 1; return t; }", {}, 11),
        ("@{ var i = 5; i--; return i; }", {}, 4),
        (
            "@{ var xs = new List<string>(); foreach (var h in context.Request.Headers.Keys) { xs.Add(h.ToUpper()); }"
            ' return xs.Count + ":" + xs[0]; }',
            {},
            "1:X-KEY",
        ),
        (
            '@{ var o = new JObject(); o["a"] = 1; var arr = new JArray(1, 2); arr[0] = 5; o["b"] = arr;'
            " return o.ToString(); }",
            {},
            '{\r\n  "a": 1,\r\n  "b": [\r\n    5,\r\n    2\r\n  ]\r\n}',
        ),
        ('@{ long n; return long.TryParse("12", out n) && n > 10; }', {}, True),
        ("@{ var forward = 1; var foreachItem = 2; forward = forward + foreachItem; return forward; }", {}, 3),
    ],
)
def test_expression_values_are_pinned(expression: str, variables: dict[str, object], expected: object) -> None:
    assert _evaluate(expression, variables=variables) == expected


@pytest.mark.parametrize(
    ("expression", "error", "message"),
    [
        ("@{ if (false) { var a = 1; } return a; }", ValueError, "Unsupported expression name: a"),
        ("@{ x++; return 1; }", SyntaxError, r"Unsupported statement: x\+\+"),
        ("@{ x += 1; return 1; }", SyntaxError, r"Unsupported statement: x \+ = \.\.\."),
        ("@{ x = 1; return 1; }", SyntaxError, "Unsupported statement: assignment to undeclared name x"),
        ("@{ var a = 1; a.b = 2; return a; }", ValueError, "Only the Value of a JProperty can be assigned."),
        ("@{ var a = 1; }", ValueError, "Multi-statement expression must return on all code paths."),
        ("@{ if (true) { return 1; } }", ValueError, "Multi-statement expression must return on all code paths."),
        ("@{ if (1) { return 1; } return 2; }", ValueError, "C# condition must evaluate to Boolean."),
        ("@{ for (var i = 0; i < 2) { } return 1; }", SyntaxError, "for loop requires an initializer"),
        ("@{ foreach (x) { } return 1; }", SyntaxError, "Unsupported foreach header: x"),
        ("@{ if true return 1; return 2; }", SyntaxError, "if statement requires a condition"),
        ("@{ { return 1; }", SyntaxError, "Unclosed '}' in multi-statement expression"),
        ("@(1 ? 2)", SyntaxError, "Conditional operator is missing ':'"),
        ("@(__import__)", ValueError, "Unsupported expression name: __import__"),
        ("@(_csharp_try_parse)", ValueError, "Unsupported expression name: _csharp_try_parse"),
    ],
)
def test_expression_errors_are_pinned(expression: str, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        _evaluate(expression)


def test_an_assignment_evaluates_its_value_before_it_refuses_the_target() -> None:
    request = _request(body=b"payload")
    with pytest.raises(SyntaxError, match="assignment to undeclared name x"):
        evaluate_apim_expression(
            "@{ x = context.Request.Body.As<string>(); return 1; }", build_expression_context(request)
        )
    assert request.body == b""


def test_an_interpolation_evaluates_earlier_holes_before_an_unclosed_one_fails() -> None:
    request = _request(body=b"payload")
    with pytest.raises(ValueError, match="Unclosed interpolation expression"):
        evaluate_apim_expression(
            '@($"{context.Request.Body.As<string>()} {context.Request.Method")', build_expression_context(request)
        )
    assert request.body == b""


def test_a_static_error_in_a_block_is_raised_before_any_statement_runs() -> None:
    request = _request(body=b"payload")
    with pytest.raises(ValueError, match="must return on all code paths"):
        evaluate_apim_expression("@{ var b = context.Request.Body.As<string>(); }", build_expression_context(request))
    assert request.body == b"payload"


def test_the_same_block_evaluates_afresh_for_each_request() -> None:
    expression = '@{ var key = context.Request.Headers.GetValueOrDefault("x-key", "none"); return key + "!"; }'
    assert _evaluate(expression, headers={"x-key": "first"}) == "first!"
    assert _evaluate(expression, headers={"x-key": "second"}) == "second!"
    assert _evaluate(expression, headers={}) == "none!"


# --- Statement keywords are whole words -------------------------------------


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('@{ var returned = "a"; returned = returned + "b"; return returned; }', "ab"),
        ("@{ var returnValue = 1; returnValue += 2; return returnValue; }", 3),
        ("@{ var if_x = 1; if_x = 2; return if_x; }", 2),
        ("@{ var elsewhere = 1; if (false) return 0; elsewhere = 2; return elsewhere; }", 2),
    ],
)
def test_a_local_whose_name_starts_with_a_statement_keyword_is_a_local(expression: str, expected: object) -> None:
    assert _evaluate(expression) == expected


def test_a_statement_that_only_starts_with_return_does_not_satisfy_the_return_rule() -> None:
    with pytest.raises(ValueError, match="must return on all code paths"):
        _evaluate("@{ var returned = 1; returned = 2; }")


# --- Helpers are declared once ----------------------------------------------


def test_allowed_names_and_the_evaluation_environment_are_the_same_set() -> None:
    from app.apim_expr import ALLOWED_FUNCTIONS

    seen: dict[str, object] = {}
    real_eval = eval

    def spy(code: object, environment: dict[str, object]) -> object:
        seen.update(environment)
        return real_eval(code, environment)  # type: ignore[arg-type]

    from app.apim_expr_runtime import BOUND_HELPER_NAMES

    with patch("builtins.eval", spy):
        assert _evaluate("@(1)") == 1
    # The per-evaluation helpers are built only for code that names them.
    assert set(seen) - {"context", "__builtins__"} == set(ALLOWED_FUNCTIONS) - BOUND_HELPER_NAMES
    seen.clear()
    with patch("builtins.eval", spy):
        _evaluate("@(_try_get_value != null && _try_parse_jwt != null && _try_parse_int32 != _try_parse_int64)")
    assert set(seen) - {"context", "__builtins__"} == set(ALLOWED_FUNCTIONS)


def test_every_allowed_name_resolves_when_an_expression_names_it() -> None:
    from app.apim_expr import ALLOWED_FUNCTIONS

    for name in sorted(ALLOWED_FUNCTIONS):
        _evaluate(f"@({name})")


# --- The seam between translating and running --------------------------------


def test_translation_needs_no_request_and_its_result_can_be_read() -> None:
    from app.apim_expr_translate import (
        Assignment,
        Declare,
        Effect,
        Program,
        Return,
        UnsupportedTarget,
        Update,
        translate,
    )

    assert translate('@(context.Request.Method == "GET")') == Program(expression='context.Request.Method == "GET"')
    assert translate("@{ context.Request.Method }") == Program(expression="context.Request.Method")
    # `total += 2` keeps both readings; the run side picks the update because total is a local by then.
    assert translate("@{ var total = 1; total += 2; return total; }") == Program(
        statements=(
            Declare("total", "1"),
            Effect(
                text="total += 2",
                update=Update("total", "total + (2)"),
                assignment=Assignment(UnsupportedTarget("total +"), "2"),
                is_call=False,
            ),
            Return("total"),
        )
    )


def test_a_translated_program_is_reused_and_runs_against_each_context() -> None:
    from app.apim_expr import run_program
    from app.apim_expr_translate import translate

    source = '@{ var key = context.Request.Headers.GetValueOrDefault("x-key", "none"); return key; }'
    program = translate(source)
    assert translate(source) is program
    assert run_program(program, _context(headers={"x-key": "first"})) == "first"
    assert run_program(program, _context(headers={"x-key": "second"})) == "second"


def test_a_malformed_block_fails_in_translation_before_anything_runs() -> None:
    from app.apim_expr_translate import translate

    with pytest.raises(ValueError, match="must return on all code paths"):
        translate("@{ var a = 1; }")
    with pytest.raises(SyntaxError, match="Unclosed"):
        translate("@{ if (true) { return 1; }")


def test_compiling_an_expression_checks_names_without_a_request() -> None:
    from app.apim_expr_translate import compile_expression

    with pytest.raises(ValueError, match="Unsupported expression name: total"):
        compile_expression("total + 1", frozenset())
    code = compile_expression("total + 1", frozenset({"total"}))
    assert set(code.co_names) == {"_csharp_add", "total"}


def test_every_helper_the_translator_emits_is_declared() -> None:
    from app.apim_expr import ALLOWED_FUNCTIONS
    from app.apim_expr_translate import _CSharpAstTransformer

    assert set(_CSharpAstTransformer._methods.values()) <= set(ALLOWED_FUNCTIONS)


def test_allowed_names_are_exactly_the_declared_helpers() -> None:
    from app.apim_expr_runtime import _BOUND_HELPERS, _SHARED_HELPERS, ALLOWED_FUNCTIONS, build_environment

    assert set(_SHARED_HELPERS).isdisjoint(_BOUND_HELPERS)
    assert ALLOWED_FUNCTIONS == set(_SHARED_HELPERS) | set(_BOUND_HELPERS)
    environment = build_environment(_context(), {})
    assert set(environment) == ALLOWED_FUNCTIONS | {"context", "__builtins__"}
    assert environment["__builtins__"] == {}


# --- A stray closing brace ----------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "@{ return 1; } }",
        "@{ } return 1; }",
        "@{ var a = 1; } return a; }",
    ],
)
def test_a_stray_closing_brace_is_refused_instead_of_parsing_forever(expression: str) -> None:
    with pytest.raises(SyntaxError, match="Unexpected '}' in multi-statement expression"):
        _evaluate(expression)


def test_a_closing_brace_inside_a_string_or_a_block_is_not_stray() -> None:
    assert _evaluate('@{ var text = "}"; if (true) { return text; } return ""; }') == "}"


# --- message bodies and views ----------------------------------------------


def test_callout_body_read_as_bytes_with_preserve_content_can_be_read_again() -> None:
    body = CalloutBody(b"payload")
    assert body.AsBytes(True) == b"payload"
    assert body.AsBytes() == b"payload"


def test_matched_parameter_lookup_gives_the_default_for_an_absent_name() -> None:
    request = _context(variables={"_matched_parameters": {"id": "7"}}).request
    assert request.matched_parameters_get("id", "fallback") == "7"
    assert request.matched_parameters_get("absent", "fallback") == "fallback"


def test_request_as_http_message_keeps_1024_body_bytes_unless_told_otherwise() -> None:
    request = _context(body=b"a" * 2000, query={}, headers={}).request
    assert request.ToHttpMessage() == "GET /api/items HTTP/1.1\r\n\r\n" + "a" * 1024
    assert request.ToHttpMessage(3) == "GET /api/items HTTP/1.1\r\n\r\naaa"


def test_request_without_a_body_is_an_http_message_with_nothing_after_the_blank_line() -> None:
    assert _context(query={}, headers={}).request.ToHttpMessage() == "GET /api/items HTTP/1.1\r\n\r\n"


def test_a_status_without_a_standard_phrase_has_an_empty_status_reason() -> None:
    response = _context(response_status_code=599, response_headers={"x-a": "1"}).response
    assert response.StatusReason == ""


def test_a_message_view_shows_its_parts_by_name() -> None:
    response = _context(response_status_code=200).response
    assert repr(response) == "_ExpressionResponse(status_code=200, headers={}, body=None)"


# --- clock, deployment and backend URL --------------------------------------


def test_the_request_start_time_is_fixed_by_its_first_read() -> None:
    variables: dict[str, object] = {}
    with patch("app.apim_expr.time") as clock:
        clock.time.side_effect = [100.0, 200.0, 300.0]
        clock.perf_counter.side_effect = [10.0, 15.0, 17.0, 19.0]
        first = build_expression_context(_request(variables=variables))
        stamp = first.Timestamp
        assert first.Timestamp == stamp
        later = build_expression_context(_request(variables=variables))
        assert later.Timestamp == stamp
        assert later.Elapsed.TotalSeconds == 5.0


def test_deployments_that_differ_have_different_hash_codes() -> None:
    def hash_code(region: str) -> object:
        return _evaluate("@(context.Deployment.GetHashCode())", variables={"location": region})

    assert hash_code("north") == hash_code("north")
    assert hash_code("north") != hash_code("south")


def test_a_backend_address_without_a_scheme_is_reached_over_http() -> None:
    url = _context(variables={"selected_backend_url": "//backend.example/base"}).request.Url
    assert (url.Scheme, url.Port) == ("http", 80)


def test_only_the_trailing_slash_of_a_backend_path_is_removed() -> None:
    context = _context(variables={"selected_backend_url": "https://backend.example/boX/"})
    assert context.request.Url.Path == "/boX/api/items"


# --- statements ------------------------------------------------------------


def test_a_bare_return_gives_null() -> None:
    # C# would refuse this at save time; the simulator reads it as `return null`.
    assert _evaluate("@{ return; }") is None


def test_statements_in_a_nested_block_see_the_context_and_outer_locals() -> None:
    assert _evaluate('@{ var a = "x"; { a = context.Request.Method + a; } return a; }') == "GETx"


def test_compound_assignment_can_read_the_context() -> None:
    assert _evaluate('@{ var a = "x"; a += context.Request.Method; return a; }') == "xGET"


def test_indexer_and_property_targets_can_be_computed_from_context_and_locals() -> None:
    assert (
        _evaluate(
            "@{ var o = new JObject(); o[context.Request.Method] = 1; "
            'o.Property(context.Request.Method).Value = 2; return o["GET"]; }'
        )
        == 2
    )
    assert _evaluate('@{ var o = new JObject(); var k = "a"; o[k] = 3; return o["a"]; }') == 3


def test_a_jproperty_name_cannot_be_assigned() -> None:
    with pytest.raises(ValueError, match=r"^Only the Value of a JProperty can be assigned\.$"):
        _evaluate('@{ var o = new JObject(); o["a"] = 1; o.Property("a").Name = "x"; return o; }')


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        (
            '@{ context.Variables["a"] = 1; return 1; }',
            "Indexer assignment is only supported on JObject and JArray; use set-variable for context variables.",
        ),
        ("@{ if (1) { return 1; } return 2; }", "C# condition must evaluate to Boolean."),
        ('@{ foreach (var _x in "ab") { } return 1; }', "Loop variables cannot start with an underscore"),
    ],
)
def test_statement_refusals_explain_themselves(expression: str, message: str) -> None:
    with pytest.raises(ValueError) as raised:
        _evaluate(expression)
    assert str(raised.value) == message


# --- loops -----------------------------------------------------------------


def test_loop_statements_can_read_the_context_in_every_clause() -> None:
    expression = (
        "@{ var n = 0; for (var i = context.Response.StatusCode; i < context.Response.StatusCode + 3; "
        "i += context.Response.StatusCode - 199) { n++; } return n; }"
    )
    assert _evaluate(expression, response_status_code=200) == 3
    assert _evaluate('@{ foreach (var c in "ab") { return context.Request.Method + c; } return ""; }') == "GETa"


@pytest.mark.parametrize(
    "loop",
    [
        "foreach (var c in text) { n++; }",
        "for (var i = 0; i < text.Length; i++) { n++; }",
    ],
)
def test_a_loop_may_run_up_to_the_iteration_limit_and_no_further(loop: str) -> None:
    expression = f'@{{ var text = (string)context.Variables["text"]; var n = 0; {loop} return n; }}'
    with patch("app.apim_expr._MAX_LOOP_ITERATIONS", 3):
        assert _evaluate(expression, variables={"text": "abc"}) == 3
        with pytest.raises(ValueError) as raised:
            _evaluate(expression, variables={"text": "abcd"})
    assert str(raised.value) == "Loop exceeded the iteration limit."


# --- .NET failures ----------------------------------------------------------


_FAILED = "Expression evaluation failed. "


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        (
            "@{ foreach (var x in context.Response.Body) { } return 1; }",
            "Object reference not set to an instance of an object.",
        ),
        ('@("a".Split(",")[3])', "Index was outside the bounds of the array."),
        ("@(1 / 0)", "Attempted to divide by zero."),
        (
            '@(new Dictionary<string,string>()["a"])',
            "The given key 'a' was not present in the dictionary."
            "\r\n   at System.Collections.Generic.Dictionary`2.get_Item(TKey key)",
        ),
        (
            '@(context.Variables["a"])',
            "The given key 'a' was not present in the Variables dictionary."
            "\r\n   at Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.ReadOnlyDictionaryWithKeyDiagnostics`2"
            ".get_Item(TKey key) in C:\\__w\\1\\s\\Proxy\\Gateway.Contracts\\Context\\"
            "ReadOnlyDictionaryWithKeyDiagnostics.cs:line 41",
        ),
    ],
)
def test_a_runtime_failure_carries_the_dotnet_message(expression: str, message: str) -> None:
    with pytest.raises(ValueError) as raised:
        _evaluate(expression)
    assert str(raised.value) == _FAILED + message


def test_a_missing_member_of_a_value_is_not_reported_as_a_null_reference() -> None:
    with pytest.raises(AttributeError, match="Nope"):
        _evaluate('@("abc".Nope)')
    # An AttributeError that names no member is not a member read on null either.
    assert _dotnet_failure(AttributeError("helper failed")) is None


# --- what the context holds, by the member a policy reads ------------------

_WORKING_VALUES = {
    "_expression_api": {
        "Id": "orders",
        "Name": "Orders",
        "Path": "/shop/orders/",
        "Version": 2,
        "Revision": 3,
        "Protocols": ["http"],
        "ServiceUrl": "http://backend.test:8080",
    },
    "_expression_operation": {"Id": "list", "Name": "List", "Method": "GET"},
    "_expression_product": {"Id": "gold", "Name": "Gold"},
    "_expression_subscription": {"Id": "s1", "Name": "First"},
    "_expression_user": {"Id": "u1", "Email": "a@b.test"},
    "_expression_workspace": {"Id": "w1", "Name": "Team"},
    "location": "uksouth",
    "gateway_id": "edge",
    "service_id": "svc",
    "service_name": "contoso",
    "gateway_is_managed": False,
    "request_id": "r1",
    "_last_error": {
        "Source": "rate-limit",
        "Reason": "TooMany",
        "Message": "Slow down",
        "Scope": "api",
        "Section": "inbound",
        "Path": "rate-limit[1]",
        "PolicyId": "limit",
    },
}


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        ("Api.Id", "orders"),
        ("Api.Name", "Orders"),
        ("Api.Path", "/shop/orders"),
        ("Api.Version", "2"),
        ("Api.Revision", "3"),
        ("Api.ServiceUrl.Host", "backend.test"),
        ("Api.ServiceUrl.Path", "/"),
        ("Api.ServiceUrl.ToString()", "http://backend.test:8080/"),
        ("Operation.Id", "list"),
        ("Operation.Method", "GET"),
        ("Product.Id", "gold"),
        ("Subscription.Id", "s1"),
        ("User.Email", "a@b.test"),
        ("Workspace.Id", "w1"),
        ("Deployment.Region", "uksouth"),
        ("Deployment.GatewayId", "edge"),
        ("Deployment.ServiceId", "svc"),
        ("Deployment.ServiceName", "contoso.azure-api.net"),
        ("Deployment.Gateway.Id", "edge"),
        ("Deployment.Gateway.IsManaged", False),
        ("RequestId", "r1"),
        ("LastError.Source", "rate-limit"),
        ("LastError.Reason", "TooMany"),
        ("LastError.Message", "Slow down"),
        ("LastError.Scope", "api"),
        ("LastError.Section", "inbound"),
        ("LastError.Path", "rate-limit[1]"),
        ("LastError.PolicyId", "limit"),
    ],
)
def test_a_context_member_shows_what_the_gateway_resolved(member: str, expected: object) -> None:
    assert _evaluate(f"@(context.{member})", variables=_WORKING_VALUES) == expected


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        ("Api.Id", ""),
        ("Api.Name", ""),
        ("Api.Path", ""),
        ("Api.Version", None),
        ("Api.Revision", "1"),
        ("Api.ServiceUrl", None),
        ("Operation.Id", ""),
        ("Product", None),
        ("Subscription", None),
        ("User", None),
        ("Workspace", None),
        ("Deployment.Region", "local"),
        ("Deployment.GatewayId", "managed"),
        ("Deployment.ServiceId", "apim-simulator"),
        ("Deployment.ServiceName", "apim-simulator.azure-api.net"),
        ("Deployment.Gateway.IsManaged", True),
        ("RequestId", ""),
        ("LastError", None),
    ],
)
def test_a_context_member_nothing_resolved_has_its_default(member: str, expected: object) -> None:
    assert _evaluate(f"@(context.{member})") == expected


def test_an_error_without_details_reads_as_empty_text() -> None:
    error = _context(variables={"_last_error": {"Reason": None}}).last_error

    assert error == apim_expr._ExpressionLastError(
        Source="", Reason=None, Message="", Scope="", Section="", Path="", PolicyId=""
    )


def test_an_api_path_keeps_its_own_letters_and_gains_one_leading_slash() -> None:
    assert _context(variables={"_expression_api": {"Path": "X/orders/X/"}}).Api.Path == "/X/orders/X"


def test_an_api_offers_https_unless_it_says_otherwise() -> None:
    assert tuple(_context().Api.Protocols) == ("https",)
    assert tuple(_context(variables=_WORKING_VALUES).Api.Protocols) == ("http",)


def test_a_graphql_resolver_sees_its_arguments_and_parent_but_no_api() -> None:
    context = _context(
        variables={**_WORKING_VALUES, "_graphql_arguments": {"id": 7}, "_graphql_parent": {"name": "Ada"}}
    )

    assert (context.Api, context.Operation, context.Deployment) == (None, None, None)
    assert evaluate_apim_expression('@(context.GraphQL.Arguments["id"])', context) == 7
    assert evaluate_apim_expression('@(context.GraphQL.Parent["name"])', context) == "Ada"
    namespace = "Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context"
    assert str(context.graphql.Arguments) == f"{namespace}.GraphQLArguments"
    assert str(context.graphql.Parent) == f"{namespace}.GraphQLParentFieldValue"


def test_only_a_graphql_resolver_has_a_graphql_member() -> None:
    assert _context().graphql is None


@pytest.mark.parametrize(
    ("variables", "path", "seen"),
    [
        ({"_expression_api": {"Path": "/shop/"}}, "/shop/list", "/list"),
        ({"_expression_api": {"Path": "shop"}}, "/shop", "/"),
        ({"_expression_api": {"Path": "/X/"}}, "/X/list", "/list"),
        ({"_expression_api": {"Path": "shop"}}, "/shopping", "/shopping"),
        ({"_expression_api": {"Path": "shop"}}, "/other", "/other"),
        ({"_expression_api": {"Path": ""}}, "/shop", "/shop"),
        ({"_expression_api": {"Path": "shop"}, "_rewrite_uri_applied": True}, "/shop/list", "/shop/list"),
        ({}, "shop", "/shop"),
    ],
)
def test_the_url_path_leaves_out_the_apis_own_path(variables: dict[str, object], path: str, seen: str) -> None:
    assert _evaluate("@(context.Request.Url.Path)", variables=variables, path=path) == seen


def test_the_service_url_recorded_for_the_trace_stands_in_for_the_apis() -> None:
    assert (
        _evaluate("@(context.Request.Url.Host)", variables={"_api_service_url": "http://traced.test"}) == "traced.test"
    )
    assert apim_expr._service_url(_request()) == ""


@pytest.mark.parametrize(
    ("current", "view"),
    [
        (None, {"a+b": ["1%202"], "c": ["3"]}),
        ({"a b": ["1 2"], "c": "3"}, {"a+b": ["1%202"], "c": ["3"]}),
        ({"a b": ["changed"]}, {"a b": ["changed"]}),
        ({"new": [5]}, {"new": ["5"]}),
    ],
    ids=["untouched", "same values", "changed value", "added name"],
)
def test_the_query_is_shown_as_sent_until_a_policy_changes_it(current: object, view: dict[str, list[str]]) -> None:
    assert apim_expr._query_view("a+b=1%202&&c=3", current) == view


def test_an_empty_query_string_has_no_values() -> None:
    assert apim_expr._raw_query("") == {}


def test_a_header_a_policy_set_is_not_split_at_its_commas() -> None:
    headers = {"accept": "a, b", "x-list": "c, d"}

    assert dict(_context(headers=headers).request.headers) == {"Accept": ["a", "b"], "X-List": ["c", "d"]}
    set_by_policy = _context(headers=headers, variables={"_policy_set_headers": {"accept", "x-list"}})
    assert dict(set_by_policy.request.headers) == {"Accept": ["a, b"], "X-List": ["c, d"]}


def test_an_unknown_header_keeps_its_own_capitals() -> None:
    assert list(_context(headers={"X-API-key": "1"}).request.headers) == ["X-API-key"]


def test_the_later_of_two_spellings_of_a_known_header_is_the_one_shown() -> None:
    # A plain dict can hold both spellings; the request's own header map merges them first.
    variables = {"_request_headers": {"accept": "b", "Accept": "a"}}
    assert dict(_context(variables=variables).request.headers) == {"Accept": ["a"]}


def test_a_response_can_be_written_as_an_http_message() -> None:
    context = _context(response_status_code=200, response_headers={"x-a": "1"}, response_body=b"hello")

    assert context.response.ToHttpMessage() == "HTTP/1.1 200 OK\r\nx-a: 1\r\n\r\nhello"
    assert context.response.ToHttpMessage(2) == "HTTP/1.1 200 OK\r\nx-a: 1\r\n\r\nhe"
    assert context.response.body.AsString() == "hello"
    long_body = _context(response_status_code=200, response_body=b"a" * 1025).response
    assert long_body.ToHttpMessage() == "HTTP/1.1 200 OK\r\n\r\n" + "a" * 1024
    assert _context(response_status_code=204).response.ToHttpMessage() == "HTTP/1.1 204 No Content\r\n\r\n"


def test_a_message_part_is_built_once_on_first_read() -> None:
    class View:
        _source = staticmethod(lambda: "request")

        @apim_expr._OnFirstRead
        def part(self, request: object) -> list[object]:
            return [request]

    view = View()

    assert view.part == ["request"]
    assert view.part is view.part
    assert view._part is view.part


class _Listed:
    def as_dict_lists(self) -> dict[str, list[str]]:
        return {}


@pytest.mark.parametrize(
    ("values", "certain"),
    [
        (None, True),
        ({"a": "b"}, True),
        ({"a": ["b"]}, True),
        ({"a": 5}, False),
        ({"a": ["b", 5]}, False),
        (_Listed(), False),
    ],
    ids=["none", "text", "list of text", "number", "mixed list", "another map"],
)
def test_a_view_waits_for_first_read_only_when_it_is_sure_to_build(values: object, certain: bool) -> None:
    assert apim_expr._views_cannot_fail(values) is certain


def test_a_variable_of_a_type_without_a_clr_name_is_handed_over_as_it_is() -> None:
    assert apim_expr._typed_variable("v", [1], str) == [1]


def test_a_program_that_ends_without_returning_is_refused() -> None:
    program = apim_expr.Program(statements=())
    with pytest.raises(ValueError, match=r"^Multi-statement expression must return on all code paths\.$"):
        apim_expr.run_program(program, _context())


def test_a_condition_that_is_not_a_boolean_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^C# condition must evaluate to Boolean\.$"):
        apim_expr.evaluate_apim_condition("@(1)", _context())
