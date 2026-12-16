"""The gateway's port belongs to the user's APIs: what the simulator adds is under /apim/ or where Azure has it."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

HEALTH = "/status-0123456789abcdef"
BROWSER = {"Accept": "text/html"}
RECORDED = json.loads((Path(__file__).parent / "fixtures" / "azure_health_2026-12-15.json").read_text())["calls"]


def _client(*paths: str, template: str = "/") -> TestClient:
    apis = {
        f"api{index}": ApiConfig(
            name=path or "root",
            path=path,
            subscription_required=False,
            upstream_base_url="http://backend",
            operations={"get": OperationConfig(name="Get", method="GET", url_template=template)},
        )
        for index, path in enumerate(paths)
    }
    backend = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="from the backend")))
    cfg = GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True), apis=apis)
    return TestClient(create_app(config=cfg, http_client=backend))


@pytest.mark.parametrize("call", RECORDED, ids=lambda call: f"{call['method']} {call['path']}")
def test_a_gateway_with_no_api_at_the_root_answers_as_recorded(call: dict) -> None:
    with _client() as client:
        reply = client.request(call["method"], call["path"])
    if (call["method"], call["path"]) == ("GET", "/"):
        assert reply.status_code == 200, "the start page is the simulator's own"
        return
    assert (reply.status_code, reply.text) == (call["status"], call["body"])
    assert reply.headers["content-type"] == call["content_type"]


def test_the_simulators_own_health_address_answers_json() -> None:
    with _client() as client:
        assert client.get("/apim/health").json() == {"status": "healthy"}


@pytest.mark.parametrize("path", ["docs", "redoc", "openapi.json", ""])
def test_the_simulators_pages_do_not_hide_an_api(path: str) -> None:
    with _client(path) as client:
        assert client.get(f"/{path}", headers=BROWSER).text == "from the backend"
        requests = client.get("/apim/management/monitoring/requests", headers=OPERATOR).json()["items"]
    assert [item["path"] for item in requests] == [f"/{path}"], "the call is in the request list"


def test_the_start_page_is_served_when_no_api_has_a_get_at_the_root() -> None:
    with _client("", template="/orders") as client:
        assert "<h2>Open</h2>" in client.get("/", headers=BROWSER).text
        assert client.get("/orders").text == "from the backend"
        assert HEALTH in client.get("/").json()["gateway_endpoints"]


def test_the_simulators_own_pages_are_under_apim_and_are_not_listed_as_calls() -> None:
    with _client() as client:
        for path in ("/apim/docs", "/apim/redoc", "/apim/openapi.json", HEALTH, "/"):
            assert client.get(path).status_code == 200, path
        assert client.get("/docs").status_code == 404
        assert client.get("/apim/openapi.json").json()["openapi"]
        requests = client.get("/apim/management/monitoring/requests", headers=OPERATOR).json()["items"]
    assert [item["path"] for item in requests] == ["/docs"]
