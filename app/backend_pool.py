"""Backend pool selection, health, and failover.

Houses ADR 0003 D2: deterministic weighted round-robin, priority groups,
and in-memory circuit breakers.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
from fastapi import HTTPException

from app.config import BackendCircuitBreakerConfig, BackendConfig, BackendPoolMemberConfig, GatewayConfig
from app.policy import PolicyRequest, PolicyRuntime, issue_local_managed_identity_token, render_policy_value


def pool_member_breaker(
    pool_backend: BackendConfig, member_backend: BackendConfig
) -> BackendCircuitBreakerConfig | None:
    """The breaker on a pool member: its own, else the pool's (a simulator extension Azure refuses).

    A member without one never trips: a live gateway kept sending a pool's
    breakerless members every 503 (2026-12-11).
    """
    return member_backend.circuit_breaker or pool_backend.circuit_breaker


def backend_failure_condition_matches(breaker: BackendCircuitBreakerConfig, status_code: int) -> bool:
    """Whether a response counts as a failure: its status is in one of the rule's ranges.

    A rule with error reasons and no ranges counts no status at all, and a reason
    is not needed alongside a range (2026-12-11). A simulator-native rule with
    neither keeps its legacy status list.
    """
    if breaker.status_code_ranges:
        return any(item.min <= status_code <= item.max for item in breaker.status_code_ranges)
    if breaker.error_reasons:
        return False
    return status_code in breaker.error_statuses


_CONNECTION_REASONS = {"backendconnectionfailure", "backendconnectionfailures", "connectionfailure"}
_TIMEOUT_REASONS = {"timeout", "timeouts"}


def backend_connection_failure_matches(breaker: BackendCircuitBreakerConfig, exc: BaseException | None = None) -> bool:
    """Whether a request the gateway could not send counts as a failure.

    As a live gateway counted them (2026-12-11): `BackendConnectionFailure` for a
    refused or dropped connection, `Timeout` for a forward-request timeout. Other
    names (Azure accepts any string) count nothing.
    """
    names = {reason.replace(" ", "").casefold() for reason in breaker.error_reasons}
    if isinstance(exc, httpx.TimeoutException):
        return bool(names & _TIMEOUT_REASONS)
    return bool(names & _CONNECTION_REASONS)


def backend_health_entry(health: dict[str, Any], backend_id: str) -> dict[str, Any]:
    entry = health.get(backend_id)
    if not isinstance(entry, dict):
        entry = {"failures": [], "open_until": 0.0}
        health[backend_id] = entry
    return entry


def _rule_trips(breaker: BackendCircuitBreakerConfig, failures: int, successes: int) -> bool:
    """A count rule trips on its count; a percentage rule on its share, with no minimum sample."""
    if breaker.failure_percentage is not None:
        return breaker.failure_percentage > 0 and failures * 100 >= breaker.failure_percentage * (failures + successes)
    return failures >= max(1, breaker.failure_count)


def record_backend_result(
    health: dict[str, Any],
    breaker: BackendCircuitBreakerConfig,
    backend_id: str,
    *,
    now: float,
    failed: bool,
    trip_duration_seconds: float | None = None,
) -> None:
    """Count one call against the backend's breaker, opening it when its rule says so.

    The state belongs to the backend entity, whichever pool or operation called
    it. A success does not reset a count rule; it does count towards a
    percentage rule's total (2026-12-11).
    """
    entry = backend_health_entry(health, backend_id)
    window = now - breaker.interval_seconds
    failures = [t for t in entry.get("failures", []) if t > window]
    successes = [t for t in entry.get("successes", []) if t > window]
    if failed:
        failures.append(now)
    elif breaker.failure_percentage is not None:
        successes.append(now)
    entry["failures"] = failures
    if successes:
        entry["successes"] = successes
    else:
        entry.pop("successes", None)
    if failed and _rule_trips(breaker, len(failures), len(successes)):
        duration = breaker.trip_duration_seconds if trip_duration_seconds is None else trip_duration_seconds
        entry["open_until"] = now + duration
        entry["failures"] = []
        entry.pop("successes", None)


def _weighted_schedule(group: list[BackendPoolMemberConfig]) -> list[BackendPoolMemberConfig]:
    """Each member as many times in a row as its weight, the heaviest first.

    A live gateway served weights 1 and 3 as `3331` repeated and equal weights
    in member order (2026-12-11).
    """
    ordered = sorted(group, key=lambda member: -member.weight)
    return [member for member in ordered for _ in range(max(1, member.weight))]


def _circuit_closed(health: dict[str, Any], backend_id: str, now: float) -> bool:
    return float(backend_health_entry(health, backend_id).get("open_until", 0.0)) <= now


def _affinity_member(
    members: list[BackendPoolMemberConfig],
    health: dict[str, Any],
    pool_backend: BackendConfig,
    session_id: str | None,
    now: float,
) -> BackendPoolMemberConfig | None:
    """The member the session is pinned to, when affinity is on and its circuit is closed."""
    if not session_id or pool_backend.session_affinity is None:
        return None
    pinned = next((member for member in members if member.backend_id == session_id), None)
    if pinned is not None and _circuit_closed(health, pinned.backend_id, now):
        return pinned
    return None


def select_pool_member(
    cfg: GatewayConfig,
    health: dict[str, Any],
    pool_id: str,
    pool_backend: BackendConfig,
    *,
    now: float,
    session_id: str | None = None,
) -> tuple[str, BackendConfig] | None:
    members = [m for m in pool_backend.pool if cfg.backends.get(m.backend_id) is not None]
    if not members:
        return None
    affinity_member = _affinity_member(members, health, pool_backend, session_id, now)
    if affinity_member is not None:
        return affinity_member.backend_id, cfg.backends[affinity_member.backend_id]
    rotation = backend_health_entry(health, f"pool:{pool_id}")
    for priority in sorted({m.priority for m in members}):
        group = [m for m in members if m.priority == priority]
        # Deterministic weighted round-robin: expand by weight, then walk the
        # schedule from the pool's rotation cursor skipping open circuits.
        schedule = _weighted_schedule(group)
        start = int(rotation.get(f"rr:{priority}", 0))
        for offset in range(len(schedule)):
            member = schedule[(start + offset) % len(schedule)]
            if _circuit_closed(health, member.backend_id, now):
                rotation[f"rr:{priority}"] = (start + offset + 1) % len(schedule)
                return member.backend_id, cfg.backends[member.backend_id]
    return None


def render_backend_value(value: str | None, policy_req: PolicyRequest, cfg: GatewayConfig) -> str | None:
    if value is None:
        return None
    runtime = PolicyRuntime(gateway_config=cfg)
    return render_policy_value(value, policy_req, runtime)


def _apply_auth_type(backend: BackendConfig, policy_req: PolicyRequest, cfg: GatewayConfig) -> tuple[str, str] | None:
    """Apply the backend's declared auth scheme.

    Basic auth and managed identity replace any caller Authorization header, as
    APIM authentication policies do. Signed local issuer tokens are the default;
    opaque tokens require the explicit workload-identity demo mode.
    """
    auth_type = backend.auth_type.lower()

    if auth_type == "basic":
        username = render_backend_value(backend.basic_username, policy_req, cfg)
        password = render_backend_value(backend.basic_password, policy_req, cfg)
        if username and password:
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
            policy_req.headers["authorization"] = f"Basic {encoded}"
            return (username, password)
        return None

    if auth_type == "managed_identity":
        resource = render_backend_value(backend.managed_identity_resource, policy_req, cfg) or ""
        token = issue_local_managed_identity_token(resource, config=cfg)
        policy_req.headers["authorization"] = f"Bearer {token}"
    elif auth_type == "client_certificate":
        if backend.allow_simulated_certificate:
            policy_req.headers.setdefault("x-apim-client-certificate", "present")
        elif not backend.client_certificate_file and not backend.client_certificate_thumbprints:
            raise HTTPException(500, "Backend client certificate is not configured")
    return None


def _apply_authorization_header(backend: BackendConfig, policy_req: PolicyRequest, cfg: GatewayConfig) -> None:
    """Set the `scheme parameter` Authorization credential.

    It replaces the caller's Authorization and a header credential of that name,
    as on a live gateway (2026-12-11).
    """
    if not (backend.authorization_scheme and backend.authorization_parameter):
        return
    scheme = render_backend_value(backend.authorization_scheme, policy_req, cfg) or ""
    parameter = render_backend_value(backend.authorization_parameter, policy_req, cfg) or ""
    policy_req.headers["authorization"] = f"{scheme} {parameter}".strip()


def _apply_credential_pairs(backend: BackendConfig, policy_req: PolicyRequest, cfg: GatewayConfig) -> None:
    """Add the backend's header and query credentials to the upstream call."""
    for header_name, header_value in backend.header_credentials.items():
        rendered = render_backend_value(header_value, policy_req, cfg)
        if rendered is not None:
            policy_req.headers[header_name.lower()] = rendered

    # A credential replaces a caller's parameter of the same name where it stood (a live gateway, 2026-12-11).
    for query_name, query_value in backend.query_credentials.items():
        values = query_value if isinstance(query_value, list) else [query_value]
        rendered_values = [
            rendered for value in values if (rendered := render_backend_value(value, policy_req, cfg)) is not None
        ]
        if rendered_values:
            policy_req.query.set_list(query_name, rendered_values)


def apply_backend_credentials(
    backend: BackendConfig,
    policy_req: PolicyRequest,
    cfg: GatewayConfig,
) -> tuple[str, str] | None:
    """Apply the backend's credentials: header and query pairs, then the Authorization credential.

    The declared auth scheme (a simulator extension) goes last, so it still wins.
    """
    _apply_credential_pairs(backend, policy_req, cfg)
    _apply_authorization_header(backend, policy_req, cfg)
    upstream_auth = _apply_auth_type(backend, policy_req, cfg)

    if backend.client_certificate_thumbprints and backend.allow_simulated_certificate:
        policy_req.headers.setdefault(
            "x-apim-client-certificate-thumbprints",
            ",".join(backend.client_certificate_thumbprints),
        )
    return upstream_auth
