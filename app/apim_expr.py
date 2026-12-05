"""Evaluate Azure API Management policy expressions, `@(...)` and `@{...}`, which are C#.

Three modules, one job each:

- `app.apim_expr_translate` turns expression text into a `Program`, and
  expression text plus the local names in scope into compiled code. It reads
  no request.
- `app.apim_expr_runtime` declares, once, every helper compiled code can call.
- This module builds the `ExpressionContext` for a request and runs a
  `Program` against it. It is the only one the gateway imports.
"""

from __future__ import annotations

import json

# Tests and the golden generator patch app.apim_expr.uuid.uuid4, so the name stays importable here.
import uuid as uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from app.apim_expr_runtime import (
    ALLOWED_FUNCTIONS,
    ExpressionMap,
    JwtValue,
    Long,
    _BoundProperty,
    _JObjectView,
    build_environment,
    split_last,
)
from app.apim_expr_runtime import (
    # Patched by tests and the golden generator as app.apim_expr._DateTimeNamespace.
    _DateTimeNamespace as _DateTimeNamespace,
)
from app.apim_expr_translate import (
    Block,
    Declare,
    Effect,
    For,
    Foreach,
    If,
    IndexTarget,
    LocalTarget,
    Program,
    Return,
    Simple,
    Statement,
    Target,
    UnsupportedTarget,
    interpolation_parts,
    translate,
)
from app.apim_expr_translate import (
    # Tests and the cache benchmark reach these as app.apim_expr._compile_expression and ._strip_outer_expression.
    _strip_outer_expression as _strip_outer_expression,
)
from app.apim_expr_translate import compile_expression as _compile_expression

if TYPE_CHECKING:
    from app.policy import PolicyRequest

__all__ = [
    "ALLOWED_FUNCTIONS",
    "CalloutBody",
    "CalloutResponse",
    "ExpressionContext",
    "ExpressionMap",
    "JwtValue",
    "build_expression_context",
    "evaluate_apim_condition",
    "evaluate_apim_expression",
    "is_apim_expression",
    "split_last",
]


class CalloutBody:
    def __init__(self, content: bytes, consume: Any = None):
        self._content = content
        self._consume = consume
        self._consumed = False

    def _read(self, preserve_content: bool) -> bytes:
        if self._consumed:
            return b""
        if not preserve_content:
            if self._consume is not None:
                self._consume()
            self._consumed = True
        return self._content

    def AsJObject(self, preserve_content: bool = False) -> dict[str, Any]:
        try:
            payload = json.loads(self._read(preserve_content).decode("utf-8"), object_hook=_JObjectView)
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Microsoft documents the runtime exception, but not its exact message.
            raise ValueError("The message body is not a valid JSON.") from None
        if not isinstance(payload, dict):
            # A JSON value that is not an object cannot be returned as JObject.
            raise ValueError("The body is not valid JSON.")
        return payload

    def AsString(self, preserve_content: bool = False) -> str:
        return self._read(preserve_content).decode("utf-8", errors="replace")


class CalloutResponse:
    def __init__(self, *, status_code: int, headers: dict[str, str], content: bytes, reason: str | None = None):
        self.StatusCode = status_code
        self.Headers = ExpressionMap(headers)
        self.Body = CalloutBody(content)
        self.ReasonPhrase = reason or ""


@dataclass(frozen=True)
class _ExpressionMetadata:
    """Readonly API-shaped metadata with public member names."""

    Id: str = ""
    Name: str = ""
    Path: str = ""
    Method: str = ""
    UrlTemplate: str = ""
    Version: str = ""
    Revision: str = ""
    Email: str = ""
    FirstName: str = ""
    LastName: str = ""
    Note: str = ""


@dataclass(frozen=True)
class _ExpressionGateway:
    Id: str = "local"
    InstanceId: str = "local"
    IsManaged: bool = True


@dataclass(frozen=True)
class _ExpressionDeployment:
    Region: str = "local"
    GatewayId: str = "local"
    ServiceId: str = "apim-simulator"
    ServiceName: str = "apim-simulator"
    Gateway: _ExpressionGateway = _ExpressionGateway()


@dataclass(frozen=True)
class _ExpressionWorkspace:
    Id: str = ""
    Name: str = ""


@dataclass(frozen=True)
class _ExpressionGraphQL:
    Arguments: dict[str, Any]
    Parent: Any


@lru_cache(maxsize=1024)
def _split_url(url: str) -> tuple[str, str, int | None, str, str, tuple[tuple[str, tuple[str, ...]], ...]]:
    """Scheme, host name, explicit port, path, query string and query values of a URL.

    A context is built for every expression, so one request parses the same
    original URL many times. The result is immutable; the cap bounds entry
    count, not bytes.
    """
    if not url:
        return "", "", None, "", "", ()
    parts = urlsplit(url)
    try:
        explicit_port = parts.port
    except ValueError:
        explicit_port = None
    query = parse_qs(parts.query, keep_blank_values=True)
    return (
        parts.scheme,
        parts.hostname or "",
        explicit_port,
        parts.path,
        parts.query,
        tuple((name, tuple(values)) for name, values in query.items()),
    )


@dataclass(frozen=True)
class _ExpressionUrl:
    """IUrl: the URL as the caller sent it, before any rewrite-uri."""

    Scheme: str
    Host: str
    Port: int
    Path: str
    QueryString: str
    Query: ExpressionMap

    @classmethod
    def parse(cls, url: str, *, fallback_path: str, fallback_host: str) -> _ExpressionUrl:
        url_scheme, hostname, explicit_port, path, query_string, query = _split_url(url)
        scheme = url_scheme or "https"
        return cls(
            Scheme=scheme,
            Host=fallback_host or hostname,
            Port=explicit_port or (80 if scheme == "http" else 443),
            Path=path or fallback_path,
            QueryString=f"?{query_string}" if query_string else "",
            # A fresh map and fresh lists every time: only the parse is shared.
            Query=ExpressionMap({name: list(values) for name, values in query}),
        )

    def __str__(self) -> str:
        default_port = 80 if self.Scheme == "http" else 443
        port = "" if self.Port == default_port else f":{self.Port}"
        return f"{self.Scheme}://{self.Host}{port}{self.Path}{self.QueryString}"


@dataclass(frozen=True)
class _ExpressionRequest:
    method: str
    path: str
    headers: ExpressionMap
    query: ExpressionMap
    matched_parameters: ExpressionMap
    original_host: str
    ip_address: str
    body: CalloutBody | None = None
    original_url: _ExpressionUrl | None = None

    def headers_get(self, key: str, default: Any = "") -> Any:
        return self.headers.GetValueOrDefault(key, default)

    def query_get(self, key: str, default: Any = "") -> Any:
        return self.query.GetValueOrDefault(key, default)

    def matched_parameters_get(self, key: str, default: Any = "") -> Any:
        return self.matched_parameters.get(key, default)

    def ToHttpMessage(self, limit: int = 1024) -> str:
        from app.http_message import request_http_message

        body = self.body.AsString(True).encode("utf-8") if self.body is not None else b""
        return request_http_message(self.method, self.path, self.headers, body, limit, query=self.query)


@dataclass(frozen=True)
class _ExpressionResponse:
    status_code: int
    headers: ExpressionMap
    body: CalloutBody | None = None

    def headers_get(self, key: str, default: Any = "") -> Any:
        return self.headers.GetValueOrDefault(key, default)

    def ToHttpMessage(self, limit: int = 1024) -> str:
        from app.http_message import response_http_message

        body = self.body.AsString(True).encode("utf-8") if self.body is not None else b""
        return response_http_message(self.status_code, self.headers, body, limit)


@dataclass(frozen=True)
class _ExpressionSubscription:
    id: str

    @property
    def Id(self) -> str:
        return self.id


@dataclass(frozen=True)
class _ExpressionLastError:
    Source: str = ""
    Reason: str | None = ""
    Message: str = ""
    Scope: str | None = ""
    Section: str = ""
    Path: str | None = ""
    PolicyId: str | None = ""


_NO_DEFAULT: Any = object()


@dataclass(frozen=True)
class ExpressionContext:
    request: _ExpressionRequest
    response: _ExpressionResponse
    subscription: _ExpressionSubscription
    variables: ExpressionMap
    LastError: _ExpressionLastError
    User: _ExpressionMetadata | None = None
    Deployment: _ExpressionDeployment = _ExpressionDeployment()
    Api: _ExpressionMetadata = _ExpressionMetadata()
    Operation: _ExpressionMetadata = _ExpressionMetadata()
    Product: _ExpressionMetadata | None = None
    GraphQL: _ExpressionGraphQL | None = None
    RequestId: str = ""
    Workspace: _ExpressionWorkspace | None = None

    @property
    def Request(self) -> _ExpressionRequest:
        return self.request

    @property
    def Response(self) -> _ExpressionResponse:
        return self.response

    @property
    def Subscription(self) -> _ExpressionSubscription | None:
        """APIM exposes no subscription object for a call made without a subscription key."""
        return self.subscription if self.subscription.id else None

    def variables_get(self, key: str, default: Any = None) -> Any:
        # Without a default APIM returns default(T): null for the object and string lookups fragments use.
        # With one, C# infers T from it, so GetValueOrDefault("n", "60") is a string lookup.
        expected = type(default) if type(default) in _CLR_TYPE_NAMES else None
        return _typed_variable(key, self.variables.get(key, default), expected)

    def variables_get_as(self, type_name: str, key: str, default: Any = _NO_DEFAULT) -> Any:
        """GetValueOrDefault<T>: T is written out, so <object> accepts any stored value."""
        expected = _CSHARP_LOOKUP_TYPES.get(type_name)
        if default is _NO_DEFAULT:
            # default(T): zero or false for a value type, null for a reference type.
            default = None if expected in (None, str) else expected()
        return _typed_variable(key, self.variables.get(key, default), expected)


_CLR_TYPE_NAMES: dict[type, str] = {
    str: "System.String",
    bool: "System.Boolean",
    int: "System.Int32",
    Long: "System.Int64",
    float: "System.Double",
}
_CSHARP_LOOKUP_TYPES: dict[str, type] = {
    "string": str,
    "String": str,
    "bool": bool,
    "Boolean": bool,
    "int": int,
    "Int32": int,
    "long": Long,
    "Int64": Long,
    "double": float,
    "Double": float,
}


def _typed_variable(key: str, value: Any, expected: type | None) -> Any:
    """Refuse a stored value of another type, as a live gateway does.

    Observed 2026-12-04: a variable set with ``@(3)`` and read with a string
    default fails the expression rather than converting. Null and types this
    table does not name pass through.
    """
    actual = type(value)
    if expected is None or value is None or actual not in _CLR_TYPE_NAMES or actual is expected:
        return value
    raise InvalidCastError(
        f"Expression evaluation failed. Unable to convert context variable `{key}` of type "
        f"`{_CLR_TYPE_NAMES[actual]}` to the type of `{_CLR_TYPE_NAMES[expected]}`."
    )


class InvalidCastError(Exception):
    """A context variable holds a value of a different type than the lookup asked for."""


def _normalize_request(req: PolicyRequest) -> _ExpressionRequest:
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
    path = str(req.variables.get("_request_path") or req.path)
    return _ExpressionRequest(
        method=req.method,
        path=path,
        headers=ExpressionMap(_as_value_lists(request_headers)),
        query=ExpressionMap(_as_value_lists(request_query)),
        matched_parameters=ExpressionMap(matched_parameters),
        original_host=host,
        ip_address=str(req.variables.get("client_ip") or ""),
        body=CalloutBody(req.body, lambda: setattr(req, "body", b"")) if req.body else None,
        original_url=_ExpressionUrl.parse(
            str(req.variables.get("original_request_url") or ""), fallback_path=path, fallback_host=host
        ),
    )


def _as_value_lists(values: Any) -> dict[str, Any]:
    if hasattr(values, "as_dict_lists"):
        return values.as_dict_lists()
    if not isinstance(values, dict):
        return {}
    return {str(key): value for key, value in values.items()}


def build_expression_context(req: PolicyRequest) -> ExpressionContext:
    error = req.variables.get("_last_error")
    error_values = error if isinstance(error, dict) else {}
    return ExpressionContext(
        request=_normalize_request(req),
        response=_ExpressionResponse(
            status_code=req.response_status_code or 0,
            headers=ExpressionMap(
                _as_value_lists(req.response_headers or req.variables.get("_response_headers") or {})
            ),
            body=(
                CalloutBody(req.response_body, lambda: setattr(req, "response_body", b""))
                if req.response_body
                else None
            ),
        ),
        subscription=_ExpressionSubscription(id=str(req.variables.get("subscription_id") or "")),
        variables=ExpressionMap(req.variables, dictionary="Variables"),
        User=_ExpressionMetadata(**req.variables["_expression_user"])
        if req.variables.get("_expression_user")
        else None,
        Api=_ExpressionMetadata(**req.variables.get("_expression_api", {})),
        Operation=_ExpressionMetadata(**req.variables.get("_expression_operation", {})),
        Product=_ExpressionMetadata(**req.variables["_expression_product"])
        if req.variables.get("_expression_product")
        else None,
        Deployment=_ExpressionDeployment(
            Region=str(req.variables.get("location") or "local"),
            GatewayId=str(req.variables.get("gateway_id") or "local"),
            ServiceId=str(req.variables.get("service_id") or "apim-simulator"),
            ServiceName=str(req.variables.get("service_name") or "apim-simulator"),
            Gateway=_ExpressionGateway(
                Id=str(req.variables.get("gateway_id") or "local"),
                InstanceId=str(req.variables.get("gateway_id") or "local"),
                IsManaged=req.variables.get("gateway_is_managed", True) is not False,
            ),
        ),
        Workspace=_ExpressionWorkspace(**req.variables["_expression_workspace"])
        if req.variables.get("_expression_workspace")
        else None,
        GraphQL=_ExpressionGraphQL(req.variables["_graphql_arguments"], req.variables.get("_graphql_parent"))
        if "_graphql_arguments" in req.variables
        else None,
        RequestId=str(req.variables.get("request_id") or ""),
        LastError=_ExpressionLastError(
            Source=str(error_values.get("Source") or ""),
            Reason=_error_text(error_values, "Reason"),
            Message=str(error_values.get("Message") or ""),
            Scope=_error_text(error_values, "Scope"),
            Section=str(error_values.get("Section") or ""),
            Path=_error_text(error_values, "Path"),
            PolicyId=_error_text(error_values, "PolicyId"),
        ),
    )


def _error_text(values: Any, name: str) -> str | None:
    """A LastError property a live gateway can leave null: null stays null, absent is empty."""
    return None if name in values and values[name] is None else str(values.get(name) or "")


@dataclass(frozen=True)
class _Returned:
    value: Any


def _evaluate_expression(expression: str, context: ExpressionContext, locals_: dict[str, Any] | None = None) -> Any:
    stripped = expression.strip()
    parts = interpolation_parts(stripped)
    if parts is not None:
        return "".join(
            str(_evaluate_expression(text, context, locals_)) if is_expression else text
            for text, is_expression in parts
        )
    code = _compile_expression(stripped, frozenset(locals_ or {}))
    return eval(code, build_environment(context, locals_ if locals_ is not None else {}))


def _run_simple(statement: Simple, context: ExpressionContext, locals_: dict[str, Any]) -> _Returned | None:
    if isinstance(statement, Return):
        return _Returned(_evaluate_expression(statement.value, context, locals_) if statement.value else None)
    if isinstance(statement, Declare):
        locals_[statement.name] = _evaluate_expression(statement.value, context, locals_) if statement.value else None
        return None
    _run_effect(statement, context, locals_)
    return None


def _run_effect(statement: Effect, context: ExpressionContext, locals_: dict[str, Any]) -> None:
    """Compound assignment or increment of a local, assignment, or a call evaluated for its side effect."""
    update = statement.update
    if update is not None and update.name in locals_:
        locals_[update.name] = _evaluate_expression(update.expression, context, locals_)
        return
    assignment = statement.assignment
    if assignment is not None:
        _assign(assignment.target, _evaluate_expression(assignment.value, context, locals_), context, locals_)
        return
    if statement.is_call:
        _evaluate_expression(statement.text, context, locals_)
        return
    raise SyntaxError(f"Unsupported statement: {statement.text}")


def _assign(target: Target, value: Any, context: ExpressionContext, locals_: dict[str, Any]) -> None:
    """Assign to a local, an indexer (`a[k] = v` on a JObject or JArray) or `Property.Value`."""
    if isinstance(target, LocalTarget):
        if target.name not in locals_:
            raise SyntaxError(f"Unsupported statement: assignment to undeclared name {target.name}")
        locals_[target.name] = value
        return
    if isinstance(target, IndexTarget):
        owner = _evaluate_expression(target.owner, context, locals_)
        if isinstance(owner, ExpressionMap) or not isinstance(owner, (dict, list)):
            raise ValueError(
                "Indexer assignment is only supported on JObject and JArray; use set-variable for context variables."
            )
        owner[_evaluate_expression(target.key, context, locals_)] = value
        return
    if isinstance(target, UnsupportedTarget):
        raise SyntaxError(f"Unsupported statement: {target.text} = ...")
    owner = _evaluate_expression(target.owner, context, locals_)
    if target.member != "Value" or not isinstance(owner, _BoundProperty):
        raise ValueError("Only the Value of a JProperty can be assigned.")
    owner.Value = value


_MAX_LOOP_ITERATIONS = 100_000


def _check_condition(expression: str, context: ExpressionContext, locals_: dict[str, Any]) -> bool:
    condition = _evaluate_expression(expression, context, locals_)
    if not isinstance(condition, bool):
        raise ValueError("C# condition must evaluate to Boolean.")
    return condition


def _run_foreach(statement: Foreach, context: ExpressionContext, locals_: dict[str, Any]) -> _Returned | None:
    if statement.variable.startswith("_"):
        raise ValueError("Loop variables cannot start with an underscore")
    items = _evaluate_expression(statement.iterable, context, locals_)
    if items is None:
        raise ValueError("Cannot iterate over null.")
    for index, item in enumerate(list(items)):
        if index >= _MAX_LOOP_ITERATIONS:
            raise ValueError("Loop exceeded the iteration limit.")
        locals_[statement.variable] = item
        result = _run_statements(statement.body.statements, context, locals_)
        if result is not None:
            return result
    return None


def _run_for(statement: For, context: ExpressionContext, locals_: dict[str, Any]) -> _Returned | None:
    if statement.initializer is not None:
        _run_simple(statement.initializer, context, locals_)
    iterations = 0
    while _check_condition(statement.condition, context, locals_):
        iterations += 1
        if iterations > _MAX_LOOP_ITERATIONS:
            raise ValueError("Loop exceeded the iteration limit.")
        result = _run_statements(statement.body.statements, context, locals_)
        if result is not None:
            return result
        if statement.update is not None:
            _run_simple(statement.update, context, locals_)
    return None


def _run_statement(statement: Statement, context: ExpressionContext, locals_: dict[str, Any]) -> _Returned | None:
    if isinstance(statement, Block):
        return _run_statements(statement.statements, context, locals_)
    if isinstance(statement, Foreach):
        return _run_foreach(statement, context, locals_)
    if isinstance(statement, For):
        return _run_for(statement, context, locals_)
    if isinstance(statement, If):
        branch = (
            statement.when_true if _check_condition(statement.condition, context, locals_) else statement.when_false
        )
        return _run_statements(branch.statements, context, locals_) if branch else None
    return _run_simple(statement, context, locals_)


def _run_statements(
    statements: tuple[Statement, ...], context: ExpressionContext, locals_: dict[str, Any]
) -> _Returned | None:
    for statement in statements:
        result = _run_statement(statement, context, locals_)
        if result is not None:
            return result
    return None


def run_program(program: Program, context: ExpressionContext) -> Any:
    """Run a translated expression against one request's context and return its value."""
    if program.expression is not None:
        return _evaluate_expression(program.expression, context)
    result = _run_statements(program.statements, context, {})
    if result is None:
        raise ValueError("Multi-statement expression must return on all code paths.")
    return result.value


def evaluate_apim_expression(expression: str, context: ExpressionContext) -> Any:
    return run_program(translate(expression), context)


def evaluate_apim_condition(expression: str, context: ExpressionContext) -> bool:
    value = evaluate_apim_expression(expression, context)
    if not isinstance(value, bool):
        raise ValueError("C# condition must evaluate to Boolean.")
    return value


def is_apim_expression(value: str) -> bool:
    stripped = value.strip()
    return stripped.startswith("@(") or stripped.startswith("@{")
