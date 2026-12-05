from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import math
import random
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, overload
from urllib.parse import parse_qsl, urlsplit
from xml.etree.ElementTree import Element

import httpx
import jwt
from defusedxml import ElementTree
from fastapi import HTTPException
from jsonschema import Draft4Validator, FormatChecker, SchemaError
from jwt.algorithms import ECAlgorithm, HMACAlgorithm, RSAAlgorithm
from jwt.exceptions import (
    ExpiredSignatureError,
    ImmatureSignatureError,
    InvalidSignatureError,
    InvalidTokenError,
    MissingRequiredClaimError,
)

from app import trace_entries
from app.apim_expr import (
    CalloutResponse,
    JwtValue,
    build_expression_context,
    evaluate_apim_condition,
    evaluate_apim_expression,
    is_apim_expression,
)
from app.config import GatewayConfig
from app.gateway_errors import gateway_error_body
from app.named_values import (
    mask_secret_data,
    resolve_named_values_in_text,
    validate_named_value_references,
)
from app.policy_catalogue import CATALOGUE, policy_element
from app.policy_errors import PolicyConnectionError, element_name
from app.policy_expr_types import element_type_error
from app.policy_rawxml import parse_policy_xml
from app.throttling_config import TokenBucket, token_bucket
from app.workspaces import backend_visible_to_api


@dataclass(frozen=True)
class ResponseSpec:
    status_code: int
    headers: dict[str, str] | MultiValueMap
    body: bytes = b""
    media_type: str | None = None
    # ASGI's http.response.start has no reason-phrase field; retain the APIM
    # value for direct policy consumers while the live server selects its
    # standard phrase.
    reason: str | None = None


class MultiValueMap(MutableMapping[str, str]):
    """Case-insensitive HTTP collection retaining every value.

    APIM exposes headers and query values as ``string[]``. Policy code still
    needs a convenient scalar view for existing gateway plumbing, so indexing
    and ``get`` return the APIM comma-joined representation while expressions
    use ``as_dict_lists`` and see the underlying arrays.
    """

    def __init__(self, values: MutableMapping[str, Any] | dict[str, Any] | None = None):
        self._values: dict[str, tuple[str, list[str]]] = {}
        # Lowered name -> the spelling it is stored under. __setitem__ and
        # __delitem__ are the only writers of either dict; keep it that way.
        self._stored: dict[str, str] = {}
        for key, value in (values or {}).items():
            self[key] = value

    def _stored_key(self, key: str) -> str | None:
        return self._stored.get(str(key).lower())

    def __getitem__(self, key: str) -> str:
        stored = self._stored_key(key)
        if stored is None:
            raise KeyError(key)
        return ",".join(self._values[stored][1])

    def __setitem__(self, key: str, value: Any) -> None:
        name = str(key)
        stored = self._stored_key(name) or name
        values = value if isinstance(value, (list, tuple)) else [value]
        self._values[stored] = (stored, [str(item) for item in values])
        self._stored[stored.lower()] = stored

    def __delitem__(self, key: str) -> None:
        stored = self._stored_key(key)
        if stored is None:
            raise KeyError(key)
        del self._values[stored]
        del self._stored[stored.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    @overload
    def get_list(self, key: str) -> list[str] | None: ...

    @overload
    def get_list(self, key: str, default: list[str]) -> list[str]: ...

    @overload
    def get_list(self, key: str, default: None) -> list[str] | None: ...

    def get_list(self, key: str, default: list[str] | None = None) -> list[str] | None:
        stored = self._stored_key(key)
        if stored is None:
            return default
        return list(self._values[stored][1])

    def set_list(self, key: str, values: list[str]) -> None:
        self[key] = values

    def as_dict_lists(self) -> dict[str, list[str]]:
        return {name: list(values) for name, (_, values) in self._values.items()}

    def as_pairs(self) -> list[tuple[str, str]]:
        return [(name, value) for name, (_, values) in self._values.items() for value in values]

    def as_header_pairs(self) -> list[tuple[str, str]]:
        separate = {
            "cookie",
            "date",
            "expires",
            "if-modified-since",
            "if-unmodified-since",
            "last-modified",
            "proxy-authenticate",
            "retry-after",
            "set-cookie",
            "user-agent",
            "warning",
            "www-authenticate",
        }
        pairs: list[tuple[str, str]] = []
        for name, (_, values) in self._values.items():
            if name.lower() in separate:
                pairs.extend((name, value) for value in values)
            else:
                pairs.append((name, ",".join(values)))
        return pairs

    def copy(self) -> MultiValueMap:
        return MultiValueMap(self.as_dict_lists())


@dataclass(init=False)
class PolicyRequest:
    method: str
    path: str
    query: MultiValueMap
    headers: MultiValueMap
    variables: dict[str, Any]
    body: bytes = b""
    response_status_code: int | None = None
    response_headers: MutableMapping[str, str] | None = None
    response_body: bytes = b""
    response_media_type: str | None = None
    # Which policy section is executing. Policies that act on "the message"
    # (set-body, validate-content) act on the response in outbound.
    section: str = "inbound"

    def __init__(
        self,
        method: str,
        path: str,
        query: MutableMapping[str, Any],
        headers: MutableMapping[str, Any],
        variables: dict[str, Any],
        body: bytes = b"",
        response_status_code: int | None = None,
        response_headers: MutableMapping[str, str] | None = None,
        response_body: bytes = b"",
        response_media_type: str | None = None,
        section: str = "inbound",
    ) -> None:
        self.method = method
        self.path = path
        # Callers may pass plain dicts; the request always holds multi-value maps.
        self.query = query if isinstance(query, MultiValueMap) else MultiValueMap(query)
        self.headers = headers if isinstance(headers, MultiValueMap) else MultiValueMap(headers)
        self.variables = variables
        self.body = body
        self.response_status_code = response_status_code
        self.response_headers = response_headers
        self.response_body = response_body
        self.response_media_type = response_media_type
        self.section = section

    @property
    def in_outbound(self) -> bool:
        return self.section in {"outbound", "on-error"}


@dataclass
class PolicyTraceCollector:
    steps: list[dict[str, Any]] = field(default_factory=list)
    variable_writes: list[dict[str, Any]] = field(default_factory=list)
    jwt_validations: list[dict[str, Any]] = field(default_factory=list)
    send_requests: list[dict[str, Any]] = field(default_factory=list)
    selected_backend: dict[str, Any] | None = None
    # What listTrace returns: entries in Azure's shape, in the order they happened.
    entries: list[dict[str, Any]] = field(default_factory=list)
    started: float = field(default_factory=time.perf_counter)


@dataclass
class PolicyRuntime:
    gateway_config: GatewayConfig | None = None
    policy_named_values_resolved: bool = False
    http_client: httpx.AsyncClient | None = None
    timeout_seconds: float = 30.0
    trace: PolicyTraceCollector | None = None
    openid_cache: dict[str, tuple[float, dict[str, Any], dict[str, Any]]] = field(default_factory=dict)
    response_cache: dict[str, Any] = field(default_factory=dict)
    value_cache: dict[str, Any] = field(default_factory=dict)
    backend_variable_initializers: list[tuple[str, Any]] = field(default_factory=list)
    deferred_actions: list[Any] = field(default_factory=list)
    llm_metric_emitter: Any = None
    background_tasks: set[asyncio.Task] = field(default_factory=set)
    custom_metric_emitter: Any = None
    tls_client_pool: Any = None
    clock: Callable[[], float] | None = None
    sleep: Callable[[float], Awaitable[None]] | None = None


def issue_local_managed_identity_token(
    resource: str, client_id: str | None = None, *, config: GatewayConfig | None = None
) -> str:
    """Issue a granted signed local token, or the explicit demo adapter token."""
    if config is not None and config.workload_identity.mode != "demo":
        from app.workload_identity import issue_workload_token

        try:
            return issue_workload_token(config.workload_identity, resource, client_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(500, "Managed identity token acquisition failed") from exc
    payload = json.dumps(
        {"resource": resource, "client_id": client_id or "system-assigned"},
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    return f"local-apim-mi.{encoded}"


@dataclass(frozen=True)
class ResponseCacheEntry:
    expires_at: float
    status_code: int
    headers: dict[str, str]
    body: bytes
    media_type: str | None = None


@dataclass(frozen=True)
class ValueCacheEntry:
    expires_at: float
    value: Any


@dataclass(frozen=True)
class ResponseCachePolicyContext:
    cache_key: str
    downstream_caching_type: str
    must_revalidate: bool
    allow_private_response_caching: bool


class DeferredPolicyAction:
    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:  # pragma: no cover
        raise NotImplementedError


class Condition:
    def __call__(self, req: PolicyRequest) -> bool:  # pragma: no cover
        raise NotImplementedError


@dataclass(frozen=True)
class Always(Condition):
    def __call__(self, req: PolicyRequest) -> bool:
        return True


@dataclass(frozen=True)
class BooleanConstant(Condition):
    value: bool

    def __call__(self, req: PolicyRequest) -> bool:
        return self.value


@dataclass(frozen=True)
class HeaderEquals(Condition):
    name: str
    value: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.headers.get(self.name, "") == self.value


@dataclass(frozen=True)
class HeaderStartsWith(Condition):
    name: str
    prefix: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.headers.get(self.name, "").startswith(self.prefix)


@dataclass(frozen=True)
class QueryEquals(Condition):
    name: str
    value: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.query.get(self.name, "") == self.value


@dataclass(frozen=True)
class MethodIs(Condition):
    method: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.method.upper() == self.method.upper()


@dataclass(frozen=True)
class PathStartsWith(Condition):
    prefix: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.path.startswith(self.prefix)


@dataclass(frozen=True)
class ExpressionCondition(Condition):
    expression: str

    def __call__(self, req: PolicyRequest) -> bool:
        return evaluate_apim_condition(self.expression, build_expression_context(req))


def parse_condition(expr: str | None) -> Condition:
    """Parse a `<when condition="...">` expression.

    A condition is required. An `@`-prefixed one is a policy expression
    evaluated at request time, and the choose policy also accepts the Boolean
    constants true and false. The old simulator-only comparison mini-language
    is rejected.
    """
    if expr is None or not expr.strip():
        raise HTTPException(status_code=500, detail="choose when requires condition")

    expr = expr.strip()
    if expr.lower() in {"true", "false"}:
        return BooleanConstant(value=expr.lower() == "true")
    if expr.startswith("@"):
        return ExpressionCondition(expression=expr)
    raise HTTPException(status_code=500, detail=f"Unsupported policy condition: {expr}")


class PolicyNode:
    def apply(
        self, req: PolicyRequest, runtime: PolicyRuntime | None = None
    ) -> ResponseSpec | None:  # pragma: no cover
        raise NotImplementedError

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        return self.apply(req, runtime)


def _annotate_policy_node(node: PolicyNode, *, policy_id: str | None, path: str) -> PolicyNode:
    """Attach parser metadata without changing the public node dataclasses."""
    object.__setattr__(node, "_policy_id", policy_id or "")
    object.__setattr__(node, "_policy_path", path)
    return node


@dataclass(frozen=True)
class NoOp(PolicyNode):
    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        return None


_SET_HEADER_ACTIONS = {"override", "skip", "append", "delete"}
_IMMUTABLE_HEADERS = {"connection", "content-length", "keep-alive", "transfer-encoding"}


def _render_exists_action(value: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
    action = render_policy_value(value or "override", req, runtime).lower()
    if action not in _SET_HEADER_ACTIONS:
        raise HTTPException(status_code=500, detail=f"unsupported exists-action: {action}")
    return action


def _protected_header_action(req: PolicyRequest, name: str, action: str) -> bool:
    # Learn specifies these mutation limitations, but not whether a forbidden
    # mutation is ignored or raises; preserve the existing header locally.
    lowered = name.lower()
    if lowered in _IMMUTABLE_HEADERS:
        return True
    if action == "delete" and lowered == "x-forwarded-for":
        return True
    return req.in_outbound and action == "delete" and lowered == "server"


def _sync_expression_header(req: PolicyRequest, name: str, values: list[str] | None) -> None:
    expression_headers = req.variables.get("_request_headers")
    if not isinstance(expression_headers, MultiValueMap) or expression_headers is req.headers:
        return
    if values is None:
        expression_headers.pop(name, None)
    else:
        expression_headers.set_list(name, values)


@dataclass(frozen=True)
class SetHeader(PolicyNode):
    name: str
    value: str
    exists_action: str = "override"
    values: tuple[str, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        key = render_policy_value(self.name, req, runtime).strip()
        action = _render_exists_action(self.exists_action, req, runtime)
        rendered_values = tuple(render_policy_value(value, req, runtime) for value in (self.values or (self.value,)))
        if action == "delete":
            if _protected_header_action(req, key, action):
                return None
            req.headers.pop(key, None)
            _sync_expression_header(req, key, None)
            _record_step(runtime, "set-header", {"name": key, "action": "delete"})
            return None

        if action == "skip" and req.headers.get_list(key) is not None:
            _record_step(runtime, "set-header", {"name": key, "action": "skip"})
            return None

        if _protected_header_action(req, key, action):
            return None
        if action == "append" and req.headers.get_list(key) is not None:
            values = req.headers.get_list(key, []) + list(rendered_values)
            req.headers.set_list(key, values)
        else:
            values = list(rendered_values)
            req.headers.set_list(key, values)
        _sync_expression_header(req, key, values)

        _record_step(runtime, "set-header", {"name": key, "action": action, "value": ",".join(rendered_values)})
        if action == "override" and len(rendered_values) == 1:
            _record_expression(runtime, req, "set-header", (self.values or (self.value,))[0], rendered_values[0])
            _record_entry(runtime, req, "set-header", trace_entries.header_assigned(key, rendered_values[0]))
        return None


@dataclass(frozen=True)
class AuthenticationBasic(PolicyNode):
    username: str
    password: str

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        username = render_policy_value(self.username, req, runtime)
        password = render_policy_value(self.password, req, runtime)
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        req.headers["authorization"] = f"Basic {credentials}"
        _record_step(runtime, "authentication-basic", {"header": "authorization"})
        return None


@dataclass(frozen=True)
class AuthenticationManagedIdentity(PolicyNode):
    resource: str
    client_id: str | None = None
    output_token_variable_name: str | None = None
    ignore_error: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resource = render_policy_value(self.resource, req, runtime)
        if not resource:
            if self.output_token_variable_name:
                req.variables[self.output_token_variable_name] = None
            if self.ignore_error:
                return None
            raise HTTPException(status_code=500, detail="authentication-managed-identity token acquisition failed")

        try:
            token = issue_local_managed_identity_token(
                resource, self.client_id, config=runtime.gateway_config if runtime else None
            )
        except HTTPException:
            if self.ignore_error:
                return None
            raise
        req.headers["authorization"] = f"Bearer {token}"
        if self.output_token_variable_name:
            req.variables[self.output_token_variable_name] = token
            _record_variable_write(runtime, self.output_token_variable_name, token, "authentication-managed-identity")
        _record_step(runtime, "authentication-managed-identity", {"resource": resource})
        return None


@dataclass(frozen=True)
class AuthenticationCertificate(PolicyNode):
    thumbprint: str | None = None
    certificate_id: str | None = None
    body: str | None = None
    password: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        config = runtime.gateway_config if runtime else None
        if config is not None and not config.allow_simulated_certificate_authentication:
            from app.certificate_security import select_certificate

            thumbprint = render_policy_value(self.thumbprint, req, runtime) if self.thumbprint else None
            certificate_id = render_policy_value(self.certificate_id, req, runtime) if self.certificate_id else None
            try:
                select_certificate(config, certificate_id=certificate_id, thumbprint=thumbprint)
            except (ValueError, OSError) as exc:
                raise HTTPException(500, "Authentication certificate is not configured") from exc
            if certificate_id:
                req.variables["_authentication_certificate_id"] = certificate_id
            else:
                req.variables["_authentication_certificate_thumbprint"] = thumbprint
            return None
        if self.thumbprint is not None:
            req.headers["x-apim-authentication-certificate-thumbprint"] = render_policy_value(
                self.thumbprint, req, runtime
            )
        elif self.certificate_id is not None:
            req.headers["x-apim-authentication-certificate-id"] = render_policy_value(self.certificate_id, req, runtime)
        else:
            req.headers["x-apim-authentication-certificate"] = "present"
        _record_step(runtime, "authentication-certificate", {"configured": True})
        return None


_REWRITE_URI_PARAMETER = re.compile(r"\{(\*?[^{}]+)\}")


def _rewrite_uri_target(template: str, req: PolicyRequest) -> tuple[str, list[tuple[str, str]]]:
    parsed = urlsplit(template)
    matched = {str(name): str(value) for name, value in req.variables.get("_matched_parameters", {}).items()}
    missing: set[str] = set()

    def replace_parameter(match: re.Match[str]) -> str:
        name = match.group(1).removeprefix("*")
        if name not in matched:
            missing.add(name)
            return match.group(0)
        return matched[name]

    path = _REWRITE_URI_PARAMETER.sub(replace_parameter, parsed.path or "/")
    query = [
        (_REWRITE_URI_PARAMETER.sub(replace_parameter, name), _REWRITE_URI_PARAMETER.sub(replace_parameter, value))
        for name, value in parse_qsl(parsed.query, keep_blank_values=True)
    ]
    if missing:
        # The policy reference says extra template path parameters cannot be
        # added, but does not define the gateway's exact configuration/runtime
        # error for an unmatched placeholder.
        names = ", ".join(sorted(missing))
        raise HTTPException(status_code=500, detail=f"rewrite-uri unmatched template parameter: {names}")
    return path, query


def _rewrite_uri_copies_unmatched(value: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
    rendered = render_policy_value(value, req, runtime).strip().lower()
    if rendered not in {"true", "false"}:
        raise HTTPException(status_code=500, detail="rewrite-uri copy-unmatched-params must be true or false")
    return rendered == "true"


@dataclass(frozen=True)
class RewriteUri(PolicyNode):
    template: str
    copy_unmatched_params: str = "true"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        rendered = render_policy_value(self.template, req, runtime)
        req.path, template_query = _rewrite_uri_target(rendered, req)
        original_query = req.query.as_dict_lists()
        req.query.clear()
        for name, value in template_query:
            req.query.set_list(name, req.query.get_list(name, []) + [value])
        if _rewrite_uri_copies_unmatched(self.copy_unmatched_params, req, runtime):
            matched_names = {str(name).casefold() for name in req.variables.get("_matched_query_parameters", set())}
            for name, values in original_query.items():
                if name.casefold() in matched_names:
                    continue
                req.query.set_list(name, req.query.get_list(name, []) + list(values))
        req.variables["_rewrite_uri_applied"] = True
        _record_step(runtime, "rewrite-uri", {"path": req.path})
        return None


@dataclass(frozen=True)
class SetVariable(PolicyNode):
    name: str
    value: str

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        rendered = evaluate_policy_value(self.value, req, runtime)
        req.variables[self.name] = rendered
        _record_variable_write(runtime, self.name, rendered, "set-variable")
        if isinstance(rendered, str):
            _record_expression(runtime, req, "set-variable", self.value, rendered)
            _record_entry(runtime, req, "set-variable", trace_entries.variable_set(self.name, rendered))
        return None


@dataclass(frozen=True)
class SetQueryParameter(PolicyNode):
    name: str
    value: str
    exists_action: str = "override"
    values: tuple[str, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        key = render_policy_value(self.name, req, runtime).strip()
        action = _render_exists_action(self.exists_action, req, runtime)
        rendered_values = tuple(render_policy_value(value, req, runtime) for value in (self.values or (self.value,)))
        if action == "delete":
            req.query.pop(key, None)
            _record_step(runtime, "set-query-parameter", {"name": key, "action": "delete"})
            return None

        if action == "skip" and req.query.get_list(key) is not None:
            _record_step(runtime, "set-query-parameter", {"name": key, "action": "skip"})
            return None

        if action == "append" and req.query.get_list(key) is not None:
            req.query.set_list(key, req.query.get_list(key, []) + list(rendered_values))
        else:
            req.query.set_list(key, list(rendered_values))

        _record_step(
            runtime, "set-query-parameter", {"name": key, "action": action, "value": ",".join(rendered_values)}
        )
        return None


@dataclass(frozen=True)
class SetBody(PolicyNode):
    value: str

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        # https://learn.microsoft.com/en-us/azure/api-management/set-body-policy
        # In the outbound section set-body sets the response body.
        body = render_policy_value(self.value, req, runtime).encode("utf-8")
        if req.section in {"outbound", "on-error"}:
            req.response_body = body
        else:
            req.body = body
        _record_step(runtime, "set-body", {"length": len(body)})
        _record_entry(runtime, req, "set-body", trace_entries.BODY_SET)
        return None


@dataclass(frozen=True)
class _ReturnResponseStatus:
    code: str
    reason: str | None


@dataclass(frozen=True)
class ReturnResponse(PolicyNode):
    response_variable_name: str | None = None
    actions: tuple[SetHeader | SetBody | _ReturnResponseStatus, ...] = ()

    @staticmethod
    def _record_returned(
        runtime: PolicyRuntime | None, req: PolicyRequest, built: PolicyRequest, reason: str | None
    ) -> None:
        """Trace the response as built, where Azure's wording for its status is known."""
        code_name = trace_entries.status_name(built.response_status_code or 200)
        if not code_name or not reason:
            return
        headers = list(built.headers.as_header_pairs())
        if built.response_body:
            headers.append(("Content-Length", str(len(built.response_body))))
        _record_entry(runtime, req, "return-response", trace_entries.response_returned(code_name, reason, headers))

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        source = req.variables.get(self.response_variable_name) if self.response_variable_name else None
        if self.response_variable_name and not isinstance(source, CalloutResponse):
            raise HTTPException(
                status_code=500,
                detail=f"return-response response variable is not a response: {self.response_variable_name}",
            )

        if isinstance(source, CalloutResponse):
            status_code = source.StatusCode
            out_headers = MultiValueMap(dict(source.Headers))
            response_body = source.Body.AsString().encode("utf-8")
            reason = source.ReasonPhrase or None
        else:
            status_code = 200
            out_headers = MultiValueMap()
            response_body = b""
            reason = None

        temp_req = PolicyRequest(
            method=req.method,
            path=req.path,
            query=dict(req.query),
            headers=out_headers,
            variables=req.variables,
            # Expressions in the response still read the original request body,
            # for example to copy a JSON-RPC id into the reply.
            body=req.body,
            response_status_code=status_code,
            response_headers=out_headers,
            response_body=response_body,
            response_media_type=req.response_media_type,
            section=req.section,
        )
        for action in self.actions:
            if isinstance(action, _ReturnResponseStatus):
                temp_req.response_status_code = int(render_policy_value(action.code, temp_req, runtime))
                reason = render_policy_value(action.reason, temp_req, runtime) if action.reason is not None else None
                if reason:
                    status_entry = trace_entries.status_set(temp_req.response_status_code, reason)
                    _record_entry(runtime, req, "set-status", status_entry)
            elif isinstance(action, SetHeader):
                action.apply(temp_req, runtime)
            else:
                temp_req.response_body = render_policy_value(action.value, temp_req, runtime).encode("utf-8")
                _record_entry(runtime, req, "set-body", trace_entries.BODY_SET)

        _record_step(runtime, "return-response", {"status_code": temp_req.response_status_code or 200})
        self._record_returned(runtime, req, temp_req, reason)
        return ResponseSpec(
            status_code=temp_req.response_status_code or 200,
            headers=out_headers,
            body=temp_req.response_body,
            media_type=temp_req.response_media_type or out_headers.get("content-type"),
            reason=reason,
        )


def _encode_mock_response_example(value: Any, *, content_type: str | None) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        if content_type and "json" in content_type.lower():
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return value.encode("utf-8")
            return json.dumps(parsed).encode("utf-8")
        return value.encode("utf-8")
    if content_type and "json" in content_type.lower():
        return json.dumps(value).encode("utf-8")
    return str(value).encode("utf-8")


def _mock_operation(req: PolicyRequest, runtime: PolicyRuntime | None) -> Any | None:
    """The catalogue operation this request maps to, if it can be resolved.

    Mocking is driven by the API catalogue, so a route with no api/operation
    pair, or one naming something absent, has no sample to return.
    """
    if runtime is None or runtime.gateway_config is None:
        return None
    api_id = str(req.variables.get("api_id") or "")
    operation_id = str(req.variables.get("operation_id") or "")
    if not api_id or not operation_id:
        return None
    api = runtime.gateway_config.apis.get(api_id)
    if api is None:
        return None
    return api.operations.get(operation_id)


def _declared_response(operation: Any, status_code: int | None) -> Any | None:
    responses = list(getattr(operation, "responses", []) or [])
    return next(
        (item for item in responses if item.status_code == status_code),
        next((item for item in responses if item.status_code == "default"), None),
    )


def _mock_representation(operation: Any, *, status_code: int, content_type: str | None) -> Any | None:
    """The response representation to mock.

    Select the exact status response first, then the OpenAPI default response.
    A requested content type must also match exactly,
    case-insensitively; otherwise the response has no content.
    """
    response = _declared_response(operation, status_code)
    if response is None:
        return None

    representations = list(response.representations)
    if not representations:
        return None
    if content_type:
        return next((r for r in representations if r.content_type.lower() == content_type.lower()), None)
    return representations[0]


def _schema_definition(schema: Any, schema_id: str) -> Any | None:
    definitions = getattr(schema, "definitions", {})
    if schema_id in definitions:
        return definitions[schema_id]
    components = getattr(schema, "components", {})
    component_schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
    return component_schemas.get(schema_id)


def _schema_composite_sample(schema: dict[str, Any], definitions: dict[str, Any], seen: set[str]) -> Any | None:
    for key in ("oneOf", "anyOf", "allOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            return _schema_sample(options[0], definitions, seen)
    enum = schema.get("enum")
    return enum[0] if isinstance(enum, list) and enum else None


def _schema_structured_sample(schema: dict[str, Any], definitions: dict[str, Any], seen: set[str]) -> Any | None:
    schema_type = schema.get("type")
    if schema_type == "object" or "properties" in schema:
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            return {}
        return {name: _schema_sample(value, definitions, seen) for name, value in properties.items()}
    if schema_type == "array":
        item = _schema_sample(schema.get("items", {}), definitions, seen)
        return [] if item is None else [item]
    return None


def _schema_scalar_sample(schema_type: Any) -> Any | None:
    return {
        "string": "",
        "integer": 0,
        "number": 0,
        "boolean": False,
    }.get(schema_type)


def _schema_sample(schema: Any, definitions: dict[str, Any], seen: set[str]) -> Any | None:
    """Generate a sample for the simple JSON Schema shapes modeled locally.

    APIM supports richer schema dialects and XML representations. The local
    adaptation handles simple JSON object/array/scalar schemas; unsupported
    constructs produce no body.
    """
    if not isinstance(schema, dict):
        return None
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if "$ref" in schema:
        reference = str(schema["$ref"]).rsplit("/", 1)[-1]
        if reference in seen:
            return None
        return _schema_sample(definitions.get(reference), definitions, seen | {reference})
    composite = _schema_composite_sample(schema, definitions, seen)
    if composite is not None:
        return composite
    structured = _schema_structured_sample(schema, definitions, seen)
    return structured if structured is not None else _schema_scalar_sample(schema.get("type"))


def _mock_schema_sample(api_id: str, operation: Any, representation: Any, runtime: PolicyRuntime) -> Any | None:
    schema_id = getattr(representation, "schema_id", None)
    if not schema_id or runtime.gateway_config is None:
        return None
    api = runtime.gateway_config.apis.get(api_id)
    if api is None or "json" not in representation.content_type.lower():
        return None
    schema = api.schemas.get(schema_id)
    if schema is None:
        return None
    root = _schema_definition(schema, schema_id)
    if root is None:
        try:
            root = json.loads(schema.value) if schema.value else None
        except (TypeError, json.JSONDecodeError):
            root = None
    definitions = getattr(schema, "definitions", {}) or getattr(schema, "components", {}).get("schemas", {})
    return _schema_sample(root, definitions if isinstance(definitions, dict) else {}, set())


def _mock_response_sample(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    status_code: int,
    content_type: str | None,
) -> tuple[bytes, str | None]:
    """The body a `mock-response` should return, from the API catalogue."""
    operation = _mock_operation(req, runtime)
    if operation is None:
        return b"", content_type

    representation = _mock_representation(operation, status_code=status_code, content_type=content_type)
    if representation is None:
        return b"", content_type

    resolved_content_type = content_type or representation.content_type
    for example in representation.examples:
        if example.value is not None:
            return (
                json.dumps(example.value).encode("utf-8")
                if example.value_format == "json"
                else _encode_mock_response_example(example.value, content_type=resolved_content_type),
                resolved_content_type,
            )
    if runtime is not None:
        api_id = str(req.variables.get("api_id") or "")
        schema_sample = _mock_schema_sample(api_id, operation, representation, runtime)
        if schema_sample is not None:
            return _encode_mock_response_example(
                schema_sample, content_type=resolved_content_type
            ), resolved_content_type
    return b"", resolved_content_type


@dataclass(frozen=True)
class MockResponse(PolicyNode):
    status_code: int = 200
    content_type: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        body, media_type = _mock_response_sample(
            req,
            runtime,
            status_code=self.status_code,
            content_type=self.content_type,
        )
        headers: dict[str, str] = {}
        if media_type:
            headers["content-type"] = media_type
        _record_step(
            runtime,
            "mock-response",
            {
                "status_code": self.status_code,
                "content_type": media_type,
                "has_body": bool(body),
            },
        )
        return ResponseSpec(
            status_code=self.status_code,
            headers=headers,
            body=body,
            media_type=media_type,
        )


@dataclass(frozen=True)
class Choose(PolicyNode):
    branches: list[tuple[Condition, list[PolicyNode]]]
    otherwise: list[PolicyNode]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Choose must be executed through apply_async")

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        for cond, steps in self.branches:
            if cond(req):
                _record_step(runtime, "choose", {"branch": "when"})
                return await _apply_steps_async(steps, req, runtime)
        _record_step(runtime, "choose", {"branch": "otherwise"})
        return await _apply_steps_async(self.otherwise, req, runtime)


_RETRY_MAX_COUNT = 50


@dataclass(frozen=True)
class Retry(PolicyNode):
    """Run child policies once, then again while the condition holds.

    https://learn.microsoft.com/en-us/azure/api-management/retry-policy
    The children run before the condition is first evaluated. count (1-50),
    interval, max-interval, delta and first-fast-retry may be expressions.
    Wait times: interval alone is fixed; interval and delta are linear,
    interval + (n - 1) * delta; adding max-interval makes them exponential,
    interval + 2^(n - 1) * random(0.8 delta, 1.2 delta), capped at max-interval.

    A retry that wraps forward-request cannot loop here, because the gateway
    forwards after the backend section. It registers itself for the request
    pipeline, which re-runs its children and forwards again; see
    `request_pipeline._retry_forward_request`.
    """

    condition: Condition
    count: str
    interval: str
    steps: list[PolicyNode]
    max_interval: str | None = None
    delta: str | None = None
    first_fast_retry: str | None = None
    wraps_forward: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Retry must be executed through apply_async")

    def retry_count(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
        raw = render_policy_value(self.count, req, runtime).strip()
        try:
            count = int(raw)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"retry count must be an integer: {raw}") from exc
        if not 1 <= count <= _RETRY_MAX_COUNT:
            raise HTTPException(status_code=500, detail="retry count must be between 1 and 50")
        return count

    def delay_seconds(self, retry_number: int, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
        """Seconds to wait before retry number `retry_number` (1-based)."""
        if retry_number == 1 and _policy_bool(self.first_fast_retry, req, runtime, default=False):
            return 0.0
        interval = _retry_seconds(self.interval, "interval", req, runtime)
        delta = _retry_seconds(self.delta, "delta", req, runtime) if self.delta else None
        max_interval = _retry_seconds(self.max_interval, "max-interval", req, runtime) if self.max_interval else None
        if delta is None:
            return interval
        if max_interval is None:
            return interval + (retry_number - 1) * delta
        jittered = random.uniform(delta * 0.8, delta * 1.2)  # noqa: S311 - retry jitter, not security
        return min(max_interval, interval + (2 ** (retry_number - 1)) * jittered)

    async def run_children(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> ResponseSpec | None:
        return await _apply_steps_async(self.steps, req, runtime)

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.wraps_forward:
            req.variables["_retry_forward"] = self
            _record_step(runtime, "retry", {"attempt": 0, "wraps_forward": True})
            return await self.run_children(req, runtime)
        out = await self.run_children(req, runtime)
        if out is not None:
            return out
        count = self.retry_count(req, runtime)
        for retry_number in range(1, count + 1):
            if not self.condition(req):
                _record_step(runtime, "retry", {"stopped": "condition", "retries": retry_number - 1})
                return None
            delay = self.delay_seconds(retry_number, req, runtime)
            _record_step(runtime, "retry", {"attempt": retry_number, "delay_seconds": delay})
            await retry_sleep(runtime, delay)
            out = await self.run_children(req, runtime)
            if out is not None:
                return out
        _record_step(runtime, "retry", {"stopped": "count", "retries": count})
        return None


def _retry_seconds(value: str | None, name: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
    raw = render_policy_value(value or "", req, runtime).strip()
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"retry {name} must be a number of seconds: {raw}") from exc
    if seconds < 0:
        raise HTTPException(status_code=500, detail=f"retry {name} must not be negative")
    return seconds


async def retry_sleep(runtime: PolicyRuntime | None, seconds: float) -> None:
    """Wait between retries; tests replace the sleeper on the runtime."""
    if seconds <= 0:
        return
    sleeper = runtime.sleep if runtime is not None and runtime.sleep is not None else asyncio.sleep
    await sleeper(seconds)


def _json_error_response(status_code: int, message: str) -> ResponseSpec:
    """APIM's JSON error envelope, as the other policies in this module return."""
    return ResponseSpec(
        status_code=status_code,
        headers={"content-type": "application/json"},
        body=_json_throttle_body(status_code, message),
    )


@dataclass(frozen=True)
class CheckHeader(PolicyNode):
    """Require a request header, optionally with one of a set of values.

    https://learn.microsoft.com/en-us/azure/api-management/check-header-policy
    name, failed-check-httpcode, failed-check-error-message and ignore-case are
    all required and may be policy expressions. The docs do not say how a header
    sent several times is compared; the value is compared as the gateway
    received it (repeated headers already joined by the HTTP layer).
    The docs also do not show the error body; the caller gets the configured
    message in the JSON envelope the other policies use.
    """

    name: str
    status_code: str
    message: str
    ignore_case: str
    values: tuple[str, ...]

    def _resolve_status(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
        raw = str(render_policy_value(self.status_code, req, runtime)).strip()
        try:
            return int(raw)
        except ValueError as exc:
            raise HTTPException(
                status_code=500, detail="check-header failed-check-httpcode must be an integer"
            ) from exc

    def _resolve_ignore_case(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
        raw = str(render_policy_value(self.ignore_case, req, runtime)).strip().lower()
        if raw not in {"true", "false"}:
            raise HTTPException(status_code=500, detail="check-header ignore-case must be true or false")
        return raw == "true"

    def _value_allowed(self, actual: str, ignore_case: bool) -> bool:
        if not self.values:
            return True
        if ignore_case:
            return actual.lower() in {value.lower() for value in self.values}
        return actual in self.values

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        name = render_policy_value(self.name, req, runtime).strip().lower()
        actual = req.headers.get(name)
        if actual is not None and self._value_allowed(actual, self._resolve_ignore_case(req, runtime)):
            return None
        req.variables["_policy_error_reason"] = "HeaderNotFound" if actual is None else "HeaderValueNotAllowed"
        written = render_policy_value(self.name, req, runtime).strip()
        problem = "was not found in the request" if actual is None else "does not contain required value"
        req.variables["_policy_error_detail"] = f"Header {written} {problem}. Access denied."
        return _json_error_response(self._resolve_status(req, runtime), render_policy_value(self.message, req, runtime))


IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class IpFilter(PolicyNode):
    """Allow or forbid calls by caller address.

    https://learn.microsoft.com/en-us/azure/api-management/ip-filter-policy
    Error messages are the predefined ones in
    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    The docs do not state the status code or body the caller sees; 403 with the
    JSON error envelope is used, carrying the predefined message.
    """

    action: str
    ranges: tuple[tuple[IpAddress, IpAddress], ...]

    def _matches(self, ip: IpAddress) -> bool:
        return any(low.version == ip.version and low <= ip <= high for low, high in self.ranges)

    def _resolve_action(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        action = render_policy_value(self.action, req, runtime).strip().lower()
        if action not in {"allow", "forbid"}:
            raise HTTPException(status_code=500, detail="ip-filter action must be allow or forbid")
        return action

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        action = self._resolve_action(req, runtime)
        ip_raw = req.variables.get("client_ip")
        try:
            ip = ipaddress.ip_address(ip_raw.strip()) if isinstance(ip_raw, str) else None
        except ValueError:
            ip = None
        if ip is None:
            req.variables["_policy_error_reason"] = "FailedToParseCallerIP"
            return _json_error_response(403, "Failed to establish IP address for the caller. Access denied.")
        matched = self._matches(ip)
        if action == "allow" and not matched:
            req.variables["_policy_error_reason"] = "CallerIpNotAllowed"
            req.variables["_policy_error_detail"] = "Caller IP address is not allowed. Access denied."
            return _json_error_response(403, _IP_FILTER_REFUSAL)
        if action == "forbid" and matched:
            req.variables["_policy_error_reason"] = "CallerIpBlocked"
            req.variables["_policy_error_detail"] = "Caller IP address is blocked. Access denied."
            return _json_error_response(403, _IP_FILTER_REFUSAL)
        return None


# What the caller is told; the reason stays in LastError. Observed on a live
# gateway for a forbidden address and for an allow-list miss, 2026-12-04.
_IP_FILTER_REFUSAL = "Forbidden"

_CORS_DEFAULT_PORTS = {"http": 80, "https": 443}


def _cors_origin_key(value: str) -> str:
    """Comparable form of an origin: lower case, default port made explicit.

    The docs say an omitted port means 80 for HTTP and 443 for HTTPS, and their
    own example lists origins with a trailing slash, while browsers send none.
    """
    text = value.strip().rstrip("/").lower()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return text
    if not parts.scheme or not parts.hostname:
        return text
    return f"{parts.scheme}://{parts.hostname}:{port or _CORS_DEFAULT_PORTS.get(parts.scheme, 0)}"


def _header_ci(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


@dataclass(frozen=True)
class Cors(PolicyNode):
    """The `cors` policy.

    https://learn.microsoft.com/en-us/azure/api-management/cors-policy

    The gateway answers a preflight through `apply_preflight` before the normal
    pipeline runs; `apply` handles the actual (simple or approved) request.

    Documentation gaps, chosen deliberately:
    - `terminate-unmatched-request`: the attributes table says the default is
      `false`, while "Common configuration issues" says the default is `true`.
      We follow the latter, which describes the observed empty 200 OK.
    - The docs say `allow-credentials` shapes the preflight response only; we
      also send it on actual responses, since a browser needs it there.
    - With `*` origins and `allow-credentials="true"` the docs are silent. We
      echo the request origin (a literal `*` is rejected by browsers when
      credentials are on). `*` methods/headers echo the requested ones likewise.
    - Whether a preflight's requested method/headers are checked against the
      lists is undocumented; we advertise the lists and leave enforcement to
      the browser. The required `allowed-headers` element is not enforced.
    """

    origins: tuple[str, ...] = ()
    methods: tuple[str, ...] = ("GET", "POST")
    headers: tuple[str, ...] = ()
    expose_headers: tuple[str, ...] = ()
    allow_credentials: str | None = None
    terminate_unmatched_request: str | None = None
    preflight_max_age: str | None = None

    def _origin_matches(self, origin: str) -> bool:
        key = _cors_origin_key(origin)
        return any(item.strip() == "*" or _cors_origin_key(item) == key for item in self.origins)

    def _terminates_unmatched(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
        return _policy_bool(self.terminate_unmatched_request, req, runtime, default=True)

    def _allow_origin_value(self, origin: str, credentials: bool) -> str:
        wildcard = any(item.strip() == "*" for item in self.origins)
        return "*" if wildcard and not credentials else origin

    def _common_headers(self, origin: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> dict[str, str]:
        credentials = _policy_bool(self.allow_credentials, req, runtime)
        out = {"access-control-allow-origin": self._allow_origin_value(origin, credentials)}
        if out["access-control-allow-origin"] != "*":
            out["vary"] = "Origin"
        if credentials:
            out["access-control-allow-credentials"] = "true"
        return out

    def preflight_headers(self, origin: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> dict[str, str]:
        out = self._common_headers(origin, req, runtime)
        requested_method = _header_ci(req.headers, "access-control-request-method") or "*"
        requested_headers = _header_ci(req.headers, "access-control-request-headers") or "*"
        methods = [str(render_policy_value(m, req, runtime)).upper() for m in self.methods]
        out["access-control-allow-methods"] = requested_method if "*" in methods else ", ".join(methods)
        if self.headers:
            out["access-control-allow-headers"] = requested_headers if "*" in self.headers else ", ".join(self.headers)
        out["access-control-max-age"] = str(_policy_int(self.preflight_max_age, req, runtime, default=0))
        return out

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        origin = _header_ci(req.headers, "origin")
        if origin is None:
            return None
        if self._origin_matches(origin):
            for name, value in self._common_headers(origin, req, runtime).items():
                _queue_response_header(req, name, value)
            if self.expose_headers:
                _queue_response_header(req, "access-control-expose-headers", ", ".join(self.expose_headers))
            _record_step(runtime, "cors", {"origin": origin, "matched": True})
            return None
        _record_step(runtime, "cors", {"origin": origin, "matched": False})
        if req.method.upper() in {"GET", "HEAD"} and self._terminates_unmatched(req, runtime):
            return ResponseSpec(status_code=200, headers={})
        return None


async def apply_preflight(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    """Answer a CORS preflight from the in-scope `cors` policies.

    Returns None when no `cors` policy is in scope (the caller then treats the
    request as an ordinary OPTIONS). Only cors is evaluated; the other policies
    run on the approved request.
    """
    origin = _header_ci(req.headers, "origin") or ""
    policies = [step for _, step in _effective_section_steps(docs, "inbound") if isinstance(step, Cors)]
    if not policies:
        return None
    for policy in policies:
        if policy._origin_matches(origin):
            return ResponseSpec(status_code=200, headers=policy.preflight_headers(origin, req, runtime))
        if policy._terminates_unmatched(req, runtime):
            break
    return ResponseSpec(status_code=200, headers={})


@dataclass(frozen=True)
class ThrottleRule:
    target_kind: str | None
    target_name: str | None
    target_id: str | None
    calls: int | None
    renewal_period: int
    bandwidth: int | None = None


@dataclass(frozen=True)
class RateLimit(PolicyNode):
    calls: int
    renewal_period: int
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_calls_header_name: str | None = None
    remaining_calls_variable_name: str | None = None
    total_calls_header_name: str | None = None
    rules: tuple[ThrottleRule, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("rate_limit_store")
        key = _subscription_throttle_key(req, "rate-limit")
        if not isinstance(store, dict) or key is None:
            return None

        now = _policy_now(runtime)
        rules = self._applicable_rules(req)
        buckets: list[tuple[ThrottleRule, list[float] | TokenBucket, str]] = []
        for rule in rules:
            rule_key = _throttle_rule_key(key, rule)
            # rate-limit rules always carry a call count; only quota rules may omit it.
            rule_calls = rule.calls or 0
            bucket = _configured_rate_limit_bucket(store, rule_key, runtime, now, rule_calls, rule.renewal_period)
            _prune_rate_limit_bucket(bucket, now, rule.renewal_period)
            if len(bucket) >= rule_calls:
                remaining = max(0, rule_calls - len(bucket))
                return _rate_limit_response(
                    req,
                    runtime,
                    calls=rule_calls,
                    retry_after=_rate_limit_retry_after(bucket, now, rule.renewal_period),
                    remaining=remaining,
                    retry_after_header_name=self.retry_after_header_name,
                    retry_after_variable_name=self.retry_after_variable_name,
                    remaining_calls_header_name=self.remaining_calls_header_name,
                    remaining_calls_variable_name=self.remaining_calls_variable_name,
                    total_calls_header_name=self.total_calls_header_name,
                )
            buckets.append((rule, bucket, rule_key))

        for _, bucket, _ in buckets:
            bucket.append(now)
        root_bucket = buckets[0][1]
        remaining = max(0, self.calls - len(root_bucket))
        _publish_rate_counts(
            req,
            runtime,
            remaining=remaining,
            calls=self.calls,
            remaining_calls_header_name=self.remaining_calls_header_name,
            remaining_calls_variable_name=self.remaining_calls_variable_name,
            total_calls_header_name=self.total_calls_header_name,
        )
        _record_step(runtime, "rate-limit", {"count": len(root_bucket), "remaining": remaining})
        return None

    def _applicable_rules(self, req: PolicyRequest) -> tuple[ThrottleRule, ...]:
        root = ThrottleRule(None, None, None, self.calls, self.renewal_period)
        return (root, *(rule for rule in self.rules if _throttle_rule_matches(rule, req)))


@dataclass(frozen=True)
class Quota(PolicyNode):
    calls: int | None
    renewal_period: int
    bandwidth: int | None = None
    rules: tuple[ThrottleRule, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("quota_store")
        key = _subscription_throttle_key(req, "quota")
        # A quota is a product's, and a product is called with a subscription; no live call without one was seen.
        if not isinstance(store, dict) or not req.variables.get("subscription_id"):
            return None

        now = _policy_now(runtime)
        rules = self._applicable_rules(req)
        entries: list[tuple[ThrottleRule, dict[str, Any], int | None, str]] = []
        for rule in rules:
            rule_key = _throttle_rule_key(key, rule)
            entry, reset_at = _quota_window_state(
                store,
                rule_key,
                now=now,
                renewal_period=self.renewal_period if rule.target_kind is None else rule.renewal_period,
                first_period_start=None,
            )
            if _quota_limit_exceeded(entry, rule):
                return _quota_response(
                    now=now,
                    reset_at=reset_at,
                    bandwidth_exceeded=_quota_bandwidth_exceeded(entry, rule),
                )
            entries.append((rule, entry, reset_at, rule_key))

        for rule, entry, _, rule_key in entries:
            if rule.calls is not None:
                entry["count"] = int(entry.get("count") or 0) + 1
            if rule.bandwidth is not None:
                _queue_quota_finalization(req, runtime, rule, rule_key)
        _record_step(runtime, "quota", {"count": entries[0][1].get("count", 0)})
        return None

    def _applicable_rules(self, req: PolicyRequest) -> tuple[ThrottleRule, ...]:
        root = ThrottleRule(None, None, None, self.calls, self.renewal_period, self.bandwidth)
        return (root, *(rule for rule in self.rules if _throttle_rule_matches(rule, req)))


def _request_headers(req: PolicyRequest) -> MultiValueMap:
    return req.headers


def _request_query(req: PolicyRequest) -> MultiValueMap:
    return req.query


def _response_header_target(req: PolicyRequest) -> MutableMapping[str, str]:
    if req.response_headers is not None:
        return req.response_headers
    return req.headers


def _pending_response_headers(req: PolicyRequest) -> dict[str, str]:
    pending = req.variables.get("_pending_response_headers")
    if isinstance(pending, dict):
        return pending
    pending = {}
    req.variables["_pending_response_headers"] = pending
    return pending


def _queue_response_header(req: PolicyRequest, name: str, value: Any) -> None:
    _pending_response_headers(req)[name.lower()] = _stringify_policy_value(value)


def apply_pending_response_headers(req: PolicyRequest, headers: MutableMapping[str, str]) -> None:
    pending = req.variables.get("_pending_response_headers")
    if not isinstance(pending, dict):
        return
    for name, value in pending.items():
        headers[name.lower()] = str(value)


def _policy_bool(
    value: Any,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: bool = False,
) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    resolved = evaluate_policy_value(value, req, runtime)
    if isinstance(resolved, bool):
        return resolved
    text = _stringify_policy_value(resolved).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no", ""}:
        return False
    return default


def _policy_int(
    value: Any,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: int = 0,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    resolved = evaluate_policy_value(value, req, runtime)
    if isinstance(resolved, bool):
        return int(resolved)
    if isinstance(resolved, (int, float)):
        return int(resolved)
    text = _stringify_policy_value(resolved).strip()
    if not text:
        return default
    return int(float(text))


def _validated_policy_int(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    name: str,
    minimum: int,
) -> int:
    try:
        number = _policy_int(value, req, runtime, default=0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"{name} must be an integer") from exc
    if number < minimum:
        raise HTTPException(status_code=500, detail=f"{name} must be >= {minimum}")
    return number


def _positive_policy_int(value: str | None, req: PolicyRequest, runtime: PolicyRuntime | None, *, name: str) -> int:
    return _validated_policy_int(value, req, runtime, name=name, minimum=1)


def _nonnegative_policy_int(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    name: str,
    default: int = 1,
) -> int:
    return _validated_policy_int(value or str(default), req, runtime, name=name, minimum=0)


def _rate_period(value: str | None, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
    period = _validated_policy_int(value, req, runtime, name="rate-limit-by-key renewal-period", minimum=1)
    if period > 300:
        raise HTTPException(status_code=500, detail="rate-limit-by-key renewal-period must be <= 300")
    return period


def _policy_float(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: float = 0.0,
) -> float:
    if value is None:
        return default
    resolved = evaluate_policy_value(value, req, runtime)
    if isinstance(resolved, bool):
        return float(resolved)
    if isinstance(resolved, (int, float)):
        return float(resolved)
    text = _stringify_policy_value(resolved).strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"Invalid numeric policy value: {text}") from exc


def _is_deferred_expression(value: str | None) -> bool:
    return value is not None and is_apim_expression(value)


def _policy_now(runtime: PolicyRuntime | None) -> float:
    """Read the runtime clock, falling back to wall time for normal requests."""
    return runtime.clock() if runtime is not None and runtime.clock is not None else time.time()


def _normalize_cache_caching_type(caching_type: str | None) -> tuple[str, bool]:
    normalized = (caching_type or "prefer-external").strip().lower() or "prefer-external"
    if normalized == "external":
        raise HTTPException(status_code=500, detail="Unsupported caching-type external")
    if normalized not in {"internal", "prefer-external"}:
        raise HTTPException(status_code=500, detail=f"Unsupported caching-type {normalized}")
    if normalized == "prefer-external":
        return "internal", True
    return "internal", False


def _normalize_downstream_caching_type(caching_type: str | None) -> str:
    mode = (caching_type or "none").strip().lower() or "none"
    if mode not in {"none", "private", "public"}:
        raise HTTPException(status_code=500, detail=f"Unsupported downstream-caching-type {mode}")
    return mode


def _validate_cache_enum(value: str | None, *, name: str, allowed: set[str], allow_expression: bool = False) -> None:
    # Learn documents the allowed values but not the gateway's validation
    # status/message; the simulator keeps its policy-configuration 500 shape.
    if value is None or not value.strip():
        return
    normalized = value.strip().lower()
    if allow_expression and is_apim_expression(value):
        return
    if normalized in allowed:
        return
    raise HTTPException(status_code=500, detail=f"Unsupported {name} {normalized}")


def _cleanup_value_cache(store: dict[str, Any], key: str, now: float) -> ValueCacheEntry | None:
    entry = store.get(key)
    if not isinstance(entry, ValueCacheEntry):
        return None
    if entry.expires_at <= now:
        store.pop(key, None)
        return None
    return entry


def _vary_values(values: list[str]) -> list[str]:
    out: list[str] = []
    for item in values:
        for part in item.split(";"):
            value = part.strip()
            if value:
                out.append(value)
    return out


def _build_response_cache_key(
    req: PolicyRequest,
    *,
    vary_by_headers: list[str],
    vary_by_query_parameters: list[str],
    vary_by_developer: bool,
    vary_by_developer_groups: bool,
) -> str:
    request_headers = _request_headers(req)
    request_query = _request_query(req)
    query_names = vary_by_query_parameters or sorted(request_query.keys())
    query_part = {name: request_query.get(name, "") for name in query_names}
    header_part = {name.lower(): request_headers.get(name.lower(), "") for name in vary_by_headers}
    developer = str(req.variables.get("subscription_owner") or "anonymous") if vary_by_developer else ""
    groups = req.variables.get("subscription_groups")
    group_part = sorted(str(item) for item in groups) if vary_by_developer_groups and isinstance(groups, list) else []
    return json.dumps(
        {
            "route": str(req.variables.get("route") or ""),
            "method": req.method.upper(),
            "path": req.path,
            "query": query_part,
            "headers": header_part,
            "developer": developer,
            "groups": group_part,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _apply_downstream_cache_headers(
    headers: dict[str, str],
    *,
    downstream_caching_type: str,
    must_revalidate: bool,
) -> None:
    # Learn defines the modes and must-revalidate directive, but not the
    # exact serialized Cache-Control value; retain the local header contract.
    mode = _normalize_downstream_caching_type(downstream_caching_type)
    if mode == "none":
        headers["cache-control"] = "no-store"
        return
    directives = [mode]
    if must_revalidate:
        directives.append("must-revalidate")
    headers["cache-control"] = ", ".join(directives)


def _rate_limit_bucket(store: dict[str, Any], key: str) -> list[float]:
    bucket = store.get(key)
    if not isinstance(bucket, list):
        bucket = []
        store[key] = bucket
    return bucket


def _configured_rate_limit_bucket(
    store: dict[str, Any], key: str, runtime: PolicyRuntime | None, now: float, calls: int, renewal_period: int
) -> list[float] | TokenBucket:
    if runtime and runtime.gateway_config and runtime.gateway_config.throttling.algorithm == "token-bucket":
        return token_bucket(store, key, now=now, calls=calls, renewal_period=renewal_period)
    return _rate_limit_bucket(store, key)


def _prune_rate_limit_bucket(bucket: list[float] | TokenBucket, now: float, renewal_period: int) -> None:
    if isinstance(bucket, TokenBucket):
        return
    threshold = now - renewal_period
    while bucket and bucket[0] <= threshold:
        bucket.pop(0)


def _rate_limit_retry_after(bucket: list[float] | TokenBucket, now: float, renewal_period: int) -> int:
    if isinstance(bucket, TokenBucket):
        return bucket.retry_after()
    if not bucket:
        return renewal_period
    earliest = bucket[0]
    return max(1, math.ceil((earliest + renewal_period) - now))


def _subscription_throttle_key(req: PolicyRequest, prefix: str) -> str:
    """The counter for a subscription-scoped throttle.

    Product, API and operation limits are applied independently
    (https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy),
    so the counter is keyed by the scope that authored the policy as well as by
    the subscription. Callers without a subscription share one counter: a live
    gateway refused the second such call to an operation limited to one (2026-12-05).
    """
    subscription_id = str(req.variables.get("subscription_id") or "")
    scope = str(req.variables.get("_policy_scope") or "")
    return f"{prefix}:{scope}:subscription:{subscription_id}"


def _throttle_rule_key(base_key: str, rule: ThrottleRule) -> str:
    if rule.target_kind is None:
        return base_key
    target = rule.target_id or rule.target_name or ""
    return f"{base_key}:{rule.target_kind}:{target}"


def _throttle_rule_matches(rule: ThrottleRule, req: PolicyRequest) -> bool:
    if rule.target_kind is None:
        return True
    if rule.target_id is not None:
        return str(req.variables.get(f"{rule.target_kind}_id") or "") == rule.target_id
    values = (
        req.variables.get(f"{rule.target_kind}_name"),
        req.variables.get(f"{rule.target_kind}_id"),
    )
    return rule.target_name in {str(value) for value in values if value is not None}


def _json_throttle_body(status_code: int, message: str) -> bytes:
    return gateway_error_body(status_code, message)


def _rate_limit_response(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    calls: int,
    retry_after: int,
    remaining: int,
    retry_after_header_name: str | None,
    retry_after_variable_name: str | None,
    remaining_calls_header_name: str | None,
    remaining_calls_variable_name: str | None,
    total_calls_header_name: str | None,
) -> ResponseSpec:
    if retry_after_variable_name:
        req.variables[retry_after_variable_name] = retry_after
        _record_variable_write(runtime, retry_after_variable_name, retry_after, "rate-limit")
    if remaining_calls_variable_name:
        req.variables[remaining_calls_variable_name] = remaining
        _record_variable_write(runtime, remaining_calls_variable_name, remaining, "rate-limit")
    headers = {
        "content-type": "application/json",
        (retry_after_header_name or "Retry-After").lower(): str(retry_after),
    }
    # A live gateway leaves the remaining-calls header off the 429 itself
    # (observed 2026-12-04); only allowed calls carry it.
    if remaining_calls_header_name:
        _pending_response_headers(req).pop(remaining_calls_header_name.lower(), None)
    if total_calls_header_name:
        headers[total_calls_header_name.lower()] = str(calls)
    req.variables["_policy_error_detail"] = "Rate limit is exceeded"  # LastError.Message has no retry time
    message = f"Rate limit is exceeded. Try again in {retry_after} seconds."
    return ResponseSpec(status_code=429, headers=headers, body=_json_throttle_body(429, message))


def _publish_rate_counts(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    remaining: int,
    calls: int,
    remaining_calls_header_name: str | None,
    remaining_calls_variable_name: str | None,
    total_calls_header_name: str | None,
) -> None:
    if remaining_calls_variable_name:
        req.variables[remaining_calls_variable_name] = remaining
        _record_variable_write(runtime, remaining_calls_variable_name, remaining, "rate-limit")
    if remaining_calls_header_name:
        _queue_response_header(req, remaining_calls_header_name, remaining)
    if total_calls_header_name:
        _queue_response_header(req, total_calls_header_name, calls)


def _quota_limit_exceeded(entry: dict[str, Any], rule: ThrottleRule) -> bool:
    if rule.calls is not None and int(entry.get("count") or 0) >= rule.calls:
        return True
    return _quota_bandwidth_exceeded(entry, rule)


def _quota_bandwidth_exceeded(entry: dict[str, Any], rule: ThrottleRule) -> bool:
    return rule.bandwidth is not None and int(entry.get("bandwidth") or 0) >= rule.bandwidth


def _timespan(total_seconds: int) -> str:
    """Seconds in .NET TimeSpan's default form: hh:mm:ss, prefixed by d. past a day.

    The Learn error table shows the replenish time as xx:xx:xx; APIM renders a
    .NET TimeSpan, which adds a day component once the interval passes 24 hours.
    """
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    clock = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{days}.{clock}" if days else clock


def _quota_response(*, now: float, reset_at: int | None, bandwidth_exceeded: bool) -> ResponseSpec:
    retry_after = max(0, math.ceil(reset_at - now)) if reset_at is not None else 0
    kind = "bandwidth" if bandwidth_exceeded else "call volume"
    message = f"Out of {kind} quota. Quota will be replenished in {_timespan(retry_after)}."
    return ResponseSpec(
        status_code=403,
        headers={"content-type": "application/json", "retry-after": str(retry_after)},
        body=_json_throttle_body(403, message),
    )


def _quota_bandwidth_kilobytes(req: PolicyRequest) -> int:
    # The Learn policy references define the unit but not the rounding rule;
    # the simulator counts the request and response bodies in whole KB, rounding
    # up so a non-empty partial kilobyte is not silently free.
    total_bytes = len(req.body) + len(req.response_body)
    return math.ceil(total_bytes / 1024) if total_bytes else 0


def _queue_quota_finalization(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    rule: ThrottleRule,
    key: str,
) -> None:
    if runtime is None:
        return
    runtime.deferred_actions.append(
        QuotaDeferred(
            key=key,
            renewal_period=rule.renewal_period,
            bandwidth=rule.bandwidth or 0,
        )
    )


def _quota_window_state(
    store: dict[str, Any],
    key: str,
    *,
    now: float,
    renewal_period: int,
    first_period_start: str | None,
) -> tuple[dict[str, Any], int | None]:
    if renewal_period == 0:
        entry = store.get(key)
        if not isinstance(entry, dict):
            entry = {"window_start": None, "count": 0, "bandwidth": 0}
            store[key] = entry
        return entry, None

    if renewal_period < 0:
        raise HTTPException(status_code=500, detail="quota renewal-period must be >= 0")

    previous = store.get(key)
    if first_period_start is None:
        # The local subscription model has no creation timestamp. APIM anchors
        # quota windows to that timestamp; first observation is the deterministic
        # fallback until the model can carry the real subscription start.
        anchor = float(previous.get("anchor", now)) if isinstance(previous, dict) else now
    elif first_period_start != "0001-01-01T00:00:00Z":
        anchor = datetime.strptime(first_period_start, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    else:
        anchor = 0.0

    if now < anchor:
        window_start = anchor
    else:
        window_index = int((now - anchor) // renewal_period)
        window_start = anchor + (window_index * renewal_period)

    entry = store.get(key)
    if not isinstance(previous, dict) or previous.get("window_start") != window_start:
        entry = {"window_start": window_start, "anchor": anchor, "count": 0, "bandwidth": 0}
        store[key] = entry
    else:
        entry = previous

    reset_at = int(window_start + renewal_period)
    return entry, reset_at


@dataclass(frozen=True)
class QuotaDeferred(DeferredPolicyAction):
    key: str
    renewal_period: int
    bandwidth: int

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return
        entry, _ = _quota_window_state(
            store,
            self.key,
            now=_policy_now(runtime),
            renewal_period=self.renewal_period,
            first_period_start=None,
        )
        entry["bandwidth"] = int(entry.get("bandwidth") or 0) + _quota_bandwidth_kilobytes(req)
        _record_step(
            runtime,
            "quota",
            {"deferred": True, "bandwidth": entry["bandwidth"], "key": self.key},
        )


@dataclass(frozen=True)
class RateLimitByKeyDeferred(DeferredPolicyAction):
    calls: str
    renewal_period: str
    counter_key: str
    increment_condition: str | None
    increment_count: str | None
    retry_after_header_name: str | None
    retry_after_variable_name: str | None
    remaining_calls_header_name: str | None
    remaining_calls_variable_name: str | None
    total_calls_header_name: str | None

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("rate_limit_store")
        if not isinstance(store, dict):
            return
        calls = _positive_policy_int(self.calls, req, runtime, name="rate-limit-by-key calls")
        renewal_period = _rate_period(self.renewal_period, req, runtime)
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        bucket = _configured_rate_limit_bucket(
            store, f"rate-limit-by-key:{counter_key}", runtime, now, calls, renewal_period
        )
        _prune_rate_limit_bucket(bucket, now, renewal_period)
        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(
            self.increment_count, req, runtime, name="rate-limit-by-key increment-count"
        )
        if should_increment and increment:
            bucket.extend([now] * increment)
        remaining = max(0, calls - len(bucket))
        if self.remaining_calls_variable_name:
            req.variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        if self.remaining_calls_header_name:
            _queue_response_header(req, self.remaining_calls_header_name, remaining)
        if self.total_calls_header_name:
            _queue_response_header(req, self.total_calls_header_name, calls)
        _record_step(
            runtime,
            "rate-limit-by-key",
            {
                "counter_key": counter_key,
                "deferred": True,
                "count": len(bucket),
                "remaining": remaining,
            },
        )


def _claim_quota_key_increment(
    req: PolicyRequest, counter_key: str, *, variable_name: str = "_quota_by_key_incremented"
) -> bool:
    """True the first time this request increments a quota-by-key counter.

    https://learn.microsoft.com/en-us/azure/api-management/quota-by-key-policy
    says a key shared by several policies is incremented only once per request.
    """
    claimed = req.__dict__.setdefault(variable_name, set())
    if counter_key in claimed:
        return False
    claimed.add(counter_key)
    return True


@dataclass(frozen=True)
class QuotaByKeyDeferred(DeferredPolicyAction):
    calls: int
    renewal_period: int
    counter_key: str
    increment_condition: str | None
    increment_count: str | None
    first_period_start: str | None
    bandwidth: int | None = None

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return
        renewal_period = self.renewal_period
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        entry, _ = _quota_window_state(
            store,
            f"quota-by-key:{counter_key}",
            now=now,
            renewal_period=renewal_period,
            first_period_start=self.first_period_start,
        )
        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(self.increment_count, req, runtime, name="quota-by-key increment-count")
        if self.calls > 0 and should_increment and increment and _claim_quota_key_increment(req, counter_key):
            entry["count"] = int(entry.get("count") or 0) + increment
        if (
            self.bandwidth is not None
            and should_increment
            and _claim_quota_key_increment(req, counter_key, variable_name="_quota_by_key_bandwidth_incremented")
        ):
            entry["bandwidth"] = int(entry.get("bandwidth") or 0) + _quota_bandwidth_kilobytes(req)
        _record_step(
            runtime,
            "quota-by-key",
            {
                "counter_key": counter_key,
                "deferred": True,
                "count": int(entry.get("count") or 0),
                "bandwidth": int(entry.get("bandwidth") or 0),
            },
        )


@dataclass(frozen=True)
class RateLimitByKey(PolicyNode):
    calls: str
    renewal_period: str
    counter_key: str
    increment_condition: str | None = None
    increment_count: str | None = None
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_calls_header_name: str | None = None
    remaining_calls_variable_name: str | None = None
    total_calls_header_name: str | None = None

    def _defer(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """Queue the increment for after the response is known."""
        if runtime is None:
            return
        runtime.deferred_actions.append(
            RateLimitByKeyDeferred(
                calls=self.calls,
                renewal_period=self.renewal_period,
                counter_key=self.counter_key,
                increment_condition=self.increment_condition,
                increment_count=self.increment_count,
                retry_after_header_name=self.retry_after_header_name,
                retry_after_variable_name=self.retry_after_variable_name,
                remaining_calls_header_name=self.remaining_calls_header_name,
                remaining_calls_variable_name=self.remaining_calls_variable_name,
                total_calls_header_name=self.total_calls_header_name,
            )
        )

    def _publish_counts(self, req: PolicyRequest, runtime: PolicyRuntime | None, *, remaining: int, calls: int) -> None:
        """Expose the remaining and total call counts where they were asked for."""
        if self.remaining_calls_variable_name:
            req.variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        if self.remaining_calls_header_name:
            _queue_response_header(req, self.remaining_calls_header_name, remaining)
        if self.total_calls_header_name:
            _queue_response_header(req, self.total_calls_header_name, calls)

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Count this call against a keyed bucket, or refuse it.

        When the increment depends on the response, the counting is deferred and
        this stage only checks whether the bucket is already full.
        """
        store = req.variables.get("rate_limit_store")
        if not isinstance(store, dict):
            return None
        calls = _positive_policy_int(self.calls, req, runtime, name="rate-limit-by-key calls")
        renewal_period = _rate_period(self.renewal_period, req, runtime)
        counter_key = render_policy_value(self.counter_key, req, runtime)

        now = _policy_now(runtime)
        bucket = _configured_rate_limit_bucket(
            store, f"rate-limit-by-key:{counter_key}", runtime, now, calls, renewal_period
        )
        _prune_rate_limit_bucket(bucket, now, renewal_period)

        if _is_deferred_expression(self.increment_condition) or _is_deferred_expression(self.increment_count):
            if len(bucket) >= calls:
                return self._limit_response(
                    req,
                    runtime,
                    calls=calls,
                    retry_after=_rate_limit_retry_after(bucket, now, renewal_period),
                    remaining=0,
                )
            self._defer(req, runtime)
            _record_step(
                runtime,
                "rate-limit-by-key",
                {
                    "counter_key": counter_key,
                    "deferred": True,
                    "count": len(bucket),
                    "remaining": max(0, calls - len(bucket)),
                },
            )
            return None

        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(
            self.increment_count, req, runtime, name="rate-limit-by-key increment-count"
        )
        would_exceed = should_increment and len(bucket) + increment > calls
        if should_increment and increment and not would_exceed:
            bucket.extend([now] * increment)

        remaining = max(0, calls - len(bucket))
        self._publish_counts(req, runtime, remaining=remaining, calls=calls)
        _record_step(
            runtime,
            "rate-limit-by-key",
            {"counter_key": counter_key, "count": len(bucket), "remaining": remaining},
        )
        if would_exceed:
            return self._limit_response(
                req,
                runtime,
                calls=calls,
                retry_after=_rate_limit_retry_after(bucket, now, renewal_period),
                remaining=remaining,
            )
        return None

    def _limit_response(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        calls: int,
        retry_after: int,
        remaining: int,
    ) -> ResponseSpec:
        header_name = self.retry_after_header_name or "Retry-After"
        if self.retry_after_variable_name:
            req.variables[self.retry_after_variable_name] = retry_after
            _record_variable_write(runtime, self.retry_after_variable_name, retry_after, "rate-limit-by-key")
        if self.remaining_calls_variable_name:
            req.variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        headers = {"content-type": "application/json", header_name.lower(): str(retry_after)}
        # No remaining-calls header on the 429: see _rate_limit_response.
        if self.remaining_calls_header_name:
            _pending_response_headers(req).pop(self.remaining_calls_header_name.lower(), None)
        if self.total_calls_header_name:
            headers[self.total_calls_header_name.lower()] = str(calls)
        req.variables["_policy_error_detail"] = "Rate limit is exceeded"  # LastError.Message has no retry time
        message = f"Rate limit is exceeded. Try again in {retry_after} seconds."
        return ResponseSpec(status_code=429, headers=headers, body=_json_throttle_body(429, message))


@dataclass(frozen=True)
class QuotaByKey(PolicyNode):
    calls: int
    renewal_period: int
    counter_key: str
    increment_condition: str | None = None
    increment_count: str | None = None
    first_period_start: str | None = None
    bandwidth: int | None = None

    def _defer(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        if self.bandwidth is not None:
            req.variables["_policy_response_buffering_required"] = True
        if runtime is not None:
            runtime.deferred_actions.append(
                QuotaByKeyDeferred(
                    calls=self.calls,
                    renewal_period=self.renewal_period,
                    counter_key=self.counter_key,
                    increment_condition=self.increment_condition,
                    increment_count=self.increment_count,
                    first_period_start=self.first_period_start,
                    bandwidth=self.bandwidth,
                )
            )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return None
        calls = self.calls
        renewal_period = self.renewal_period
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        entry, reset_at = _quota_window_state(
            store,
            f"quota-by-key:{counter_key}",
            now=now,
            renewal_period=renewal_period,
            first_period_start=self.first_period_start,
        )
        current = int(entry.get("count") or 0)
        already_counted = counter_key in req.__dict__.get("_quota_by_key_incremented", set())
        bandwidth_exceeded = self.bandwidth is not None and int(entry.get("bandwidth") or 0) >= self.bandwidth
        if bandwidth_exceeded:
            return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=True)
        if _is_deferred_expression(self.increment_condition) or _is_deferred_expression(self.increment_count):
            if calls > 0 and current >= calls and not already_counted:
                return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=False)
            self._defer(req, runtime)
            _record_step(runtime, "quota-by-key", {"counter_key": counter_key, "deferred": True, "count": current})
            return None

        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(self.increment_count, req, runtime, name="quota-by-key increment-count")
        would_exceed = calls > 0 and should_increment and not already_counted and current + increment > calls
        if (
            calls > 0
            and should_increment
            and increment
            and not would_exceed
            and _claim_quota_key_increment(req, counter_key)
        ):
            current += increment
            entry["count"] = current
        _record_step(runtime, "quota-by-key", {"counter_key": counter_key, "count": current})
        if would_exceed:
            return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=False)
        if self.bandwidth is not None:
            self._defer(req, runtime)
        return None


LLM_RATE_WINDOW_SECONDS = 60
LLM_QUOTA_PERIODS = ("hourly", "daily", "weekly", "monthly", "yearly")


def _estimate_llm_tokens_from_text(text: str) -> int:
    # Adapted heuristic: Azure estimates from the prompt schema; the simulator
    # approximates roughly four characters per token, which is close enough to
    # exercise limit behaviour locally.
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, math.ceil(len(stripped) / 4))


def _llm_message_part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        text = part.get("text")
        if isinstance(text, str):
            return text
    return ""


def _llm_message_texts(messages: Any) -> list[str]:
    """Text from a chat `messages` array.

    A message's content is either a plain string or a list of typed parts, and
    both spellings are in use across the providers this gateway fronts.
    """
    if not isinstance(messages, list):
        return []
    chunks: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            chunks.extend(_llm_message_part_text(part) for part in content)
    return chunks


def _llm_top_level_prompt_texts(payload: dict[str, Any]) -> list[str]:
    """Text from the non-chat prompt fields, each a string or a list of strings."""
    chunks: list[str] = []
    for field_name in ("prompt", "input", "system"):
        value = payload.get(field_name)
        if isinstance(value, str):
            chunks.append(value)
        elif isinstance(value, list):
            chunks.extend(part for part in value if isinstance(part, str))
    return chunks


def _llm_prompt_text(body: bytes) -> str:
    if not body:
        return ""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body.decode("utf-8", errors="replace")
    if not isinstance(payload, dict):
        return ""
    chunks = [*_llm_message_texts(payload.get("messages")), *_llm_top_level_prompt_texts(payload)]
    return "\n".join(chunk for chunk in chunks if chunk)


def _llm_request_is_streaming(body: bytes) -> bool:
    if not body:
        return False
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("stream") is True


def _llm_usage_from_response(body: bytes) -> dict[str, int] | None:
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _llm_usage_counts(payload.get("usage") or payload.get("usageMetadata"))


def _llm_usage_counts(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None

    def _usage_int(*names: str) -> int | None:
        for name in names:
            value = usage.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return int(value)
        return None

    prompt = _usage_int("prompt_tokens", "input_tokens", "promptTokenCount")
    completion = _usage_int("completion_tokens", "output_tokens", "candidatesTokenCount")
    total = _usage_int("total_tokens")
    if total is None and prompt is None and completion is None:
        return None
    if total is None:
        total = (prompt or 0) + (completion or 0)
    return {"prompt": prompt or 0, "completion": completion or 0, "total": total}


def _sse_json_payloads(body: bytes) -> Iterator[dict[str, Any]]:
    """Yield the JSON object carried by each `data:` line of an SSE stream.

    Lines that are not data, the `[DONE]` sentinel, and anything that is not a
    JSON object are skipped: a stream is read for what it happens to contain,
    never rejected wholesale.
    """
    for line in body.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload_text = stripped[len("data:") :].strip()
        if not payload_text or payload_text == "[DONE]":
            continue
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            yield payload


def _sse_delta_texts(payload: dict[str, Any]) -> list[str]:
    """Completion text from one stream chunk, in either provider's shape.

    OpenAI puts it at `choices[].delta.content`; Anthropic puts it at
    `delta.text`. A chunk may legitimately carry neither.
    """
    parts: list[str] = []
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
    delta = payload.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("text"), str):
        parts.append(delta["text"])
    return parts


def _llm_usage_from_sse(body: bytes) -> tuple[dict[str, int] | None, str]:
    """Scan an SSE stream for a usage payload and collect completion deltas.

    Returns (usage, delta_text): usage from the last chunk that carries one
    (OpenAI stream_options.include_usage or Anthropic message_delta), plus the
    concatenated completion text for estimation when no usage chunk exists.
    """
    usage: dict[str, int] | None = None
    delta_parts: list[str] = []
    for payload in _sse_json_payloads(body):
        chunk_usage = _llm_usage_counts(payload.get("usage") or payload.get("usageMetadata"))
        if chunk_usage is not None:
            usage = chunk_usage
        delta_parts.extend(_sse_delta_texts(payload))
    return usage, "".join(delta_parts)


def _looks_like_sse(req: PolicyRequest) -> bool:
    media_type = (req.response_media_type or "").lower()
    if "text/event-stream" in media_type:
        return True
    return req.response_body.lstrip()[:5] == b"data:"


def _llm_observed_usage(req: PolicyRequest, *, estimated_prompt_tokens: int) -> dict[str, int]:
    usage = _llm_usage_from_response(req.response_body)
    if usage is not None:
        return usage
    if _looks_like_sse(req):
        sse_usage, delta_text = _llm_usage_from_sse(req.response_body)
        if sse_usage is not None:
            return sse_usage
        completion = _estimate_llm_tokens_from_text(delta_text)
        total = estimated_prompt_tokens + completion
        return {"prompt": estimated_prompt_tokens, "completion": completion, "total": total}
    status = req.response_status_code
    if status is not None and status >= 400:
        return {"prompt": 0, "completion": 0, "total": 0}
    # Non-JSON responses without a stream carry no usage payload, so fall back
    # to the prompt estimate, mirroring Azure's estimate-on-stream behaviour.
    return {"prompt": estimated_prompt_tokens, "completion": 0, "total": estimated_prompt_tokens}


def _llm_consumed_tokens(req: PolicyRequest, *, estimated_prompt_tokens: int) -> int:
    return _llm_observed_usage(req, estimated_prompt_tokens=estimated_prompt_tokens)["total"]


def _llm_rate_bucket(store: dict[str, Any], key: str) -> list[list[float]]:
    bucket = store.setdefault(key, [])
    if not isinstance(bucket, list):
        bucket = []
        store[key] = bucket
    return bucket


def _prune_llm_rate_bucket(bucket: list[list[float]], now: float) -> None:
    cutoff = now - LLM_RATE_WINDOW_SECONDS
    while bucket and bucket[0][0] <= cutoff:
        bucket.pop(0)


def _llm_rate_tokens_used(bucket: list[list[float]]) -> int:
    return sum(int(entry[1]) for entry in bucket)


def _llm_rate_retry_after(bucket: list[list[float]], now: float) -> int:
    if not bucket:
        return LLM_RATE_WINDOW_SECONDS
    oldest = bucket[0][0]
    return max(1, math.ceil(oldest + LLM_RATE_WINDOW_SECONDS - now))


def _llm_quota_window(now: float, period: str) -> tuple[float, float]:
    moment = datetime.fromtimestamp(now, tz=UTC)
    if period == "hourly":
        start = moment.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
    elif period == "daily":
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif period == "weekly":
        day_start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day_start - timedelta(days=moment.weekday())
        end = start + timedelta(days=7)
    elif period == "monthly":
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        start = moment.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        end = start.replace(year=start.year + 1)
    return start.timestamp(), end.timestamp()


def _llm_quota_entry(store: dict[str, Any], key: str, *, now: float, period: str) -> dict[str, Any]:
    window_start, window_end = _llm_quota_window(now, period)
    entry = store.get(key)
    if not isinstance(entry, dict) or float(entry.get("window_start") or 0.0) != window_start:
        entry = {"window_start": window_start, "window_end": window_end, "tokens": 0}
        store[key] = entry
    return entry


@dataclass(frozen=True)
class LlmTokenLimitDeferred(DeferredPolicyAction):
    counter_key: str
    tokens_per_minute: int
    token_quota: int
    token_quota_period: str
    estimated_prompt_tokens: int
    remaining_tokens_header_name: str | None
    remaining_tokens_variable_name: str | None
    remaining_quota_tokens_header_name: str | None
    remaining_quota_tokens_variable_name: str | None
    tokens_consumed_header_name: str | None
    tokens_consumed_variable_name: str | None

    def _rate_remaining(self, req: PolicyRequest, *, consumed: int, now: float) -> int | None:
        """Charge the per-minute token bucket and report what is left of it."""
        rate_store = req.variables.get("rate_limit_store")
        if self.tokens_per_minute <= 0 or not isinstance(rate_store, dict):
            return None
        bucket = _llm_rate_bucket(rate_store, f"llm-token-limit:{self.counter_key}")
        _prune_llm_rate_bucket(bucket, now)
        if consumed:
            bucket.append([now, float(consumed)])
        return max(0, self.tokens_per_minute - _llm_rate_tokens_used(bucket))

    def _quota_remaining(self, req: PolicyRequest, *, consumed: int, now: float) -> int | None:
        """Charge the longer-period token quota and report what is left of it."""
        quota_store = req.variables.get("quota_store")
        if self.token_quota <= 0 or not self.token_quota_period or not isinstance(quota_store, dict):
            return None
        entry = _llm_quota_entry(
            quota_store,
            f"llm-token-quota:{self.counter_key}",
            now=now,
            period=self.token_quota_period,
        )
        if consumed:
            entry["tokens"] = int(entry.get("tokens") or 0) + consumed
        return max(0, self.token_quota - int(entry.get("tokens") or 0))

    def _publish(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        headers: MutableMapping[str, str],
        *,
        value: int | None,
        header_name: str | None,
        variable_name: str | None,
    ) -> None:
        """Expose one counter as a response header, a policy variable, or both."""
        if value is None:
            return
        if header_name:
            headers[header_name.lower()] = str(value)
        if variable_name:
            req.variables[variable_name] = value
            _record_variable_write(runtime, variable_name, value, "llm-token-limit")

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        """Charge the token budgets once the response is known, and report them.

        Deferred because the consumed-token count is only available after the
        upstream has answered.
        """
        consumed = _llm_consumed_tokens(req, estimated_prompt_tokens=self.estimated_prompt_tokens)
        now = time.time()
        headers = _response_header_target(req)

        remaining_rate = self._rate_remaining(req, consumed=consumed, now=now)
        remaining_quota = self._quota_remaining(req, consumed=consumed, now=now)

        for value, header_name, variable_name in (
            (consumed, self.tokens_consumed_header_name, self.tokens_consumed_variable_name),
            (remaining_rate, self.remaining_tokens_header_name, self.remaining_tokens_variable_name),
            (
                remaining_quota,
                self.remaining_quota_tokens_header_name,
                self.remaining_quota_tokens_variable_name,
            ),
        ):
            self._publish(req, runtime, headers, value=value, header_name=header_name, variable_name=variable_name)

        _record_step(
            runtime,
            "llm-token-limit",
            {
                "counter_key": self.counter_key,
                "deferred": True,
                "tokens_consumed": consumed,
                "remaining_tokens": remaining_rate,
                "remaining_quota_tokens": remaining_quota,
            },
        )


@dataclass(frozen=True)
class LlmTokenLimit(PolicyNode):
    counter_key: str
    estimate_prompt_tokens: str
    tokens_per_minute: str | None = None
    token_quota: str | None = None
    token_quota_period: str | None = None
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_tokens_header_name: str | None = None
    remaining_tokens_variable_name: str | None = None
    remaining_quota_tokens_header_name: str | None = None
    remaining_quota_tokens_variable_name: str | None = None
    tokens_consumed_header_name: str | None = None
    tokens_consumed_variable_name: str | None = None

    def _quota_block(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        quota_store: Any,
        counter_key: str,
        token_quota: int,
        token_quota_period: str,
        estimate: bool,
        estimated_prompt_tokens: int,
        now: float,
    ) -> tuple[int, ResponseSpec | None]:
        """Check the longer-period quota. Returns (tokens used, refusal or None).

        Estimating counts the prompt before the call and refuses when it would
        push past the quota; not estimating only refuses once already at it.
        """
        if token_quota <= 0 or not isinstance(quota_store, dict):
            return 0, None
        entry = _llm_quota_entry(quota_store, f"llm-token-quota:{counter_key}", now=now, period=token_quota_period)
        used = int(entry.get("tokens") or 0)
        blocked = (used + estimated_prompt_tokens > token_quota) if estimate else (used >= token_quota)
        if not blocked:
            return used, None
        retry_after = max(1, math.ceil(float(entry.get("window_end") or now) - now))
        return used, self._limit_response(
            req,
            runtime,
            status_code=403,
            retry_after=retry_after,
            body=f"Token quota is exceeded. Try again in {retry_after} seconds.",
            counter_key=counter_key,
        )

    def _rate_block(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        rate_store: Any,
        counter_key: str,
        tokens_per_minute: int,
        estimate: bool,
        estimated_prompt_tokens: int,
        now: float,
    ) -> tuple[int, ResponseSpec | None]:
        """Check the per-minute budget. Returns (tokens used, refusal or None)."""
        if tokens_per_minute <= 0 or not isinstance(rate_store, dict):
            return 0, None
        bucket = _llm_rate_bucket(rate_store, f"llm-token-limit:{counter_key}")
        _prune_llm_rate_bucket(bucket, now)
        used = _llm_rate_tokens_used(bucket)
        blocked = (used + estimated_prompt_tokens > tokens_per_minute) if estimate else (used >= tokens_per_minute)
        if not blocked:
            return used, None
        retry_after = _llm_rate_retry_after(bucket, now)
        return used, self._limit_response(
            req,
            runtime,
            status_code=429,
            retry_after=retry_after,
            body=f"Token limit is exceeded. Try again in {retry_after} seconds.",
            counter_key=counter_key,
        )

    def _defer(
        self,
        runtime: PolicyRuntime | None,
        *,
        counter_key: str,
        tokens_per_minute: int,
        token_quota: int,
        token_quota_period: str,
        estimated_prompt_tokens: int,
    ) -> None:
        """Queue the real token accounting for after the response is known."""
        if runtime is None:
            return
        if self.tokens_consumed_variable_name:
            runtime.backend_variable_initializers.append((self.tokens_consumed_variable_name, estimated_prompt_tokens))
        runtime.deferred_actions.append(
            LlmTokenLimitDeferred(
                counter_key=counter_key,
                tokens_per_minute=tokens_per_minute,
                token_quota=token_quota,
                token_quota_period=token_quota_period,
                estimated_prompt_tokens=estimated_prompt_tokens,
                remaining_tokens_header_name=self.remaining_tokens_header_name,
                remaining_tokens_variable_name=self.remaining_tokens_variable_name,
                remaining_quota_tokens_header_name=self.remaining_quota_tokens_header_name,
                remaining_quota_tokens_variable_name=self.remaining_quota_tokens_variable_name,
                tokens_consumed_header_name=self.tokens_consumed_header_name,
                tokens_consumed_variable_name=self.tokens_consumed_variable_name,
            )
        )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Refuse calls already over a token budget, and defer the real counting.

        Actual usage is only known once the model has answered, so this stage
        checks the budgets and queues the accounting.
        """
        rate_store = req.variables.get("rate_limit_store")
        quota_store = req.variables.get("quota_store")
        if not isinstance(rate_store, dict) and not isinstance(quota_store, dict):
            return None

        counter_key = render_policy_value(self.counter_key, req, runtime)
        if not counter_key:
            raise HTTPException(status_code=500, detail="llm-token-limit requires counter-key")
        estimate = _policy_bool(self.estimate_prompt_tokens, req, runtime, default=False)
        tokens_per_minute = max(0, _policy_int(self.tokens_per_minute, req, runtime, default=0))
        token_quota = max(0, _policy_int(self.token_quota, req, runtime, default=0))
        token_quota_period = render_policy_value(self.token_quota_period or "", req, runtime).strip().lower()
        if token_quota > 0 and token_quota_period not in LLM_QUOTA_PERIODS:
            raise HTTPException(status_code=500, detail="llm-token-limit token-quota-period is invalid")

        estimate_prompt = estimate or _llm_request_is_streaming(req.body)
        estimated_prompt_tokens = _estimate_llm_tokens_from_text(_llm_prompt_text(req.body)) if estimate_prompt else 0
        now = time.time()

        used_quota, refusal = self._quota_block(
            req,
            runtime,
            quota_store=quota_store,
            counter_key=counter_key,
            token_quota=token_quota,
            token_quota_period=token_quota_period,
            estimate=estimate,
            estimated_prompt_tokens=estimated_prompt_tokens,
            now=now,
        )
        if refusal is not None:
            return refusal

        used_rate, refusal = self._rate_block(
            req,
            runtime,
            rate_store=rate_store,
            counter_key=counter_key,
            tokens_per_minute=tokens_per_minute,
            estimate=estimate,
            estimated_prompt_tokens=estimated_prompt_tokens,
            now=now,
        )
        if refusal is not None:
            return refusal

        # The deferred accounting reads the response body, so it must be buffered.
        req.variables["_policy_response_buffering_required"] = True
        self._defer(
            runtime,
            counter_key=counter_key,
            tokens_per_minute=tokens_per_minute,
            token_quota=token_quota,
            token_quota_period=token_quota_period,
            estimated_prompt_tokens=estimated_prompt_tokens,
        )
        _record_step(
            runtime,
            "llm-token-limit",
            {
                "counter_key": counter_key,
                "estimate_prompt_tokens": estimate,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "tokens_used_minute": used_rate,
                "tokens_used_quota": used_quota,
            },
        )
        return None

    def _limit_response(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        status_code: int,
        retry_after: int,
        body: str,
        counter_key: str,
    ) -> ResponseSpec:
        header_name = self.retry_after_header_name or "Retry-After"
        if self.retry_after_variable_name:
            req.variables[self.retry_after_variable_name] = retry_after
            _record_variable_write(runtime, self.retry_after_variable_name, retry_after, "llm-token-limit")
        _record_step(
            runtime,
            "llm-token-limit",
            {"counter_key": counter_key, "blocked": True, "status_code": status_code, "retry_after": retry_after},
        )
        # The LLM policy pages specify the status and retry header, but not
        # the human-readable refusal text. Reuse the APIM JSON envelope and
        # the simulator's existing rate/quota wording.
        headers = {
            "content-type": "application/json",
            header_name.lower(): str(retry_after),
        }
        return ResponseSpec(status_code=status_code, headers=headers, body=_json_throttle_body(status_code, body))


_DEFAULT_DIMENSION_SOURCES = {
    "api id": "api_id",
    "operation id": "operation_id",
    "subscription id": "subscription_id",
    "product id": "product_id",
    "user id": "user_id",
    "location": "location",
    "gateway id": "gateway_id",
    "backend id": "backend_id",
}


def _default_llm_dimension_value(req: PolicyRequest, name: str) -> str:
    normalized_name = name.strip().lower()
    source = _DEFAULT_DIMENSION_SOURCES.get(normalized_name)
    if source is None:
        raise HTTPException(status_code=500, detail=f"Dimension value is required for {name}")
    if normalized_name == "backend id" and req.section != "outbound":
        # The Learn reference restricts Backend ID to outbound policies. The
        # local gateway has no backend selection before its backend stage.
        return ""
    return _stringify_policy_value(req.variables.get(source))


@dataclass(frozen=True)
class LlmEmitTokenMetricDeferred(DeferredPolicyAction):
    namespace: str
    dimensions: tuple[tuple[str, str], ...]
    estimated_prompt_tokens: int

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        usage = _llm_observed_usage(req, estimated_prompt_tokens=self.estimated_prompt_tokens)
        emitter = runtime.llm_metric_emitter if runtime is not None else None
        if emitter is not None:
            attributes = {
                "apim.llm.metric.namespace": self.namespace,
                **{f"apim.llm.dimension.{name}": value for name, value in self.dimensions},
            }
            for token_type in ("prompt", "completion", "total"):
                if usage[token_type]:
                    emitter(usage[token_type], {**attributes, "apim.llm.token.type": token_type})
        _record_step(
            runtime,
            "llm-emit-token-metric",
            {
                "namespace": self.namespace,
                "dimensions": dict(self.dimensions),
                "prompt_tokens": usage["prompt"],
                "completion_tokens": usage["completion"],
                "total_tokens": usage["total"],
            },
        )


@dataclass(frozen=True)
class LlmEmitTokenMetric(PolicyNode):
    namespace: str
    dimensions: tuple[tuple[str, str | None], ...]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resolved: list[tuple[str, str]] = []
        for name_template, value in self.dimensions:
            name = render_policy_value(name_template, req, runtime)
            if value is None:
                resolved.append((name, _default_llm_dimension_value(req, name)))
            else:
                resolved.append((name, render_policy_value(value, req, runtime)))
        estimated_prompt_tokens = _estimate_llm_tokens_from_text(_llm_prompt_text(req.body))
        req.variables["_policy_response_buffering_required"] = True
        if runtime is not None:
            runtime.deferred_actions.append(
                LlmEmitTokenMetricDeferred(
                    namespace=self.namespace,
                    dimensions=tuple(resolved),
                    estimated_prompt_tokens=estimated_prompt_tokens,
                )
            )
        _record_step(
            runtime,
            "llm-emit-token-metric",
            {"namespace": self.namespace, "dimensions": dict(resolved)},
        )
        return None


@dataclass(frozen=True)
class EmitMetric(PolicyNode):
    name: str
    namespace: str
    value: str | None
    dimensions: tuple[tuple[str, str | None], ...]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        amount = _policy_float(self.value, req, runtime, default=1.0) if self.value else 1.0
        resolved: dict[str, str] = {}
        for dim_name_template, dim_value in self.dimensions:
            dim_name = render_policy_value(dim_name_template, req, runtime)
            if dim_value is None:
                resolved[dim_name] = _default_llm_dimension_value(req, dim_name)
            else:
                resolved[dim_name] = render_policy_value(dim_value, req, runtime)
        emitter = runtime.custom_metric_emitter if runtime is not None else None
        if emitter is not None:
            attributes = {
                "apim.metric.name": self.name,
                "apim.metric.namespace": self.namespace,
                **{f"apim.metric.dimension.{name}": value for name, value in resolved.items()},
            }
            emitter(amount, attributes)
        _record_step(
            runtime,
            "emit-metric",
            {"name": self.name, "namespace": self.namespace, "value": amount, "dimensions": resolved},
        )
        return None


VALIDATION_ACTIONS = ("ignore", "prevent", "detect")


def _validation_action(value: str | None, *, default: str) -> str:
    action = (value or default).strip().lower()
    if action not in VALIDATION_ACTIONS:
        raise HTTPException(status_code=500, detail=f"Unsupported validation action: {action}")
    return action


def _boolean_attribute(value: str | None, *, name: str) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized not in {"true", "false"}:
        raise HTTPException(status_code=500, detail=f"Unsupported {name}: {value}")
    return normalized == "true"


# LastError.Reason as a live gateway gave it (tests/fixtures/azure_capture/traces.jsonl).
_VALIDATION_REASONS = {
    ("validate-content", "Unspecified"): "ContentTypeNotDefined",
    ("validate-content", "SizeLimit"): "PayloadTooLarge",
    ("validate-parameters", "Unspecified"): "OperationParameterNotDefined",
    ("validate-headers", "Unspecified"): "ResponseHeaderNotDefined",
    ("validate-status-code", "Unspecified"): "StatusCodeNotDefined",
}


def _header_as_sent(name: str) -> str:
    """A header name with each word capitalised, as a live gateway names it in a refusal."""
    return "-".join(part.capitalize() for part in name.split("-"))


def _record_validation_error(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    policy: str,
    errors_variable_name: str | None,
    name: str,
    error_type: str,
    validation_rule: str,
    details: str,
    action: str,
) -> None:
    error = {
        "Name": name,
        "Type": error_type,
        "ValidationRule": validation_rule,
        "Details": details,
        "Action": action,
    }
    # https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
    # https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
    # The validation docs distinguish private Details in LastError from the
    # public response, and use a different Reason for response validation.
    req.variables["_policy_error_detail"] = details
    req.variables["_policy_error_reason"] = _VALIDATION_REASONS.get(
        (policy, validation_rule), "Response not allowed" if req.in_outbound else "Bad request"
    )
    if errors_variable_name:
        existing = req.variables.get(errors_variable_name)
        errors = existing if isinstance(existing, list) else []
        errors.append(error)
        req.variables[errors_variable_name] = errors
    _record_step(runtime, policy, {"error": error})


def _operation_request_metadata(req: PolicyRequest, runtime: PolicyRuntime | None) -> Any:
    if runtime is None or runtime.gateway_config is None:
        return None
    api = runtime.gateway_config.apis.get(str(req.variables.get("api_id") or ""))
    if api is None:
        return None
    operation = api.operations.get(str(req.variables.get("operation_id") or ""))
    if operation is None:
        return None
    return operation


@dataclass(frozen=True)
class _SchemaResolution:
    schema: dict[str, Any] | None
    definition_name: str
    error_rule: str | None = None
    error_details: str | None = None
    error_type: str | None = None


def _json_schema_document(api_schema: Any) -> dict[str, Any] | None:
    raw = getattr(api_schema, "value", None)
    if raw:
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None
    definitions = getattr(api_schema, "definitions", {})
    components = getattr(api_schema, "components", {})
    if definitions or components:
        return {"definitions": definitions, "components": components}
    return None


def _schema_map(document: dict[str, Any], api_schema: Any) -> dict[str, Any]:
    definitions = document.get("definitions")
    if not isinstance(definitions, dict):
        definitions = getattr(api_schema, "definitions", {})
    components = document.get("components")
    component_schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
    if not isinstance(component_schemas, dict):
        component_schemas = {}
    return {**(definitions if isinstance(definitions, dict) else {}), **component_schemas}


def _json_pointer(document: Any, reference: str) -> Any | None:
    if reference == "#":
        return document
    if not reference.startswith("#/"):
        return None
    current = document
    for token in reference[2:].split("/"):
        if not isinstance(current, dict):
            return None
        current = current.get(token.replace("~1", "/").replace("~0", "~"))
    return current


def _schema_node_from_document(document: dict[str, Any], api_schema: Any, *, wanted: str | None) -> _SchemaResolution:
    definitions = _schema_map(document, api_schema)

    def with_registry(node: dict[str, Any]) -> dict[str, Any]:
        return {
            **node,
            **{key: document[key] for key in ("definitions", "components") if key in document},
        }

    if wanted and wanted in definitions and isinstance(definitions[wanted], dict):
        return _SchemaResolution(with_registry(definitions[wanted]), wanted)
    if wanted and definitions:
        return _SchemaResolution(
            None,
            wanted,
            error_rule="MissingDefinition",
            error_details=f"API's schema does not contain definition {wanted}.",
        )
    if definitions:
        name, node = next(iter(definitions.items()))
        if isinstance(node, dict):
            return _SchemaResolution(with_registry(node), str(name))
    schema_keywords = {"type", "properties", "$ref", "allOf", "anyOf", "oneOf", "enum"}
    if schema_keywords.intersection(document):
        return _SchemaResolution(document, wanted or "root")
    return _SchemaResolution(None, wanted or "", error_details="API's schema does not specify definitions.")


def _resolve_schema_node(
    api_schema: Any,
    *,
    schema_id: str | None,
    schema_ref: str | None,
    definition_name: str | None,
) -> _SchemaResolution:
    document = _json_schema_document(api_schema)
    wanted = definition_name or schema_id
    if document is None:
        return _SchemaResolution(
            None,
            wanted or "",
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    if schema_ref:
        node = _json_pointer(document, schema_ref)
        return (
            _SchemaResolution(
                {
                    **node,
                    **{key: document[key] for key in ("definitions", "components") if key in document},
                },
                schema_ref,
            )
            if isinstance(node, dict)
            else _SchemaResolution(
                None,
                schema_ref,
                error_rule="MissingDefinition",
                error_details=f"API's schema does not contain definition {schema_ref}.",
            )
        )
    return _schema_node_from_document(document, api_schema, wanted=wanted)


def _global_schema_resolution(schema: Any, *, schema_id: str, schema_ref: str | None) -> _SchemaResolution:
    """A service-level schema is one whole document; schema-ref may point inside it."""
    document = _json_schema_document(schema)
    if document is None:
        return _SchemaResolution(
            None,
            schema_id,
            error_details=f"Schema {schema_id} does not exist or it could not be resolved.",
            error_type="Schema",
        )
    if schema_ref:
        return _resolve_schema_node(schema, schema_id=schema_id, schema_ref=schema_ref, definition_name=None)
    return _SchemaResolution(document, schema_id)


def _operation_representation(req: PolicyRequest, runtime: PolicyRuntime | None, content_type: str) -> Any | None:
    operation = _operation_request_metadata(req, runtime)
    if operation is None:
        return None
    if req.in_outbound:
        response = _declared_response(operation, req.response_status_code)
        representations = getattr(response, "representations", []) if response is not None else []
    else:
        request = getattr(operation, "request", None)
        representations = getattr(request, "representations", []) if request is not None else []
    return next(
        (item for item in representations if item.content_type.casefold() == content_type.casefold()),
        None,
    )


def _content_schema(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    content_type: str,
    schema_id: str | None,
    schema_ref: str | None,
) -> _SchemaResolution | None:
    if runtime is None or runtime.gateway_config is None:
        return None
    # schema-id names a schema added to the service (APIM's /schemas); API
    # schemas with the same ID remain a local fallback.
    global_schema = runtime.gateway_config.global_schemas.get(schema_id) if schema_id else None
    if global_schema is not None:
        return _global_schema_resolution(global_schema, schema_id=str(schema_id), schema_ref=schema_ref)
    api = runtime.gateway_config.apis.get(str(req.variables.get("api_id") or ""))
    if api is None:
        return None
    return _api_content_schema(req, runtime, api, content_type=content_type, schema_id=schema_id, schema_ref=schema_ref)


def _api_content_schema(
    req: PolicyRequest,
    runtime: PolicyRuntime,
    api: Any,
    *,
    content_type: str,
    schema_id: str | None,
    schema_ref: str | None,
) -> _SchemaResolution:
    """Resolve the schema from the API definition: named schema, then the operation's representation."""
    representation = _operation_representation(req, runtime, content_type)
    selected_id = schema_id or getattr(representation, "schema_id", None)
    type_name = getattr(representation, "type_name", None)
    if selected_id is None and type_name is None and representation is None:
        return _SchemaResolution(
            None,
            content_type,
            error_rule="MissingDefinition",
            error_details=(
                f"API's schema does not contain definition {content_type}, which is associated with the content type "
                f"{content_type}."
            ),
        )
    if selected_id is None:
        selected_id = next(
            (
                key
                for key, value in api.schemas.items()
                if getattr(value, "content_type", "").casefold() == content_type.casefold()
            ),
            None,
        )
    if not api.schemas:
        return _SchemaResolution(
            None,
            selected_id or type_name or "",
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    if selected_id is None:
        return _SchemaResolution(
            None,
            type_name or content_type,
            error_rule="MissingDefinition",
            error_details=(
                f"API's schema does not contain definition {type_name or content_type}, which is associated with the "
                f"content type {content_type}."
            ),
        )
    api_schema = api.schemas.get(selected_id)
    if api_schema is None:
        return _SchemaResolution(
            None,
            selected_id,
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    return _resolve_schema_node(
        api_schema,
        schema_id=selected_id,
        schema_ref=schema_ref,
        definition_name=type_name,
    )


def _normalise_schema_object(
    value: dict[str, Any], *, allow_additional: bool | None, case_insensitive: bool
) -> dict[str, Any]:
    out = {
        key: _normalise_json_schema(item, allow_additional=allow_additional, case_insensitive=case_insensitive)
        for key, item in value.items()
    }
    if case_insensitive and isinstance(out.get("properties"), dict):
        out["properties"] = {str(name).casefold(): schema for name, schema in out["properties"].items()}
        if isinstance(out.get("required"), list):
            out["required"] = [str(name).casefold() for name in out["required"]]
    if allow_additional is not None and (
        "additionalProperties" in out
        or "properties" in out
        or "patternProperties" in out
        or out.get("type") == "object"
    ):
        out["additionalProperties"] = allow_additional
    if out.get("nullable") is True:
        out.pop("nullable", None)
        schema_type = out.get("type")
        if isinstance(schema_type, str):
            out["type"] = [schema_type, "null"]
        elif "type" not in out:
            out["anyOf"] = [{"type": "null"}, dict(out)]
    return out


def _normalise_json_schema(value: Any, *, allow_additional: bool | None, case_insensitive: bool) -> Any:
    if isinstance(value, list):
        return [
            _normalise_json_schema(item, allow_additional=allow_additional, case_insensitive=case_insensitive)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    return _normalise_schema_object(
        value,
        allow_additional=allow_additional,
        case_insensitive=case_insensitive,
    )


def _normalise_json_value(value: Any, *, case_insensitive: bool) -> Any:
    if isinstance(value, list):
        return [_normalise_json_value(item, case_insensitive=case_insensitive) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        (key.casefold() if case_insensitive else key): _normalise_json_value(item, case_insensitive=case_insensitive)
        for key, item in value.items()
    }


@dataclass(frozen=True)
class SchemaViolation:
    message: str
    path: tuple[Any, ...] = ()


def _first_schema_error(schema: dict[str, Any], value: Any) -> SchemaViolation | None:
    try:
        validator = Draft4Validator(schema, format_checker=FormatChecker())
        error = next(iter(sorted(validator.iter_errors(value), key=lambda item: list(item.path))), None)
    except SchemaError as exc:
        return SchemaViolation(f"schema is invalid: {exc.message}")
    return SchemaViolation(error.message, tuple(error.path)) if error is not None else None


_JSON_DECODER = json.JSONDecoder()


def _skip_json_whitespace(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _json_object_member(text: str, index: int, key: str, case_insensitive: bool) -> int | None:
    """Index of the value for `key` in the object starting at `index`, if present."""
    index = _skip_json_whitespace(text, index + 1)
    while index < len(text) and text[index] == '"':
        name, index = json.decoder.scanstring(text, index + 1)  # ty: ignore[missing-attribute]  # typeshed omits json.decoder.scanstring
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
        matches = name.casefold() == str(key).casefold() if case_insensitive else name == key
        if matches:
            return index
        _, index = _JSON_DECODER.raw_decode(text, index)
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
    return None


def _json_array_item(text: str, index: int, position: int) -> int | None:
    """Index of item `position` in the array starting at `index`, if present."""
    index = _skip_json_whitespace(text, index + 1)
    for _ in range(position):
        if index >= len(text) or text[index] == "]":
            return None
        _, index = _JSON_DECODER.raw_decode(text, index)
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
    return index if index < len(text) and text[index] != "]" else None


def _json_value_index(text: str, path: tuple[Any, ...], case_insensitive: bool) -> int:
    """Where the value at `path` starts in the JSON text; the root when it can't be found."""
    index = _skip_json_whitespace(text, 0)
    for step in path:
        if index >= len(text):
            return 0
        found = (
            _json_array_item(text, index, step)
            if isinstance(step, int) and text[index] == "["
            else _json_object_member(text, index, step, case_insensitive)
            if text[index] == "{"
            else None
        )
        if found is None:
            return index
        index = found
    return index


def _json_line_position(text: str, path: tuple[Any, ...], case_insensitive: bool = False) -> tuple[int, int]:
    """1-based line and column of the value the schema rejected."""
    index = _json_value_index(text, path, case_insensitive)
    line = text.count("\n", 0, index) + 1
    return line, index - (text.rfind("\n", 0, index) + 1) + 1


def _validation_message(error: SchemaViolation, position: tuple[int, int] = (1, 1)) -> str:
    # Learn documents the Message, LineNumber and LinePosition placeholders but
    # not APIM's exact .NET validator messages or position convention. Bodies
    # report the line and column where the rejected value starts; a parameter
    # or header value is a single value, so it starts at line 1, column 1.
    line, column = position
    return f"{error.message} Line: {line}, Position: {column}"


def _parameter_values(values: Any, name: str) -> list[str]:
    get_list = getattr(values, "get_list", None)
    if callable(get_list):
        return get_list(name, [])
    if isinstance(values, Mapping):
        value = values.get(name)
        return [] if value is None else [str(value)]
    return []


def _parameter_schema(
    req: PolicyRequest, runtime: PolicyRuntime | None, parameter: Any
) -> tuple[dict[str, Any] | None, _SchemaResolution | None]:
    schema_id = getattr(parameter, "schema_id", None)
    if schema_id:
        resolution = _content_schema(req, runtime, content_type="", schema_id=schema_id, schema_ref=None)
        if resolution is None or resolution.schema is None:
            return None, resolution
        return resolution.schema, None
    return {"type": getattr(parameter, "type", "string")}, None


def _single_parameter_value(value: str | list[str]) -> str:
    """A scalar parameter cannot take repeated values."""
    if isinstance(value, list):
        raise ValueError("Scalar parameters cannot take repeated values")
    return value


def _coerce_parameter_value(value: str | list[str], schema: dict[str, Any]) -> Any:
    value_type = schema.get("type")
    if isinstance(value_type, list):
        value_type = next((item for item in value_type if item != "null"), value_type[0] if value_type else None)
    if value_type == "array":
        if not isinstance(value, list):
            raise ValueError("Array parameters require repeated query values")
        return [_coerce_parameter_value(item, schema.get("items", {})) for item in value]
    if value_type == "integer":
        return int(_single_parameter_value(value))
    if value_type == "number":
        return float(_single_parameter_value(value))
    if value_type == "boolean":
        lowered = _single_parameter_value(value).casefold()
        if lowered not in {"true", "false"}:
            raise ValueError(f"'{value}' is not a valid boolean")
        return lowered == "true"
    return value


def _typed_parameter_enum(values: list[str], schema: dict[str, Any]) -> list[Any]:
    """ARM metadata stores enum values as strings, even for numeric parameters."""
    typed: list[Any] = []
    for value in values:
        try:
            typed.append(_coerce_parameter_value(value, schema))
        except (TypeError, ValueError):
            # Keep an invalid authored enum member unmatchable rather than
            # turning a metadata error into a failure to parse the caller.
            typed.append(value)
    return typed


# Public response for a validation failure on a response
# https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
_INTERNAL_ERROR_PUBLIC_MESSAGE = "The request could not be processed due to an internal error. Contact the API owner."


@dataclass(frozen=True)
class ValidateContentType:
    content_type: str | None
    validate_as: str
    action: str
    schema_id: str | None = None
    schema_ref: str | None = None
    allow_additional_properties: bool | None = None
    case_insensitive_property_names: bool = False


@dataclass(frozen=True)
class ContentTypeMap:
    any_content_type_value: str | None = None
    missing_content_type_value: str | None = None
    types: tuple[tuple[str | None, str, str | None], ...] = ()


@dataclass(frozen=True)
class ValidateContent(PolicyNode):
    unspecified_content_type_action: str
    max_size: int
    size_exceeded_action: str
    errors_variable_name: str | None = None
    content_types: tuple[ValidateContentType, ...] = ()
    content_type_map: ContentTypeMap | None = None

    @staticmethod
    def _message(req: PolicyRequest) -> tuple[bytes, str, str]:
        """The body, content type and noun this policy validates in this section.

        https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
        Inbound validates the request; outbound validates the response.
        """
        if req.in_outbound:
            headers = req.response_headers if req.response_headers is not None else req.headers
            content_type = _header_value(headers, "content-type") or req.response_media_type or ""
            return req.response_body, content_type, "Response"
        return req.body, _header_value(req.headers, "content-type"), "Request"

    def _size_failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, body: bytes, noun: str
    ) -> ResponseSpec | None:
        if len(body) <= self.max_size:
            return None
        error_type = f"{noun}Body"
        details = f"{noun} body size {len(body)} exceeds the configured limit of {self.max_size} bytes."
        public = details
        return self._fail(
            req,
            runtime,
            action=self.size_exceeded_action,
            name="",
            error_type=error_type,
            validation_rule="SizeLimit",
            details=details,
            public_message=public,
            status_code=400 if not req.in_outbound else 502,
        )

    def _json_failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, matched: Any, body: bytes, content_type: str
    ) -> ResponseSpec | None:
        if matched.validate_as != "json":
            return None
        try:
            value = json.loads(body.decode("utf-8"))
        except UnicodeDecodeError:
            return self._fail(
                req,
                runtime,
                action=matched.action,
                name=content_type,
                error_type="ResponseBody" if req.in_outbound else "RequestBody",
                validation_rule="IncorrectMessage",
                details=f"Body of the {'response' if req.in_outbound else 'request'} is not valid JSON for content type "
                f"{content_type}",
                public_message=f"Body of the {'response' if req.in_outbound else 'request'} is not valid JSON for content type "
                f"{content_type}",
            )
        except json.JSONDecodeError as exc:
            noun = "response" if req.in_outbound else "request"
            resolution = _content_schema(
                req,
                runtime,
                content_type=content_type,
                schema_id=matched.schema_id,
                schema_ref=matched.schema_ref,
            )
            if resolution is not None and resolution.schema is not None:
                details = (
                    f"Body of the {noun} does not conform to the definition {resolution.definition_name}, "
                    f"which is associated with the content type {content_type}.{exc.msg} "
                    f"Line: {exc.lineno}, Position: {exc.colno}"
                )
                return self._fail(
                    req,
                    runtime,
                    action=matched.action,
                    name=content_type,
                    error_type="ResponseBody" if req.in_outbound else "RequestBody",
                    validation_rule="IncorrectMessage",
                    details=details,
                    public_message=details,
                )
            return self._fail(
                req,
                runtime,
                action=matched.action,
                name=content_type,
                error_type="ResponseBody" if req.in_outbound else "RequestBody",
                validation_rule="IncorrectMessage",
                details=(
                    f"Body of the {noun} is not valid JSON for content type {content_type}. "
                    f"{exc.msg} Line: {exc.lineno}, Position: {exc.colno}"
                ),
                public_message=(
                    f"Body of the {noun} is not valid JSON for content type {content_type}. "
                    f"{exc.msg} Line: {exc.lineno}, Position: {exc.colno}"
                ),
            )
        resolution = _content_schema(
            req,
            runtime,
            content_type=content_type,
            schema_id=matched.schema_id,
            schema_ref=matched.schema_ref,
        )
        if resolution is None:
            return None
        if resolution.schema is None:
            return self._fail(
                req,
                runtime,
                action=matched.action,
                name=content_type if resolution.error_rule == "MissingDefinition" else "",
                error_type=resolution.error_type or ("ResponseBody" if req.in_outbound else "RequestBody"),
                validation_rule=resolution.error_rule or "",
                details=resolution.error_details or "API's schema cannot be resolved.",
                public_message=_INTERNAL_ERROR_PUBLIC_MESSAGE,
            )
        schema = _normalise_json_schema(
            resolution.schema,
            allow_additional=matched.allow_additional_properties,
            case_insensitive=matched.case_insensitive_property_names,
        )
        error = _first_schema_error(
            schema,
            _normalise_json_value(value, case_insensitive=matched.case_insensitive_property_names),
        )
        if error is not None:
            noun = "response" if req.in_outbound else "request"
            position = _json_line_position(
                body.decode("utf-8"), error.path, case_insensitive=matched.case_insensitive_property_names
            )
            details = (
                f"Body of the {noun} does not conform to the definition {resolution.definition_name}, "
                f"which is associated with the content type {content_type}.{_validation_message(error, position)}"
            )
            return self._fail(
                req,
                runtime,
                action=matched.action,
                name=content_type,
                error_type="ResponseBody" if req.in_outbound else "RequestBody",
                validation_rule="IncorrectMessage",
                details=details,
                public_message=details,
            )
        return None

    @staticmethod
    def _undefined_by_api(req: PolicyRequest, runtime: PolicyRuntime | None, matched: Any, content_type: str) -> bool:
        """Whether the API gives no definition for this content type.

        A live gateway then treats the content type as unspecified, even when the
        policy has a `content` element for it: an operation with no representation
        answered "Unspecified content type application/json is not allowed."
        """
        if matched.validate_as != "json" or matched.schema_id or matched.schema_ref or req.in_outbound:
            return False
        if runtime is None or runtime.gateway_config is None:
            return False
        if runtime.gateway_config.apis.get(str(req.variables.get("api_id") or "")) is None:
            return False
        return _operation_representation(req, runtime, content_type) is None

    def _mapped_content_type(self, req: PolicyRequest, runtime: PolicyRuntime | None, content_type: str) -> str:
        mapping = self.content_type_map
        if mapping is None:
            return content_type
        incoming = content_type
        for source, target, condition in mapping.types:
            if source is not None and source.casefold() == incoming.casefold():
                return target
            if condition and bool(evaluate_policy_value(condition, req, runtime)):
                return target
        if mapping.any_content_type_value:
            return mapping.any_content_type_value
        if not incoming and mapping.missing_content_type_value:
            return mapping.missing_content_type_value
        return incoming

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Validate the request (inbound) or response (outbound) body.

        An empty body is never validated. A content type the policy does not
        declare is handled by unspecified-content-type-action, which may well be
        to ignore it.
        """
        body, raw_content_type, noun = self._message(req)
        if not body:
            return None

        outcome = self._size_failure(req, runtime, body=body, noun=noun)
        if outcome is not None:
            return outcome

        content_type = self._mapped_content_type(req, runtime, raw_content_type.split(";", 1)[0].strip()).lower()
        matched = next(
            (
                item
                for item in self.content_types
                if not item.content_type or item.content_type.casefold() == content_type
            ),
            None,
        )
        if matched is None or self._undefined_by_api(req, runtime, matched, content_type):
            if self.unspecified_content_type_action != "ignore":
                return self._fail(
                    req,
                    runtime,
                    action=self.unspecified_content_type_action,
                    name=content_type,
                    error_type="ResponseBody" if req.in_outbound else "RequestBody",
                    validation_rule="Unspecified",
                    details=f"Unspecified content type {content_type} is not allowed.",
                    public_message=(
                        _INTERNAL_ERROR_PUBLIC_MESSAGE
                        if req.in_outbound
                        else f"Unspecified content type {content_type} is not allowed."
                    ),
                )
            return None
        if matched.action == "ignore":
            return None

        outcome = self._json_failure(req, runtime, matched=matched, body=body, content_type=content_type)
        if outcome is not None:
            return outcome

        _record_step(runtime, "validate-content", {"content_type": content_type, "valid": True})
        return None

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        action: str,
        name: str,
        error_type: str,
        validation_rule: str,
        details: str,
        public_message: str,
        status_code: int = 400,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        _record_validation_error(
            req,
            runtime,
            policy="validate-content",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type=error_type,
            validation_rule=validation_rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        if req.in_outbound:
            # 502 in outbound, with the detail withheld from the client.
            return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)
        return _json_error_response(status_code, public_message)


def _header_value(headers: Mapping[str, str], name: str) -> str:
    wanted = name.casefold()
    return next((value for key, value in headers.items() if key.casefold() == wanted), "")


@dataclass(frozen=True)
class ValidateParameters(PolicyNode):
    specified_parameter_action: str
    unspecified_parameter_action: str
    errors_variable_name: str | None = None
    headers_specified_action: str | None = None
    headers_unspecified_action: str | None = None
    query_specified_action: str | None = None
    query_unspecified_action: str | None = None
    path_specified_action: str | None = None
    overrides: tuple[tuple[str, str, str], ...] = ()

    def _action_for(
        self,
        *,
        kind: str,
        name: str,
        specified: bool,
        group_action: str | None,
    ) -> str:
        normalised = name.casefold() if kind == "header" else name
        for override_kind, override_name, action in self.overrides:
            if override_kind == kind and override_name == normalised:
                return action
        if group_action is not None:
            return group_action
        return self.specified_parameter_action if specified else self.unspecified_parameter_action

    def _failure(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        kind: str,
        name: str,
        rule: str,
        details: str,
        action: str,
        error_type: str | None = None,
        public_message: str | None = None,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        resolved_error_type = (
            error_type
            or {
                "header": "RequestHeader",
                "query": "QueryParameter",
                "path": "PathParameter",
            }[kind]
        )
        return self._fail(
            req,
            runtime,
            action=action,
            name=name,
            error_type=resolved_error_type,
            validation_rule=rule,
            details=details,
            public_message=public_message,
        )

    def _check_kind(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        kind: str,
        declared: list[Any],
        present: set[str],
        normalise: Any,
        specified_action: str | None,
        unspecified_action: str | None,
    ) -> ResponseSpec | None:
        declared_names = {normalise(param.name) for param in declared}
        for param in declared:
            name = normalise(param.name)
            if param.required and name not in present:
                outcome = self._failure(
                    req,
                    runtime,
                    kind=kind,
                    name=param.name,
                    rule="Required",
                    details=f"Required {kind} parameter {param.name} is missing",
                    action=self._action_for(kind=kind, name=param.name, specified=True, group_action=specified_action),
                )
                if outcome is not None:
                    return outcome
            if name not in present:
                continue
            values = self._values_for_kind(req, kind, param.name)
            outcome = self._validate_parameter(req, runtime, kind, param, values, specified_action)
            if outcome is not None:
                return outcome
        for name in sorted(present - declared_names):
            outcome = self._failure(
                req,
                runtime,
                kind=kind,
                name=name,
                rule="Unspecified",
                details=(
                    f"Unspecified header {_header_as_sent(name)} is not allowed."
                    if kind == "header"
                    else f"Unspecified {kind} parameter {name} is not allowed."
                ),
                action=self._action_for(kind=kind, name=name, specified=False, group_action=unspecified_action),
            )
            if outcome is not None:
                return outcome
        return None

    @staticmethod
    def _values_for_kind(req: PolicyRequest, kind: str, name: str) -> list[str]:
        sources = {
            "header": req.headers,
            "query": req.query,
            "path": req.variables.get("_matched_parameters", {}),
        }
        return _parameter_values(sources[kind], name)

    def _validate_parameter(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        kind: str,
        parameter: Any,
        values: list[str],
        specified_action: str | None,
    ) -> ResponseSpec | None:
        action = self._action_for(
            kind=kind,
            name=parameter.name,
            specified=True,
            group_action=specified_action,
        )
        if not values:
            return None
        schema, resolution = _parameter_schema(req, runtime, parameter)
        if resolution is not None and resolution.schema is None:
            return self._failure(
                req,
                runtime,
                kind=kind,
                name="",
                rule=resolution.error_rule or "",
                details=resolution.error_details or "API's schema cannot be resolved.",
                action=action,
                error_type="ApiSchema" if resolution.error_rule is None else None,
                public_message=_INTERNAL_ERROR_PUBLIC_MESSAGE,
            )
        if schema is None:
            return None
        if len(values) > 1 and schema.get("type") != "array":
            return self._failure(
                req,
                runtime,
                kind=kind,
                name=parameter.name,
                rule="IncorrectMessage",
                details=f"Request cannot contain multiple values for the {kind} parameter {parameter.name}.",
                action=action,
            )
        if getattr(parameter, "values", None):
            schema = {**schema, "enum": _typed_parameter_enum(parameter.values, schema)}
        value = values if schema.get("type") == "array" else values[0]
        return self._validate_parameter_value(req, runtime, kind, parameter.name, value, schema, action)

    def _validate_parameter_value(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        kind: str,
        name: str,
        value: str | list[str],
        schema: dict[str, Any],
        action: str,
    ) -> ResponseSpec | None:
        try:
            coerced = _coerce_parameter_value(value, schema)
        except (TypeError, ValueError) as exc:
            details = f"Value of the {kind} parameter {name} cannot be parsed according to the definition. {exc}"
            return self._failure(
                req,
                runtime,
                kind=kind,
                name=name,
                rule="IncorrectMessage",
                details=details,
                action=action,
                public_message=details.replace("cannot be parsed", "couldn't be parsed"),
            )
        error = _first_schema_error(schema, coerced)
        if error is None:
            return None
        details = (
            f"Value of the {kind} parameter {name} does not conform to the definition.{_validation_message(error)}"
        )
        return self._failure(
            req,
            runtime,
            kind=kind,
            name=name,
            rule="IncorrectMessage",
            details=details,
            action=action,
            public_message=f"The value of the {kind} parameter {name} does not conform to the definition."
            f"{_validation_message(error)}",
        )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Check headers, query, and path parameters against the operation contract."""
        operation = _operation_request_metadata(req, runtime)
        request_meta = getattr(operation, "request", None)
        checks = (
            # A live gateway reports an unspecified query parameter before an unspecified header.
            (
                "query",
                list(getattr(request_meta, "query_parameters", []) or []),
                set(req.query),
                lambda name: name,
                self.query_specified_action,
                self.query_unspecified_action,
            ),
            (
                "header",
                list(getattr(request_meta, "headers", []) or []),
                {name.casefold() for name in req.headers},
                str.casefold,
                self.headers_specified_action,
                self.headers_unspecified_action,
            ),
            (
                "path",
                list(getattr(operation, "template_parameters", []) or []),
                set((req.variables.get("_matched_parameters") or {}).keys()),
                lambda name: name,
                self.path_specified_action,
                None,
            ),
        )
        for kind, declared, present, normalise, specified_action, unspecified_action in checks:
            outcome = self._check_kind(
                req,
                runtime,
                kind=kind,
                declared=declared,
                present=present,
                normalise=normalise,
                specified_action=specified_action,
                unspecified_action=unspecified_action,
            )
            if outcome is not None:
                return outcome
        return None

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        action: str,
        name: str,
        error_type: str,
        validation_rule: str,
        details: str,
        public_message: str | None = None,
    ) -> ResponseSpec | None:
        _record_validation_error(
            req,
            runtime,
            policy="validate-parameters",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type=error_type,
            validation_rule=validation_rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        if req.in_outbound:
            return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)
        return _json_error_response(400, public_message or details)


@dataclass(frozen=True)
class ValidateStatusCode(PolicyNode):
    unspecified_status_code_action: str
    errors_variable_name: str | None = None
    status_codes: tuple[tuple[int, str], ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        status = req.response_status_code
        if status is None:
            return None
        # A status declared for the operation is valid; the per-code override
        # "doesn't take effect" for it.
        # https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
        operation = _operation_request_metadata(req, runtime)
        declared = {resp.status_code for resp in getattr(operation, "responses", []) or []}
        if status in declared or "default" in declared:
            _record_step(runtime, "validate-status-code", {"status_code": status, "declared": True})
            return None
        action = dict(self.status_codes).get(status, self.unspecified_status_code_action)
        if action == "ignore":
            return None
        details = f"Response status code {status} is not allowed."
        _record_validation_error(
            req,
            runtime,
            policy="validate-status-code",
            errors_variable_name=self.errors_variable_name,
            name=str(status),
            error_type="StatusCode",
            validation_rule="Unspecified",
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        # prevent in outbound answers 502 and never leaks the backend response.
        return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)


@dataclass(frozen=True)
class ValidateHeaders(PolicyNode):
    specified_header_action: str
    unspecified_header_action: str
    errors_variable_name: str | None = None
    overrides: tuple[tuple[str, str], ...] = ()

    def _action_for(self, name: str, *, specified: bool) -> str:
        normalised = name.casefold()
        for override_name, action in self.overrides:
            if override_name == normalised:
                return action
        return self.specified_header_action if specified else self.unspecified_header_action

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        name: str,
        action: str,
        rule: str,
        details: str,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        _record_validation_error(
            req,
            runtime,
            policy="validate-headers",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type="ResponseHeader",
            validation_rule=rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)

    def _validate_value(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        header: Any,
        values: list[str],
        action: str,
    ) -> ResponseSpec | None:
        if len(values) > 1:
            return self._fail(
                req,
                runtime,
                name=header.name,
                action=action,
                rule="IncorrectMessage",
                details=f"Response cannot contain multiple values for the header {header.name}.",
            )
        schema, resolution = _parameter_schema(req, runtime, header)
        if resolution is not None and resolution.schema is None:
            return self._fail(
                req,
                runtime,
                name="",
                action=action,
                rule=resolution.error_rule or "ValidationError",
                details=resolution.error_details or "API's schema cannot be resolved.",
            )
        if schema is None or not values:
            return None
        if getattr(header, "values", None):
            schema = {**schema, "enum": _typed_parameter_enum(header.values, schema)}
        try:
            coerced = _coerce_parameter_value(values[0], schema)
        except (TypeError, ValueError) as exc:
            return self._fail(
                req,
                runtime,
                name=header.name,
                action=action,
                rule="IncorrectMessage",
                details=f"Value of the header {header.name} couldn't be parsed according to the definition. {exc}",
            )
        error = _first_schema_error(schema, coerced)
        if error is None:
            return None
        return self._fail(
            req,
            runtime,
            name=header.name,
            action=action,
            rule="IncorrectMessage",
            details=(
                f"Value of the header {header.name} does not conform to the definition.{_validation_message(error)}"
            ),
        )

    def _check_declared_headers(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        declared: list[Any],
        headers: Any,
    ) -> ResponseSpec | None:
        present_names = {name.casefold() for name in headers}
        for header in declared:
            if header.required and header.name.casefold() not in present_names:
                outcome = self._fail(
                    req,
                    runtime,
                    name=header.name,
                    action=self._action_for(header.name, specified=True),
                    rule="Required",
                    details=f"Required response header {header.name} is missing.",
                )
                if outcome is not None:
                    return outcome
            if header.name.casefold() in present_names:
                outcome = self._validate_value(
                    req,
                    runtime,
                    header,
                    _parameter_values(headers, header.name),
                    self._action_for(header.name, specified=True),
                )
                if outcome is not None:
                    return outcome
        return None

    def _check_unspecified_headers(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        headers: Any,
        declared_names: set[str],
    ) -> ResponseSpec | None:
        for name in headers:  # in the order received, as a live gateway reports the first
            if name.casefold() in declared_names:
                continue
            outcome = self._fail(
                req,
                runtime,
                name=name,
                action=self._action_for(name, specified=False),
                rule="Unspecified",
                details=f"Unspecified header {_header_as_sent(name)} is not allowed.",
            )
            if outcome is not None:
                return outcome
        return None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if not req.in_outbound:
            return None
        operation = _operation_request_metadata(req, runtime)
        response = _declared_response(operation, req.response_status_code)
        declared = list(getattr(response, "headers", []) or [])
        declared_names = {header.name.casefold() for header in declared}
        headers = req.response_headers or {}
        declared_outcome = self._check_declared_headers(req, runtime, declared, headers)
        if declared_outcome is not None:
            return declared_outcome
        return self._check_unspecified_headers(req, runtime, headers, declared_names)


@dataclass(frozen=True)
class CacheLookup(PolicyNode):
    vary_by_headers: list[str] = field(default_factory=list)
    vary_by_query_parameters: list[str] = field(default_factory=list)
    vary_by_developer: str = "false"
    vary_by_developer_groups: str = "false"
    downstream_caching_type: str = "none"
    must_revalidate: str = "true"
    allow_private_response_caching: str = "false"
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        req.variables["_policy_response_cache_active"] = True
        # Learn specifies GET-only lookup but is silent on GET request bodies;
        # the local adaptation checks the method and does not add body filtering.
        if req.method.upper() != "GET":
            _record_step(runtime, "cache-lookup", {"status": "skipped", "reason": "method_not_get"})
            return None
        allow_private = _policy_bool(self.allow_private_response_caching, req, runtime, default=False)
        request_headers = _request_headers(req)
        if request_headers.get("authorization") and not allow_private:
            _record_step(runtime, "cache-lookup", {"status": "skipped", "reason": "private_response_caching_disabled"})
            return None
        vary_by_developer = _policy_bool(self.vary_by_developer, req, runtime, default=False)
        vary_by_developer_groups = _policy_bool(self.vary_by_developer_groups, req, runtime, default=False)
        downstream_caching_type = _normalize_downstream_caching_type(
            render_policy_value(self.downstream_caching_type or "none", req, runtime)
        )
        must_revalidate = _policy_bool(self.must_revalidate, req, runtime, default=True)
        cache_key = _build_response_cache_key(
            req,
            vary_by_headers=[item.lower() for item in self.vary_by_headers],
            vary_by_query_parameters=self.vary_by_query_parameters,
            vary_by_developer=vary_by_developer,
            vary_by_developer_groups=vary_by_developer_groups,
        )
        req.variables["_policy_response_cache_context"] = ResponseCachePolicyContext(
            cache_key=cache_key,
            downstream_caching_type=downstream_caching_type,
            must_revalidate=must_revalidate,
            allow_private_response_caching=allow_private,
        )
        entry = runtime.response_cache.get(cache_key)
        if isinstance(entry, ResponseCacheEntry):
            if entry.expires_at <= _policy_now(runtime):
                runtime.response_cache.pop(cache_key, None)
            else:
                headers = dict(entry.headers)
                _apply_downstream_cache_headers(
                    headers,
                    downstream_caching_type=downstream_caching_type,
                    must_revalidate=must_revalidate,
                )
                _record_step(runtime, "cache-lookup", {"status": "hit", "adapted": adapted, "cache_key": cache_key})
                return ResponseSpec(
                    status_code=entry.status_code,
                    headers=headers,
                    body=entry.body,
                    media_type=entry.media_type,
                )
        _record_step(runtime, "cache-lookup", {"status": "miss", "adapted": adapted, "cache_key": cache_key})
        return None


@dataclass(frozen=True)
class CacheStore(PolicyNode):
    duration: str
    cache_response: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        context = req.variables.get("_policy_response_cache_context")
        if not isinstance(context, ResponseCachePolicyContext):
            return None
        if req.method.upper() != "GET":
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "method_not_get"})
            return None
        should_store = (
            _policy_bool(self.cache_response, req, runtime, default=False)
            if self.cache_response is not None
            else req.response_status_code == 200
        )
        if not should_store:
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "response_not_cacheable"})
            return None
        ttl = max(0, _policy_int(self.duration, req, runtime, default=0))
        if ttl <= 0:
            _record_step(runtime, "cache-store", {"status": "skipped", "reason": "non_positive_ttl"})
            return None
        headers = dict(_response_header_target(req))
        _apply_downstream_cache_headers(
            headers,
            downstream_caching_type=context.downstream_caching_type,
            must_revalidate=context.must_revalidate,
        )
        runtime.response_cache[context.cache_key] = ResponseCacheEntry(
            expires_at=_policy_now(runtime) + ttl,
            status_code=req.response_status_code or 200,
            headers=headers,
            body=req.response_body,
            media_type=req.response_media_type,
        )
        _record_step(runtime, "cache-store", {"status": "stored", "cache_key": context.cache_key, "ttl_seconds": ttl})
        return None


@dataclass(frozen=True)
class CacheLookupValue(PolicyNode):
    key: str
    variable_name: str
    default_value: str | None = None
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        now = _policy_now(runtime)
        entry = _cleanup_value_cache(runtime.value_cache, key, now)
        if entry is not None:
            req.variables[self.variable_name] = entry.value
            _record_variable_write(runtime, self.variable_name, entry.value, "cache-lookup-value")
            _record_step(runtime, "cache-lookup-value", {"status": "hit", "cache_key": key, "adapted": adapted})
            return None
        if self.default_value is not None:
            value = evaluate_policy_value(self.default_value, req, runtime)
            req.variables[self.variable_name] = value
            _record_variable_write(runtime, self.variable_name, value, "cache-lookup-value-default")
        _record_step(runtime, "cache-lookup-value", {"status": "miss", "cache_key": key, "adapted": adapted})
        return None


@dataclass(frozen=True)
class CacheStoreValue(PolicyNode):
    key: str
    value: str
    duration: str
    caching_type: str = "prefer-external"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        value = evaluate_policy_value(self.value, req, runtime)
        ttl = max(0, _policy_int(self.duration, req, runtime, default=0))
        # APIM stores this value asynchronously; the local in-memory adaptation
        # writes it synchronously and deliberately does not emulate latency.
        runtime.value_cache[key] = ValueCacheEntry(expires_at=_policy_now(runtime) + ttl, value=value)
        _record_step(
            runtime, "cache-store-value", {"status": "stored", "cache_key": key, "ttl_seconds": ttl, "adapted": adapted}
        )
        return None


@dataclass(frozen=True)
class CacheRemoveValue(PolicyNode):
    key: str
    caching_type: str = "prefer-external"
    fail_on_cache_removal_error: str = "false"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if runtime is None:
            return None
        _, adapted = _normalize_cache_caching_type(self.caching_type)
        key = render_policy_value(self.key, req, runtime)
        fail_on_error = _policy_bool(self.fail_on_cache_removal_error, req, runtime, default=False)
        try:
            removed = runtime.value_cache.pop(key, None) is not None
        except Exception:
            # The local dictionary has no removal failure path in normal use.
            if fail_on_error:
                raise
            _record_step(
                runtime,
                "cache-remove-value",
                {"status": "ignored-removal-error", "cache_key": key, "adapted": adapted},
            )
            return None
        _record_step(
            runtime,
            "cache-remove-value",
            {"status": "removed" if removed else "miss", "cache_key": key, "adapted": adapted},
        )
        return None


@dataclass(frozen=True)
class RequiredClaim:
    name: str
    values: list[str]
    match: str = "all"
    separator: str | None = None


@dataclass(frozen=True)
class IssuerSigningKey:
    """A signing key supplied directly by the validate-jwt policy."""

    key_id: str | None
    key: Any


class _JwtValidationError(Exception):
    """A refusal: `detail` is LastError.Message, `public` the default text for the caller."""

    def __init__(self, reason: str, detail: str, public: str | None = None):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.public = public or detail


def _dotnet_time(moment: datetime) -> str:
    """A UTC time as .NET's invariant culture writes it: 12/5/2026 4:55:50 PM."""
    hour = moment.hour % 12 or 12
    half = "AM" if moment.hour < 12 else "PM"
    return f"{moment.month}/{moment.day}/{moment.year} {hour}:{moment.minute:02d}:{moment.second:02d} {half}"


def _unverified_claims(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, options={"verify_signature": False})
    except InvalidTokenError:
        return {}


# LastError.Message as a live gateway gave it (tests/fixtures/azure_capture/traces.jsonl):
# the text of the Microsoft.IdentityModel exception.
_JWT_TOKEN_TYPE = "System.IdentityModel.Tokens.Jwt.JwtSecurityToken"


def _expired_token_error(token: str) -> _JwtValidationError:
    expires = datetime.fromtimestamp(float(_unverified_claims(token).get("exp") or 0), UTC)
    detail = (
        f"IDX10223: Lifetime validation failed. The token is expired. ValidTo (UTC): '{_dotnet_time(expires)}', "
        f"Current time (UTC): '{_dotnet_time(datetime.now(UTC))}'."
    )
    return _JwtValidationError("TokenExpired", detail, "Token expired")


def _token_error(exc: InvalidTokenError) -> _JwtValidationError:
    if isinstance(exc, MissingRequiredClaimError) and exc.claim == "exp":
        detail = (
            "IDX10225: Lifetime validation failed. The token is missing an Expiration Time. "
            f"Tokentype: '{_JWT_TOKEN_TYPE}'."
        )
        return _JwtValidationError("TokenNoExpiration", detail, str(exc))
    return _JwtValidationError("JwtInvalid", str(exc))


def _key_not_found_error(keys: list[Any]) -> _JwtValidationError:
    """A token without a kid whose signature no key verified."""
    tried = ""
    if len(keys) == 1 and isinstance(keys[0], bytes):
        encoded = base64.urlsafe_b64encode(keys[0]).rstrip(b"=").decode()
        thumbprint = hashlib.sha256(f'{{"k":"{encoded}","kty":"oct"}}'.encode()).digest()
        internal_id = base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode()
        tried = (
            f" Keys tried: 'Microsoft.IdentityModel.Tokens.SymmetricSecurityKey, KeyId: '', InternalId: '{internal_id}'.'.\n"
            "Number of keys in TokenValidationParameters: '1'. \nNumber of keys in Configuration: '0'.\n"
            f"Exceptions caught:\n ''.\ntoken: 'hidden'{_JWT_TOKEN_TYPE}' is hidden. For more details, see "
            "https://aka.ms/IdentityModel/SecurityArtifactLogging.]'. See https://aka.ms/IDX10503 for details."
        )
    detail = f"IDX10517: Signature validation failed. The token's kid is missing.{tried}"
    return _JwtValidationError("TokenSignatureKeyNotFound", detail, "Signature validation failed")


_SUPPORTED_JWT_ALGORITHMS = frozenset({"HS256", "HS384", "HS512", "PS256", "RS256", "RS512", "ES256"})
# The Learn error table gives exact text for a missing token, but describes most
# other defaults as library detail plus "Access denied."; keep those defaults
# stable while exposing the library detail through LastError.
_DEFAULT_JWT_FAILURE_MESSAGES = {
    "TokenNotPresent": "JWT not present.",
    "TokenSignatureInvalid": "Signature validation failed. Access denied.",
    "TokenInvalidAudience": "Invalid audience. Access denied.",
    "TokenInvalidIssuer": "Invalid issuer. Access denied.",
    "TokenExpired": "Token expired. Access denied.",
    "TokenSignatureKeyNotFound": "Signature key was not resolved by id. Access denied.",
    "TokenClaimNotFound": "JWT is missing the following claims: Access denied.",
    "TokenClaimValueMismatch": "Claim value is not allowed. Access denied.",
    "JwtInvalid": "JWT validation failed",
}


def _jwk_to_key(jwk: dict[str, Any]) -> Any:
    """Turn a JWKS member into the matching PyJWT key type."""
    try:
        key_type = jwk.get("kty")
        if key_type == "RSA":
            return RSAAlgorithm.from_jwk(json.dumps(jwk))
        if key_type == "EC":
            return ECAlgorithm.from_jwk(json.dumps(jwk))
        if key_type == "oct":
            return HMACAlgorithm.from_jwk(json.dumps(jwk))
    except (InvalidTokenError, ValueError) as exc:
        raise _JwtValidationError("JwtInvalid", "Invalid signing key") from exc
    raise _JwtValidationError("JwtInvalid", "Unsupported signing key type")


def _decode_signed_token(
    token: str,
    key: Any,
    algorithm: str,
    *,
    require_expiration: bool,
    leeway: int,
) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            key,
            algorithms=[algorithm],
            options={
                "verify_aud": False,
                "verify_iss": False,
                "require": ["exp"] if require_expiration else [],
            },
            leeway=leeway,
        )
    except ExpiredSignatureError as exc:
        raise _expired_token_error(token) from exc
    except ImmatureSignatureError as exc:
        raise _JwtValidationError("JwtInvalid", "Token is not yet valid") from exc
    except InvalidSignatureError as exc:
        raise _JwtValidationError("TokenSignatureInvalid", "Signature validation failed") from exc
    except InvalidTokenError as exc:
        raise _token_error(exc) from exc


def _decode_unsigned_token(token: str, *, require_expiration: bool, leeway: int) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_aud": False,
                "verify_iss": False,
                "verify_exp": True,
                "verify_nbf": True,
                "require": ["exp"] if require_expiration else [],
            },
            algorithms=["none"],
            leeway=leeway,
        )
    except ExpiredSignatureError as exc:
        raise _expired_token_error(token) from exc
    except ImmatureSignatureError as exc:
        raise _JwtValidationError("JwtInvalid", "Token is not yet valid") from exc
    except InvalidTokenError as exc:
        raise _token_error(exc) from exc


@dataclass(frozen=True)
class ValidateJwt(PolicyNode):
    header_name: str | None
    query_parameter_name: str | None
    token_value: str | None
    failed_validation_httpcode: str | int = "401"
    failed_validation_error_message: str | None = None
    require_scheme: str | None = None
    require_expiration_time: str | bool = True
    require_signed_tokens: str | bool = True
    clock_skew: str | int = 0
    output_token_variable_name: str | None = None
    openid_config_urls: list[str] = field(default_factory=list)
    issuer_signing_keys: list[IssuerSigningKey] = field(default_factory=list)
    issuers: list[str] = field(default_factory=list)
    audiences: list[str] = field(default_factory=list)
    required_claims: list[RequiredClaim] = field(default_factory=list)

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("validate-jwt must be executed through apply_async")

    def _extract_token(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str | None:
        """Find the bearer token, wherever the policy says it lives.

        A named header wins, then a named query parameter, then an explicit
        token expression. When a scheme is required on Authorization, a value
        without that exact prefix counts as no token at all.
        """
        header_name = render_policy_value(self.header_name or "", req, runtime) if self.header_name else None
        if header_name:
            header_value = req.headers.get(header_name.lower())
            if header_value is None:
                return None
            if self.require_scheme and header_name.lower() == "authorization":
                expected_prefix = f"{render_policy_value(self.require_scheme, req, runtime)} "
                if not header_value.startswith(expected_prefix):
                    return None
                return header_value[len(expected_prefix) :].strip()
            return header_value.strip()

        query_name = (
            render_policy_value(self.query_parameter_name or "", req, runtime) if self.query_parameter_name else None
        )
        if query_name:
            return req.query.get(query_name)

        return render_policy_value(self.token_value or "", req, runtime) if self.token_value else None

    def _publish_claims(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, claims: dict[str, Any], token: str
    ) -> None:
        """Expose the validated claims to later policy and to route authorization."""
        req.variables["_last_jwt_claims"] = claims
        _record_variable_write(runtime, "_last_jwt_claims", claims, "validate-jwt")
        if self.output_token_variable_name:
            jwt_value = JwtValue(claims, token)
            req.variables[self.output_token_variable_name] = jwt_value
            _record_variable_write(runtime, self.output_token_variable_name, jwt_value, "validate-jwt")
        _record_jwt_validation(
            runtime,
            {
                "status": "valid",
                "issuer": claims.get("iss"),
                "audience": claims.get("aud"),
                "output_variable": self.output_token_variable_name,
            },
        )

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Validate a JWT and publish its claims, or refuse the call."""
        token = self._extract_token(req, runtime)
        if not token:
            return self._failure(req, runtime, "TokenNotPresent", "JWT not present.")

        if runtime is None or runtime.http_client is None:
            raise HTTPException(status_code=500, detail="validate-jwt requires an HTTP client")

        try:
            claims = await self._decode_token(token, req, runtime)
            self._validate_claims(claims, req, runtime)
        except _JwtValidationError as exc:
            _record_jwt_validation(runtime, {"status": "invalid", "detail": exc.detail, "reason": exc.reason})
            return self._failure(req, runtime, exc.reason, exc.detail, exc.public)
        except HTTPException as exc:
            _record_jwt_validation(runtime, {"status": "invalid", "detail": exc.detail})
            req.variables["_policy_error_detail"] = str(exc.detail)
            return ResponseSpec(
                status_code=_policy_int(self.failed_validation_httpcode, req, runtime, default=401),
                headers={"content-type": "text/plain"},
                body=self._failure_message(req, runtime, "JwtInvalid", str(exc.detail)).encode("utf-8"),
            )

        self._publish_claims(req, runtime, claims=claims, token=token)
        return None

    def _failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str, public: str | None = None
    ) -> ResponseSpec:
        _record_jwt_validation(runtime, {"status": "invalid", "detail": detail, "reason": reason})
        req.variables["_policy_error_detail"] = detail
        req.variables["_policy_error_reason"] = reason
        # A live gateway wraps the message in its error envelope (observed 2026-12-04).
        return _json_error_response(
            _policy_int(self.failed_validation_httpcode, req, runtime, default=401),
            self._failure_message(req, runtime, reason, public or detail),
        )

    def _failure_message(self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str) -> str:
        if self.failed_validation_error_message is not None:
            return render_policy_value(self.failed_validation_error_message, req, runtime)
        if reason in {
            "TokenClaimNotFound",
            "TokenClaimValueMismatch",
            "JwtInvalid",
            "Invalid JWT.",
            "TokenNoExpiration",
        }:
            return detail
        return _DEFAULT_JWT_FAILURE_MESSAGES.get(reason, detail)

    def _decode_settings(self, req: PolicyRequest, runtime: PolicyRuntime) -> tuple[bool, int, bool]:
        require_signed = _policy_bool(self.require_signed_tokens, req, runtime, default=True)
        clock_skew = _nonnegative_policy_int(
            str(self.clock_skew), req, runtime, name="validate-jwt clock-skew", default=0
        )
        require_expiration = _policy_bool(self.require_expiration_time, req, runtime, default=True)
        return require_signed, clock_skew, require_expiration

    def _openid_config_urls(self, req: PolicyRequest, runtime: PolicyRuntime) -> list[str]:
        return [render_policy_value(url, req, runtime) for url in self.openid_config_urls]

    async def _candidate_signing_keys(
        self,
        kid: str | None,
        req: PolicyRequest,
        runtime: PolicyRuntime,
    ) -> list[tuple[Any, dict[str, Any] | None]]:
        if self.issuer_signing_keys:
            matching = [item for item in self.issuer_signing_keys if item.key_id == kid]
            keys = matching or self.issuer_signing_keys
            return [(item.key, None) for item in keys]

        urls = self._openid_config_urls(req, runtime)
        if not urls:
            raise HTTPException(status_code=500, detail="validate-jwt requires at least one openid-config url")
        candidates: list[tuple[Any, dict[str, Any] | None]] = []
        for url in urls:
            metadata, jwks = await _load_openid_configuration(url, runtime)
            keys = [item for item in jwks.get("keys") or [] if isinstance(item, dict)]
            if kid:
                keys = [item for item in keys if item.get("kid") == kid] or keys
            candidates.extend((_jwk_to_key(item), metadata) for item in keys)
        return candidates

    @staticmethod
    def _decode_candidates(
        token: str,
        algorithm: str,
        candidates: list[tuple[Any, dict[str, Any] | None]],
        *,
        require_expiration: bool,
        leeway: int,
        has_explicit_issuers: bool,
        kid: str | None = None,
    ) -> dict[str, Any]:
        if not candidates:
            raise _JwtValidationError("TokenSignatureKeyNotFound", "No signing key matched the token")
        last_error: _JwtValidationError | None = None
        for key, metadata in candidates:
            try:
                claims = _decode_signed_token(
                    token, key, algorithm, require_expiration=require_expiration, leeway=leeway
                )
                if not has_explicit_issuers and metadata and metadata.get("issuer"):
                    claims["_metadata_issuer"] = metadata.get("issuer")
                return claims
            except _JwtValidationError as exc:
                last_error = exc
        if last_error is not None and last_error.reason == "TokenSignatureInvalid" and not kid:
            raise _key_not_found_error([key for key, _metadata in candidates])
        raise last_error or _JwtValidationError("JwtInvalid", "JWT validation failed")

    async def _decode_token(
        self,
        token: str,
        req: PolicyRequest,
        runtime: PolicyRuntime,
    ) -> dict[str, Any]:
        try:
            unverified = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            detail = "IDX12741: JWT must have three segments (JWS) or five segments (JWE)."
            raise _JwtValidationError("Invalid JWT.", detail, str(exc)) from exc

        algorithm = unverified.get("alg")
        require_signed, clock_skew, require_expiration = self._decode_settings(req, runtime)
        if algorithm == "none":
            if require_signed:
                raise _JwtValidationError("TokenSignatureInvalid", "Unsigned tokens are not allowed")
            return _decode_unsigned_token(token, require_expiration=require_expiration, leeway=clock_skew)
        if algorithm not in _SUPPORTED_JWT_ALGORITHMS:
            raise _JwtValidationError("TokenSignatureInvalid", f"Unsupported JWT algorithm: {algorithm}")
        candidates = await self._candidate_signing_keys(unverified.get("kid"), req, runtime)
        return self._decode_candidates(
            token,
            algorithm,
            candidates,
            require_expiration=require_expiration,
            leeway=clock_skew,
            has_explicit_issuers=bool(self.issuers),
            kid=unverified.get("kid"),
        )

    def _check_issuer(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """The issuer must be one the policy names, or the one discovered from metadata."""
        expected = [render_policy_value(item, req, runtime) for item in self.issuers]
        if not expected and claims.get("_metadata_issuer"):
            expected = [str(claims.get("_metadata_issuer"))]
        if expected and str(claims.get("iss") or "") not in expected:
            raise _invalid_issuer_error(claims, expected)

    def _check_audience(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """`aud` may be a single value or a list; one overlap is enough."""
        expected = [render_policy_value(item, req, runtime) for item in self.audiences]
        if not expected:
            return
        actual_aud = claims.get("aud")
        if isinstance(actual_aud, list):
            audiences = [str(item) for item in actual_aud]
        else:
            audiences = [str(actual_aud)] if actual_aud else []
        if not set(expected).intersection(audiences):
            detail = (
                f"IDX10214: Audience validation failed. Audiences: '{', '.join(audiences)}'. Did not match: "
                f"validationParameters.ValidAudience: 'null' or validationParameters.ValidAudiences: '{', '.join(expected)}'."
            )
            raise _JwtValidationError("TokenInvalidAudience", detail, "Invalid audience")

    @staticmethod
    def _claim_values(actual: Any, separator: str | None) -> list[str]:
        """A claim's values, whether it is a list, a delimited string, or a scalar."""
        if isinstance(actual, list):
            return [str(item) for item in actual]
        if separator and isinstance(actual, str):
            return [item.strip() for item in actual.split(separator) if item.strip()]
        return [str(actual)]

    def _check_required_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """Each required claim must be present and match, by `any` or by `all`."""
        for claim in self.required_claims:
            actual = claims.get(claim.name)
            if actual is None:
                raise _JwtValidationError(
                    "TokenClaimNotFound", f"JWT is missing the following claims: {claim.name}. Access denied."
                )

            actual_values = set(self._claim_values(actual, claim.separator))
            expected = {render_policy_value(item, req, runtime) for item in claim.values}
            satisfied = (
                bool(expected.intersection(actual_values)) if claim.match == "any" else expected.issubset(actual_values)
            )
            if not satisfied:
                actual_text = ", ".join(sorted(actual_values))
                wanted = ",".join(render_policy_value(item, req, runtime) for item in claim.values)
                raise _JwtValidationError(
                    "TokenClaimValueMismatch",
                    f"Claim value mismatch: {claim.name}={wanted}.",
                    f"Claim {claim.name} value of {actual_text} is not allowed. Access denied.",
                )

    def _validate_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        self._check_issuer(claims, req, runtime)
        self._check_audience(claims, req, runtime)
        self._check_required_claims(claims, req, runtime)


def _invalid_issuer_error(claims: dict[str, Any], expected: list[str]) -> _JwtValidationError:
    detail = (
        f"IDX10205: Issuer validation failed. Issuer: '{claims.get('iss') or ''}'. Did not match: "
        f"validationParameters.ValidIssuer: '' or validationParameters.ValidIssuers: '{', '.join(expected)}'."
    )
    return _JwtValidationError("TokenInvalidIssuer", detail, "Invalid issuer")


ENTRA_AUTHORITY = "https://login.microsoftonline.com"


@dataclass(frozen=True)
class ValidateAzureAdToken(ValidateJwt):
    """validate-azure-ad-token: validate-jwt with Microsoft Entra discovery for one tenant.

    Keys come from {entra_authority}/{tenant-id}/v2.0. With the default Entra
    authority, v1 (sts.windows.net) and v2 issuers for the tenant are accepted;
    with a local authority the discovered issuer is the only one accepted.
    """

    tenant_id: str = ""
    client_application_ids: list[str] = field(default_factory=list)

    def _authority(self, runtime: PolicyRuntime | None) -> str:
        configured = runtime.gateway_config.entra_authority if runtime and runtime.gateway_config else ""
        return (configured or ENTRA_AUTHORITY).rstrip("/")

    def _tenant(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        tenant = render_policy_value(self.tenant_id, req, runtime).strip()
        if not tenant:
            raise HTTPException(status_code=500, detail="validate-azure-ad-token requires tenant-id")
        return tenant

    def _failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str, public: str | None = None
    ) -> ResponseSpec:
        if reason == "TokenNotPresent":
            detail = "Azure AD JWT not present"
        return super()._failure(req, runtime, reason, detail, public)

    def _failure_message(self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str) -> str:
        # A live gateway names Azure AD and, unlike validate-jwt, ends without a full stop (observed 2026-12-04).
        if reason == "TokenNotPresent" and self.failed_validation_error_message is None:
            return "Azure AD JWT not present"
        return super()._failure_message(req, runtime, reason, detail)

    def _openid_config_urls(self, req: PolicyRequest, runtime: PolicyRuntime) -> list[str]:
        return [f"{self._authority(runtime)}/{self._tenant(req, runtime)}/v2.0/.well-known/openid-configuration"]

    def _check_issuer(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        expected = {str(claims.get("_metadata_issuer") or "")} - {""}
        if self._authority(runtime) == ENTRA_AUTHORITY:
            tenant = self._tenant(req, runtime)
            expected |= {f"https://sts.windows.net/{tenant}/", f"{ENTRA_AUTHORITY}/{tenant}/v2.0"}
        if str(claims.get("iss") or "") not in expected:
            raise _invalid_issuer_error(claims, sorted(expected))

    def _validate_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        super()._validate_claims(claims, req, runtime)
        if not self.client_application_ids:
            return
        allowed = {render_policy_value(item, req, runtime) for item in self.client_application_ids}
        # v2 tokens name the calling application in azp, v1 tokens in appid.
        caller = str(claims.get("azp") or claims.get("appid") or "")
        if caller not in allowed:
            raise _JwtValidationError(
                "TokenClaimValueMismatch", f"Client application {caller or '(none)'} is not allowed. Access denied."
            )


@dataclass(frozen=True)
class SetBackendService(PolicyNode):
    base_url: str | None = None
    backend_id: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resolved_backend_id = render_policy_value(self.backend_id or "", req, runtime) if self.backend_id else None
        resolved_base_url = render_policy_value(self.base_url or "", req, runtime) if self.base_url else None

        if resolved_backend_id:
            req.variables["selected_backend_id"] = resolved_backend_id
            if runtime and runtime.gateway_config:
                gateway_config = runtime.gateway_config
                backend = gateway_config.backends.get(resolved_backend_id)
                # A workspace backend is invisible outside its workspace, which
                # also covers backend IDs chosen by a policy expression.
                if backend is None or not backend_visible_to_api(
                    gateway_config, resolved_backend_id, str(req.variables.get("api_id") or "") or None
                ):
                    raise HTTPException(status_code=500, detail=f"Unknown backend: {resolved_backend_id}")
                req.variables["selected_backend_url"] = backend.url
            if runtime and runtime.trace is not None:
                runtime.trace.selected_backend = {"backend_id": resolved_backend_id}
            _record_step(runtime, "set-backend-service", {"backend_id": resolved_backend_id})
            return None

        if not resolved_base_url:
            raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
        previous = str(req.variables.get("selected_backend_url") or req.variables.get("_api_service_url") or "")
        req.variables["selected_backend_url"] = resolved_base_url
        if previous:
            api_path = "/" + str((req.variables.get("_expression_api") or {}).get("Path") or "").strip("/")
            operation_path = req.path.removeprefix(api_path) if api_path != "/" else req.path
            changed = trace_entries.backend_url_changed(previous, resolved_base_url, resolved_base_url + operation_path)
            _record_entry(runtime, req, "set-backend-service", changed)
        if runtime and runtime.trace is not None:
            runtime.trace.selected_backend = {"base_url": resolved_base_url}
        _record_step(runtime, "set-backend-service", {"base_url": resolved_base_url})
        return None


@dataclass(frozen=True)
class ForwardRequest(PolicyNode):
    """Configure the backend forward operation for this policy request."""

    timeout: str | None = None
    timeout_ms: str | None = None
    follow_redirects: str | None = None
    buffer_request_body: str | None = None
    buffer_response: str | None = None
    fail_on_error_status_code: str | None = None
    http_version: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.timeout_ms is not None:
            timeout_seconds = _policy_float(self.timeout_ms, req, runtime) / 1000
        else:
            timeout_seconds = _policy_float(self.timeout, req, runtime, default=300.0)
        if timeout_seconds < 0:
            raise HTTPException(status_code=500, detail="forward-request timeout must be non-negative")

        http_version = render_policy_value(self.http_version or "1", req, runtime).strip().lower()
        if http_version not in {"1", "2", "2or1"}:
            raise HTTPException(status_code=500, detail=f"Unsupported forward-request http-version: {http_version}")

        req.variables["_forward_request_timeout_seconds"] = timeout_seconds
        req.variables["_forward_request_follow_redirects"] = _policy_bool(
            self.follow_redirects, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_request_body"] = _policy_bool(
            self.buffer_request_body, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_response"] = _policy_bool(
            self.buffer_response, req, runtime, default=True
        )
        req.variables["_forward_request_fail_on_error_status_code"] = _policy_bool(
            self.fail_on_error_status_code, req, runtime, default=False
        )
        req.variables["_forward_request_http_version"] = http_version
        req.variables["_forward_request_present"] = True
        _record_step(
            runtime,
            "forward-request",
            {
                "timeout_seconds": timeout_seconds,
                "follow_redirects": req.variables["_forward_request_follow_redirects"],
                "buffer_request_body": req.variables["_forward_request_buffer_request_body"],
                "buffer_response": req.variables["_forward_request_buffer_response"],
                "fail_on_error_status_code": req.variables["_forward_request_fail_on_error_status_code"],
                "http_version": http_version,
            },
        )
        return None


@dataclass(frozen=True)
class SendRequest(PolicyNode):
    mode: str
    response_variable_name: str
    timeout: str | None = None
    ignore_error: bool = False
    url: str | None = None
    method: str | None = None
    headers: list[SetHeader] = field(default_factory=list)
    body: str | None = None
    authentication_certificate_thumbprint: str | None = None
    authentication_managed_identity_resource: str | None = None
    authentication_managed_identity_client_id: str | None = None
    authentication_managed_identity_output_token_variable_name: str | None = None
    authentication_managed_identity_ignore_error: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("send-request must be executed through apply_async")

    def _build_callout_request(
        self, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> tuple[str, str, PolicyRequest]:
        """Assemble the outbound call: its URL, method, headers and body.

        `mode="copy"` starts from the inbound request; anything else starts from
        an empty GET. Either way the policy's own set-header and set-body nodes
        are applied on top.
        """
        mode = (render_policy_value(self.mode, req, runtime) or "new").lower()
        if mode not in {"new", "copy"}:
            raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
        copying = mode == "copy"

        url = str(req.variables.get("original_request_url") or "") if copying else ""
        if self.url is not None:
            url = render_policy_value(self.url, req, runtime)
        if not url:
            raise HTTPException(status_code=500, detail="send-request requires set-url")

        method = req.method if copying else "GET"
        if self.method is not None:
            method = render_policy_value(self.method, req, runtime).upper()

        temp_req = PolicyRequest(
            method=req.method,
            path=req.path,
            query=dict(req.query),
            headers=dict(req.headers) if copying else {},
            variables={
                key: value for key, value in req.variables.items() if not key.startswith("_authentication_certificate_")
            },
            body=req.body if copying and not req.in_outbound else b"",
            section=req.section,
        )
        expression_headers = temp_req.variables.get("_request_headers")
        if isinstance(expression_headers, MultiValueMap):
            temp_req.variables["_request_headers"] = expression_headers.copy()
        for header in self.headers:
            header.apply(temp_req, runtime)
        if self.body is not None:
            temp_req.body = render_policy_value(self.body, req, runtime).encode("utf-8")

        self._apply_callout_authentication(temp_req, req, runtime)
        return url, method, temp_req

    def _apply_callout_authentication(
        self, temp_req: PolicyRequest, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> None:
        """Apply local adaptations for callout authentication policies."""
        if self.authentication_managed_identity_resource is not None:
            resource = render_policy_value(self.authentication_managed_identity_resource, req, runtime)
            if not resource:
                if self.authentication_managed_identity_output_token_variable_name:
                    req.variables[self.authentication_managed_identity_output_token_variable_name] = None
                if self.authentication_managed_identity_ignore_error:
                    return
                raise HTTPException(status_code=500, detail="send-request managed identity token acquisition failed")
            token = self._callout_identity_token(resource, runtime)
            if token is None:
                return
            temp_req.headers["authorization"] = f"Bearer {token}"
            if self.authentication_managed_identity_output_token_variable_name:
                req.variables[self.authentication_managed_identity_output_token_variable_name] = token
                _record_variable_write(
                    runtime,
                    self.authentication_managed_identity_output_token_variable_name,
                    token,
                    "send-request",
                )
        if self.authentication_certificate_thumbprint is not None:
            AuthenticationCertificate(thumbprint=self.authentication_certificate_thumbprint).apply(temp_req, runtime)

    def _callout_identity_token(self, resource, runtime):
        try:
            return issue_local_managed_identity_token(
                resource,
                self.authentication_managed_identity_client_id,
                config=runtime.gateway_config if runtime else None,
            )
        except HTTPException:
            if self.authentication_managed_identity_ignore_error:
                return None
            raise

    def _response_variable_name(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        name = render_policy_value(self.response_variable_name, req, runtime).strip()
        if not name:
            raise HTTPException(status_code=500, detail="send-request response-variable-name evaluated to empty")
        return name

    def _record_ignored_error(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, url: str, method: str, exc: Exception
    ) -> None:
        """Record a failed callout the policy asked to tolerate."""
        response_variable_name = self._response_variable_name(req, runtime)
        req.variables[response_variable_name] = None
        _record_variable_write(runtime, response_variable_name, None, "send-request")
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status": "ignored-error",
                "error": str(exc),
                "response_variable_name": response_variable_name,
            },
        )

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Make a side call and store its response in a policy variable."""
        if runtime is None or runtime.http_client is None:
            raise HTTPException(status_code=500, detail="send-request requires an HTTP client")

        url, method, temp_req = self._build_callout_request(req, runtime)
        timeout = float(render_policy_value(self.timeout or "60", req, runtime)) if self.timeout else 60.0

        try:
            callout_client = runtime.http_client
            if runtime.tls_client_pool is not None and runtime.gateway_config is not None:
                from app.certificate_security import selected_backend_certificate
                from app.config import BackendConfig

                backend = BackendConfig(url=url)
                certificate = selected_backend_certificate(backend, temp_req.variables, runtime.gateway_config)
                callout_client = runtime.tls_client_pool.client_for(backend, callout_client, certificate)
            response = await callout_client.request(
                method,
                url,
                headers=[
                    (key, value) for key, value in temp_req.headers.as_header_pairs() if key.lower() != "content-length"
                ],
                content=temp_req.body,
                timeout=timeout,
            )
        except httpx.RequestError as exc:
            if not self.ignore_error:
                raise PolicyConnectionError(exc, policy="send-request") from exc
            self._record_ignored_error(req, runtime, url=url, method=method, exc=exc)
            return None

        callout = CalloutResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            content=response.content,
            reason=response.reason_phrase,
        )
        response_variable_name = self._response_variable_name(req, runtime)
        req.variables[response_variable_name] = callout
        _record_variable_write(runtime, response_variable_name, callout, "send-request")
        code_name = trace_entries.status_name(response.status_code)
        if code_name:
            sent = trace_entries.request_sent(
                method=method,
                url=url,
                variable=response_variable_name,
                code_name=code_name,
                reason=response.reason_phrase,
                headers=list(response.headers.items()),
            )
            _record_entry(runtime, req, "send-request", sent)
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status_code": response.status_code,
                "response_variable_name": response_variable_name,
            },
        )
        return None


@dataclass(frozen=True)
class PolicyDocument:
    inbound: list[PolicyNode]
    backend: list[PolicyNode]
    outbound: list[PolicyNode]
    on_error: list[PolicyNode]
    sections_present: frozenset[str] = frozenset()
    named_values_resolved: bool = False
    # Where the document was authored (global, product:<id>, api:<id>,
    # operation:<api>/<op>). Subscription throttles count per scope.
    scope: str = ""


def _stringify_policy_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        # C# prints a whole double without a fraction: 1.0 is "1".
        return str(int(value))
    return str(value)


def _trace_safe_value(runtime: PolicyRuntime | None, value: Any) -> Any:
    if isinstance(value, JwtValue):
        value = {
            "type": "jwt",
            "subject": value.Subject,
            "issuer": value.Issuer,
            "audiences": value.Audiences,
            "claims": sorted(value.Claims.keys()),
        }
    elif isinstance(value, CalloutResponse):
        value = {
            "type": "response",
            "status_code": value.StatusCode,
            "reason": value.ReasonPhrase,
            "headers": dict(value.Headers),
            "body_text": value.Body.AsString(preserve_content=True)[:512],
        }
    if runtime and runtime.gateway_config:
        return mask_secret_data(value, runtime.gateway_config)
    return value


def _record_step(runtime: PolicyRuntime | None, step: str, detail: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.steps.append({"step": step, **_trace_safe_value(runtime, detail)})


def _record_variable_write(runtime: PolicyRuntime | None, name: str, value: Any, source: str) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.variable_writes.append({"name": name, "source": source, "value": _trace_safe_value(runtime, value)})


def _record_entry(runtime: PolicyRuntime | None, req: PolicyRequest, source: str, data: Any) -> None:
    """Add an entry in Azure's listTrace shape; `data` comes from a builder in app.trace_entries."""
    if runtime is None or runtime.trace is None:
        return
    safe = _trace_safe_value(runtime, data)
    runtime.trace.entries.append(trace_entries.entry(runtime.trace.started, req.section, source, safe))


def _record_expression(
    runtime: PolicyRuntime | None, req: PolicyRequest, source: str, template: str, value: Any
) -> None:
    """Record that an `@(...)` expression gave a string, as Azure does before the policy's own entry."""
    text = (template or "").strip()
    if isinstance(value, str) and text.startswith("@(") and text.endswith(")"):
        _record_entry(runtime, req, source, trace_entries.expression_evaluated(text[2:-1], value))


def _record_send_request(runtime: PolicyRuntime | None, payload: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.send_requests.append(_trace_safe_value(runtime, payload))


def _record_jwt_validation(runtime: PolicyRuntime | None, payload: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.jwt_validations.append(_trace_safe_value(runtime, payload))


def evaluate_policy_value(template: str, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> Any:
    source = template or ""
    if runtime and runtime.gateway_config and not runtime.policy_named_values_resolved:
        source = resolve_named_values_in_text(source, runtime.gateway_config)
    return evaluate_apim_expression(source, build_expression_context(req)) if is_apim_expression(source) else source


def render_policy_value(template: str, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> str:
    return _stringify_policy_value(evaluate_policy_value(template, req, runtime))


def _text_or_empty(el: Element | None) -> str:
    if el is None or el.text is None:
        return ""
    return el.text.strip()


def _policy_value_or_empty(el: Element) -> str:
    attr_value = el.attrib.get("value")
    if attr_value is not None:
        return attr_value.strip()
    value_el = el.find("value")
    if value_el is not None:
        return _text_or_empty(value_el)
    return _text_or_empty(el)


def _policy_values(el: Element) -> tuple[str, ...]:
    values = tuple(_text_or_empty(item) for item in el.findall("value"))
    return values or (_policy_value_or_empty(el),)


def _parse_exists_action(el: Element, policy_name: str) -> str:
    action = el.attrib.get("exists-action", "override").strip()
    if not is_apim_expression(action) and action.lower() not in _SET_HEADER_ACTIONS:
        # Learn lists the allowed values but not the configuration-error
        # status or message for an invalid value.
        raise HTTPException(status_code=500, detail=f"{policy_name} unsupported exists-action: {action}")
    return action


def _parse_set_header(el: Element) -> SetHeader:
    name = el.attrib.get("name")
    if not name:
        raise HTTPException(status_code=500, detail="set-header missing name")
    exists_action = _parse_exists_action(el, "set-header")
    values = _policy_values(el)
    return SetHeader(name=name.strip(), value=values[0], exists_action=exists_action, values=values)


def _parse_set_variable(el: Element) -> SetVariable:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="set-variable missing name")
    if "value" not in el.attrib:
        raise HTTPException(status_code=500, detail="set-variable requires value")
    return SetVariable(name=name, value=_policy_value_or_empty(el))


def _parse_set_query_parameter(el: Element) -> SetQueryParameter:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="set-query-parameter missing name")
    exists_action = _parse_exists_action(el, "set-query-parameter")
    values = _policy_values(el)
    return SetQueryParameter(name=name, value=values[0], exists_action=exists_action, values=values)


def _parse_set_body(el: Element) -> SetBody:
    template = el.attrib.get("template")
    if template:
        raise HTTPException(status_code=500, detail=f"set-body template {template} is unsupported")
    for attribute in ("xsi-nil", "parse-date"):
        if attribute in el.attrib:
            raise HTTPException(status_code=500, detail=f"set-body {attribute} is unsupported")
    return SetBody(value=_policy_value_or_empty(el))


def _parse_rewrite_uri(el: Element) -> RewriteUri:
    _reject_unknown_attributes(el, {"id", "template", "copy-unmatched-params"}, "rewrite-uri")
    template = el.attrib.get("template")
    if not template:
        raise HTTPException(status_code=500, detail="rewrite-uri missing template")
    stripped_template = template.strip()
    has_expression = "@(" in stripped_template or "@{" in stripped_template
    if has_expression and not is_apim_expression(stripped_template):
        raise HTTPException(status_code=500, detail="rewrite-uri template must be a complete policy expression")
    if is_apim_expression(stripped_template) and not stripped_template.endswith((")", "}")):
        raise HTTPException(status_code=500, detail="rewrite-uri template must be a complete policy expression")
    copy_unmatched_params = el.attrib.get("copy-unmatched-params", "true").strip()
    if not is_apim_expression(copy_unmatched_params) and copy_unmatched_params.lower() not in {"true", "false"}:
        # Learn defines the accepted values but not the policy-validation
        # status or message for an invalid value.
        raise HTTPException(status_code=500, detail="rewrite-uri copy-unmatched-params must be true or false")
    return RewriteUri(template=template, copy_unmatched_params=copy_unmatched_params)


def _parse_authentication_basic(el: Element) -> AuthenticationBasic:
    return AuthenticationBasic(
        username=_required_attr(el, "username", "authentication-basic"),
        password=_required_attr(el, "password", "authentication-basic"),
    )


def _parse_authentication_managed_identity(el: Element) -> AuthenticationManagedIdentity:
    resource = _required_attr(el, "resource", "authentication-managed-identity")
    client_id = _static_policy_name(el, "client-id", "authentication-managed-identity")
    output_name = _static_policy_name(el, "output-token-variable-name", "authentication-managed-identity")
    ignore_error = str(el.attrib.get("ignore-error") or "false").lower()
    if ignore_error not in {"true", "false"}:
        raise HTTPException(
            status_code=500, detail="authentication-managed-identity ignore-error must be true or false"
        )
    return AuthenticationManagedIdentity(
        resource=resource,
        client_id=client_id,
        output_token_variable_name=output_name,
        ignore_error=ignore_error == "true",
    )


def _parse_authentication_certificate(el: Element) -> AuthenticationCertificate:
    thumbprint = el.attrib.get("thumbprint")
    certificate_id = el.attrib.get("certificate-id")
    body = el.attrib.get("body")
    if not thumbprint and not certificate_id and not body:
        raise HTTPException(
            status_code=500,
            detail="authentication-certificate requires thumbprint, certificate-id, or body",
        )
    return AuthenticationCertificate(
        thumbprint=thumbprint,
        certificate_id=certificate_id,
        body=body,
        password=el.attrib.get("password"),
    )


def _parse_return_response(el: Element) -> ReturnResponse:
    response_variable_name = _static_policy_name(el, "response-variable-name", "return-response")
    actions: list[SetHeader | SetBody | _ReturnResponseStatus] = []
    for child in el:
        if child.tag == "set-status":
            code = child.attrib.get("code")
            if not code:
                raise HTTPException(status_code=500, detail="set-status requires code")
            actions.append(_ReturnResponseStatus(code=code, reason=child.attrib.get("reason")))
        elif child.tag == "set-header":
            actions.append(_parse_set_header(child))
        elif child.tag == "set-body":
            actions.append(_parse_set_body(child))
        elif child.tag == "body":
            # Kept for existing simulator policies; APIM documents set-body.
            actions.append(SetBody(value=_text_or_empty(child)))
        else:
            raise HTTPException(status_code=500, detail=f"return-response unsupported element: {child.tag}")
    return ReturnResponse(response_variable_name=response_variable_name, actions=tuple(actions))


def _parse_mock_response(el: Element) -> MockResponse:
    status_code = int(el.attrib.get("status-code") or "200")
    content_type = el.attrib.get("content-type")
    return MockResponse(status_code=status_code, content_type=content_type)


def _required_attr(el: Element, name: str, policy_name: str) -> str:
    value = el.attrib.get(name)
    if value is None or not value.strip():
        raise HTTPException(status_code=500, detail=f"{policy_name} requires {name}")
    return value


def _parse_check_header(el: Element) -> CheckHeader:
    _reject_unknown_attributes(
        el, {"id", "name", "failed-check-httpcode", "failed-check-error-message", "ignore-case"}, "check-header"
    )
    name = _required_attr(el, "name", "check-header").strip()
    status_code = _required_attr(el, "failed-check-httpcode", "check-header").strip()
    ignore_case = _required_attr(el, "ignore-case", "check-header").strip()
    if not is_apim_expression(status_code) and not status_code.isdigit():
        raise HTTPException(status_code=500, detail="check-header failed-check-httpcode must be an integer")
    if not is_apim_expression(ignore_case) and ignore_case.lower() not in {"true", "false"}:
        raise HTTPException(status_code=500, detail="check-header ignore-case must be true or false")
    message = el.attrib.get("failed-check-error-message")
    if message is None:
        raise HTTPException(status_code=500, detail="check-header requires failed-check-error-message")
    values = tuple(_text_or_empty(item) for item in el.findall("value"))
    return CheckHeader(name=name, status_code=status_code, message=message, ignore_case=ignore_case, values=values)


def _parse_ip_range(el: Element) -> tuple[IpAddress, IpAddress]:
    try:
        low = ipaddress.ip_address((el.attrib.get("from") or "").strip())
        high = ipaddress.ip_address((el.attrib.get("to") or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="ip-filter address-range needs valid from and to") from exc
    if low.version != high.version or low > high:
        raise HTTPException(status_code=500, detail="ip-filter address-range from must not exceed to")
    return low, high


def _parse_ip_address(el: Element) -> tuple[IpAddress, IpAddress]:
    try:
        ip = ipaddress.ip_address(_text_or_empty(el))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="ip-filter address must be a single IP address") from exc
    return ip, ip


def _cors_values(el: Element, section: str, child: str) -> tuple[str, ...]:
    parent = el.find(section)
    if parent is None:
        return ()
    return tuple(value for item in parent.findall(child) if (value := _text_or_empty(item)))


def _parse_cors(el: Element) -> Cors:
    methods_el = el.find("allowed-methods")
    methods = _cors_values(el, "allowed-methods", "method") or ("GET", "POST")
    return Cors(
        origins=_cors_values(el, "allowed-origins", "origin"),
        methods=methods,
        headers=_cors_values(el, "allowed-headers", "header"),
        expose_headers=_cors_values(el, "expose-headers", "header"),
        allow_credentials=el.attrib.get("allow-credentials"),
        terminate_unmatched_request=el.attrib.get("terminate-unmatched-request"),
        preflight_max_age=methods_el.attrib.get("preflight-result-max-age") if methods_el is not None else None,
    )


def _parse_ip_filter(el: Element) -> IpFilter:
    _reject_unknown_attributes(el, {"id", "action"}, "ip-filter")
    action = _required_attr(el, "action", "ip-filter").strip()
    if not is_apim_expression(action) and action.lower() not in {"allow", "forbid"}:
        raise HTTPException(status_code=500, detail="ip-filter action must be allow or forbid")
    unsupported = [child.tag for child in el if child.tag not in {"address", "address-range"}]
    if unsupported:
        raise HTTPException(status_code=500, detail=f"ip-filter unsupported element: {unsupported[0]}")
    ranges = tuple(_parse_ip_address(child) for child in el.findall("address")) + tuple(
        _parse_ip_range(child) for child in el.findall("address-range")
    )
    if not ranges:
        raise HTTPException(status_code=500, detail="ip-filter requires an address or address-range")
    return IpFilter(action=action, ranges=ranges)


def _reject_unknown_attributes(el: Element, allowed: set[str], policy_name: str) -> None:
    unknown = sorted(set(el.attrib) - allowed)
    if unknown:
        raise HTTPException(status_code=500, detail=f"{policy_name} unsupported attribute: {unknown[0]}")


def _static_policy_name(el: Element, name: str, policy_name: str) -> str | None:
    value = el.attrib.get(name)
    if value is not None and is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} does not allow policy expressions")
    return value.strip() if value is not None else None


def _static_positive_int(
    el: Element,
    name: str,
    policy_name: str,
    *,
    required: bool = True,
    maximum: int | None = None,
) -> int | None:
    value = el.attrib.get(name)
    if value is None:
        if required:
            raise HTTPException(status_code=500, detail=f"{policy_name} requires {name}")
        return None
    if is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} does not allow policy expressions")
    try:
        number = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be an integer") from exc
    if number <= 0:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be > 0")
    if maximum is not None and number > maximum:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be <= {maximum}")
    return number


def _static_period(
    el: Element,
    policy_name: str,
    *,
    minimum: int = 1,
    allow_zero: bool = False,
    maximum: int | None = None,
) -> int:
    value = el.attrib.get("renewal-period")
    if value is None:
        raise HTTPException(status_code=500, detail=f"{policy_name} requires renewal-period")
    if is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period does not allow policy expressions")
    try:
        period = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period must be an integer") from exc
    if (period == 0 and allow_zero) or period >= minimum:
        if maximum is None or period <= maximum:
            return period
    if maximum is not None:
        raise HTTPException(
            status_code=500, detail=f"{policy_name} renewal-period must be between {minimum} and {maximum}"
        )
    raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period must be >= {minimum}")


def _throttle_target(
    el: Element,
    kind: str,
    policy_name: str,
    *,
    allow_bandwidth: bool,
) -> tuple[str | None, str | None]:
    allowed = {"name", "id", "calls", "renewal-period"}
    if allow_bandwidth:
        allowed.add("bandwidth")
    _reject_unknown_attributes(
        el,
        allowed,
        policy_name,
    )
    target_id = (el.attrib.get("id") or "").strip() or None
    target_name = (el.attrib.get("name") or "").strip() or None
    if target_id is None and target_name is None:
        raise HTTPException(status_code=500, detail=f"{policy_name} {kind} requires name or id")
    return target_name, target_id


def _rate_limit_nested_rules(el: Element) -> tuple[ThrottleRule, ...]:
    rules: list[ThrottleRule] = []
    for api in el:
        if api.tag != "api":
            raise HTTPException(status_code=500, detail=f"rate-limit unsupported child element: {api.tag}")
        api_name, api_id = _throttle_target(api, "api", "rate-limit", allow_bandwidth=False)
        api_calls = _static_positive_int(api, "calls", "rate-limit", maximum=None)
        api_period = _static_period(api, "rate-limit", maximum=300)
        rules.append(ThrottleRule("api", api_name, api_id, api_calls or 0, api_period))
        for operation in api:
            if operation.tag != "operation":
                raise HTTPException(status_code=500, detail=f"rate-limit unsupported child element: {operation.tag}")
            operation_name, operation_id = _throttle_target(operation, "operation", "rate-limit", allow_bandwidth=False)
            operation_calls = _static_positive_int(operation, "calls", "rate-limit", maximum=None)
            operation_period = _static_period(operation, "rate-limit", maximum=300)
            rules.append(
                ThrottleRule("operation", operation_name, operation_id, operation_calls or 0, operation_period)
            )
    return tuple(rules)


def _parse_rate_limit(el: Element) -> RateLimit:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "renewal-period",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        },
        "rate-limit",
    )
    calls = _static_positive_int(el, "calls", "rate-limit") or 0
    renewal = _static_period(el, "rate-limit", maximum=300)
    names = {
        name: _static_policy_name(el, name, "rate-limit")
        for name in (
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        )
    }
    return RateLimit(
        calls=calls,
        renewal_period=renewal,
        retry_after_header_name=names["retry-after-header-name"],
        retry_after_variable_name=names["retry-after-variable-name"],
        remaining_calls_header_name=names["remaining-calls-header-name"],
        remaining_calls_variable_name=names["remaining-calls-variable-name"],
        total_calls_header_name=names["total-calls-header-name"],
        rules=_rate_limit_nested_rules(el),
    )


def _quota_nested_rules(el: Element) -> tuple[ThrottleRule, ...]:
    rules: list[ThrottleRule] = []
    for api in el:
        if api.tag != "api":
            raise HTTPException(status_code=500, detail=f"quota unsupported child element: {api.tag}")
        api_name, api_id = _throttle_target(api, "api", "quota", allow_bandwidth=True)
        api_calls = _static_positive_int(api, "calls", "quota", required=False)
        api_bandwidth = _static_positive_int(api, "bandwidth", "quota", required=False)
        if api_calls is None and api_bandwidth is None:
            raise HTTPException(status_code=500, detail="quota api requires calls or bandwidth")
        api_period = _static_period(api, "quota", allow_zero=True)
        rules.append(ThrottleRule("api", api_name, api_id, api_calls, api_period, api_bandwidth))
        for operation in api:
            if operation.tag != "operation":
                raise HTTPException(status_code=500, detail=f"quota unsupported child element: {operation.tag}")
            operation_name, operation_id = _throttle_target(operation, "operation", "quota", allow_bandwidth=True)
            operation_calls = _static_positive_int(operation, "calls", "quota", required=False)
            operation_bandwidth = _static_positive_int(operation, "bandwidth", "quota", required=False)
            if operation_calls is None and operation_bandwidth is None:
                raise HTTPException(status_code=500, detail="quota operation requires calls or bandwidth")
            operation_period = _static_period(operation, "quota", allow_zero=True)
            rules.append(
                ThrottleRule(
                    "operation", operation_name, operation_id, operation_calls, operation_period, operation_bandwidth
                )
            )
    return tuple(rules)


def _parse_quota(el: Element) -> Quota:
    _reject_unknown_attributes(el, {"id", "calls", "bandwidth", "renewal-period"}, "quota")
    calls = _static_positive_int(el, "calls", "quota", required=False)
    bandwidth = _static_positive_int(el, "bandwidth", "quota", required=False)
    if calls is None and bandwidth is None:
        raise HTTPException(status_code=500, detail="quota requires calls or bandwidth")
    renewal = _static_period(el, "quota", allow_zero=True)
    return Quota(calls=calls, bandwidth=bandwidth, renewal_period=renewal, rules=_quota_nested_rules(el))


def _parse_rate_limit_by_key(el: Element) -> RateLimitByKey:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "renewal-period",
            "increment-condition",
            "increment-count",
            "counter-key",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        },
        "rate-limit-by-key",
    )
    calls = (el.attrib.get("calls") or "").strip()
    renewal_period = (el.attrib.get("renewal-period") or "").strip()
    counter_key = (el.attrib.get("counter-key") or "").strip()
    if not calls:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires calls")
    if not renewal_period:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires renewal-period")
    if not counter_key:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires counter-key")
    if not is_apim_expression(calls):
        _static_positive_int(el, "calls", "rate-limit-by-key")
    if not is_apim_expression(renewal_period):
        _static_period(el, "rate-limit-by-key", maximum=300)
    names = {
        name: _static_policy_name(el, name, "rate-limit-by-key")
        for name in (
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        )
    }
    return RateLimitByKey(
        calls=calls,
        renewal_period=renewal_period,
        counter_key=counter_key,
        increment_condition=el.attrib.get("increment-condition"),
        increment_count=el.attrib.get("increment-count"),
        retry_after_header_name=names["retry-after-header-name"],
        retry_after_variable_name=names["retry-after-variable-name"],
        remaining_calls_header_name=names["remaining-calls-header-name"],
        remaining_calls_variable_name=names["remaining-calls-variable-name"],
        total_calls_header_name=names["total-calls-header-name"],
    )


def _parse_quota_by_key(el: Element) -> QuotaByKey:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "bandwidth",
            "renewal-period",
            "increment-condition",
            "increment-count",
            "counter-key",
            "first-period-start",
        },
        "quota-by-key",
    )
    calls = (el.attrib.get("calls") or "").strip()
    bandwidth = (el.attrib.get("bandwidth") or "").strip()
    renewal_period = (el.attrib.get("renewal-period") or "").strip()
    counter_key = (el.attrib.get("counter-key") or "").strip()
    if not calls and not bandwidth:
        raise HTTPException(status_code=500, detail="quota-by-key requires calls or bandwidth")
    if not renewal_period:
        raise HTTPException(status_code=500, detail="quota-by-key requires renewal-period")
    if not counter_key:
        raise HTTPException(status_code=500, detail="quota-by-key requires counter-key")
    calls_value = _static_positive_int(el, "calls", "quota-by-key", required=False)
    bandwidth_value = _static_positive_int(el, "bandwidth", "quota-by-key", required=False)
    renewal_value = _static_period(el, "quota-by-key", allow_zero=True, minimum=300)
    first_period_start = el.attrib.get("first-period-start") or "0001-01-01T00:00:00Z"
    if first_period_start:
        try:
            datetime.strptime(first_period_start, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise HTTPException(status_code=500, detail="quota-by-key first-period-start must be UTC ISO-8601") from exc
    return QuotaByKey(
        calls=calls_value or 0,
        renewal_period=renewal_value,
        counter_key=counter_key,
        increment_condition=el.attrib.get("increment-condition"),
        increment_count=el.attrib.get("increment-count"),
        first_period_start=first_period_start,
        bandwidth=bandwidth_value,
    )


def _parse_llm_token_limit(el: Element) -> LlmTokenLimit:
    counter_key = el.attrib.get("counter-key")
    if not counter_key:
        raise HTTPException(status_code=500, detail="llm-token-limit missing counter-key")
    estimate_prompt_tokens = el.attrib.get("estimate-prompt-tokens")
    if estimate_prompt_tokens is None:
        raise HTTPException(status_code=500, detail="llm-token-limit missing estimate-prompt-tokens")
    tokens_per_minute = el.attrib.get("tokens-per-minute")
    token_quota = el.attrib.get("token-quota")
    token_quota_period = el.attrib.get("token-quota-period")
    if not tokens_per_minute and not token_quota:
        raise HTTPException(
            status_code=500,
            detail="llm-token-limit requires tokens-per-minute or token-quota",
        )
    if token_quota and not token_quota_period:
        raise HTTPException(status_code=500, detail="llm-token-limit token-quota requires token-quota-period")
    return LlmTokenLimit(
        counter_key=counter_key,
        estimate_prompt_tokens=estimate_prompt_tokens,
        tokens_per_minute=tokens_per_minute,
        token_quota=token_quota,
        token_quota_period=token_quota_period,
        retry_after_header_name=el.attrib.get("retry-after-header-name"),
        retry_after_variable_name=el.attrib.get("retry-after-variable-name"),
        remaining_tokens_header_name=el.attrib.get("remaining-tokens-header-name"),
        remaining_tokens_variable_name=el.attrib.get("remaining-tokens-variable-name"),
        remaining_quota_tokens_header_name=el.attrib.get("remaining-quota-tokens-header-name"),
        remaining_quota_tokens_variable_name=el.attrib.get("remaining-quota-tokens-variable-name"),
        tokens_consumed_header_name=el.attrib.get("tokens-consumed-header-name"),
        tokens_consumed_variable_name=el.attrib.get("tokens-consumed-variable-name"),
    )


def _parse_llm_emit_token_metric(el: Element) -> LlmEmitTokenMetric:
    dimensions: list[tuple[str, str | None]] = []
    for child in el.findall("dimension"):
        name = (child.attrib.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=500, detail="llm-emit-token-metric dimension missing name")
        if (
            child.attrib.get("value") is None
            and not is_apim_expression(name)
            and name.lower() not in _DEFAULT_DIMENSION_SOURCES
        ):
            # The reference requires a value for non-default dimensions but
            # does not define the configuration error text.
            raise HTTPException(status_code=500, detail=f"Dimension value is required for {name}")
        dimensions.append((name, child.attrib.get("value")))
    if len(dimensions) > 5:
        # Learn documents the limit but not the policy-configuration error.
        # It does not exempt dimensions whose values come from APIM defaults,
        # so every configured dimension child counts toward the five.
        raise HTTPException(status_code=500, detail="llm-emit-token-metric allows at most 5 dimensions")
    return LlmEmitTokenMetric(
        namespace=(el.attrib.get("namespace") or "API Management").strip() or "API Management",
        dimensions=tuple(dimensions),
    )


def _parse_emit_metric(el: Element) -> EmitMetric:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="emit-metric missing name")
    dimensions: list[tuple[str, str | None]] = []
    for child in el.findall("dimension"):
        dim_name = (child.attrib.get("name") or "").strip()
        if not dim_name:
            raise HTTPException(status_code=500, detail="emit-metric dimension missing name")
        if (
            child.attrib.get("value") is None
            and not is_apim_expression(dim_name)
            and dim_name.lower() not in _DEFAULT_DIMENSION_SOURCES
        ):
            # The reference requires a value for non-default dimensions but
            # does not define the configuration error text.
            raise HTTPException(status_code=500, detail=f"Dimension value is required for {dim_name}")
        dimensions.append((dim_name, child.attrib.get("value")))
    if not dimensions:
        raise HTTPException(status_code=500, detail="emit-metric requires at least one dimension")
    if len(dimensions) > 5:
        # Learn documents the limit but not the policy-configuration error.
        # It does not exempt dimensions whose values come from APIM defaults,
        # so every configured dimension child counts toward the five.
        raise HTTPException(status_code=500, detail="emit-metric allows at most 5 dimensions")
    return EmitMetric(
        name=name,
        namespace=(el.attrib.get("namespace") or "API Management").strip() or "API Management",
        value=el.attrib.get("value"),
        dimensions=tuple(dimensions),
    )


def _parse_validate_content(el: Element) -> ValidateContent:
    _reject_unknown_attributes(
        el,
        {"id", "unspecified-content-type-action", "max-size", "size-exceeded-action", "errors-variable-name"},
        "validate-content",
    )
    max_size_raw = _required_attr(el, "max-size", "validate-content").strip()
    content_types: list[ValidateContentType] = []
    for child in el.findall("content"):
        _reject_unknown_attributes(
            child,
            {
                "type",
                "validate-as",
                "schema-id",
                "schema-ref",
                "action",
                "allow-additional-properties",
                "case-insensitive-property-names",
            },
            "validate-content content",
        )
        content_type = (child.attrib.get("type") or "").strip()
        validate_as = (child.attrib.get("validate-as") or "json").strip().lower()
        if validate_as != "json":
            raise HTTPException(status_code=500, detail=f"Unsupported validate-as: {validate_as}")
        content_types.append(
            ValidateContentType(
                content_type=content_type or None,
                validate_as=validate_as,
                action=_validation_action(child.attrib.get("action"), default="prevent"),
                schema_id=(child.attrib.get("schema-id") or "").strip() or None,
                schema_ref=(child.attrib.get("schema-ref") or "").strip() or None,
                allow_additional_properties=_boolean_attribute(
                    child.attrib.get("allow-additional-properties"),
                    name="allow-additional-properties",
                ),
                case_insensitive_property_names=(
                    _boolean_attribute(
                        child.attrib.get("case-insensitive-property-names"),
                        name="case-insensitive-property-names",
                    )
                    or False
                ),
            )
        )
    map_el = el.find("content-type-map")
    content_type_map = None
    if map_el is not None:
        _reject_unknown_attributes(
            map_el,
            {"any-content-type-value", "missing-content-type-value"},
            "validate-content content-type-map",
        )
        mappings: list[tuple[str | None, str, str | None]] = []
        for child in map_el.findall("type"):
            _reject_unknown_attributes(child, {"from", "when", "to"}, "validate-content content-type-map type")
            source = (child.attrib.get("from") or "").strip() or None
            condition = (child.attrib.get("when") or "").strip() or None
            target = (child.attrib.get("to") or "").strip()
            if (source is None) == (condition is None) or not target:
                raise HTTPException(
                    status_code=500,
                    detail="validate-content content-type-map type requires exactly one of from or when and to",
                )
            mappings.append((source, target, condition))
        content_type_map = ContentTypeMap(
            any_content_type_value=(map_el.attrib.get("any-content-type-value") or "").strip() or None,
            missing_content_type_value=(map_el.attrib.get("missing-content-type-value") or "").strip() or None,
            types=tuple(mappings),
        )
    return ValidateContent(
        unspecified_content_type_action=_validation_action(
            _required_attr(el, "unspecified-content-type-action", "validate-content"), default="ignore"
        ),
        max_size=int(max_size_raw),
        size_exceeded_action=_validation_action(
            _required_attr(el, "size-exceeded-action", "validate-content"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        content_types=tuple(content_types),
        content_type_map=content_type_map,
    )


def _parse_validate_parameters(el: Element) -> ValidateParameters:
    _reject_unknown_attributes(
        el,
        {"id", "specified-parameter-action", "unspecified-parameter-action", "errors-variable-name"},
        "validate-parameters",
    )
    headers_el = el.find("headers")
    query_el = el.find("query")
    path_el = el.find("path")

    def _child_action(child: Element | None, attr: str) -> str | None:
        if child is None or child.attrib.get(attr) is None:
            return None
        return _validation_action(child.attrib.get(attr), default="ignore")

    def _overrides(child: Element | None, kind: str) -> list[tuple[str, str, str]]:
        if child is None:
            return []
        allowed = {"specified-parameter-action", "unspecified-parameter-action"}
        if kind == "path":
            allowed = {"specified-parameter-action"}
        _reject_unknown_attributes(child, allowed, f"validate-parameters {kind}")
        overrides = []
        for parameter in child.findall("parameter"):
            _reject_unknown_attributes(parameter, {"name", "action"}, f"validate-parameters {kind} parameter")
            name = _required_attr(parameter, "name", f"validate-parameters {kind} parameter").strip()
            action = _validation_action(
                _required_attr(parameter, "action", f"validate-parameters {kind} parameter"), default="ignore"
            )
            overrides.append((kind, name.casefold() if kind == "header" else name, action))
        return overrides

    return ValidateParameters(
        specified_parameter_action=_validation_action(
            _required_attr(el, "specified-parameter-action", "validate-parameters"), default="ignore"
        ),
        unspecified_parameter_action=_validation_action(
            _required_attr(el, "unspecified-parameter-action", "validate-parameters"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        headers_specified_action=_child_action(headers_el, "specified-parameter-action"),
        headers_unspecified_action=_child_action(headers_el, "unspecified-parameter-action"),
        query_specified_action=_child_action(query_el, "specified-parameter-action"),
        query_unspecified_action=_child_action(query_el, "unspecified-parameter-action"),
        path_specified_action=_child_action(path_el, "specified-parameter-action"),
        overrides=tuple(_overrides(headers_el, "header") + _overrides(query_el, "query") + _overrides(path_el, "path")),
    )


def _parse_validate_status_code(el: Element) -> ValidateStatusCode:
    _reject_unknown_attributes(
        el,
        {"id", "unspecified-status-code-action", "errors-variable-name"},
        "validate-status-code",
    )
    status_codes: list[tuple[int, str]] = []
    for child in el.findall("status-code"):
        _reject_unknown_attributes(child, {"code", "action"}, "validate-status-code status-code")
        code_raw = (child.attrib.get("code") or "").strip()
        if not code_raw:
            raise HTTPException(status_code=500, detail="validate-status-code status-code element missing code")
        status_codes.append(
            (
                int(code_raw),
                _validation_action(
                    _required_attr(child, "action", "validate-status-code status-code"), default="ignore"
                ),
            )
        )
    return ValidateStatusCode(
        unspecified_status_code_action=_validation_action(
            _required_attr(el, "unspecified-status-code-action", "validate-status-code"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        status_codes=tuple(status_codes),
    )


def _parse_validate_headers(el: Element) -> ValidateHeaders:
    _reject_unknown_attributes(
        el,
        {"id", "specified-header-action", "unspecified-header-action", "errors-variable-name"},
        "validate-headers",
    )
    overrides: list[tuple[str, str]] = []
    for child in el.findall("header"):
        _reject_unknown_attributes(child, {"name", "action"}, "validate-headers header")
        name = _required_attr(child, "name", "validate-headers header").strip()
        action = _validation_action(_required_attr(child, "action", "validate-headers header"), default="ignore")
        overrides.append((name.casefold(), action))
    return ValidateHeaders(
        specified_header_action=_validation_action(
            _required_attr(el, "specified-header-action", "validate-headers"), default="ignore"
        ),
        unspecified_header_action=_validation_action(
            _required_attr(el, "unspecified-header-action", "validate-headers"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        overrides=tuple(overrides),
    )


def _parse_cache_lookup(el: Element) -> CacheLookup:
    for attribute in ("vary-by-developer", "vary-by-developer-groups"):
        if attribute not in el.attrib:
            # Learn marks both attributes required but does not define the
            # policy-configuration error status/message.
            raise HTTPException(status_code=500, detail=f"cache-lookup requires {attribute}")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    _validate_cache_enum(
        el.attrib.get("downstream-caching-type"),
        name="downstream-caching-type",
        allowed={"none", "private", "public"},
        allow_expression=True,
    )
    return CacheLookup(
        vary_by_headers=_vary_values(
            [_text_or_empty(item) for item in el.findall("vary-by-header") if _text_or_empty(item)]
        ),
        vary_by_query_parameters=_vary_values(
            [_text_or_empty(item) for item in el.findall("vary-by-query-parameter") if _text_or_empty(item)]
        ),
        vary_by_developer=str(el.attrib.get("vary-by-developer") or "false"),
        vary_by_developer_groups=str(el.attrib.get("vary-by-developer-groups") or "false"),
        downstream_caching_type=str(el.attrib.get("downstream-caching-type") or "none"),
        must_revalidate=str(el.attrib.get("must-revalidate") or "true"),
        allow_private_response_caching=str(el.attrib.get("allow-private-response-caching") or "false"),
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_store(el: Element) -> CacheStore:
    duration = (el.attrib.get("duration") or "").strip()
    if not duration:
        raise HTTPException(status_code=500, detail="cache-store requires duration")
    return CacheStore(duration=duration, cache_response=el.attrib.get("cache-response"))


def _parse_cache_lookup_value(el: Element) -> CacheLookupValue:
    key = (el.attrib.get("key") or "").strip()
    variable_name = (el.attrib.get("variable-name") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-lookup-value requires key")
    if not variable_name:
        raise HTTPException(status_code=500, detail="cache-lookup-value requires variable-name")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheLookupValue(
        key=key,
        variable_name=variable_name,
        default_value=el.attrib.get("default-value"),
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_store_value(el: Element) -> CacheStoreValue:
    key = (el.attrib.get("key") or "").strip()
    value = (el.attrib.get("value") or "").strip()
    duration = (el.attrib.get("duration") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-store-value requires key")
    if value == "":
        raise HTTPException(status_code=500, detail="cache-store-value requires value")
    if not duration:
        raise HTTPException(status_code=500, detail="cache-store-value requires duration")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheStoreValue(
        key=key,
        value=value,
        duration=duration,
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
    )


def _parse_cache_remove_value(el: Element) -> CacheRemoveValue:
    key = (el.attrib.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=500, detail="cache-remove-value requires key")
    _validate_cache_enum(
        el.attrib.get("caching-type"),
        name="caching-type",
        allowed={"internal", "external", "prefer-external"},
    )
    return CacheRemoveValue(
        key=key,
        caching_type=str(el.attrib.get("caching-type") or "prefer-external"),
        fail_on_cache_removal_error=str(el.attrib.get("fail-on-cache-removal-error") or "false"),
    )


def _decode_policy_key(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=500, detail="validate-jwt issuer-signing-keys key must be Base64") from exc


def _parse_issuer_signing_keys(el: Element) -> list[IssuerSigningKey]:
    keys: list[IssuerSigningKey] = []
    for key_el in el.findall("key"):
        if key_el.attrib.get("certificate-id"):
            raise HTTPException(status_code=500, detail="validate-jwt certificate-id signing keys are unsupported")
        modulus = key_el.attrib.get("n")
        exponent = key_el.attrib.get("e")
        if (modulus is None) != (exponent is None):
            raise HTTPException(status_code=500, detail="validate-jwt signing key requires both n and e")
        if modulus is not None:
            key: Any = RSAAlgorithm.from_jwk(json.dumps({"kty": "RSA", "n": modulus, "e": exponent}))
        else:
            key = _decode_policy_key(_text_or_empty(key_el))
        keys.append(IssuerSigningKey(key_id=key_el.attrib.get("id"), key=key))
    if not keys:
        raise HTTPException(status_code=500, detail="validate-jwt issuer-signing-keys requires a key")
    return keys


def _parse_required_claims(el: Element, policy_name: str) -> list[RequiredClaim]:
    required_claims: list[RequiredClaim] = []
    required_claims_el = el.find("required-claims")
    if required_claims_el is not None:
        for claim_el in required_claims_el.findall("claim"):
            name = (claim_el.attrib.get("name") or "").strip()
            if not name:
                raise HTTPException(status_code=500, detail=f"{policy_name} claim missing name")
            values = [_text_or_empty(value_el) for value_el in claim_el.findall("value") if _text_or_empty(value_el)]
            match = str(claim_el.attrib.get("match") or "all")
            if match not in {"all", "any"}:
                raise HTTPException(status_code=500, detail=f"{policy_name} claim match must be all or any")
            required_claims.append(
                RequiredClaim(
                    name=name,
                    values=values,
                    match=match,
                    separator=str(claim_el.attrib.get("separator")) if claim_el.attrib.get("separator") else None,
                )
            )
    return required_claims


def _parse_validate_jwt(el: Element) -> ValidateJwt:
    source_attributes = ("header-name", "query-parameter-name", "token-value")
    source_count = sum(el.attrib.get(name) is not None for name in source_attributes)
    if source_count != 1:
        raise HTTPException(status_code=500, detail="validate-jwt requires exactly one token source")

    required_claims = _parse_required_claims(el, "validate-jwt")

    audiences_el = el.find("audiences")
    audiences = [_text_or_empty(item) for item in el.findall("./audiences/audience") if _text_or_empty(item)]
    if audiences_el is not None and not audiences:
        raise HTTPException(status_code=500, detail="validate-jwt audiences requires at least one audience")

    decryption_keys_el = el.find("decryption-keys")
    if decryption_keys_el is not None:
        # The public policy supports JWE decryption, but the simulator has no
        # certificate/private-key store. Reject it instead of silently ignoring
        # the configured keys. See the validate-jwt policy reference.
        raise HTTPException(status_code=500, detail="validate-jwt decryption-keys are unsupported")

    signing_keys_el = el.find("issuer-signing-keys")
    return ValidateJwt(
        header_name=el.attrib.get("header-name"),
        query_parameter_name=el.attrib.get("query-parameter-name"),
        token_value=el.attrib.get("token-value"),
        failed_validation_httpcode=el.attrib.get("failed-validation-httpcode") or "401",
        failed_validation_error_message=el.attrib.get("failed-validation-error-message"),
        require_scheme=el.attrib.get("require-scheme"),
        require_expiration_time=el.attrib.get("require-expiration-time") or "true",
        require_signed_tokens=el.attrib.get("require-signed-tokens") or "true",
        clock_skew=el.attrib.get("clock-skew") or "0",
        output_token_variable_name=el.attrib.get("output-token-variable-name"),
        openid_config_urls=[
            str(item.attrib.get("url")) for item in el.findall("openid-config") if item.attrib.get("url")
        ],
        issuers=[_text_or_empty(item) for item in el.findall("./issuers/issuer") if _text_or_empty(item)],
        audiences=audiences,
        issuer_signing_keys=_parse_issuer_signing_keys(signing_keys_el) if signing_keys_el is not None else [],
        required_claims=required_claims,
    )


def _application_ids(el: Element, container: str) -> list[str]:
    return [_text_or_empty(item) for item in el.findall(f"./{container}/application-id") if _text_or_empty(item)]


def _parse_validate_azure_ad_token(el: Element) -> ValidateAzureAdToken:
    """Microsoft documents the element at
    https://learn.microsoft.com/en-us/azure/api-management/validate-azure-ad-token-policy
    """
    tenant_id = (el.attrib.get("tenant-id") or "").strip()
    if not tenant_id:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token requires tenant-id")
    explicit_sources = [name for name in ("header-name", "query-parameter-name", "token-value") if el.attrib.get(name)]
    if len(explicit_sources) > 1:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token allows only one token source")
    if el.find("decryption-keys") is not None:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token decryption-keys are unsupported")
    header_name = el.attrib.get("header-name") or (None if explicit_sources else "Authorization")
    audiences = [_text_or_empty(item) for item in el.findall("./audiences/audience") if _text_or_empty(item)]
    # A backend application ID is the token audience, as a bare GUID or an api:// URI.
    for application_id in _application_ids(el, "backend-application-ids"):
        audiences.extend([application_id, f"api://{application_id}"])
    return ValidateAzureAdToken(
        header_name=header_name,
        query_parameter_name=el.attrib.get("query-parameter-name"),
        token_value=el.attrib.get("token-value"),
        failed_validation_httpcode=el.attrib.get("failed-validation-httpcode") or "401",
        failed_validation_error_message=el.attrib.get("failed-validation-error-message"),
        require_scheme="Bearer" if (header_name or "").lower() == "authorization" else None,
        output_token_variable_name=el.attrib.get("output-token-variable-name"),
        audiences=audiences,
        required_claims=_parse_required_claims(el, "validate-azure-ad-token"),
        tenant_id=tenant_id,
        client_application_ids=_application_ids(el, "client-application-ids"),
    )


def _parse_set_backend_service(el: Element) -> SetBackendService:
    service_fabric = sorted(name for name in el.attrib if name.startswith("sf-"))
    if service_fabric:
        raise HTTPException(
            status_code=500,
            detail=f"set-backend-service Service Fabric attributes are unsupported: {service_fabric[0]}",
        )
    base_url = el.attrib.get("base-url")
    backend_id = el.attrib.get("backend-id")
    if not base_url and not backend_id:
        raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
    return SetBackendService(base_url=base_url, backend_id=backend_id)


def _parse_forward_request(el: Element) -> ForwardRequest:
    timeout = el.attrib.get("timeout")
    timeout_ms = el.attrib.get("timeout-ms")
    if timeout is not None and timeout_ms is not None:
        raise HTTPException(status_code=500, detail="forward-request cannot specify both timeout and timeout-ms")
    return ForwardRequest(
        timeout=timeout,
        timeout_ms=timeout_ms,
        follow_redirects=el.attrib.get("follow-redirects"),
        buffer_request_body=el.attrib.get("buffer-request-body"),
        buffer_response=el.attrib.get("buffer-response"),
        fail_on_error_status_code=el.attrib.get("fail-on-error-status-code"),
        http_version=el.attrib.get("http-version"),
    )


def _required_send_request_child(el: Element, tag: str) -> None:
    child = el.find(tag)
    if child is None or not _text_or_empty(child):
        raise HTTPException(status_code=500, detail="send-request mode=new requires set-url and set-method")


def _validate_send_request_shape(el: Element, mode: str) -> None:
    if not is_apim_expression(mode) and mode.lower() not in {"new", "copy"}:
        raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
    if not is_apim_expression(mode) and mode.lower() == "new":
        _required_send_request_child(el, "set-url")
        _required_send_request_child(el, "set-method")
    if el.find("proxy") is not None:
        # Learn specifies that proxy routes the callout but not how a shared
        # client should apply per-policy proxy credentials; reject rather than
        # silently dropping the documented child.
        raise HTTPException(status_code=500, detail="send-request proxy is unsupported by the simulator")
    auth_cert_el = el.find("authentication-certificate")
    if auth_cert_el is not None and not auth_cert_el.attrib.get("thumbprint"):
        raise HTTPException(status_code=500, detail="send-request authentication-certificate requires thumbprint")
    auth_mi_el = el.find("authentication-managed-identity")
    if auth_mi_el is not None and not auth_mi_el.attrib.get("resource"):
        raise HTTPException(status_code=500, detail="send-request authentication-managed-identity requires resource")


def _parse_send_request(el: Element) -> SendRequest:
    response_variable_name = (el.attrib.get("response-variable-name") or "").strip()
    if not response_variable_name:
        raise HTTPException(status_code=500, detail="send-request missing response-variable-name")
    mode = str(el.attrib.get("mode") or "new").strip()
    _validate_send_request_shape(el, mode)
    auth_cert_el = el.find("authentication-certificate")
    auth_mi_el = el.find("authentication-managed-identity")
    return SendRequest(
        mode=mode,
        response_variable_name=response_variable_name,
        timeout=el.attrib.get("timeout"),
        ignore_error=str(el.attrib.get("ignore-error") or "false").lower() == "true",
        url=_text_or_empty(el.find("set-url")) if el.find("set-url") is not None else None,
        method=_text_or_empty(el.find("set-method")) if el.find("set-method") is not None else None,
        headers=[_parse_set_header(item) for item in el.findall("set-header")],
        body=(_parse_set_body(body_el).value if (body_el := el.find("set-body")) is not None else None),
        authentication_certificate_thumbprint=(
            str(auth_cert_el.attrib.get("thumbprint"))
            if auth_cert_el is not None and auth_cert_el.attrib.get("thumbprint")
            else None
        ),
        authentication_managed_identity_resource=(
            str(auth_mi_el.attrib.get("resource"))
            if auth_mi_el is not None and auth_mi_el.attrib.get("resource")
            else None
        ),
        authentication_managed_identity_client_id=(
            _static_policy_name(auth_mi_el, "client-id", "send-request authentication-managed-identity")
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_output_token_variable_name=(
            _static_policy_name(
                auth_mi_el,
                "output-token-variable-name",
                "send-request authentication-managed-identity",
            )
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_ignore_error=(
            str(auth_mi_el.attrib.get("ignore-error") or "false").lower() == "true" if auth_mi_el is not None else False
        ),
    )


def _rate_limit_key(req: PolicyRequest) -> str | None:
    """Return the subscription counter key used by the subscription rate policy."""
    return _subscription_throttle_key(req, "rate-limit")


def _resolve_policy_tree_named_values(root: Element, config: GatewayConfig) -> None:
    """Apply APIM named values to every policy attribute and text node."""
    for element in root.iter():
        element.attrib.update(
            {name: resolve_named_values_in_text(value, config) for name, value in element.attrib.items()}
        )
        if element.text is not None:
            element.text = resolve_named_values_in_text(element.text, config)
        if element.tail is not None:
            element.tail = resolve_named_values_in_text(element.tail, config)


def _parse_choose(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> Choose:
    when_elements = el.findall("when")
    if not when_elements:
        raise HTTPException(status_code=500, detail="choose requires at least one when")
    branches: list[tuple[Condition, list[PolicyNode]]] = []
    choose_path = path or path_component
    for index, when in enumerate(when_elements, start=1):
        cond = parse_condition(when.attrib.get("condition"))
        steps = _parse_children(
            list(when),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\when[{index}]",
            in_fragment=in_fragment,
        )
        branches.append((cond, steps))
    otherwise_el = el.find("otherwise")
    otherwise_steps = (
        _parse_children(
            list(otherwise_el),
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=set(seen_fragments),
            allow_base=False,
            path_prefix=f"{choose_path}\\otherwise[1]",
            in_fragment=in_fragment,
        )
        if otherwise_el is not None
        else []
    )
    return Choose(branches=branches, otherwise=otherwise_steps)


def _parse_retry_condition(raw: str | None) -> Condition:
    raw_condition = (raw or "").strip()
    if not raw_condition:
        raise HTTPException(status_code=500, detail="retry requires condition")
    if raw_condition.lower() in {"true", "false"}:
        return BooleanConstant(value=raw_condition.lower() == "true")
    if raw_condition.startswith("@"):
        return ExpressionCondition(expression=raw_condition)
    raise HTTPException(status_code=500, detail=f"Unsupported retry condition: {raw_condition}")


def _retry_wraps_forward(steps: list[PolicyNode]) -> bool:
    """Whether a retry contains forward-request, rejecting children the pipeline can't re-run."""
    nested = list(_iter_policy_nodes(steps))
    if not any(isinstance(node, ForwardRequest) for node in nested):
        return False
    # The pipeline re-runs these children after each forward. A response a
    # child returns at that point has no path back to the caller yet.
    if any(isinstance(node, ReturnResponse | MockResponse) for node in nested):
        raise HTTPException(
            status_code=500,
            detail="return-response inside a retry that wraps forward-request is not supported",
        )
    if any(isinstance(node, Retry) and node.wraps_forward for node in nested):
        raise HTTPException(status_code=500, detail="Only one retry may wrap forward-request")
    return True


def _parse_retry(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    in_fragment: bool,
) -> Retry:
    """Parse `<retry>`; condition, count and interval are required."""
    condition = _parse_retry_condition(el.attrib.get("condition"))
    for required in ("count", "interval"):
        if not (el.attrib.get(required) or "").strip():
            raise HTTPException(status_code=500, detail=f"retry requires {required}")
    steps = _parse_children(
        list(el),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=set(seen_fragments),
        allow_base=False,
        path_prefix=path,
        in_fragment=in_fragment,
    )
    wraps_forward = _retry_wraps_forward(steps)
    return Retry(
        condition=condition,
        count=el.attrib["count"],
        interval=el.attrib["interval"],
        steps=steps,
        max_interval=el.attrib.get("max-interval"),
        delta=el.attrib.get("delta"),
        first_fast_retry=el.attrib.get("first-fast-retry"),
        wraps_forward=wraps_forward,
    )


def _fragment_elements(xml: str, *, section_name: str) -> list[Element]:
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError:
        try:
            root = parse_policy_xml(f"<fragment>{xml}</fragment>")
        except ElementTree.ParseError as exc:
            raise HTTPException(status_code=500, detail="Invalid policy fragment XML") from exc

    if root.tag == "policies" or root.tag in {"inbound", "backend", "outbound", "on-error"}:
        raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
    if root.tag == "fragment":
        if any(child.tag in {"inbound", "backend", "outbound", "on-error"} for child in root):
            raise HTTPException(status_code=500, detail="policy fragment cannot contain policy sections")
        return list(root)
    return [root]


def _expand_inspection_fragments(parent: Element, fragments: dict[str, str], config: GatewayConfig | None) -> None:
    children: list[Element] = []
    for child in list(parent):
        if child.tag == "include-fragment":
            fragment_id = child.attrib.get("fragment-id", "")
            if config is not None:
                fragment_id = resolve_named_values_in_text(fragment_id, config)
            fragment = fragments.get(fragment_id)
            if fragment is None:
                raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
            children.extend(_fragment_elements(fragment, section_name=""))
        else:
            _expand_inspection_fragments(child, fragments, config)
            children.append(child)
    parent[:] = children


def expand_policy_fragments_xml(xml: str, fragments: dict[str, str], config: GatewayConfig | None = None) -> str:
    """Expand includes for Calculate effective policy after policy validation.

    Microsoft documents that this view displays included fragment content:
    https://learn.microsoft.com/en-us/azure/api-management/policy-fragments
    """
    root = parse_policy_xml(xml)
    _expand_inspection_fragments(root, fragments, config)
    return ElementTree.tostring(root, encoding="unicode")


def _parse_children(
    children: list[Element],
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool = True,
    path_prefix: str = "",
    in_fragment: bool = False,
) -> list[PolicyNode]:
    out: list[PolicyNode] = []
    occurrences: dict[str, int] = {}
    for child in children:
        occurrences[child.tag] = occurrences.get(child.tag, 0) + 1
        # APIM's base marker controls the containing section; it is not a
        # policy statement that can be deferred inside choose branches.
        if child.tag == "base" and not allow_base:
            raise HTTPException(status_code=500, detail="base element is only allowed directly inside a policy section")
        if in_fragment and child.tag in {"base", "include-fragment"}:
            detail = "base" if child.tag == "base" else "another fragment"
            raise HTTPException(status_code=500, detail=f"policy fragment cannot contain {detail}")
        if child.tag == "include-fragment":
            out.extend(
                _parse_included_fragment(
                    child,
                    policy_fragments=policy_fragments,
                    section_name=section_name,
                    seen_fragments=seen_fragments,
                    allow_base=allow_base,
                    path_prefix=path_prefix,
                )
            )
            continue
        component = f"{child.tag}[{occurrences[child.tag]}]"
        path = f"{path_prefix}\\{component}" if path_prefix else ""
        out.append(
            _parse_node(
                child,
                policy_fragments=policy_fragments,
                section_name=section_name,
                seen_fragments=seen_fragments,
                path=path,
                path_component=component,
                in_fragment=in_fragment,
            )
        )
    return out


def _parse_included_fragment(
    child: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    allow_base: bool,
    path_prefix: str,
) -> list[PolicyNode]:
    if not (child.attrib.get("fragment-id") or "").strip():
        raise HTTPException(status_code=500, detail="include-fragment requires fragment-id")
    _reject_unknown_attributes(child, {"fragment-id"}, "include-fragment")
    fragment_id = (child.attrib.get("fragment-id") or "").strip()
    if is_apim_expression(fragment_id):
        raise HTTPException(status_code=500, detail="include-fragment fragment-id does not allow expressions")
    if fragment_id in seen_fragments:
        raise HTTPException(status_code=500, detail=f"Circular policy fragment include: {fragment_id}")
    fragment_xml = policy_fragments.get(fragment_id)
    if fragment_xml is None:
        raise HTTPException(status_code=500, detail=f"Unknown policy fragment: {fragment_id}")
    return _parse_children(
        _fragment_elements(fragment_xml, section_name=section_name),
        policy_fragments=policy_fragments,
        section_name=section_name,
        seen_fragments=seen_fragments | {fragment_id},
        allow_base=allow_base,
        path_prefix=path_prefix,
        in_fragment=True,
    )


# Policy elements whose parser needs nothing but the element itself. Some Azure
# elements have two spellings (the vendor-neutral `llm-*` and the older
# `azure-openai-*`); both map to the same parser rather than to two nodes.
_ELEMENT_PARSERS: dict[str, Callable[[Element], PolicyNode]] = {
    "set-header": _parse_set_header,
    "authentication-basic": _parse_authentication_basic,
    "authentication-managed-identity": _parse_authentication_managed_identity,
    "authentication-certificate": _parse_authentication_certificate,
    "set-variable": _parse_set_variable,
    "set-query-parameter": _parse_set_query_parameter,
    "set-body": _parse_set_body,
    "rewrite-uri": _parse_rewrite_uri,
    "check-header": _parse_check_header,
    "ip-filter": _parse_ip_filter,
    "cors": _parse_cors,
    "rate-limit": _parse_rate_limit,
    "rate-limit-by-key": _parse_rate_limit_by_key,
    "quota": _parse_quota,
    "quota-by-key": _parse_quota_by_key,
    "llm-token-limit": _parse_llm_token_limit,
    "azure-openai-token-limit": _parse_llm_token_limit,
    "llm-emit-token-metric": _parse_llm_emit_token_metric,
    "azure-openai-emit-token-metric": _parse_llm_emit_token_metric,
    "emit-metric": _parse_emit_metric,
    "validate-content": _parse_validate_content,
    "validate-parameters": _parse_validate_parameters,
    "validate-headers": _parse_validate_headers,
    "validate-status-code": _parse_validate_status_code,
    "cache-lookup": _parse_cache_lookup,
    "cache-store": _parse_cache_store,
    "cache-lookup-value": _parse_cache_lookup_value,
    "cache-store-value": _parse_cache_store_value,
    "cache-remove-value": _parse_cache_remove_value,
    "return-response": _parse_return_response,
    "mock-response": _parse_mock_response,
    "validate-jwt": _parse_validate_jwt,
    "validate-azure-ad-token": _parse_validate_azure_ad_token,
    "set-backend-service": _parse_set_backend_service,
    "forward-request": _parse_forward_request,
    "send-request": _parse_send_request,
}

# Elements that carry no attributes worth reading.
_CONSTANT_ELEMENTS: dict[str, Callable[[], PolicyNode]] = {
    "base": NoOp,
}


def _refuse_mistyped_expressions(el: Element) -> None:
    """Fail the policy as a live gateway's compiler would for an expression of the wrong type."""
    problem = element_type_error(el)
    if problem:
        raise HTTPException(status_code=500, detail=problem)


def _parse_node(
    el: Element,
    *,
    policy_fragments: dict[str, str],
    section_name: str,
    seen_fragments: set[str],
    path: str,
    path_component: str,
    in_fragment: bool,
) -> PolicyNode:
    """One policy element to one node.

    `choose` and `retry` are the only elements that contain other elements, so
    they are the only ones that need the fragment table and the recursion guard.
    """
    tag = el.tag
    catalogued = policy_element(tag)
    if catalogued is None:
        raise HTTPException(500, f"Unsupported policy element: {tag}")
    if section_name not in catalogued.sections:
        if tag == "forward-request":
            raise HTTPException(status_code=500, detail="forward-request is only supported in the backend section")
        raise HTTPException(status_code=500, detail=f"{tag} is not allowed in {section_name} section")
    _refuse_mistyped_expressions(el)
    constant = _CONSTANT_ELEMENTS.get(tag)
    if constant is not None:
        return _annotate_policy_node(constant(), policy_id=el.attrib.get("id"), path=path)
    if tag == "choose":
        node = _parse_choose(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path,
            path_component=path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    if tag == "retry":
        node = _parse_retry(
            el,
            policy_fragments=policy_fragments,
            section_name=section_name,
            seen_fragments=seen_fragments,
            path=path or path_component,
            in_fragment=in_fragment,
        )
        return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)
    parser = _ELEMENT_PARSERS.get(tag)
    if parser is None:
        return _parse_extension(el, path)

    return _annotate_policy_node(parser(el), policy_id=el.attrib.get("id"), path=path)


def _extension_parsers() -> tuple[Any, ...]:
    from app.diagnostic_logging import parse_trace_policy
    from app.policy_certificates import parse_certificate_policy
    from app.policy_content_safety import parse_content_safety_policy
    from app.policy_messaging import parse_messaging_policy
    from app.policy_semantic_cache import parse_semantic_cache_policy
    from app.policy_transforms import parse_transform_policy
    from app.policy_xml_json import parse_xml_json_policy

    return (
        parse_certificate_policy,
        parse_messaging_policy,
        parse_transform_policy,
        parse_xml_json_policy,
        parse_trace_policy,
        parse_content_safety_policy,
        parse_semantic_cache_policy,
    )


def _parse_extension(el, path):
    try:
        node = None
        for parser in _extension_parsers():
            node = parser(el)
            if node is not None:
                break
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from exc
    if node is None:
        raise HTTPException(500, f"Unsupported policy element: {el.tag}")
    return _annotate_policy_node(node, policy_id=el.attrib.get("id"), path=path)


def _iter_policy_nodes(nodes: list[PolicyNode]) -> Iterator[PolicyNode]:
    for node in nodes:
        yield node
        if isinstance(node, Choose):
            for _condition, steps in node.branches:
                yield from _iter_policy_nodes(steps)
            yield from _iter_policy_nodes(node.otherwise)
        if isinstance(node, Retry):
            yield from _iter_policy_nodes(node.steps)


def _validate_section_structure(name: str, nodes: list[PolicyNode]) -> None:
    non_base = [node for node in nodes if not isinstance(node, NoOp)]
    if name == "backend" and len(non_base) > 1:
        raise HTTPException(status_code=500, detail="backend section allows only one policy element")
    counts = Counter(element_name(node) for node in _iter_policy_nodes(non_base))
    for element in CATALOGUE:
        if element.once_per_section and counts[element.name] > 1:
            raise HTTPException(status_code=500, detail=f"{element.name} can be used only once per section")


def _resolve_policy_fragment_named_values(policy_fragments: dict[str, str], config: GatewayConfig) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for fragment_id, fragment_xml in policy_fragments.items():
        validate_named_value_references(fragment_xml, config)
        try:
            root = parse_policy_xml(fragment_xml)
        except ElementTree.ParseError:
            try:
                root = parse_policy_xml(f"<fragment>{fragment_xml}</fragment>")
            except ElementTree.ParseError:
                resolved[fragment_id] = fragment_xml
                continue
        _resolve_policy_tree_named_values(root, config)
        resolved[fragment_id] = ElementTree.tostring(root, encoding="unicode")
    return resolved


def parse_policies_xml(
    xml: str,
    *,
    policy_fragments: dict[str, str] | None = None,
    gateway_config: GatewayConfig | None = None,
) -> PolicyDocument:
    if gateway_config is not None:
        validate_named_value_references(xml, gateway_config)
        policy_fragments = _resolve_policy_fragment_named_values(policy_fragments or {}, gateway_config)
    try:
        root = parse_policy_xml(xml)
    except ElementTree.ParseError as exc:
        raise HTTPException(status_code=500, detail="Invalid policies XML") from exc
    if root.tag != "policies":
        raise HTTPException(status_code=500, detail="Policies XML must have <policies> root")
    if gateway_config is not None:
        _resolve_policy_tree_named_values(root, gateway_config)

    fragments = policy_fragments or {}
    sections_present: set[str] = set()

    def section(name: str) -> list[PolicyNode]:
        sec = root.find(name)
        if sec is None:
            return []
        sections_present.add(name)
        nodes = _parse_children(list(sec), policy_fragments=fragments, section_name=name, seen_fragments=set())
        _validate_section_structure(name, nodes)
        return nodes

    return PolicyDocument(
        inbound=section("inbound"),
        backend=section("backend"),
        outbound=section("outbound"),
        on_error=section("on-error"),
        sections_present=frozenset(sections_present),
        named_values_resolved=gateway_config is not None,
    )


async def _load_openid_configuration(url: str, runtime: PolicyRuntime) -> tuple[dict[str, Any], dict[str, Any]]:
    now = runtime.clock() if runtime.clock is not None else time.monotonic()
    cached = runtime.openid_cache.get(url)
    if cached is not None:
        cached_at, metadata, jwks = cached
        if now - cached_at < 3600:
            return metadata, jwks
        runtime.openid_cache.pop(url, None)
    if runtime.http_client is None:
        raise HTTPException(status_code=500, detail="validate-jwt requires an HTTP client")
    metadata_response = await runtime.http_client.get(url, timeout=runtime.timeout_seconds)
    metadata_response.raise_for_status()
    metadata = metadata_response.json()
    if not isinstance(metadata, dict) or not metadata.get("jwks_uri"):
        raise HTTPException(status_code=500, detail="Invalid openid-config document")
    jwks_response = await runtime.http_client.get(str(metadata["jwks_uri"]), timeout=runtime.timeout_seconds)
    jwks_response.raise_for_status()
    jwks = jwks_response.json()
    if not isinstance(jwks, dict):
        raise HTTPException(status_code=500, detail="Invalid JWKS document")
    runtime.openid_cache[url] = (now, metadata, jwks)
    return metadata, jwks


async def _apply_steps_async(
    steps: list[PolicyNode],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    for step in steps:
        _set_policy_execution_context(req, step)
        out = await step.apply_async(req, runtime)
        if out is not None:
            return out
    return None


def _set_policy_execution_context(req: PolicyRequest, step: PolicyNode) -> None:
    req.variables["_policy_step"] = element_name(step)
    req.variables["_policy_path"] = str(getattr(step, "_policy_path", "") or "")
    req.variables["_policy_id"] = str(getattr(step, "_policy_id", "") or "")


ScopedStep = tuple[str, PolicyNode]


def _replace_base_steps(local: list[PolicyNode], parent: list[ScopedStep], scope: str) -> list[ScopedStep]:
    """Replace each direct base marker with the effective parent steps."""
    out: list[ScopedStep] = []
    for step in local:
        if isinstance(step, NoOp):
            out.extend(parent)
        else:
            out.append((scope, step))
    return out


def _effective_section_steps(docs: list[PolicyDocument], section_name: str) -> list[ScopedStep]:
    """Resolve one section across the broad-to-narrow document stack.

    Each step keeps the scope of the document that authored it.
    """
    effective: list[ScopedStep] = []
    section_key = "on-error" if section_name == "on_error" else section_name
    for doc in docs:
        # A section present without base drops the parent. An omitted section
        # is taken as the default, which Learn says includes base in every
        # section; the page doesn't state the omitted case outright.
        # https://learn.microsoft.com/en-us/azure/api-management/set-edit-policies
        if section_key not in doc.sections_present:
            continue
        local = getattr(doc, section_name.replace("-", "_"))
        if any(isinstance(step, NoOp) for step in local):
            effective = _replace_base_steps(local, effective, doc.scope)
        else:
            effective = [(doc.scope, step) for step in local]
    return effective


async def _apply_section_async(
    docs: list[PolicyDocument],
    section_name: str,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    if runtime is not None:
        runtime.policy_named_values_resolved = bool(docs) and all(doc.named_values_resolved for doc in docs)
    for scope, step in _effective_section_steps(docs, section_name):
        req.variables["_policy_scope"] = scope
        _set_policy_execution_context(req, step)
        out = await step.apply_async(req, runtime)
        if out is not None:
            return out
    return None


def _reads_response_body(step: PolicyNode) -> bool:
    if isinstance(step, Choose):
        nested = [item for _cond, steps in step.branches for item in steps] + list(step.otherwise)
        return any(_reads_response_body(item) for item in nested)
    if isinstance(step, Retry):
        return any(_reads_response_body(item) for item in step.steps)
    from app.policy_content_safety import LlmContentSafety
    from app.policy_messaging import LogToEventHub, SendOneWayRequest, SendServiceBusMessage
    from app.policy_semantic_cache import LlmSemanticCacheStore
    from app.policy_transforms import FindAndReplace
    from app.policy_xml_json import JsonToXml, XmlToJson

    return isinstance(
        step,
        SetBody
        | ValidateContent
        | FindAndReplace
        | XmlToJson
        | JsonToXml
        | LogToEventHub
        | SendServiceBusMessage
        | SendOneWayRequest
        | LlmContentSafety
        | LlmSemanticCacheStore,
    )


def outbound_reads_response_body(docs: list[PolicyDocument]) -> bool:
    """Whether an outbound step needs the response body in memory.

    Streaming leaves the body unread, so set-body and validate-content would see
    nothing unless the gateway buffers first.
    """
    return any(_reads_response_body(step) for _scope, step in _effective_section_steps(docs, "outbound"))


async def apply_inbound_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "inbound"
    return await _apply_section_async(docs, "inbound", req, runtime)


async def apply_backend_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "backend"
    if runtime is not None:
        for name, value in runtime.backend_variable_initializers:
            req.variables[name] = value
            _record_variable_write(runtime, name, value, "llm-token-limit")
        runtime.backend_variable_initializers.clear()
    return await _apply_section_async(docs, "backend", req, runtime)


async def apply_outbound_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    """Run the outbound section; a returned spec replaces the response.

    return-response and mock-response are valid in outbound and end the section.
    https://learn.microsoft.com/en-us/azure/api-management/return-response-policy
    """
    req.section = "outbound"
    return await _apply_section_async(docs, "outbound", req, runtime)


async def apply_on_error_async(
    docs: list[PolicyDocument],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    req.section = "on-error"
    return await _apply_section_async(docs, "on_error", req, runtime)


def finalize_deferred_actions(req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
    if runtime is None or not runtime.deferred_actions:
        apply_pending_response_headers(req, _response_header_target(req))
        return
    actions = list(runtime.deferred_actions)
    runtime.deferred_actions.clear()
    for action in actions:
        action.finalize(req, runtime)
    apply_pending_response_headers(req, _response_header_target(req))


def apply_inbound(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_inbound_async(docs, req, runtime))


def apply_backend(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_backend_async(docs, req, runtime))


def apply_outbound(
    docs: list[PolicyDocument],
    *,
    headers: dict[str, str],
    variables: dict[str, Any] | None = None,
    response_status_code: int | None = None,
    response_body: bytes = b"",
    response_media_type: str | None = None,
    runtime: PolicyRuntime | None = None,
) -> None:
    req = PolicyRequest(
        method="GET",
        path="/",
        query={},
        headers=headers,
        variables=variables or {},
        response_status_code=response_status_code,
        response_headers=headers,
        response_body=response_body,
        response_media_type=response_media_type,
    )
    asyncio.run(apply_outbound_async(docs, req, runtime))
    finalize_deferred_actions(req, runtime)
    headers.clear()
    if isinstance(headers, MultiValueMap):
        for name, values in req.headers.as_dict_lists().items():
            headers.set_list(name, values)
    else:
        headers.update(dict(req.headers))


def apply_on_error(
    docs: list[PolicyDocument], req: PolicyRequest, runtime: PolicyRuntime | None = None
) -> ResponseSpec | None:
    return asyncio.run(apply_on_error_async(docs, req, runtime))
