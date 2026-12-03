from __future__ import annotations

import json
import re

# Tests and the golden generator patch app.apim_expr.uuid.uuid4, so the name stays importable here.
import uuid as uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from app.apim_expr_runtime import (
    ALLOWED_FUNCTIONS,
    ExpressionMap,
    JwtValue,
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
    _advance_quoted,
    _CSharpBlock,
    _CSharpFor,
    _CSharpForeach,
    _CSharpSimple,
    _interpolation_end,
    _parse_sequence,
    _skip_space,
    _strip_outer_expression,
    _update_levels,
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
            raise ValueError("The body is not valid JSON.") from None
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
        parts = urlsplit(url) if url else None
        scheme = (parts.scheme if parts else "") or "https"
        query_string = parts.query if parts else ""
        try:
            explicit_port = parts.port if parts else None
        except ValueError:
            explicit_port = None
        return cls(
            Scheme=scheme,
            Host=fallback_host or ((parts.hostname or "") if parts else ""),
            Port=explicit_port or (80 if scheme == "http" else 443),
            Path=(parts.path if parts else "") or fallback_path,
            QueryString=f"?{query_string}" if query_string else "",
            Query=ExpressionMap(parse_qs(query_string, keep_blank_values=True)),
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
    Reason: str = ""
    Message: str = ""
    Scope: str = ""
    Section: str = ""
    Path: str = ""
    PolicyId: str = ""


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
        return self.variables.get(key, default)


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
        variables=ExpressionMap(req.variables),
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
            Reason=str(error_values.get("Reason") or ""),
            Message=str(error_values.get("Message") or ""),
            Scope=str(error_values.get("Scope") or ""),
            Section=str(error_values.get("Section") or ""),
            Path=str(error_values.get("Path") or ""),
            PolicyId=str(error_values.get("PolicyId") or ""),
        ),
    )


def _render_interpolated(text: str, context: ExpressionContext, locals_: dict[str, Any] | None = None) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("{{", i):
            out.append("{")
            i += 2
        elif text.startswith("}}", i):
            out.append("}")
            i += 2
        elif text[i] == "{":
            end = _interpolation_end(text, i + 1)
            out.append(str(_evaluate_expression(text[i + 1 : end], context, locals_)))
            i = end + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


@dataclass(frozen=True)
class _CSharpReturn:
    value: Any


def _evaluate_expression(expression: str, context: ExpressionContext, locals_: dict[str, Any] | None = None) -> Any:
    stripped = expression.strip()
    if stripped.startswith('$"') and stripped.endswith('"'):
        return _render_interpolated(stripped[2:-1], context, locals_)
    code = _compile_expression(stripped, frozenset(locals_ or {}))
    return eval(code, build_environment(context, locals_ if locals_ is not None else {}))


def _execute_simple(
    statement: _CSharpSimple, context: ExpressionContext, locals_: dict[str, Any]
) -> _CSharpReturn | None:
    text = statement.text
    if text.startswith("return"):
        value = text[6:].strip()
        return _CSharpReturn(_evaluate_expression(value, context, locals_) if value else None)
    declaration = re.match(
        r"^(?:var|[A-Za-z_]\w*(?:\s*<[^>]+>)?(?:\[\])?)\s+([A-Za-z_]\w*)\s*(?:=\s*(.*))?$",
        text,
        re.DOTALL,
    )
    if declaration:
        locals_[declaration.group(1)] = (
            _evaluate_expression(declaration.group(2), context, locals_) if declaration.group(2) else None
        )
        return None
    _execute_effect(text, context, locals_)
    return None


_STEP = re.compile(r"^([A-Za-z_]\w*)\s*(\+\+|--)$")
_COMPOUND = re.compile(r"^([A-Za-z_]\w*)\s*([-+*])=\s*(.*)$", re.DOTALL)
_MEMBER = re.compile(r"^(.+)\.([A-Za-z]\w*)$", re.DOTALL)


def _assignment_split(text: str) -> tuple[str, str] | None:
    """Split `target = value` at the first top-level single `=` (not ==, !=, <=, >= or =>)."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = 0
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif not _update_levels(char, levels) and char == "=" and not any(levels.values()):
            before = text[position - 1] if position else ""
            after = text[position + 1] if position + 1 < len(text) else ""
            if before not in "=!<>" and after not in "=>":
                return text[:position].strip(), text[position + 1 :].strip()
        position += 1
    return None


def _last_index_start(target: str) -> int:
    """Position of the final top-level `[` of an indexer chain such as a["x"][0], or -1."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    last = -1
    position = 0
    while position < len(target):
        char = target[position]
        if quote:
            position, quote = _advance_quoted(target, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "[" and not any(levels.values()):
            last = position
        _update_levels(char, levels)
        position += 1
    return last


def _assign(target: str, value: Any, context: ExpressionContext, locals_: dict[str, Any]) -> None:
    """Assign to a local, an indexer (`a[k] = v` on a JObject or JArray) or `Property.Value`."""
    if re.fullmatch(r"[A-Za-z_]\w*", target):
        if target not in locals_:
            raise SyntaxError(f"Unsupported statement: assignment to undeclared name {target}")
        locals_[target] = value
        return
    if target.endswith("]"):
        start = _last_index_start(target)
        owner = _evaluate_expression(target[:start], context, locals_)
        if isinstance(owner, ExpressionMap) or not isinstance(owner, (dict, list)):
            raise ValueError(
                "Indexer assignment is only supported on JObject and JArray; use set-variable for context variables."
            )
        owner[_evaluate_expression(target[start + 1 : -1], context, locals_)] = value
        return
    member = _MEMBER.match(target)
    if member is None:
        raise SyntaxError(f"Unsupported statement: {target} = ...")
    owner = _evaluate_expression(member.group(1), context, locals_)
    if member.group(2) != "Value" or not isinstance(owner, _BoundProperty):
        raise ValueError("Only the Value of a JProperty can be assigned.")
    owner.Value = value


def _execute_effect(text: str, context: ExpressionContext, locals_: dict[str, Any]) -> None:
    """Assignment, compound assignment, increment, or a call evaluated for its side effect."""
    step = _STEP.match(text)
    if step and step.group(1) in locals_:
        locals_[step.group(1)] = _evaluate_expression(f"{step.group(1)} {step.group(2)[0]} 1", context, locals_)
        return
    compound = _COMPOUND.match(text)
    if compound and compound.group(1) in locals_:
        name, operator, rhs = compound.groups()
        locals_[name] = _evaluate_expression(f"{name} {operator} ({rhs})", context, locals_)
        return
    split = _assignment_split(text)
    if split is not None:
        _assign(split[0], _evaluate_expression(split[1], context, locals_), context, locals_)
        return
    if text.endswith(")"):
        _evaluate_expression(text, context, locals_)
        return
    raise SyntaxError(f"Unsupported statement: {text}")


_MAX_LOOP_ITERATIONS = 100_000


def _check_condition(expression: str, context: ExpressionContext, locals_: dict[str, Any]) -> bool:
    condition = _evaluate_expression(expression, context, locals_)
    if not isinstance(condition, bool):
        raise ValueError("C# condition must evaluate to Boolean.")
    return condition


def _execute_foreach(statement: _CSharpForeach, context: ExpressionContext, locals_: dict[str, Any]) -> Any:
    if statement.variable.startswith("_"):
        raise ValueError("Loop variables cannot start with an underscore")
    items = _evaluate_expression(statement.iterable, context, locals_)
    if items is None:
        raise ValueError("Cannot iterate over null.")
    for index, item in enumerate(list(items)):
        if index >= _MAX_LOOP_ITERATIONS:
            raise ValueError("Loop exceeded the iteration limit.")
        locals_[statement.variable] = item
        result = _execute_statements(statement.body.statements, context, locals_)
        if result is not None:
            return result
    return None


def _execute_for(statement: _CSharpFor, context: ExpressionContext, locals_: dict[str, Any]) -> Any:
    if statement.initializer is not None:
        _execute_simple(statement.initializer, context, locals_)
    iterations = 0
    while _check_condition(statement.condition, context, locals_):
        iterations += 1
        if iterations > _MAX_LOOP_ITERATIONS:
            raise ValueError("Loop exceeded the iteration limit.")
        result = _execute_statements(statement.body.statements, context, locals_)
        if result is not None:
            return result
        if statement.update is not None:
            _execute_simple(statement.update, context, locals_)
    return None


def _execute_statements(
    statements: tuple[Any, ...], context: ExpressionContext, locals_: dict[str, Any]
) -> _CSharpReturn | None:
    for statement in statements:
        if isinstance(statement, _CSharpSimple):
            result = _execute_simple(statement, context, locals_)
        elif isinstance(statement, _CSharpBlock):
            result = _execute_statements(statement.statements, context, locals_)
        elif isinstance(statement, _CSharpForeach):
            result = _execute_foreach(statement, context, locals_)
        elif isinstance(statement, _CSharpFor):
            result = _execute_for(statement, context, locals_)
        else:
            condition = _evaluate_expression(statement.condition, context, locals_)
            if not isinstance(condition, bool):
                raise ValueError("C# condition must evaluate to Boolean.")
            branch = statement.when_true if condition else statement.when_false
            result = _execute_statements(branch.statements, context, locals_) if branch else None
        if result is not None:
            return result
    return None


def _guarantees_return(statement: Any) -> bool:
    if isinstance(statement, _CSharpSimple):
        return statement.text.startswith("return")
    if isinstance(statement, _CSharpBlock):
        return any(_guarantees_return(item) for item in statement.statements)
    if isinstance(statement, (_CSharpForeach, _CSharpFor)):
        return False
    return (
        statement.when_false is not None
        and _guarantees_return(statement.when_true)
        and _guarantees_return(statement.when_false)
    )


def _evaluate_multistatement(body: str, context: ExpressionContext) -> Any:
    if ";" not in body and not re.match(r"\s*(?:if|return|(?:var|[A-Za-z_]\w*)\s+[A-Za-z_]\w*)\b", body):
        return _evaluate_expression(body, context)
    statements, position = _parse_sequence(body, 0, None)
    if _skip_space(body, position) != len(body):
        raise SyntaxError("Unexpected text after multi-statement expression")
    if not any(_guarantees_return(statement) for statement in statements):
        raise ValueError("Multi-statement expression must return on all code paths.")
    result = _execute_statements(tuple(statements), context, {})
    if result is None:
        raise ValueError("Multi-statement expression must return on all code paths.")
    return result.value


def evaluate_apim_expression(expression: str, context: ExpressionContext) -> Any:
    original = expression.strip()
    stripped = _strip_outer_expression(expression)
    if original.startswith("@{") and original.endswith("}"):
        return _evaluate_multistatement(stripped, context)
    return _evaluate_expression(stripped, context)


def evaluate_apim_condition(expression: str, context: ExpressionContext) -> bool:
    value = evaluate_apim_expression(expression, context)
    if not isinstance(value, bool):
        raise ValueError("C# condition must evaluate to Boolean.")
    return value


def is_apim_expression(value: str) -> bool:
    stripped = value.strip()
    return stripped.startswith("@(") or stripped.startswith("@{")
