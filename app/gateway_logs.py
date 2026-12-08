"""One row per gateway call, named as Azure's ApiManagementGatewayLogs table, and what is computed from them.

References:
https://learn.microsoft.com/en-us/azure/azure-monitor/reference/tables/apimanagementgatewaylogs
https://learn.microsoft.com/en-us/azure/api-management/monitor-api-management-reference
https://learn.microsoft.com/en-us/rest/api/apimanagement/reports/list-by-api

The pipeline notes columns on the request as it learns them; the monitoring store turns them into a row
when the response starts. The analytics and metrics are computed from the kept rows when asked for.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import Request

Row = dict[str, Any]
Metric = Literal["Requests", "Duration", "BackendDuration"]
Aggregation = Literal["Total", "Average", "Minimum", "Maximum"]
Dimension = Literal[
    "ApiId",
    "GatewayResponseCode",
    "GatewayResponseCodeCategory",
    "BackendResponseCode",
    "BackendResponseCodeCategory",
    "LastErrorReason",
    "Location",
    "Hostname",
]

DURATION_AGGREGATIONS = ("Average", "Minimum", "Maximum")
DURATION_DIMENSIONS = ("ApiId", "Location", "Hostname")
MAX_SERIES = 5
OTHER = "Other"


def note(request: Request, **columns: Any) -> None:
    """Add what the pipeline has just learned to this call's log row."""
    noted = getattr(request.state, "apim_log", None)
    if noted is None:
        noted = {}
        request.state.apim_log = noted
    noted.update(columns)


def note_last_error(request: Request, last_error: dict[str, str | None]) -> None:
    note(
        request,
        LastErrorSource=last_error.get("Source") or None,
        LastErrorReason=last_error.get("Reason") or None,
        LastErrorMessage=last_error.get("Message") or None,
        LastErrorScope=last_error.get("Scope") or None,
        LastErrorSection=last_error.get("Section") or None,
    )


def without_query(url: str) -> str:
    """Queries carry subscription keys, signatures and secret named values, so rows leave them out."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"


def _content_length(headers: Any) -> int | None:
    value = headers.get("content-length") if headers is not None else None
    return int(value) if value is not None and value.isdigit() else None


def build_row(request: Request, event: dict[str, Any], response_headers: Any) -> Row:
    state = request.state
    cfg = request.app.state.gateway_config
    client = getattr(state, "apim_client_ip", None) or (request.client.host if request.client else None)
    variables = getattr(state, "apim_policy_variables", None) or {}
    policy_error = variables.get("_log_last_error")
    if isinstance(policy_error, dict):
        note_last_error(request, policy_error)
    noted = getattr(state, "apim_log", None) or {}
    cache = variables.get("_log_cache") or getattr(state, "apim_cache_result", "none")
    duration = getattr(state, "apim_upstream_duration_seconds", None)
    row: Row = {
        "TimeGenerated": event["time"],
        "CorrelationId": event["correlation_id"],
        "Region": cfg.service.region,
        "Method": event["method"],
        "Url": without_query(str(request.url)),
        "ResponseCode": event["status_code"],
        "IsRequestSuccess": 200 <= event["status_code"] < 400,
        "TotalTime": event["duration_ms"],
        "ApiId": None,
        "ApiRevision": None,
        "OperationId": None,
        "ProductId": None,
        "ApimSubscriptionId": None,
        "UserId": None,
        "WorkspaceId": None,
        "CallerIpAddress": client,
        "ClientProtocol": f"HTTP/{request.scope.get('http_version', '1.1')}",
        "RequestSize": _content_length(request.headers),
        "ResponseSize": _content_length(response_headers),
        "Cache": cache if cache in {"hit", "miss"} else "none",
        "BackendId": None,
        "BackendMethod": None,
        "BackendUrl": None,
        "BackendResponseCode": None,
        "BackendTime": round(duration * 1000, 3) if noted.get("BackendUrl") and duration is not None else None,
        "LastErrorSource": None,
        "LastErrorReason": None,
        "LastErrorMessage": None,
        "LastErrorScope": None,
        "LastErrorSection": None,
        "IsTraceRequested": bool(getattr(state, "apim_trace_requested", False)),
        **noted,
    }
    message = noted.get("LastErrorMessage")
    if message:
        from app.named_values import mask_secret_data

        row["LastErrorMessage"] = mask_secret_data(message, cfg)
    return row


def outcome(status: int) -> str:
    """How Azure's reports count a response: these status codes are the ones its Reports API lists."""
    if status <= 301 or status in {304, 307}:
        return "success"
    if status in {401, 403, 429}:
        return "blocked"
    return "failed" if status == 400 or 500 <= status < 600 else "other"


@dataclass
class _Spread:
    count: int = 0
    total: float = 0.0
    low: float = 0.0
    high: float = 0.0

    def add(self, value: float) -> None:
        self.low = value if not self.count else min(self.low, value)
        self.high = value if not self.count else max(self.high, value)
        self.count += 1
        self.total += value

    def get(self, aggregation: str) -> float | None:
        if not self.count:
            return None
        chosen = {"Average": self.total / self.count, "Minimum": self.low, "Maximum": self.high, "Total": self.total}
        return round(chosen[aggregation], 3)


@dataclass
class _Report:
    outcomes: Counter[str] = field(default_factory=Counter)
    cache: Counter[str] = field(default_factory=Counter)
    api_time: _Spread = field(default_factory=_Spread)
    service_time: _Spread = field(default_factory=_Spread)
    bandwidth: int = 0

    def add(self, row: Row) -> None:
        self.outcomes[outcome(row["ResponseCode"])] += 1
        self.cache[row["Cache"]] += 1
        self.api_time.add(row["TotalTime"])
        if row["BackendTime"] is not None:
            self.service_time.add(row["BackendTime"])
        self.bandwidth += (row["RequestSize"] or 0) + (row["ResponseSize"] or 0)

    def record(self) -> dict[str, Any]:
        """The columns of Azure's ReportRecordContract."""
        return {
            "callCountTotal": sum(self.outcomes.values()),
            "callCountSuccess": self.outcomes["success"],
            "callCountBlocked": self.outcomes["blocked"],
            "callCountFailed": self.outcomes["failed"],
            "callCountOther": self.outcomes["other"],
            "cacheHitCount": self.cache["hit"],
            "cacheMissCount": self.cache["miss"],
            "bandwidth": self.bandwidth,
            "apiTimeAvg": self.api_time.get("Average"),
            "apiTimeMin": self.api_time.get("Minimum"),
            "apiTimeMax": self.api_time.get("Maximum"),
            "serviceTimeAvg": self.service_time.get("Average"),
            "serviceTimeMin": self.service_time.get("Minimum"),
            "serviceTimeMax": self.service_time.get("Maximum"),
        }


def interval_for(timespan: int) -> int:
    """Seconds in one point. Azure's finest is a minute."""
    if timespan <= 3600:
        return 60
    return 300 if timespan <= 14400 else 1800


def bucket_starts(now: float, timespan: int) -> list[int]:
    """Whole intervals up to the one in progress, covering the timespan."""
    interval = interval_for(timespan)
    last = int(now) // interval * interval
    return list(range(int(now - timespan) // interval * interval, last + 1, interval))


def _iso(second: int) -> str:
    return datetime.fromtimestamp(second, UTC).isoformat()


def _named(cfg: Any) -> dict[str, Callable[[str], str]]:
    def name(items: dict[str, Any]) -> Callable[[str], str]:
        return lambda key: str(getattr(items.get(key), "name", None) or key)

    def subscription(key: str) -> str:
        found = cfg.subscription.find_by_id(key)
        return found.name if found else key

    return {
        "apis": name(cfg.apis),
        "products": name(cfg.products),
        "subscriptions": subscription,
        "users": name(cfg.users),
    }


_REPORT_COLUMNS = {
    "apis": "ApiId",
    "products": "ProductId",
    "subscriptions": "ApimSubscriptionId",
    "users": "UserId",
}


def _grouped(rows: Iterable[tuple[float, Row]], key: Callable[[Row], Any]) -> list[tuple[Any, dict[str, Any]]]:
    groups: dict[Any, _Report] = {}
    for _, row in rows:
        groups.setdefault(key(row), _Report()).add(row)
    records = [(value, report.record()) for value, report in groups.items()]
    return sorted(records, key=lambda item: -item[1]["callCountTotal"])


def analytics(rows: list[tuple[float, Row]], cfg: Any, *, now: float, timespan: int) -> dict[str, Any]:
    """Totals, a timeline, and one report for each way Azure's Analytics page groups calls."""
    starts = bucket_starts(now, timespan)
    interval = interval_for(timespan)
    rows = [(when, row) for when, row in rows if when >= starts[0]]
    totals = _Report()
    timeline = {start: _Report() for start in starts}
    for when, row in rows:
        totals.add(row)
        bucket = timeline.get(int(when) // interval * interval)
        if bucket is not None:
            bucket.add(row)
    result: dict[str, Any] = {
        "interval_seconds": interval,
        "totals": totals.record(),
        "timeline": [{"timestamp": _iso(start), **report.record()} for start, report in timeline.items()],
    }
    names = _named(cfg)
    for report_name, column in _REPORT_COLUMNS.items():
        result[report_name] = [
            {"id": value, "name": names[report_name](value) if value else None, **record}
            for value, record in _grouped(rows, lambda row, column=column: row[column])
        ]
    result["operations"] = []
    for (api_id, operation_id), record in _grouped(rows, lambda row: (row["ApiId"], row["OperationId"])):
        api = cfg.apis.get(api_id)
        operation = api.operations.get(operation_id) if api else None
        result["operations"].append(
            {
                "id": operation_id,
                "name": operation.name if operation else operation_id,
                "api_id": api_id,
                "api_name": names["apis"](api_id) if api_id else None,
                **record,
            }
        )
    return result


def _dimension(row: Row, dimension: str) -> str:
    if dimension == "Location":
        return row["Region"]
    if dimension == "Hostname":
        return urlsplit(row["Url"]).hostname or ""
    column = dimension.removeprefix("Gateway").removesuffix("Category")
    value = row[column]
    if value is None or value == "":
        return "None"
    return f"{value // 100}xx" if dimension.endswith("Category") else str(value)


def _metric_value(row: Row, metric: str) -> float | None:
    if metric == "Requests":
        return 1
    return row["TotalTime"] if metric == "Duration" else row["BackendTime"]


def metric_problem(metric: str, aggregation: str, split_by: str | None) -> str | None:
    """Why Azure does not offer this combination, or None."""
    if (aggregation == "Total") != (metric == "Requests"):
        offered = "Total" if metric == "Requests" else ", ".join(DURATION_AGGREGATIONS)
        return f"{metric} supports these aggregations: {offered}"
    if metric != "Requests" and split_by is not None and split_by not in DURATION_DIMENSIONS:
        return f"{metric} can be split by: {', '.join(DURATION_DIMENSIONS)}"
    return None


def metric_series(
    rows: list[tuple[float, Row]],
    *,
    metric: str,
    aggregation: str,
    split_by: str | None,
    now: float,
    timespan: int,
) -> dict[str, Any]:
    """A value for each interval; split, one series for each of the busiest values and one for the rest."""
    starts = bucket_starts(now, timespan)
    interval = interval_for(timespan)
    samples = []
    for when, row in rows:
        value = _metric_value(row, metric)
        if when >= starts[0] and value is not None:
            samples.append((int(when) // interval * interval, _dimension(row, split_by) if split_by else metric, value))
    counts = Counter(name for _, name, _ in samples)
    shown = {name for name, _ in counts.most_common(MAX_SERIES)}
    groups: dict[str, dict[int, _Spread]] = {} if split_by else {metric: {}}
    overall: dict[str, _Spread] = {} if split_by else {metric: _Spread()}
    for start, name, value in samples:
        label = name if name in shown else OTHER
        groups.setdefault(label, {}).setdefault(start, _Spread()).add(value)
        overall.setdefault(label, _Spread()).add(value)
    # An interval without calls had no requests, but it had no duration either.
    empty = 0 if metric == "Requests" else None
    return {
        "metric": metric,
        "aggregation": aggregation,
        "unit": "Count" if metric == "Requests" else "MilliSeconds",
        "interval_seconds": interval,
        "timestamps": [_iso(start) for start in starts],
        "series": [
            {
                "name": name,
                "summary": overall[name].get(aggregation) if overall[name].count else empty,
                "values": [points[start].get(aggregation) if start in points else empty for start in starts],
            }
            for name, points in sorted(groups.items(), key=lambda item: (item[0] == OTHER, item[0]))
        ],
    }
