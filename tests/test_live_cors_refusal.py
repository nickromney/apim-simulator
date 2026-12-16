"""What a live APIM answers a browser whose subscription key it refuses.

Recorded on 2026-12-16 in `azure_cors_refusal_2026-12-16.json`. A `cors` policy at the top of the
inbound section was applied before the key was checked, wherever it stood among the other policies.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app

AZURE = json.loads((Path(__file__).parent / "fixtures" / "azure_cors_refusal_2026-12-16.json").read_text())


def _config(inbound: str, *, as_route: bool = False) -> GatewayConfig:
    xml = f"<policies><inbound><base />{inbound}</inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
    shared = {"upstream_base_url": "http://192.0.2.1", "policies_xml": xml}
    if as_route:
        route = {"name": "r", "path_prefix": "/demo", "subscription_required": True, **shared}
        return GatewayConfig.model_validate({"allow_anonymous": True, "routes": [route]})
    operation = {"name": "x", "method": "GET", "url_template": "/x"}
    api = {"name": "demo", "path": "demo", "subscription_required": True, "operations": {"x": operation}, **shared}
    return GatewayConfig.model_validate({"allow_anonymous": True, "apis": {"demo": api}})


@pytest.mark.parametrize(
    "call",
    AZURE["calls"],
    ids=lambda call: f"{call['policy']}-{call['origin'] or 'no origin'}-{call['key'] or 'no key'}",
)
def test_a_refused_key_is_answered_as_recorded(call: dict) -> None:
    sent = {"Origin": call["origin"], "Ocp-Apim-Subscription-Key": call["key"]}
    with TestClient(create_app(config=_config(AZURE["policies"][call["policy"]]))) as client:
        reply = client.get("/demo/x", headers={name: value for name, value in sent.items() if value})
    assert (reply.status_code, reply.text) == (call["status"], call["body"])
    assert {k: v for k, v in reply.headers.items() if k.startswith("access-control")} == call["access_control"]
    assert ("www-authenticate" in reply.headers) == (call["status"] == 401)


@pytest.mark.parametrize(
    ("origin", "status"), [("https://allowed.example.test", 401), ("https://other.example.test", 200)]
)
def test_a_route_without_an_api_answers_the_same_way(origin: str, status: int) -> None:
    """A route written directly in the configuration is the simulator's own; it follows the same rule."""
    config = _config(AZURE["policies"]["first"], as_route=True)
    with TestClient(create_app(config=config)) as client:
        reply = client.get("/demo/x", headers={"Origin": origin})
    assert reply.status_code == status
    assert reply.headers.get("access-control-allow-origin") == (origin if status == 401 else None)
