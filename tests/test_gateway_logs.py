"""Rows named as ApiManagementGatewayLogs, and the analytics and metrics computed from them."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app import gateway_logs
from app.config import (
    ApiConfig,
    GatewayConfig,
    OperationConfig,
    ProductConfig,
    Subscription,
    SubscriptionConfig,
    SubscriptionKeyPair,
)
from app.control_plane import ControlPlaneConfig
from app.local_monitoring import MonitoringStore
from app.main import create_app

BASE = "/apim/management/monitoring"
KEY = {"Ocp-Apim-Subscription-Key": "key-1"}
RATE_LIMITED = (
    "<policies><inbound><rate-limit-by-key calls='1' renewal-period='60' counter-key='a' /></inbound></policies>"
)
CACHED = (
    "<policies><inbound><cache-lookup vary-by-developer='false' vary-by-developer-groups='false' /></inbound>"
    "<outbound><cache-store duration='60' /></outbound></policies>"
)
OVERWRITES = "<policies><inbound><set-variable name='product_id' value='forged' /></inbound></policies>"


def _config() -> GatewayConfig:
    def operation(name: str, policy: str | None = None) -> OperationConfig:
        return OperationConfig(name=name.title(), method="GET", url_template=f"/{name}", policies_xml=policy)

    return GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        products={"gold": ProductConfig(name="Gold")},
        subscription=SubscriptionConfig(
            subscriptions={
                "s1": Subscription(
                    id="s1",
                    name="Team one",
                    keys=SubscriptionKeyPair(primary="key-1", secondary="key-2"),
                    products=["gold"],
                )
            }
        ),
        apis={
            "shop": ApiConfig(
                name="Shop",
                path="shop",
                upstream_base_url="http://backend.test",
                products=["gold"],
                operations={
                    "list": operation("list", OVERWRITES),
                    "limited": operation("limited", RATE_LIMITED),
                    "cached": operation("cached", CACHED),
                    "down": operation("down"),
                },
            )
        },
    )


def _backend(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/down"):
        raise httpx.ConnectError("refused")
    return httpx.Response(200, json={"ok": True})


@pytest.fixture
def client():
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(_backend))
    with TestClient(create_app(config=_config(), http_client=upstream)) as test_client:
        yield test_client


def _logs(client: TestClient, **params: Any) -> dict[str, Any]:
    return client.get(f"{BASE}/gateway-logs", headers=OPERATOR, params=params).json()


@pytest.mark.parametrize("page", ["gateway-logs", "analytics", "metric-series"])
def test_monitoring_pages_need_a_management_token(client: TestClient, page: str) -> None:
    assert client.get(f"{BASE}/{page}").status_code == 401
    assert client.get(f"{BASE}/{page}?timespan=59", headers=OPERATOR).status_code == 422
    assert client.get(f"{BASE}/{page}?timespan=86401", headers=OPERATOR).status_code == 422


def test_a_call_is_logged_under_azures_column_names(client: TestClient) -> None:
    assert client.get("/shop/list", headers={**KEY, "x-correlation-id": "c-1"}).status_code == 200
    row = _logs(client)["items"][0]
    expected = {
        "CorrelationId": "c-1",
        "Method": "GET",
        "ResponseCode": 200,
        "IsRequestSuccess": True,
        "ApiId": "shop",
        "OperationId": "list",
        "ProductId": "gold",  # not what the policy set in a variable of the same name
        "ApimSubscriptionId": "s1",
        "BackendUrl": "http://backend.test/list",
        "BackendMethod": "GET",
        "BackendResponseCode": 200,
        "Cache": "none",
        "LastErrorReason": None,
    }
    assert {name: row[name] for name in expected} == expected
    assert row["TotalTime"] >= row["BackendTime"] >= 0
    assert row["CallerIpAddress"]


def test_a_query_string_is_never_logged(client: TestClient) -> None:
    client.get("/shop/list?subscription-key=key-1&sig=secret")
    client.get("/shop/list?sig=secret", headers=KEY)
    response = client.get(f"{BASE}/gateway-logs", headers=OPERATOR)
    assert len(response.json()["items"]) == 2
    assert "key-1" not in response.text
    assert "secret" not in response.text


@pytest.mark.parametrize(
    ("path", "headers", "status", "error"),
    [
        ("/shop/list", {}, 401, ("shop", "authorization", "SubscriptionKeyNotFound")),
        ("/shop/list", {"Ocp-Apim-Subscription-Key": "no"}, 401, ("shop", "authorization", "SubscriptionKeyInvalid")),
        ("/shop/nothing", KEY, 404, ("shop", "configuration", "OperationNotFound")),
        ("/nowhere", {}, 404, (None, "configuration", "OperationNotFound")),
        ("/shop/down", KEY, 500, ("shop", "request-forwarder", "BackendConnectionFailure")),
    ],
)
def test_a_refusal_is_logged_with_azures_last_error(client, path, headers, status, error) -> None:
    assert client.get(path, headers=headers).status_code == status
    row = _logs(client)["items"][0]
    assert (row["ApiId"], row["LastErrorSource"], row["LastErrorReason"]) == error
    assert row["BackendResponseCode"] is None


def test_a_policy_refusal_is_logged_with_its_reason_and_no_backend(client: TestClient) -> None:
    assert [client.get("/shop/limited", headers=KEY).status_code for _ in range(2)] == [200, 429]
    refused, allowed = _logs(client)["items"]
    assert (refused["LastErrorSource"], refused["LastErrorReason"]) == ("rate-limit-by-key", "RateLimitExceeded")
    assert refused["BackendUrl"] is None and refused["BackendTime"] is None
    assert allowed["LastErrorReason"] is None


def test_the_cache_policy_is_logged_as_a_miss_then_a_hit(client: TestClient) -> None:
    for _ in range(2):
        client.get("/shop/cached", headers=KEY)
    assert [row["Cache"] for row in _logs(client)["items"]] == ["hit", "miss"]


def test_logs_are_newest_first_and_say_how_many_there_are(client: TestClient) -> None:
    for path in ("list", "cached", "nothing"):
        client.get(f"/shop/{path}", headers=KEY)
    logs = _logs(client, limit=2)
    assert [row["Url"].rsplit("/", 1)[1] for row in logs["items"]] == ["nothing", "cached"]
    assert (logs["total"], logs["truncated"]) == (3, False)


def test_analytics_groups_calls_and_names_what_made_them(client: TestClient) -> None:
    client.get("/shop/list", headers=KEY)
    client.get("/shop/list", headers=KEY)
    client.get("/shop/list")
    client.get("/shop/down", headers=KEY)
    client.get("/nowhere")
    body = client.get(f"{BASE}/analytics", headers=OPERATOR).json()

    def counts(record: dict[str, Any]) -> list[int]:
        return [record[f"callCount{name}"] for name in ("Total", "Success", "Blocked", "Failed", "Other")]

    assert counts(body["totals"]) == [5, 2, 1, 1, 1]
    assert sum(point["callCountTotal"] for point in body["timeline"]) == 5
    assert [(item["id"], item["name"], *counts(item)) for item in body["apis"]] == [
        ("shop", "Shop", 4, 2, 1, 1, 0),
        (None, None, 1, 0, 0, 0, 1),
    ]
    assert [(item["api_name"], item["name"], item["callCountTotal"]) for item in body["operations"]] == [
        ("Shop", "List", 3),
        ("Shop", "Down", 1),
        (None, None, 1),
    ]
    assert [(item["name"], item["callCountTotal"]) for item in body["products"]] == [("Gold", 3), (None, 2)]
    assert [(item["name"], item["callCountTotal"]) for item in body["subscriptions"]] == [("Team one", 3), (None, 2)]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "success"),
        (301, "success"),
        (302, "other"),
        (304, "success"),
        (307, "success"),
        (400, "failed"),
        (401, "blocked"),
        (403, "blocked"),
        (404, "other"),
        (429, "blocked"),
        (500, "failed"),
        (599, "failed"),
    ],
)
def test_outcomes_follow_azures_reports(status: int, expected: str) -> None:
    assert gateway_logs.outcome(status) == expected


def _row(**columns: Any) -> gateway_logs.Row:
    defaults = {"Region": "local", "Url": "http://h/x", "ApiId": "a", "ResponseCode": 200, "BackendResponseCode": None}
    return {**defaults, "LastErrorReason": None, "TotalTime": 10.0, "BackendTime": None, **columns}


def _series(rows, **options) -> dict[str, Any]:
    chosen = {"metric": "Requests", "aggregation": "Total", "split_by": None, "now": 630.0, "timespan": 120}
    return gateway_logs.metric_series(rows, **{**chosen, **options})


def test_requests_are_counted_in_each_minute_with_zero_where_there_were_none() -> None:
    result = _series([(485.0, _row()), (600.0, _row()), (629.0, _row()), (100.0, _row())])
    assert result["timestamps"] == [f"1970-01-01T00:{minute}:00+00:00" for minute in ("08", "09", "10")]
    assert result["series"] == [{"name": "Requests", "summary": 3.0, "values": [1.0, 0, 2.0]}]


def test_a_duration_has_no_value_where_there_were_no_calls() -> None:
    rows = [(600.0, _row(TotalTime=10.0)), (601.0, _row(TotalTime=30.0))]
    by_aggregation = {
        name: _series(rows, metric="Duration", aggregation=name)["series"][0]["values"]
        for name in ("Average", "Minimum", "Maximum")
    }
    assert by_aggregation == {"Average": [None, None, 20], "Minimum": [None, None, 10], "Maximum": [None, None, 30]}
    # Calls that never reached a backend have no backend duration.
    assert _series(rows, metric="BackendDuration", aggregation="Average")["series"][0]["values"] == [None] * 3


def test_a_split_keeps_the_busiest_values_and_adds_up_the_rest() -> None:
    rows = [(600.0, _row(ApiId=f"api-{index}")) for index in range(7) for _ in range(10 - index)]
    series = _series(rows, split_by="ApiId")["series"]
    assert [(item["name"], item["summary"]) for item in series] == [
        ("api-0", 10),
        ("api-1", 9),
        ("api-2", 8),
        ("api-3", 7),
        ("api-4", 6),
        ("Other", 9),
    ]


@pytest.mark.parametrize(
    ("dimension", "expected"),
    [
        ("ApiId", "a"),
        ("GatewayResponseCode", "503"),
        ("GatewayResponseCodeCategory", "5xx"),
        ("BackendResponseCode", "404"),
        ("BackendResponseCodeCategory", "4xx"),
        ("LastErrorReason", "None"),
        ("Location", "local"),
        ("Hostname", "h"),
    ],
)
def test_every_dimension_azure_offers_for_requests_can_split_them(dimension: str, expected: str) -> None:
    rows = [(600.0, _row(ResponseCode=503, BackendResponseCode=404))]
    assert [item["name"] for item in _series(rows, split_by=dimension)["series"]] == [expected]


@pytest.mark.parametrize(
    "query",
    [
        "metric=Requests&aggregation=Average",
        "metric=Duration&aggregation=Total",
        "metric=Duration&aggregation=Average&split_by=GatewayResponseCode",
    ],
)
def test_a_combination_azure_does_not_offer_is_refused(client: TestClient, query: str) -> None:
    response = client.get(f"{BASE}/metric-series?{query}", headers=OPERATOR)
    assert response.status_code == 400
    assert " can be split by: " in response.text or " supports these aggregations: " in response.text


def test_the_store_says_when_calls_in_the_range_have_been_dropped() -> None:
    store = MonitoringStore()
    assert store.logs_since(0) == ([], False)
    store.gateway_logs.append((100.0, _row()))
    store.total_requests = 1
    assert store.logs_since(50)[1] is False
    store.total_requests = 2
    assert store.logs_since(50)[1] is True
    # Whatever was dropped is older than this range.
    assert store.logs_since(100)[1] is False


def test_a_reset_empties_the_logs(client: TestClient) -> None:
    client.get("/nowhere")
    assert _logs(client)["total"] == 1
    assert client.post("/apim/management/reset", headers=OPERATOR).status_code == 200
    assert _logs(client)["total"] == 0
