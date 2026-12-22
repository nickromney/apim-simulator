"""Local metrics, activity/resource logs and alert-rule evaluation."""

from __future__ import annotations

import time
from bisect import bisect_left
from collections import Counter, deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app import gateway_logs
from app.urls import AZURE_HEALTH_PATH

if TYPE_CHECKING:
    from app.management_service import ManagementService


class AlertRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    metric: Literal["requests", "failed_requests"] = "failed_requests"
    threshold: int = Field(default=0, ge=0)
    window_seconds: int = Field(default=300, ge=1, le=86400)
    enabled: bool = True
    action_group: str = Field(default="local-operators", min_length=1, max_length=200)


class DiagnosticSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gateway_logs: bool = False
    sampling_percentage: float = Field(default=100, ge=0, le=100)


# How far back a page looks, in seconds: from a minute to a day.
Timespan = Annotated[int, Query(ge=60, le=86400)]


class MonitoringConfig(BaseModel):
    diagnostics: DiagnosticSettings = Field(default_factory=DiagnosticSettings)
    alert_rules: dict[str, AlertRule] = Field(default_factory=dict)


# The metrics alert rules count, by their place in MonitoringStore's running totals.
_TOTALLED = {"requests": 0, "failed_requests": 1}
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class MonitoringStore:
    """Bounded per-process observations, retained across configuration edits."""

    def __init__(self) -> None:
        self.requests: deque[dict[str, Any]] = deque(maxlen=5000)
        # The same calls as Azure's ApiManagementGatewayLogs rows, for the Analytics, Metrics and Logs pages.
        self.gateway_logs: deque[tuple[float, gateway_logs.Row]] = deque(maxlen=5000)
        self.activity_logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self.resource_logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self.alerts: deque[dict[str, Any]] = deque(maxlen=1000)
        # Application Insights / Azure Monitor records shaped by APIM diagnostics.
        self.telemetry: deque[dict[str, Any]] = deque(maxlen=2000)
        self.fired_rules: set[str] = set()
        self.total_requests = 0
        self.status_counts: Counter[str] = Counter()
        self.total_duration_ms = 0.0
        # Detailed requests are capped separately from the alert window counts.
        # One-second buckets retain the longest supported rule window.
        self.request_buckets: dict[int, Counter[str]] = {}
        self.bucket_seconds: deque[int] = deque()
        # Running totals of the counted metrics, one per bucket in bucket_seconds order: everything
        # counted up to and including that bucket since _totals_base, the totals before the first
        # kept bucket. A window's count is then two lookups, not a walk over its buckets.
        self._totals: deque[tuple[int, int]] = deque()
        self._totals_base: tuple[int, int] = (0, 0)
        self._totals_current = True

    def _prune_buckets(self, now: float) -> None:
        cutoff = int(now) - 86400
        while self.bucket_seconds and self.bucket_seconds[0] < cutoff:
            del self.request_buckets[self.bucket_seconds.popleft()]
            if self._totals_current and self._totals:
                self._totals_base = self._totals.popleft()

    def _rebuild_totals(self) -> None:
        """Recount from the buckets: after a bucket other than the newest changed, or the buckets were set directly."""
        requests = failed = 0
        self._totals = deque()
        for second in self.bucket_seconds:
            counts = self.request_buckets[second]
            requests += counts["requests"]
            failed += counts["failed_requests"]
            self._totals.append((requests, failed))
        self._totals_base = (0, 0)
        self._totals_current = True

    def _count_into_totals(self, second: int, *, created: bool, failed: bool) -> None:
        """Keep the running totals in step with one request counted in `second`'s bucket.

        Usually that is the newest bucket, and only its total changes. After the
        clock steps back it can be an older one: its total and every later one
        go up, as many as the buckets newer than it, no more than the walk over
        those buckets cost. Totals that no longer line up with the buckets (set
        directly, as tests do) are recounted when a window is next asked for.
        """
        if not self._totals_current:
            return
        seconds = self.bucket_seconds
        if len(self._totals) != len(seconds) - (1 if created else 0):
            self._totals_current = False
            return
        index = len(seconds) - 1 if second == seconds[-1] else bisect_left(seconds, second)
        if created:
            self._totals.insert(index, self._totals[index - 1] if index else self._totals_base)
        add_failed = 1 if failed else 0
        for position in range(index, len(self._totals)):
            requests, failures = self._totals[position]
            self._totals[position] = (requests + 1, failures + add_failed)

    def _count_window(self, metric: str, *, now: float, window_seconds: int) -> int:
        """Requests (or failed requests) counted in buckets from `int(now) - window_seconds` on, later ones included."""
        cutoff = int(now) - window_seconds
        if metric not in _TOTALLED:
            return sum(self.request_buckets[second][metric] for second in self.bucket_seconds if second >= cutoff)
        if not self._totals_current or len(self._totals) != len(self.bucket_seconds):
            self._rebuild_totals()
        if not self.bucket_seconds:
            return 0
        position = _TOTALLED[metric]
        first = bisect_left(self.bucket_seconds, cutoff)
        before = self._totals[first - 1] if first else self._totals_base
        return self._totals[-1][position] - before[position]

    def evaluate(self, rules: dict[str, AlertRule]) -> None:
        now = time.time()
        self._prune_buckets(now)
        self.fired_rules.intersection_update(rules)
        for rule_id, rule in rules.items():
            value = self._count_window(rule.metric, now=now, window_seconds=rule.window_seconds)
            firing = rule.enabled and value > rule.threshold
            was_firing = rule_id in self.fired_rules
            if firing != was_firing:
                self.alerts.append(
                    {
                        "rule_id": rule_id,
                        "name": rule.name,
                        "state": "Fired" if firing else "Resolved",
                        "value": value,
                        "action_group": rule.action_group,
                        "time": datetime.now(UTC).isoformat(),
                    }
                )
            if firing:
                self.fired_rules.add(rule_id)
            else:
                self.fired_rules.discard(rule_id)

    def record(
        self,
        request: Request,
        *,
        status_code: int,
        duration_seconds: float,
        response_headers: Any = None,
    ) -> None:
        path = request.url.path
        event = {
            "timestamp": time.time(),
            "time": datetime.now(UTC).isoformat(),
            "method": request.method,
            "path": path,
            "status_code": status_code,
            "duration_ms": round(duration_seconds * 1000, 3),
            "api_id": getattr(request.state, "apim_api_id", None),
            "correlation_id": getattr(request.state, "correlation_id", None),
        }
        if path.startswith("/apim/"):
            if path.startswith("/apim/management/") and request.method in _MUTATING_METHODS:
                self.activity_logs.append(event)
            return
        # The start page and the health address are the simulator's; an API published at / is not.
        if path == AZURE_HEALTH_PATH or (path == "/" and event["api_id"] is None):
            return
        # What the console's request list shows beside the event: why the gateway answered as
        # it did, and the trace to open when the caller asked for one.
        self.requests.append(
            {
                **event,
                "route": getattr(request.state, "apim_route_name", None),
                "reason": getattr(request.state, "apim_result_reason", None),
                "trace_id": response_headers.get("x-apim-trace-id") if response_headers is not None else None,
            }
        )
        self.gateway_logs.append((event["timestamp"], gateway_logs.build_row(request, event, response_headers)))
        self.total_requests += 1
        self.status_counts[str(status_code)] += 1
        self.total_duration_ms += event["duration_ms"]
        second = int(event["timestamp"])
        created = self._open_bucket(second)
        self.request_buckets[second]["requests"] += 1
        if status_code >= 400:
            self.request_buckets[second]["failed_requests"] += 1
        self._count_into_totals(second, created=created, failed=status_code >= 400)
        settings = request.app.state.gateway_config.monitoring
        diagnostic = settings.diagnostics
        # Stable local sampling; logging never reads or consumes request bodies.
        if diagnostic.gateway_logs and (self.total_requests * 37) % 100 < diagnostic.sampling_percentage:
            self.resource_logs.append(event)
        self._record_diagnostic_telemetry(request, event, response_headers)
        self.evaluate(settings.alert_rules)

    def _open_bucket(self, second: int) -> bool:
        """Start the counter for a second not seen yet; true when it was new."""
        if second in self.request_buckets:
            return False
        self.request_buckets[second] = Counter()
        # When the clock stepped back, insert in order to keep the seconds sorted for the window lookups.
        position = len(self.bucket_seconds)
        if self.bucket_seconds and second <= self.bucket_seconds[-1]:
            position = bisect_left(self.bucket_seconds, second)
        self.bucket_seconds.insert(position, second)
        return True

    def _record_diagnostic_telemetry(self, request: Request, event: dict[str, Any], response_headers: Any) -> None:
        from app.diagnostic_logging import RequestOutcome, build_telemetry, capture_stage, diagnostics_active

        cfg = request.app.state.gateway_config
        if not diagnostics_active(cfg):
            return
        variables = getattr(request.state, "apim_policy_variables", None) or {}
        if response_headers is not None:
            capture_stage(
                request.state,
                cfg,
                "frontend_response",
                headers=response_headers,
                body=variables.get("_diagnostic_response_body"),
            )
        outcome = RequestOutcome(
            method=event["method"],
            url=str(request.url),
            status_code=event["status_code"],
            duration_ms=event["duration_ms"],
            api_id=event["api_id"],
            operation_id=getattr(request.state, "apim_operation_id", None),
            client_ip=getattr(request.state, "apim_client_ip", None),
            request_headers={key.lower(): value for key, value in request.headers.items()},
        )
        traces = variables.get("_diagnostic_traces")
        self.telemetry.extend(
            build_telemetry(
                request.state,
                cfg,
                outcome,
                counter=self.total_requests,
                traces=traces if isinstance(traces, list) else [],
            )
        )

    def logs_since(self, start: float) -> tuple[list[tuple[float, gateway_logs.Row]], bool]:
        """The kept rows from a time on, and whether older ones in that range have been dropped."""
        dropped = self.total_requests > len(self.gateway_logs) and self.gateway_logs[0][0] > start
        return [entry for entry in self.gateway_logs if entry[0] >= start], dropped

    def metrics(self) -> dict[str, Any]:
        return {
            "requests": self.total_requests,
            "failed_requests": sum(count for status, count in self.status_counts.items() if int(status) >= 400),
            "status_counts": dict(self.status_counts),
            "average_duration_ms": self.total_duration_ms / self.total_requests if self.total_requests else 0,
        }


def _masked(request: Request, payload: Any, *, keys: bool = True) -> Any:
    """The answer with each secret named value, wherever request data or configuration put it, replaced.

    Monitoring keeps what callers sent (paths, header and query names, error text), and a caller can send
    a secret it learned elsewhere, so every answer is masked as it is read, with the values in force then. Keys are data here (paths, header
    and dimension names), so they are masked too.
    """
    from app.named_values import mask_secret_data

    return mask_secret_data(payload, request.app.state.gateway_config, keys=keys)


def build_monitoring_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:  # noqa: C901 - route registration
    from app.security import require_management_access

    router = APIRouter()

    @router.get("/apim/management/monitoring/metrics")
    async def metrics(request: Request) -> dict[str, Any]:
        require_management_access(request)
        return _masked(request, request.app.state.monitoring_store.metrics())

    @router.get("/apim/management/monitoring/requests")
    async def recent_requests(request: Request, limit: int = 100) -> dict[str, Any]:
        """Every call the gateway answered, newest first, whether or not it was traced."""
        require_management_access(request)
        requests = request.app.state.monitoring_store.requests
        newest_first = [requests[index] for index in range(len(requests) - 1, -1, -1)[: max(1, min(limit, 500))]]
        return _masked(request, {"items": newest_first})

    @router.get("/apim/management/monitoring/gateway-logs")
    async def gateway_log_rows(
        request: Request, timespan: Timespan = 3600, limit: Annotated[int, Query(ge=1, le=5000)] = 500
    ) -> dict[str, Any]:
        """Calls as Azure's ApiManagementGatewayLogs names them, newest first."""
        require_management_access(request)
        rows, truncated = request.app.state.monitoring_store.logs_since(time.time() - timespan)
        return _masked(
            request, {"items": [row for _, row in reversed(rows[-limit:])], "total": len(rows), "truncated": truncated}
        )

    @router.get("/apim/management/monitoring/analytics")
    async def analytics(request: Request, timespan: Timespan = 3600) -> dict[str, Any]:
        require_management_access(request)
        now = time.time()
        start = gateway_logs.bucket_starts(now, timespan)[0]
        rows, truncated = request.app.state.monitoring_store.logs_since(start)
        cfg = request.app.state.gateway_config
        return _masked(
            request, {**gateway_logs.analytics(rows, cfg, now=now, timespan=timespan), "truncated": truncated}
        )

    @router.get("/apim/management/monitoring/metric-series")
    async def metric_series(
        request: Request,
        metric: gateway_logs.Metric = "Requests",
        aggregation: gateway_logs.Aggregation = "Total",
        split_by: gateway_logs.Dimension | None = None,
        timespan: Timespan = 3600,
    ) -> dict[str, Any]:
        require_management_access(request)
        problem = gateway_logs.metric_problem(metric, aggregation, split_by)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        now = time.time()
        start = gateway_logs.bucket_starts(now, timespan)[0]
        rows, truncated = request.app.state.monitoring_store.logs_since(start)
        series = gateway_logs.metric_series(
            rows, metric=metric, aggregation=aggregation, split_by=split_by, now=now, timespan=timespan
        )
        return _masked(request, {**series, "truncated": truncated})

    @router.get("/apim/management/monitoring/activity-logs")
    async def activities(request: Request) -> dict[str, Any]:
        require_management_access(request)
        return _masked(request, {"items": list(request.app.state.monitoring_store.activity_logs)})

    @router.get("/apim/management/monitoring/resource-logs")
    async def resource_logs(request: Request) -> dict[str, Any]:
        require_management_access(request)
        return _masked(request, {"items": list(request.app.state.monitoring_store.resource_logs)})

    @router.get("/apim/management/monitoring/telemetry")
    async def telemetry(request: Request, api_id: str | None = None, destination: str | None = None) -> dict[str, Any]:
        require_management_access(request)
        items = [
            item
            for item in reversed(request.app.state.monitoring_store.telemetry)
            if (api_id is None or item.get("api_id") == api_id)
            and (destination is None or item.get("destination") == destination)
        ]
        return _masked(request, {"items": items})

    @router.delete("/apim/management/monitoring/telemetry")
    async def clear_telemetry(request: Request) -> dict[str, bool]:
        require_management_access(request)
        request.app.state.monitoring_store.telemetry.clear()
        return {"cleared": True}

    @router.put("/apim/management/monitoring/diagnostic-settings")
    async def diagnostics(body: DiagnosticSettings, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = request.app.state.gateway_config.model_copy(deep=True)
        cfg.monitoring.diagnostics = body
        updated = require_management_plane().persist_or_apply_config(cfg)
        return updated.monitoring.diagnostics.model_dump(mode="json")

    @router.get("/apim/management/monitoring/diagnostic-settings")
    async def get_diagnostics(request: Request) -> dict[str, Any]:
        require_management_access(request)
        # Settings, not records: a PUT takes this answer back, so its field names are not masked.
        return _masked(
            request, request.app.state.gateway_config.monitoring.diagnostics.model_dump(mode="json"), keys=False
        )

    @router.put("/apim/management/monitoring/alert-rules/{rule_id}")
    async def alert_rule(rule_id: str, body: AlertRule, request: Request) -> dict[str, Any]:
        require_management_access(request)
        cfg = request.app.state.gateway_config.model_copy(deep=True)
        cfg.monitoring.alert_rules[rule_id] = body
        updated = require_management_plane().persist_or_apply_config(cfg)
        request.app.state.monitoring_store.evaluate(updated.monitoring.alert_rules)
        return {"id": rule_id, **body.model_dump(mode="json")}

    @router.get("/apim/management/monitoring/alerts")
    async def alerts(request: Request) -> dict[str, Any]:
        require_management_access(request)
        store = request.app.state.monitoring_store
        store.evaluate(request.app.state.gateway_config.monitoring.alert_rules)
        return _masked(request, {"items": list(store.alerts), "firing_rules": sorted(store.fired_rules)})

    @router.delete("/apim/management/monitoring/alert-rules/{rule_id}")
    async def delete_rule(rule_id: str, request: Request) -> dict[str, bool]:
        require_management_access(request)
        cfg = request.app.state.gateway_config.model_copy(deep=True)
        cfg.monitoring.alert_rules.pop(rule_id, None)
        updated = require_management_plane().persist_or_apply_config(cfg)
        request.app.state.monitoring_store.evaluate(updated.monitoring.alert_rules)
        return {"deleted": True}

    return router
