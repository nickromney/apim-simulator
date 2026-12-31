"""The call and bandwidth limits.

rate-limit, rate-limit-by-key, quota and quota-by-key, with their parsers and
the deferred actions that count a call once its response is known.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from xml.etree.ElementTree import Element

import httpx
from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.policy_model import DeferredPolicyAction, PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _is_deferred_expression,
    _json_throttle_body,
    _nonnegative_policy_int,
    _pending_response_headers,
    _policy_bool,
    _policy_now,
    _positive_policy_int,
    _queue_response_header,
    _record_step,
    _record_variable_write,
    _reject_unknown_attributes,
    _static_policy_name,
    _validated_policy_int,
    render_policy_value,
)
from app.throttling_config import TokenBucket, token_bucket

# The longest renewal period a rate limit accepts. A call counted this long ago is outside every rate window.
_MAX_RATE_WINDOW = 300

# A store is swept for counters that can no longer be told from a missing one once it holds this many, then again at
# twice what a sweep left, so the cost per write stays constant and the store stays within a multiple of what is live.
_RECLAIM_FLOOR = 1024
# The next sweep size per store. The stores are plain dicts on app.state, so each is held here with its mark, which
# keeps its id from being reused; only the latest few are kept (a forgotten store sweeps at the floor).
_RECLAIM_MARKS: dict[int, tuple[dict[str, Any], int]] = {}
_RECLAIM_MARKS_KEPT = 16


def _reclaim_due(store: dict[str, Any]) -> bool:
    held = _RECLAIM_MARKS.get(id(store))
    mark = held[1] if held is not None and held[0] is store else _RECLAIM_FLOOR
    return len(store) >= mark


def _reclaim_done(store: dict[str, Any]) -> None:
    _RECLAIM_MARKS.pop(id(store), None)
    _RECLAIM_MARKS[id(store)] = (store, max(_RECLAIM_FLOOR, 2 * len(store)))
    while len(_RECLAIM_MARKS) > _RECLAIM_MARKS_KEPT:
        del _RECLAIM_MARKS[next(iter(_RECLAIM_MARKS))]


def _rate_counter_dead(key: str, entry: Any, now: float) -> bool:
    """Whether the next request for this key would build exactly this entry afresh, by the policy's own arithmetic.

    The renewal period is not kept with a call list, so it is judged against the longest period there is. A token
    bucket stamped later than `now` stays: a clock that stepped back would refill it from that stamp.
    """
    if not key.startswith(("rate-limit:", "rate-limit-by-key:")):
        return False  # the llm token limits keep their own shape in this store
    if isinstance(entry, TokenBucket):
        if entry.updated_at > now:
            return False
        elapsed = now - entry.updated_at
        return entry.tokens + elapsed * entry.capacity / entry.renewal_period >= entry.capacity
    if isinstance(entry, list) and all(isinstance(stamp, int | float) for stamp in entry):
        return not entry or max(entry) <= now - _MAX_RATE_WINDOW
    return False


def _quota_counter_dead(key: str, entry: Any, now: float) -> bool:
    """Whether the next request for this key would replace this entry, or build it again as it is.

    Only quota-by-key counters qualify: its windows come from first-period-start, so nothing but the entry's own
    window is lost. A plain quota keeps the anchor of its first call in the entry, which a fresh entry would move.
    """
    if not key.startswith("quota-by-key:") or not isinstance(entry, dict):
        return False
    start = entry.get("window_start")
    if start is None:
        # A quota that never renews: nothing counted is the entry a new call creates.
        return not int(entry.get("count") or 0) and not int(entry.get("bandwidth") or 0)
    period = entry.get("renewal_period")
    return isinstance(period, int) and period > 0 and start + period <= now


def _reclaim_rate_counters(store: dict[str, Any], now: float) -> None:
    """Drop the rate-limit counters nothing can read any more, once the store has grown.

    Called before a policy looks up its bucket, never while it holds one: a bucket dropped after it was fetched
    would be counted into and lost. Judged by the clock the lookups use, so a clock that only moves forward sees
    no difference from the entry being there.
    """
    if not _reclaim_due(store):
        return
    for key in [key for key, entry in store.items() if _rate_counter_dead(key, entry, now)]:
        del store[key]
    _reclaim_done(store)


def _reclaim_quota_counters(store: dict[str, Any], now: float) -> None:
    """Drop the quota-by-key counters whose window is over, once the store has grown. See _reclaim_rate_counters."""
    if not _reclaim_due(store):
        return
    for key in [key for key, entry in store.items() if _quota_counter_dead(key, entry, now)]:
        del store[key]
    _reclaim_done(store)


@dataclass(frozen=True)
class ThrottleRule:
    target_kind: str | None
    target_name: str | None
    target_id: str | None
    calls: int | None
    renewal_period: int
    bandwidth: int | None = None
    # The api an operation's limit is written in; another API may have an operation of the same name.
    api: ThrottleRule | None = None


@dataclass(frozen=True)
class RateLimit(PolicyNode):
    calls: int
    renewal_period: int
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_calls_header_name: str | None = None
    remaining_calls_variable_name: str | None = None
    total_calls_header_name: str | None = None
    rules: tuple[ThrottleRule, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("rate_limit_store")
        key = _subscription_throttle_key(req, "rate-limit")
        if not isinstance(store, dict):
            return None

        now = _policy_now(runtime)
        _reclaim_rate_counters(store, now)
        rules = self._applicable_rules(req)
        buckets: list[tuple[ThrottleRule, list[float] | TokenBucket, str]] = []
        for rule in rules:
            rule_key = _throttle_rule_key(key, rule)
            # rate-limit rules always carry a call count; only quota rules may omit it.
            rule_calls = rule.calls or 0
            bucket = _configured_rate_limit_bucket(store, rule_key, runtime, now, rule_calls, rule.renewal_period)
            _prune_rate_limit_bucket(bucket, now, rule.renewal_period)
            if len(bucket) >= rule_calls:
                remaining = max(0, rule_calls - len(bucket))
                return _rate_limit_response(
                    req,
                    runtime,
                    calls=rule_calls,
                    retry_after=_rate_limit_retry_after(bucket, now, rule.renewal_period),
                    remaining=remaining,
                    retry_after_header_name=self.retry_after_header_name,
                    retry_after_variable_name=self.retry_after_variable_name,
                    remaining_calls_header_name=self.remaining_calls_header_name,
                    remaining_calls_variable_name=self.remaining_calls_variable_name,
                    total_calls_header_name=self.total_calls_header_name,
                )
            buckets.append((rule, bucket, rule_key))

        for _, bucket, _ in buckets:
            bucket.append(now)
        root_bucket = buckets[0][1]
        remaining = max(0, self.calls - len(root_bucket))
        _publish_rate_counts(
            req,
            runtime,
            remaining=remaining,
            calls=self.calls,
            remaining_calls_header_name=self.remaining_calls_header_name,
            remaining_calls_variable_name=self.remaining_calls_variable_name,
            total_calls_header_name=self.total_calls_header_name,
        )
        _record_step(runtime, "rate-limit", {"count": len(root_bucket), "remaining": remaining})
        return None

    def _applicable_rules(self, req: PolicyRequest) -> tuple[ThrottleRule, ...]:
        root = ThrottleRule(None, None, None, self.calls, self.renewal_period)
        return (root, *(rule for rule in self.rules if _throttle_rule_matches(rule, req)))


@dataclass(frozen=True)
class Quota(PolicyNode):
    calls: int | None
    renewal_period: int
    bandwidth: int | None = None
    rules: tuple[ThrottleRule, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("quota_store")
        key = _subscription_throttle_key(req, "quota")
        # A quota is a product's, and a product is called with a subscription; no live call without one was seen.
        if not isinstance(store, dict) or not req.variables.get("subscription_id"):
            return None

        now = _policy_now(runtime)
        _reclaim_quota_counters(store, now)
        rules = self._applicable_rules(req)
        entries: list[tuple[ThrottleRule, dict[str, Any], int | None, str]] = []
        for rule in rules:
            rule_key = _throttle_rule_key(key, rule)
            entry, reset_at = _quota_window_state(
                store,
                rule_key,
                now=now,
                renewal_period=self.renewal_period if rule.target_kind is None else rule.renewal_period,
                first_period_start=None,
            )
            if _quota_limit_exceeded(entry, rule):
                return _quota_response(
                    now=now,
                    reset_at=reset_at,
                    bandwidth_exceeded=_quota_bandwidth_exceeded(entry, rule),
                )
            entries.append((rule, entry, reset_at, rule_key))

        for rule, entry, _, rule_key in entries:
            if rule.calls is not None:
                entry["count"] = int(entry.get("count") or 0) + 1
            if rule.bandwidth is not None:
                _queue_quota_finalization(req, runtime, rule, rule_key)
        _record_step(runtime, "quota", {"count": entries[0][1].get("count", 0)})
        return None

    def _applicable_rules(self, req: PolicyRequest) -> tuple[ThrottleRule, ...]:
        root = ThrottleRule(None, None, None, self.calls, self.renewal_period, self.bandwidth)
        return (root, *(rule for rule in self.rules if _throttle_rule_matches(rule, req)))


def _rate_period(value: str | None, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
    period = _validated_policy_int(value, req, runtime, name="rate-limit-by-key renewal-period", minimum=1)
    if period > _MAX_RATE_WINDOW:
        raise HTTPException(status_code=500, detail=f"rate-limit-by-key renewal-period must be <= {_MAX_RATE_WINDOW}")
    return period


def _rate_limit_bucket(store: dict[str, Any], key: str) -> list[float]:
    bucket = store.get(key)
    if not isinstance(bucket, list):
        bucket = []
        store[key] = bucket
    return bucket


def _configured_rate_limit_bucket(
    store: dict[str, Any], key: str, runtime: PolicyRuntime | None, now: float, calls: int, renewal_period: int
) -> list[float] | TokenBucket:
    if runtime and runtime.gateway_config and runtime.gateway_config.throttling.algorithm == "token-bucket":
        return token_bucket(store, key, now=now, calls=calls, renewal_period=renewal_period)
    return _rate_limit_bucket(store, key)


def _prune_rate_limit_bucket(bucket: list[float] | TokenBucket, now: float, renewal_period: int) -> None:
    if isinstance(bucket, TokenBucket):
        return
    threshold = now - renewal_period
    del bucket[: next((index for index, stamp in enumerate(bucket) if stamp > threshold), len(bucket))]


class _SharedCalls(list[float]):
    """The calls counted for one key, kept for the longest period any policy counts it over."""

    def __init__(self, stamps: Iterable[float] = ()):
        super().__init__(stamps)
        self.longest = 0
        self.latest = max(self, default=-math.inf)

    def extend(self, stamps: Iterable[float]) -> None:
        added = list(stamps)
        super().extend(added)
        self.latest = max([self.latest, *added])

    def spent(self, now: float) -> bool:
        """What `_rate_counter_dead` says of it, without a walk through every call."""
        return not self or self.latest <= now - _MAX_RATE_WINDOW


class _CallsInPeriod:
    """The part of a shared counter that falls in one policy's shorter period; a call counted here goes in both."""

    def __init__(self, shared: _SharedCalls, since: float):
        self.shared = shared
        self.start = bisect_right(shared, since)

    def __len__(self) -> int:
        return len(self.shared) - self.start

    def __getitem__(self, index: int) -> float:
        return self.shared[self.start + index]

    def extend(self, stamps: Iterable[float]) -> None:
        self.shared.extend(stamps)


def _keyed_rate_limit_bucket(
    store: dict[str, Any], counter_key: str, runtime: PolicyRuntime | None, now: float, calls: int, renewal_period: int
) -> _SharedCalls | _CallsInPeriod | TokenBucket:
    """The calls counted for a rate-limit-by-key key in this policy's period.

    A key has one counter wherever it is used, and policies may count it over different periods
    (https://learn.microsoft.com/en-us/azure/api-management/rate-limit-by-key-policy), so the
    shorter one must not throw away the calls the longer one still counts. A token bucket is its calls and
    period, so policies that give a key other numbers have a bucket each.
    """
    key = f"rate-limit-by-key:{counter_key}"
    held = store.get(key)
    own = f"rate-limit-by-key:{calls}/{renewal_period}:{counter_key}"
    if own in store or (
        isinstance(held, TokenBucket) and (held.capacity, held.renewal_period) != (calls, renewal_period)
    ):
        key = own
    bucket = _configured_rate_limit_bucket(store, key, runtime, now, calls, renewal_period)
    if isinstance(bucket, TokenBucket):
        return bucket
    # A counter that holds nothing live is begun again, as it would be had `_reclaim_rate_counters` dropped it.
    if not isinstance(bucket, _SharedCalls) or bucket.spent(now):
        bucket = store[key] = _SharedCalls(bucket)
    bucket.longest = max(bucket.longest, renewal_period)
    _prune_rate_limit_bucket(bucket, now, bucket.longest)
    return bucket if bucket.longest == renewal_period else _CallsInPeriod(bucket, now - renewal_period)


def _keyed_counter(bucket: _SharedCalls | _CallsInPeriod | TokenBucket, counter_key: str) -> str:
    """What a call is counted once in: the key's shared calls, or the token bucket for these numbers."""
    if isinstance(bucket, TokenBucket):
        return f"{bucket.capacity}/{bucket.renewal_period}:{counter_key}"
    return counter_key


def _rate_limit_retry_after(bucket: list[float] | _CallsInPeriod | TokenBucket, now: float, renewal_period: int) -> int:
    if isinstance(bucket, TokenBucket):
        return bucket.retry_after()
    if not bucket:
        return renewal_period
    earliest = bucket[0]
    return max(1, math.ceil((earliest + renewal_period) - now))


def _subscription_throttle_key(req: PolicyRequest, prefix: str) -> str:
    """The counter for a subscription-scoped throttle.

    Product, API and operation limits are applied independently
    (https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy),
    so the counter is keyed by the scope that authored the policy as well as by
    the subscription. Callers without a subscription share one counter: a live
    gateway refused the second such call to an operation limited to one (2026-12-05).
    """
    subscription_id = str(req.variables.get("subscription_id") or "")
    scope = str(req.variables.get("_policy_scope") or "")
    return f"{prefix}:{scope}:subscription:{subscription_id}"


def _throttle_rule_key(base_key: str, rule: ThrottleRule) -> str:
    if rule.target_kind is None:
        return base_key
    target = rule.target_id or rule.target_name or ""
    if rule.api is not None:
        base_key = _throttle_rule_key(base_key, rule.api)
    return f"{base_key}:{rule.target_kind}:{target}"


def _throttle_rule_matches(rule: ThrottleRule, req: PolicyRequest) -> bool:
    if rule.target_kind is None:
        return True
    if rule.api is not None and not _throttle_rule_matches(rule.api, req):
        return False
    if rule.target_id is not None:
        return str(req.variables.get(f"{rule.target_kind}_id") or "") == rule.target_id
    values = (
        req.variables.get(f"{rule.target_kind}_name"),
        req.variables.get(f"{rule.target_kind}_id"),
    )
    return rule.target_name in {str(value) for value in values if value is not None}


def _rate_limit_response(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    calls: int,
    retry_after: int,
    remaining: int,
    retry_after_header_name: str | None,
    retry_after_variable_name: str | None,
    remaining_calls_header_name: str | None,
    remaining_calls_variable_name: str | None,
    total_calls_header_name: str | None,
) -> ResponseSpec:
    if retry_after_variable_name:
        req.policy_variables[retry_after_variable_name] = retry_after
        _record_variable_write(runtime, retry_after_variable_name, retry_after, "rate-limit")
    if remaining_calls_variable_name:
        req.policy_variables[remaining_calls_variable_name] = remaining
        _record_variable_write(runtime, remaining_calls_variable_name, remaining, "rate-limit")
    headers = {
        "content-type": "application/json",
        (retry_after_header_name or "Retry-After").lower(): str(retry_after),
    }
    # A live gateway leaves the remaining-calls header off the 429 itself
    # (observed 2026-12-04); only allowed calls carry it.
    if remaining_calls_header_name:
        _pending_response_headers(req).pop(remaining_calls_header_name.lower(), None)
    if total_calls_header_name:
        headers[total_calls_header_name.lower()] = str(calls)
    req.variables["_policy_error_detail"] = "Rate limit is exceeded"  # LastError.Message has no retry time
    message = f"Rate limit is exceeded. Try again in {retry_after} seconds."
    return ResponseSpec(status_code=429, headers=headers, body=_json_throttle_body(429, message))


def _publish_rate_counts(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    remaining: int,
    calls: int,
    remaining_calls_header_name: str | None,
    remaining_calls_variable_name: str | None,
    total_calls_header_name: str | None,
) -> None:
    if remaining_calls_variable_name:
        req.policy_variables[remaining_calls_variable_name] = remaining
        _record_variable_write(runtime, remaining_calls_variable_name, remaining, "rate-limit")
    if remaining_calls_header_name:
        _queue_response_header(req, remaining_calls_header_name, remaining)
    if total_calls_header_name:
        _queue_response_header(req, total_calls_header_name, calls)


def _quota_limit_exceeded(entry: dict[str, Any], rule: ThrottleRule) -> bool:
    if rule.calls is not None and int(entry.get("count") or 0) >= rule.calls:
        return True
    return _quota_bandwidth_exceeded(entry, rule)


def _quota_bandwidth_exceeded(entry: dict[str, Any], rule: ThrottleRule) -> bool:
    return _bandwidth_spent(entry, rule.bandwidth)


def _bandwidth_spent(entry: dict[str, Any], kilobytes: int | None) -> bool:
    """Whether the bytes counted so far have reached a limit given in units of 1,024 bytes."""
    return kilobytes is not None and int(entry.get("bandwidth") or 0) >= kilobytes * 1024


def _timespan(total_seconds: int) -> str:
    """Seconds in .NET TimeSpan's default form: hh:mm:ss, prefixed by d. past a day.

    The Learn error table shows the replenish time as xx:xx:xx; APIM renders a
    .NET TimeSpan, which adds a day component once the interval passes 24 hours.
    """
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    clock = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{days}.{clock}" if days else clock


def _quota_response(*, now: float, reset_at: int | None, bandwidth_exceeded: bool) -> ResponseSpec:
    kind = "bandwidth" if bandwidth_exceeded else "call volume"
    message = f"Out of {kind} quota."
    headers = {"content-type": "application/json"}
    # A quota that never renews has no time to give (a live gateway, 2026-12-11).
    if reset_at is not None:
        retry_after = max(0, math.ceil(reset_at - now))
        message += f" Quota will be replenished in {_timespan(retry_after)}."
        headers["retry-after"] = str(retry_after)
    return ResponseSpec(status_code=403, headers=headers, body=_json_throttle_body(403, message))


# What a live gateway counted towards a bandwidth quota on 2026-12-11, worked out
# from the size at which the next call was refused
# (tests/fixtures/azure_batch1_2026-12-11.json). The gateway writes its own Date,
# and Connection and Transfer-Encoding were not counted.
_FORWARDED_BYTES = "_forwarded_request_bytes"
_UNCOUNTED_HEADERS = frozenset({"connection", "transfer-encoding", "content-length", "date"})
_DATE_HEADER_BYTES = len("Date: Fri, 11 Dec 2026 18:00:43 GMT\r\n")


def _header_bytes(name: str, value: str) -> int:
    return len(f"{name}: {value}\r\n".encode())


def note_forwarded_request(req: PolicyRequest, sent: httpx.Request) -> None:
    """Record the size of a request a backend answered: method, absolute URL, headers and body.

    The URL names the Host header sent, so an overridden Host counts in both places.
    """
    body = len(req.body)
    host = sent.headers.get("host", sent.url.netloc.decode("ascii"))
    size = len(sent.method) + len(f"{sent.url.scheme}://{host}") + len(sent.url.raw_path)
    size += sum(_header_bytes(k, v) for k, v in sent.headers.multi_items() if k.lower() not in _UNCOUNTED_HEADERS)
    if body or sent.method not in {"GET", "HEAD"}:
        size += _header_bytes("Content-Length", str(body))
    req.variables[_FORWARDED_BYTES] = size + (body + 2 if body else 0)


def forget_forwarded_request(req: PolicyRequest) -> None:
    """Start a new exchange: only a request some backend answered counts."""
    req.variables.pop(_FORWARDED_BYTES, None)


def _response_bytes(req: PolicyRequest) -> int:
    """The size of the response the caller gets: status, headers and body."""
    status = req.response_status_code or 200
    size = len(f"{status} {httpx.codes.get_reason_phrase(status)}\r\n") + _DATE_HEADER_BYTES
    headers = req.response_headers or {}
    # A live gateway sends no Content-Type with an empty body.
    uncounted = _UNCOUNTED_HEADERS if req.response_body else _UNCOUNTED_HEADERS | {"content-type"}
    size += sum(_header_bytes(k, str(v)) for k, v in headers.items() if k.lower() not in uncounted)
    return size + _header_bytes("Content-Length", str(len(req.response_body))) + len(req.response_body)


def _quota_bandwidth_bytes(req: PolicyRequest) -> int:
    """Bytes one call spends. A request no backend answered costs nothing; its response still counts."""
    return int(req.variables.get(_FORWARDED_BYTES) or 0) + _response_bytes(req)


def _queue_quota_finalization(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    rule: ThrottleRule,
    key: str,
) -> None:
    if runtime is None:
        return
    runtime.deferred_actions.append(
        QuotaDeferred(
            key=key,
            renewal_period=rule.renewal_period,
            bandwidth=rule.bandwidth or 0,
        )
    )


# quota-by-key counts its periods from here when it names no first-period-start, as documented and as a
# live gateway does: a 420-second period ended at a multiple of 420 seconds since year 1, not since 1970.
DEFAULT_FIRST_PERIOD_START = "0001-01-01T00:00:00Z"


def _quota_counter(store: dict[str, Any], counter_key: str, renewal_period: int, first_period_start: str) -> str:
    """Where the quota-by-key counter for this key and these periods is kept.

    Policies may count one key over different periods, such as an hourly and a daily quota for a caller.
    Each has windows of its own, so the second to use a key gets a counter beside the first: sharing one
    started it afresh at every policy, and neither quota was ever reached.
    """
    shared = f"quota-by-key:{counter_key}"
    own = f"quota-by-key:{renewal_period}@{first_period_start}:{counter_key}"
    held = store.get(shared)
    if own in store or not isinstance(held, dict):
        return own if own in store else shared
    anchor = _period_start(first_period_start) if renewal_period else None
    return shared if (held.get("renewal_period", 0), held.get("anchor")) == (renewal_period, anchor) else own


def _period_start(text: str) -> float:
    start = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return (start - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()


def _quota_window_state(
    store: dict[str, Any],
    key: str,
    *,
    now: float,
    renewal_period: int,
    first_period_start: str | None,
) -> tuple[dict[str, Any], int | None]:
    if renewal_period == 0:
        entry = store.get(key)
        if not isinstance(entry, dict):
            entry = {"window_start": None, "count": 0, "bandwidth": 0}
            store[key] = entry
        return entry, None

    if renewal_period < 0:
        raise HTTPException(status_code=500, detail="quota renewal-period must be >= 0")

    previous = store.get(key)
    if first_period_start is None:
        # The local subscription model has no creation timestamp. APIM anchors
        # quota windows to that timestamp; first observation is the deterministic
        # fallback until the model can carry the real subscription start.
        anchor = float(previous.get("anchor", now)) if isinstance(previous, dict) else now
    else:
        anchor = _period_start(first_period_start)

    if now < anchor:
        window_start = anchor
    else:
        window_index = int((now - anchor) // renewal_period)
        window_start = anchor + (window_index * renewal_period)

    entry = store.get(key)
    if not isinstance(previous, dict) or previous.get("window_start") != window_start:
        # The period is kept so a sweep can tell when the window is over; nothing reads it back.
        entry = {
            "window_start": window_start,
            "anchor": anchor,
            "renewal_period": renewal_period,
            "count": 0,
            "bandwidth": 0,
        }
        store[key] = entry
    else:
        entry = previous

    reset_at = int(window_start + renewal_period)
    return entry, reset_at


@dataclass(frozen=True)
class QuotaDeferred(DeferredPolicyAction):
    key: str
    renewal_period: int
    bandwidth: int

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return
        now = _policy_now(runtime)
        _reclaim_quota_counters(store, now)
        entry, _ = _quota_window_state(
            store,
            self.key,
            now=now,
            renewal_period=self.renewal_period,
            first_period_start=None,
        )
        entry["bandwidth"] = int(entry.get("bandwidth") or 0) + _quota_bandwidth_bytes(req)
        _record_step(
            runtime,
            "quota",
            {"deferred": True, "bandwidth": entry["bandwidth"], "key": self.key},
        )


@dataclass(frozen=True)
class RateLimitByKeyDeferred(DeferredPolicyAction):
    calls: str
    renewal_period: str
    counter_key: str
    increment_condition: str | None
    increment_count: str | None
    retry_after_header_name: str | None
    retry_after_variable_name: str | None
    remaining_calls_header_name: str | None
    remaining_calls_variable_name: str | None
    total_calls_header_name: str | None

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("rate_limit_store")
        if not isinstance(store, dict):
            return
        calls = _positive_policy_int(self.calls, req, runtime, name="rate-limit-by-key calls")
        renewal_period = _rate_period(self.renewal_period, req, runtime)
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        _reclaim_rate_counters(store, now)
        bucket = _keyed_rate_limit_bucket(store, counter_key, runtime, now, calls, renewal_period)
        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(
            self.increment_count, req, runtime, name="rate-limit-by-key increment-count"
        )
        # What remained before this call: the live gateway reported calls="2" as 2, 1, 0 over three calls.
        remaining = max(0, calls - len(bucket))
        counter = _keyed_counter(bucket, counter_key)
        claimed = _claim_quota_key_increment(req, counter, variable_name="_rate_limit_by_key_incremented")
        if should_increment and increment and claimed:
            bucket.extend([now] * increment)
        if self.remaining_calls_variable_name:
            req.policy_variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        if self.remaining_calls_header_name:
            _queue_response_header(req, self.remaining_calls_header_name, remaining)
        if self.total_calls_header_name:
            _queue_response_header(req, self.total_calls_header_name, calls)
        _record_step(
            runtime,
            "rate-limit-by-key",
            {
                "counter_key": counter_key,
                "deferred": True,
                "count": len(bucket),
                "remaining": remaining,
            },
        )


def _claim_quota_key_increment(
    req: PolicyRequest, counter_key: str, *, variable_name: str = "_quota_by_key_incremented"
) -> bool:
    """True the first time this request increments a quota-by-key counter.

    https://learn.microsoft.com/en-us/azure/api-management/quota-by-key-policy
    says a key shared by several policies is incremented only once per request.
    """
    claimed = req.__dict__.setdefault(variable_name, set())
    if counter_key in claimed:
        return False
    claimed.add(counter_key)
    return True


@dataclass(frozen=True)
class QuotaByKeyDeferred(DeferredPolicyAction):
    calls: int
    renewal_period: int
    counter_key: str
    increment_condition: str | None
    increment_count: str | None
    first_period_start: str
    bandwidth: int | None = None
    # The call was counted in inbound, by this policy or another with its key; only its bytes are left to count.
    already_counted: bool = False

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return
        renewal_period = self.renewal_period
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        _reclaim_quota_counters(store, now)
        counter = _quota_counter(store, counter_key, renewal_period, self.first_period_start)
        entry, _ = _quota_window_state(
            store,
            counter,
            now=now,
            renewal_period=renewal_period,
            first_period_start=self.first_period_start,
        )
        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(self.increment_count, req, runtime, name="quota-by-key increment-count")
        counts_call = self.calls > 0 and not self.already_counted and should_increment and increment
        if counts_call and _claim_quota_key_increment(req, counter):
            entry["count"] = int(entry.get("count") or 0) + increment
        if (
            self.bandwidth is not None
            and should_increment
            and _claim_quota_key_increment(req, counter, variable_name="_quota_by_key_bandwidth_incremented")
        ):
            entry["bandwidth"] = int(entry.get("bandwidth") or 0) + _quota_bandwidth_bytes(req)
        _record_step(
            runtime,
            "quota-by-key",
            {
                "counter_key": counter_key,
                "deferred": True,
                "count": int(entry.get("count") or 0),
                "bandwidth": int(entry.get("bandwidth") or 0),
            },
        )


@dataclass(frozen=True)
class RateLimitByKey(PolicyNode):
    calls: str
    renewal_period: str
    counter_key: str
    increment_condition: str | None = None
    increment_count: str | None = None
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_calls_header_name: str | None = None
    remaining_calls_variable_name: str | None = None
    total_calls_header_name: str | None = None

    def _defer(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """Queue the increment for after the response is known."""
        if runtime is None:
            return
        runtime.deferred_actions.append(
            RateLimitByKeyDeferred(
                calls=self.calls,
                renewal_period=self.renewal_period,
                counter_key=self.counter_key,
                increment_condition=self.increment_condition,
                increment_count=self.increment_count,
                retry_after_header_name=self.retry_after_header_name,
                retry_after_variable_name=self.retry_after_variable_name,
                remaining_calls_header_name=self.remaining_calls_header_name,
                remaining_calls_variable_name=self.remaining_calls_variable_name,
                total_calls_header_name=self.total_calls_header_name,
            )
        )

    def _publish_counts(self, req: PolicyRequest, runtime: PolicyRuntime | None, *, remaining: int, calls: int) -> None:
        """Expose the remaining and total call counts where they were asked for."""
        if self.remaining_calls_variable_name:
            req.policy_variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        if self.remaining_calls_header_name:
            _queue_response_header(req, self.remaining_calls_header_name, remaining)
        if self.total_calls_header_name:
            _queue_response_header(req, self.total_calls_header_name, calls)

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Count this call against a keyed bucket, or refuse it.

        When the increment depends on the response, the counting is deferred and
        this stage only checks whether the bucket is already full.
        """
        store = req.variables.get("rate_limit_store")
        if not isinstance(store, dict):
            return None
        calls = _positive_policy_int(self.calls, req, runtime, name="rate-limit-by-key calls")
        renewal_period = _rate_period(self.renewal_period, req, runtime)
        counter_key = render_policy_value(self.counter_key, req, runtime)

        now = _policy_now(runtime)
        _reclaim_rate_counters(store, now)
        bucket = _keyed_rate_limit_bucket(store, counter_key, runtime, now, calls, renewal_period)

        if _is_deferred_expression(self.increment_condition) or _is_deferred_expression(self.increment_count):
            # Counted after the response, so a live gateway let one more call in: calls="2" admitted a third.
            if len(bucket) > calls:
                return self._limit_response(
                    req,
                    runtime,
                    calls=calls,
                    retry_after=_rate_limit_retry_after(bucket, now, renewal_period),
                    remaining=0,
                )
            self._defer(req, runtime)
            _record_step(
                runtime,
                "rate-limit-by-key",
                {
                    "counter_key": counter_key,
                    "deferred": True,
                    "count": len(bucket),
                    "remaining": max(0, calls - len(bucket)),
                },
            )
            return None

        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(
            self.increment_count, req, runtime, name="rate-limit-by-key increment-count"
        )
        # Several policies with one key count a call once (a live gateway, 2026-12-11): after the first,
        # this call is already in the bucket.
        counter = _keyed_counter(bucket, counter_key)
        already = counter in req.__dict__.get("_rate_limit_by_key_incremented", set())
        would_exceed = should_increment and len(bucket) + (0 if already else increment) > calls
        counted = should_increment and increment and not would_exceed
        if counted and _claim_quota_key_increment(req, counter, variable_name="_rate_limit_by_key_incremented"):
            bucket.extend([now] * increment)

        remaining = max(0, calls - len(bucket))
        self._publish_counts(req, runtime, remaining=remaining, calls=calls)
        _record_step(
            runtime,
            "rate-limit-by-key",
            {"counter_key": counter_key, "count": len(bucket), "remaining": remaining},
        )
        if would_exceed:
            return self._limit_response(
                req,
                runtime,
                calls=calls,
                retry_after=_rate_limit_retry_after(bucket, now, renewal_period),
                remaining=remaining,
            )
        return None

    def _limit_response(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        calls: int,
        retry_after: int,
        remaining: int,
    ) -> ResponseSpec:
        header_name = self.retry_after_header_name or "Retry-After"
        if self.retry_after_variable_name:
            req.policy_variables[self.retry_after_variable_name] = retry_after
            _record_variable_write(runtime, self.retry_after_variable_name, retry_after, "rate-limit-by-key")
        if self.remaining_calls_variable_name:
            req.policy_variables[self.remaining_calls_variable_name] = remaining
            _record_variable_write(runtime, self.remaining_calls_variable_name, remaining, "rate-limit-by-key")
        headers = {"content-type": "application/json", header_name.lower(): str(retry_after)}
        # No remaining-calls header on the 429: see _rate_limit_response.
        if self.remaining_calls_header_name:
            _pending_response_headers(req).pop(self.remaining_calls_header_name.lower(), None)
        if self.total_calls_header_name:
            headers[self.total_calls_header_name.lower()] = str(calls)
        req.variables["_policy_error_detail"] = "Rate limit is exceeded"  # LastError.Message has no retry time
        message = f"Rate limit is exceeded. Try again in {retry_after} seconds."
        return ResponseSpec(status_code=429, headers=headers, body=_json_throttle_body(429, message))


@dataclass(frozen=True)
class QuotaByKey(PolicyNode):
    calls: int
    renewal_period: int
    counter_key: str
    increment_condition: str | None = None
    increment_count: str | None = None
    first_period_start: str | None = None
    bandwidth: int | None = None

    def _defer(self, req: PolicyRequest, runtime: PolicyRuntime | None, *, already_counted: bool) -> None:
        if self.bandwidth is not None:
            req.variables["_policy_response_buffering_required"] = True
        if runtime is not None:
            runtime.deferred_actions.append(
                QuotaByKeyDeferred(
                    calls=self.calls,
                    renewal_period=self.renewal_period,
                    counter_key=self.counter_key,
                    increment_condition=self.increment_condition,
                    increment_count=self.increment_count,
                    first_period_start=self.first_period_start or DEFAULT_FIRST_PERIOD_START,
                    bandwidth=self.bandwidth,
                    already_counted=already_counted,
                )
            )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        store = req.variables.get("quota_store")
        if not isinstance(store, dict):
            return None
        renewal_period = self.renewal_period
        counter_key = render_policy_value(self.counter_key, req, runtime)
        now = _policy_now(runtime)
        _reclaim_quota_counters(store, now)
        first_period_start = self.first_period_start or DEFAULT_FIRST_PERIOD_START
        if renewal_period and now < _period_start(first_period_start):
            # A live gateway counts and refuses nothing before the first period (2026-12-11).
            _record_step(runtime, "quota-by-key", {"counter_key": counter_key, "skipped": "before-first-period"})
            return None
        counter = _quota_counter(store, counter_key, renewal_period, first_period_start)
        entry, reset_at = _quota_window_state(
            store,
            counter,
            now=now,
            renewal_period=renewal_period,
            first_period_start=first_period_start,
        )
        current = int(entry.get("count") or 0)
        already_counted = counter in req.__dict__.get("_quota_by_key_incremented", set())
        if _bandwidth_spent(entry, self.bandwidth):
            return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=True)
        if _is_deferred_expression(self.increment_condition) or _is_deferred_expression(self.increment_count):
            return self._defer_count(
                req,
                runtime,
                counter_key=counter_key,
                current=current,
                already_counted=already_counted,
                now=now,
                reset_at=reset_at,
            )
        if not self._count_now(
            req, runtime, entry, counter_key=counter_key, counter=counter, already_counted=already_counted
        ):
            return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=False)
        if self.bandwidth is not None:
            self._defer(req, runtime, already_counted=counter in req.__dict__.get("_quota_by_key_incremented", set()))
        return None

    def _defer_count(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        counter_key: str,
        current: int,
        already_counted: bool,
        now: float,
        reset_at: Any,
    ) -> ResponseSpec | None:
        """Queue a count that waits for the response; refuse a call already at the limit."""
        if self.calls > 0 and current >= self.calls and not already_counted:
            return _quota_response(now=now, reset_at=reset_at, bandwidth_exceeded=False)
        self._defer(req, runtime, already_counted=already_counted)
        _record_step(runtime, "quota-by-key", {"counter_key": counter_key, "deferred": True, "count": current})
        return None

    def _count_now(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        entry: dict[str, Any],
        *,
        counter_key: str,
        counter: str,
        already_counted: bool,
    ) -> bool:
        """Count a call whose increment needs no response. False when it would pass the limit."""
        calls = self.calls
        current = int(entry.get("count") or 0)
        should_increment = _policy_bool(self.increment_condition, req, runtime, default=True)
        increment = _nonnegative_policy_int(self.increment_count, req, runtime, name="quota-by-key increment-count")
        would_exceed = calls > 0 and should_increment and not already_counted and current + increment > calls
        if (
            calls > 0
            and should_increment
            and increment
            and not would_exceed
            and _claim_quota_key_increment(req, counter)
        ):
            current += increment
            entry["count"] = current
        _record_step(runtime, "quota-by-key", {"counter_key": counter_key, "count": current})
        return not would_exceed


def _static_positive_int(
    el: Element,
    name: str,
    policy_name: str,
    *,
    required: bool = True,
    maximum: int | None = None,
) -> int | None:
    value = el.attrib.get(name)
    if value is None:
        if required:
            raise HTTPException(status_code=500, detail=f"{policy_name} requires {name}")
        return None
    if is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} does not allow policy expressions")
    try:
        number = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be an integer") from exc
    if number <= 0:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be > 0")
    if maximum is not None and number > maximum:
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} must be <= {maximum}")
    return number


def _static_period(
    el: Element,
    policy_name: str,
    *,
    minimum: int = 1,
    allow_zero: bool = False,
    maximum: int | None = None,
) -> int:
    value = el.attrib.get("renewal-period")
    if value is None:
        raise HTTPException(status_code=500, detail=f"{policy_name} requires renewal-period")
    if is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period does not allow policy expressions")
    try:
        period = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period must be an integer") from exc
    if (period == 0 and allow_zero) or period >= minimum:
        if maximum is None or period <= maximum:
            return period
    if maximum is not None:
        raise HTTPException(
            status_code=500, detail=f"{policy_name} renewal-period must be between {minimum} and {maximum}"
        )
    raise HTTPException(status_code=500, detail=f"{policy_name} renewal-period must be >= {minimum}")


def _throttle_target(
    el: Element,
    kind: str,
    policy_name: str,
    *,
    allow_bandwidth: bool,
) -> tuple[str | None, str | None]:
    allowed = {"name", "id", "calls", "renewal-period"}
    if allow_bandwidth:
        allowed.add("bandwidth")
    _reject_unknown_attributes(
        el,
        allowed,
        policy_name,
    )
    target_id = (el.attrib.get("id") or "").strip() or None
    target_name = (el.attrib.get("name") or "").strip() or None
    if target_id is None and target_name is None:
        raise HTTPException(status_code=500, detail=f"{policy_name} {kind} requires name or id")
    return target_name, target_id


def _rate_limit_nested_rules(el: Element) -> tuple[ThrottleRule, ...]:
    rules: list[ThrottleRule] = []
    for api in el:
        if api.tag != "api":
            raise HTTPException(status_code=500, detail=f"rate-limit unsupported child element: {api.tag}")
        api_name, api_id = _throttle_target(api, "api", "rate-limit", allow_bandwidth=False)
        api_calls = _static_positive_int(api, "calls", "rate-limit", maximum=None)
        api_period = _static_period(api, "rate-limit", maximum=_MAX_RATE_WINDOW)
        api_rule = ThrottleRule("api", api_name, api_id, api_calls or 0, api_period)
        rules.append(api_rule)
        for operation in api:
            if operation.tag != "operation":
                raise HTTPException(status_code=500, detail=f"rate-limit unsupported child element: {operation.tag}")
            operation_name, operation_id = _throttle_target(operation, "operation", "rate-limit", allow_bandwidth=False)
            operation_calls = _static_positive_int(operation, "calls", "rate-limit", maximum=None)
            operation_period = _static_period(operation, "rate-limit", maximum=_MAX_RATE_WINDOW)
            rules.append(
                ThrottleRule(
                    "operation", operation_name, operation_id, operation_calls or 0, operation_period, api=api_rule
                )
            )
    return tuple(rules)


def _parse_rate_limit(el: Element) -> RateLimit:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "renewal-period",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        },
        "rate-limit",
    )
    calls = _static_positive_int(el, "calls", "rate-limit") or 0
    renewal = _static_period(el, "rate-limit", maximum=_MAX_RATE_WINDOW)
    names = {
        name: _static_policy_name(el, name, "rate-limit")
        for name in (
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        )
    }
    return RateLimit(
        calls=calls,
        renewal_period=renewal,
        retry_after_header_name=names["retry-after-header-name"],
        retry_after_variable_name=names["retry-after-variable-name"],
        remaining_calls_header_name=names["remaining-calls-header-name"],
        remaining_calls_variable_name=names["remaining-calls-variable-name"],
        total_calls_header_name=names["total-calls-header-name"],
        rules=_rate_limit_nested_rules(el),
    )


def _quota_nested_rules(el: Element) -> tuple[ThrottleRule, ...]:
    rules: list[ThrottleRule] = []
    for api in el:
        if api.tag != "api":
            raise HTTPException(status_code=500, detail=f"quota unsupported child element: {api.tag}")
        api_name, api_id = _throttle_target(api, "api", "quota", allow_bandwidth=True)
        api_calls = _static_positive_int(api, "calls", "quota", required=False)
        api_bandwidth = _static_positive_int(api, "bandwidth", "quota", required=False)
        if api_calls is None and api_bandwidth is None:
            raise HTTPException(status_code=500, detail="quota api requires calls or bandwidth")
        api_period = _static_period(api, "quota", allow_zero=True)
        api_rule = ThrottleRule("api", api_name, api_id, api_calls, api_period, api_bandwidth)
        rules.append(api_rule)
        for operation in api:
            if operation.tag != "operation":
                raise HTTPException(status_code=500, detail=f"quota unsupported child element: {operation.tag}")
            operation_name, operation_id = _throttle_target(operation, "operation", "quota", allow_bandwidth=True)
            operation_calls = _static_positive_int(operation, "calls", "quota", required=False)
            operation_bandwidth = _static_positive_int(operation, "bandwidth", "quota", required=False)
            if operation_calls is None and operation_bandwidth is None:
                raise HTTPException(status_code=500, detail="quota operation requires calls or bandwidth")
            operation_period = _static_period(operation, "quota", allow_zero=True)
            rules.append(
                ThrottleRule(
                    "operation",
                    operation_name,
                    operation_id,
                    operation_calls,
                    operation_period,
                    operation_bandwidth,
                    api=api_rule,
                )
            )
    return tuple(rules)


def _parse_quota(el: Element) -> Quota:
    _reject_unknown_attributes(el, {"id", "calls", "bandwidth", "renewal-period"}, "quota")
    calls = _static_positive_int(el, "calls", "quota", required=False)
    bandwidth = _static_positive_int(el, "bandwidth", "quota", required=False)
    if calls is None and bandwidth is None:
        raise HTTPException(status_code=500, detail="quota requires calls or bandwidth")
    renewal = _static_period(el, "quota", allow_zero=True)
    return Quota(calls=calls, bandwidth=bandwidth, renewal_period=renewal, rules=_quota_nested_rules(el))


def _parse_rate_limit_by_key(el: Element) -> RateLimitByKey:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "renewal-period",
            "increment-condition",
            "increment-count",
            "counter-key",
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        },
        "rate-limit-by-key",
    )
    calls = (el.attrib.get("calls") or "").strip()
    renewal_period = (el.attrib.get("renewal-period") or "").strip()
    counter_key = (el.attrib.get("counter-key") or "").strip()
    if not calls:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires calls")
    if not renewal_period:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires renewal-period")
    if not counter_key:
        raise HTTPException(status_code=500, detail="rate-limit-by-key requires counter-key")
    if not is_apim_expression(calls):
        _static_positive_int(el, "calls", "rate-limit-by-key")
    if not is_apim_expression(renewal_period):
        _static_period(el, "rate-limit-by-key", maximum=_MAX_RATE_WINDOW)
    names = {
        name: _static_policy_name(el, name, "rate-limit-by-key")
        for name in (
            "retry-after-header-name",
            "retry-after-variable-name",
            "remaining-calls-header-name",
            "remaining-calls-variable-name",
            "total-calls-header-name",
        )
    }
    return RateLimitByKey(
        calls=calls,
        renewal_period=renewal_period,
        counter_key=counter_key,
        increment_condition=el.attrib.get("increment-condition"),
        increment_count=el.attrib.get("increment-count"),
        retry_after_header_name=names["retry-after-header-name"],
        retry_after_variable_name=names["retry-after-variable-name"],
        remaining_calls_header_name=names["remaining-calls-header-name"],
        remaining_calls_variable_name=names["remaining-calls-variable-name"],
        total_calls_header_name=names["total-calls-header-name"],
    )


def _parse_quota_by_key(el: Element) -> QuotaByKey:
    _reject_unknown_attributes(
        el,
        {
            "id",
            "calls",
            "bandwidth",
            "renewal-period",
            "increment-condition",
            "increment-count",
            "counter-key",
            "first-period-start",
        },
        "quota-by-key",
    )
    calls = (el.attrib.get("calls") or "").strip()
    bandwidth = (el.attrib.get("bandwidth") or "").strip()
    renewal_period = (el.attrib.get("renewal-period") or "").strip()
    counter_key = (el.attrib.get("counter-key") or "").strip()
    if not calls and not bandwidth:
        raise HTTPException(status_code=500, detail="quota-by-key requires calls or bandwidth")
    if not renewal_period:
        raise HTTPException(status_code=500, detail="quota-by-key requires renewal-period")
    if not counter_key:
        raise HTTPException(status_code=500, detail="quota-by-key requires counter-key")
    calls_value = _static_positive_int(el, "calls", "quota-by-key", required=False)
    bandwidth_value = _static_positive_int(el, "bandwidth", "quota-by-key", required=False)
    renewal_value = _static_period(el, "quota-by-key", allow_zero=True, minimum=300)
    first_period_start = el.attrib.get("first-period-start") or "0001-01-01T00:00:00Z"
    if first_period_start:
        try:
            datetime.strptime(first_period_start, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise HTTPException(status_code=500, detail="quota-by-key first-period-start must be UTC ISO-8601") from exc
    return QuotaByKey(
        calls=calls_value or 0,
        renewal_period=renewal_value,
        counter_key=counter_key,
        increment_condition=el.attrib.get("increment-condition"),
        increment_count=el.attrib.get("increment-count"),
        first_period_start=first_period_start,
        bandwidth=bandwidth_value,
    )


def _rate_limit_key(req: PolicyRequest) -> str | None:
    """Return the subscription counter key used by the subscription rate policy."""
    return _subscription_throttle_key(req, "rate-limit")
