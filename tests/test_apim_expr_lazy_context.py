"""context.Request and context.Response build their parts on first read.

The equivalence cases compare the views against a frozen copy of the eager
construction they replaced (`_frozen_request` below), so the oracle does not
share the code under test. Only the constant header tables are imported; the
change did not touch them.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import pytest

import app.apim_expr as apim_expr
from app.apim_expr import (
    _CONNECTION_OPTIONS,
    _KNOWN_ORDER,
    _UNSPLIT_HEADERS,
    ExpressionMap,
    build_expression_context,
    evaluate_apim_expression,
)
from app.policy import PolicyRequest
from app.policy_model import MultiValueMap

# --- Frozen copy of the eager construction (app/apim_expr.py before the change) ---


def _old_split_url(url: str) -> tuple[str, str, int | None, str, str]:
    if not url:
        return "", "", None, "", ""
    parts = urlsplit(url)
    try:
        explicit_port = parts.port
    except ValueError:
        explicit_port = None
    return parts.scheme, parts.hostname or "", explicit_port, parts.path, parts.query


def _old_raw_query(query_string: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for pair in query_string.split("&") if query_string else ():
        if not pair:
            continue
        name, _, value = pair.partition("=")
        values.setdefault(name, []).append(value)
    return values


def _old_as_value_lists(values: Any) -> dict[str, Any]:
    if hasattr(values, "as_dict_lists"):
        return values.as_dict_lists()
    if not isinstance(values, dict):
        return {}
    return {str(key): [value] if isinstance(value, str) else value for key, value in values.items()}


def _old_query_view(query_string: str, current: Any) -> dict[str, list[str]]:
    raw = _old_raw_query(query_string)
    decoded = _old_as_value_lists(current) if current is not None else None
    if decoded is None:
        return raw
    view: dict[str, list[str]] = {}
    for name, values in decoded.items():
        sent = next((raw[key] for key in raw if unquote(key.replace("+", " ")) == name), None)
        same = sent is not None and [unquote(item.replace("+", " ")) for item in sent] == list(values)
        raw_name = next((key for key in raw if unquote(key.replace("+", " ")) == name), name)
        view[raw_name if same else name] = list(sent) if same and sent is not None else [str(item) for item in values]
    return view


def _old_url(scheme: str, host: str, port: int | None, path: str, query: dict[str, list[str]]) -> dict[str, Any]:
    text = "&".join(f"{name}={value}" for name, values in query.items() for value in values)
    port = port or (80 if scheme == "http" else 443)
    query_string = f"?{text}" if text else ""
    default_port = 80 if scheme == "http" else 443
    shown_port = "" if port == default_port else f":{port}"
    return {
        "Scheme": scheme,
        "Host": host,
        "Port": port,
        "Path": path,
        "QueryString": query_string,
        "Query": list(query.items()),
        "str": f"{scheme}://{host}{shown_port}{path}{query_string}",
    }


def _old_parse_url(url: str, *, fallback_path: str, fallback_host: str) -> dict[str, Any]:
    url_scheme, hostname, explicit_port, path, query_string = _old_split_url(url)
    return _old_url(
        url_scheme or "https",
        fallback_host or hostname,
        explicit_port,
        path or fallback_path,
        _old_raw_query(query_string),
    )


def _old_header_values(name: str, values: list[str]) -> list[str]:
    if name.lower() == "connection":
        parts = [part.strip() for value in values for part in str(value).split(",")]
        options = [part for part in parts if part.lower() in _CONNECTION_OPTIONS]
        return options or parts
    if name.lower() in _UNSPLIT_HEADERS:
        return list(values)
    return [part.strip() for value in values for part in str(value).split(",")]


def _old_header_view(req: PolicyRequest, headers: Any) -> dict[str, list[str]]:
    values = _old_as_value_lists(headers)
    spellings = req.variables.get("_caller_header_spellings")
    spellings = spellings if isinstance(spellings, dict) else {}
    caller_sent = req.variables.get("forwarded_for") or req.variables.get("_caller_forwarded_for")
    hidden = set() if caller_sent else {"x-forwarded-for"}
    known: list[tuple[int, str, list[str]]] = []
    rest: dict[str, list[str]] = {}
    for name, items in values.items():
        lowered = name.lower()
        if lowered in hidden:
            continue
        entry = _KNOWN_ORDER.get(lowered)
        if entry is not None:
            known.append((entry[0], entry[1], _old_header_values(name, items)))
        else:
            spelled = spellings.get(lowered) or (
                name if name != lowered else "-".join(part.capitalize() for part in name.split("-"))
            )
            rest[spelled] = _old_header_values(name, items)
    return {name: items for _, name, items in sorted(known, key=lambda item: item[0])} | rest


def _old_service_url(req: PolicyRequest) -> str:
    api = req.variables.get("_expression_api")
    named = api.get("ServiceUrl") if isinstance(api, dict) else None
    return str(named or req.variables.get("_api_service_url") or "")


def _old_backend_path(req: PolicyRequest) -> str:
    path = req.path if req.path.startswith("/") else f"/{req.path}"
    if req.variables.get("_rewrite_uri_applied"):
        return path
    api = req.variables.get("_expression_api")
    prefix = "/" + str(api.get("Path") or "").strip("/") if isinstance(api, dict) and api.get("Path") else ""
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        return path[len(prefix) :] or "/"
    return path


def _frozen_request(req: PolicyRequest) -> dict[str, Any]:
    incoming_host = str(req.variables.get("forwarded_host") or req.variables.get("incoming_host") or "")
    host = incoming_host.split(",", 1)[0].strip()
    if ":" in host and not host.startswith("["):
        host = host.rsplit(":", 1)[0]
    request_headers = req.variables.get("_request_headers")
    if request_headers is None or (
        not isinstance(request_headers, dict) and not hasattr(request_headers, "as_dict_lists")
    ):
        request_headers = req.headers
    request_query = req.variables.get("_request_query")
    if request_query is None or (not isinstance(request_query, dict) and not hasattr(request_query, "as_dict_lists")):
        request_query = req.query
    matched_parameters = req.variables.get("_matched_parameters")
    if not isinstance(matched_parameters, dict):
        matched_parameters = {}
    original = str(req.variables.get("original_request_url") or "")
    original_path = str(req.variables.get("_request_path") or req.path)
    original_url = _old_parse_url(original, fallback_path=original_path, fallback_host=host)
    query = _old_query_view(_old_split_url(original)[4], request_query)
    path = _old_backend_path(req)
    base = str(req.variables.get("selected_backend_url") or _old_service_url(req))
    scheme, backend_host, port, base_path, _ = _old_split_url(base)
    if not backend_host:
        url = _old_url(original_url["Scheme"], original_url["Host"], original_url["Port"], path, query)
    else:
        url = _old_url(scheme or "http", backend_host, port, base_path.rstrip("/") + path, query)
    return {
        "method": req.method,
        "path": path,
        "headers": list(_old_header_view(req, request_headers).items()),
        "query": list(query.items()),
        "matched_parameters": [(k, v) for k, v in matched_parameters.items() if not str(k).startswith("*")],
        "original_host": host,
        "ip_address": str(req.variables.get("client_ip") or ""),
        "body": req.body or None,
        "original_url": original_url,
        "url": url,
    }


def _frozen_response(req: PolicyRequest) -> dict[str, Any]:
    headers = _old_as_value_lists(req.response_headers or req.variables.get("_response_headers") or {})
    return {
        "status_code": req.response_status_code or 0,
        "headers": [(str(key), value) for key, value in headers.items()],
        "body": req.response_body or None,
    }


# --- What the new views show, in the same plain shape ---


def _url_shape(url: Any) -> dict[str, Any]:
    assert isinstance(url.Query, ExpressionMap) and url.Query.dictionary == "Query"
    return {
        "Scheme": url.Scheme,
        "Host": url.Host,
        "Port": url.Port,
        "Path": url.Path,
        "QueryString": url.QueryString,
        "Query": list(url.Query.items()),
        "str": str(url),
    }


def _request_shape(view: Any) -> dict[str, Any]:
    assert isinstance(view.headers, ExpressionMap) and view.headers.dictionary == ""
    assert isinstance(view.query, ExpressionMap) and view.query.dictionary == "Query"
    assert isinstance(view.matched_parameters, ExpressionMap) and view.matched_parameters.dictionary == ""
    return {
        "method": view.method,
        "path": view.path,
        "headers": list(view.headers.items()),
        "query": list(view.query.items()),
        "matched_parameters": list(view.matched_parameters.items()),
        "original_host": view.original_host,
        "ip_address": view.ip_address,
        "body": view.body.AsBytes(True) if view.body is not None else None,
        "original_url": _url_shape(view.original_url),
        "url": _url_shape(view.url),
    }


def _response_shape(view: Any) -> dict[str, Any]:
    assert isinstance(view.headers, ExpressionMap) and view.headers.dictionary == ""
    return {
        "status_code": view.status_code,
        "headers": list(view.headers.items()),
        "body": view.body.AsBytes(True) if view.body is not None else None,
    }


def _req(**overrides: Any) -> PolicyRequest:
    fields: dict[str, Any] = {"method": "GET", "path": "/api/items", "query": {}, "headers": {}, "variables": {}}
    fields.update(overrides)
    return PolicyRequest(**fields)


_CASES: dict[str, dict[str, Any]] = {
    "plain": {},
    "repeated and comma header values": {
        "headers": MultiValueMap(
            {
                "x-multi": ["a, b", "c"],
                "cookie": "a=1, b=2",
                "Connection": "close, X-Hop",
                "user-agent": "agent/1, more",
                "accept": "text/html, application/json",
                "content-length": "4",
                "host": "gw.example",
            }
        ),
    },
    "caller header spellings and forwarded-for hidden": {
        "headers": {"x-custom-thing": "1", "x-other": "2", "x-forwarded-for": "10.0.0.1", "ACCEPT": "*/*"},
        "variables": {"_caller_header_spellings": {"x-custom-thing": "X-CUSTOM-thing"}},
    },
    "forwarded-for sent by the caller is shown": {
        "headers": {"x-forwarded-for": "10.0.0.1"},
        "variables": {"forwarded_for": "10.0.0.1"},
    },
    "header override dict with lists": {
        "headers": {"x-key": "ignored"},
        "variables": {"_request_headers": {"X-Test": ["one", "two"], "authorization": "Bearer a,b"}},
    },
    "policy-modified query against the raw query": {
        "query": MultiValueMap({"a": "x y", "b": ["1", "2"], "added": "new"}),
        "variables": {
            "original_request_url": "http://gw.example/api/items?a=x+y&b=1&b=3&c=%2F&&d",
            "_request_query": MultiValueMap({"a": "x y", "b": ["1", "2"], "added": "new"}),
        },
    },
    "raw query only": {
        "variables": {"original_request_url": "http://gw.example/api/items?q=%20one&q=two&flag"},
    },
    "query override as a plain dict": {
        "variables": {"_request_query": {"mode": "debug", "list": ["a", "b"]}},
    },
    "matched parameters with a wildcard": {
        "variables": {"_matched_parameters": {"id": "42", "*": "rest/of/path", "*tail": "x", "name": "n"}},
    },
    "matched parameters not a dict": {"variables": {"_matched_parameters": ["id"]}},
    "forwarded host with port": {
        "variables": {
            "forwarded_host": " first.example:8443 , second.example:80 ",
            "incoming_host": "in.example",
            "original_request_url": "https://first.example:8443/api/items?x=1",
            "client_ip": "203.0.113.9",
        },
    },
    "ipv6 host": {
        "variables": {"incoming_host": "[::1]:8000", "original_request_url": "http://[::1]:8000/api/items?z=1"},
    },
    "rewrite-uri applied": {
        "path": "/backend/rewritten",
        "variables": {
            "_rewrite_uri_applied": True,
            "_expression_api": {"Path": "backend", "ServiceUrl": "https://svc.example/base/"},
            "original_request_url": "https://gw.example/backend/orig",
        },
    },
    "api prefix stripped and service url": {
        "path": "/api/items/7",
        "variables": {
            "_expression_api": {"Path": "/api/", "ServiceUrl": "http://svc.example:8080/root"},
            "_request_path": "/api/items/7",
        },
    },
    "selected backend url": {
        "path": "items",
        "variables": {
            "selected_backend_url": "https://backend.example:9443/v2/",
            "_api_service_url": "http://ignored.example",
            "original_request_url": "http://gw.example/items?k=v",
        },
    },
    "body and response present": {
        "body": b'{"a": 1}',
        "response_status_code": 201,
        "response_headers": {"Content-Type": "application/json", "X-Multi": "a, b"},
        "response_body": b"done",
    },
    "response headers from variables": {
        "variables": {"_response_headers": {"x-a": ["1", "2"], "x-b": "3"}},
        "response_status_code": 404,
    },
    "response headers as a multi-value map": {
        "response_headers": MultiValueMap({"x-a": ["1", "2"]}),
    },
    "empty body": {"body": b"", "response_body": b""},
}


@pytest.mark.parametrize("overrides", list(_CASES.values()), ids=list(_CASES))
def test_lazy_views_match_the_frozen_eager_construction(overrides: dict[str, Any]) -> None:
    expected_request = _frozen_request(_req(**overrides))
    expected_response = _frozen_response(_req(**overrides))
    context = build_expression_context(_req(**overrides))
    assert _request_shape(context.request) == expected_request
    assert _response_shape(context.response) == expected_response
    # The public members expressions and liquid read are the same objects.
    request = context.Request
    assert request.Headers is request.headers
    assert request.Url is request.url
    assert request.OriginalUrl is request.original_url
    assert request.Body is request.body
    assert request.MatchedParameters is request.matched_parameters
    assert request.Method == request.method
    assert request.IpAddress == request.ip_address


def _count(monkeypatch: pytest.MonkeyPatch, name: str) -> list[int]:
    calls = [0]
    original = getattr(apim_expr, name)

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(apim_expr, name, counted)
    return calls


def test_an_expression_that_reads_no_request_part_builds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    headers = _count(monkeypatch, "_header_view")
    query = _count(monkeypatch, "_query_view")
    request = _req(headers={"x-key": "demo"}, query={"mode": "debug"}, policy_variables={"x": "LOCAL"})
    assert evaluate_apim_expression('@(context.Variables["x"] == "LOCAL")', build_expression_context(request))
    assert headers == [0]
    assert query == [0]


def test_a_part_is_built_once_per_context_however_often_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    headers = _count(monkeypatch, "_header_view")
    request = _req(headers={"x-key": "demo", "x-other": "two"})
    context = build_expression_context(request)
    expression = '@(context.Request.Headers.GetValueOrDefault("x-key", "") + context.Request.Headers.GetValueOrDefault("x-other"))'
    assert evaluate_apim_expression(expression, context) == "demotwo"
    assert headers == [1]
    assert evaluate_apim_expression(expression, context) == "demotwo"
    assert headers == [1]
    # A new context is a new view: nothing is shared between evaluations.
    assert evaluate_apim_expression(expression, build_expression_context(request)) == "demotwo"
    assert headers == [2]


def test_the_request_is_unreachable_from_expressions_and_liquid() -> None:
    from app.policy_rewrite import _parse_set_body

    request = _req(headers={"x-key": "demo"}, policy_variables={"secret": "s3cret"})
    context = build_expression_context(request)
    for member in ("_source", "__dict__", "__slots__", "_headers"):
        with pytest.raises(ValueError, match="Private expression members are not accessible"):
            evaluate_apim_expression(f"@(context.Request.{member})", context)
        with pytest.raises(ValueError, match="Private expression members are not accessible"):
            evaluate_apim_expression(f"@(context.Response.{member})", context)
    probes = "".join(
        f"[{{{{context.{message}.{path}}}}}]"
        for message in ("Request", "Response")
        for path in ("_source", "__dict__._source", "_source.__closure__", "__dict__")
    )
    node = _parse_set_body(
        ElementTree.fromstring(f'<set-body template="liquid">{probes}{{{{context.Request.Method}}}}</set-body>')
    )
    node.apply(request)
    assert request.body.decode() == "[]" * 8 + "GET"


def test_repeated_body_reads_in_one_expression_behave_as_one_body() -> None:
    preserved = _req(body=b"p")
    context = build_expression_context(preserved)
    expression = "@(context.Request.Body.As<string>(preserveContent: true) + context.Request.Body.As<string>(true))"
    assert evaluate_apim_expression(expression, context) == "pp"
    assert preserved.body == b"p"

    consumed = _req(body=b"p")
    expression = "@(context.Request.Body.As<string>(preserveContent: true) + context.Request.Body.As<string>())"
    assert evaluate_apim_expression(expression, build_expression_context(consumed)) == "pp"
    assert consumed.body == b""

    twice = _req(body=b"p")
    with pytest.raises(ValueError, match="Object reference not set to an instance of an object."):
        evaluate_apim_expression(
            "@(context.Request.Body.As<string>() + context.Request.Body.As<string>())", build_expression_context(twice)
        )
    assert twice.body == b""


def test_repeated_response_body_reads_in_one_expression_behave_as_one_body() -> None:
    preserved = _req(response_body=b"r")
    expression = "@(context.Response.Body.As<string>(true) + context.Response.Body.As<string>(true))"
    assert evaluate_apim_expression(expression, build_expression_context(preserved)) == "rr"
    assert preserved.response_body == b"r"

    consumed = _req(response_body=b"r")
    # A consumed response body reads as empty afterwards rather than failing.
    expression = '@(context.Response.Body.As<string>() + "|" + context.Response.Body.As<string>())'
    assert evaluate_apim_expression(expression, build_expression_context(consumed)) == "r|"
    assert consumed.response_body == b""


def test_an_absent_body_is_null_and_message_text_reads_without_consuming() -> None:
    empty = _req()
    assert evaluate_apim_expression(
        "@(context.Request.Body == null && context.Response.Body == null)", build_expression_context(empty)
    )
    request = _req(body=b"keep", headers={"x-key": "demo"}, query={"q": "1"})
    message = evaluate_apim_expression("@(context.Request.ToHttpMessage())", build_expression_context(request))
    assert "x-key: demo" in message.lower() and message.endswith("keep")
    assert request.body == b"keep"


@pytest.mark.parametrize(
    ("variables", "error"),
    [
        ({"original_request_url": "http://[::1/api"}, ValueError),
        ({"selected_backend_url": "http://[not-ipv6]/"}, ValueError),
        ({"_expression_api": {"ServiceUrl": "http://[::1"}}, ValueError),
        # A policy can set these working variables; a value with no items fails the view.
        ({"_request_headers": {"x-a": 1}}, TypeError),
        ({"_request_query": {"a": 1}}, TypeError),
    ],
    ids=["original url", "backend url", "service url", "header values", "query values"],
)
def test_a_request_view_that_cannot_be_built_fails_before_evaluation(variables: dict[str, Any], error: type) -> None:
    with pytest.raises(error):
        build_expression_context(_req(variables=variables))


def test_a_url_failure_is_raised_before_a_header_failure_as_before() -> None:
    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        build_expression_context(
            _req(variables={"original_request_url": "http://[::1/api", "_request_headers": {"x-a": 1}})
        )
    with pytest.raises(TypeError):
        build_expression_context(
            _req(variables={"selected_backend_url": "http://[::1/api", "_request_headers": {"x-a": 1}})
        )


def test_the_views_keep_the_dataclass_text_and_equality() -> None:
    request = _req(headers={"x-key": "demo"}, response_status_code=200)
    first, second = build_expression_context(request), build_expression_context(request)
    assert first.request == second.request
    assert first.response == second.response
    assert repr(first.request).startswith(
        "_ExpressionRequest(method='GET', path='/api/items', headers={'X-Key': ['demo']}"
    )
    assert repr(first.response) == "_ExpressionResponse(status_code=200, headers={}, body=None)"
    with pytest.raises(TypeError):
        hash(first.request)


def test_patch_target_names_still_exist() -> None:
    # The deferral tests patch these module attributes; a rename would make them pass vacuously.
    assert callable(apim_expr._header_view) and callable(apim_expr._query_view)
    with patch.object(apim_expr, "_header_view", wraps=apim_expr._header_view) as wrapped:
        build_expression_context(_req(headers={"a": "1"})).request.headers  # noqa: B018
    assert wrapped.call_count == 1


@pytest.mark.parametrize(
    "expression",
    [
        "@(context.Request?._source)",
        "@(context.Request?.__class__)",
        '@(_csharp_null_attr("a", "__class__"))',
        '@(_csharp_null_attr(_csharp_null_attr("a", "__class__"), "__mro__"))',
        '@(_csharp_null_call("a", "__len__"))',
        '@(_csharp_null_call("a", "__getattribute__", "__class__"))',
    ],
)
def test_a_null_conditional_member_cannot_be_private(expression: str) -> None:
    """The helpers behind `?.` take the member name as a value, which the compile-time refusal of `._x` never sees."""
    context = build_expression_context(_req(headers={"x-key": "demo"}))
    with pytest.raises(ValueError, match="^Private expression members are not accessible$"):
        evaluate_apim_expression(expression, context)


def test_a_null_conditional_public_member_still_reads() -> None:
    context = build_expression_context(_req(headers={"x-key": "demo"}))
    assert evaluate_apim_expression("@(context.Request?.Method)", context) == "GET"
    assert evaluate_apim_expression("@(context.Request.Method?.ToLower())", context) == "get"
    assert evaluate_apim_expression("@(((string)null)?.Length)", context) is None
    # Written as C#, an underscore after `?.` never becomes a null-conditional at all.
    with pytest.raises(SyntaxError):
        evaluate_apim_expression("@(context.Request.Method?.__class__)", context)
