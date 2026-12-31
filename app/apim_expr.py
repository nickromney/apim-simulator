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

import datetime
import json
import time

# Tests and the golden generator patch app.apim_expr.uuid.uuid4, so the name stays importable here.
import uuid as uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, overload
from urllib.parse import unquote, urlsplit

from app.apim_expr_context import (
    ExpressionOperation,
    ExpressionProduct,
    ExpressionSubscription,
    ExpressionUser,
    members,
)
from app.apim_expr_dotnet import DOTNET_WHITESPACE, NULL_REFERENCE, DateTime, DotNetError, TimeSpan, enumerate_items
from app.apim_expr_graphql import GraphQLValues
from app.apim_expr_runtime import (
    ALLOWED_FUNCTIONS,
    ExpressionMap,
    JwtValue,
    Long,
    MissingKey,
    _BoundProperty,
    _JObjectView,
    build_environment,
    split_last,
)
from app.apim_expr_runtime import _csharp_tostring as csharp_text
from app.apim_expr_runtime import (
    # Patched by tests and the golden generator as app.apim_expr._DateTimeNamespace.
    _DateTimeNamespace as _DateTimeNamespace,
)
from app.apim_expr_runtime import claim_text as claim_text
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
from app.apim_expr_translate import bound_helpers_used as _bound_helpers_used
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
    def __init__(self, content: bytes, consume: Any = None, *, gone_after_read: bool = False):
        self._content = content
        self._consume = consume
        self._consumed = False
        self._gone_after_read = gone_after_read

    def _read(self, preserve_content: bool) -> bytes:
        if self._consumed:
            if self._gone_after_read:
                # The request body, read without preserveContent, is gone: reading it again is a
                # NullReferenceException (a live gateway, 2026-12-11).
                raise DotNetError(NULL_REFERENCE)
            return b""
        if not preserve_content:
            if self._consume is not None:
                self._consume()
            self._consumed = True
        return self._content

    def AsJObject(self, preserve_content: bool = False) -> dict[str, Any]:
        try:
            payload = json.loads(self._read(preserve_content).decode(), object_hook=_JObjectView)
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Microsoft documents the runtime exception, but not its exact message.
            raise ValueError("The message body is not a valid JSON.") from None
        if not isinstance(payload, dict):
            # A JSON value that is not an object cannot be returned as JObject.
            raise ValueError("The body is not valid JSON.")
        return payload

    def AsString(self, preserve_content: bool = False) -> str:
        return self._read(preserve_content).decode(errors="replace")

    def AsBytes(self, preserve_content: bool = False) -> bytes:
        return self._read(preserve_content)


class CalloutResponse:
    def __init__(self, *, status_code: int, headers: dict[str, str], content: bytes, reason: str | None = None):
        self.StatusCode = status_code
        self.Headers = ExpressionMap(headers)
        self.Body = CalloutBody(content)
        self.ReasonPhrase = reason or ""


class Protocols(tuple[str, ...]):
    """An immutable array, whose text on a live gateway is its type (2026-12-17)."""

    __slots__ = ()

    def __str__(self) -> str:
        return "System.Collections.Immutable.ImmutableArray`1[System.String]"


@dataclass(frozen=True)
class _ExpressionApi:
    """IApi as a live gateway reported it (2026-12-11): Path has a leading slash, no version is null."""

    Id: str = ""
    Name: str = ""
    Path: str = ""
    Version: str | None = None
    Revision: str = "1"
    IsCurrentRevision: bool = True
    Protocols: tuple[str, ...] = Protocols(("https",))
    ServiceUrl: Any = None
    Workspace: Any = None

    @classmethod
    def of(cls, values: dict[str, Any], service_url: str) -> _ExpressionApi:
        path = str(values.get("Path") or "")
        url = None
        if service_url:
            url = _ExpressionUrl.parse(service_url, fallback_path="/", fallback_host="")
        return cls(
            Id=str(values.get("Id") or ""),
            Name=str(values.get("Name") or ""),
            Path="/" + path.strip("/") if path else "",
            Version=str(values["Version"]) if values.get("Version") else None,
            Revision=str(values.get("Revision") or "1"),
            Protocols=Protocols(values.get("Protocols") or ("https",)),
            ServiceUrl=url,
        )


@dataclass(frozen=True)
class _ExpressionGateway:
    Id: str = "managed"
    InstanceId: str = "managed"
    IsManaged: bool = True


@dataclass(frozen=True)
class _ExpressionDeployment:
    Region: str = "local"
    GatewayId: str = "managed"
    ServiceId: str = "apim-simulator"
    ServiceName: str = "apim-simulator.azure-api.net"
    Gateway: _ExpressionGateway = _ExpressionGateway()

    @property
    def Certificates(self) -> dict[str, Any]:
        return {}

    def __str__(self) -> str:
        """It does not override ToString, so .NET gives its type's full name.

        The name is the one a live gateway gave in "Expression return type
        'Deployment' is not allowed" (2026-12-17), in the namespace it showed for
        context.GraphQL's objects; the full name itself has not been recorded.
        """
        return "Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.Deployment"

    def GetHashCode(self) -> int:
        """An Int32, the same for the same object, as object.GetHashCode gives."""
        return hash(self) & 0x7FFFFFFF


@dataclass(frozen=True)
class _ExpressionWorkspace:
    Id: str = ""
    Name: str = ""


@dataclass(frozen=True)
class _ExpressionGraphQL:
    Arguments: GraphQLValues
    Parent: GraphQLValues


@lru_cache(maxsize=1024)
def _split_url(url: str) -> tuple[str, str, int | None, str, str]:
    """Scheme, host name, explicit port, path and raw query string of a URL.

    A context is built for every expression, so one request parses the same
    URL many times. The result is immutable; the cap bounds entry count, not bytes.
    """
    if not url:
        return "", "", None, "", ""
    parts = urlsplit(url)
    try:
        explicit_port = parts.port
    except ValueError:
        explicit_port = None
    return parts.scheme, parts.hostname or "", explicit_port, parts.path, parts.query


def _raw_query(query_string: str) -> dict[str, list[str]]:
    """Query values as sent, still percent-encoded, keys in first-seen order (a live gateway, 2026-12-11)."""
    values: dict[str, list[str]] = {}
    for pair in query_string.split("&"):
        if not pair:
            continue
        name, _, value = pair.partition("=")
        values.setdefault(name, []).append(value)
    return values


def _query_view(query_string: str, current: Any) -> dict[str, list[str]]:
    """The raw values, unless a policy has since changed the query; changed names show the policy's values."""
    raw = _raw_query(query_string)
    if current is None:
        return raw
    view: dict[str, list[str]] = {}
    for name, values in _as_value_lists(current).items():
        sent = next((key for key in raw if unquote(key.replace("+", " ")) == name), None)
        if sent is not None and [unquote(item.replace("+", " ")) for item in raw[sent]] == list(values):
            view[sent] = raw[sent]
        else:
            view[name] = [str(item) for item in values]
    return view


def _query_text(query: dict[str, list[str]]) -> str:
    return "&".join(f"{name}={value}" for name, values in query.items() for value in values)


@dataclass(frozen=True)
class _ExpressionUrl:
    """IUrl. context.Request.Url is the backend URL as it stands; OriginalUrl is what the caller sent."""

    Scheme: str
    Host: str
    Port: int
    Path: str
    QueryString: str
    Query: ExpressionMap

    @classmethod
    def parse(cls, url: str, *, fallback_path: str, fallback_host: str) -> _ExpressionUrl:
        url_scheme, hostname, explicit_port, path, query_string = _split_url(url)
        return cls.build(
            scheme=url_scheme or "https",
            host=fallback_host or hostname,
            port=explicit_port,
            path=path or fallback_path,
            query=_raw_query(query_string),
        )

    @classmethod
    def build(
        cls, *, scheme: str, host: str, port: int | None, path: str, query: dict[str, list[str]]
    ) -> _ExpressionUrl:
        text = _query_text(query)
        return cls(
            Scheme=scheme,
            Host=host,
            Port=port or (80 if scheme == "http" else 443),
            Path=path,
            QueryString=f"?{text}" if text else "",
            Query=ExpressionMap(query, dictionary="Query"),
        )

    def __str__(self) -> str:
        default_port = 80 if self.Scheme == "http" else 443
        port = "" if self.Port == default_port else f":{self.Port}"
        return f"{self.Scheme}://{self.Host}{port}{self.Path}{self.QueryString}"


class _OnFirstRead[T]:
    """A part of a message view, built from the request on first read and kept in the view's `_<name>` slot.

    Most expressions read one or two parts, and a view is built for every
    evaluation, so building them all up front was a third of the expressions benchmark.
    """

    def __init__(self, build: Callable[[Any, PolicyRequest], T]):
        self._build = build
        self._slot: str

    def __set_name__(self, owner: type, name: str) -> None:
        self._slot = f"_{name}"

    @overload
    def __get__(self, view: None, owner: type | None = None) -> _OnFirstRead[T]: ...

    @overload
    def __get__(self, view: _MessageView, owner: type | None = None) -> T: ...

    def __get__(self, view: _MessageView | None, owner: type | None = None) -> T | _OnFirstRead[T]:
        if view is None:
            return self
        try:
            return getattr(view, self._slot)
        except AttributeError:
            pass
        value = self._build(view, view._source())
        setattr(view, self._slot, value)
        return value


class _MessageView:
    """Shared by the request and response views: dataclass-style text and equality over the named fields.

    The request is held only behind `_source`, a function: the expression
    validator refuses `_` members, and the liquid renderer, which does walk
    them, stops at anything callable. `__slots__` leaves no `__dict__` to walk.
    """

    __slots__ = ("_source",)
    _source: Callable[[], PolicyRequest]
    _FIELDS: tuple[str, ...] = ()
    # The parts are dicts, so a view is unhashable, as the frozen dataclasses were.
    __hash__ = None

    def _values(self) -> tuple[Any, ...]:
        return tuple(getattr(self, name) for name in self._FIELDS)

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._values() == other._values()

    def __repr__(self) -> str:
        shown = ", ".join(f"{name}={getattr(self, name)!r}" for name in self._FIELDS)
        return f"{self.__class__.__name__}({shown})"


def _header_source(req: PolicyRequest) -> Any:
    request_headers = req.variables.get("_request_headers")
    if request_headers is None or (
        not isinstance(request_headers, dict) and not hasattr(request_headers, "as_dict_lists")
    ):
        return req.headers
    return request_headers


def _query_source(req: PolicyRequest) -> Any:
    request_query = req.variables.get("_request_query")
    if request_query is None or (not isinstance(request_query, dict) and not hasattr(request_query, "as_dict_lists")):
        return req.query
    return request_query


def _views_cannot_fail(values: Any) -> bool:
    """Whether a header or query view of these values is certain to build, so it can wait for first read.

    The gateway's own maps hold only strings. A policy can set the working
    variables to anything, and a value with no items fails the view; that view is
    built at once, so the failure comes from build_expression_context as before.
    """
    from app.policy_model import MultiValueMap

    if isinstance(values, MultiValueMap):
        return True
    if hasattr(values, "as_dict_lists"):
        return False
    if not isinstance(values, dict):
        return True
    return all(
        isinstance(value, str) or (isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value))
        for value in values.values()
    )


def _original_url_text(req: PolicyRequest) -> str:
    return str(req.variables.get("original_request_url") or "")


def _backend_base(req: PolicyRequest) -> str:
    return str(req.variables.get("selected_backend_url") or _service_url(req))


class _ExpressionRequest(_MessageView):
    """context.Request for one evaluation. Parts other than the cheap scalars are built on first read."""

    __slots__ = (
        "method",
        "path",
        "original_host",
        "ip_address",
        "_headers",
        "_query",
        "_matched_parameters",
        "_body",
        "_original_url",
        "_url",
    )
    _FIELDS = (
        "method",
        "path",
        "headers",
        "query",
        "matched_parameters",
        "original_host",
        "ip_address",
        "body",
        "original_url",
        "url",
    )

    def __init__(self, req: PolicyRequest):
        self._source = lambda: req
        self.method = req.method
        incoming_host = str(req.variables.get("forwarded_host") or req.variables.get("incoming_host") or "")
        host = incoming_host.partition(",")[0].strip()
        if ":" in host and not host.startswith("["):
            host = host.rsplit(":", 1)[0]
        self.original_host = host
        self.ip_address = str(req.variables.get("client_ip") or "")
        # What can fail is checked here, in the order the eager build met it, so a
        # failure still comes from build_expression_context, before evaluation.
        # urlsplit refuses a malformed bracketed host; _split_url is cached, so the
        # later read pays nothing for this.
        _split_url(_original_url_text(req))
        if not _views_cannot_fail(_query_source(req)):
            self.query  # noqa: B018 # builds now, to fail now
        self.path = _backend_path(req)
        if not _views_cannot_fail(_header_source(req)):
            self.headers  # noqa: B018 # builds now, to fail now
        _split_url(_backend_base(req))

    @_OnFirstRead
    def headers(self, req: PolicyRequest) -> ExpressionMap:
        return ExpressionMap(_header_view(req, _header_source(req)))

    @_OnFirstRead
    def query(self, req: PolicyRequest) -> ExpressionMap:
        return ExpressionMap(
            _query_view(_split_url(_original_url_text(req))[4], _query_source(req)), dictionary="Query"
        )

    @_OnFirstRead
    def matched_parameters(self, req: PolicyRequest) -> ExpressionMap:
        matched_parameters = req.variables.get("_matched_parameters")
        if not isinstance(matched_parameters, dict):
            matched_parameters = {}
        # A wildcard operation's unnamed remainder is not a matched parameter.
        return ExpressionMap({k: v for k, v in matched_parameters.items() if not str(k).startswith("*")})

    @_OnFirstRead
    def body(self, req: PolicyRequest) -> CalloutBody | None:
        # One body per view: a read without preserveContent must leave the next read of it empty.
        return CalloutBody(req.body, lambda: setattr(req, "body", b""), gone_after_read=True) if req.body else None

    @_OnFirstRead
    def original_url(self, req: PolicyRequest) -> _ExpressionUrl:
        original_path = str(req.variables.get("_request_path") or req.path)
        return _ExpressionUrl.parse(
            _original_url_text(req), fallback_path=original_path, fallback_host=self.original_host
        )

    @_OnFirstRead
    def url(self, req: PolicyRequest) -> _ExpressionUrl:
        return _backend_url(req, self.original_url, self.path, self.query)

    @property
    def Headers(self) -> ExpressionMap:
        return self.headers

    @property
    def Method(self) -> str:
        return self.method

    @property
    def Url(self) -> _ExpressionUrl | None:
        return self.url

    @property
    def OriginalUrl(self) -> _ExpressionUrl | None:
        return self.original_url

    @property
    def Body(self) -> CalloutBody | None:
        return self.body

    @property
    def IpAddress(self) -> str:
        return self.ip_address

    @property
    def Certificate(self) -> None:
        """Null for a caller that sent no client certificate. The simulator takes none."""
        return None

    @property
    def MatchedParameters(self) -> ExpressionMap:
        return self.matched_parameters

    def headers_get(self, key: str, default: Any = None) -> Any:
        return self.headers.GetValueOrDefault(key, default)

    def query_get(self, key: str, default: Any = None) -> Any:
        return self.query.GetValueOrDefault(key, default)

    def matched_parameters_get(self, key: str, default: Any = None) -> Any:
        return self.matched_parameters.get(key, default)

    def ToHttpMessage(self, limit: int = 1024) -> str:
        from app.http_message import request_http_message

        body = self.body.AsString(True).encode() if self.body is not None else b""
        # The request as the caller sent it.
        return request_http_message(self.method, self.original_url.Path, self.headers, body, limit, query=self.query)


def _reason_phrase(status: int) -> str:
    return HTTPStatus(status).phrase if status in HTTPStatus else ""


class _ExpressionResponse(_MessageView):
    """context.Response for one evaluation; headers and body are built on first read."""

    __slots__ = ("status_code", "_headers", "_body", "_status_reason")
    _FIELDS = ("status_code", "headers", "body")

    def __init__(self, req: PolicyRequest):
        self._source = lambda: req
        self.status_code = req.response_status_code or 0

    @_OnFirstRead
    def headers(self, req: PolicyRequest) -> ExpressionMap:
        return ExpressionMap(_as_value_lists(req.response_headers or req.variables.get("_response_headers") or {}))

    @_OnFirstRead
    def status_reason(self, req: PolicyRequest) -> str:
        """Empty until there is a response (a live gateway, 2026-12-17)."""
        standard = _reason_phrase(self.status_code) if req.response_headers else ""
        return str(req.variables.get("_response_reason_phrase") or standard)

    @property
    def StatusReason(self) -> str:
        return self.status_reason

    @_OnFirstRead
    def body(self, req: PolicyRequest) -> CalloutBody | None:
        return CalloutBody(req.response_body, lambda: setattr(req, "response_body", b"")) if req.response_body else None

    def headers_get(self, key: str, default: Any = None) -> Any:
        return self.headers.GetValueOrDefault(key, default)

    def ToHttpMessage(self, limit: int = 1024) -> str:
        from app.http_message import response_http_message

        body = self.body.AsString(True).encode() if self.body is not None else b""
        return response_http_message(self.status_code, self.headers, body, limit)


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


class _ExpressionVariables(ExpressionMap):
    """context.Variables: the variables policies set, and those facts of the gateway's own a policy may read.

    Only the first are listed. The gateway's are copies (`_readable`): an expression can add to a list it is given.
    """

    def __init__(
        self, data: dict[str, Any] | None, *, dictionary: str = "Variables", gateway: Mapping[str, Any] | None = None
    ):
        super().__init__(data, dictionary=dictionary)
        for name, value in _readable(gateway or {}).items():
            self.setdefault(name, value)
        self._own = frozenset(map(str, data or ()))

    def _listed(self) -> list[str]:
        return [key for key in self.keys() if key in self._own]

    @property
    def Keys(self) -> list[str]:
        return self._listed()

    @property
    def Values(self) -> list[Any]:
        return [dict.__getitem__(self, key) for key in self._listed()]

    @property
    def Count(self) -> int:
        return len(self._listed())

    def __len__(self) -> int:
        return len(self._listed())

    def __iter__(self):
        # Lists only the policy-visible names.
        return iter(self._listed())

    def items(self):
        # Lists only the policy-visible entries.
        return [(key, dict.__getitem__(self, key)) for key in self._listed()]


# What an expression may read of the gateway's own data by name, when no policy has set a variable of that name.
_GATEWAY_FACTS = (
    "route",
    "api_id",
    "api_name",
    "operation_id",
    "operation_name",
    "subscription_id",
    "products",
    "product_id",
    "user_id",
    "location",
    "gateway_id",
    "gateway_is_managed",
    "service_id",
    "service_name",
    "request_id",
    "backend_id",
    "client_ip",
    "correlation_id",
    "incoming_host",
    "forwarded_host",
    "forwarded_proto",
    "forwarded_for",
    "subscription_owner",
    "subscription_groups",
    "original_request_url",
    "selected_backend_url",
    "selected_backend_id",
    "upstream_url",
    "error",
)


def _readable(gateway: Mapping[str, Any]) -> dict[str, Any]:
    facts = {name: gateway[name] for name in _GATEWAY_FACTS if name in gateway}
    return {name: list(value) if isinstance(value, list | tuple) else value for name, value in facts.items()}


@dataclass(frozen=True)
class _RequestClock:
    """The request's start, kept in its variables: the first read of Timestamp or Elapsed starts it."""

    variables: dict[str, Any]

    def started(self) -> tuple[float, float]:
        started = self.variables.get("_expression_started")
        if not isinstance(started, tuple):
            started = (time.time(), time.perf_counter())
            self.variables["_expression_started"] = started
        return started


@dataclass(frozen=True)
class ExpressionContext:
    request: _ExpressionRequest
    response: _ExpressionResponse
    subscription: ExpressionSubscription | None
    variables: ExpressionMap
    last_error: _ExpressionLastError | None
    User: ExpressionUser | None = None
    Deployment: _ExpressionDeployment | None = _ExpressionDeployment()
    Api: _ExpressionApi | None = _ExpressionApi()
    Operation: ExpressionOperation | None = ExpressionOperation()
    Product: ExpressionProduct | None = None
    graphql: _ExpressionGraphQL | None = None
    RequestId: str = ""
    Workspace: _ExpressionWorkspace | None = None
    clock: _RequestClock | None = None
    Tracing: bool = False

    @property
    def LastError(self) -> _ExpressionLastError | None:
        """Null until something has failed (a live gateway, 2026-12-11)."""
        return self.last_error

    @property
    def Timestamp(self) -> DateTime:
        """When the gateway received the request, in UTC."""
        started = self.clock.started() if self.clock is not None else (time.time(), 0.0)
        return DateTime.of(datetime.datetime.fromtimestamp(started[0], datetime.UTC))

    @property
    def Elapsed(self) -> TimeSpan:
        started = self.clock.started() if self.clock is not None else (0.0, time.perf_counter())
        return TimeSpan(seconds=max(time.perf_counter() - started[1], 0.0))

    @property
    def Request(self) -> _ExpressionRequest:
        return self.request

    @property
    def Response(self) -> _ExpressionResponse:
        return self.response

    @property
    def GraphQL(self) -> _ExpressionGraphQL:
        """Reading it fails outside a resolver, even to compare it with null (a live gateway, 2026-12-17)."""
        if self.graphql is None:
            raise DotNetError("Specified method is not supported.")
        return self.graphql

    @property
    def Subscription(self) -> ExpressionSubscription | None:
        """APIM exposes no subscription object for a call made without a subscription key."""
        return self.subscription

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


def _backend_path(req: PolicyRequest) -> str:
    """Url.Path: the operation path and the rest, without the API's own path (a live gateway, 2026-12-11)."""
    path = req.path if req.path.startswith("/") else f"/{req.path}"
    if req.variables.get("_rewrite_uri_applied"):
        return path
    api = req.variables.get("_expression_api")
    prefix = "/" + str(api["Path"]).strip("/") if isinstance(api, dict) and api.get("Path") else ""
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        return path[len(prefix) :] or "/"
    return path


def _backend_url(
    req: PolicyRequest, original: _ExpressionUrl, path: str, query: dict[str, list[str]]
) -> _ExpressionUrl:
    """The backend URL as it stands. Without a known service URL the caller's scheme and host stand in."""
    base = str(req.variables.get("selected_backend_url") or _service_url(req))
    scheme, host, port, base_path, _ = _split_url(base)
    if not host:
        return _ExpressionUrl.build(
            scheme=original.Scheme, host=original.Host, port=original.Port, path=path, query=query
        )
    return _ExpressionUrl.build(
        scheme=scheme or "http", host=host, port=port, path=base_path.rstrip("/") + path, query=query
    )


def _service_url(req: PolicyRequest) -> str:
    """The API's service URL: from the API's expression values, else as the trace recorded it."""
    api = req.variables.get("_expression_api")
    named = api.get("ServiceUrl") if isinstance(api, dict) else None
    return str(named or req.variables.get("_api_service_url") or "")


# Kestrel lists the headers it knows in this order, then the rest as they arrived,
# which is the order a live gateway's context.Request.Headers had (2026-12-11).
_KNOWN_REQUEST_HEADERS = (
    "Accept",
    "Connection",
    "Host",
    "User-Agent",
    "Accept-Charset",
    "Accept-Encoding",
    "Accept-Language",
    "Access-Control-Request-Headers",
    "Access-Control-Request-Method",
    "Alt-Used",
    "Authorization",
    "baggage",
    "Cache-Control",
    "Content-Type",
    "Cookie",
    "Correlation-Context",
    "Date",
    "Expect",
    "From",
    "Grpc-Accept-Encoding",
    "Grpc-Encoding",
    "Grpc-Timeout",
    "If-Match",
    "If-Modified-Since",
    "If-None-Match",
    "If-Range",
    "If-Unmodified-Since",
    "Keep-Alive",
    "Max-Forwards",
    "Origin",
    "Pragma",
    "Proxy-Authorization",
    "Range",
    "Referer",
    "Request-Id",
    "TE",
    "traceparent",
    "tracestate",
    "Transfer-Encoding",
    "Translate",
    "Upgrade",
    "Upgrade-Insecure-Requests",
    "Via",
    "Warning",
    "Content-Length",
)
_KNOWN_ORDER = {name.lower(): (index, name) for index, name in enumerate(_KNOWN_REQUEST_HEADERS)}
# Headers whose values may hold commas that do not separate values.
_UNSPLIT_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "date",
        "expires",
        "if-modified-since",
        "if-unmodified-since",
        "if-range",
        "last-modified",
        "retry-after",
        "user-agent",
        "host",
        "referer",
    }
)


_CONNECTION_OPTIONS = frozenset({"close", "keep-alive", "upgrade"})


def _header_values(name: str, values: list[str], *, set_by_policy: bool) -> list[str]:
    """A header the caller sent as `a, b` is the values a and b.

    A live gateway split the caller's value at every comma, quoted or not, and
    trimmed each part of whitespace as .NET does; a value with no comma was left
    as sent, and a value a policy set was neither split nor trimmed (2026-12-18).
    Connection keeps only the options the gateway acts on: a live gateway showed
    `close` for `Connection: close, X-Hop` (2026-12-11).
    """
    lowered = name.lower()
    if lowered == "connection":
        parts = [part.strip() for value in values for part in str(value).split(",")]
        options = [part for part in parts if part.lower() in _CONNECTION_OPTIONS]
        return options or parts
    if set_by_policy or lowered in _UNSPLIT_HEADERS:
        return list(values)
    split: list[str] = []
    for value in values:
        text = str(value)
        if "," in text:
            split.extend([part.strip(DOTNET_WHITESPACE) for part in text.split(",")])
        else:
            split.append(text)
    return split


def _header_view(req: PolicyRequest, headers: Any) -> dict[str, list[str]]:
    """context.Request.Headers: known headers first in Kestrel's order and spelling, then the rest.

    A header the gateway does not know keeps the caller's first spelling of it, as
    a live gateway showed it (2026-12-11), when the server recorded spellings
    (app/http_protocol.py); otherwise it is shown in its usual capitalisation.
    The gateway's own X-Forwarded-For is not one the caller sent.
    """
    values = _as_value_lists(headers)
    spellings = req.variables.get("_caller_header_spellings")
    spellings = spellings if isinstance(spellings, dict) else {}
    set_by_policy = req.variables.get("_policy_set_headers")
    set_by_policy = set_by_policy if isinstance(set_by_policy, set) else set()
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
            known.append((entry[0], entry[1], _header_values(name, items, set_by_policy=lowered in set_by_policy)))
        else:
            spelled = spellings.get(lowered) or (
                name if name != lowered else "-".join(part.capitalize() for part in name.split("-"))
            )
            rest[spelled] = _header_values(name, items, set_by_policy=lowered in set_by_policy)
    return {name: items for _, name, items in sorted(known, key=lambda item: item[0])} | rest


def _as_value_lists(values: Any) -> dict[str, Any]:
    if hasattr(values, "as_dict_lists"):
        return values.as_dict_lists()
    if not isinstance(values, dict):
        return {}
    return {str(key): [value] if isinstance(value, str) else value for key, value in values.items()}


def _last_error(error: Any) -> _ExpressionLastError | None:
    """context.LastError: null until a policy has failed."""
    if not isinstance(error, dict):
        return None
    return _ExpressionLastError(
        Source=str(error.get("Source") or ""),
        Reason=_error_text(error, "Reason"),
        Message=str(error.get("Message") or ""),
        Scope=_error_text(error, "Scope"),
        Section=str(error.get("Section") or ""),
        Path=_error_text(error, "Path"),
        PolicyId=_error_text(error, "PolicyId"),
    )


def build_expression_context(req: PolicyRequest) -> ExpressionContext:
    subscription_id = str(req.variables.get("subscription_id") or "")
    # A live gateway gives a GraphQL resolver no API, operation, caller or deployment (2026-12-17).
    in_resolver = "_graphql_arguments" in req.variables
    return ExpressionContext(
        request=_ExpressionRequest(req),
        response=_ExpressionResponse(req),
        subscription=members(ExpressionSubscription, req.variables.get("_expression_subscription"))
        or (ExpressionSubscription(Id=subscription_id) if subscription_id else None),
        variables=_ExpressionVariables(req.policy_variables, gateway=req.variables),
        clock=_RequestClock(req.variables),
        User=members(ExpressionUser, req.variables.get("_expression_user")),
        Api=None if in_resolver else _ExpressionApi.of(req.variables.get("_expression_api") or {}, _service_url(req)),
        Operation=None
        if in_resolver
        else members(ExpressionOperation, req.variables.get("_expression_operation")) or ExpressionOperation(),
        Product=members(ExpressionProduct, req.variables.get("_expression_product")),
        Deployment=None
        if in_resolver
        else _deployment(
            str(req.variables.get("location") or "local"),
            str(req.variables.get("gateway_id") or "managed"),
            str(req.variables.get("service_id") or "apim-simulator"),
            str(req.variables.get("service_name") or "apim-simulator"),
            req.variables.get("gateway_is_managed") is not False,
        ),
        Workspace=_ExpressionWorkspace(**req.variables["_expression_workspace"])
        if req.variables.get("_expression_workspace")
        else None,
        graphql=_ExpressionGraphQL(
            GraphQLValues("GraphQLArguments", req.variables["_graphql_arguments"]),
            GraphQLValues("GraphQLParentFieldValue", req.variables["_graphql_parent"]),
        )
        if in_resolver
        else None,
        RequestId=str(req.variables.get("request_id") or ""),
        last_error=_last_error(req.variables.get("_last_error")),
        Tracing=req.variables.get("_tracing") is True,
    )


@lru_cache(maxsize=256)
def _deployment(
    region: str, gateway_id: str, service_id: str, service_name: str, managed: bool
) -> _ExpressionDeployment:
    """context.Deployment for these values. Every part is an immutable string or bool, so one object serves them all."""
    return _ExpressionDeployment(
        Region=region,
        GatewayId=gateway_id,
        ServiceId=service_id,
        ServiceName=service_name + ".azure-api.net",
        Gateway=_ExpressionGateway(Id=gateway_id, InstanceId=gateway_id, IsManaged=managed),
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
            csharp_text(_evaluate_expression(text, context, locals_)) if is_expression else text
            for text, is_expression in parts
        )
    names = frozenset(locals_ or {})
    code = _compile_expression(stripped, names)
    return eval(
        code, build_environment(context, locals_ if locals_ is not None else {}, _bound_helpers_used(stripped, names))
    )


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
        raise DotNetError(NULL_REFERENCE)
    for index, item in enumerate(list(enumerate_items(items))):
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


# The first frames of the stack trace a live gateway appends to a missing-key message.
_DICTIONARY_TRACES = {
    "": "\r\n   at System.Collections.Generic.Dictionary`2.get_Item(TKey key)",
    "Variables": "\r\n   at Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.ReadOnlyDictionaryWithKeyDiagnostics`2"
    ".get_Item(TKey key) in C:\\__w\\1\\s\\Proxy\\Gateway.Contracts\\Context\\ReadOnlyDictionaryWithKeyDiagnostics.cs:line 41",
}
_DICTIONARY_TRACES["Query"] = _DICTIONARY_TRACES["Variables"]


def _dotnet_failure(exc: Exception) -> DotNetError | None:
    """The .NET exception a Python failure stands for, when the message differs."""
    if isinstance(exc, MissingKey):
        dictionary = exc.dictionary
        named = f"{dictionary} " if dictionary else ""
        trace = _DICTIONARY_TRACES[dictionary]
        return DotNetError(f"The given key '{exc.args[0]}' was not present in the {named}dictionary.{trace}")
    if isinstance(exc, IndexError):
        return DotNetError("Index was outside the bounds of the array.")
    if isinstance(exc, AttributeError) and exc.name is not None and exc.obj is None:
        # A member read or called on null, such as a body a read without
        # preserveContent left behind for the next expression.
        return DotNetError(NULL_REFERENCE)
    return None


def evaluate_apim_expression(expression: str, context: ExpressionContext) -> Any:
    try:
        return run_program(translate(expression), context)
    except (MissingKey, IndexError, AttributeError) as exc:
        failure = _dotnet_failure(exc)
        if failure is None:
            raise
        raise failure from exc


def evaluate_apim_condition(expression: str, context: ExpressionContext) -> bool:
    value = evaluate_apim_expression(expression, context)
    if not isinstance(value, bool):
        raise ValueError("C# condition must evaluate to Boolean.")
    return value


def is_apim_expression(value: str) -> bool:
    stripped = value.strip()
    return stripped.startswith("@(") or stripped.startswith("@{")
