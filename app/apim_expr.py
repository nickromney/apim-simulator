from __future__ import annotations

import ast
import base64
import datetime
import json
import math
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from types import CodeType
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

import jwt

if TYPE_CHECKING:
    from app.policy import PolicyRequest


class ExpressionMap(dict[str, Any]):
    def __init__(self, data: dict[str, Any] | None = None):
        super().__init__()
        for key, value in (data or {}).items():
            self[str(key)] = value

    def __getitem__(self, key: str) -> Any:
        if key in self.keys():
            return super().__getitem__(key)
        lowered = str(key).lower()
        for existing_key, value in self.items():
            if existing_key.lower() == lowered:
                return value
        raise KeyError(key)

    def get(self, key: object, default: Any = None) -> Any:
        # dict.get accepts any object as a key, so the override must too.
        try:
            return self[str(key)]
        except KeyError:
            return default

    def GetValueOrDefault(self, key: str, default: Any = "") -> Any:
        value = self.get(key, default)
        if isinstance(value, (list, tuple)):
            return ",".join(str(item) for item in value)
        return value

    def ContainsKey(self, key: str) -> bool:
        return self._find_key(key) is not None

    @property
    def Keys(self) -> list[str]:
        return list(self.keys())

    @property
    def Values(self) -> list[Any]:
        return list(self.values())

    def _find_key(self, key: str) -> str | None:
        lowered = str(key).lower()
        return next((existing for existing in self if existing.lower() == lowered), None)

    def __contains__(self, key: object) -> bool:
        return self._find_key(str(key)) is not None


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


class JwtValue:
    def __init__(self, claims: dict[str, Any], token: str):
        self.Raw = token
        self.Claims = ExpressionMap(
            {
                key: [str(item) for item in value] if isinstance(value, list) else [str(value)]
                for key, value in claims.items()
                if value is not None
            }
        )
        self.Subject = str(claims.get("sub", ""))
        self.Issuer = str(claims.get("iss", ""))
        audience = claims.get("aud")
        if isinstance(audience, list):
            self.Audiences = [str(item) for item in audience]
        elif audience is None:
            self.Audiences = []
        else:
            self.Audiences = [str(audience)]


def _as_jwt(value: str) -> JwtValue | None:
    """AsJwt is an inspection helper, not token authentication."""
    token = value.removeprefix("Bearer ").strip()
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False, "verify_aud": False})
    except jwt.InvalidTokenError:
        return None
    return JwtValue(claims, token)


def _nullable_jwt_subject(value: str) -> str | None:
    parsed = _as_jwt(value)
    return parsed.Subject if parsed is not None else None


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


class _DateTimeNamespace:
    @property
    def Now(self) -> datetime.datetime:
        return datetime.datetime.now().astimezone()

    @property
    def UtcNow(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC)


class _WebUtility:
    @staticmethod
    def UrlEncode(value: Any) -> str:
        return quote_plus(str(value), safe="")


class _RegexGroup:
    def __init__(self, value: str):
        self.Value = value


def _python_regex(pattern: str, options: int = 0) -> re.Pattern[str]:
    """Compile a .NET pattern: (?<name>...) groups become Python's (?P<name>...)."""
    return re.compile(re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", pattern), options)


class _RegexOptionsNamespace:
    IgnoreCase = re.IGNORECASE
    Multiline = re.MULTILINE
    Singleline = re.DOTALL
    CultureInvariant = 0
    Compiled = 0


class _UriNamespace:
    @staticmethod
    def EscapeDataString(value: str) -> str:
        # .NET escapes everything outside the RFC 3986 unreserved set.
        return quote(str(value), safe="-_.~")

    @staticmethod
    def UnescapeDataString(value: str) -> str:
        return unquote(str(value))


class _RegexNamespace:
    @staticmethod
    def IsMatch(value: str, pattern: str, options: int = 0) -> bool:
        if value is None:
            raise ValueError("Regex.IsMatch input cannot be null.")
        return _python_regex(pattern, options).search(value) is not None

    @staticmethod
    def Replace(value: str, pattern: str, replacement: str) -> str:
        compiled = _python_regex(pattern)

        def replace_match(match):
            def substitute(token):
                key = token.group(1)
                special = {
                    "$": "$",
                    "&": match.group(0),
                    "`": value[: match.start()],
                    "'": value[match.end() :],
                    "_": value,
                    "+": (match.group(compiled.groups) or "") if compiled.groups else match.group(0),
                }
                if key in special:
                    return special[key]
                group = key[1:-1] if key.startswith("{") else key
                group = int(group) if group.isdigit() else group
                try:
                    return match.group(group) or ""
                except (IndexError, KeyError):
                    return token.group(0)

            return re.sub(r"\$(\d+|\{\w+\}|[$&`'_+])", substitute, replacement)

        return compiled.sub(replace_match, value)

    @staticmethod
    def Match(value: str, pattern: str) -> Any:
        compiled = _python_regex(pattern)
        match = compiled.search(value)
        groups = {name: _RegexGroup((match.group(name) if match else "") or "") for name in compiled.groupindex}
        return type("RegexMatch", (), {"Groups": groups})()


@dataclass(frozen=True)
class _JsonProperty:
    name: str
    value: Any


class _BoundProperty(dict):
    """JObject.Property(name): a JProperty whose Value reads and writes the owning object.

    It is a one-entry dict, {name: value}, because policy variables are written
    into the trace as JSON and a JProperty serialises as `"name": value`.
    """

    def __init__(self, owner: dict[str, Any], name: str):
        super().__init__({name: owner[name]})
        self._owner = owner
        self.Name = name

    @property
    def Value(self) -> Any:
        return self._owner[self.Name]

    @Value.setter
    def Value(self, value: Any) -> None:
        self._owner[self.Name] = value
        self[self.Name] = value


class _JObjectMembers:
    def Property(self: _JsonObject | _JObjectView, name: str) -> _BoundProperty | None:
        return _BoundProperty(self, name) if name in self else None


class _JsonObject(_JObjectMembers, dict):
    def __init__(self, *properties: _JsonProperty):
        super().__init__((property.name, property.value) for property in properties)


def _json_array(*items: Any) -> list[Any]:
    """new JArray(...): one list or array argument contributes its items, as JArray(IEnumerable) does."""
    if len(items) == 1 and isinstance(items[0], (list, tuple)):
        return list(items[0])
    return list(items)


def _new_list(*source: Any) -> list[Any]:
    """new List<T>() is empty; new List<T>(items) copies the items."""
    return list(source[0]) if source else []


class _JObjectView(_JObjectMembers, dict):
    """Parsed JSON object whose indexer returns null for an absent property, as Newtonsoft's JObject does."""

    def __missing__(self, key: Any) -> None:
        return None


class _JTokenTypeNamespace:
    """JTokenType members, named as _jtoken_type reports them."""

    Object = "Object"
    Array = "Array"
    String = "String"
    Integer = "Integer"
    Float = "Float"
    Boolean = "Boolean"
    Null = "Null"


def _jtoken_type(value: Any) -> str:
    """JToken.Type for a parsed JSON value; an absent property reads as null here, as it does in Newtonsoft."""
    if value is None:
        return "Null"
    if isinstance(value, bool):
        return "Boolean"
    for python_type, name in ((str, "String"), (int, "Integer"), (float, "Float"), (list, "Array"), (dict, "Object")):
        if isinstance(value, python_type):
            return name
    raise ValueError(f"Type is not defined for {type(value).__name__}.")


def _collection_add(target: Any, *items: Any) -> None:
    """List<T>.Add and JArray.Add append; JObject.Add(name, value) sets a property."""
    if isinstance(target, list):
        target.extend(items)
    elif isinstance(target, dict) and len(items) == 2:
        target[items[0]] = items[1]
    else:
        raise ValueError("Add is only supported on lists, arrays and JObject.")


class _ConvertNamespace:
    @staticmethod
    def FromBase64String(value: str) -> bytes:
        return base64.b64decode("".join(value.split()), validate=True)

    @staticmethod
    def ToInt32(value: Any) -> int:
        return _csharp_to_int(value)

    @staticmethod
    def ToInt64(value: Any) -> int:
        return _csharp_to_int(value)

    @staticmethod
    def ToDouble(value: Any) -> float:
        return 0.0 if value is None else float(value)

    @staticmethod
    def ToBoolean(value: Any) -> bool:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered not in {"true", "false"}:
                raise ValueError("String was not recognized as a valid Boolean.")
            return lowered == "true"
        return bool(value)

    @staticmethod
    def ToString(value: Any) -> str:
        return "" if value is None else _csharp_tostring(value)


def _csharp_to_int(value: Any) -> int:
    """Convert.ToInt32 semantics: null is 0, doubles round to even, strings must be integral."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return round(value)
    if isinstance(value, str):
        return int(value.strip())
    return int(value)


class _MathNamespace:
    @staticmethod
    def Max(left: Any, right: Any) -> Any:
        return max(left, right)

    @staticmethod
    def Min(left: Any, right: Any) -> Any:
        return min(left, right)

    @staticmethod
    def Abs(value: Any) -> Any:
        return abs(value)

    @staticmethod
    def Ceiling(value: Any) -> int:
        return math.ceil(value)

    @staticmethod
    def Floor(value: Any) -> int:
        return math.floor(value)


class _StringComparisonNamespace:
    Ordinal = "Ordinal"
    OrdinalIgnoreCase = "OrdinalIgnoreCase"
    CurrentCulture = "CurrentCulture"
    CurrentCultureIgnoreCase = "CurrentCultureIgnoreCase"
    InvariantCulture = "InvariantCulture"
    InvariantCultureIgnoreCase = "InvariantCultureIgnoreCase"


class _EncodingUTF8:
    @staticmethod
    def GetString(value: bytes) -> str:
        return value.decode("utf-8", errors="replace")


class _EncodingNamespace:
    UTF8 = _EncodingUTF8()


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


ALLOWED_AST_NODES = (
    ast.Expression,
    ast.IfExp,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.Compare,
    ast.Call,
    ast.Name,
    ast.Load,
    ast.Attribute,
    ast.Subscript,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Eq,
    ast.NotEq,
    ast.Gt,
    ast.GtE,
    ast.Lt,
    ast.LtE,
    ast.In,
    ast.NotIn,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.USub,
    ast.UAdd,
    ast.Lambda,
    ast.arguments,
    ast.arg,
)

ALLOWED_FUNCTIONS = {
    "split_last",
    "str",
    "len",
    "_csharp_contains",
    "_csharp_equals",
    "_csharp_null_index",
    "_csharp_length",
    "_csharp_tostring",
    "_csharp_divide",
    "_csharp_add",
    "_dict_contains_key",
    "_as_jwt",
    "_nullable_jwt_subject",
    "_try_get_value",
    "_parse_int",
    "_csharp_coalesce",
    "_csharp_null_attr",
    "_csharp_null_call",
    "_jtoken_value",
    "DateTime",
    "Math",
    "StringComparison",
    "WebUtility",
    "Regex",
    "Convert",
    "Encoding",
    "request",
    "Guid",
    "JObject",
    "JProperty",
    "JArray",
    "Uri",
    "RegexOptions",
    "_csharp_substring",
    "_linq_any",
    "_linq_all",
    "_try_parse_int32",
    "_try_parse_int64",
    "_new_list",
    "_collection_add",
    "_jtoken_type",
    "JTokenType",
}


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


def split_last(value: Any, separator: str) -> str:
    text = str(value)
    parts = text.split(separator)
    return parts[-1]


def _strip_outer_expression(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("@"):
        return stripped
    stripped = stripped[1:].strip()
    if stripped.startswith("(") and stripped.endswith(")"):
        return stripped[1:-1].strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped[1:-1].strip()
    return stripped


def _advance_quoted(text: str, position: int, quote: str) -> tuple[int, str]:
    if text[position] == "\\":
        return position + 2, quote
    if text[position] == quote:
        return position + 1, ""
    return position + 1, quote


def _interpolation_end(text: str, start: int) -> int:
    depth = 1
    quote = ""
    i = start
    while i < len(text):
        char = text[i]
        if quote:
            i, quote = _advance_quoted(text, i, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("Unclosed interpolation expression")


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


def _rewrite_outside_strings(text: str, rewrite: Any) -> str:
    pieces: list[str] = []
    outside: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        char = text[i]
        if quote:
            pieces.append(char)
            if char == "\\" and i + 1 < len(text):
                pieces.append(text[i + 1])
                i += 2
                continue
            if char == quote:
                quote = ""
        elif char in {'"', "'"}:
            if outside:
                pieces.append(rewrite("".join(outside)))
                outside = []
            pieces.append(char)
            quote = char
        else:
            outside.append(char)
        i += 1
    if outside:
        pieces.append(rewrite("".join(outside)))
    return "".join(pieces)


def _replace_generic_call(match: re.Match[str]) -> str:
    method = match.group(1)
    type_name = match.group(2)
    if method == "As" and type_name == "JObject":
        return "AsJObject"
    if method == "As" and type_name == "string":
        return "AsString"
    return method


_NULL_CONDITIONAL_PREFIX = "NullConditional_"
_NULL_CONDITIONAL_INDEX = "NullConditionalIndex_"
_NON_NULL_CONTEXT_MEMBER = r"\bcontext\.(Request|Response|Deployment|Api|Operation|Variables|LastError)\?\."


def _translate_code_fragment(fragment: str) -> str:
    translated = re.sub(
        r"\((?:string|bool|int|long|double|decimal|float|IResponse|Jwt|JObject|JToken|JArray|JProperty|JValue"
        r"|List<[\w.]+>)\)",
        "",
        fragment,
    )
    translated = re.sub(r"\s*\n\s*", " ", translated)
    translated = re.sub(r"\bnew\s+List<[\w.]+>\(", "_new_list(", translated)
    translated = re.sub(r"\.Value<(int|long|double|decimal|float|string|bool)>\(\)", r'.ValueAs("\1")', translated)
    translated = translated.replace(
        "context.Subscription?.Id", "(context.Subscription.Id if context.Subscription else None)"
    )
    translated = translated.replace(".AsJwt()?.Subject", ".NullableJwtSubject()")
    # These context members are never null locally, so ?. on them is plain
    # access and the member renames below still apply.
    translated = re.sub(_NON_NULL_CONTEXT_MEMBER, r"context.\1.", translated)
    # Any other a?.b is null-safe: the AST transformer turns the marked member
    # into a helper call that yields null for a null receiver, and a?[k] into a
    # marked subscript that does the same.
    translated = re.sub(r"\?\.([A-Za-z]\w*)", rf".{_NULL_CONDITIONAL_PREFIX}\1", translated)
    translated = translated.replace("?[", f".{_NULL_CONDITIONAL_INDEX}[")
    # Static string.Equals(a, b[, comparison]) compares like the instance form.
    translated = re.sub(r"\b(?:System\.)?[Ss]tring\.Equals\(", "_csharp_equals(", translated)
    translated = re.sub(r"\bnew\s+(?=JObject\b|JProperty\b|JArray\b)", "", translated)
    translated = re.sub(r"(?<![\w.)])(-?\d+)\.ToString\(\)", r"str(\1)", translated)
    translated = re.sub(
        r"\b(GetValueOrDefault|As)<([A-Za-z][\w.]*)>",
        _replace_generic_call,
        translated,
    )
    translated = re.sub(
        r"\b(AsString|AsJObject)\(\s*preserveContent\s*:\s*(true|false)\b", r"\1(\2", translated, flags=re.IGNORECASE
    )
    translated = re.sub(r"\btrue\b", "True", translated, flags=re.IGNORECASE)
    translated = re.sub(r"\bfalse\b", "False", translated, flags=re.IGNORECASE)
    translated = re.sub(r"\bnull\b", "None", translated)
    translated = re.sub(r"\bout\s+([A-Za-z_]\w*)", r'"\1"', translated)
    translated = re.sub(r"\b(?:System\.)?(?:Int64|long)\.TryParse\(", "_try_parse_int64(", translated)
    translated = re.sub(r"\b(?:System\.)?(?:Int32|int)\.TryParse\(", "_try_parse_int32(", translated)
    translated = translated.replace("int.Parse(", "_parse_int(")
    translated = translated.replace("System.Net.WebUtility.", "WebUtility.")
    translated = translated.replace("System.Text.RegularExpressions.", "")
    translated = re.sub(r"\bSystem\.Uri\.", "Uri.", translated)
    # C# lambdas: (x) => body and x => body. A Python lambda body also extends
    # to the end of its argument, matching C#'s lowest-precedence =>.
    translated = re.sub(r"\(\s*([A-Za-z_]\w*)\s*\)\s*=>", r"lambda \1:", translated)
    translated = re.sub(r"\b([A-Za-z_]\w*)\s*=>", r"lambda \1:", translated)
    translated = translated.replace("&&", " and ").replace("||", " or ")
    translated = translated.replace("!=", " != ")
    translated = re.sub(r"(?<![=!<>])!(?!=)", " not ", translated)
    replacements = (
        ("context.Request.Body", "context.request.body"),
        ("context.Request.Headers.GetValueOrDefault", "context.request.headers_get"),
        ("context.Request.Headers", "context.request.headers"),
        ("request.Headers.GetValueOrDefault", "request.headers_get"),
        ("context.Request.Url.Query.GetValueOrDefault", "context.request.query_get"),
        ("context.Request.Url.Query", "context.request.query"),
        ("context.Request.MatchedParameters.GetValueOrDefault", "context.request.matched_parameters_get"),
        ("context.Request.MatchedParameters", "context.request.matched_parameters"),
        ("context.Request.OriginalUrl.Host", "context.request.original_host"),
        ("context.Request.OriginalUrl", "context.request.original_url"),
        ("context.Request.IpAddress", "context.request.ip_address"),
        ("context.Request.Url.Path", "context.request.path"),
        ("context.Request.Method", "context.request.method"),
        ("context.Response.Body", "context.response.body"),
        ("context.Response.Headers.GetValueOrDefault", "context.response.headers_get"),
        ("context.Response.StatusCode", "context.response.status_code"),
        ("context.Subscription.Id", "context.subscription.id"),
        ("context.Variables.GetValueOrDefault", "context.variables_get"),
        ("context.Variables", "context.variables"),
        (".Split(", ".split("),
        (".Last()", "[-1]"),
    )
    for source, target in replacements:
        translated = translated.replace(source, target)
    return translated.strip()


def _translate_expression(expr: str) -> str:
    translated = _rewrite_outside_strings(expr.replace('@"', 'r"'), _translate_code_fragment)
    return _translate_ternary(translated).strip()


def _update_levels(char: str, levels: dict[str, int]) -> bool:
    closing = {")": "(", "]": "[", "}": "{"}
    if char in levels:
        levels[char] += 1
        return True
    if char in closing:
        levels[closing[char]] -= 1
        return True
    return False


def _top_level_tokens(text: str, start: int = 0) -> Iterator[tuple[int, str]]:
    """Yield (position, token) for code outside quotes and brackets; ?? is one token."""
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = start
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        if char in {'"', "'"}:
            quote = char
        elif not _update_levels(char, levels) and not any(levels.values()):
            token = "??" if text.startswith("??", position) else char
            yield position, token
            position += len(token)
            continue
        position += 1


def _find_top_level_question(expression: str) -> int:
    return next((position for position, token in _top_level_tokens(expression) if token == "?"), -1)


def _find_ternary_colon(expression: str, question: int) -> int:
    nested = 0
    for position, token in _top_level_tokens(expression, question + 1):
        if token == "?":
            nested += 1
        elif token == ":":
            if nested == 0:
                return position
            nested -= 1
    return -1


def _find_ternary_parts(expression: str) -> tuple[str, str, str] | None:
    question = _find_top_level_question(expression)
    if question < 0:
        return None
    colon = _find_ternary_colon(expression, question)
    if colon < 0:
        raise SyntaxError("Conditional operator is missing ':'")
    return expression[:question], expression[question + 1 : colon], expression[colon + 1 :]


def _translate_ternary(expression: str) -> str:
    """Rewrite C# ?: and ?? operators, including those nested in calls and indexers.

    ?: has the lowest precedence and ?? binds tighter, so the top-level
    conditional splits first and its parts are searched for null coalescing.
    """
    lambda_head = re.match(r"\s*lambda\s+[A-Za-z_]\w*\s*:", expression)
    if lambda_head:
        # The lambda's own colon is not a conditional operator; translate its body.
        return f"{lambda_head.group(0)} {_translate_ternary(expression[lambda_head.end() :])}"
    expression = _translate_nested_groups(expression)
    parts = _find_ternary_parts(expression)
    if parts is not None:
        condition, consequent, alternative = parts
        return (
            f"({_translate_ternary(consequent)} if {_translate_ternary(condition)} "
            f"else {_translate_ternary(alternative)})"
        )
    coalesce = _find_top_level_coalesce(expression)
    if coalesce < 0:
        return expression
    left, right = expression[:coalesce], expression[coalesce + 2 :]
    return f"_csharp_coalesce({_translate_ternary(left)}, {_translate_ternary(right)})"


def _translate_nested_groups(expression: str) -> str:
    """Apply operator rewriting inside each top-level (...) or [...] group, argument by argument."""
    if "?" not in expression:
        return expression
    out: list[str] = []
    quote = ""
    position = 0
    while position < len(expression):
        char = expression[position]
        if quote:
            next_position, quote = _advance_quoted(expression, position, quote)
            out.append(expression[position:next_position])
            position = next_position
            continue
        if char in {'"', "'"}:
            quote = char
        elif char in {"(", "["}:
            end = _balanced_end(expression, position, char, ")" if char == "(" else "]")
            pieces = _split_top_level(expression[position + 1 : end])
            out.append(char + ", ".join(_translate_ternary(piece).strip() for piece in pieces) + expression[end])
            position = end + 1
            continue
        out.append(char)
        position += 1
    return "".join(out)


def _split_top_level(text: str, separator: str = ",") -> list[str]:
    pieces: list[str] = []
    start = 0
    for position, token in _top_level_tokens(text):
        if token == separator:
            pieces.append(text[start:position])
            start = position + 1
    pieces.append(text[start:])
    return pieces


def _find_top_level_coalesce(expression: str) -> int:
    return next((position for position, token in _top_level_tokens(expression) if token == "??"), -1)


def _csharp_coalesce(value: Any, fallback: Any) -> Any:
    return fallback if value is None else value


def _jtoken_value(value: Any, type_name: str) -> Any:
    if value is None:
        return None
    if type_name in {"int", "long"}:
        return _csharp_to_int(value)
    if type_name in {"double", "decimal", "float"}:
        return float(value)
    if type_name == "bool":
        return _ConvertNamespace.ToBoolean(value)
    return _csharp_tostring(value)


def _csharp_null_attr(value: Any, member: str) -> Any:
    """C# value?.Member: null for a null receiver."""
    if value is None:
        return None
    if member in {"Length", "Count"}:
        return _csharp_length(value)
    return getattr(value, member)


_NULL_CONDITIONAL_ALIASES = {
    "StartsWith": "startswith",
    "EndsWith": "endswith",
    "ToUpper": "upper",
    "ToLower": "lower",
    "Trim": "strip",
    "Split": "split",
}


def _csharp_null_call(value: Any, member: str, *args: Any) -> Any:
    """C# value?.Method(args): null for a null receiver, else the translated call.

    Unlike C#, the arguments are evaluated even when the receiver is null, and
    only this member is null-safe: a?.b.c still fails on .c when a is null.
    """
    if value is None:
        return None
    helper = {
        "Contains": _csharp_contains,
        "Equals": _csharp_equals,
        "ToString": _csharp_tostring,
        "ContainsKey": _dict_contains_key,
        "AsJwt": _as_jwt,
        "ValueAs": _jtoken_value,
    }.get(member)
    if helper is not None:
        return helper(value, *args)
    return getattr(value, _NULL_CONDITIONAL_ALIASES.get(member, member))(*args)


def _csharp_contains(value: Any, needle: Any) -> bool:
    return needle in value


def _csharp_null_index(value: Any, key: Any) -> Any:
    """C# value?[key]: null for a null receiver, else the indexer."""
    if value is None:
        return None
    return value[key]


def _csharp_equals(value: Any, other: Any, comparison: str | None = None) -> bool:
    if comparison and comparison.endswith("IgnoreCase") and isinstance(value, str) and isinstance(other, str):
        return value.casefold() == other.casefold()
    return value == other


def _csharp_length(value: Any) -> int:
    return len(value)


def _csharp_tostring(value: Any, format_string: str | None = None) -> str:
    if isinstance(value, datetime.datetime) and format_string is not None:
        return _format_csharp_datetime(value, format_string)
    if isinstance(value, (_JsonObject, _JObjectView)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


_CSHARP_DATETIME_TOKENS = re.compile(r"yyyy|yy|MM|dd|HH|mm|ss|fff|'[^']*'|.", re.DOTALL)


def _format_csharp_datetime(value: datetime.datetime, format_string: str) -> str:
    """Format a timestamp with the C# custom format specifiers fragments use for counter buckets."""
    if format_string == "o":
        return value.isoformat()
    parts = {
        "yyyy": f"{value.year:04d}",
        "yy": f"{value.year % 100:02d}",
        "MM": f"{value.month:02d}",
        "dd": f"{value.day:02d}",
        "HH": f"{value.hour:02d}",
        "mm": f"{value.minute:02d}",
        "ss": f"{value.second:02d}",
        "fff": f"{value.microsecond // 1000:03d}",
    }
    out: list[str] = []
    for token in _CSHARP_DATETIME_TOKENS.findall(format_string):
        if token in parts:
            out.append(parts[token])
        elif token.startswith("'") and token.endswith("'") and len(token) > 1:
            out.append(token[1:-1])
        else:
            out.append(token)
    return "".join(out)


def _csharp_add(left: Any, right: Any) -> Any:
    """C# + concatenates when either side is a string; null concatenates as empty."""
    if isinstance(left, str) or isinstance(right, str):
        return ("" if left is None else _csharp_tostring(left)) + ("" if right is None else _csharp_tostring(right))
    return left + right


def _csharp_divide(left: Any, right: Any) -> Any:
    if isinstance(left, int) and not isinstance(left, bool) and isinstance(right, int) and not isinstance(right, bool):
        return int(left / right)
    return left / right


def _dict_contains_key(value: Any, key: Any) -> bool:
    return key in value


def _csharp_substring(value: str, start: int, length: int | None = None) -> str:
    end = len(value) if length is None else start + length
    if start < 0 or start > len(value) or end < start or end > len(value):
        raise ValueError("Substring index and length must refer to a location within the string.")
    return value[start:end]


def _linq_any(values: Any, predicate: Any = None) -> bool:
    return any(True for _ in values) if predicate is None else any(predicate(item) for item in values)


def _linq_all(values: Any, predicate: Any) -> bool:
    return all(predicate(item) for item in values)


_INT32_RANGE = (-(2**31), 2**31 - 1)
_INT64_RANGE = (-(2**63), 2**63 - 1)


def _csharp_try_parse(value: Any, bounds: tuple[int, int]) -> tuple[bool, int]:
    """NumberStyles.Integer: optional surrounding whitespace and a leading sign, ASCII digits only."""
    text = "" if value is None else str(value)
    if not re.fullmatch(r"\s*[+-]?[0-9]+\s*", text):
        return False, 0
    number = int(text)
    if not bounds[0] <= number <= bounds[1]:
        return False, 0
    return True, number


class _CSharpAstTransformer(ast.NodeTransformer):
    _methods = {
        "Contains": "_csharp_contains",
        "Equals": "_csharp_equals",
        "ToString": "_csharp_tostring",
        "ContainsKey": "_dict_contains_key",
        "AsJwt": "_as_jwt",
        "NullableJwtSubject": "_nullable_jwt_subject",
        "TryGetValue": "_try_get_value",
        "ValueAs": "_jtoken_value",
        "Substring": "_csharp_substring",
        "Any": "_linq_any",
        "All": "_linq_all",
        "Add": "_collection_add",
    }
    _aliases = {
        "StartsWith": "startswith",
        "EndsWith": "endswith",
        "ToUpper": "upper",
        "ToLower": "lower",
        "Trim": "strip",
        "Replace": "replace",
    }

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        if node.attr.startswith(_NULL_CONDITIONAL_PREFIX):
            member = node.attr.removeprefix(_NULL_CONDITIONAL_PREFIX)
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_attr", ctx=ast.Load()),
                    args=[node.value, ast.Constant(member)],
                    keywords=[],
                ),
                node,
            )
        if node.attr == "Type":
            return ast.copy_location(
                ast.Call(func=ast.Name(id="_jtoken_type", ctx=ast.Load()), args=[node.value], keywords=[]), node
            )
        if node.attr not in {"Length", "Count"}:
            return node
        return ast.copy_location(
            ast.Call(func=ast.Name(id="_csharp_length", ctx=ast.Load()), args=[node.value], keywords=[]),
            node,
        )

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        receiver = node.value
        if isinstance(receiver, ast.Attribute) and receiver.attr == _NULL_CONDITIONAL_INDEX:
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_index", ctx=ast.Load()),
                    args=[receiver.value, node.slice],
                    keywords=[],
                ),
                node,
            )
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr.startswith(_NULL_CONDITIONAL_PREFIX):
            # a?.Method(args): null when a is null, else the translated call.
            member = func.attr.removeprefix(_NULL_CONDITIONAL_PREFIX)
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="_csharp_null_call", ctx=ast.Load()),
                    args=[self.visit(func.value), ast.Constant(member), *[self.visit(arg) for arg in node.args]],
                    keywords=[],
                ),
                node,
            )
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        if not isinstance(node.func, ast.Attribute):
            return node
        # Static members such as Convert.ToString(x) are real methods on the
        # namespace object, not instance calls on a value.
        if isinstance(node.func.value, ast.Name) and node.func.value.id in {"Convert", "Math", "DateTime", "Regex"}:
            return node
        helper = self._methods.get(node.func.attr)
        if helper is not None:
            args = [node.func.value, *node.args]
            return ast.copy_location(
                ast.Call(func=ast.Name(id=helper, ctx=ast.Load()), args=args, keywords=[]),
                node,
            )
        alias = self._aliases.get(node.func.attr)
        if alias is not None:
            node.func.attr = alias
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)  # NodeTransformer.generic_visit mutates and returns the same node
        helper = {ast.Div: "_csharp_divide", ast.Add: "_csharp_add"}.get(type(node.op))
        if helper is None:
            return node
        return ast.copy_location(
            ast.Call(func=ast.Name(id=helper, ctx=ast.Load()), args=[node.left, node.right], keywords=[]),
            node,
        )


def _lambda_parameter_names(tree: ast.AST) -> set[str]:
    """Translated C# lambdas take exactly one plain parameter; anything else is refused."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Lambda):
            continue
        arguments = node.args
        if (
            len(arguments.args) != 1
            or arguments.posonlyargs
            or arguments.kwonlyargs
            or arguments.vararg
            or arguments.kwarg
            or arguments.defaults
        ):
            raise ValueError("Unsupported lambda: use a single parameter, as in x => x.Length > 0")
        name = arguments.args[0].arg
        if name.startswith("_"):
            raise ValueError("Lambda parameters cannot start with an underscore")
        names.add(name)
    return names


def _validate_ast(expression: str, allowed_names: set[str] | None = None) -> ast.Expression:
    tree = _CSharpAstTransformer().visit(ast.parse(expression, mode="eval"))
    ast.fix_missing_locations(tree)
    allowed_names = (allowed_names or set()) | _lambda_parameter_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_AST_NODES):
            raise ValueError(f"Unsupported expression syntax: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ValueError("Private expression members are not accessible")
        if isinstance(node, ast.Name):
            # "True" and "False" parse as ast.Constant, never as ast.Name, so
            # they do not need naming here.
            names = ALLOWED_FUNCTIONS | (allowed_names or set())
            if node.id != "context" and node.id not in names:
                raise ValueError(f"Unsupported expression name: {node.id}")
    return tree


@dataclass(frozen=True)
class _CSharpSimple:
    text: str


@dataclass(frozen=True)
class _CSharpBlock:
    statements: tuple[Any, ...]


@dataclass(frozen=True)
class _CSharpIf:
    condition: str
    when_true: _CSharpBlock
    when_false: _CSharpBlock | None


@dataclass(frozen=True)
class _CSharpForeach:
    variable: str
    iterable: str
    body: _CSharpBlock


@dataclass(frozen=True)
class _CSharpFor:
    initializer: _CSharpSimple | None
    condition: str
    update: _CSharpSimple | None
    body: _CSharpBlock


@dataclass(frozen=True)
class _CSharpReturn:
    value: Any


def _skip_space(text: str, position: int) -> int:
    while position < len(text) and text[position].isspace():
        position += 1
    return position


def _balanced_end(text: str, start: int, opening: str, closing: str) -> int:
    depth = 1
    quote = ""
    position = start + 1
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return position
        position += 1
    raise SyntaxError(f"Unclosed '{opening}' in multi-statement expression")


def _keyword_at(text: str, position: int, keyword: str) -> bool:
    end = position + len(keyword)
    return text.startswith(keyword, position) and (end == len(text) or not (text[end].isalnum() or text[end] == "_"))


_FOREACH_HEADER = re.compile(r"^\s*(?:var|[A-Za-z_][\w<>\[\],.]*)\s+([A-Za-z_]\w*)\s+in\s+(.*)$", re.DOTALL)


def _as_block(statement: Any) -> _CSharpBlock:
    return statement if isinstance(statement, _CSharpBlock) else _CSharpBlock((statement,))


def _parse_loop(text: str, position: int) -> tuple[Any, int]:
    """foreach (var x in items) statement, or for (init; condition; update) statement."""
    is_foreach = _keyword_at(text, position, "foreach")
    header_start = _skip_space(text, position + (7 if is_foreach else 3))
    if header_start >= len(text) or text[header_start] != "(":
        raise SyntaxError("loop requires a header in parentheses")
    header_end = _balanced_end(text, header_start, "(", ")")
    header = text[header_start + 1 : header_end]
    body, position = _parse_statement(text, header_end + 1)
    if is_foreach:
        match = _FOREACH_HEADER.match(header)
        if match is None:
            raise SyntaxError(f"Unsupported foreach header: {header.strip()}")
        return _CSharpForeach(match.group(1), match.group(2).strip(), _as_block(body)), position
    parts = _split_top_level(header, ";")
    if len(parts) != 3:
        raise SyntaxError("for loop requires an initializer, a condition and an update")
    initializer, condition, update = (part.strip() for part in parts)
    return (
        _CSharpFor(
            _CSharpSimple(initializer) if initializer else None,
            condition or "true",
            _CSharpSimple(update) if update else None,
            _as_block(body),
        ),
        position,
    )


def _parse_statement(text: str, position: int) -> tuple[Any, int]:
    position = _skip_space(text, position)
    if _keyword_at(text, position, "foreach") or _keyword_at(text, position, "for"):
        return _parse_loop(text, position)
    if text.startswith("if", position) and (position + 2 == len(text) or not text[position + 2].isalnum()):
        condition_start = _skip_space(text, position + 2)
        if condition_start >= len(text) or text[condition_start] != "(":
            raise SyntaxError("if statement requires a condition")
        condition_end = _balanced_end(text, condition_start, "(", ")")
        branch, position = _parse_statement(text, condition_end + 1)
        position = _skip_space(text, position)
        otherwise: _CSharpBlock | None = None
        if text.startswith("else", position):
            alternate, position = _parse_statement(text, position + 4)
            otherwise = alternate if isinstance(alternate, _CSharpBlock) else _CSharpBlock((alternate,))
        selected = branch if isinstance(branch, _CSharpBlock) else _CSharpBlock((branch,))
        return _CSharpIf(text[condition_start + 1 : condition_end], selected, otherwise), position
    if position < len(text) and text[position] == "{":
        statements, position = _parse_sequence(text, position + 1, "}")
        return _CSharpBlock(tuple(statements)), position
    end = _simple_statement_end(text, position)
    return _CSharpSimple(text[position:end].strip()), end + (end < len(text) and text[end] == ";")


def _simple_statement_end(text: str, start: int) -> int:
    levels = {"(": 0, "[": 0, "{": 0}
    quote = ""
    position = start
    while position < len(text):
        char = text[position]
        if quote:
            position, quote = _advance_quoted(text, position, quote)
            continue
        elif char in {'"', "'"}:
            quote = char
        elif char == "}" and not any(levels.values()):
            break
        elif _update_levels(char, levels):
            pass
        elif char == ";" and not any(levels.values()):
            break
        position += 1
    return position


def _parse_sequence(text: str, position: int, stop: str | None) -> tuple[list[Any], int]:
    statements: list[Any] = []
    while True:
        position = _skip_space(text, position)
        if position >= len(text):
            if stop is not None:
                raise SyntaxError(f"Unclosed '{stop}' in multi-statement expression")
            return statements, position
        if stop is not None and text[position] == stop:
            return statements, position + 1
        statement, position = _parse_statement(text, position)
        statements.append(statement)


@lru_cache(maxsize=1024)
def _compile_expression(expression: str, allowed_names: frozenset[str]) -> CodeType:
    """Reuse pure compilation, retaining local-name validation across scopes.

    Request data and local values never enter the cache: each evaluation still
    builds its own environment and performs all runtime effects.
    """
    translated = _translate_expression(expression)
    tree = _validate_ast(translated, set(allowed_names))
    return compile(tree, "<apim-expression>", "eval")


def _evaluate_expression(expression: str, context: ExpressionContext, locals_: dict[str, Any] | None = None) -> Any:
    stripped = expression.strip()
    if stripped.startswith('$"') and stripped.endswith('"'):
        return _render_interpolated(stripped[2:-1], context, locals_)
    code = _compile_expression(stripped, frozenset(locals_ or {}))
    scope = locals_ if locals_ is not None else {}

    def set_out(target: str, value: Any) -> None:
        # The statement's locals and this evaluation's names both see an out
        # value, so `TryParse(s, out n) && n > 0` reads it in the same expression.
        if target.startswith("_"):
            raise ValueError("out variables cannot start with an underscore")
        scope[target] = value
        environment[target] = value

    def try_get_value(mapping: ExpressionMap, key: str, target: str) -> bool:
        exists = mapping.ContainsKey(key)
        set_out(target, mapping[key] if exists else None)
        return exists

    def try_parse(bounds: tuple[int, int]) -> Any:
        def parse(value: Any, target: str) -> bool:
            parsed, number = _csharp_try_parse(value, bounds)
            set_out(target, number)
            return parsed

        return parse

    environment = {
        "context": context,
        "split_last": split_last,
        "str": str,
        "len": len,
        "_csharp_contains": _csharp_contains,
        "_csharp_equals": _csharp_equals,
        "_csharp_null_index": _csharp_null_index,
        "_csharp_length": _csharp_length,
        "_csharp_tostring": _csharp_tostring,
        "_csharp_divide": _csharp_divide,
        "_csharp_add": _csharp_add,
        "_dict_contains_key": _dict_contains_key,
        "_as_jwt": _as_jwt,
        "_nullable_jwt_subject": _nullable_jwt_subject,
        "_try_get_value": try_get_value,
        "_parse_int": int,
        "_csharp_coalesce": _csharp_coalesce,
        "_csharp_null_attr": _csharp_null_attr,
        "_csharp_null_call": _csharp_null_call,
        "_jtoken_value": _jtoken_value,
        "DateTime": _DateTimeNamespace(),
        "Math": _MathNamespace(),
        "StringComparison": _StringComparisonNamespace(),
        "WebUtility": _WebUtility(),
        "Regex": _RegexNamespace(),
        "RegexOptions": _RegexOptionsNamespace(),
        "Uri": _UriNamespace(),
        "_csharp_substring": _csharp_substring,
        "_linq_any": _linq_any,
        "_linq_all": _linq_all,
        "_new_list": _new_list,
        "_collection_add": _collection_add,
        "_jtoken_type": _jtoken_type,
        "JTokenType": _JTokenTypeNamespace(),
        "_try_parse_int32": try_parse(_INT32_RANGE),
        "_try_parse_int64": try_parse(_INT64_RANGE),
        "Convert": _ConvertNamespace(),
        "Encoding": _EncodingNamespace(),
        "request": context.request,
        "Guid": type("Guid", (), {"NewGuid": staticmethod(uuid.uuid4)}),
        "JObject": _JsonObject,
        "JProperty": _JsonProperty,
        "JArray": _json_array,
        **(locals_ or {}),
    }
    # Names live in globals so translated lambda bodies, which are nested
    # scopes, resolve the same helpers and locals as the outer expression.
    environment["__builtins__"] = {}
    return eval(code, environment)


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
