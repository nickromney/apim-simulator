"""Properties of rate-limit and quota.

Each test names the commit that fixed the bug it generalises. The models here
count calls the way the policy references describe, not the way the gateway
stores them.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.config import (
    ApiConfig,
    GatewayConfig,
    OperationConfig,
    ProductConfig,
    Subscription,
    SubscriptionConfig,
    SubscriptionKeyPair,
)
from app.main import create_app
from app.policy import PolicyRequest, PolicyRuntime, apply_inbound, parse_policies_xml

_SLOW = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def _doc(inbound: str) -> Any:
    return parse_policies_xml(f"<policies><inbound>{inbound}</inbound><backend /><outbound /><on-error /></policies>")


def _request(variables: dict[str, Any]) -> PolicyRequest:
    return PolicyRequest(method="GET", path="/api/items", query={}, headers={}, variables=variables)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def runtime(self) -> PolicyRuntime:
        return PolicyRuntime(clock=lambda: self.now)


# Whole seconds between arrivals, so a call can land exactly on a window's edge.
_GAPS = st.lists(st.integers(0, 40), min_size=1, max_size=30)
# Callers without a subscription share one counter, as a live gateway showed (2026-12-05).
_SUBSCRIBERS = st.sampled_from(["sub-1", "sub-2", ""])


# --- 167e89d: rate-limit was not a sliding window per subscription --------------------


@settings(max_examples=300)
@given(
    st.integers(1, 4),
    st.integers(1, 20),
    st.lists(st.tuples(st.integers(0, 8), _SUBSCRIBERS), min_size=1, max_size=30),
)
def test_rate_limit_allows_a_call_exactly_when_fewer_than_the_limit_were_allowed_in_the_last_period(
    calls: int, period: int, arrivals: list[tuple[int, str]]
) -> None:
    policy = _doc(
        f'<rate-limit calls="{calls}" renewal-period="{period}" remaining-calls-header-name="X-Remaining" '
        'total-calls-header-name="X-Total" />'
    )
    clock, store = _Clock(), {}
    allowed: dict[str, list[float]] = {"sub-1": [], "sub-2": [], "": []}

    for gap, subscriber in arrivals:
        clock.now += gap
        recent = [moment for moment in allowed[subscriber] if moment > clock.now - period]
        request = _request({"subscription_id": subscriber, "rate_limit_store": store})

        refusal = apply_inbound([policy], request, clock.runtime())

        if len(recent) < calls:
            assert refusal is None
            allowed[subscriber].append(clock.now)
        else:
            assert refusal is not None and refusal.status_code == 429
            wait = int(refusal.headers["retry-after"])
            assert set(refusal.headers) == {"content-type", "retry-after", "x-total"}
            assert 1 <= wait <= period
            assert recent[0] + period <= clock.now + wait < recent[0] + period + 1
            assert json.loads(refusal.body) == {
                "statusCode": 429,
                "message": f"Rate limit is exceeded. Try again in {wait} seconds.",
            }


@given(st.integers(1, 3), _GAPS)
def test_quota_never_refuses_a_caller_with_no_subscription(calls: int, gaps: list[int]) -> None:
    policies = [_doc(f'<quota calls="{calls}" renewal-period="300" />')]
    clock, stores = _Clock(), {"rate_limit_store": {}, "quota_store": {}}

    for gap in gaps:
        clock.now += gap
        assert apply_inbound(policies, _request({"subscription_id": "", **stores}), clock.runtime()) is None


# --- 167e89d: quota windows were anchored to the subscription start, not to first use -


@given(st.integers(1, 4), st.sampled_from([1, 30, 300]), st.lists(st.integers(0, 400), min_size=1, max_size=30))
def test_quota_counts_calls_in_fixed_windows_that_start_at_first_use(calls: int, period: int, gaps: list[int]) -> None:
    policy = _doc(f'<quota calls="{calls}" renewal-period="{period}" />')
    clock, store = _Clock(), {}
    first_use: float | None = None
    counts: dict[int, int] = {}

    for gap in gaps:
        clock.now += gap
        first_use = clock.now if first_use is None else first_use
        window = int((clock.now - first_use) // period)

        refusal = apply_inbound([policy], _request({"subscription_id": "sub-1", "quota_store": store}), clock.runtime())

        if counts.get(window, 0) < calls:
            assert refusal is None
            counts[window] = counts.get(window, 0) + 1
        else:
            assert refusal is not None and refusal.status_code == 403
            assert int(refusal.headers["retry-after"]) == first_use + (window + 1) * period - clock.now
            assert json.loads(refusal.body)["message"].startswith("Out of call volume quota.")


@given(st.lists(st.integers(0, 400), min_size=1, max_size=20))
def test_a_quota_with_no_renewal_period_never_replenishes(gaps: list[int]) -> None:
    policy = _doc('<quota calls="2" renewal-period="0" />')
    clock, store = _Clock(), {}

    outcomes = []
    for gap in gaps:
        clock.now += gap * 1000
        outcomes.append(
            apply_inbound([policy], _request({"subscription_id": "sub-1", "quota_store": store}), clock.runtime())
            is None
        )

    assert outcomes == [index < 2 for index in range(len(gaps))]


# --- 167e89d: policies sharing a counter-key counted one request several times --------


@given(st.integers(1, 3), st.integers(1, 4), st.integers(1, 6))
def test_policies_sharing_a_quota_key_count_each_request_once(limit: int, copies: int, requests: int) -> None:
    # All in one section: a second document without <base /> would replace the first.
    policy = _doc(f'<quota-by-key calls="{limit}" renewal-period="300" counter-key="shared" />' * copies)
    clock, store = _Clock(), {}

    allowed = [
        apply_inbound([policy], _request({"quota_store": store}), clock.runtime()) is None for _ in range(requests)
    ]

    assert allowed == [index < limit for index in range(requests)]
    assert store["quota-by-key:shared"]["count"] == min(requests, limit)


# --- 167e89d: product and API limits shared one counter per subscription --------------
# --- 87d0363: a 429 carried the remaining-calls header an outer limit had queued ------


def _throttled_gateway(product_limit: int | None, api_limits: dict[str, int]) -> TestClient:
    def wrap(limit: int | None) -> str | None:
        if limit is None:
            return None
        return (
            f'<policies><inbound><base /><rate-limit calls="{limit}" renewal-period="60" remaining-calls-header-name="X-Remaining" /></inbound>'
            "<backend><base /></backend><outbound><base /></outbound></policies>"
        )

    subscription = Subscription(
        id="s1", name="s1", keys=SubscriptionKeyPair(primary="k1", secondary="k2"), products=["p"]
    )
    config = GatewayConfig(
        allow_anonymous=True,
        products={"p": ProductConfig(name="p", require_subscription=True, policies_xml=wrap(product_limit))},
        subscription=SubscriptionConfig(required=True, subscriptions={"s1": subscription}),
        apis={
            api_id: ApiConfig(
                name=api_id,
                path=api_id,
                upstream_base_url="http://backend.test",
                products=["p"],
                policies_xml=wrap(limit),
                operations={"op": OperationConfig(name="op", method="GET", url_template="/x")},
            )
            for api_id, limit in api_limits.items()
        },
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=transport)))


@_SLOW
@given(
    st.one_of(st.none(), st.integers(1, 6)),
    st.fixed_dictionaries({"a": st.integers(1, 4), "b": st.integers(1, 4)}),
    st.lists(st.sampled_from(["a", "b"]), min_size=1, max_size=12),
)
def test_each_scope_counts_the_calls_that_reach_it_and_no_others(
    product_limit: int | None, api_limits: dict[str, int], calls: list[str]
) -> None:
    product_count = 0
    api_counts = {"a": 0, "b": 0}
    expected = []
    for api in calls:
        # The product's limit runs first (the API policy starts with <base />); a
        # call it refuses never reaches the API's counter.
        if product_limit is not None and product_count >= product_limit:
            expected.append(429)
            continue
        product_count += 1
        if api_counts[api] >= api_limits[api]:
            expected.append(429)
            continue
        api_counts[api] += 1
        expected.append(200)

    with _throttled_gateway(product_limit, api_limits) as client:
        responses = [client.get(f"/{api}/x", headers={"Ocp-Apim-Subscription-Key": "k1"}) for api in calls]

    assert [response.status_code for response in responses] == expected
    # Only a call that was let through says how many are left.
    assert ["x-remaining" in response.headers for response in responses] == [status == 200 for status in expected]
