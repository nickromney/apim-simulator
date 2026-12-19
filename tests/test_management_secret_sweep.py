"""No GET route of the management plane returns a secret named value, for any role the API accepts.

The routes are read from the application's own routers, so a route added later is swept without an edit
here. The configuration carries each secret in every place a configuration can hold text (policy text, API,
operation and tag names, URLs, map keys, header names), and the gateway is sent requests that carry the
secrets in the path, the query, a header name and a header value, so that monitoring, traces and the
security log hold them too. Every response (body and headers) of every route is searched for each secret.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute, _IncludedRouter
from fastapi.testclient import TestClient
from management_auth import bearer

import app.named_values as named_values
from app.config import GatewayConfig
from app.main import create_app

PLAIN = "sweep-plain-7Qx1"  # a secret named value
VAULT = "sweep-vault-3Lm9"  # Key Vault-backed, read from the vault
OVERRIDDEN = "sweep-override-8Rt4"  # a secret whose environment variable replaces the stored value
OVERRIDDEN_STORED = "sweep-stored-5Zp2"  # what the configuration holds under it
VAULT_OVERRIDDEN = "sweep-vault-override-6Hd7"  # Key Vault-backed, replaced by its environment variable
SECRETS = (PLAIN, VAULT, OVERRIDDEN, VAULT_OVERRIDDEN)
# A value that is not secret is shown: this must stay readable so the sweep cannot pass by hiding everything.
VISIBLE = "sweep-visible-1Aa1"

ROLES = {
    "reader": {"roles": ["reader"]},
    "operator": {"roles": ["operator"]},
    "contributor": {"roles": ["contributor"]},
    "content-editor": {"roles": ["content-editor"]},
    "api-reader-grant": {"apim_grants": [{"role": "reader", "api_ids": ["chat"]}]},
    "api-contributor-grant": {"apim_grants": [{"role": "contributor", "api_ids": ["chat"]}]},
}

XML = "<policies><inbound><base /></inbound></policies>"


def _inbound(*elements: str) -> str:
    return "<policies><inbound><base />" + "".join(elements) + "</inbound></policies>"


def _config() -> GatewayConfig:
    both = f"{PLAIN}-{VAULT}-{OVERRIDDEN}-{VAULT_OVERRIDDEN}"
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "trace_enabled": True,
            "control_plane": {"enabled": True},
            "named_values": {
                "plain": {"display_name": "plain", "value": PLAIN, "secret": True},
                "vault": {
                    "display_name": "vault",
                    "value_from_key_vault": {"secret_id": "https://vault.example.test/secrets/vault"},
                },
                "overridden": {"display_name": "overridden", "value": OVERRIDDEN_STORED, "secret": True},
                "vaultoverridden": {
                    "display_name": "vaultoverridden",
                    "value_from_key_vault": {"secret_id": "https://vault.example.test/secrets/other"},
                },
                "visible": {"display_name": "visible", "value": VISIBLE},
            },
            "backends": {f"b-{PLAIN}": {"url": f"http://backend.test/{VAULT}?code={OVERRIDDEN}"}},
            "tags": {f"t-{PLAIN}": {"display_name": f"tag {VAULT}"}},
            "products": {
                "gold": {"name": f"Gold {PLAIN}", "description": VAULT_OVERRIDDEN, "policies_xml": XML},
            },
            "policy_fragments": {
                f"frag-{PLAIN}": (
                    f'<set-header name="x-frag-{VAULT}" exists-action="override"><value>{OVERRIDDEN}</value></set-header>'
                ),
            },
            "apis": {
                "chat": {
                    "name": f"chat {PLAIN}",
                    "path": "chat",
                    "upstream_base_url": f"http://u.test/{VAULT}",
                    "subscription_required": False,
                    "description": f"{VAULT_OVERRIDDEN} {both}",
                    "products": ["gold"],
                    "policies_xml": _inbound(
                        f'<set-header name="x-{PLAIN}" exists-action="override"><value>{VAULT}</value></set-header>',
                        '<set-header name="x-ref-{{plain}}" exists-action="override"><value>{{vault}}</value></set-header>',
                        f'<set-variable name="{OVERRIDDEN}" value="{VAULT_OVERRIDDEN}" />',
                        '<set-query-parameter name="q-{{overridden}}" exists-action="override">'
                        "<value>{{vaultoverridden}}</value></set-query-parameter>",
                    ),
                    "operations": {
                        "get-item": {
                            "name": f"get {PLAIN}",
                            "method": "GET",
                            "url_template": f"/items/{{id}}/{VAULT}",
                            "description": OVERRIDDEN,
                            "policies_xml": _inbound(
                                f'<set-header name="x-op-{VAULT_OVERRIDDEN}" exists-action="override">'
                                f"<value>{PLAIN}</value></set-header>"
                            ),
                            "template_parameters": [{"name": "id", "required": True, "type": "string"}],
                            "request": {
                                "headers": [{"name": f"x-{VAULT}", "required": False, "type": "string"}],
                                "query_parameters": [{"name": f"q-{PLAIN}", "required": False, "type": "string"}],
                            },
                        }
                    },
                }
            },
        }
    )


def _walk(routes: Any, prefix: str = "") -> Iterator[tuple[str, set[str]]]:
    for route in routes:
        if isinstance(route, _IncludedRouter):
            yield from _walk(route.original_router.routes, prefix + (route.include_context.prefix or ""))
        elif isinstance(route, APIRoute):
            yield prefix + route.path, set(route.methods or ())


def get_paths(app: Any) -> list[str]:
    """Every GET path under /apim/ that any router of the application serves."""
    return sorted({path for path, methods in _walk(app.routes) if "GET" in methods and path.startswith("/apim/")})


PARAMETERS = {
    "api_id": "chat",
    "operation_id": "get-item",
    "product_id": "gold",
    "tag_id": f"t-{PLAIN}",
    "backend_id": f"b-{PLAIN}",
    "named_value_id": "plain",
    "fragment_id": f"frag-{PLAIN}",
    "scope_type": "api",
    "scope_name": "chat",
    "subscription_id": "x",
    "trace_id": "x",
}


def _url(template: str, trace_id: str | None) -> str:
    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        return trace_id if name == "trace_id" and trace_id else PARAMETERS.get(name, "x")

    return re.sub(r"\{(\w+)(?::\w+)?\}", fill, template)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("APIM_NAMED_VALUE_OVERRIDDEN", OVERRIDDEN)
    monkeypatch.setenv("APIM_NAMED_VALUE_VAULTOVERRIDDEN", VAULT_OVERRIDDEN)
    monkeypatch.setattr(
        named_values,
        "_local_vault_value",
        lambda secret_id, config, identity_client_id=None, **_: VAULT if secret_id.endswith("/vault") else None,
    )

    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"seen": str(request.url)}, headers={f"x-reply-{PLAIN}": VAULT})

    return create_app(config=_config(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(echo)))


def _send_traffic(client: TestClient) -> str | None:
    """Calls that carry the secrets where the gateway records them. Returns a trace ID."""
    trace_id = None
    for secret in SECRETS:
        response = client.get(
            f"/chat/items/{secret}/{VAULT}",
            params={"token": secret, f"k-{secret}": "v"},
            headers={f"x-{secret}": secret, "x-trace": "true", "Origin": f"http://{secret}.example.test"},
        )
        trace_id = response.headers.get("x-apim-trace-id", trace_id)
    client.get(f"/chat/none-{PLAIN}", params={"a": VAULT})
    client.post(f"/chat/items/{OVERRIDDEN}/x", content=f'{{"{PLAIN}": "{VAULT}"}}')
    return trace_id


def _leaks(response: httpx.Response) -> list[str]:
    text = response.text + "\n" + "\n".join(f"{k}: {v}" for k, v in response.headers.items())
    return [secret for secret in SECRETS if secret in text]


def test_routes_are_read_from_the_routers() -> None:
    paths = get_paths(create_app(config=_config()))
    assert len(paths) > 80
    for known in (
        "/apim/management/security/posture",
        "/apim/management/monitoring/analytics",
        "/apim/management/apis/{api_id}/export",
    ):
        assert known in paths, known


@pytest.mark.parametrize("role", ROLES)
def test_no_get_route_returns_a_secret(app: Any, role: str) -> None:
    claims = ROLES[role]
    with TestClient(app) as client:
        trace_id = _send_traffic(client)
        # a secret is still in force, so the sweep is not passing because masking was never needed
        assert named_values.secret_named_value_map(app.state.gateway_config).values()
        paths = get_paths(app)
        headers = bearer(**claims)
        leaks: dict[str, list[str]] = {}
        readable = 0
        masked_in: set[str] = set()
        for template in paths:
            url = _url(template, trace_id)
            response = client.get(url, headers=headers)
            readable += response.status_code == 200
            if response.status_code == 200 and "***" in response.text:
                masked_in.add(template)
            found = _leaks(response)
            if found:
                leaks[template] = found
    assert not leaks, f"{role}: {leaks}"
    assert readable > 0, f"{role} reads nothing, so the sweep proves nothing for it"
    if role == "contributor":
        # The sweep does not pass by hiding everything: these answers hold a secret and show the mask for it.
        assert readable > 40
        assert {
            "/apim/management/apis/{api_id}/export",
            "/apim/management/monitoring/analytics",
            "/apim/management/monitoring/gateway-logs",
            "/apim/management/monitoring/requests",
            "/apim/management/policies/{scope_type}/{scope_name:path}",
            "/apim/management/security/posture",
        } <= masked_in


def test_a_value_that_is_not_secret_is_still_shown() -> None:
    with TestClient(create_app(config=_config())) as client:
        text = client.get("/apim/management/named-values/visible", headers=bearer(roles=["reader"])).text
    assert VISIBLE in text
