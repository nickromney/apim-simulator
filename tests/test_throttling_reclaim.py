"""Counters nothing can read any more are dropped, and dropping them changes no decision.

A high-cardinality counter key (a request id, a client address, a token) leaves one entry per key in the rate-limit
and quota stores. A sweep on the write path reclaims the entries no later request can tell from a missing one.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

import app.policy_throttling as throttling
from app.config import GatewayConfig
from app.policy import (
    PolicyRequest,
    PolicyRuntime,
    apply_inbound,
    finalize_deferred_actions,
    parse_policies_xml,
)
from app.throttling_config import TokenBucket

_FLOOR = 1024  # the watermark the sweep starts at
_RATE_WINDOW = 300  # the longest renewal period a rate limit accepts

_DOCS: dict[str, Any] = {}


def _doc(inbound: str):
    doc = _DOCS.get(inbound)
    if doc is None:
        doc = _DOCS[inbound] = parse_policies_xml(
            f"<policies><inbound>{inbound}</inbound><backend /><outbound /><on-error /></policies>"
        )
    return doc


def _by_key(key: str, *, calls: int = 2, period: int = 60) -> str:
    return (
        f'<rate-limit-by-key calls="{calls}" renewal-period="{period}" counter-key="{key}" '
        'remaining-calls-header-name="X-Left" remaining-calls-variable-name="left" '
        'retry-after-variable-name="retry" />'
    )


def _quota_by_key(key: str, *, calls: int = 2, period: int = 300) -> str:
    return f'<quota-by-key calls="{calls}" renewal-period="{period}" counter-key="{key}" />'


def _call(
    inbound: str,
    stores: tuple[dict, dict],
    now: float,
    *,
    subscription: str = "sub",
    config: GatewayConfig | None = None,
) -> dict[str, Any]:
    """One request through the policy, finalised, with everything a caller could observe."""
    rate, quota = stores
    req = PolicyRequest(
        method="GET",
        path="/",
        query={},
        headers={},
        variables={"rate_limit_store": rate, "quota_store": quota, "subscription_id": subscription},
    )
    runtime = PolicyRuntime(clock=lambda: now, gateway_config=config)
    response = apply_inbound([_doc(inbound)], req, runtime)
    req.response_status_code = 200
    finalize_deferred_actions(req, runtime)
    stores = {"rate_limit_store", "quota_store"}
    seen = {k: v for k, v in {**req.variables, **req.policy_variables}.items() if k not in stores}
    return {
        "status": None if response is None else response.status_code,
        "headers": None if response is None else dict(response.headers),
        "body": None if response is None else response.body,
        "variables": seen,
    }


def _stores() -> tuple[dict, dict]:
    return {}, {}


# ---- bounded retention under churn -------------------------------------------------------------------------------


@pytest.mark.parametrize("rounds", [1, 3])
def test_rate_limit_by_key_unique_keys_stay_bounded(rounds: int) -> None:
    stores = _stores()
    now = 1_000_000.0
    peak = 0
    for index in range(rounds * 5_000):
        # Ten seconds a call: a key is past the longest window after thirty calls.
        now += 10.0
        _call(_by_key(f"req-{index}"), stores, now)
        peak = max(peak, len(stores[0]))
    assert peak <= _FLOOR + 1
    assert len(stores[1]) == 0


@pytest.mark.parametrize("rounds", [1, 3])
def test_quota_by_key_unique_keys_stay_bounded(rounds: int) -> None:
    stores = _stores()
    now = 1_000_000.0
    peak = 0
    for index in range(rounds * 5_000):
        now += 100.0
        _call(_quota_by_key(f"req-{index}"), stores, now)
        peak = max(peak, len(stores[1]))
    assert peak <= _FLOOR + 1
    assert len(stores[0]) == 0


def test_rate_limit_per_subscription_stays_bounded() -> None:
    stores = _stores()
    now = 1_000_000.0
    peak = 0
    for index in range(5_000):
        now += 10.0
        _call('<rate-limit calls="5" renewal-period="60" />', stores, now, subscription=f"sub-{index}")
        peak = max(peak, len(stores[0]))
    assert peak <= _FLOOR + 1


def test_token_bucket_unique_keys_stay_bounded() -> None:
    config = GatewayConfig(throttling={"algorithm": "token-bucket"})
    stores = _stores()
    now = 1_000_000.0
    peak = 0
    for index in range(5_000):
        now += 10.0
        _call(_by_key(f"req-{index}", calls=3, period=30), stores, now, config=config)
        peak = max(peak, len(stores[0]))
    assert peak <= _FLOOR + 1


def test_the_two_stores_are_swept_independently() -> None:
    stores = _stores()
    now = 1_000_000.0
    for index in range(_FLOOR - 1):
        _call(_quota_by_key(f"old-{index}"), stores, now)
    quota_before = dict(stores[1])
    # Far past every window: only rate-limit writes run from here, so the quota store is left alone.
    now += 100_000.0
    for index in range(2_000):
        now += 10.0
        _call(_by_key(f"new-{index}"), stores, now)
    assert stores[1] == quota_before


# ---- live counters survive ---------------------------------------------------------------------------------------


def test_live_rate_limit_counters_survive_a_sweep() -> None:
    stores = _stores()
    now = 1_000_000.0
    keys = [f"live-{index}" for index in range(_FLOOR * 2 + 500)]
    for key in keys:
        assert _call(_by_key(key, calls=1), stores, now)["status"] is None
        now += 0.001
    assert len(stores[0]) == len(keys)
    for key in keys:
        assert _call(_by_key(key, calls=1), stores, now)["status"] == 429


def test_live_quota_counters_survive_a_sweep() -> None:
    stores = _stores()
    now = 1_000_000.0
    keys = [f"live-{index}" for index in range(_FLOOR * 2 + 500)]
    for key in keys:
        assert _call(_quota_by_key(key, calls=1, period=3600), stores, now)["status"] is None
        now += 0.001
    assert len(stores[1]) == len(keys)
    for key in keys:
        assert _call(_quota_by_key(key, calls=1, period=3600), stores, now)["status"] == 403


def test_live_counters_survive_while_dead_ones_around_them_go() -> None:
    stores = _stores()
    now = 1_000_000.0
    for index in range(_FLOOR):
        _call(_by_key(f"dead-{index}", calls=1), stores, now)
    now += _RATE_WINDOW + 1
    for index in range(10):
        assert _call(_by_key(f"live-{index}", calls=1), stores, now)["status"] is None
    # The next write finds the store at the mark: the dead go, the ten live stay and still count.
    _call(_by_key("trigger", calls=1), stores, now)
    assert not any(key.startswith("rate-limit-by-key:dead-") for key in stores[0])
    for index in range(10):
        assert _call(_by_key(f"live-{index}", calls=1), stores, now)["status"] == 429


# ---- the window edge ---------------------------------------------------------------------------------------------


def _seed_padding(store: dict, now: float, count: int) -> None:
    for index in range(count):
        store[f"rate-limit-by-key:pad-{index}"] = [now - 1.0]


def test_rate_bucket_at_the_window_edge_is_swept_as_the_policy_prunes_it() -> None:
    now = 1_000_000.0
    stores = _stores()
    _seed_padding(stores[0], now, _FLOOR)
    stores[0]["rate-limit-by-key:edge"] = [now - _RATE_WINDOW]  # the policy prunes a timestamp this old
    stores[0]["rate-limit-by-key:inside"] = [now - _RATE_WINDOW + 0.5]  # and keeps one a moment younger
    _call(_by_key("other", calls=1, period=_RATE_WINDOW), stores, now)
    assert "rate-limit-by-key:edge" not in stores[0]
    assert "rate-limit-by-key:inside" in stores[0]
    # Dropped or kept, the decision is the one the policy gives: the edge call is counted afresh, the inside one is full.
    assert _call(_by_key("edge", calls=1, period=_RATE_WINDOW), stores, now)["status"] is None
    assert _call(_by_key("inside", calls=1, period=_RATE_WINDOW), stores, now)["status"] == 429


def _quota_stores_at_a_boundary(edge_now: float) -> tuple[tuple[dict, dict], float]:
    """Stores holding a quota-by-key window that ends at a boundary, among enough live windows to reach the mark."""
    scratch = _stores()
    _call(_quota_by_key("probe", calls=1), scratch, 1_000_000.0)
    probe = scratch[1]["quota-by-key:probe"]
    boundary = probe["window_start"] + 300
    stores = _stores()

    def window(start: float) -> dict[str, Any]:
        return {"window_start": start, "anchor": probe["anchor"], "renewal_period": 300, "count": 1, "bandwidth": 0}

    for index in range(_FLOOR):
        stores[1][f"quota-by-key:pad-{index}"] = window(boundary)  # live until the boundary too
    stores[1]["quota-by-key:edge"] = window(probe["window_start"])  # ends exactly at the boundary
    return stores, boundary + edge_now


def test_quota_window_ending_exactly_now_is_swept_as_the_policy_replaces_it() -> None:
    stores, now = _quota_stores_at_a_boundary(0.0)
    _call(_quota_by_key("trigger"), stores, now)
    assert "quota-by-key:edge" not in stores[1]
    assert _call(_quota_by_key("edge", calls=1), stores, now)["status"] is None


def test_quota_window_a_moment_from_its_end_is_kept() -> None:
    stores, now = _quota_stores_at_a_boundary(-0.5)
    _call(_quota_by_key("trigger"), stores, now)
    assert "quota-by-key:edge" in stores[1]
    assert _call(_quota_by_key("edge", calls=1), stores, now)["status"] == 403


def test_a_full_token_bucket_is_dead_only_once_refilled() -> None:
    config = GatewayConfig(throttling={"algorithm": "token-bucket"})
    now = 1_000_000.0
    stores = _stores()
    _seed_padding(stores[0], now, _FLOOR)
    stores[0]["rate-limit-by-key:refilled"] = TokenBucket(
        capacity=2, renewal_period=60, updated_at=now - 60, tokens=0.0
    )
    stores[0]["rate-limit-by-key:short"] = TokenBucket(capacity=2, renewal_period=60, updated_at=now - 29, tokens=0.0)
    stores[0]["rate-limit-by-key:future"] = TokenBucket(capacity=2, renewal_period=60, updated_at=now + 5, tokens=2.0)
    _call(_by_key("other", calls=2, period=60), stores, now, config=config)
    assert "rate-limit-by-key:refilled" not in stores[0]
    assert "rate-limit-by-key:short" in stores[0]
    # A bucket stamped in the future is kept: a clock that stepped back refills it from that stamp.
    assert "rate-limit-by-key:future" in stores[0]


# ---- dropping is invisible ---------------------------------------------------------------------------------------

_CLOCK_STEPS = (0.0,) * 24 + (1.0, 1.0, 2.0, 7.0, 59.0, 60.0, 61.0, 299.0, 300.0, 301.0, 600.0, 4000.0)


def _scenario(
    seed: int, *, config: GatewayConfig | None, stores: tuple[dict, dict]
) -> tuple[list[dict[str, Any]], int]:
    """The same scripted requests for every run: policies, keys and clock steps come only from the seed."""
    rng = random.Random(seed)
    now = 1_000_000.0
    seen: list[dict[str, Any]] = []
    resident = 0  # entries held, summed over the requests
    for _ in range(3_000):
        now += rng.choice(_CLOCK_STEPS)
        key = f"k{rng.randrange(12)}"
        kind = rng.randrange(5)
        if kind == 0:
            inbound = _by_key(key, calls=rng.choice((1, 2, 3)), period=rng.choice((10, 60, 300)))
        elif kind == 1:
            # A key keeps one renewal period: a counter swept after its own window cannot be read by another period.
            inbound = _quota_by_key(key, calls=rng.choice((1, 2, 3)), period=300 if int(key[1:]) % 2 else 600)
        elif kind == 2:
            inbound = '<rate-limit calls="3" renewal-period="60" />'
        elif kind == 3:
            inbound = '<quota calls="3" renewal-period="300" />'
        else:
            inbound = (
                f'<rate-limit-by-key calls="2" renewal-period="60" counter-key="{key}" '
                'increment-condition="@(context.Response.StatusCode == 200)" remaining-calls-variable-name="left" />'
            )
        seen.append(_call(inbound, stores, now, subscription=f"s{rng.randrange(3)}", config=config))
        resident += len(stores[0]) + len(stores[1])
    return seen, resident


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("algorithm", ["sliding-window", "token-bucket"])
def test_sweeping_changes_no_response_header_or_variable(
    monkeypatch: pytest.MonkeyPatch, seed: int, algorithm: str
) -> None:
    config = GatewayConfig(throttling={"algorithm": algorithm})

    monkeypatch.setattr(throttling, "_RECLAIM_FLOOR", 10**9, raising=False)
    reference_stores = _stores()
    reference, reference_resident = _scenario(seed, config=config, stores=reference_stores)

    # A floor of one sweeps each time a store has doubled: many sweeps, the hardest case for the equivalence.
    monkeypatch.setattr(throttling, "_RECLAIM_FLOOR", 1, raising=False)
    swept_stores = _stores()
    swept, swept_resident = _scenario(seed, config=config, stores=swept_stores)

    assert swept == reference
    assert any(entry["status"] == 429 for entry in reference), "the script never reached a limit"
    assert any(entry["status"] == 403 for entry in reference), "the script never reached a quota"
    # The sweep did run: the entries it held, over the whole script, were fewer than the reference's.
    assert swept_resident < reference_resident
