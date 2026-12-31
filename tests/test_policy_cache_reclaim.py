"""Expired policy-cache entries are reclaimed when a store grows, never live ones.

Lookups already drop the expired entry they find; a key that is never looked
up again (a request id, a nonce) otherwise stays for the life of the process.
"""

from __future__ import annotations

from app.policy_cache import (
    CacheLookup,
    CacheLookupValue,
    CacheStore,
    CacheStoreValue,
    ResponseCacheEntry,
    ValueCacheEntry,
)
from app.policy_model import PolicyRequest, PolicyRuntime

WATERMARK = 1024


def _request(path: str = "/x") -> PolicyRequest:
    return PolicyRequest(method="GET", path=path, query={}, headers={}, variables={})


def _clocked() -> tuple[PolicyRuntime, list[float]]:
    now = [0.0]
    return PolicyRuntime(clock=lambda: now[0]), now


def _store_value(runtime: PolicyRuntime, key: str, duration: str = "1") -> None:
    CacheStoreValue(key=key, value="'v'", duration=duration).apply(_request(), runtime)


def _store_response(runtime: PolicyRuntime, path: str, duration: str = "2") -> None:
    req = _request(path)
    CacheLookup().apply(req, runtime)
    req.response_status_code = 200
    req.response_body = b"body"
    CacheStore(duration=duration).apply(req, runtime)


def _lookup_value(runtime: PolicyRuntime, key: str) -> bool:
    req = _request()
    CacheLookupValue(key=key, variable_name="v").apply(req, runtime)
    return "v" in req.policy_variables


def _lookup_response(runtime: PolicyRuntime, path: str) -> bool:
    req = _request(path)
    return CacheLookup().apply(req, runtime) is not None


def test_value_cache_does_not_grow_with_unique_expired_keys() -> None:
    runtime, now = _clocked()
    sizes = []
    for round_ in range(4):
        for i in range(5 * WATERMARK):
            _store_value(runtime, f"r{round_}-{i}")
        now[0] += 10
        sizes.append(len(runtime.value_cache))
    live_per_round = 5 * WATERMARK
    # Each round's keys are live while it runs, so at most about two rounds are resident at a sweep.
    assert max(sizes) <= 2 * live_per_round
    # Stable: later rounds retain what the second did, not a running total.
    assert sizes[-1] <= sizes[1]


def test_value_cache_retained_size_is_bounded_while_clock_advances() -> None:
    runtime, now = _clocked()
    for i in range(20 * WATERMARK):
        now[0] = float(i)  # each key lives one second, so one is live at a time
        _store_value(runtime, f"k{i}")
    assert len(runtime.value_cache) <= 2 * WATERMARK


def test_response_cache_does_not_grow_with_unique_expired_keys() -> None:
    runtime, now = _clocked()
    for i in range(20 * WATERMARK):
        now[0] = float(i) * 2  # each response lives two seconds, then expires
        _store_response(runtime, f"/p{i}")
    assert len(runtime.response_cache) <= 2 * WATERMARK


def test_live_value_entries_are_never_evicted() -> None:
    runtime, _ = _clocked()
    total = 3 * WATERMARK
    for i in range(total):
        _store_value(runtime, f"k{i}", duration="3600")
    assert len(runtime.value_cache) == total
    assert all(_lookup_value(runtime, f"k{i}") for i in range(total))


def test_live_response_entries_are_never_evicted() -> None:
    runtime, _ = _clocked()
    total = 3 * WATERMARK
    for i in range(total):
        _store_response(runtime, f"/p{i}", duration="3600")
    assert len(runtime.response_cache) == total
    assert all(_lookup_response(runtime, f"/p{i}") for i in range(total))


def test_a_sweep_treats_the_expiry_instant_as_a_lookup_does() -> None:
    runtime, now = _clocked()
    # Fill to just under the watermark with entries live one tick longer than the boundary one.
    for i in range(WATERMARK - 3):
        runtime.value_cache[f"fill{i}"] = ValueCacheEntry(expires_at=100.0, value=1)
    runtime.value_cache["at-now"] = ValueCacheEntry(expires_at=50.0, value="x")
    runtime.value_cache["one-later"] = ValueCacheEntry(expires_at=50.5, value="x")
    now[0] = 50.0
    _store_value(runtime, "trigger", duration="100")  # reaches the watermark and sweeps
    assert "at-now" not in runtime.value_cache
    assert "one-later" in runtime.value_cache
    assert _lookup_value(runtime, "one-later")
    assert not _lookup_value(runtime, "at-now")


def test_a_response_sweep_treats_the_expiry_instant_as_a_lookup_does() -> None:
    runtime, now = _clocked()
    for i in range(WATERMARK - 3):
        runtime.response_cache[f"fill{i}"] = ResponseCacheEntry(expires_at=100.0, status_code=200, headers=(), body=b"")
    runtime.response_cache["at-now"] = ResponseCacheEntry(expires_at=50.0, status_code=200, headers=(), body=b"")
    runtime.response_cache["one-later"] = ResponseCacheEntry(expires_at=50.5, status_code=200, headers=(), body=b"")
    now[0] = 50.0
    _store_response(runtime, "/trigger", duration="100")
    assert "at-now" not in runtime.response_cache
    assert "one-later" in runtime.response_cache


def test_a_key_replaced_just_before_a_sweep_survives_it() -> None:
    runtime, now = _clocked()
    _store_value(runtime, "renewed", duration="1")
    for i in range(WATERMARK - 3):
        _store_value(runtime, f"old{i}", duration="1")
    now[0] = 10.0
    _store_value(runtime, "renewed", duration="100")  # the older entry under this key had expired
    for i in range(WATERMARK):
        _store_value(runtime, f"new{i}", duration="1")  # crosses the watermark and sweeps
    assert _lookup_value(runtime, "renewed")


def test_semantic_cache_partitions_survive_a_sweep() -> None:
    runtime, now = _clocked()
    partition = ["not a response entry"]
    runtime.response_cache["llm-semantic-cache:abc"] = partition
    for i in range(3 * WATERMARK):
        now[0] = float(i) * 2
        _store_response(runtime, f"/p{i}")
    assert runtime.response_cache["llm-semantic-cache:abc"] is partition
    assert len(runtime.response_cache) <= 2 * WATERMARK + 1


def test_a_sweep_leaves_missed_cache_keys_alone() -> None:
    runtime, now = _clocked()
    req = _request()
    CacheLookupValue(key="missed", variable_name="v").apply(req, runtime)
    assert runtime.missed_cache_keys == {"missed"}
    for i in range(3 * WATERMARK):
        now[0] = float(i)
        _store_value(runtime, f"k{i}")
    assert runtime.missed_cache_keys == {"missed"}
    # Same-request behaviour unchanged: storing the missed key still reads as a miss for this request.
    CacheStoreValue(key="missed", value="'v'", duration="100").apply(req, runtime)
    CacheLookupValue(key="missed", variable_name="v").apply(req, runtime)
    assert "v" not in req.policy_variables
    # The next request shares the stores but not the per-request missed keys.
    later = PolicyRuntime(clock=runtime.clock, value_cache=runtime.value_cache)
    assert _lookup_value(later, "missed")
