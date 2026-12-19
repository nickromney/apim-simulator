"""The token bucket keeps a running total and gives the answers the list it replaced gave.

The reference below is the earlier code: a list of `[time, tokens]`, the whole window added up on every
read, expired entries popped from the front. The bucket must agree after any run of charges, expiries and
(possibly backwards) clock moves, and must not trust its total after anyone else changes it.
"""

from __future__ import annotations

import math
import random
from typing import Any

import pytest

from app.policy_llm import (
    LLM_RATE_WINDOW_SECONDS,
    _llm_rate_bucket,
    _llm_rate_retry_after,
    _llm_rate_tokens_used,
    _prune_llm_rate_bucket,
    _RateBucket,
)


def _ref_prune(bucket: list[list[float]], now: float) -> None:
    cutoff = now - LLM_RATE_WINDOW_SECONDS
    while bucket and bucket[0][0] <= cutoff:
        bucket.pop(0)


def _ref_used(bucket: list[list[float]]) -> int:
    return sum(int(entry[1]) for entry in bucket)


def _ref_retry_after(bucket: list[list[float]], now: float) -> int:
    if not bucket:
        return LLM_RATE_WINDOW_SECONDS
    return max(1, math.ceil(bucket[0][0] + LLM_RATE_WINDOW_SECONDS - now))


@pytest.mark.parametrize("seed", range(6))
def test_the_bucket_answers_as_the_list_did_over_random_schedules(seed: int) -> None:
    rng = random.Random(seed)
    store: dict[str, Any] = {}
    reference: list[list[float]] = []
    now = 1_700_000_000.0
    for _ in range(3000):
        now += rng.choice([0, 0, 0.001, 0.5, 1, 7, 29.999, 30, 59.999, 60, 60.001, 125, -0.5, -3])
        bucket = _llm_rate_bucket(store, "k")
        _prune_llm_rate_bucket(bucket, now)
        _ref_prune(reference, now)
        assert _llm_rate_tokens_used(bucket) == _ref_used(reference)
        assert _llm_rate_retry_after(bucket, now) == _ref_retry_after(reference, now)
        consumed = rng.choice([0, 0, 1, 7, 52, 300, 5000])
        if consumed:
            bucket.charge(now, float(consumed))
            reference.append([now, float(consumed)])
        assert _llm_rate_tokens_used(bucket) == _ref_used(reference)
        assert [list(entry) for entry in bucket] == reference


def test_a_total_is_not_trusted_after_another_party_changes_the_bucket() -> None:
    store: dict[str, Any] = {}
    bucket = _llm_rate_bucket(store, "k")
    bucket.charge(100.0, 10.0)
    bucket.charge(101.0, 20.0)
    assert bucket.used() == 30
    for change, expected in (
        (lambda b: b.append((102.0, 5.0)), 35),
        (lambda b: b.popleft(), 25),
        (lambda b: b.__setitem__(0, (101.0, 1.0)), 6),
        (lambda b: b.clear(), 0),
    ):
        change(bucket)
        assert bucket.total is None
        assert bucket.used() == expected


def test_a_list_put_in_the_store_by_someone_else_becomes_a_bucket_with_the_same_charges() -> None:
    store: dict[str, Any] = {"k": [[100.0, 10.0], [101.0, 20.5]], "j": "not a list"}
    bucket = _llm_rate_bucket(store, "k")
    assert type(bucket) is _RateBucket and store["k"] is bucket
    assert _llm_rate_tokens_used(bucket) == 30
    assert [list(entry) for entry in bucket] == [[100.0, 10.0], [101.0, 20.5]]
    assert _llm_rate_bucket(store, "k") is bucket
    assert len(_llm_rate_bucket(store, "j")) == 0
    assert len(_llm_rate_bucket(store, "new")) == 0 and "new" in store
