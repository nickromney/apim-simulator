"""The process-local runtime stores, and the one call that returns a gateway to its baseline.

``POST /apim/management/reset`` puts back the tenant document the process
started with and empties everything the gateway accumulated since: traces,
request and activity logs, caches, rate-limit and quota counters, backend
circuit-breaker state, the notification outbox and fault rules.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, Request

from app.email_notifications import NotificationRuntime
from app.fault_injection import FaultStore
from app.local_monitoring import MonitoringStore

if TYPE_CHECKING:
    from app.management_service import ManagementService

# What a reset leaves alone, reported in the response so a caller need not guess.
KEPT = ("signing_keys", "debug_credentials", "security_audit_events", "otel_metrics")

_CACHES = ("cache", "policy_cache", "policy_openid_cache", "policy_response_cache", "policy_value_cache")


def install_observation_stores(app: FastAPI) -> None:
    """Empty every store that only records what the gateway has seen or counted."""
    for name in _CACHES:
        setattr(app.state, name, {})
    app.state.rate_limit_store = {}
    app.state.quota_store = {}
    app.state.trace_store = {}
    app.state.monitoring_store = MonitoringStore()
    app.state.backend_health = {}
    app.state.notification_runtime = NotificationRuntime()
    app.state.fault_store = FaultStore()


def install_runtime_stores(app: FastAPI) -> None:
    """Give the app the empty per-process stores the pipeline expects."""
    install_observation_stores(app)
    # Slots held by requests in flight; a reset must not free them under those requests.
    app.state.concurrency_slots = {}
    app.state.debug_credentials = {}
    app.state.policy_background_tasks = set()


def _monitoring_records(store: MonitoringStore) -> int:
    return sum(
        len(records)
        for records in (store.requests, store.activity_logs, store.resource_logs, store.alerts, store.telemetry)
    )


def runtime_state_counts(app: FastAPI) -> dict[str, int]:
    """How much each observation store holds, as a reset reports it."""
    state = app.state
    return {
        "traces": len(state.trace_store),
        "monitoring_records": _monitoring_records(state.monitoring_store),
        "cache_entries": sum(len(getattr(state, name)) for name in _CACHES),
        "rate_limit_counters": len(state.rate_limit_store),
        "quota_counters": len(state.quota_store),
        "backend_health_entries": len(state.backend_health),
        "notifications": len(state.notification_runtime.list_messages()),
        "fault_rules": len(state.fault_store.rules),
    }


def build_reset_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:
    from app.security import require_management_access

    router = APIRouter()

    @router.post("/apim/management/reset")
    async def reset(request: Request) -> dict[str, Any]:
        """Back to the configuration this process started with, with empty runtime state."""
        require_management_access(request, permission="write", global_only=True)
        # Counted first: publishing a config already empties the policy caches.
        cleared = runtime_state_counts(request.app)
        # A refused config (a delete lock, say) raises here and leaves every store as it was.
        cfg = require_management_plane().reset_to_baseline()
        # Debug credentials stay valid until they expire; policy tasks in flight are left to finish.
        install_observation_stores(request.app)
        return {
            "status": "reset",
            "config": {
                "baseline": "process_start",
                "persisted": bool(os.getenv("APIM_CONFIG_PATH", "").strip()),
                "apis": len(cfg.apis),
                "routes": len(cfg.routes),
                "products": len(cfg.products),
                "subscriptions": len(cfg.subscription.subscriptions),
                "backends": len(cfg.backends),
            },
            "cleared": cleared,
            "kept": list(KEPT),
        }

    return router
