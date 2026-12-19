from __future__ import annotations

from collections import Counter, deque
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
from management_auth import OPERATOR
from starlette.requests import Request

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.local_monitoring import AlertRule, MonitoringStore
from app.main import create_app

TENANT = OPERATOR
BASE = "/apim/management/monitoring"


def test_monitoring_diagnostics_activity_metrics_and_alert_transitions() -> None:
    cfg = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "sample": ApiConfig(
                subscription_required=False,
                name="Sample",
                path="sample",
                upstream_base_url="",
                operations={
                    "get": OperationConfig(
                        name="Get",
                        method="GET",
                        url_template="/",
                        policies_xml='<policies><inbound><return-response><set-status code="200" reason="OK" /><set-body>original</set-body></return-response></inbound></policies>',
                    )
                },
            )
        },
    )
    with TestClient(create_app(config=cfg)) as client:
        assert client.get(BASE + "/metrics").status_code == 401
        assert client.get("/sample").text == "original"
        assert client.get(BASE + "/resource-logs", headers=TENANT).json()["items"] == []
        assert client.put(BASE + "/diagnostic-settings", headers=TENANT, json={"gateway_logs": True}).status_code == 200
        assert (
            client.put(
                BASE + "/alert-rules/failures",
                headers=TENANT,
                json={"name": "Gateway failures", "metric": "failed_requests", "threshold": 0, "window_seconds": 300},
            ).status_code
            == 200
        )

        assert client.get("/sample").text == "original"
        assert client.get("/missing").status_code == 404
        assert client.get("/missing").status_code == 404
        metrics = client.get(BASE + "/metrics", headers=TENANT).json()
        assert metrics["requests"] == 4
        assert metrics["failed_requests"] == 2
        logs = client.get(BASE + "/resource-logs", headers=TENANT).json()["items"]
        assert len(logs) == 3
        assert logs[0]["api_id"] == "sample"
        assert all("body" not in log for log in logs)
        alerts = client.get(BASE + "/alerts", headers=TENANT).json()
        assert alerts["firing_rules"] == ["failures"]
        assert len(alerts["items"]) == 1
        assert alerts["items"][0]["state"] == "Fired"
        client.put(BASE + "/alert-rules/failures", headers=TENANT, json={"name": "Gateway failures", "enabled": False})
        assert client.get(BASE + "/alerts", headers=TENANT).json()["items"][-1]["state"] == "Resolved"
        activities = client.get(BASE + "/activity-logs", headers=TENANT).json()["items"]
        assert any(log["path"].endswith("diagnostic-settings") and log["status_code"] == 200 for log in activities)
        assert (
            client.put(BASE + "/diagnostic-settings", headers=TENANT, json={"sampling_percentage": 101}).status_code
            == 422
        )


def test_alert_windows_count_more_than_the_request_detail_buffer_and_expire(monkeypatch) -> None:
    import app.local_monitoring as monitoring

    clock = [1000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    cfg = GatewayConfig()
    app = SimpleNamespace(state=SimpleNamespace(gateway_config=cfg))
    request = Request(
        {"type": "http", "method": "GET", "path": "/sample", "query_string": b"", "headers": [], "app": app}
    )
    store = MonitoringStore()
    for _ in range(6001):
        store.record(request, status_code=500, duration_seconds=0.01)
    assert len(store.requests) == 5000
    assert len(store.request_buckets) == 1
    rules = {
        metric: AlertRule(name=metric, metric=metric, threshold=6000, window_seconds=10)
        for metric in ("requests", "failed_requests")
    }
    store.evaluate(rules)
    assert store.fired_rules == {"requests", "failed_requests"}
    assert all(alert["value"] == 6001 for alert in store.alerts)
    clock[0] = 1011.0
    store.evaluate(rules)
    assert store.fired_rules == set()
    assert [alert["state"] for alert in list(store.alerts)[-2:]] == ["Resolved", "Resolved"]
    assert store.metrics()["requests"] == 6001
    clock[0] = 87401.0
    store.evaluate(rules)
    assert store.request_buckets == {}
    assert not store.bucket_seconds


def test_recent_requests_lists_every_gateway_call_newest_first_with_its_reason_and_trace() -> None:
    cfg = GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "sample": ApiConfig(
                subscription_required=False,
                name="Sample",
                path="sample",
                upstream_base_url="",
                operations={
                    "get": OperationConfig(
                        name="Get",
                        method="GET",
                        url_template="/",
                        policies_xml='<policies><inbound><return-response><set-status code="200" reason="OK" /><set-body>original</set-body></return-response></inbound></policies>',
                    )
                },
            )
        },
    )
    with TestClient(create_app(config=cfg)) as client:
        assert client.get(BASE + "/requests").status_code == 401
        client.get("/sample")
        traced = client.get("/sample", headers={"x-apim-trace": "true"})
        client.get("/missing")
        # The console's own calls are not gateway traffic.
        client.get(BASE + "/metrics", headers=TENANT)

        items = client.get(BASE + "/requests", headers=TENANT).json()["items"]

        assert [(item["method"], item["path"], item["status_code"]) for item in items] == [
            ("GET", "/missing", 404),
            ("GET", "/sample", 200),
            ("GET", "/sample", 200),
        ]
        assert items[0]["reason"] == "no_route"
        assert items[1]["trace_id"] == traced.headers["x-apim-trace-id"]
        assert items[2]["trace_id"] is None
        assert items[1]["route"] == items[2]["route"] and items[1]["route"]
        assert client.get(BASE + "/requests?limit=1", headers=TENANT).json()["items"] == items[:1]


def test_a_forwarded_call_has_one_reason_whether_its_reply_is_streamed_or_read_first() -> None:
    cfg = GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        control_plane=ControlPlaneConfig(enabled=True),
        apis={
            "sample": ApiConfig(
                subscription_required=False,
                name="Sample",
                path="sample",
                upstream_base_url="http://backend",
                operations={"get": OperationConfig(name="Get", method="GET", url_template="/")},
            )
        },
    )
    backend = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="ok")))
    with TestClient(create_app(config=cfg, http_client=backend)) as client:
        client.get("/sample")
        client.get("/sample", headers={"x-apim-trace": "true"})  # a traced reply is read whole first
        items = client.get(BASE + "/requests", headers=TENANT).json()["items"]
    assert [item["reason"] for item in items] == ["upstream_response", "upstream_response"]


# --- alert evaluation is bounded by the rule's window -----------------------


def _request() -> Request:
    app = SimpleNamespace(state=SimpleNamespace(gateway_config=GatewayConfig()))
    return Request({"type": "http", "method": "GET", "path": "/sample", "query_string": b"", "headers": [], "app": app})


def _old_count_window(store: MonitoringStore, metric: str, *, now: float, window_seconds: int) -> int:
    """The full scan the store used before: the oracle for the bounded walk."""
    cutoff = int(now) - window_seconds
    return sum(counts[metric] for second, counts in store.request_buckets.items() if second >= cutoff)


def _populate(store: MonitoringStore, seconds: dict[int, tuple[int, int]]) -> None:
    """Add buckets as `record` does: ascending seconds, (requests, failed_requests) each."""
    for second in sorted(seconds):
        requests, failed = seconds[second]
        store.request_buckets[second] = Counter(requests=requests, failed_requests=failed)
        store.bucket_seconds.append(second)


def test_bounded_count_matches_the_full_scan_over_sparse_histories() -> None:
    store = MonitoringStore()
    _populate(store, {second: (second % 7 + 1, second % 3) for second in range(0, 5000, 37)})
    for now in (0.0, 36.9, 1000.0, 2500.5, 4995.0, 9000.0):
        for window in (1, 10, 60, 300, 3600, 86400):
            for metric in ("requests", "failed_requests"):
                assert store._count_window(metric, now=now, window_seconds=window) == _old_count_window(
                    store, metric, now=now, window_seconds=window
                )


def test_a_bucket_exactly_at_the_cutoff_is_counted_and_one_before_it_is_not() -> None:
    store = MonitoringStore()
    _populate(store, {939: (100, 0), 940: (1, 0), 1000: (2, 0)})
    # int(1000.9) - 60 == 940: inclusive.
    assert store._count_window("requests", now=1000.9, window_seconds=60) == 3
    assert store._count_window("requests", now=1001.0, window_seconds=60) == 2


def test_buckets_later_than_now_still_count() -> None:
    store = MonitoringStore()
    _populate(store, {90: (1, 0), 100: (2, 0), 150: (4, 0)})
    assert store._count_window("requests", now=100.0, window_seconds=30) == 7
    assert store._count_window("requests", now=100.0, window_seconds=30) == _old_count_window(
        store, "requests", now=100.0, window_seconds=30
    )


def test_a_clock_rollback_keeps_buckets_sorted_and_counts_unchanged(monkeypatch) -> None:
    import app.local_monitoring as monitoring

    clock = [100.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    store = MonitoringStore()
    request = _request()
    for now in (100.0, 50.0, 120.0, 50.4):
        clock[0] = now
        store.record(request, status_code=500, duration_seconds=0.0)
    assert list(store.bucket_seconds) == [50, 100, 120]
    assert store.request_buckets[50]["requests"] == 2
    assert len(store.bucket_seconds) == len(store.request_buckets)
    for window in (1, 20, 70, 200):
        assert store._count_window("requests", now=120.0, window_seconds=window) == _old_count_window(
            store, "requests", now=120.0, window_seconds=window
        )


def test_pruning_drops_only_buckets_older_than_a_day_even_after_a_rollback(monkeypatch) -> None:
    import app.local_monitoring as monitoring

    clock = [200000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    store = MonitoringStore()
    request = _request()
    for now in (200000.0, 100000.0, 190000.0):
        clock[0] = now
        store.record(request, status_code=200, duration_seconds=0.0)
    clock[0] = 200000.0
    store.evaluate({})
    assert list(store.bucket_seconds) == [190000, 200000]
    assert sorted(store.request_buckets) == [190000, 200000]


class _ReferenceStore(MonitoringStore):
    """The store as it was: every bucket scanned for every rule."""

    def _count_window(self, metric: str, *, now: float, window_seconds: int) -> int:
        return _old_count_window(self, metric, now=now, window_seconds=window_seconds)


def test_alert_events_match_the_full_scan_across_windows_and_rule_edits(monkeypatch) -> None:
    import app.local_monitoring as monitoring

    clock = [1000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    new, old = MonitoringStore(), _ReferenceStore()
    request = _request()
    rules = {
        "short": AlertRule(name="short", metric="requests", threshold=2, window_seconds=5),
        "long": AlertRule(name="long", metric="failed_requests", threshold=3, window_seconds=60),
        "off": AlertRule(name="off", metric="requests", threshold=0, window_seconds=60, enabled=False),
    }
    request.app.state.gateway_config.monitoring.alert_rules.update(rules)
    script = [
        (1000.0, 500),
        (1001.0, 200),
        (1002.0, 500),
        (1003.0, 500),
        (1010.0, 200),
        (990.0, 500),  # the clock steps back
        (1040.0, 500),
        (1100.0, 200),
    ]
    for step, (now, status) in enumerate(script):
        clock[0] = now
        for store in (new, old):
            store.record(request, status_code=status, duration_seconds=0.0)
        if step == 3:
            # Edit a rule between evaluations: widen one window, and drop another rule.
            edited = {**rules, "short": AlertRule(name="short", metric="requests", threshold=2, window_seconds=20)}
            del edited["long"]
            request.app.state.gateway_config.monitoring.alert_rules.clear()
            request.app.state.gateway_config.monitoring.alert_rules.update(edited)
            for store in (new, old):
                store.evaluate(edited)
    for store in (new, old):
        clock[0] = 1100.0
        store.evaluate(request.app.state.gateway_config.monitoring.alert_rules)

    def strip(alerts):
        return [{key: value for key, value in alert.items() if key != "time"} for alert in alerts]

    assert strip(new.alerts) == strip(old.alerts)
    assert new.alerts, "the script should fire and resolve at least one alert"
    assert new.fired_rules == old.fired_rules


class _VisitCounter:
    visits = 0


class _CountingBuckets(dict):
    def items(self):
        for item in super().items():
            _VisitCounter.visits += 1
            yield item

    def __iter__(self):
        for key in super().__iter__():
            _VisitCounter.visits += 1
            yield key


class _CountingSeconds(deque):
    def __iter__(self):
        for second in super().__iter__():
            _VisitCounter.visits += 1
            yield second

    def __reversed__(self):
        for second in super().__reversed__():
            _VisitCounter.visits += 1
            yield second


def test_a_short_window_visits_about_the_window_not_the_history() -> None:
    store = MonitoringStore()
    store.request_buckets = _CountingBuckets()  # ty: ignore[invalid-assignment] -- a counting stand-in for the dict
    store.bucket_seconds = _CountingSeconds()
    for second in range(86400):
        store.request_buckets[second] = Counter(requests=1)
        store.bucket_seconds.append(second)
    # Buckets set directly, not through record(): the running totals are recounted once.
    assert store._count_window("requests", now=86399.0, window_seconds=86400) == 86400
    _VisitCounter.visits = 0
    value = store._count_window("requests", now=86399.0, window_seconds=60)
    # Seconds 86339..86399 inclusive. The first walk visited 62 buckets and the
    # scan before it all 86,400; the running totals visit none.
    assert value == 61
    assert _VisitCounter.visits <= 62
    assert store._count_window("requests", now=86399.0, window_seconds=86400) == 86400
    assert _VisitCounter.visits == 0, "a day-long window is two lookups too"


def test_recording_keeps_the_running_totals_without_recounting(monkeypatch) -> None:
    import app.local_monitoring as monitoring

    clock = [1000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    store = MonitoringStore()
    request = _request()
    for second in range(3000):
        clock[0] = 1000.0 + second
        store.record(request, status_code=500 if second % 3 == 0 else 200, duration_seconds=0.0)
    recounts = []
    monkeypatch.setattr(store, "_rebuild_totals", lambda: recounts.append(1))
    for window in (1, 60, 3600, 86400):
        for metric in ("requests", "failed_requests"):
            assert store._count_window(metric, now=clock[0], window_seconds=window) == _old_count_window(
                store, metric, now=clock[0], window_seconds=window
            )
    assert recounts == []
