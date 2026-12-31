"""APIM request pipeline.

Product grant, policy stacking, backend pick, cache, retry, and trace attach
live here. ``create_app`` stays the composer; the HTTP catch-all is an adapter.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from email.utils import formatdate, parsedate_to_datetime
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, quote, unquote

import httpx
from fastapi import HTTPException, Request, Response

from app import trace_entries
from app.apim_expr_context import operation_members, product_members, subscription_members, user_members
from app.backend_pool import (
    apply_backend_credentials,
    backend_connection_failure_matches,
    backend_failure_condition_matches,
    pool_member_breaker,
    record_backend_result,
    render_backend_value,
    select_pool_member,
)
from app.config import (
    MANAGED_GATEWAY_ID,
    BackendCircuitBreakerConfig,
    BackendConfig,
    GatewayConfig,
    RouteConfig,
    SubscriptionScope,
)
from app.diagnostic_logging import capture_stage, logs_response_body
from app.effective_policy import stacked_policy_scopes
from app.gateway_errors import (
    INVALID_SUBSCRIPTION_KEY_MESSAGE,
    MISSING_SUBSCRIPTION_KEY_MESSAGE,
    GatewayError,
    gateway_error_body,
    subscription_key_error,
)
from app.gateway_logs import note, note_last_error, without_query
from app.graphql_errors import UnreadableGraphQLRequest
from app.http_protocol import RAW_HEADER_NAMES
from app.named_values import mask_secret_data
from app.policy import (
    MultiValueMap,
    PolicyRequest,
    PolicyRuntime,
    PolicyTraceCollector,
    ResponseSpec,
    Retry,
    _record_step,
    apply_backend_async,
    apply_cors_before_key_check,
    apply_inbound_async,
    apply_on_error_async,
    apply_outbound_async,
    finalize_deferred_actions,
    outbound_reads_response_body,
    parse_policies_xml,
    retry_sleep,
)
from app.policy_cache import cache_hit_reply, outbound_after_cache_store
from app.policy_callouts import build_outgoing_request
from app.policy_errors import (
    CircuitOpenError,
    ForwardBodyError,
    LastError,
    build_last_error,
    connection_last_error,
    exception_last_error,
    response_last_error,
)
from app.policy_flow import PENDING_SLOT_RELEASES
from app.policy_model import abandoned_by_wait, blank_header_value
from app.policy_throttling import forget_forwarded_request, note_forwarded_request
from app.policy_values import apply_pending_response_headers
from app.proxy import (
    INTERNAL_UPSTREAM_HEADERS,
    api_admits_request,
    apply_claim_headers,
    build_upstream_headers,
    hop_by_hop_headers,
    resolve_route,
)
from app.security import (
    AuthContext,
    authenticate_request,
    get_subscription_identity_optional,
    route_has_open_product,
    route_subscription_required,
    sent_subscription_key,
    subscription_bypassed,
    validate_client_certificate,
)
from app.upstream_stream import UpstreamStreamingResponse, raw_body_chunks, send_to_backend
from app.workspaces import route_workspace, subscription_workspace, workspaces_enabled

APIM_ROUTE_NAME_ATTR = "apim.route.name"
APIM_CACHE_RESULT_ATTR = "apim.cache.result"
APIM_BACKEND_ID_ATTR = "apim.backend.id"
APIM_TRACE_REQUESTED_ATTR = "apim.trace.requested"
APIM_RESULT_REASON_ATTR = "apim.result.reason"
APIM_UPSTREAM_ATTEMPTS_ATTR = "apim.upstream.attempts"


def extract_scopes(claims: dict) -> set[str]:
    scopes: set[str] = set()
    raw = claims.get("scope") or claims.get("scp")
    if isinstance(raw, str):
        scopes.update(s for s in raw.split() if s)
    if isinstance(raw, list):
        scopes.update(str(s) for s in raw if s)
    return scopes


def _roles_in(value: Any) -> set[str]:
    """Roles from one claim value, which may be a single role or a list of them."""
    if isinstance(value, str) and value:
        return {value}
    if isinstance(value, list):
        return {str(role) for role in value if role}
    return set()


def _role_claim_sources(claims: dict) -> Iterator[Any]:
    """Every place an identity provider might have put roles.

    Three shapes in the wild: a top-level `roles`, Keycloak's realm-wide
    `realm_access.roles`, and its per-client `resource_access.<client>.roles`.
    """
    yield claims.get("roles")

    realm_access = claims.get("realm_access")
    if isinstance(realm_access, dict):
        yield realm_access.get("roles")

    resource_access = claims.get("resource_access")
    if isinstance(resource_access, dict):
        for entry in resource_access.values():
            if isinstance(entry, dict):
                yield entry.get("roles")


def extract_roles(claims: dict) -> set[str]:
    """The union of every role claim, whichever shape the issuer used."""
    return set().union(*(_roles_in(source) for source in _role_claim_sources(claims)))


def allowed_products_for_route(route: RouteConfig) -> list[str]:
    if route.products:
        return list(route.products)
    if route.product:
        return [route.product]
    return []


def effective_product_id_for_call(
    cfg: GatewayConfig,
    route: RouteConfig,
    allowed_products: list[str],
    auth: AuthContext,
) -> str:
    """The product whose policies run: the key's own, or the open product when no key applies.

    A key for this API or for all APIs carries no product. One for another API
    or another product is no use here, so a live gateway served the open
    product (2026-12-17, tests/test_live_products.py).
    """
    if not allowed_products:
        return ""
    non_product_scopes = {SubscriptionScope.Api, SubscriptionScope.AllApis, SubscriptionScope.Service}
    if auth.subscription_scope in non_product_scopes and _subscription_scope_applies(
        route, auth, allowed_products, cfg
    ):
        return ""
    if auth.subscription is not None:
        granted = set(auth.subscription_products)
        matched = next((p for p in allowed_products if p in granted), "")
        if matched:
            return matched
    open_products = [p for p in allowed_products if (cfg.products.get(p) and not cfg.products[p].require_subscription)]
    return open_products[0] if open_products else ""


def _subscription_scope_applies(
    route: RouteConfig, auth: AuthContext, allowed_products: list[str], cfg: GatewayConfig | None = None
) -> bool:
    """Whether an accepted subscription covers this API or product.

    API Management accepts API-, all-APIs-, and service-scoped subscriptions
    without a product association, and does not apply product policy for them:
    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    An all-APIs subscription covers the APIs of its own owner only: a workspace
    subscription its workspace's APIs, a service-level one the service-level APIs.
    """
    if auth.subscription is None:
        return False
    if auth.subscription_scope == SubscriptionScope.Api:
        return auth.subscription_api_id == route.api_id
    if auth.subscription_scope == SubscriptionScope.AllApis:
        if cfg is None or not workspaces_enabled(cfg):
            return True
        return subscription_workspace(cfg, auth.subscription.id) == route_workspace(cfg, route)
    if auth.subscription_scope == SubscriptionScope.Service:
        return True
    # Identity-only keys predate scoped subscriptions and remain a local
    # compatibility mode; they have no APIM scope to validate.
    if auth.subscription_scope is None and not auth.subscription_products:
        return True
    return bool(set(allowed_products).intersection(auth.subscription_products))


def _enforce_non_product_scope(
    route: RouteConfig,
    auth: AuthContext,
    allowed_products: list[str],
    cfg: GatewayConfig,
    request: Request | None,
) -> bool:
    """Validate and consume an API-, all-APIs-, or service-scoped key."""
    non_product_scopes = {SubscriptionScope.Api, SubscriptionScope.AllApis, SubscriptionScope.Service}
    if auth.subscription is None or auth.subscription_scope not in non_product_scopes:
        return False
    if not _subscription_scope_applies(route, auth, allowed_products, cfg):
        if route_has_open_product(cfg, route):
            return False
        raise subscription_key_error(request, cfg, route, missing=False)
    return True


def _subscription_required(cfg: GatewayConfig, allowed_products: list[str], bypassed: bool) -> bool:
    """Whether a call must present a key: only when every associated product requires one.

    One open product is enough to serve a keyless request (APIM: "An API can be
    associated with at most one open product"). Product publication controls
    developer-portal discovery, not gateway access:
    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-add-products
    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    """
    if bypassed:
        return False
    products = (cfg.products.get(p) for p in allowed_products)
    return all(product.require_subscription if product else True for product in products)


def _reject_key_scoped_elsewhere(
    cfg: GatewayConfig,
    route: RouteConfig,
    auth: AuthContext,
    allowed_products: list[str],
    request: Request | None,
    should_reject: bool,
) -> None:
    """Deny a valid key whose scope does not cover this API.

    With an open product, a live gateway ignored a key for another product or
    another API and served the call in the open product's context (2026-12-17,
    tests/test_live_products.py). The third row of Microsoft's summary table
    says it denies both.
    https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
    Keys with no APIM scope (identity-only compatibility keys) carry no scope
    to check.
    """
    if not should_reject or auth.subscription is None or not route_subscription_required(cfg, route):
        return
    if auth.subscription_scope is None and not auth.subscription_products:
        return
    if route_has_open_product(cfg, route):
        return
    if not _subscription_scope_applies(route, auth, allowed_products, cfg):
        raise subscription_key_error(request, cfg, route, missing=False)


def _require_granting_subscription(
    cfg: GatewayConfig, route: RouteConfig, auth: AuthContext, allowed_products: list[str], request: Request | None
) -> None:
    if auth.subscription is None:
        raise subscription_key_error(request, cfg, route, missing=True)
    if not set(allowed_products).intersection(auth.subscription_products):
        raise subscription_key_error(request, cfg, route, missing=False)


def enforce_product_grant(
    cfg: GatewayConfig,
    route: RouteConfig,
    auth: AuthContext,
    *,
    subscription_is_bypassed: bool,
    request: Request | None = None,
) -> str:
    allowed_products = allowed_products_for_route(route)
    if route.subscription_required is False:
        # Azure admits any key here, or none, and never denies one scoped elsewhere:
        # https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions
        return effective_product_id_for_call(cfg, route, allowed_products, auth)
    if not allowed_products:
        _reject_key_scoped_elsewhere(
            cfg,
            route,
            auth,
            allowed_products,
            request,
            should_reject=route_subscription_required(cfg, route) and not subscription_is_bypassed,
        )
        if route.subscription_required and not subscription_is_bypassed and auth.subscription is None:
            # The API itself requires a subscription and no product can grant
            # one, so only an API-, all-APIs- or service-scoped key admits it.
            raise subscription_key_error(request, cfg, route, missing=True)
        _enforce_non_product_scope(route, auth, allowed_products, cfg, request)
        return ""

    if _enforce_non_product_scope(route, auth, allowed_products, cfg, request):
        return ""

    require_sub = _subscription_required(cfg, allowed_products, subscription_is_bypassed)
    _reject_key_scoped_elsewhere(
        cfg,
        route,
        auth,
        allowed_products,
        request,
        should_reject=not require_sub,
    )
    if require_sub:
        _require_granting_subscription(cfg, route, auth, allowed_products, request)

    return effective_product_id_for_call(cfg, route, allowed_products, auth) or allowed_products[0]


def enforce_route_authz(route: RouteConfig, claims: dict[str, Any]) -> None:
    if route.authz is None:
        return
    scopes = extract_scopes(claims)
    roles = extract_roles(claims)
    if route.authz.required_scopes and not set(route.authz.required_scopes).issubset(scopes):
        raise HTTPException(status_code=403, detail="Missing required scope")
    if route.authz.required_roles and not set(route.authz.required_roles).issubset(roles):
        raise HTTPException(status_code=403, detail="Missing required role")
    for key, expected in route.authz.required_claims.items():
        actual = claims.get(key)
        if actual is None or str(actual) != expected:
            raise HTTPException(status_code=403, detail="Missing required claim")


def trace_payload(
    *,
    trace_base: dict[str, Any],
    trace_collector: PolicyTraceCollector | None,
    cfg: GatewayConfig,
    extra: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        **trace_base,
        "policy_steps": trace_collector.steps if trace_collector else [],
        "policy_variable_writes": trace_collector.variable_writes if trace_collector else [],
        "jwt_validations": trace_collector.jwt_validations if trace_collector else [],
        "send_requests": trace_collector.send_requests if trace_collector else [],
        "selected_backend": trace_collector.selected_backend if trace_collector else None,
        **extra,
    }
    masked = mask_secret_data(payload, cfg)
    if "api_id" in trace_base:
        # Resource ownership is authoritative metadata, never policy-controlled or redacted.
        masked["api_id"] = trace_base["api_id"]
    return masked


def request_cache_key(
    *,
    method: str,
    upstream_url: str,
    query: dict[str, str],
    authorization: str,
    subscription_key: str,
) -> str:
    payload = json.dumps(
        {
            "method": method,
            "upstream_url": upstream_url,
            "query": query,
            "authorization": authorization,
            "subscription_key": subscription_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _store_trace(trace_store: dict[str, Any], trace_id: str | None, payload: dict[str, Any]) -> None:
    if not trace_id:
        return
    while len(trace_store) >= 1000:
        trace_store.pop(next(iter(trace_store)))
    trace_store[trace_id] = {
        "trace_id": trace_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **payload,
    }


def attach_trace(
    headers: MutableMapping[str, str],
    *,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: PolicyTraceCollector | None,
    cfg: GatewayConfig,
    extra: dict[str, Any],
) -> None:
    if not trace_id:
        return
    trace = trace_payload(
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra=extra,
    )
    headers["x-apim-trace-id"] = trace_id
    headers["x-apim-trace"] = base64.b64encode(json.dumps(trace).encode("utf-8")).decode("utf-8")
    if trace_collector is not None:
        # Kept beside the local trace for listTrace, and out of the response header.
        sent = trace_entries.entry(
            trace_collector.started, "outbound", "transfer-response", trace_entries.TRANSFER_RESPONSE
        )
        trace = {**trace, "trace_entries": mask_secret_data([*trace_collector.entries, sent], cfg)}
    _store_trace(trace_store, trace_id, trace)


# What a live gateway did not pass to the backend (2026-12-11). Keep-Alive, TE, Upgrade, Proxy-*, a header
# named in Connection, X-Forwarded-* and Forwarded all reached it.
_NOT_FORWARDED = frozenset({"connection", "expect", "host", "content-length", "transfer-encoding"})
# Values a live gateway forwarded as written; it rewrote other headers as comma lists without spaces.
_NOT_COMMA_LISTS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "date",
        "expires",
        "if-modified-since",
        "if-unmodified-since",
        "if-range",
        "last-modified",
        "retry-after",
        "user-agent",
    }
)


# Backend reply headers whose values may hold a comma that is not a list separator.
_VALUES_AS_SENT = _NOT_COMMA_LISTS | {
    "cache-control",
    "content-disposition",
    "content-type",
    "link",
    "location",
    "set-cookie",
    "warning",
    "www-authenticate",
}
# Reply headers a live gateway kept as separate lines; it joined other repeated ones with `,` (2026-12-11).
_SEPARATE_REPLY_LINES = frozenset({"set-cookie", "content-type"})


def _live_reply_pairs(pairs: list[tuple[str, str]], *, no_content: bool) -> list[tuple[str, str]]:
    """Reply headers laid out as a live gateway sent them (2026-12-11).

    An empty value was left out; with `no_content`, a 204 or 304 to anything
    but a HEAD, so were Content-Type and Content-Encoding; repeated headers
    became one comma-separated line except Set-Cookie and Content-Type.
    """
    dropped = {"content-type", "content-encoding"}
    joined: dict[str, int] = {}
    out: list[tuple[str, str]] = []
    for name, raw in pairs:
        # A policy's value may end in a space, which is not part of a header's value on the wire.
        lower, value = name.lower(), raw.strip(" \t")
        if blank_header_value(raw) or (no_content and lower in dropped):
            continue
        if lower in joined and lower not in _SEPARATE_REPLY_LINES:
            index = joined[lower]
            out[index] = (out[index][0], f"{out[index][1]},{value}")
            continue
        joined[lower] = len(out)
        out.append((name, value))
    return out


def _response_with_headers(
    *,
    content: bytes,
    status_code: int,
    headers: Mapping[str, str],
    media_type: str | None,
    head_reply: bool = False,
    relayed: bool = False,
) -> Response:
    if status_code in {204, 304}:
        content = b""  # a live gateway sent no body with these, even one a policy set
    response = Response(content=content, status_code=status_code, media_type=media_type)
    pairs = headers.as_header_pairs(to_caller=True) if isinstance(headers, MultiValueMap) else list(headers.items())
    # A HEAD kept both headers, from the backend or a policy, on a 204 and a 304 alike (2026-12-15).
    pairs = _live_reply_pairs(pairs, no_content=status_code in {204, 304} and not head_reply)
    if (
        not (head_reply and relayed)  # a backend's reply to a HEAD was not given a Content-Length (2026-12-15)
        and not any(name.lower() == "content-length" for name, _ in pairs)
        and status_code not in {204, 304}
        and not 100 <= status_code < 200
    ):
        pairs.append(("content-length", str(len(content))))
    response.raw_headers = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in pairs]
    return response


def _copy_headers(headers: Mapping[str, str]) -> dict[str, str] | MultiValueMap:
    return headers.copy() if isinstance(headers, MultiValueMap) else dict(headers)


def _without_content_length(headers: Mapping[str, str]) -> dict[str, str] | MultiValueMap:
    """A copy for a body that changed. A repeated header stays repeated: joined, two Set-Cookie lines are one broken cookie."""
    kept = _copy_headers(headers)
    for name in [name for name in kept if name.lower() == "content-length"]:
        del kept[name]
    return kept


def cached_gateway_response(
    *,
    cached: tuple[float, int, dict[str, str], str | None, bytes] | None,
    request: Request,
    route_name: str,
    policy_req: PolicyRequest,
    policy_runtime: PolicyRuntime,
    trace_base: dict[str, Any],
    trace_collector: PolicyTraceCollector | None,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
) -> Response | None:
    if cached is None:
        return None

    expires_at, cached_status, cached_headers, cached_media_type, cached_body = cached
    if time.time() >= expires_at:
        return None

    if not isinstance(cached_status, int) or not (100 <= cached_status <= 599):
        return None

    body_bytes = bytes(cached_body)
    out_headers = _copy_headers(cached_headers)
    media_type = (
        cached_media_type if cached_media_type is None or isinstance(cached_media_type, str) else str(cached_media_type)
    )

    request.state.apim_cache_result = "hit"
    request.state.apim_result_reason = "cache_hit"
    request.state.apim_upstream_attempts = 0
    gateway_metrics.cache_events.add(
        1,
        {
            APIM_ROUTE_NAME_ATTR: route_name,
            APIM_CACHE_RESULT_ATTR: "hit",
            "http.request.method": request.method,
        },
    )
    from app.telemetry import set_current_span_attributes

    set_current_span_attributes(
        **{
            APIM_CACHE_RESULT_ATTR: "hit",
            APIM_RESULT_REASON_ATTR: "cache_hit",
            APIM_UPSTREAM_ATTEMPTS_ATTR: 0,
        }
    )
    final_req = PolicyRequest(
        method=policy_req.method,
        path=policy_req.path,
        query=policy_req.query.copy(),
        headers=policy_req.headers.copy(),
        variables=policy_req.variables,
        policy_variables=policy_req.policy_variables,
        body=policy_req.body,
        response_status_code=cached_status,
        response_headers=out_headers,
        response_body=body_bytes,
        response_media_type=media_type,
    )
    finalize_deferred_actions(final_req, policy_runtime)
    out_headers["x-apim-cache"] = "hit"
    _add_simulator_response_headers(out_headers, cfg, correlation_id)
    attach_trace(
        out_headers,
        trace_id=trace_id,
        trace_store=request.app.state.trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra={
            "attempts": 0,
            "status": cached_status,
            "elapsed_ms": 0,
            "cache": "hit",
        },
    )
    return _response_with_headers(
        content=body_bytes, status_code=cached_status, headers=out_headers, media_type=media_type
    )


def _add_simulator_response_headers(
    headers: MutableMapping[str, str], cfg: GatewayConfig, correlation_id: str | None
) -> None:
    """Add opt-in headers used by simulator demos, not by APIM itself."""
    if not cfg.emit_simulator_response_headers:
        return
    headers.setdefault("x-apim-simulator", "apim-simulator")
    if correlation_id is not None:
        headers.setdefault("x-correlation-id", correlation_id)


def _policy_response(
    *,
    body: bytes,
    status_code: int,
    headers: MutableMapping[str, str],
    media_type: str | None,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: PolicyTraceCollector | None,
    cfg: GatewayConfig,
    extra: dict[str, Any],
    policy_req: PolicyRequest,
    policy_runtime: PolicyRuntime,
) -> Response:
    # Diagnostic logging reads the body a policy answered with.
    policy_req.variables["_diagnostic_response_body"] = body
    finalize_deferred_actions(
        PolicyRequest(
            method=policy_req.method,
            path=policy_req.path,
            query=policy_req.query.copy(),
            headers=policy_req.headers.copy(),
            variables=policy_req.variables,
            policy_variables=policy_req.policy_variables,
            body=policy_req.body,
            response_status_code=status_code,
            response_headers=headers,
            response_body=body,
            response_media_type=media_type,
        ),
        policy_runtime,
    )
    _add_simulator_response_headers(headers, cfg, correlation_id)
    attach_trace(
        headers,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra=extra,
    )
    return _response_with_headers(
        content=body,
        status_code=status_code,
        headers=headers,
        media_type=media_type,
        head_reply=policy_req.method == "HEAD",
    )


@dataclass
class _UpstreamPayload:
    """The upstream response, normalised and buffered if anything needs the body."""

    status_code: int
    headers: dict[str, str] | MultiValueMap
    media_type: str | None
    content: bytes
    buffered: bool


def _relayed_upstream_headers(upstream_response: httpx.Response) -> MultiValueMap:
    headers = MultiValueMap()
    # A live gateway passed a backend's Proxy-Authenticate, TE, Trailer and Upgrade on (2026-12-11).
    excluded = hop_by_hop_headers(upstream_response.headers.get_list("connection")) - {
        "proxy-authenticate",
        "te",
        "trailer",
        "upgrade",
    }
    # Raw names: a live gateway kept the backend's spelling (2026-12-11).
    for raw_name, raw_value in upstream_response.headers.raw:
        name, value = raw_name.decode("latin-1"), raw_value.decode("latin-1")
        lower = name.lower()
        if lower not in excluded:
            if lower not in _VALUES_AS_SENT:
                value = ",".join(part.strip() for part in value.split(","))  # `a, b` reached the caller as `a,b`
            headers.set_list(name, headers.get_list(name, []) + [value])
    return headers


def _header_map(headers: httpx.Headers) -> MultiValueMap:
    """A reply's headers with a repeated one kept repeated."""
    return MultiValueMap({name: headers.get_list(name) for name in headers})


def _add_pool_session_cookie(headers: MultiValueMap, pool: _PoolState) -> None:
    # A live gateway names neither the pool nor the member in its reply (2026-12-11).
    if pool.pool_backend is not None and pool.session_cookie_name and pool.session_id != pool.backend_id:
        # As a live gateway sends it (2026-12-08): the member's ID in Base64, for the API's path.
        value = base64.b64encode(pool.backend_id.encode()).decode()
        cookie = f"{pool.session_cookie_name}={value}; path={pool.session_cookie_path}; secure; httponly"
        headers.set_list("set-cookie", [*headers.get_list("set-cookie", []), cookie])


async def _read_upstream_response(
    *,
    upstream_response: httpx.Response,
    correlation_id: str | None,
    pool: _PoolState,
    cfg: GatewayConfig,
    cache_key: str | None,
    policy_req: PolicyRequest,
    policy_response_cache_active: bool,
    records_body: bool,
) -> _UpstreamPayload:
    """Normalise the upstream response, buffering the body only when needed.

    A live gateway passed each part of a reply on as it came, whatever
    `buffer-response` said (2026-12-15), so the body is read into memory only
    when something downstream must see all of it: the cache, a policy that
    works on the body, or a non-streaming configuration. `buffer-response`
    decides only for a trace or a diagnostic that logs bodies, which on a live
    gateway did not need the body held back.
    """
    headers = _relayed_upstream_headers(upstream_response)
    _add_simulator_response_headers(headers, cfg, correlation_id)
    _add_pool_session_cookie(headers, pool)

    status_code = int(upstream_response.status_code)
    if not (100 <= status_code <= 600):  # a live gateway relayed 600 (2026-12-11); higher is unrecorded
        raise HTTPException(status_code=502, detail="Backend API returned invalid status code")

    requires_buffering = (
        cache_key is not None
        or policy_response_cache_active
        or bool(policy_req.variables.get("_policy_response_buffering_required"))
        or (records_body and bool(policy_req.variables.get("_forward_request_buffer_response")))
        or (status_code >= 400 and bool(policy_req.variables.get("_forward_request_fail_on_error_status_code")))
        or policy_req.method == "HEAD"
        or status_code in {204, 304}
        or not cfg.proxy_streaming
    )
    content = b""
    if requires_buffering:
        # Raw bytes: a live gateway neither decompressed nor recompressed a backend body (2026-12-11).
        content = b"".join([chunk async for chunk in raw_body_chunks(upstream_response)])
        await upstream_response.aclose()

    return _UpstreamPayload(
        status_code=status_code,
        headers=headers,
        media_type=upstream_response.headers.get("content-type"),
        content=content,
        buffered=requires_buffering,
    )


async def _handle_backend_error_status(
    *,
    request: Request,
    cfg: GatewayConfig,
    policy_docs: list[Any],
    policy_req: PolicyRequest,
    policy_runtime: Any,
    upstream_response: httpx.Response,
    upstream: _UpstreamPayload,
    attempts_used: int,
    elapsed_seconds: float,
    trace: _TraceContext,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_id: str | None,
    trace_collector: Any,
    correlation_id: str | None,
) -> Response | None:
    """Apply on-error for a backend status when forward-request asks for it."""
    status_code = upstream.status_code
    if not (400 <= status_code <= 599) or not policy_req.variables.get("_forward_request_fail_on_error_status_code"):
        return None

    failure_req = PolicyRequest(
        method=policy_req.method,
        path=policy_req.path,
        query=policy_req.query.copy(),
        headers=policy_req.headers.copy(),
        variables={
            **policy_req.variables,
            "error": "backend_response_failure",
            # As a live gateway reported it (2026-12-11): no Source, the backend's reason phrase as Message.
            "_last_error": build_last_error(
                source="",
                reason="UnsuccessfulStatusCode",
                message=str(getattr(upstream_response, "reason_phrase", "") or ""),
                scope=str(policy_req.variables.get("_policy_scope") or ""),
                section="backend",
                path=str(policy_req.variables.get("_policy_path") or ""),
                policy_id=str(policy_req.variables.get("_policy_id") or ""),
            ),
        },
        policy_variables=dict(policy_req.policy_variables),
        body=policy_req.body,
        response_status_code=status_code,
        response_headers=_copy_headers(upstream.headers),
        response_body=upstream.content,
        response_media_type=upstream.media_type,
    )
    policy_req.variables["_log_last_error"] = failure_req.variables["_last_error"]
    override = await apply_on_error_async(policy_docs, failure_req, policy_runtime)
    if override is not None:
        request.state.apim_result_reason = "policy_on_error_override"
        return _policy_response(
            body=override.body,
            status_code=override.status_code,
            headers=_copy_headers(override.headers),
            media_type=override.media_type,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
            cfg=cfg,
            extra={
                "attempts": attempts_used,
                "status": override.status_code,
                "elapsed_ms": int(elapsed_seconds * 1000),
                "cache": None,
                "reason": "policy_on_error_override",
            },
            policy_req=failure_req,
            policy_runtime=policy_runtime,
        )

    request.state.apim_result_reason = "backend_response_failure"
    # Without a return-response the caller gets the backend reply as on-error left it.
    return _uncached_response(
        request=request,
        cfg=cfg,
        upstream_response=upstream_response,
        streaming=False,
        status_code=failure_req.response_status_code or status_code,
        response_headers=failure_req.response_headers if failure_req.response_headers is not None else upstream.headers,
        media_type=failure_req.response_media_type,
        content=failure_req.response_body,
        attempts_used=attempts_used,
        elapsed_seconds=elapsed_seconds,
        trace=trace,
        trace_store=trace_store,
        trace_base=trace_base,
    )


def _require_buffering_for_outbound(policy_docs: list[Any], policy_req: PolicyRequest, runtime: PolicyRuntime) -> None:
    """Have the upstream body read when a policy still to run must see or change it."""
    if outbound_reads_response_body(policy_docs, runtime):
        policy_req.variables["_policy_response_buffering_required"] = True


@dataclass
class _OutboundResult:
    """What the outbound stage made of the response."""

    status_code: int
    headers: dict[str, str] | MultiValueMap
    content: bytes
    media_type: str | None
    replaced: bool = False


async def _apply_outbound_policies(
    *,
    policy_docs: list[Any],
    policy_runtime: Any,
    request: Request,
    policy_req: PolicyRequest,
    response_headers: MutableMapping[str, str],
    content: bytes,
    media_type: str | None,
    upstream_status_code: int,
) -> _OutboundResult:
    """Run the outbound stage and return what it made of the response.

    A short-circuit (return-response, mock-response, a validation that prevents)
    replaces the whole response. Otherwise a changed body must not keep the
    upstream Content-Length.
    """
    outbound_req = PolicyRequest(
        method=policy_req.method,
        path=policy_req.path,
        query=policy_req.query.copy(),
        headers=response_headers,
        variables=policy_req.variables,
        policy_variables=policy_req.policy_variables,
        body=policy_req.body,
        response_status_code=upstream_status_code,
        response_headers=response_headers,
        response_body=content,
        response_media_type=media_type,
    )
    spec = await apply_outbound_async(policy_docs, outbound_req, policy_runtime)
    if spec is not None:
        headers = _without_content_length(spec.headers)
        return _OutboundResult(
            spec.status_code, headers, spec.body, spec.media_type or headers.get("content-type"), replaced=True
        )
    headers = outbound_req.headers
    if outbound_req.response_body != content:
        headers = _without_content_length(headers)
    return _OutboundResult(
        outbound_req.response_status_code or upstream_status_code,
        headers,
        outbound_req.response_body,
        outbound_req.response_media_type or media_type,
    )


async def _run_outbound_stage(
    *,
    policy_docs: list[Any],
    policy_runtime: Any,
    request: Request,
    policy_req: PolicyRequest,
    upstream_response: httpx.Response,
    upstream: _UpstreamPayload,
) -> _OutboundResult:
    """Apply outbound policies, if any, to the upstream response."""
    if not policy_docs:
        return _OutboundResult(upstream.status_code, upstream.headers, upstream.content, upstream.media_type)
    outbound = await _apply_outbound_policies(
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        response_headers=upstream.headers,
        content=upstream.content,
        media_type=upstream.media_type,
        upstream_status_code=upstream.status_code,
    )
    if outbound.replaced and not upstream.buffered:
        # The upstream body is never sent, so release the connection.
        await upstream_response.aclose()
    return outbound


def _enforce_authz_with_policy_claims(
    *, request: Request, route: Any, auth: AuthContext, policy_req: PolicyRequest, cfg: GatewayConfig
) -> None:
    """Apply route authorization against the claims policy actually validated.

    A validate-jwt policy can produce a richer claim set than the gateway's own
    authentication did. When it has, those claims are what authorization must
    read, and they are copied onto the upstream headers too.
    """
    effective_claims = auth.claims
    jwt_claims = policy_req.variables.get("_last_jwt_claims")
    if isinstance(jwt_claims, dict):
        effective_claims = jwt_claims
        if cfg.inject_simulator_identity_headers:
            apply_claim_headers(policy_req.headers, effective_claims)

    try:
        enforce_route_authz(route, effective_claims)
    except HTTPException as exc:
        request.state.apim_result_reason = _route_authz_reason(exc)
        raise


def _serve_from_cache(
    *,
    cache_key: str,
    request: Request,
    route: Any,
    policy_req: PolicyRequest,
    policy_runtime: Any,
    trace_base: dict[str, Any],
    trace_collector: Any,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
) -> Response | None:
    """The cached response for this key, or None to go upstream.

    An entry the cache holds but cannot serve (expired, or vary-mismatched) is
    evicted rather than left to be re-checked on every later request.
    """
    cached = request.app.state.cache.get(cache_key)
    if cached is None:
        return None
    cached_response = cached_gateway_response(
        cached=cached,
        request=request,
        route_name=route.name,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        gateway_metrics=gateway_metrics,
        correlation_id=correlation_id,
        trace_id=trace_id,
    )
    if cached_response is None:
        request.app.state.cache.pop(cache_key, None)
    return cached_response


def _serve_cached_exchange(
    *,
    cache_key: str | None,
    request: Request,
    route: Any,
    policy_req: PolicyRequest,
    policy_runtime: Any,
    trace_base: dict[str, Any],
    trace_collector: Any,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
) -> Response | None:
    """Return a cached response when this request has a gateway cache key."""
    if cache_key is None:
        return None
    return _serve_from_cache(
        cache_key=cache_key,
        request=request,
        route=route,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        gateway_metrics=gateway_metrics,
        correlation_id=correlation_id,
        trace_id=trace_id,
    )


@dataclass(frozen=True)
class _AdmittedRequest:
    """A request that passed the gate: it has a route, an identity and a product."""

    resolved: Any
    route: Any
    auth: AuthContext
    effective_product_id: str


def _admit_request(request: Request, cfg: GatewayConfig) -> _AdmittedRequest:
    """Decide whether this call may proceed, and against which product.

    Refusals are annotated with the reason the access log reports before being
    re-raised, so an operator can tell a missing subscription from a
    subscription-scope mismatch without reading the policy. Product state only
    affects developer-portal discovery, as in Azure API Management.
    """
    from app.telemetry import set_current_span_attributes

    validate_client_certificate(request, cfg)

    resolved = resolve_route(cfg, request)
    if resolved is None:
        request.state.apim_result_reason = "no_route"
        raise HTTPException(status_code=404, detail="Resource not found")
    route = resolved.route
    request.state.apim_route_name = route.name
    api = cfg.apis.get(route.api_id or "")
    note(
        request,
        ApiId=route.api_id,
        ApiRevision=api.revision if api else None,
        OperationId=route.operation_id,
        WorkspaceId=route_workspace(cfg, route),
    )

    auth = authenticate_request(request, cfg, request.app.state.oidc_verifiers, route)
    allowed_products = allowed_products_for_route(route)
    try:
        effective_product_id = enforce_product_grant(
            cfg,
            route,
            auth,
            subscription_is_bypassed=subscription_bypassed(request, cfg),
            request=request,
        )
    except HTTPException as exc:
        request.state.apim_result_reason = _product_grant_reason(exc)
        raise

    set_current_span_attributes(
        **{
            APIM_ROUTE_NAME_ATTR: route.name,
            "apim.route.path_prefix": route.path_prefix,
            "apim.subscription.present": auth.subscription is not None,
            "apim.allowed_products.count": len(allowed_products),
            "apim.product.effective": effective_product_id,
        }
    )
    return _AdmittedRequest(resolved=resolved, route=route, auth=auth, effective_product_id=effective_product_id)


@lru_cache(maxsize=16)
def _named_value_env_names(identifiers: tuple[str, ...]) -> frozenset[str]:
    """The environment variable that overrides each named value, by identifier; a pure function of the names."""
    from app.named_values import named_value_env_var

    return frozenset(named_value_env_var(identifier) for identifier in identifiers)


def _named_values_are_dynamic(cfg: GatewayConfig) -> bool:
    """`named_values_are_dynamic`, without rebuilding every value's variable name on every request.

    That function runs a regular expression per named value per request, which
    was a millisecond a call with 1,000 values. The answer is the same: true
    when a value is Key Vault-backed or its override variable is set now. The
    entries and the environment are still read on every call, so an edit or a
    newly set variable counts on the next request; only the names, a function
    of the identifiers, are kept (for the last 16 sets of identifiers).
    tests/test_named_value_dynamic_check.py compares the two.
    """
    named = cfg.named_values
    if not named:
        return False
    if any(entry.value_from_key_vault is not None for entry in named.values()):
        return True
    names = _named_value_env_names(tuple(named))
    environ = os.environ
    if len(names) <= 16:
        return any(name in environ for name in names)
    # Walk the environment instead of testing each name: a miss in os.environ raises and catches KeyError.
    return not names.isdisjoint(environ)


# Parsed documents kept per configuration. A configuration is replaced (and the
# cache with it) on every publish, but a policy text edited in place between
# requests never is, so entries are bounded here instead of by edit count.
POLICY_CACHE_ENTRIES = 1024


def _policy_document_stack(
    cfg: GatewayConfig, route: Any, effective_product_id: str, policy_cache: dict[Any, Any]
) -> list[Any]:
    """Parse the global -> product -> API -> operation policy stack, once each.

    Parsing is memoised on the XML plus the fragment table, because the same
    documents are re-parsed on every single request otherwise. A document is
    reparsed each time only when it, or any fragment (parsing resolves every
    fragment, included or not), names a value that can change between requests.
    """

    from app.named_values import texts_use_dynamic_named_value

    any_dynamic = _named_values_are_dynamic(cfg)
    fragments_dynamic = any_dynamic and texts_use_dynamic_named_value(cfg.policy_fragments.values(), cfg)
    fragments_key: tuple[tuple[str, str], ...] | None = None

    def _doc_for(xml: str) -> Any:
        nonlocal fragments_key
        if any_dynamic and (fragments_dynamic or texts_use_dynamic_named_value((xml,), cfg)):
            return parse_policies_xml(xml, policy_fragments=cfg.policy_fragments, gateway_config=cfg)
        if fragments_key is None:
            # One sort per stack: every document in it is keyed by the same fragment table.
            fragments_key = tuple(sorted(cfg.policy_fragments.items()))
        cache_key = (xml, fragments_key)
        cached = policy_cache.get(cache_key)
        if cached is not None:
            return cached
        doc = parse_policies_xml(xml, policy_fragments=cfg.policy_fragments, gateway_config=cfg)
        if len(policy_cache) >= POLICY_CACHE_ENTRIES:
            # Oldest insertion goes first: a hit stays a plain dict read, and
            # a miss pays one pop. Another request may have emptied the dict.
            try:
                policy_cache.pop(next(iter(policy_cache)), None)
            except (StopIteration, RuntimeError):
                pass
        policy_cache[cache_key] = doc
        return doc

    effective_product = cfg.products.get(effective_product_id) if effective_product_id else None
    return [
        dataclasses.replace(_doc_for(xml), scope=scope)
        for scope, xml in stacked_policy_scopes(cfg, route, effective_product, effective_product_id)
    ]


async def _read_body_within_limit(request: Request, cfg: GatewayConfig) -> bytes:
    """The request body, or a 413 when it exceeds the configured ceiling."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > cfg.max_request_body_bytes:
            request.state.apim_result_reason = "request_body_too_large"
            raise HTTPException(status_code=413, detail="Request body too large")
        body.extend(chunk)
    # Retain Starlette's normal request.body() cache for downstream consumers.
    request._body = bytes(body)
    return request._body


def _upstream_last_error(last_exc: Exception | None) -> LastError:
    """Map transport failures to APIM's documented LastError vocabulary."""
    return connection_last_error(last_exc, policy="forward-request", section="backend")


async def _fail_upstream_unavailable(
    *,
    request: Request,
    cfg: GatewayConfig,
    policy_docs: list[Any],
    policy_req: PolicyRequest,
    policy_runtime: Any,
    attempts_used: int,
    elapsed_seconds: float,
    last_exc: Exception | None,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response:
    """No backend answered. Give on-error policy the last word, else return what APIM does."""
    from app.telemetry import set_current_span_attributes

    circuit = last_exc if isinstance(last_exc, CircuitOpenError) else None
    if circuit is None:
        request.state.apim_result_reason = "upstream_unavailable"
    unavailable_reason = request.state.apim_result_reason
    # A live gateway answers an open circuit with an empty 503 that says when to try again.
    default = (
        _apim_500_response()
        if circuit is None
        else ResponseSpec(status_code=503, headers={"retry-after": circuit.retry_after} if circuit.retry_after else {})
    )
    request.state.apim_upstream_duration_seconds = elapsed_seconds
    set_current_span_attributes(
        **{
            APIM_RESULT_REASON_ATTR: unavailable_reason,
            APIM_UPSTREAM_ATTEMPTS_ATTR: attempts_used,
        }
    )

    override = None
    policy_req.variables["_log_last_error"] = _upstream_last_error(last_exc)
    if policy_docs:
        # on-error has the last word: it may return a response, or change the 500 the caller gets.
        policy_req.variables["error"] = "upstream_unavailable"
        result, returned = await _run_on_error(
            policy_docs=policy_docs,
            policy_req=policy_req,
            policy_runtime=policy_runtime,
            last_error=_upstream_last_error(last_exc),
            status_code=default.status_code,
            default=default,
        )
        override = result if returned or result != default else None

    if override is None and circuit is not None:
        override = default
    if override is None:
        logging.getLogger("apim-simulator").exception("Unable to reach upstream", exc_info=last_exc)
        # The Learn error-handling page documents HTTP 500 and the
        # BackendConnectionFailure reason, but not the default JSON body. This
        # shape is the observed APIM gateway response documented in the linked
        # Microsoft Q&A answer.
        body = gateway_error_body(500, "Internal server error", activityId=str(uuid.uuid4()))
        return _policy_response(
            body=body,
            status_code=500,
            headers={"content-type": "application/json"},
            media_type="application/json",
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
            cfg=cfg,
            extra={
                "attempts": attempts_used,
                "status": 500,
                "elapsed_ms": int(elapsed_seconds * 1000),
                "cache": None,
                "reason": "backend_connection_failure",
            },
            policy_req=policy_req,
            policy_runtime=policy_runtime,
        )

    reason = unavailable_reason if override is default else "policy_on_error_override"
    request.state.apim_result_reason = reason
    return _policy_response(
        body=override.body,
        status_code=override.status_code,
        headers=_copy_headers(override.headers),
        media_type=override.media_type,
        correlation_id=correlation_id,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra={
            "attempts": attempts_used,
            "status": override.status_code,
            "elapsed_ms": int(elapsed_seconds * 1000),
            "cache": None,
            "reason": reason,
        },
        policy_req=policy_req,
        policy_runtime=policy_runtime,
    )


def _client_ip(request: Request, forwarded_for: str) -> str:
    """The caller's address: the first X-Forwarded-For hop, else the socket peer."""
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip()
    return request.client.host if request.client else ""


def _subscription_context(cfg: GatewayConfig, auth: AuthContext) -> tuple[str | None, list[str]]:
    """Who owns the calling subscription, and which groups that owner is in.

    Policies address groups by id, so an owner with no groups and no owner at
    all both resolve to an empty list rather than to None.
    """
    if auth.subscription is None:
        return None, []
    record = cfg.subscription.find_by_id(auth.subscription.id)
    owner = record.created_by if record is not None else None
    if not owner:
        return owner, []
    return owner, sorted(group.id for group in cfg.groups.values() if owner in group.users)


def _gateway_cache_key(
    *,
    cfg: GatewayConfig,
    request: Request,
    upstream_url: str,
    policy_req: PolicyRequest,
    policy_response_cache_active: bool,
) -> str | None:
    """The gateway cache key for this exchange, or None when it is not cacheable.

    Only GETs are cached, never a streaming proxy, and never when a policy has
    already taken responsibility for caching the response itself.
    """
    if not cfg.cache_enabled or policy_req.method != "GET" or cfg.proxy_streaming or policy_response_cache_active:
        return None
    return request_cache_key(
        method=policy_req.method,
        upstream_url=upstream_url,
        query=dict(policy_req.query),
        authorization=policy_req.headers.get("authorization", ""),
        subscription_key=policy_req.headers.get("ocp-apim-subscription-key", ""),
    )


@dataclass
class _BackendChoice:
    """Where this exchange is going upstream, and how it authenticates there."""

    upstream_base_url: str
    upstream_auth: tuple[str, str] | None
    pool: _PoolState


def _build_policy_upstream_url(route: RouteConfig, policy_req: PolicyRequest, base_url: str) -> str:
    if policy_req.variables.get("_rewrite_uri_applied"):
        return route.build_rewritten_upstream_url(policy_req.path, upstream_base_url=base_url)
    return route.build_upstream_url(policy_req.path, upstream_base_url=base_url)


def _session_backend_id(cookie: str | None) -> str | None:
    """The pool member a session cookie names, or None when it names none."""
    try:
        return base64.b64decode(cookie or "", validate=True).decode() or None
    except ValueError:
        return None


def _open_until(backend_health: dict[str, Any], backend_id: str) -> float:
    return float(backend_health.get(backend_id, {}).get("open_until", 0.0))


def _note_open_circuit(backend: BackendConfig, pool: _PoolState, request: Request) -> None:
    """Record that a backend outside a pool has its circuit breaker open."""
    open_until = _open_until(pool.backend_health, pool.backend_id)
    if backend.circuit_breaker is None or open_until <= time.time():
        return
    request.state.apim_result_reason = "circuit_breaker_open"
    name = backend.circuit_breaker.name or ""
    until = formatdate(open_until, usegmt=True)
    message = f"(, {backend.url}, ) is temporarily unavailable. The CircuitBreaker {name} is open. Retry-After: {until}"
    pool.open_circuit = CircuitOpenError("CircuitBreakerIsOpen", message, retry_after=until)


def _note_inactive_pool(pool: _PoolState, request: Request) -> None:
    """Record that no member of a pool can be called."""
    request.state.apim_result_reason = "backend_pool_exhausted"
    times = [_open_until(pool.backend_health, member.backend_id) for member in pool.pool_backend.pool]
    soonest = min((item for item in times if item), default=None)
    until = formatdate(soonest, usegmt=True) if soonest is not None else None
    message = f"None of the backend services in the pool '{pool.pool_backend_id}'  are healthy."
    if until:
        message += f" Retry-After: {until}"
    pool.open_circuit = CircuitOpenError("PoolIsInactive", message, retry_after=until)


def _choose_pool_member(
    cfg: GatewayConfig, route: Any, pool: _PoolState, request: Request
) -> tuple[str, BackendConfig | None]:
    """A healthy member of the pool, the one the caller's session cookie names if it can."""
    affinity = pool.pool_backend.session_affinity
    if affinity is not None:
        pool.session_cookie_name = affinity.session_id.name
        pool.session_id = _session_backend_id(request.cookies.get(affinity.session_id.name))
        pool.session_cookie_path = "/" + (route.api_path_prefix or route.path_prefix).strip("/")
    selection = select_pool_member(
        cfg,
        pool.backend_health,
        pool.pool_backend_id,
        pool.pool_backend,
        now=time.time(),
        session_id=pool.session_id,
    )
    if selection is None:
        _note_inactive_pool(pool, request)
        return pool.pool_backend_id, None
    return selection


def _choose_backend(
    *,
    cfg: GatewayConfig,
    route: Any,
    policy_req: PolicyRequest,
    backend_health: dict[str, Any],
    request: Request,
) -> _BackendChoice:
    """Resolve the upstream for this exchange.

    Precedence: a backend a policy selected outright, then a named backend on
    the route. A named backend of type `pool` picks one healthy member.

    An open circuit is recorded on the pool state, for the send to refuse.
    """
    upstream_base_url = route.upstream_base_url
    upstream_auth: tuple[str, str] | None = None
    selected_backend_url = str(policy_req.variables.get("selected_backend_url") or "")
    selected_backend_id = str(policy_req.variables.get("selected_backend_id") or "")
    backend_id = selected_backend_id or (route.backend or "" if not selected_backend_url else "")
    if selected_backend_url:
        upstream_base_url = selected_backend_url

    pool = _PoolState(
        pool_backend=None, pool_backend_id="", backend=None, backend_id=backend_id, backend_health=backend_health
    )
    if not backend_id:
        return _BackendChoice(upstream_base_url, upstream_auth, pool)

    backend = cfg.backends.get(backend_id)
    if backend is not None and (backend.type or "single").lower() == "pool":
        pool.pool_backend = backend
        pool.pool_backend_id = backend_id
        backend_id, backend = _choose_pool_member(cfg, route, pool, request)
    elif backend is not None:
        _note_open_circuit(backend, pool, request)

    pool.backend_id = backend_id
    pool.backend = backend
    if backend is not None:
        upstream_base_url = selected_backend_url or (render_backend_value(backend.url, policy_req, cfg) or backend.url)
        upstream_auth = apply_backend_credentials(backend, policy_req, cfg)

    return _BackendChoice(upstream_base_url, upstream_auth, pool)


@dataclass
class _PoolState:
    """The backend pool member currently in play, and its health bookkeeping.

    A pool call can change its mind mid-exchange: when a member fails, the
    breaker is tripped and another member is selected. Both the caller and the
    retry loop need to see that change, so it lives in one mutable object
    rather than in six `nonlocal` names.
    """

    pool_backend: Any
    pool_backend_id: str
    backend: Any
    backend_id: str
    backend_health: dict[str, Any]
    session_id: str | None = None
    session_cookie_name: str | None = None
    session_cookie_path: str = "/"
    # Why no backend may be called, when a circuit breaker says so.
    open_circuit: CircuitOpenError | None = None

    @property
    def is_pool(self) -> bool:
        return self.pool_backend is not None and self.backend is not None

    @property
    def breaker(self) -> BackendCircuitBreakerConfig | None:
        """The circuit breaker on the backend in play: a pool member has a default one, another backend only its own."""
        if self.is_pool:
            return pool_member_breaker(self.pool_backend, self.backend)
        return self.backend.circuit_breaker if self.backend is not None else None

    def trip_and_reselect(
        self,
        cfg: GatewayConfig,
        policy_req: PolicyRequest,
        *,
        trip_duration_seconds: float | None = None,
    ) -> str | None:
        """Record this member as failed and pick another, if the pool has one.

        Returns the new member's base URL, or None when this is not a pool or
        the pool has nothing left to offer.
        """
        breaker = self.breaker
        if breaker is None:
            return None
        now = time.time()
        record_backend_result(
            self.backend_health,
            breaker,
            self.backend_id,
            now=now,
            failed=True,
            trip_duration_seconds=trip_duration_seconds,
        )
        if not self.is_pool or _open_until(self.backend_health, self.backend_id) <= now:
            return None
        reselected = select_pool_member(
            cfg,
            self.backend_health,
            self.pool_backend_id,
            self.pool_backend,
            now=now,
            session_id=self.session_id,
        )
        if reselected is None:
            return None
        self.backend_id, self.backend = reselected
        policy_req.variables["backend_id"] = self.backend_id
        return render_backend_value(self.backend.url, policy_req, cfg) or self.backend.url


@dataclass
class _UpstreamAttempt:
    """What the retry loop finished with."""

    response: httpx.Response | None
    attempts: int
    elapsed_seconds: float
    error: Exception | None
    upstream_url: str
    pool: _PoolState
    # One record per backend call a fault rule changed; see app/fault_injection.py.
    injected_faults: list[dict[str, Any]] = field(default_factory=list)
    # The reply a policy gave instead, while a `<retry>` ran its children again.
    answer: Response | None = None


def _retry_after_seconds(value: str | None, *, now: float) -> float | None:
    """Parse the HTTP Retry-After delta or date form."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


def _breaker_retry_duration(pool: _PoolState, response: httpx.Response) -> float | None:
    """Return an accepted Retry-After duration when the response trips a breaker."""
    breaker = pool.breaker
    if breaker is None or not backend_failure_condition_matches(breaker, response.status_code):
        return None
    if not breaker.accept_retry_after:
        return None
    return _retry_after_seconds(response.headers.get("retry-after"), now=time.time())


async def _retry_response(
    *,
    response: httpx.Response,
    attempt: int,
    max_attempts: int,
    pool: _PoolState,
    cfg: GatewayConfig,
    policy_req: PolicyRequest,
    route: Any,
    upstream_url: str,
) -> tuple[bool, str]:
    """Close a retryable response and fail over only for breaker failures."""
    if response.status_code not in cfg.proxy_retry_statuses or attempt >= max_attempts:
        return False, upstream_url
    trip_duration = _breaker_retry_duration(pool, response)
    await response.aclose()
    breaker = pool.breaker
    if breaker is None or not backend_failure_condition_matches(breaker, response.status_code):
        return True, upstream_url
    base_url = pool.trip_and_reselect(cfg, policy_req, trip_duration_seconds=trip_duration)
    if base_url is None:
        return True, upstream_url
    return True, _build_policy_upstream_url(route, policy_req, base_url)


def _record_final_pool_result(pool: _PoolState, response: httpx.Response) -> None:
    breaker = pool.breaker
    if breaker is None:
        return
    record_backend_result(
        pool.backend_health,
        breaker,
        pool.backend_id,
        now=time.time(),
        failed=backend_failure_condition_matches(breaker, response.status_code),
        trip_duration_seconds=_breaker_retry_duration(pool, response),
    )


def _transport_failure_trips_breaker(pool: _PoolState, exc: Exception) -> bool:
    return pool.breaker is not None and backend_connection_failure_matches(pool.breaker, exc)


def _backend_tls_client(client, tls_client_pool, cfg, backend, upstream_url, policy_req):
    if tls_client_pool is None:
        return client
    from app.certificate_security import selected_backend_certificate
    from app.security_governance import enforce_backend_transport

    variables = policy_req.variables
    if (
        not backend
        and upstream_url
        and not (
            variables.get("_authentication_certificate_id") or variables.get("_authentication_certificate_thumbprint")
        )
    ):
        # A URL with no backend and no authentication-certificate policy: BackendConfig(url=...) has
        # no certificate, no CA or CRL file, verifies chain and name and has auth_type "none", so the
        # pool would hand back `client` and the transport check reads only the URL. Building the
        # model to find that out cost more than the rest of this function. An empty URL still builds
        # it, which refuses it.
        # tests/test_backend_tls_client_direct.py compares this with the model.
        enforce_backend_transport(cfg, upstream_url, None)
        return client
    selected = backend.model_copy(update={"url": upstream_url}) if backend else BackendConfig(url=upstream_url)
    enforce_backend_transport(cfg, upstream_url, selected)
    try:
        certificate = selected_backend_certificate(selected, policy_req.variables, cfg)
        return tls_client_pool.client_for(selected, client, certificate)
    except (ValueError, OSError) as exc:
        raise HTTPException(500, "Backend TLS credentials could not be loaded") from exc


async def _send_upstream_with_retries(
    *, upstream_url: str, policy_req: PolicyRequest, pool: _PoolState, **sending: Any
) -> _UpstreamAttempt:
    """Send to the upstream, unless its circuit is open or a policy left a body the gateway cannot produce."""
    message, refused = policy_req.variables.get("_forward_body_error") or (None, None)
    error: Exception | None = pool.open_circuit
    if error is None and message is not None and refused == policy_req.body:
        error = ForwardBodyError(message)
    if error is not None:
        return _UpstreamAttempt(
            response=None,
            attempts=0,
            elapsed_seconds=0.0,
            error=error,
            upstream_url=upstream_url,
            pool=pool,
        )
    return await _send_upstream_attempts(upstream_url=upstream_url, policy_req=policy_req, pool=pool, **sending)


async def _call_backend(
    *,
    faults: Any,
    pool: _PoolState,
    route: Any,
    attempt: int,
    injected_faults: list[dict[str, Any]],
    request: httpx.Request,
    timeout_seconds: float,
    send: Callable[[], Awaitable[httpx.Response]],
) -> httpx.Response:
    """Call the backend, unless a fault rule answers for it or fails the call.

    With no rules set this costs one check. An injected status is returned and
    an injected transport failure is raised exactly as HTTPX would, so retries,
    pool breakers and on-error see what a real backend failure gives them.
    """
    if faults is None or not faults.rules:
        return await send()
    injection = faults.plan(backend_ids=(pool.backend_id, pool.pool_backend_id), api_id=getattr(route, "api_id", None))
    if injection is None:
        return await send()
    injected_faults.append(injection.trace_record(attempt=attempt, backend_id=pool.backend_id))
    injected = await injection.outcome(request, timeout_seconds=timeout_seconds)
    return injected if injected is not None else await send()


# What httpx adds to a request that does not set them.
# Characters a live gateway left as written in a query value a policy set (2026-12-11).
_QUERY_VALUE_SAFE = "!$&'()*+,/:;=?@[]~"
_PERCENT = re.compile(rb"%(?![0-9A-Fa-f]{2})|%[0-9a-f]{2}|%[0-9A-F][a-f]|%[a-f][0-9A-F]|[\x80-\xff]")


def _normalised_query_segment(raw: bytes) -> str:
    """A caller's query segment as a live gateway forwarded it: as sent, except that a
    non-ASCII byte and a stray `%` are escaped and hex digits are upper case."""

    def fix(match: re.Match[bytes]) -> bytes:
        text = match.group(0)
        if text == b"%":
            return b"%25"
        if text.startswith(b"%"):
            return text.upper()
        return b"%%%02X" % text[0]

    return _PERCENT.sub(fix, raw).decode("ascii")


def _backend_query(policy_req: PolicyRequest) -> str:
    """The query string the backend gets.

    A live gateway forwarded each parameter the caller sent exactly as written
    (`%20`, `+`, raw `/` and `:`, a bare key), in the order the policies left
    them, and wrote a value a policy set with only spaces, non-ASCII and `%`
    escaped (2026-12-11).
    """
    raw = policy_req.variables.get("_raw_query") or b""
    sent: list[tuple[tuple[str, str], str]] = []
    for segment in (raw if isinstance(raw, bytes) else str(raw).encode("latin-1")).split(b"&"):
        if segment:
            decoded = parse_qsl(segment.decode("latin-1"), keep_blank_values=True, encoding="latin-1")
            pair = decoded[0] if decoded else (segment.decode("latin-1"), "")
            sent.append(
                (
                    (
                        pair[0].encode("latin-1").decode("utf-8", "replace"),
                        pair[1].encode("latin-1").decode("utf-8", "replace"),
                    ),
                    _normalised_query_segment(segment),
                )
            )
    parts: list[str] = []
    written = policy_req.variables.get("_query_pairs_set_by_policy") or set()
    for pair in policy_req.query.as_pairs():
        candidates = () if tuple(pair) in written else enumerate(sent)
        match = next((index for index, (seen, _) in candidates if seen == tuple(pair)), None)
        if match is not None:
            parts.append(sent.pop(match)[1])
        else:
            parts.append(f"{quote(pair[0], safe=_QUERY_VALUE_SAFE)}={quote(pair[1], safe=_QUERY_VALUE_SAFE)}")
    trailing = "&" if parts and raw and raw.endswith(b"&" if isinstance(raw, bytes) else "&") else ""
    return "&".join(parts) + trailing  # a caller's trailing `&` reached the backend


_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_REPEATED_SLASHES = re.compile(r"/{2,}")
_ESCAPED_UNRESERVED = re.compile(r"%(4[1-9A-Fa-f]|5[0-9Aa]|6[1-9A-Fa-f]|7[0-9Aa]|3[0-9]|2[DdEe]|5[Ff]|7[Ee])")


def _normalised_path_tail(raw: str) -> str:
    """A path as a live gateway forwarded it (2026-12-11): an escaped letter, digit or `-._~`
    decoded (`%41` is `A`), other escapes kept as written (`%2F` stays), `//` collapsed, a
    backslash sent as `%5C` and a stray `%` as `%25`."""
    raw = _ESCAPED_UNRESERVED.sub(lambda match: chr(int(match.group(1), 16)), raw)
    raw = _REPEATED_SLASHES.sub("/", raw)
    return _STRAY_PERCENT.sub("%25", raw).replace("\\", "%5C")


def _without_dot_segments(url: str) -> str:
    """The URL with `.` and `..` path segments resolved, as a live gateway sent it (2026-12-11)."""
    scheme, _, rest = url.partition("://")
    authority, slash, path = rest.partition("/")
    if not slash:
        return url
    path, mark, query = path.partition("?")
    out: list[str] = []
    for segment in path.split("/"):
        if segment == "..":
            if out:
                out.pop()
        elif segment != ".":
            out.append(segment)
    trailing = "/" if path.endswith(("/.", "/..")) else ""
    return f"{scheme}://{authority}/{'/'.join(out)}{trailing}{mark}{query}"


def _caller_spelt_url(url: str, policy_req: PolicyRequest) -> str:
    """The backend URL with the part copied from the caller's path written as the caller sent it.

    Routing works on the decoded path, which turns `%2F` into a separator and
    `%3F` into a query; the raw path keeps what the caller wrote. A path a
    policy rewrote is left as the policy wrote it.
    """
    raw_bytes = policy_req.variables.get("_raw_path")
    if not isinstance(raw_bytes, bytes) or not raw_bytes or policy_req.variables.get("_rewrite_uri_applied"):
        return url
    raw = raw_bytes.decode("latin-1")
    decoded = unquote(raw, encoding="latin-1")
    common = 0
    while common < min(len(url), len(decoded)) and url[-1 - common] == decoded[-1 - common]:
        common += 1
    tail = decoded[len(decoded) - common :]
    if not tail:
        return url
    start = next((i for i in range(len(raw)) if unquote(raw[i:], encoding="latin-1") == tail), None)
    if start is None:
        return url
    return _without_dot_segments(url[: len(url) - common] + _normalised_path_tail(raw[start:]))


def _build_backend_request(
    client: httpx.AsyncClient, method: str, url: str, policy_req: PolicyRequest, body: bytes, timeout: httpx.Timeout
) -> httpx.Request:
    """The request a backend gets; see build_outgoing_request.

    A live gateway forwarded no body on a GET, nor the caller's body on a call
    that arrived as a GET and was changed by set-method (2026-12-11). A body a
    policy set on such a call is sent.
    """
    arrived_as_get = str(policy_req.variables.get("_caller_method") or "").upper() == "GET"
    if method.upper() == "GET" or (arrived_as_get and body == policy_req.variables.get("_caller_body")):
        body = b""
    url = _caller_spelt_url(url, policy_req)
    query = _backend_query(policy_req)
    if query:
        # Appended as text, also after a base-url that has a query of its own: a live gateway
        # sent `/bu?x=1/bu4/echo?a=1` for base-url `.../bu?x=1` (2026-12-11).
        url = f"{url}?{query}"
    request = build_outgoing_request(
        client,
        method,
        url,
        headers=policy_req.headers,
        body=body,
        timeout=timeout,
        caller=str(policy_req.variables.get("_forwarding_client") or ""),
    )
    return request


def _reselected_upstream_url(
    cfg: GatewayConfig, pool: _PoolState, policy_req: PolicyRequest, route: Any, current: str
) -> str:
    """Trip the failed pool member's breaker; the URL of the member chosen next, or `current` when none is."""
    base_url = pool.trip_and_reselect(cfg, policy_req, trip_duration_seconds=None)
    return current if base_url is None else _build_policy_upstream_url(route, policy_req, base_url)


async def _send_upstream_attempts(
    *,
    client: httpx.AsyncClient,
    cfg: GatewayConfig,
    method: str,
    upstream_url: str,
    policy_req: PolicyRequest,
    upstream_auth: tuple[str, str] | None,
    route: Any,
    pool: _PoolState,
    tls_client_pool: Any = None,
    faults: Any = None,
) -> _UpstreamAttempt:
    """Call the upstream, retrying on transport errors and retryable statuses.

    Each failed attempt against a pool trips that member's breaker and reselects,
    so a retry can land on a different backend than the one that just failed.
    """
    timeout_seconds = float(policy_req.variables.get("_forward_request_timeout_seconds", cfg.proxy_timeout_seconds))
    timeout = httpx.Timeout(timeout_seconds)
    follow_redirects = bool(policy_req.variables.get("_forward_request_follow_redirects", False))
    buffer_request_body = bool(policy_req.variables.get("_forward_request_buffer_request_body", True))
    max_attempts = max(1, cfg.proxy_max_attempts)
    last_exc: Exception | None = None
    upstream_response: httpx.Response | None = None
    attempts_used = 0
    injected_faults: list[dict[str, Any]] = []
    forget_forwarded_request(policy_req)
    start = time.perf_counter()

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        outgoing_client = _backend_tls_client(client, tls_client_pool, cfg, pool.backend, upstream_url, policy_req)
        body = policy_req.body if attempt == 1 or buffer_request_body else b""
        req = _build_backend_request(outgoing_client, method, upstream_url, policy_req, body, timeout)
        try:
            upstream_response = await _call_backend(
                faults=faults,
                pool=pool,
                route=route,
                attempt=attempt,
                injected_faults=injected_faults,
                request=req,
                timeout_seconds=timeout_seconds,
                send=lambda client=outgoing_client, req=req: send_to_backend(
                    client,
                    req,
                    streaming=cfg.proxy_streaming,
                    auth=upstream_auth,
                    follow_redirects=follow_redirects,
                ),
            )
            note_forwarded_request(policy_req, req)
        except httpx.RequestError as exc:
            last_exc = exc
            if _transport_failure_trips_breaker(pool, exc):
                upstream_url = _reselected_upstream_url(cfg, pool, policy_req, route, upstream_url)
            continue

        should_retry, upstream_url = await _retry_response(
            response=upstream_response,
            attempt=attempt,
            max_attempts=max_attempts,
            pool=pool,
            cfg=cfg,
            policy_req=policy_req,
            route=route,
            upstream_url=upstream_url,
        )
        if should_retry:
            upstream_response = None
            continue
        break

    if upstream_response is not None:
        _record_final_pool_result(pool, upstream_response)

    return _UpstreamAttempt(
        response=upstream_response,
        attempts=attempts_used,
        elapsed_seconds=time.perf_counter() - start,
        error=last_exc,
        upstream_url=upstream_url,
        pool=pool,
        injected_faults=injected_faults,
    )


def _show_attempt(policy_req: PolicyRequest, result: _UpstreamAttempt) -> bool:
    """Let a retry's condition see how the last attempt went. False when no backend was tried."""
    if result.response is not None:
        policy_req.response_status_code = result.response.status_code
        policy_req.response_headers = dict(result.response.headers)
        policy_req.variables.pop("_last_error", None)
        return True
    if isinstance(result.error, httpx.RequestError):
        policy_req.response_status_code = 500
        policy_req.response_headers = {}
        policy_req.variables["_last_error"] = _upstream_last_error(result.error)
        return True
    return False


async def _retry_goes_again(
    retry: Retry, last: _UpstreamAttempt, policy_req: PolicyRequest, policy_runtime: Any
) -> bool:
    """Whether to forward once more. The last reply is closed unless it is the one to keep."""
    if not _show_attempt(policy_req, last):
        return False
    policy_runtime.missed_cache_keys.clear()  # the request waited for the backend; see CacheLookupValue
    again = True  # also when the condition fails: nobody reads the reply then
    try:
        again = retry.goes_again(policy_req)
    finally:
        if again and last.response is not None:
            await last.response.aclose()
    return again


async def _retry_forward_request(
    *,
    first: _UpstreamAttempt,
    client: httpx.AsyncClient,
    cfg: GatewayConfig,
    route: Any,
    policy_req: PolicyRequest,
    policy_runtime: Any,
    request: Request,
) -> _UpstreamAttempt | ResponseSpec:
    """Repeat a `<retry>` that wraps forward-request.

    https://learn.microsoft.com/en-us/azure/api-management/retry-policy
    The backend section already ran the retry's children once and the gateway
    forwarded. While the condition holds and retries remain, wait, re-run the
    children (so set-variable and set-backend-service can pick another
    backend), choose the backend again and forward again. The condition sees
    the last response's status and headers; its body is not read here. When
    the backend could not be reached it sees status 500 and context.LastError,
    as on a live gateway (2026-12-11). An open circuit ends the retry. A child
    that answers the call, such as a limit-concurrency with no slot left, ends it too.
    """
    retry: Retry | None = policy_req.variables.pop("_retry_forward", None)
    if retry is None:
        return first
    count = retry.retry_count(policy_req, policy_runtime)
    result = first
    saved_status, saved_headers = policy_req.response_status_code, policy_req.response_headers
    try:
        for retry_number in range(1, count + 1):
            if not await _retry_goes_again(retry, result, policy_req, policy_runtime):
                break
            delay = retry.delay_seconds(retry_number, policy_req, policy_runtime)
            _record_step(policy_runtime, "retry", {"attempt": retry_number, "delay_seconds": delay})
            await retry_sleep(policy_runtime, delay)
            policy_req.section = "backend"
            answer = await retry.run_children_again(policy_req, policy_runtime)
            if answer is not None:
                return answer
            choice = _choose_backend(
                cfg=cfg,
                route=route,
                policy_req=policy_req,
                backend_health=request.app.state.backend_health,
                request=request,
            )
            upstream_url = _build_policy_upstream_url(route, policy_req, choice.upstream_base_url)
            policy_req.variables["upstream_url"] = upstream_url
            policy_req.variables["backend_id"] = choice.pool.backend_id or ""
            following = await _send_upstream_with_retries(
                tls_client_pool=request.app.state.tls_client_pool,
                faults=request.app.state.fault_store,
                client=client,
                cfg=cfg,
                method=policy_req.method,
                upstream_url=upstream_url,
                policy_req=policy_req,
                upstream_auth=choice.upstream_auth,
                route=route,
                pool=choice.pool,
            )
            result = _UpstreamAttempt(
                response=following.response,
                attempts=result.attempts + following.attempts,
                elapsed_seconds=result.elapsed_seconds + following.elapsed_seconds,
                error=following.error,
                upstream_url=following.upstream_url,
                pool=following.pool,
                injected_faults=result.injected_faults + following.injected_faults,
            )
    finally:
        policy_req.response_status_code, policy_req.response_headers = saved_status, saved_headers
        policy_req.variables.pop("_last_error", None)
    return result


async def _guarded_retry(
    first: _UpstreamAttempt,
    *,
    policy_docs: list[Any],
    client: httpx.AsyncClient,
    cfg: GatewayConfig,
    route: Any,
    policy_req: PolicyRequest,
    policy_runtime: Any,
    request: Request,
    **reply: Any,
) -> _UpstreamAttempt:
    """Repeat a `<retry>`; an error in it goes through on-error, as in the backend section it is written in."""
    last = first

    async def repeat(_docs: list[Any], req: PolicyRequest, runtime: Any) -> ResponseSpec | None:
        nonlocal last
        result = await _retry_forward_request(
            first=first, client=client, cfg=cfg, route=route, policy_req=req, policy_runtime=runtime, request=request
        )
        if isinstance(result, ResponseSpec):
            return result
        last = result
        return None

    early, on_error_ran = await _guarded_stage(
        section="backend",
        apply_stage=repeat,
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
    )
    if early is None:
        return last
    if first.response is not None:  # still open when the retry failed before it judged this reply
        await first.response.aclose()
    answer = _answered_by_stage(
        early,
        stage="backend",
        on_error_ran=on_error_ran,
        attempts=first.attempts,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        request=request,
        route=route,
        cfg=cfg,
        **reply,
    )
    return replace(first, response=None, answer=answer)


_ROUTE_AUTHZ_REASONS = {
    "Missing required scope": "missing_required_scope",
    "Missing required role": "missing_required_role",
}


def _product_grant_reason(exc: HTTPException) -> str:
    """Why a product grant was refused, in the vocabulary the access log uses."""
    if exc.status_code == 401:
        return "missing_subscription"
    return "subscription_not_authorized"


def _route_authz_reason(exc: HTTPException) -> str:
    """Why route authorization was refused. Anything unnamed is a claim failure."""
    return _ROUTE_AUTHZ_REASONS.get(exc.detail, "missing_required_claim")


@dataclass(frozen=True)
class _TraceContext:
    """Whether this exchange is being traced, and what to collect into.

    Tracing is opt-in per request and only where the tenant enables it, so all
    three fields move together: an id and a collector exist exactly when the
    trace was requested.
    """

    requested: bool
    trace_id: str | None
    collector: PolicyTraceCollector | None

    @classmethod
    def read(cls, request: Request, cfg: GatewayConfig, api_id: str | None = None) -> _TraceContext:
        from app.debug_credentials import authorize_debug

        authorized = authorize_debug(request, api_id)
        requested = authorized or (
            cfg.trace_enabled
            and cfg.trace_allow_unauthenticated
            and request.headers.get("x-apim-trace", "").lower() == "true"
        )
        request.state.apim_trace_requested = requested
        return cls(
            requested=requested,
            trace_id=f"trace-{uuid.uuid4().hex}" if requested else None,
            collector=PolicyTraceCollector() if requested else None,
        )


def _uncached_response(
    *,
    request: Request,
    cfg: GatewayConfig,
    upstream_response: httpx.Response,
    streaming: bool,
    status_code: int,
    response_headers: MutableMapping[str, str],
    media_type: str | None,
    content: bytes,
    attempts_used: int,
    elapsed_seconds: float,
    trace: _TraceContext,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
) -> Response:
    """Return the upstream response, streamed or buffered.

    Streaming hands the open upstream body straight to the client, which closes
    it when the relay ends, so nothing here may read `content` in that case.
    """
    _record_final_reason(
        request,
        reason="upstream_response",
        attempts_used=attempts_used,
    )
    if trace.requested:
        attach_trace(
            response_headers,
            trace_id=trace.trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace.collector,
            cfg=cfg,
            extra={
                "attempts": attempts_used,
                "status": status_code,
                "elapsed_ms": int(elapsed_seconds * 1000),
                "cache": None,
            },
        )

    request.state.apim_policy_variables.setdefault("_diagnostic_response_body", None if streaming else content)
    head_reply = request.method == "HEAD"
    if not head_reply and response_headers.get("content-length") == "0":
        # A live gateway dropped the type of a backend's empty reply (2026-12-15).
        response_headers.pop("content-type", None)
        media_type = None
    if streaming:
        # An outbound set-status may have made this a 204 or 304, which has no body.
        no_content = status_code in {204, 304}
        response = UpstreamStreamingResponse(
            upstream_response, status_code=status_code, media_type=media_type, body=_no_body() if no_content else None
        )
        pairs = (
            response_headers.as_header_pairs(to_caller=True)
            if isinstance(response_headers, MultiValueMap)
            else list(response_headers.items())
        )
        pairs = _live_reply_pairs(pairs, no_content=no_content)
        response.raw_headers = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in pairs]
        return response
    return _response_with_headers(
        content=content,
        status_code=status_code,
        headers=response_headers,
        media_type=media_type,
        head_reply=head_reply,
        relayed=True,
    )


async def _no_body() -> AsyncIterator[bytes]:
    return
    yield b""  # makes this an async generator


@dataclass(frozen=True)
class _ForwardingContext:
    """What the proxy chain in front of the gateway said about this call."""

    incoming_host: str
    forwarded_host: str
    forwarded_proto: str
    forwarded_for: str
    client_ip: str

    @classmethod
    def read(cls, request: Request) -> _ForwardingContext:
        forwarded_for = request.headers.get("x-forwarded-for", "")
        return cls(
            incoming_host=request.headers.get("host", ""),
            forwarded_host=request.headers.get("x-forwarded-host", ""),
            forwarded_proto=request.headers.get("x-forwarded-proto", ""),
            forwarded_for=forwarded_for,
            client_ip=_client_ip(request, forwarded_for),
        )

    def as_trace_fields(self) -> dict[str, str]:
        return {
            "incoming_host": self.incoming_host,
            "forwarded_host": self.forwarded_host,
            "forwarded_proto": self.forwarded_proto,
            "forwarded_for": self.forwarded_for,
            "client_ip": self.client_ip,
        }


def _expression_workspace(cfg: GatewayConfig, api: Any) -> LastError | None:
    """context.Workspace for a workspace API; service-level APIs have none."""
    workspace_id = getattr(api, "workspace", None)
    if not workspace_id:
        return None
    workspace = cfg.workspaces.get(workspace_id)
    name = workspace.display_name if workspace is not None and workspace.display_name else workspace_id
    return {"Id": workspace_id, "Name": name}


def _build_policy_request(
    *,
    cfg: GatewayConfig,
    request: Request,
    route: Any,
    auth: AuthContext,
    resolved: Any,
    headers: MultiValueMap,
    body: bytes,
    effective_product_id: str,
    correlation_id: str | None,
    forwarding: _ForwardingContext,
    subscription_owner: str | None,
    subscription_groups: list[str],
) -> PolicyRequest:
    """The request object policy expressions read and write.

    Its `variables` are what the gateway knows of the call, some of which an
    expression may read by name, plus the underscore-prefixed entries the
    pipeline uses to pass state between its own stages. What policies set is in
    `policy_variables`, apart from these.
    """
    upstream_query = MultiValueMap()
    for name, value in request.query_params.multi_items():
        upstream_query.set_list(name, upstream_query.get_list(name, []) + [value])
    api = cfg.apis.get(route.api_id or "")
    operation = api.operations.get(route.operation_id or "") if api is not None else None
    gateway_id = getattr(resolved, "gateway_id", MANAGED_GATEWAY_ID)
    user = cfg.users.get((subscription_owner or "").removeprefix("portal:"))
    product = cfg.products.get(effective_product_id)
    expression_headers = headers.copy()
    incoming_values: dict[str, list[str]] = {}
    # As received: a live gateway showed the caller's own X-Forwarded-For here (2026-12-11).
    for name_bytes, value_bytes in request.scope.get("apim.received_headers", request.scope.get("headers", [])):
        name = name_bytes.decode("latin-1")
        lowered = name.lower()
        incoming_values.setdefault(lowered, []).append(value_bytes.decode("latin-1"))
    for lowered, values in incoming_values.items():
        # The lines as the caller sent them: two Cookie lines are two values (a live gateway, 2026-12-11).
        expression_headers.set_list(lowered, values)
    spellings: dict[str, str] = {}
    for raw_name in request.scope.get(RAW_HEADER_NAMES) or ():
        name = raw_name.decode("latin-1")
        spellings.setdefault(name.lower(), name)
    return PolicyRequest(
        method=request.method,
        path=resolved.upstream_path,
        query=upstream_query,
        headers=headers,
        variables={
            "_caller_method": request.method,
            "_caller_body": body,
            "_raw_path": request.scope.get("raw_path") or b"",
            "_caller_forwarded_for": "x-forwarded-for" in incoming_values,
            "_caller_header_spellings": spellings,
            "route": route.name,
            "api_id": route.api_id or "",
            "api_name": api.name if api is not None else "",
            "operation_id": route.operation_id or "",
            "operation_name": operation.name if operation is not None else "",
            "subscription_id": auth.subscription.id if auth.subscription else "",
            "products": list(auth.subscription_products),
            "product_id": effective_product_id,
            "user_id": str(auth.claims.get("sub") or (subscription_owner or "").removeprefix("portal:")),
            "_expression_user": user_members(cfg, user),
            "_expression_subscription": subscription_members(
                cfg, auth.subscription, sent_subscription_key(request, cfg, route)
            )
            if auth.subscription
            else None,
            "_expression_api": {
                "Id": route.api_id or "",
                "Name": api.name if api else "",
                "Path": api.path if api else "",
                "Version": api.api_version or "" if api else "",
                "Revision": api.revision or "" if api else "",
                "Protocols": api.protocols if api else (),
                # The backend URL a live gateway gave context.Request.Url before set-backend-service (2026-12-11).
                "ServiceUrl": (
                    (api.upstream_base_url or "").rstrip("/") + (api.upstream_path_prefix or "")
                    if api
                    else route.upstream_base_url.rstrip("/") + route.upstream_path_prefix
                ),
            },
            "_expression_operation": operation_members(route.operation_id or "", operation, request.method),
            "_expression_product": product_members(cfg, effective_product_id, product),
            "_expression_started": (time.time(), time.perf_counter()),
            "_tracing": bool(getattr(request.state, "apim_trace_requested", False)),
            "location": cfg.service.region,
            "gateway_id": gateway_id,
            "gateway_is_managed": gateway_id == MANAGED_GATEWAY_ID,
            "_expression_workspace": _expression_workspace(cfg, api),
            "service_id": cfg.service.name,
            "service_name": cfg.service.name,
            "request_id": str(uuid.uuid4()),
            "backend_id": route.backend or "",
            "client_ip": forwarding.client_ip,
            "correlation_id": correlation_id,
            "incoming_host": forwarding.incoming_host,
            "forwarded_host": forwarding.forwarded_host,
            "forwarded_proto": forwarding.forwarded_proto,
            "forwarded_for": forwarding.forwarded_for,
            "subscription_owner": subscription_owner or "",
            "subscription_groups": list(subscription_groups),
            "rate_limit_store": request.app.state.rate_limit_store,
            "quota_store": request.app.state.quota_store,
            "original_request_url": str(request.url),
            "_forwarding_client": request.client.host if request.client else "",
            "_request_headers": expression_headers,
            "_client_certificate_pem": request.scope.get("apim.client_certificate_pem"),
            "_client_certificate_verified": request.scope.get("apim.client_certificate_verified", False),
            "_request_query": upstream_query,
            "_raw_query": request.scope.get("query_string", b""),
            "_request_path": request.url.path,
            "_matched_parameters": dict(resolved.matched_parameters),
            "_matched_query_parameters": set(getattr(resolved, "matched_query_parameters", ())),
        },
        body=body,
    )


def _record_final_reason(request: Request, *, reason: str, attempts_used: int) -> None:
    """Stamp how the exchange ended onto the request state and the active span."""
    from app.telemetry import set_current_span_attributes

    request.state.apim_result_reason = reason
    set_current_span_attributes(**{APIM_RESULT_REASON_ATTR: reason, APIM_UPSTREAM_ATTEMPTS_ATTR: attempts_used})


def _store_and_respond(
    *,
    request: Request,
    cfg: GatewayConfig,
    route: Any,
    gateway_metrics: Any,
    cache_key: str,
    status_code: int,
    response_headers: MutableMapping[str, str],
    media_type: str | None,
    content: bytes,
    attempts_used: int,
    elapsed_seconds: float,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response:
    """Record a cache miss, store the response, and return it.

    The cache is a plain dict with no eviction policy, so reaching the entry
    ceiling clears it outright rather than evicting by age.
    """
    from app.telemetry import set_current_span_attributes

    request.state.apim_cache_result = "miss"
    _record_final_reason(request, reason="upstream_response", attempts_used=attempts_used)
    gateway_metrics.cache_events.add(
        1,
        {
            APIM_ROUTE_NAME_ATTR: route.name,
            APIM_CACHE_RESULT_ATTR: "miss",
            "http.request.method": request.method,
        },
    )
    set_current_span_attributes(**{APIM_CACHE_RESULT_ATTR: "miss"})
    response_headers["x-apim-cache"] = "miss"

    if len(request.app.state.cache) >= cfg.cache_max_entries:
        request.app.state.cache.clear()
    request.app.state.cache[cache_key] = (
        time.time() + cfg.cache_ttl_seconds,
        status_code,
        _copy_headers(response_headers),
        media_type,
        content,
    )

    attach_trace(
        response_headers,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra={
            "attempts": attempts_used,
            "status": status_code,
            "elapsed_ms": int(elapsed_seconds * 1000),
            "cache": "miss",
        },
    )
    return Response(content=content, status_code=status_code, headers=response_headers, media_type=media_type)


def _apim_500_response() -> ResponseSpec:
    """APIM's generic 500 for an unexpected failure (shape documented in _fail_upstream_unavailable)."""
    body = gateway_error_body(500, "Internal server error", activityId=str(uuid.uuid4()))
    return ResponseSpec(status_code=500, headers={"content-type": "application/json"}, body=body)


async def _run_on_error(
    *,
    policy_docs: list[Any],
    policy_req: PolicyRequest,
    policy_runtime: Any,
    last_error: LastError,
    status_code: int,
    default: ResponseSpec,
) -> tuple[ResponseSpec, bool]:
    """Run the effective on-error section for an error and return what the caller gets.

    Docs: https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    on-error sees the error as context.LastError and the error's status as
    context.Response.StatusCode. A return-response there is the response;
    otherwise the caller receives the error's own response, carrying whatever
    headers on-error set (the docs' example sets headers and shows the response).
    """
    policy_req.variables["_log_last_error"] = last_error
    headers = _copy_headers(default.headers)
    failure_req = PolicyRequest(
        method=policy_req.method,
        path=policy_req.path,
        query=policy_req.query.copy(),
        headers=headers,
        variables={**policy_req.variables, "_last_error": last_error},
        policy_variables=dict(policy_req.policy_variables),
        body=policy_req.body,
        response_status_code=status_code,
        response_headers=headers,
        response_body=default.body,
        response_media_type=default.media_type,
    )
    # One set of headers: an expression sees what the policies before it set (a live gateway, 2026-12-17).
    failure_req.response_headers = failure_req.headers
    try:
        override = await apply_on_error_async(policy_docs, failure_req, policy_runtime)
    except Exception:  # noqa: BLE001 - a live gateway answers its generic 500 when on-error itself fails
        logging.getLogger("apim-simulator").warning("on-error policy failed", exc_info=True)
        return _apim_500_response(), True
    if override is not None:
        return override, True
    return (
        ResponseSpec(
            status_code=failure_req.response_status_code or status_code,
            headers=failure_req.headers,
            body=failure_req.response_body,
            media_type=failure_req.response_media_type,
        ),
        False,
    )


_REPORTS_OTHER_SOURCE = frozenset({"llm-content-safety", "llm-token-limit", "azure-openai-token-limit"})


def _number_source(last_error: LastError | None, policy_req: PolicyRequest) -> LastError | None:
    """Name the policy as written: `rate-limit-by-key[2]` when its parent holds more than one of
    its kind, and an alias such as `azure-openai-token-limit` by its own name (a live gateway, 2026-12-11)."""
    written = str(policy_req.variables.get("_policy_source") or "")
    if last_error is not None and written and last_error["Source"] == policy_req.variables.get("_policy_step"):
        last_error["Source"] = written
    return last_error


def _last_error_for_response(
    *,
    source: str,
    response: ResponseSpec,
    policy_req: PolicyRequest,
    section: str,
) -> LastError | None:
    """Build LastError for a policy refusal, including validation details."""
    detail = policy_req.variables.get("_policy_error_detail")
    # What LastError.Message says can differ from what the caller is told.
    details = detail if isinstance(detail, str) else None
    last_error = response_last_error(
        source,
        response.body,
        scope=str(policy_req.variables.get("_policy_scope") or ""),
        section=section,
        path=str(policy_req.variables.get("_policy_path") or ""),
        policy_id=str(policy_req.variables.get("_policy_id") or ""),
        reason=policy_req.variables.get("_policy_error_reason"),
        details=details,
    )
    # A policy may report another component as the source, as a live gateway does for these.
    reported_source = policy_req.variables.get("_policy_error_source")
    if last_error is not None and source in _REPORTS_OTHER_SOURCE and isinstance(reported_source, str):
        last_error["Source"] = reported_source
        last_error["Section"] = str(policy_req.variables.get("_policy_error_section") or section)
        return last_error
    return _number_source(last_error, policy_req)


async def _on_error_for_exception(
    *, exc: Exception, section: str, policy_docs: list[Any], policy_req: PolicyRequest, policy_runtime: Any
) -> ResponseSpec:
    """An exception from a policy stops processing and jumps to on-error.

    With no on-error effect the failure surfaces as before: an HTTPException
    is re-raised for the HTTP adapter, anything else becomes APIM's 500.
    """
    status_code, last_error = exception_last_error(
        exc,
        str(policy_req.variables.get("_policy_step") or "multiple"),
        scope=str(policy_req.variables.get("_policy_scope") or ""),
        section=section,
        path=str(policy_req.variables.get("_policy_path") or ""),
        policy_id=str(policy_req.variables.get("_policy_id") or ""),
    )
    _number_source(last_error, policy_req)
    default = _apim_500_response()
    # A policy that fails outright gets the gateway's generic 500; its reason is in LastError and the log.
    # What the simulator does not implement is no live behaviour to copy, so the caller is told which.
    surfaced = isinstance(exc, HTTPException) and (status_code != 500 or "unsupported" in str(exc.detail).lower())
    if not surfaced:
        logging.getLogger("apim-simulator").warning("policy failed: %s", last_error["Message"])
    if surfaced:
        default = ResponseSpec(
            status_code=status_code,
            headers={"content-type": "application/json"},
            body=json.dumps({"detail": exc.detail}).encode(),
        )
    result, _ = await _run_on_error(
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        last_error=last_error,
        status_code=status_code,
        default=default,
    )
    if surfaced and result == default:
        raise exc
    return result


async def _guarded_stage(
    *, section: str, apply_stage: Any, policy_docs: list[Any], policy_req: PolicyRequest, policy_runtime: Any
) -> tuple[ResponseSpec | None, bool]:
    """Run inbound or backend policy; errors go through on-error.

    Returns the response that ends the call (or None) and whether on-error was
    consulted. A deliberate refusal from an error-producing policy is one of
    the docs' predefined or validation errors, so it enters on-error too;
    return-response and mock-response do not.
    """
    try:
        early = await apply_stage(policy_docs, policy_req, policy_runtime)
    except Exception as exc:
        return await _on_error_for_exception(
            exc=exc, section=section, policy_docs=policy_docs, policy_req=policy_req, policy_runtime=policy_runtime
        ), True
    if early is None:
        return None, False
    policy_req.variables["_answered_by_policy"] = True
    source = str(policy_req.variables.get("_policy_step") or "")
    last_error = _last_error_for_response(
        source=source,
        response=early,
        policy_req=policy_req,
        section=section,
    )
    if last_error is None:
        return early, False
    result, _ = await _run_on_error(
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        last_error=last_error,
        status_code=early.status_code,
        default=early,
    )
    return result, True


async def _guarded_outbound(
    *,
    policy_docs: list[Any],
    policy_runtime: Any,
    request: Request,
    policy_req: PolicyRequest,
    upstream_response: httpx.Response,
    upstream: _UpstreamPayload,
    cfg: GatewayConfig,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
    attempts_used: int,
    elapsed_seconds: float,
) -> _OutboundResult | Response:
    """Run outbound policy; failures jump to on-error and replace the response."""
    try:
        outbound = await _run_outbound_stage(
            policy_docs=policy_docs,
            policy_runtime=policy_runtime,
            request=request,
            policy_req=policy_req,
            upstream_response=upstream_response,
            upstream=upstream,
        )
    except Exception as exc:
        spec = await _on_error_for_exception(
            exc=exc, section="outbound", policy_docs=policy_docs, policy_req=policy_req, policy_runtime=policy_runtime
        )
        request.state.apim_result_reason = "policy_on_error_override"
        return _policy_response(
            body=spec.body,
            status_code=spec.status_code,
            headers=_copy_headers(spec.headers),
            media_type=spec.media_type,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
            cfg=cfg,
            extra={
                "attempts": attempts_used,
                "status": spec.status_code,
                "elapsed_ms": int(elapsed_seconds * 1000),
                "cache": None,
                "reason": "policy_on_error_override",
            },
            policy_req=policy_req,
            policy_runtime=policy_runtime,
        )

    source = str(policy_req.variables.get("_policy_step") or "")
    refusal = ResponseSpec(
        status_code=outbound.status_code,
        headers=outbound.headers,
        body=outbound.content,
        media_type=outbound.media_type,
    )
    last_error = _last_error_for_response(
        source=source,
        response=refusal,
        policy_req=policy_req,
        section="outbound",
    )
    if last_error is None:
        return outbound
    result, override = await _run_on_error(
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        last_error=last_error,
        status_code=refusal.status_code,
        default=refusal,
    )
    request.state.apim_result_reason = "policy_on_error_override"
    if override:
        return _policy_response(
            body=result.body,
            status_code=result.status_code,
            headers=_copy_headers(result.headers),
            media_type=result.media_type,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
            cfg=cfg,
            extra={
                "attempts": attempts_used,
                "status": result.status_code,
                "elapsed_ms": int(elapsed_seconds * 1000),
                "cache": None,
                "reason": "policy_on_error_override",
            },
            policy_req=policy_req,
            policy_runtime=policy_runtime,
        )
    return _OutboundResult(
        result.status_code,
        _copy_headers(result.headers),
        result.body,
        result.media_type,
        replaced=True,
    )


async def _respond_without_backend(
    *,
    policy_docs: list[Any],
    policy_runtime: Any,
    request: Request,
    policy_req: PolicyRequest,
    cfg: GatewayConfig,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
    prepared_response: httpx.Response | None = None,
) -> Response:
    """Run outbound policies after backend forwarding was intentionally skipped.

    APIM documents that outbound starts after inbound succeeds when no
    ``forward-request`` is present, but does not document the response when
    outbound has no ``return-response``. Use the documented default
    ``return-response`` result: 200 OK with no body.
    https://learn.microsoft.com/en-us/azure/api-management/forward-request-policy
    https://learn.microsoft.com/en-us/azure/api-management/return-response-policy
    """
    synthetic_response = (
        prepared_response
        if prepared_response is not None
        else httpx.Response(200, request=httpx.Request(policy_req.method, "http://apim.local"))
    )
    synthetic_upstream = _UpstreamPayload(
        status_code=synthetic_response.status_code,
        headers=_header_map(synthetic_response.headers),
        media_type=synthetic_response.headers.get("content-type"),
        content=synthetic_response.content,
        buffered=True,
    )
    outbound = await _guarded_outbound(
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        upstream_response=synthetic_response,
        upstream=synthetic_upstream,
        cfg=cfg,
        correlation_id=correlation_id,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        attempts_used=0,
        elapsed_seconds=0,
    )
    if isinstance(outbound, Response):
        return outbound

    finalize_deferred_actions(
        PolicyRequest(
            method=policy_req.method,
            path=policy_req.path,
            query=policy_req.query.copy(),
            headers=policy_req.headers.copy(),
            variables=policy_req.variables,
            policy_variables=policy_req.policy_variables,
            body=policy_req.body,
            response_status_code=outbound.status_code,
            response_headers=outbound.headers,
            response_body=outbound.content,
            response_media_type=outbound.media_type,
        ),
        policy_runtime,
    )
    return _uncached_response(
        request=request,
        cfg=cfg,
        upstream_response=synthetic_response,
        streaming=False,
        status_code=outbound.status_code,
        response_headers=outbound.headers,
        media_type=outbound.media_type,
        content=outbound.content,
        attempts_used=0,
        elapsed_seconds=0,
        trace=_TraceContext(
            requested=trace_id is not None,
            trace_id=trace_id,
            collector=trace_collector,
        ),
        trace_store=trace_store,
        trace_base=trace_base,
    )


def _answered_by_stage(
    early: ResponseSpec,
    *,
    stage: str,
    on_error_ran: bool,
    attempts: int,
    policy_req: PolicyRequest,
    policy_runtime: Any,
    request: Request,
    route: Any,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response:
    """The reply to a call an inbound or backend policy ended."""
    from app.telemetry import set_current_span_attributes

    reason = "policy_on_error_override" if on_error_ran else f"policy_{stage}_short_circuit"
    request.state.apim_result_reason = reason
    request.state.apim_upstream_attempts = attempts
    gateway_metrics.policy_short_circuits.add(
        1,
        {
            APIM_ROUTE_NAME_ATTR: route.name,
            "apim.policy.stage": stage,
            "http.request.method": request.method,
        },
    )
    set_current_span_attributes(**{APIM_RESULT_REASON_ATTR: reason, APIM_UPSTREAM_ATTEMPTS_ATTR: attempts})
    return _policy_response(
        body=early.body,
        status_code=early.status_code,
        headers=_copy_headers(early.headers),
        media_type=early.media_type,
        correlation_id=correlation_id,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        extra={
            "upstream_url": None,
            "attempts": attempts,
            "status": early.status_code,
            "elapsed_ms": 0,
            "cache": None,
            "reason": reason,
        },
        policy_req=policy_req,
        policy_runtime=policy_runtime,
    )


async def _short_circuit_policy_stages(
    *,
    policy_docs: list[Any],
    policy_req: PolicyRequest,
    policy_runtime: Any,
    request: Request,
    route: Any,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response | None:
    """Run inbound then backend policy, returning a response if either ends the call.

    The two stages differ only in which one they name, so they share a body
    rather than being written out twice.
    """
    if not policy_docs:
        return None

    for stage, apply_stage in (("inbound", apply_inbound_async), ("backend", apply_backend_async)):
        early, on_error_ran = await _guarded_stage(
            section=stage,
            apply_stage=apply_stage,
            policy_docs=policy_docs,
            policy_req=policy_req,
            policy_runtime=policy_runtime,
        )
        if early is None:
            continue
        cached = None if on_error_ran else cache_hit_reply(policy_req)
        if cached is not None:
            # A live gateway ran the outbound policies after cache-store on a hit (2026-12-11).
            request.state.apim_result_reason = "cache_hit"
            request.state.apim_upstream_attempts = 0
            return await _respond_without_backend(
                policy_docs=outbound_after_cache_store(policy_docs),
                policy_runtime=policy_runtime,
                request=request,
                policy_req=policy_req,
                cfg=cfg,
                correlation_id=correlation_id,
                trace_id=trace_id,
                trace_store=trace_store,
                trace_base=trace_base,
                trace_collector=trace_collector,
                prepared_response=cached,
            )
        return _answered_by_stage(
            early,
            stage=stage,
            on_error_ran=on_error_ran,
            attempts=0,
            policy_req=policy_req,
            policy_runtime=policy_runtime,
            request=request,
            route=route,
            cfg=cfg,
            gateway_metrics=gateway_metrics,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
        )
    return None


def _record_arrival(
    collector: PolicyTraceCollector | None,
    request: Request,
    cfg: GatewayConfig,
    route: RouteConfig,
    policy_req: PolicyRequest,
) -> None:
    """The entries a live gateway writes before any policy runs: the request, then what it matched."""
    api = cfg.apis.get(route.api_id or "")
    operation = api.operations.get(route.operation_id or "") if api is not None else None
    if collector is None or api is None or operation is None:
        return
    service_url = (api.upstream_base_url or "").rstrip("/") + (api.upstream_path_prefix or "")
    policy_req.variables["_api_service_url"] = service_url
    # The debug credential is the caller's secret and is not part of the request Azure records.
    headers = [
        ("-".join(part.capitalize() for part in name.split("-")), value)
        for name, value in request.headers.items()
        if name.lower() != "apim-debug-authorization"
    ]
    arrived = trace_entries.inspector_request(
        scheme=request.url.scheme, method=request.method, url=str(request.url), headers=headers
    )
    matched = trace_entries.inspector_configuration(
        api_path=api.path,
        service_url=service_url or None,
        version=api.api_version,
        revision=api.revision or "1",
        method=operation.method,
        url_template=operation.url_template,
        user=str(policy_req.variables.get("subscription_owner") or "").removeprefix("portal:") or None,
        product=str(policy_req.variables.get("product_id") or "") or None,
    )
    for source, data in (("api-inspector", arrived), ("api-inspector", matched)):
        collector.entries.append(trace_entries.entry(collector.started, "inbound", source, data))
    if api.graphql is None:
        collector.entries.append(
            trace_entries.entry(collector.started, "inbound", "graphql-configuration-setup", trace_entries.NOT_GRAPHQL)
        )


def _record_forwarding(
    collector: PolicyTraceCollector | None,
    request: Request,
    cfg: GatewayConfig,
    policy_req: PolicyRequest,
    upstream_url: str,
    upstream_response: httpx.Response | None,
) -> None:
    """The backend section's two entries: the request as forwarded, then the backend's status and headers."""
    if collector is None or upstream_response is None:
        return
    forwarded = trace_entries.request_forwarder(
        method=policy_req.method,
        url=str(upstream_response.request.url) if upstream_response.request is not None else upstream_url,
        headers=list(upstream_response.request.headers.items()) if upstream_response.request is not None else [],
        timeout_seconds=cfg.proxy_timeout_seconds,
        protocol=request.url.scheme,
    )
    answered = trace_entries.backend_response(
        status_code=upstream_response.status_code,
        reason=upstream_response.reason_phrase,
        headers=list(upstream_response.headers.items()),
    )
    for source, data in (("request-forwarder", forwarded), ("forward-request", answered)):
        collector.entries.append(trace_entries.entry(collector.started, "backend", source, data))


def _note_injected_faults(trace_base: dict[str, Any], attempt: _UpstreamAttempt) -> None:
    """Mark the trace when a fault rule changed a backend call; an ordinary trace keeps its shape."""
    if attempt.injected_faults:
        trace_base["injected_faults"] = attempt.injected_faults


def _record_selected_backend(trace_collector: Any, backend_id: str | None, upstream_base_url: str) -> None:
    """Note the backend in the trace, unless a policy already recorded its own choice."""
    if trace_collector is not None and trace_collector.selected_backend is None:
        trace_collector.selected_backend = {
            "backend_id": backend_id or None,
            "base_url": upstream_base_url,
        }


def _forwarded_header_value(name: str, values: list[str]) -> str:
    """One header as a live gateway forwarded it: repeated lines joined, `a, b` as `a,b`, cookies with `; `."""
    if name == "cookie":
        return "; ".join(values)
    if name in _NOT_COMMA_LISTS:
        return ",".join(values)
    return ",".join(part.strip() for value in values for part in value.split(","))


def _initial_upstream_headers(
    request: Request, auth: AuthContext, cfg: GatewayConfig, correlation_id: str | None
) -> MultiValueMap:
    """The backend request headers before any policy runs, keyed in lower case.

    The caller's headers as they arrived, laid out as a live gateway forwarded
    them; the caller's address is added to X-Forwarded-For when the request is
    sent. Simulator identity and correlation headers are added only when the
    config opts in; APIM itself adds neither.
    """
    received = request.scope.get("apim.received_headers", request.scope.get("headers", []))
    grouped: dict[str, list[str]] = {}
    for name_bytes, value_bytes in received:
        name = name_bytes.decode("latin-1").lower()
        if name not in _NOT_FORWARDED and name not in INTERNAL_UPSTREAM_HEADERS:
            grouped.setdefault(name, []).append(value_bytes.decode("latin-1"))
    headers = MultiValueMap({name: _forwarded_header_value(name, values) for name, values in grouped.items()})
    # Without identity headers this adds nothing: build_upstream_headers then returns the scope's
    # headers, whose names sanitize_forwarding only ever removes from those received, and
    # X-Forwarded-For. tests/test_initial_upstream_headers.py compares both ways.
    if cfg.inject_simulator_identity_headers:
        simulated = build_upstream_headers(request, auth, inject_simulator_identity_headers=True)
        for key, value in simulated.items():
            if key.lower() not in grouped and key.lower() != "x-forwarded-for" and key.lower() not in _NOT_FORWARDED:
                headers[key.lower()] = value
    if cfg.propagate_simulator_correlation_id and correlation_id:
        headers.setdefault("x-correlation-id", correlation_id)
    return headers


async def _local_response(
    cfg: GatewayConfig, route: RouteConfig, policy_req: PolicyRequest, runtime: PolicyRuntime
) -> httpx.Response | None:
    """The reply to a call that needs no backend, or None when it is to be forwarded.

    With no resolvers, a live gateway forwarded a GraphQL call to the service URL without reading
    the query, and answered 400 when there was none (2026-12-16, tests/test_live_api_selection.py).
    """
    from app.graphql_execution import execute_graphql_request, unresolvable_response

    api = cfg.apis.get(route.api_id or "")
    if api is not None and api.graphql is not None and (api.graphql.resolvers or not route.upstream_base_url):
        if api.graphql.resolvers:
            response = await execute_graphql_request(api.graphql, policy_req, runtime)
        else:
            response = unresolvable_response(policy_req.method)
        response.extensions["apim_backend_id"] = "graphql"
        return response
    if not policy_req.variables.get("_forward_request_present"):
        return httpx.Response(200, content=b"", extensions={"apim_backend_id": "none"})
    return None


async def _unreadable_graphql_reply(
    refusal: UnreadableGraphQLRequest, policy_docs: list[Any], policy_req: PolicyRequest, runtime: PolicyRuntime
) -> ResponseSpec:
    """What on-error makes of it: an empty 200, or the generic 500 for a reply that cannot be written."""
    result, _ = await _run_on_error(
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=runtime,
        last_error=build_last_error(
            source="forward-request", reason=refusal.reason, message=str(refusal), scope="global", section="backend"
        ),
        status_code=refusal.status_code,
        default=ResponseSpec(status_code=200, headers={}, body=b"")
        if refusal.status_code == 200
        else _apim_500_response(),
    )
    return result


async def _answered_without_backend(
    *,
    route: RouteConfig,
    policy_docs: list[Any],
    policy_runtime: PolicyRuntime,
    request: Request,
    policy_req: PolicyRequest,
    cfg: GatewayConfig,
    correlation_id: str | None,
    trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response | None:
    """The whole reply to a call that needs no backend, or None when it is to be forwarded."""
    try:
        reply = await _local_response(cfg, route, policy_req, policy_runtime)
    except UnreadableGraphQLRequest as refusal:
        spec = await _unreadable_graphql_reply(refusal, policy_docs, policy_req, policy_runtime)
        request.state.apim_result_reason = "policy_on_error_override"
        request.state.apim_upstream_attempts = 0
        request.state.apim_upstream_duration_seconds = 0.0
        return _policy_response(
            body=spec.body,
            status_code=spec.status_code,
            headers=_copy_headers(spec.headers),
            media_type=spec.media_type if spec.body else None,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
            cfg=cfg,
            extra={
                "attempts": 0,
                "status": spec.status_code,
                "elapsed_ms": 0,
                "cache": None,
                "reason": "policy_on_error_override",
            },
            policy_req=policy_req,
            policy_runtime=policy_runtime,
        )
    if reply is None:
        return None
    request.state.apim_backend_id = reply.extensions["apim_backend_id"]
    request.state.apim_upstream_attempts = 0
    request.state.apim_upstream_duration_seconds = 0.0
    return await _respond_without_backend(
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        cfg=cfg,
        correlation_id=correlation_id,
        trace_id=trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        prepared_response=reply,
    )


def _api_for_request(cfg: GatewayConfig, request: Request) -> tuple[str, Any] | None:
    """The API whose path, version and scheme the request names, the longest path first, or None."""
    wanted = request.url.path.casefold().rstrip("/") + "/"
    under = [
        (api_id, api)
        for api_id, api in cfg.apis.items()
        if api.path.strip("/")
        and wanted.startswith("/" + api.path.strip("/").casefold() + "/")
        and api_admits_request(cfg, api, request)
    ]
    return max(under, key=lambda item: (len(item[1].path), item[1].api_version is not None), default=None)


def _refused_subscription(request: Request, cfg: GatewayConfig, route: RouteConfig | None) -> Any:
    """The subscription of a valid key that is for something else, which on-error can still read."""
    try:
        subscription = get_subscription_identity_optional(request, cfg, route)
    except GatewayError:
        return None
    if subscription is None:
        return None
    return subscription_members(cfg, subscription, sent_subscription_key(request, cfg, route))


async def _unmatched_operation_response(
    request: Request,
    cfg: GatewayConfig,
    *,
    route: RouteConfig | None = None,
    status_code: int = 404,
    message: str = "Resource not found",
    headers: Mapping[str, str] | None = None,
    last_error: LastError | None = None,
) -> Response | None:
    """What policies make of a request the gateway refused: `cors` for a refused key, then on-error.

    A live gateway ran the API's on-error with LastError naming `configuration`
    as the source and OperationNotFound as the reason, and answered 404
    (tests/fixtures/azure_capture/traces.jsonl). It did the same for a missing
    or invalid subscription key, with the source `authorization`
    (tests/fixtures/azure_limits_2026-12-11.json). None when no API owns the
    path or no policy changes anything, so the caller gets the plain refusal.
    """
    found = _api_for_request(cfg, request)
    api_id, api = found or (None, None)
    if route is not None:
        docs = _policy_document_stack(cfg, route, "", request.app.state.policy_cache)
    elif api is not None and api.policies_xml:
        global_documents = [xml for xml in (*cfg.policies_xml_documents, cfg.policies_xml) if xml]
        scoped = [("global", xml) for xml in global_documents] + [(f"api:{api_id}", api.policies_xml)]
        docs = [
            dataclasses.replace(
                parse_policies_xml(xml, policy_fragments=cfg.policy_fragments, gateway_config=cfg), scope=scope
            )
            for scope, xml in scoped
        ]
    else:
        return None
    sent = {name.lower(): value for name, value in request.headers.items()}
    policy_req = PolicyRequest(
        method=request.method,
        path=request.url.path,
        query=dict(request.query_params),
        headers=sent,
        variables={
            "api_id": api_id,
            "_request_headers": sent,
            "_request_query": dict(request.query_params),
            "_expression_subscription": _refused_subscription(request, cfg, route),
        },
    )
    runtime = PolicyRuntime(gateway_config=cfg, http_client=request.app.state.http_client)
    default = ResponseSpec(
        status_code=status_code,
        headers={"content-type": "application/json", **{k.lower(): v for k, v in (headers or {}).items()}},
        body=gateway_error_body(status_code, message),
    )
    if route is not None:
        answer = apply_cors_before_key_check(docs, policy_req, runtime)
        if answer is not None:
            request.state.apim_result_reason = "policy_inbound_short_circuit"
            return Response(status_code=answer.status_code, headers=answer.headers)
    plain = dict(default.headers)
    apply_pending_response_headers(policy_req, default.headers)
    if last_error is None:
        last_error = build_last_error(
            source="configuration",
            reason="OperationNotFound",
            message="Unable to match incoming request to an operation.",
            scope=None,
            section="backend",
            policy_id=None,
        )
    result, returned = await _run_on_error(
        policy_docs=docs,
        policy_req=policy_req,
        policy_runtime=runtime,
        last_error=last_error,
        status_code=status_code,
        default=default,
    )
    if not returned and result == dataclasses.replace(default, headers=plain):
        return None
    return _response_with_headers(
        content=result.body, status_code=result.status_code, headers=result.headers, media_type=None
    )


def _note_refusal(request: Request, cfg: GatewayConfig, exc: HTTPException) -> LastError | None:
    """Log the predefined error Azure reports for a call that reached no policy.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies#predefined-errors-for-built-in-steps
    """
    if getattr(request.state, "apim_result_reason", None) == "no_route":
        found = _api_for_request(cfg, request)
        note(request, ApiId=found[0] if found else None)
        source, reason = "configuration", "OperationNotFound"
        message = "Unable to match incoming request to an operation."
    else:
        message = str(exc.detail)
        reasons = {
            MISSING_SUBSCRIPTION_KEY_MESSAGE: "SubscriptionKeyNotFound",
            INVALID_SUBSCRIPTION_KEY_MESSAGE: "SubscriptionKeyInvalid",
        }
        if message not in reasons:
            return None
        source, reason = "authorization", reasons[message]
    last_error = build_last_error(source=source, reason=reason, message=message)
    note_last_error(request, last_error)
    return last_error


async def _admit_or_answer(request: Request, cfg: GatewayConfig) -> _AdmittedRequest | Response:
    """The admitted request, or what on-error answers when no operation matched."""
    try:
        return _admit_request(request, cfg)
    except HTTPException as exc:
        refusal = _note_refusal(request, cfg, exc)
        unmatched = None
        if getattr(request.state, "apim_result_reason", None) == "no_route":
            unmatched = await _unmatched_operation_response(request, cfg)
        elif refusal is not None:
            resolved = resolve_route(cfg, request)
            unmatched = await _unmatched_operation_response(
                request,
                cfg,
                route=resolved.route if resolved else None,
                status_code=exc.status_code,
                message=str(exc.detail),
                headers=exc.headers,
                last_error=build_last_error(
                    source=refusal["Source"] or "",
                    reason=refusal["Reason"],
                    message=refusal["Message"] or "",
                    scope=None,
                    section="backend",
                    policy_id=None,
                ),
            )
        if unmatched is None:
            raise
        return unmatched


class _CallerWatch:
    """Ends a request whose caller has hung up.

    A live gateway closed its backend connections within milliseconds of the
    caller going away, for a forward-request, a send-request and every child of
    a wait (2026-12-15). Servers only report a disconnect to whoever is reading
    the request, so once the body is in, this reads on until the reply is ready.
    """

    def __init__(self, request: Request) -> None:
        self._request = request
        self._task: asyncio.Task[None] | None = None
        self.gone = False

    def start(self) -> None:
        serving = asyncio.current_task()
        if serving is not None:
            self._task = asyncio.create_task(self._watch(serving))

    async def _watch(self, serving: asyncio.Task[Any]) -> None:
        message = await self._request.receive()
        if message["type"] == "http.disconnect":
            self.gone = True
            serving.cancel()

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()


_RAW_NON_ASCII = re.compile(rb"[\x80-\xff]")


def escape_raw_query_bytes(request: Request) -> None:
    """Write raw non-ASCII query bytes as `%XX`, before anything reads the query.

    A live gateway forwarded `?a=é` sent as raw UTF-8 as `?a=%C3%A9`, as it
    forwarded the escaped form (2026-12-11), so the request is read as if it had
    been escaped: the forwarded query, expressions, traces and logs all see one
    spelling. Starlette would otherwise decode the query as UTF-8 for
    `request.url`, which raises on a byte that is not UTF-8, and as Latin-1 for
    `request.query_params`, which double-encodes one that is.
    """
    raw = request.scope.get("query_string")
    if raw and not raw.isascii():
        request.scope["query_string"] = _RAW_NON_ASCII.sub(lambda match: b"%%%02X" % match.group(0)[0], raw)
        for cached in ("_url", "_query_params"):
            request.__dict__.pop(cached, None)


async def execute_gateway_request(request: Request) -> Response:
    escape_raw_query_bytes(request)
    cfg: GatewayConfig = request.app.state.gateway_config
    admitted = await _admit_or_answer(request, cfg)
    if isinstance(admitted, Response):
        return admitted
    releases: list[Callable[[], None]] = []
    token = PENDING_SLOT_RELEASES.set(releases)
    caller = _CallerWatch(request)
    try:
        return await _serve_admitted(request, cfg, admitted, caller)
    except asyncio.CancelledError:
        serving = asyncio.current_task()
        if not caller.gone or serving is None:
            raise
        serving.uncancel()
        request.state.apim_result_reason = "client_disconnected"
        return Response(status_code=499)  # nobody is left to read it; the request log keeps it
    finally:
        caller.stop()
        # A limit-concurrency slot is freed when the backend answers; this frees it on any other way out.
        for release in releases:
            release()
        PENDING_SLOT_RELEASES.reset(token)


@dataclass
class _WaitForward:
    """The backend call a forward-request makes from inside a wait, where its siblings run beside it."""

    request: Request
    cfg: GatewayConfig
    route: Any
    auth: AuthContext
    policy_req: PolicyRequest
    client: httpx.AsyncClient
    started: bool = False
    settled: bool = False
    choice: _BackendChoice | None = None
    attempt: _UpstreamAttempt | None = None

    async def forward(self) -> None:
        self.started = True
        try:
            choice = self._choose()
        except HTTPException:
            # _serve_admitted makes the same choice again, and answers the refusal as for any request.
            self.settled = not abandoned_by_wait()
            return
        attempt = await _send_upstream_with_retries(
            tls_client_pool=self.request.app.state.tls_client_pool,
            faults=self.request.app.state.fault_store,
            client=self.client,
            cfg=self.cfg,
            method=self.policy_req.method,
            upstream_url=_build_policy_upstream_url(self.route, self.policy_req, choice.upstream_base_url),
            policy_req=self.policy_req,
            upstream_auth=choice.upstream_auth,
            route=self.route,
            pool=choice.pool,
        )
        self.choice, self.attempt = choice, attempt
        if abandoned_by_wait():
            await self.close()
        else:
            self.settled = True

    def _choose(self) -> _BackendChoice:
        _enforce_authz_with_policy_claims(
            request=self.request, route=self.route, auth=self.auth, policy_req=self.policy_req, cfg=self.cfg
        )
        return _choose_backend(
            cfg=self.cfg,
            route=self.route,
            policy_req=self.policy_req,
            backend_health=self.request.app.state.backend_health,
            request=self.request,
        )

    async def around(self, stages: Awaitable[Response | None]) -> Response | None:
        """Run the stages before the backend's; an answer or a failure from them leaves no backend reply open."""
        answered = True
        try:
            response = await stages
            answered = response is not None
        finally:
            if answered:
                await self.close()
        if self.started and not self.settled:
            # The wait went on with another child: a live gateway ran outbound on an empty 200 (2026-12-15).
            self.policy_req.variables.pop("_forward_request_present", None)
        return response

    async def close(self) -> None:
        attempt, self.choice, self.attempt = self.attempt, None, None
        if attempt is not None and attempt.response is not None:
            await attempt.response.aclose()


async def _answered_before_backend(
    waited: _WaitForward,
    *,
    route: RouteConfig,
    auth: AuthContext,
    policy_docs: list[Any],
    policy_runtime: Any,
    request: Request,
    policy_req: PolicyRequest,
    cfg: GatewayConfig,
    gateway_metrics: Any,
    correlation_id: str | None,
    trace_id: str | None,
    response_trace_id: str | None,
    trace_store: dict[str, Any],
    trace_base: dict[str, Any],
    trace_collector: Any,
) -> Response | None:
    """The reply a policy gives before any backend is called, or None to go on to the backend."""
    short_circuit = await waited.around(
        _short_circuit_policy_stages(
            policy_docs=policy_docs,
            policy_req=policy_req,
            policy_runtime=policy_runtime,
            request=request,
            route=route,
            cfg=cfg,
            gateway_metrics=gateway_metrics,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
        )
    )
    if short_circuit is not None:
        return short_circuit

    _enforce_authz_with_policy_claims(request=request, route=route, auth=auth, policy_req=policy_req, cfg=cfg)

    return await _answered_without_backend(
        route=route,
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        cfg=cfg,
        correlation_id=correlation_id,
        trace_id=response_trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
    )


def _note_backend_call(
    request: Request,
    policy_req: PolicyRequest,
    backend_id: str | None,
    upstream_url: str,
    upstream_response: httpx.Response | None,
) -> None:
    note(
        request,
        BackendId=backend_id or None,
        BackendMethod=policy_req.method,
        BackendUrl=without_query(upstream_url),
        BackendResponseCode=upstream_response.status_code if upstream_response is not None else None,
    )


async def _serve_admitted(
    request: Request, cfg: GatewayConfig, admitted: _AdmittedRequest, caller: _CallerWatch
) -> Response:
    from app.telemetry import set_current_span_attributes

    gateway_metrics = request.app.state.gateway_metrics
    resolved, route, auth, effective_product_id = (
        admitted.resolved,
        admitted.route,
        admitted.auth,
        admitted.effective_product_id,
    )

    policy_docs = _policy_document_stack(cfg, route, effective_product_id, request.app.state.policy_cache)
    request.state.apim_api_id = route.api_id

    body = await _read_body_within_limit(request, cfg)
    caller.start()
    capture_stage(request.state, cfg, "frontend_request", headers=list(request.headers.items()), body=body)
    request.state.apim_operation_id = route.operation_id
    correlation_id = getattr(request.state, "correlation_id", None) or request.headers.get("x-correlation-id")
    headers = _initial_upstream_headers(request, auth, cfg, correlation_id)
    # Debug credentials authorize gateway tracing, not the backend.
    headers.pop("apim-debug-authorization", None)

    forwarding = _ForwardingContext.read(request)
    request.state.apim_client_ip = forwarding.client_ip
    subscription_owner, subscription_groups = _subscription_context(cfg, auth)

    policy_req = _build_policy_request(
        cfg=cfg,
        request=request,
        route=route,
        auth=auth,
        resolved=resolved,
        headers=headers,
        body=body,
        effective_product_id=effective_product_id,
        correlation_id=correlation_id,
        forwarding=forwarding,
        subscription_owner=subscription_owner,
        subscription_groups=subscription_groups,
    )

    request.state.apim_policy_variables = policy_req.variables
    # Noted before any policy runs, as a policy can set variables of the same names.
    note(
        request,
        ProductId=effective_product_id or None,
        ApimSubscriptionId=auth.subscription.id if auth.subscription else None,
        # The subscription's owner, whoever any token on the call names.
        UserId=(subscription_owner or "").removeprefix("portal:") or None,
    )
    trace = _TraceContext.read(request, cfg, route.api_id)
    trace_requested, trace_id, trace_collector = trace.requested, trace.trace_id, trace.collector
    # context.Tracing: the policy request was built before the trace was read.
    policy_req.variables["_tracing"] = trace_requested
    client: httpx.AsyncClient = request.app.state.http_client
    policy_runtime = PolicyRuntime(
        tls_client_pool=request.app.state.tls_client_pool,
        background_tasks=request.app.state.policy_background_tasks,
        gateway_config=cfg,
        http_client=client,
        timeout_seconds=cfg.proxy_timeout_seconds,
        trace=trace_collector,
        openid_cache=request.app.state.policy_openid_cache,
        response_cache=request.app.state.policy_response_cache,
        value_cache=request.app.state.policy_value_cache,
        concurrency_slots=request.app.state.concurrency_slots,
        llm_metric_emitter=lambda amount, attributes: gateway_metrics.llm_tokens.add(amount, attributes),
        custom_metric_emitter=lambda amount, attributes: gateway_metrics.custom_metrics.add(amount, attributes),
    )

    set_current_span_attributes(
        **{
            "apim.trace.requested": trace_requested,
            "apim.subscription.authorized": auth.subscription is not None,
        }
    )

    _record_arrival(trace_collector, request, cfg, route, policy_req)
    trace_store: dict[str, Any] = request.app.state.trace_store
    trace_base = {
        "api_id": route.api_id,
        "route": route.name,
        "correlation_id": correlation_id,
        **forwarding.as_trace_fields(),
        "upstream_url": None,
    }

    waited = _WaitForward(request, cfg, route, auth, policy_req, client)
    policy_runtime.forward = waited.forward
    response_trace_id = trace_id if trace_requested else None
    answered = await _answered_before_backend(
        waited,
        route=route,
        auth=auth,
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        cfg=cfg,
        gateway_metrics=gateway_metrics,
        correlation_id=correlation_id,
        trace_id=trace_id,
        response_trace_id=response_trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
    )
    if answered is not None:
        return answered

    choice = waited.choice or _choose_backend(
        cfg=cfg,
        route=route,
        policy_req=policy_req,
        backend_health=request.app.state.backend_health,
        request=request,
    )
    upstream_base_url = choice.upstream_base_url
    upstream_auth = choice.upstream_auth
    backend_id = choice.pool.backend_id
    policy_req.variables["backend_id"] = backend_id or ""

    request.state.apim_backend_id = backend_id or "direct"
    set_current_span_attributes(
        **{
            APIM_BACKEND_ID_ATTR: request.state.apim_backend_id,
            "apim.policy.documents": len(policy_docs),
        }
    )

    _record_selected_backend(trace_collector, backend_id, upstream_base_url)

    upstream_url = _build_policy_upstream_url(route, policy_req, upstream_base_url)
    policy_req.variables["upstream_url"] = upstream_url
    trace_base["upstream_url"] = upstream_url

    policy_response_cache_active = bool(policy_req.variables.get("_policy_response_cache_active"))
    cache_key = _gateway_cache_key(
        cfg=cfg,
        request=request,
        upstream_url=upstream_url,
        policy_req=policy_req,
        policy_response_cache_active=policy_response_cache_active,
    )
    hit = _serve_cached_exchange(
        cache_key=cache_key,
        request=request,
        route=route,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        trace_base=trace_base,
        trace_collector=trace_collector,
        cfg=cfg,
        gateway_metrics=gateway_metrics,
        correlation_id=correlation_id,
        trace_id=trace_id,
    )
    if hit is not None:
        await waited.close()
        return hit

    attempt_result = waited.attempt or await _send_upstream_with_retries(
        tls_client_pool=request.app.state.tls_client_pool,
        faults=request.app.state.fault_store,
        client=client,
        cfg=cfg,
        method=policy_req.method,
        upstream_url=upstream_url,
        policy_req=policy_req,
        upstream_auth=upstream_auth,
        route=route,
        pool=choice.pool,
    )
    attempt_result = await _guarded_retry(
        attempt_result,
        policy_docs=policy_docs,
        client=client,
        cfg=cfg,
        route=route,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        request=request,
        gateway_metrics=gateway_metrics,
        correlation_id=correlation_id,
        trace_id=response_trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
    )
    policy_runtime.missed_cache_keys.clear()  # the request waited for the backend; see CacheLookupValue
    capture_stage(request.state, cfg, "backend_request", headers=policy_req.headers, body=policy_req.body)
    upstream_response = attempt_result.response
    attempts_used = attempt_result.attempts
    last_exc = attempt_result.error
    backend_id = attempt_result.pool.backend_id
    upstream_url = attempt_result.upstream_url
    elapsed_seconds = attempt_result.elapsed_seconds
    policy_req.variables["backend_id"] = backend_id or ""
    _record_forwarding(trace_collector, request, cfg, policy_req, upstream_url, upstream_response)
    _note_injected_faults(trace_base, attempt_result)

    request.state.apim_upstream_attempts = attempts_used
    _note_backend_call(request, policy_req, backend_id, upstream_url, upstream_response)

    if upstream_response is None:
        return attempt_result.answer or await _fail_upstream_unavailable(
            request=request,
            cfg=cfg,
            policy_docs=policy_docs,
            policy_req=policy_req,
            policy_runtime=policy_runtime,
            attempts_used=attempts_used,
            elapsed_seconds=elapsed_seconds,
            last_exc=last_exc,
            correlation_id=correlation_id,
            trace_id=trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
        )

    request.state.apim_upstream_duration_seconds = elapsed_seconds
    _require_buffering_for_outbound(policy_docs, policy_req, policy_runtime)
    upstream = await _read_upstream_response(
        upstream_response=upstream_response,
        correlation_id=correlation_id,
        pool=attempt_result.pool,
        cfg=cfg,
        cache_key=cache_key,
        policy_req=policy_req,
        policy_response_cache_active=policy_response_cache_active,
        records_body=trace_requested or logs_response_body(cfg, route.api_id),
    )
    capture_stage(
        request.state,
        cfg,
        "backend_response",
        headers=upstream.headers,
        body=upstream.content if upstream.buffered else None,
    )
    response_headers, media_type, content = upstream.headers, upstream.media_type, upstream.content
    upstream_status_code = upstream.status_code
    requires_buffering = upstream.buffered

    backend_error_response = await _handle_backend_error_status(
        request=request,
        cfg=cfg,
        policy_docs=policy_docs,
        policy_req=policy_req,
        policy_runtime=policy_runtime,
        upstream_response=upstream_response,
        upstream=upstream,
        attempts_used=attempts_used,
        elapsed_seconds=elapsed_seconds,
        trace=trace,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_id=response_trace_id,
        trace_collector=trace_collector,
        correlation_id=correlation_id,
    )
    if backend_error_response is not None:
        return backend_error_response

    outbound = await _guarded_outbound(
        policy_docs=policy_docs,
        policy_runtime=policy_runtime,
        request=request,
        policy_req=policy_req,
        upstream_response=upstream_response,
        upstream=upstream,
        cfg=cfg,
        correlation_id=correlation_id,
        trace_id=response_trace_id,
        trace_store=trace_store,
        trace_base=trace_base,
        trace_collector=trace_collector,
        attempts_used=attempts_used,
        elapsed_seconds=elapsed_seconds,
    )
    if isinstance(outbound, Response):
        return outbound
    response_headers, content, media_type = outbound.headers, outbound.content, outbound.media_type
    upstream_status_code = outbound.status_code
    requires_buffering = requires_buffering or outbound.replaced

    finalize_deferred_actions(
        PolicyRequest(
            method=policy_req.method,
            path=policy_req.path,
            query=policy_req.query.copy(),
            headers=policy_req.headers.copy(),
            variables=policy_req.variables,
            policy_variables=policy_req.policy_variables,
            body=policy_req.body,
            response_status_code=upstream_status_code,
            response_headers=response_headers,
            response_body=content,
            response_media_type=media_type,
        ),
        policy_runtime,
    )

    if cache_key is not None:
        return _store_and_respond(
            request=request,
            cfg=cfg,
            route=route,
            gateway_metrics=gateway_metrics,
            cache_key=cache_key,
            status_code=upstream_status_code,
            response_headers=response_headers,
            media_type=media_type,
            content=content,
            attempts_used=attempts_used,
            elapsed_seconds=elapsed_seconds,
            trace_id=response_trace_id,
            trace_store=trace_store,
            trace_base=trace_base,
            trace_collector=trace_collector,
        )

    return _uncached_response(
        request=request,
        cfg=cfg,
        upstream_response=upstream_response,
        streaming=cfg.proxy_streaming and not requires_buffering,
        status_code=upstream_status_code,
        response_headers=response_headers,
        media_type=media_type,
        content=content,
        attempts_used=attempts_used,
        elapsed_seconds=elapsed_seconds,
        trace=trace,
        trace_store=trace_store,
        trace_base=trace_base,
    )
