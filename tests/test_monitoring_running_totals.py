"""Alert windows read running totals, and count exactly what walking the buckets counted.

`MonitoringStore._count_window` walked every bucket in a rule's window on every
request: with an hour of steady traffic, 3,600 buckets per rule per call. It now
subtracts two running totals. These tests drive random histories, with clock
steps back and forward and day-long gaps, through the store and a reference
that walks the buckets, and require the same counts, alerts and firing rules.
"""

import random
from collections import Counter
from types import SimpleNamespace

from starlette.requests import Request

import app.local_monitoring as monitoring
from app.config import GatewayConfig
from app.local_monitoring import AlertRule, MonitoringStore


def _walked(store: MonitoringStore, metric: str, now: float, window_seconds: int) -> int:
    cutoff = int(now) - window_seconds
    return sum(store.request_buckets[second][metric] for second in store.bucket_seconds if second >= cutoff)


class _WalkingStore(MonitoringStore):
    def _count_window(self, metric: str, *, now: float, window_seconds: int) -> int:
        return _walked(self, metric, now, window_seconds)


def _request(cfg: GatewayConfig) -> Request:
    app = SimpleNamespace(state=SimpleNamespace(gateway_config=cfg))
    return Request({"type": "http", "method": "GET", "path": "/sample", "query_string": b"", "headers": [], "app": app})


def _rules(rng: random.Random) -> dict[str, AlertRule]:
    return {
        f"rule-{index}": AlertRule(
            name=f"rule-{index}",
            metric=rng.choice(["requests", "failed_requests"]),
            threshold=rng.randint(0, 30),
            window_seconds=rng.choice([1, 5, 30, 60, 300, 3600, 86400]),
            enabled=rng.random() < 0.9,
        )
        for index in range(rng.randint(0, 4))
    }


def _strip(alerts) -> list[dict]:
    return [{key: value for key, value in alert.items() if key != "time"} for alert in alerts]


def _advance(rng: random.Random, clock: list[float], cfg: GatewayConfig) -> None:
    """Move the clock, sometimes backwards or across a quiet day, or edit the rules."""
    roll = rng.random()
    if roll < 0.75:
        clock[0] += rng.choice([0.0, 0.2, 0.7, 1.0, 3.0])
    elif roll < 0.85:
        clock[0] -= rng.choice([1.0, 5.0, 120.0])
    elif roll < 0.92:
        clock[0] += rng.choice([600.0, 3700.0, 86401.0, 90000.0])
    elif roll < 0.97:
        cfg.monitoring.alert_rules.clear()
        cfg.monitoring.alert_rules.update(_rules(rng))


def _assert_same(rng: random.Random, clock: list[float], new: MonitoringStore, old: MonitoringStore) -> None:
    for window in (1, 7, 60, 3600, 86400):
        for metric in ("requests", "failed_requests"):
            now = clock[0] + rng.choice([0.0, 30.0, -30.0])
            assert new._count_window(metric, now=now, window_seconds=window) == _walked(new, metric, now, window)
    assert list(new.bucket_seconds) == list(old.bucket_seconds)
    assert new.request_buckets == old.request_buckets
    assert _strip(new.alerts) == _strip(old.alerts)
    assert new.fired_rules == old.fired_rules


def test_random_histories_count_and_alert_as_the_walk_did(monkeypatch) -> None:
    rng = random.Random(1218)
    clock = [100000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    steps = alerts = 0
    for _ in range(60):
        cfg = GatewayConfig()
        cfg.monitoring.alert_rules.update(_rules(rng))
        request = _request(cfg)
        new, old = MonitoringStore(), _WalkingStore()
        clock[0] = 100000.0 + rng.random()
        for _ in range(400):
            _advance(rng, clock, cfg)
            status = rng.choice([200, 200, 201, 404, 500, 503])
            evaluate = rng.random() < 0.2
            for store in (new, old):
                store.record(request, status_code=status, duration_seconds=0.001)
                if evaluate:
                    store.evaluate(cfg.monitoring.alert_rules)
            _assert_same(rng, clock, new, old)
            steps += 1
        alerts += len(new.alerts)
    assert steps == 24000
    assert alerts > 100, alerts


def test_buckets_set_directly_are_recounted() -> None:
    store = MonitoringStore()
    for second in (10, 20, 30):
        store.request_buckets[second] = Counter(requests=second, failed_requests=1)
        store.bucket_seconds.append(second)
    assert store._count_window("requests", now=30.0, window_seconds=15) == 50
    store.request_buckets[40] = Counter(requests=5)
    store.bucket_seconds.append(40)
    assert store._count_window("requests", now=40.0, window_seconds=40) == 65
    assert store._count_window("failed_requests", now=40.0, window_seconds=40) == 3


def test_an_unknown_metric_is_still_walked() -> None:
    store = MonitoringStore()
    store.request_buckets[5] = Counter(requests=1, other=4)
    store.bucket_seconds.append(5)
    assert store._count_window("other", now=5.0, window_seconds=1) == 4


def test_counts_after_the_clock_steps_back_need_no_recount(monkeypatch) -> None:
    clock = [5000.0]
    monkeypatch.setattr(monitoring.time, "time", lambda: clock[0])
    store = MonitoringStore()
    request = _request(GatewayConfig())
    for second in range(600):
        clock[0] = 5000.0 + second
        store.record(request, status_code=200, duration_seconds=0.0)
    recounts = []
    monkeypatch.setattr(store, "_rebuild_totals", lambda: recounts.append(1))
    for second in (300.5, 300.9, -20.0, 599.0, -350.0):  # existing older buckets, new older ones, the newest
        clock[0] = 5000.0 + second
        store.record(request, status_code=503, duration_seconds=0.0)
        for window in (1, 100, 400, 86400):
            for metric in ("requests", "failed_requests"):
                assert store._count_window(metric, now=5599.0, window_seconds=window) == _walked(
                    store, metric, 5599.0, window
                )
    assert recounts == []
    assert len(store.bucket_seconds) == 602
