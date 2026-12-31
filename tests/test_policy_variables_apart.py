"""What a policy sets by name never reaches what the gateway keeps for itself, whatever the name.

The names are gathered from a call through the gateway and from the source, so one added later is tested too.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app import request_pipeline
from app.config import GatewayConfig, RouteConfig
from app.main import create_app
from app.policy import PolicyRequest
from app.policy_model import MultiValueMap

KEY = {"Ocp-Apim-Subscription-Key": "key-1"}
# These differ from one call to the next, whatever the policy.
VOLATILE = {"request_id", "correlation_id", "_expression_started", "rate_limit_store", "quota_store"}
APP = Path(request_pipeline.__file__).parent

WRITERS = {
    "set-variable": '<set-variable name="{name}" value="mine" />',
    "cache-lookup-value": '<cache-lookup-value key="absent" default-value="mine" variable-name="{name}" />',
    "send-request": (
        '<send-request response-variable-name="{name}"><set-url>http://side.test/</set-url>'
        "<set-method>GET</set-method></send-request>"
    ),
    "authentication-managed-identity": (
        '<authentication-managed-identity resource="r" output-token-variable-name="{name}" />'
    ),
    "rate-limit-by-key": (
        '<rate-limit-by-key calls="100000" renewal-period="60" counter-key="k" remaining-calls-variable-name="{name}" />'
    ),
    "validate-content": (
        '<validate-content unspecified-content-type-action="detect" max-size="1" size-exceeded-action="detect" '
        'errors-variable-name="{name}" />'
    ),
}


def _names_in_the_source() -> set[str]:
    text = "\n".join(path.read_text() for path in APP.glob("*.py"))
    return set(re.findall(r'(?<!policy_)variables(?:\[|\.\w+\()"(\w+)"', text))


def _config(inbound: str) -> GatewayConfig:
    def route(name: str, policy: str | None, product: str | None = None) -> RouteConfig:
        return RouteConfig(
            name=name,
            path_prefix=f"/{name}",
            upstream_base_url="http://backend.test",
            product=product,
            policies_xml=policy,
        )

    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "workload_identity": {"mode": "demo"},
            "products": {"p1": {"name": "p1"}},
            "subscription": {
                "required": False,
                "subscriptions": {
                    "s1": {
                        "id": "s1",
                        "name": "s1",
                        "keys": {"primary": "key-1", "secondary": "key-2"},
                        "products": ["p1"],
                    }
                },
            },
            "routes": [
                route("a", f"<policies><inbound>{inbound}</inbound></policies>").model_dump(),
                route("b", None, "p1").model_dump(),
            ],
        }
    )


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[PolicyRequest]:
    """Every request the pipeline builds, so the gateway's own data can be read once a call is over."""
    built: list[PolicyRequest] = []
    build = request_pipeline._build_policy_request

    def recorded(**kwargs: Any) -> PolicyRequest:
        built.append(build(**kwargs))
        return built[-1]

    monkeypatch.setattr(request_pipeline, "_build_policy_request", recorded)
    return built


def _client(config: GatewayConfig) -> TestClient:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))
    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=transport)))


def _shown(value: Any) -> str:
    return repr(value.as_dict_lists() if isinstance(value, MultiValueMap) else value)


def _call(inbound: str, seen: list[PolicyRequest]) -> tuple[dict[str, str], PolicyRequest]:
    """The gateway's own data after one call, and the request; the loaded configuration must not have changed."""
    with _client(_config(inbound)) as client:
        config = client.app.state.gateway_config
        before = config.model_dump()
        seen.clear()
        assert client.get("/b", headers=KEY).status_code == 200
        seen.clear()
        answer = client.post("/a", headers=KEY, content=b"body")
        assert answer.status_code == 200, answer.text
        (request,) = seen
        assert client.get("/b", headers=KEY).status_code == 200
        assert config.model_dump() == before
    own = {name: _shown(value) for name, value in request.variables.items() if name not in VOLATILE}
    return own, request


@pytest.mark.parametrize("writer", WRITERS)
def test_no_name_a_policy_picks_reaches_the_gateways_own_data(writer: str, seen: list[PolicyRequest]) -> None:
    _, plain = _call("", seen)
    names = sorted({*plain.variables, *_names_in_the_source()})
    assert {"products", "client_ip", "rate_limit_store", "_policy_step", "_pending_response_headers"} <= set(names)

    neutral, _ = _call("".join(WRITERS[writer].format(name=f"n{index}") for index in range(len(names))), seen)
    own, request = _call("".join(WRITERS[writer].format(name=name) for name in names), seen)

    assert own == neutral
    assert set(request.policy_variables) == set(names)


def test_an_expression_adds_to_a_copy_of_the_gateways_lists(seen: list[PolicyRequest]) -> None:
    add = '((List<string>)context.Variables["{0}"]).Add("mine");'
    names = ("products", "subscription_groups")
    code = "".join(add.format(name) for name in names)
    policy = f'<set-variable name="x" value=\'@{{ {code.replace("<", "&lt;")} return "done"; }}\' />'
    _, request = _call(policy, seen)
    assert request.policy_variables == {"x": "done"}
    assert request.variables["products"] == ["p1"]
    assert request.variables["subscription_groups"] == []
