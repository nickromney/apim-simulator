"""CORS, XML and JSON conversion, circuit breakers and pools, as a live APIM answered on 2026-12-08.

`fixtures/azure_gateway_2026-12-08.json` holds each operation's policy and the
calls made to it. The backend answered 400 to everything, and one failure opened
each circuit breaker.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import ApiConfig, BackendConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

pytestmark = [pytest.mark.contract("BACKEND-POOL"), pytest.mark.contract("POLICY-XML-JSON")]

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_gateway_2026-12-08.json").read_text())
COMPARED = {
    "access-control-allow-origin",
    "access-control-allow-methods",
    "access-control-allow-headers",
    "access-control-allow-credentials",
    "access-control-max-age",
    "vary",
    "set-cookie",
    "x-out",
}
BREAKER = {
    "rules": [
        {
            "name": "r",
            "failureCondition": {
                "count": 1,
                "interval": "PT1M",
                "statusCodeRanges": [{"min": 400, "max": 499}],
            },
            "tripDuration": "PT1M",
        }
    ]
}
_HTTP_DATE = re.compile(r"\w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d GMT")


def _config() -> GatewayConfig:
    url = "https://backend.example.invalid"
    members = {name: BackendConfig.model_validate({"url": url, "circuitBreaker": BREAKER}) for name in ("b1", "b2")}
    return GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        backends={
            **members,
            "simcap-g1": BackendConfig(url=url),
            "simcap-g2": BackendConfig(url=url),
            "solo": BackendConfig.model_validate({"url": url, "circuitBreaker": BREAKER}),
            "pool": BackendConfig.model_validate(
                {"type": "pool", "pool": {"services": [{"backend_id": "b1"}, {"backend_id": "b2"}]}}
            ),
            "aff": BackendConfig.model_validate(
                {
                    "type": "pool",
                    "pool": {
                        "services": [{"backend_id": "simcap-g1"}, {"backend_id": "simcap-g2"}],
                        "sessionAffinity": {"sessionId": {"source": "Cookie", "name": "SessionId"}},
                    },
                }
            ),
        },
        apis={
            "capture": ApiConfig(
                name="capture",
                path="capture",
                upstream_base_url=url,
                subscription_required=False,
                operations={
                    name: OperationConfig(
                        name=name, method="POST", url_template=f"/{name}", policies_xml=operation["xml"]
                    )
                    for name, operation in CAPTURE["operations"].items()
                    if "refusal" not in operation
                },
            )
        },
    )


def _replay(operation: str) -> list[tuple[dict, httpx.Response]]:
    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="backend")

    http = httpx.AsyncClient(transport=httpx.MockTransport(backend))
    out = []
    with TestClient(create_app(config=_config(), http_client=http)) as client:
        for call in CAPTURE["calls"]:
            if call["operation"] == operation:
                path = f"/capture/{operation}"
                # Each call stands alone: cookies from the last one are not sent.
                client.cookies.clear()
                out.append(
                    (call, client.request(call["method"], path, headers=call["headers"], content=call["body"] or b""))
                )
    return out


def _undated(text: str) -> str:
    return _HTTP_DATE.sub("<date>", text)


def _answer(status: int, headers: dict[str, str], body: str) -> dict:
    if body.startswith("{") and '"Source"' in body:
        body = json.loads(body)
    elif body.startswith('{ "statusCode"'):
        body = json.loads(body)
    kept = {name: value for name, value in headers.items() if name in COMPARED}
    if "retry-after" in headers:
        kept["retry-after"] = _undated(headers["retry-after"])
    return json.loads(_undated(json.dumps({"status": status, "headers": kept, "body": body})))


@pytest.mark.parametrize("operation", sorted({call["operation"] for call in CAPTURE["calls"]}))
def test_a_call_is_answered_as_azure_answered_it(operation: str) -> None:
    for call, got in _replay(operation):
        expected = _answer(call["status"], call["response_headers"], call["response_body"])
        assert _answer(got.status_code, dict(got.headers), got.text) == expected, call
        if "content-type" in call["response_headers"]:
            assert got.headers["content-type"] == call["response_headers"]["content-type"]


def test_credentials_from_any_origin_are_refused_when_saved() -> None:
    operation = CAPTURE["operations"]["cors-starcred"]
    with TestClient(create_app(config=_config())) as client:
        path = "/apim/management/policies/operation/capture:pool"
        saved = client.put(path, headers=OPERATOR, json={"xml": operation["xml"]})
    assert saved.status_code == 400
    assert saved.json()["detail"] == operation["refusal"]


def test_a_session_cookie_returns_a_caller_to_the_same_member() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    with TestClient(create_app(config=_config(), http_client=http), base_url="https://testserver") as client:
        assert "set-cookie" in client.post("/capture/aff").headers
        assert ["set-cookie" in client.post("/capture/aff").headers for _ in range(3)] == [False, False, False]


def test_a_session_cookie_is_added_to_those_the_backend_sets() -> None:
    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")])

    http = httpx.AsyncClient(transport=httpx.MockTransport(backend))
    with TestClient(create_app(config=_config(), http_client=http)) as client:
        cookies = client.post("/capture/aff").headers.get_list("set-cookie")
    assert cookies == ["a=1", "b=2", "SessionId=c2ltY2FwLWcx; path=/capture; secure; httponly"]
