from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.routing import BaseRoute, Match
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import GatewayConfig, load_config, validate_policy_config
from app.control_plane import TOKEN_PATH, build_token_router
from app.cors_preflight import answer_preflight
from app.debug_credentials import build_debug_router
from app.fault_injection import build_fault_router
from app.gateway_errors import GatewayError, gateway_error_handler
from app.graphql_resolvers import build_graphql_management_router
from app.landing_page import render_landing_page, wants_html
from app.local_api_center import build_api_center_router
from app.local_monitoring import build_monitoring_router
from app.management_api import shared_management_router
from app.management_service import ManagementService
from app.messaging_management import build_logger_authoring_router
from app.openapi_export import build_openapi_export_router
from app.policy_transforms import build_cross_domain_router
from app.portal_customization import build_portal_customization_router
from app.proxy import build_user_payload, resolve_route
from app.request_pipeline import (
    APIM_BACKEND_ID_ATTR,
    APIM_CACHE_RESULT_ATTR,
    APIM_RESULT_REASON_ATTR,
    APIM_ROUTE_NAME_ATTR,
    APIM_TRACE_REQUESTED_ATTR,
    APIM_UPSTREAM_ATTEMPTS_ATTR,
    cached_gateway_response,
    escape_raw_query_bytes,
    execute_gateway_request,
)
from app.runtime_reset import build_reset_router, install_runtime_stores
from app.security import OIDCVerifier, authenticate_request, require_management_access
from app.site_chrome import operator_console_url
from app.telemetry import (
    ObservabilityRuntime,
    configure_observability,
    get_correlation_id,
    instrument_fastapi_app,
    instrument_httpx_client,
    reset_correlation_id,
    set_correlation_id,
)
from app.urls import AZURE_HEALTH_PATH, CATCH_ALL_PATH
from app.version_workflow import build_version_workflow_router
from app.workload_identity import build_workload_identity_router

logger = logging.getLogger("apim-simulator")

APIM_SERVICE_NAME = "apim-simulator"
APIM_SERVICE_VERSION = "0.4.0"
_GATEWAY_METRICS: GatewayMetrics | None = None


@dataclass(frozen=True)
class GatewayMetrics:
    requests: Any
    request_duration: Any
    upstream_duration: Any
    cache_events: Any
    policy_short_circuits: Any
    config_reloads: Any
    llm_tokens: Any
    custom_metrics: Any


def _serialize_gateway_config(cfg: GatewayConfig) -> str:
    payload = cfg.model_dump(mode="json")
    for gateway_id, gateway in cfg.gateways.items():
        if gateway.access_token is not None:
            payload["gateways"][gateway_id]["access_token"] = gateway.access_token.get_secret_value()
    if payload.get("apis"):
        payload["routes"] = []
    if cfg.secret_storage.enabled:
        from app.secret_storage import encrypt_config

        payload = encrypt_config(payload, cfg.secret_storage.key_env)
    return json.dumps(payload, indent=2) + "\n"


_cached_gateway_response = cached_gateway_response


def _get_gateway_metrics(telemetry: ObservabilityRuntime) -> GatewayMetrics:
    global _GATEWAY_METRICS
    if _GATEWAY_METRICS is not None:
        return _GATEWAY_METRICS

    meter = telemetry.meter
    _GATEWAY_METRICS = GatewayMetrics(
        requests=meter.create_counter(
            "apim.gateway.requests",
            description="Count of requests handled by the APIM simulator gateway",
        ),
        request_duration=meter.create_histogram(
            "apim.gateway.request.duration",
            unit="s",
            description="End-to-end gateway request duration",
        ),
        upstream_duration=meter.create_histogram(
            "apim.gateway.upstream.duration",
            unit="s",
            description="Duration spent waiting on upstream backends",
        ),
        cache_events=meter.create_counter(
            "apim.gateway.cache.events",
            description="Gateway response cache outcomes",
        ),
        policy_short_circuits=meter.create_counter(
            "apim.gateway.policy.short_circuits",
            description="Requests terminated by inbound or backend APIM policy stages",
        ),
        config_reloads=meter.create_counter(
            "apim.gateway.config.reloads",
            description="Gateway config reload attempts",
        ),
        llm_tokens=meter.create_counter(
            "apim.llm.tokens",
            unit="{token}",
            description="LLM tokens observed by llm-emit-token-metric policies",
        ),
        custom_metrics=meter.create_counter(
            "apim.policy.metric",
            description="Custom metrics emitted by emit-metric policies",
        ),
    )
    return _GATEWAY_METRICS


def _request_route_label(request: Request) -> str:
    apim_route_name = getattr(request.state, "apim_route_name", None)
    if apim_route_name:
        return apim_route_name

    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if route_path:
        return str(route_path)
    return request.url.path


def _request_client_ip(request: Request) -> str:
    state_value = getattr(request.state, "apim_client_ip", None)
    if state_value:
        return state_value
    if request.client is not None:
        return request.client.host
    return ""


def _request_observation_attrs(request: Request, status_code: int) -> dict[str, str | int | bool]:
    return {
        "http.request.method": request.method,
        "http.response.status_code": status_code,
        "http.route": _request_route_label(request),
        APIM_ROUTE_NAME_ATTR: getattr(request.state, "apim_route_name", "none"),
        APIM_CACHE_RESULT_ATTR: getattr(request.state, "apim_cache_result", "none"),
        APIM_BACKEND_ID_ATTR: getattr(request.state, "apim_backend_id", "none"),
        APIM_TRACE_REQUESTED_ATTR: bool(getattr(request.state, "apim_trace_requested", False)),
    }


def _record_request_observation(request: Request, *, status_code: int, duration_seconds: float) -> None:
    metrics: GatewayMetrics = request.app.state.gateway_metrics
    attrs = _request_observation_attrs(request, status_code)
    metrics.requests.add(1, attrs)
    metrics.request_duration.record(duration_seconds, attrs)

    upstream_duration = getattr(request.state, "apim_upstream_duration_seconds", None)
    if upstream_duration is not None:
        metrics.upstream_duration.record(upstream_duration, attrs)


def _access_log_fields(request: Request, *, status_code: int, duration_seconds: float) -> dict[str, Any]:
    return {
        "event.name": "http.request.completed",
        "http.request.method": request.method,
        "url.path": request.url.path,
        "http.route": _request_route_label(request),
        "http.response.status_code": status_code,
        "duration_ms": round(duration_seconds * 1000, 3),
        "network.client.ip": _request_client_ip(request),
        "correlation_id": get_correlation_id() or getattr(request.state, "correlation_id", None),
        APIM_ROUTE_NAME_ATTR: getattr(request.state, "apim_route_name", None),
        APIM_BACKEND_ID_ATTR: getattr(request.state, "apim_backend_id", None),
        APIM_CACHE_RESULT_ATTR: getattr(request.state, "apim_cache_result", None),
        APIM_TRACE_REQUESTED_ATTR: getattr(request.state, "apim_trace_requested", False),
        APIM_UPSTREAM_ATTEMPTS_ATTR: getattr(request.state, "apim_upstream_attempts", None),
        APIM_RESULT_REASON_ATTR: getattr(request.state, "apim_result_reason", None),
    }


def _build_oidc_verifiers(cfg: GatewayConfig) -> dict[str, OIDCVerifier]:
    """One verifier per configured provider, or a single default provider.

    `oidc_providers` and `oidc` are alternative spellings of the same thing;
    the plural form wins when both are present.
    """
    if cfg.oidc_providers:
        return {
            provider_id: OIDCVerifier(
                provider.issuer,
                provider.audience,
                config=cfg,
                ca_file=provider.ca_file,
                jwks_uri=provider.jwks_uri,
                jwks=provider.jwks,
            )
            for provider_id, provider in cfg.oidc_providers.items()
        }
    if cfg.oidc is not None:
        return {
            "default": OIDCVerifier(
                cfg.oidc.issuer,
                cfg.oidc.audience,
                config=cfg,
                ca_file=cfg.oidc.ca_file,
                jwks_uri=cfg.oidc.jwks_uri,
                jwks=cfg.oidc.jwks,
            )
        }
    return {}


@dataclass(frozen=True)
class _ConfigFingerprint:
    """What the watcher compares between polls.

    A Kubernetes ConfigMap is mounted as a symlink that is swapped on update, so
    the mtime of the path can stay put while the content changes. Both halves
    have to be watched, and neither on its own is enough.
    """

    mtime: float = 0.0
    target: str = ""

    @classmethod
    def read(cls, path: Path) -> _ConfigFingerprint | None:
        """The current fingerprint, or None if the path cannot be read."""
        try:
            if not path.exists():
                return None
            return cls(
                mtime=path.stat().st_mtime,
                target=str(path.resolve()) if path.is_symlink() else "",
            )
        except OSError:
            return None

    def succeeds(self, previous: _ConfigFingerprint) -> bool:
        """True when this reading means the file changed since `previous`.

        An empty target is "not a symlink", not "the symlink went away", so it
        never counts as a change on its own.
        """
        if self.mtime != previous.mtime:
            return True
        return bool(self.target) and self.target != previous.target


async def _watch_config(
    config_path: str,
    *,
    resolve_manager: Callable[[], ManagementService | None],
    interval: float = 5.0,
) -> None:
    """Reload the tenant document whenever its file changes on disk."""
    path = Path(config_path)
    seen = _ConfigFingerprint.read(path) or _ConfigFingerprint()
    logger.info("config watcher started | path=%s | interval=%.1fs", config_path, interval)

    while True:
        await asyncio.sleep(interval)
        try:
            current = _ConfigFingerprint.read(path)
            if current is None or not current.succeeds(seen):
                continue
            manager = resolve_manager()
            if manager is None:
                logger.warning("config watcher skipped reload because management service was unavailable")
                continue
            seen = current
            consume_saved_save = getattr(manager, "consume_saved_config_fingerprint", None)
            if consume_saved_save is not None and consume_saved_save(path):
                logger.debug("config watcher observed a management save")
                continue
            logger.info("config file changed, reloading...")
            manager.reload_config()
        except Exception as exc:  # noqa: BLE001 - a watcher must outlive one bad reload
            logger.warning("config watcher error: %s", exc)


@dataclass(frozen=True)
class _WatchSettings:
    """How the environment asks for config watching."""

    path: str
    enabled: bool
    interval: float

    @classmethod
    def from_env(cls) -> _WatchSettings:
        return cls(
            path=os.getenv("APIM_CONFIG_PATH", "").strip(),
            enabled=os.getenv("APIM_CONFIG_WATCH", "false").lower() == "true",
            interval=float(os.getenv("APIM_CONFIG_WATCH_INTERVAL", "5")),
        )

    @property
    def active(self) -> bool:
        return bool(self.path) and self.enabled


def _install_request_state(request: Request, correlation_id: str) -> None:
    """Seed the per-request fields the pipeline and the access log both read."""
    request.state.correlation_id = correlation_id
    request.state.apim_cache_result = "none"
    request.state.apim_backend_id = "none"
    request.state.apim_upstream_attempts = 0
    request.state.apim_trace_requested = False
    request.state.apim_result_reason = None
    request.state.apim_policy_variables = {}
    request.state.apim_log = {}


def _reset_runtime_stores(app: FastAPI) -> None:
    """Give the app the empty per-process stores the pipeline expects."""
    install_runtime_stores(app)


def _build_gateway_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """The gateway's own endpoints: health, probes, reload, traces, identity."""
    router = APIRouter()

    @router.get("/", response_model=None)
    async def root_hint(request: Request, response: Response) -> dict[str, Any] | Response:
        cfg: GatewayConfig = request.app.state.gateway_config
        # An API may be published with an empty path; its own GET / comes before this page.
        if resolve_route(cfg, request) is not None:
            return await _serve_api_call(request)
        if wants_html(request.headers.get("accept", "")):
            page = render_landing_page(cfg, origin=str(request.base_url).rstrip("/"))
            return HTMLResponse(page, headers={"Vary": "Accept", "Cache-Control": "no-cache"})
        response.headers["Vary"] = "Accept"
        route_prefixes = sorted({route.path_prefix or "/" for route in cfg.routes})
        return {
            "service": cfg.service.display_name,
            "message": (
                f"This is an API gateway. Try {AZURE_HEALTH_PATH}, /apim/startup, or one of the configured route prefixes."
            ),
            "gateway_endpoints": [AZURE_HEALTH_PATH, "/apim/health", "/apim/startup"],
            "route_prefixes": route_prefixes,
            "management": {
                "enabled": cfg.control_plane.enabled,
                "status_path": "/apim/management/status" if cfg.control_plane.enabled else None,
                "required_header": "Authorization: Bearer <token>" if cfg.control_plane.enabled else None,
                "token_path": TOKEN_PATH if cfg.control_plane.enabled and cfg.control_plane.local_clients else None,
            },
            "operator_console": {
                "url": operator_console_url(),
                "note": "Open it in a browser. The gateway serves it.",
            },
        }

    # A live gateway answered GET alone; HEAD and POST got the 404 of a path with no API.
    # The recording is tests/fixtures/azure_health_2026-12-15.json.
    @router.get(AZURE_HEALTH_PATH, include_in_schema=False)
    async def azure_health() -> Response:
        return Response(status_code=200, media_type="application/json")

    @router.get("/apim/health")
    async def health() -> dict[str, str]:
        return {"status": "healthy"}

    @router.get("/apim/startup")
    async def startup(request: Request) -> dict[str, str]:
        """Startup probe: 200 only once the app is ready to serve traffic."""
        if not getattr(request.app.state, "startup_complete", False):
            raise HTTPException(status_code=503, detail="Starting up")
        return {"status": "started"}

    @router.post("/apim/reload")
    async def reload_config(request: Request) -> dict[str, Any]:
        """Reload configuration from file. Needs a token with the operate permission."""
        if getattr(request.app.state, "self_hosted_gateway", None) is not None:
            raise HTTPException(status_code=405, detail="Self-hosted gateway configuration is read-only")
        require_management_access(request, permission="operate")
        reload_fn = getattr(request.app.state, "config_reload_fn", None)
        if reload_fn is None:
            raise HTTPException(status_code=500, detail="Reload not available")
        new_cfg = reload_fn()
        return {
            "status": "reloaded",
            "routes": len(new_cfg.routes),
            "products": len(new_cfg.products),
            "subscriptions": len(new_cfg.subscription.subscriptions),
        }

    @router.get("/apim/trace/{trace_id}")
    async def get_trace(trace_id: str, request: Request) -> dict[str, Any]:
        cfg: GatewayConfig = request.app.state.gateway_config
        if not cfg.trace_enabled:
            raise HTTPException(status_code=404, detail="Not found")
        trace_store: dict[str, Any] = request.app.state.trace_store
        entry = trace_store.get(trace_id)
        api_id = entry.get("api_id") if entry is not None else None
        if not cfg.trace_allow_unauthenticated:
            require_management_access(request, permission="debug", api_id=api_id)

        if entry is None:
            raise HTTPException(status_code=404, detail="Not found")
        return entry

    @router.get("/apim/user")
    async def current_user(request: Request) -> dict:
        cfg: GatewayConfig = request.app.state.gateway_config
        verifiers: dict[str, OIDCVerifier] = request.app.state.oidc_verifiers
        auth = authenticate_request(request, cfg, verifiers)
        return build_user_payload(auth, None, None)

    return router


async def _serve_api_call(request: Request) -> Response:
    # A request line with raw non-ASCII bytes got an empty 400 from a live gateway (2026-12-11).
    if any(byte > 0x7F for byte in request.scope.get("raw_path") or b""):
        return Response(status_code=400)
    # The preflight answer reads the URL before the pipeline does.
    escape_raw_query_bytes(request)
    preflight = await answer_preflight(request)
    if preflight is not None:
        return preflight
    try:
        return await execute_gateway_request(request)
    except GatewayError:
        raise
    except HTTPException as exc:
        raise GatewayError.from_http_exception(exc) from exc


def _build_catch_all_router() -> APIRouter:  # noqa: C901 - one branch per route registered, not per decision; see docs/complexity.md
    """The gateway proxy itself.

    Registered last on purpose: it matches every path, so anything included
    after it is unreachable. tests/test_app_composition.py asserts the order.
    """
    router = APIRouter()

    @router.api_route(CATCH_ALL_PATH, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def gateway_proxy(full_path: str, request: Request) -> Response:
        return await _serve_api_call(request)

    return router


def _first_segments(routes: list[BaseRoute]) -> frozenset[str] | None:
    """The first path segment of every route below `routes`, or None if any is not a literal."""
    segments: set[str] = set()
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            nested = _first_segments(included.routes)
            if nested is None:
                return None
            segments |= nested
            continue
        path = getattr(route, "path", None)
        if not isinstance(path, str) or not path.startswith("/"):
            return None
        segment = path.split("/", 2)[1]
        if "{" in segment:
            return None
        segments.add(segment)
    return frozenset(segments)


def _guarded_matches(
    matches: Callable[[Scope], tuple[Match, Scope]], segments: frozenset[str]
) -> Callable[[Scope], tuple[Match, Scope]]:
    def guarded(scope: Scope) -> tuple[Match, Scope]:
        path = get_route_path(scope)
        if path.startswith("/") and path.split("/", 2)[1] not in segments:
            return Match.NONE, {}
        return matches(scope)

    return guarded


def _skip_routers_that_cannot_match(app: FastAPI) -> None:
    """Answer "no match" for an included router from the request's first path segment.

    A gateway request otherwise tries every management route before it reaches
    the catch-all. A router whose routes all start with a literal segment
    (`/apim/...`) cannot match a path that starts with a different one, so it
    reports `Match.NONE` without scanning. Routers with a parameter in first
    position, the catch-all among them, are left alone. Call this after the
    last route is registered: the segments are read once.
    tests/test_app_composition.py compares the result with the unguarded scan.
    """
    for route in app.router.routes:
        included = getattr(route, "original_router", None)
        segments = _first_segments(included.routes) if included is not None else None
        if segments is not None:
            setattr(route, "matches", _guarded_matches(route.matches, segments))  # noqa: B010 - shadows a method on one instance


class _ObservabilityMiddleware:
    """Record a metric and one access log line for every request, success or not.

    Plain ASGI rather than `@app.middleware("http")`: that wrapper runs the rest
    of the app in a second task behind a memory stream on every request. The
    observation is taken when the response starts, as it was there: the
    duration covers the handler, not the time to stream the body.
    """

    def __init__(self, app: ASGIApp, *, telemetry: ObservabilityRuntime) -> None:
        self.app = app
        self.telemetry = telemetry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        correlation_id = request.headers.get("x-correlation-id") or f"corr-{uuid.uuid4()}"
        _install_request_state(request, correlation_id)
        token = set_correlation_id(correlation_id)
        start = time.perf_counter()
        started = False

        async def observed_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start" and not started:
                started = True
                self._observe_response(request, message, correlation_id, start)
            await send(message)

        try:
            await self.app(scope, receive, observed_send)
            if not started:
                raise RuntimeError("No response returned.")
        except Exception:
            if not started:
                duration_seconds = time.perf_counter() - start
                _record_request_observation(request, status_code=500, duration_seconds=duration_seconds)
                request.app.state.monitoring_store.record(request, status_code=500, duration_seconds=duration_seconds)
                self.telemetry.logger.exception(
                    "request failed",
                    extra=_access_log_fields(request, status_code=500, duration_seconds=duration_seconds),
                )
            raise
        finally:
            reset_correlation_id(token)

    def _observe_response(self, request: Request, message: Message, correlation_id: str, start: float) -> None:
        headers = MutableHeaders(scope=message)
        status_code: int = message["status"]
        debug_header = getattr(request.state, "debug_response_header", None)
        if debug_header is not None:
            headers[debug_header[0]] = debug_header[1]
        if getattr(request.state, "debug_authorized", False) and "x-apim-trace-id" in headers:
            headers["Apim-Trace-Id"] = headers["x-apim-trace-id"]
        if request.app.state.gateway_config.emit_simulator_response_headers:
            headers.setdefault("x-correlation-id", correlation_id)
        duration_seconds = time.perf_counter() - start
        _record_request_observation(request, status_code=status_code, duration_seconds=duration_seconds)
        request.app.state.monitoring_store.record(
            request,
            status_code=status_code,
            duration_seconds=duration_seconds,
            response_headers=headers,
        )
        self.telemetry.logger.info(
            "request completed",
            extra=_access_log_fields(request, status_code=status_code, duration_seconds=duration_seconds),
        )


class _CookiesReadOnlyWhenSet(httpx.Cookies):
    """The gateway client's cookies, read from a reply only when the reply sets one.

    httpx hands every reply to the jar, building a urllib request and an email
    message of all its headers first. The gateway's jar keeps nothing (see
    without_cookie_jar), and with no Set-Cookie or Set-Cookie2 header the jar
    has nothing to look at, so that work is skipped for such a reply.
    tests/test_gateway_client_cookies.py compares the two.
    """

    def extract_cookies(self, response: httpx.Response) -> None:
        headers = response.headers
        if "set-cookie" in headers or "set-cookie2" in headers:
            super().extract_cookies(response)


def _skip_cookie_reading(client: httpx.AsyncClient) -> httpx.AsyncClient:
    """Keep the client's jar, and its policy, behind `_CookiesReadOnlyWhenSet`."""
    client._cookies = _CookiesReadOnlyWhenSet(client.cookies.jar)  # noqa: SLF001 - httpx's cookies setter copies into a plain Cookies
    return client


def _initialize_http_clients(app, http_client):
    from app.certificate_security import TLSClientPool
    from app.egress_security import EgressTransport, without_cookie_jar

    def provider():
        return app.state.gateway_config

    owns_client = http_client is None
    app.state.tls_client_pool = TLSClientPool(config_provider=provider)
    transport = httpx.AsyncHTTPTransport() if owns_client else http_client._transport
    guarded_transport = EgressTransport(transport, provider)
    if owns_client:
        app.state.http_client = _skip_cookie_reading(
            without_cookie_jar(
                httpx.AsyncClient(timeout=httpx.Timeout(30.0), transport=guarded_transport, trust_env=False)
            )
        )
    else:
        app.state.original_http_transport = http_client._transport
        app.state.original_http_mounts = dict(http_client._mounts)
        http_client._transport = guarded_transport
        _skip_cookie_reading(without_cookie_jar(http_client))
        http_client._mounts = {
            pattern: EgressTransport(mounted, provider) if mounted else None
            for pattern, mounted in http_client._mounts.items()
        }
        app.state.http_client = http_client
    return owns_client


async def _start_self_hosted_sync(app: FastAPI, settings: Any, manager: ManagementService) -> asyncio.Task:
    from app.self_hosted_gateway import SelfHostedSyncState, poll_config, sync_once

    app.state.self_hosted_sync = SelfHostedSyncState()
    await sync_once(app=app, settings=settings, manager=manager)
    return asyncio.create_task(poll_config(app=app, settings=settings, manager=manager))


async def _cancel_task(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _build_lifespan(
    *,
    gateway_config: GatewayConfig,
    telemetry: ObservabilityRuntime,
    http_client: httpx.AsyncClient | None,
    require_management_plane: Callable[[], ManagementService],
    resolve_manager: Callable[[], ManagementService | None],
    self_hosted_settings: Any = None,
):
    """Startup and shutdown: the HTTP client, the runtime stores, the watcher."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_client = _initialize_http_clients(app, http_client)
        instrument_httpx_client(app.state.http_client, telemetry)

        manager = require_management_plane()
        manager.apply_runtime_config(gateway_config)
        _reset_runtime_stores(app)
        self_hosted_task = (
            await _start_self_hosted_sync(app, self_hosted_settings, manager)
            if self_hosted_settings is not None
            else None
        )
        from app.security_monitoring import SecurityAuditSink

        app.state.security_audit_sink = SecurityAuditSink(gateway_config.security_observability)
        app.state.config_reload_fn = manager.reload_config
        app.state.startup_complete = True

        watch = _WatchSettings.from_env()
        watcher_task: asyncio.Task | None = None
        if watch.active:
            watcher_task = asyncio.create_task(
                _watch_config(watch.path, resolve_manager=resolve_manager, interval=watch.interval)
            )

        logger.info(
            "apim-sim ready | routes=%d | origins=%s | anonymous=%s | watch=%s",
            len(gateway_config.routes),
            gateway_config.allowed_origins,
            gateway_config.allow_anonymous,
            watch.enabled,
        )
        yield

        await _cancel_task(watcher_task)
        await _cancel_task(self_hosted_task)
        tasks = list(app.state.policy_background_tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if owns_client:
            await app.state.http_client.aclose()
        else:
            app.state.http_client._transport = app.state.original_http_transport
            app.state.http_client._mounts = app.state.original_http_mounts
        await app.state.tls_client_pool.aclose()

    return lifespan


class _SimulatorCORSMiddleware(CORSMiddleware):
    """CORS for the simulator's own /apim/* endpoints only.

    Gateway API responses get CORS headers solely from a `cors` policy, as in
    APIM: https://learn.microsoft.com/en-us/azure/api-management/cors-policy
    """

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and path != "/apim" and not path.startswith("/apim/"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class _SelfHostedReadOnlyMiddleware:
    """Refuse configuration writes on a self-hosted gateway, which takes its config from upstream.

    Plain ASGI rather than `@app.middleware("http")`: that wrapper runs the rest
    of the app in a second task behind a memory stream on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            path = Request(scope).url.path
            if path.startswith("/apim/management/") or path in {"/apim/reload", "/apim/admin/subscriptions"}:
                response = Response(
                    content='{"statusCode":405,"message":"Self-hosted gateway configuration is read-only"}',
                    status_code=405,
                    media_type="application/json",
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _add_cors_middleware(app: FastAPI, gateway_config: GatewayConfig) -> None:
    from app.named_values import NamedValueResolutionMiddleware

    app.add_middleware(NamedValueResolutionMiddleware)
    app.add_middleware(
        _SimulatorCORSMiddleware,
        allow_origins=gateway_config.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "x-apim-simulator",
            "x-apim-trace-id",
            "x-correlation-id",
            "x-todo-demo-policy",
            "Apim-Trace-Id",
            "Apim-Debug-Authorization-Expired",
            "Apim-Debug-Authorization-WrongAPI",
            "Apim-Debug-Authorization-Invalid",
        ],
    )


def _require_manager(manager: ManagementService | None) -> ManagementService:
    """The management plane, or a 500 saying it never came up.

    create_app builds the FastAPI app before the ManagementService, because the
    service needs the app. Every route that reaches for the service therefore
    goes through here rather than assuming it exists.
    """
    if manager is None:
        raise HTTPException(status_code=500, detail="Management service not initialized")
    return manager


CONSOLE_DIR = Path(__file__).resolve().parent / "console"


class _ConsoleFiles(StaticFiles):
    """The console's files, rechecked on every load so an upgraded simulator is not shown with an old page.

    Without Cache-Control a browser guesses how long to keep them; the ETag makes the recheck a 304.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    *,
    config: GatewayConfig | None = None,
    http_client: httpx.AsyncClient | None = None,
    gateway_id: str | None = None,
    self_hosted_settings: Any = None,
) -> FastAPI:
    """Compose the gateway: config, telemetry, middleware, then routers in order.

    Router order is load-bearing. The catch-all proxy matches every path, so it
    is included last and everything else has to be included before it.
    """
    telemetry = configure_observability(service_name=APIM_SERVICE_NAME, service_version=APIM_SERVICE_VERSION)
    gateway_config = validate_policy_config(config or load_config())
    gateway_config.routes = gateway_config.materialize_routes()

    management_plane: ManagementService | None = None

    def _resolve_manager() -> ManagementService | None:
        return management_plane

    def _require_management_plane() -> ManagementService:
        return _require_manager(management_plane)

    app = FastAPI(
        title="Local APIM Simulator",
        version=APIM_SERVICE_VERSION,
        # FastAPI puts these at /docs, /redoc and /openapi.json, where they would hide an API
        # published at that path. Everything the simulator adds of its own is under /apim/.
        docs_url="/apim/docs",
        redoc_url="/apim/redoc",
        openapi_url="/apim/openapi.json",
        swagger_ui_oauth2_redirect_url="/apim/docs/oauth2-redirect",
        lifespan=_build_lifespan(
            gateway_config=gateway_config,
            telemetry=telemetry,
            http_client=http_client,
            require_management_plane=_require_management_plane,
            resolve_manager=_resolve_manager,
            self_hosted_settings=self_hosted_settings,
        ),
    )
    app.state.gateway_id = gateway_id
    app.state.self_hosted_gateway = self_hosted_settings
    app.state.gateway_heartbeats = {}
    app.add_exception_handler(GatewayError, gateway_error_handler)
    management_plane = ManagementService(
        app=app,
        serialize_gateway_config=_serialize_gateway_config,
        build_oidc_verifiers=_build_oidc_verifiers,
    )
    app.state.management_plane = management_plane
    management_plane.remember_baseline(gateway_config)
    app.state.telemetry = telemetry
    app.state.gateway_metrics = _get_gateway_metrics(telemetry)

    _add_cors_middleware(app, gateway_config)
    app.add_middleware(_ObservabilityMiddleware, telemetry=telemetry)
    from app.network_security import NetworkSecurityMiddleware
    from app.security_ingress import SecurityIngressMiddleware
    from app.security_monitoring import SecurityMonitoringMiddleware

    app.add_middleware(SecurityIngressMiddleware)
    app.add_middleware(SecurityMonitoringMiddleware)
    app.add_middleware(NetworkSecurityMiddleware, config_provider=lambda: app.state.gateway_config)

    if self_hosted_settings is not None:
        app.add_middleware(_SelfHostedReadOnlyMiddleware)

    app.include_router(_build_gateway_router(require_management_plane=_require_management_plane))
    app.include_router(shared_management_router())
    app.include_router(build_debug_router(require_management_plane=_require_management_plane))
    app.include_router(build_fault_router(require_management_plane=_require_management_plane))
    app.include_router(build_reset_router(require_management_plane=_require_management_plane))
    app.include_router(build_api_center_router(require_management_plane=_require_management_plane))
    app.include_router(build_monitoring_router(require_management_plane=_require_management_plane))
    app.include_router(build_openapi_export_router())
    app.include_router(build_version_workflow_router(require_management_plane=_require_management_plane))
    app.include_router(build_portal_customization_router(require_management_plane=_require_management_plane))
    app.include_router(build_graphql_management_router(require_management_plane=_require_management_plane))
    app.include_router(build_cross_domain_router())
    app.include_router(build_workload_identity_router())
    app.include_router(build_logger_authoring_router(require_management_plane=_require_management_plane))
    from app.security_governance import build_security_governance_router
    from app.security_monitoring import build_security_monitoring_router
    from app.security_recovery import build_security_recovery_router

    app.include_router(build_token_router())
    app.include_router(build_security_recovery_router(require_management_plane=_require_management_plane))
    app.include_router(build_security_governance_router(require_management_plane=_require_management_plane))
    app.include_router(build_security_monitoring_router())
    from app.self_hosted_gateway import build_self_hosted_router

    app.include_router(build_self_hosted_router())
    # The operator console: static files, no build step, same origin as the management API it
    # calls. It is mounted before the catch-all so the gateway does not take its paths for routes.
    app.mount("/apim/console", _ConsoleFiles(directory=CONSOLE_DIR, html=True), name="console")
    app.include_router(_build_catch_all_router())
    _skip_routers_that_cannot_match(app)

    instrument_fastapi_app(app, telemetry)
    return app


def _create_process_app() -> FastAPI:
    """The app uvicorn serves: a management-gateway router when the flag is on, else the gateway."""
    from app.management_gateway import ManagementGatewaySettings, create_management_gateway_app
    from app.self_hosted_gateway import SelfHostedGatewaySettings

    settings = ManagementGatewaySettings.from_env()
    if settings is not None:
        return create_management_gateway_app(settings)
    self_hosted_settings = SelfHostedGatewaySettings.from_env()
    if self_hosted_settings is not None:
        return create_app(
            gateway_id=self_hosted_settings.gateway_id,
            self_hosted_settings=self_hosted_settings,
        )
    return create_app()


_PROCESS_APP_LOCK = threading.Lock()


def __getattr__(name: str) -> Any:
    """`app.main:app`, the app uvicorn serves, is built when it is first read.

    Importing this module for `create_app` (every test, every embedder) used to
    build a whole gateway from the environment as a side effect. A bad
    configuration still stops `uvicorn app.main:app` before it listens, because
    uvicorn reads the attribute while loading.
    """
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _PROCESS_APP_LOCK:
        if "app" not in globals():
            try:
                globals()["app"] = _create_process_app()
            except AttributeError as exc:
                # An AttributeError leaving a module __getattr__ reads as "no such attribute": uvicorn
                # would report that app.main has no app and hide what went wrong in the configuration.
                raise RuntimeError(f"Building app.main:app failed: {exc}") from exc
    return globals()["app"]
