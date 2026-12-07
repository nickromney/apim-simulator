from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig, RouteConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"path": "/api/x?a=1"}, "a=1"),
        ({"path": "/api/x", "query": {"b": "2"}}, "b=2"),
        ({"path": "/api/x?a=1", "query": {"b": "2"}}, "a=1&b=2"),
    ],
)
def test_replay_keeps_a_query_written_in_the_path(body: dict, expected: str) -> None:
    seen: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.query.decode())
        return httpx.Response(200)

    cfg = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        routes=[RouteConfig(name="r", path_prefix="/api", upstream_base_url="http://upstream")],
    )
    app = create_app(config=cfg, http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    with TestClient(app) as client:
        reply = client.post("/apim/management/replay", headers=OPERATOR, json=body)
    assert reply.json()["response"]["status_code"] == 200
    assert reply.json()["elapsed_ms"] >= 0
    assert seen == [expected]
