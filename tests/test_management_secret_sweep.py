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

PLAIN = "Sweep-Plain-7Qx1"  # a secret named value (mixed case: a host name is folded to lower case)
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
            "monitoring": {
                "diagnostics": {"gateway_logs": True, "sampling_percentage": 100},
                "alert_rules": {
                    "busy": {
                        "name": f"busy {PLAIN}",
                        "metric": "requests",
                        "threshold": 0,
                        "action_group": f"ag-{VAULT}",
                    }
                },
            },
            "loggers": {"ai": {"logger_type": "applicationInsights"}},
            "diagnostics": {"applicationinsights": {"identifier": "applicationinsights", "logger_id": "ai"}},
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
    # Analytics and metric series name the host a call was sent to.
    for secret in SECRETS:
        client.get("/chat/items/1/x", headers={"host": f"{secret}.example.test"})
    # Management writes are kept in the activity log under the path they were sent to.
    for secret in SECRETS:
        client.put(
            f"/apim/management/tags/t2-{secret}", headers=bearer(roles=["contributor"]), json={"display_name": "x"}
        )
    client.post(f"/chat/items/{OVERRIDDEN}/x", content=f'{{"{PLAIN}": "{VAULT}"}}')
    return trace_id


def _leaks(response: httpx.Response) -> list[str]:
    text = response.text + "\n" + "\n".join(f"{k}: {v}" for k, v in response.headers.items())
    folded = text.casefold()  # a secret is a secret in any letter case
    return [secret for secret in SECRETS if secret.casefold() in folded]


# Routes whose answer is the text an operator authored, which the console reads and PUTs back: it is not
# masked, because a mask in it would be stored. The repo's handling of a literal secret there is to refuse
# an export, not to mask the read.
AUTHORED = {"/apim/management/policies/{scope_type}/{scope_name:path}"}
# Routes that can only say numbers or flags (counts by status, sampling settings): no secret can reach them.
NO_TEXT = {"/apim/management/monitoring/metrics", "/apim/management/monitoring/diagnostic-settings"}
# Routes that return what callers sent or what configuration holds as data, and so must mask it. Each must
# leak when masking is patched out: a route that does not was not given a secret, and the sweep proves nothing.
EXPECTED_MASKED = {
    "/apim/management/apis/{api_id}/export",
    "/apim/management/security/posture",
    "/apim/management/monitoring/requests",
    "/apim/management/monitoring/gateway-logs",
    "/apim/management/monitoring/analytics",
    "/apim/management/monitoring/metric-series",
    "/apim/management/monitoring/activity-logs",
    "/apim/management/monitoring/resource-logs",
    "/apim/management/monitoring/telemetry",
    "/apim/management/monitoring/alerts",
}
# Parameters a route needs to say what it holds: a series is split by what the request carried.
QUERIES = {
    "/apim/management/monitoring/metric-series": [
        f"?split_by={dimension}"
        for dimension in ("ApiId", "GatewayResponseCode", "LastErrorReason", "Location", "Hostname")
    ],
}


def _sweep(client: TestClient, app: Any, claims: dict[str, Any]) -> tuple[dict[str, list[str]], set[str], int]:
    """Call every GET route as one role. Returns each route's leaks, the routes that showed a mask and a count."""
    trace_id = _send_traffic(client)
    headers = bearer(**claims)
    leaks: dict[str, list[str]] = {}
    masked_in: set[str] = set()
    readable = 0
    for template in get_paths(app):
        for query in QUERIES.get(template, [""]):
            response = client.get(_url(template, trace_id) + query, headers=headers)
            readable += response.status_code == 200
            if response.status_code == 200 and "***" in response.text:
                masked_in.add(template)
            found = _leaks(response)
            if found:
                leaks.setdefault(template, []).extend(found)
    return leaks, masked_in, readable


def test_routes_are_read_from_the_routers() -> None:
    paths = get_paths(create_app(config=_config()))
    assert len(paths) > 80
    for known in EXPECTED_MASKED | AUTHORED | NO_TEXT:
        assert known in paths, known


@pytest.mark.parametrize("role", ROLES)
def test_no_get_route_returns_a_secret(app: Any, role: str) -> None:
    with TestClient(app) as client:
        # a secret is still in force, so the sweep is not passing because masking was never needed
        assert named_values.secret_named_value_map(app.state.gateway_config).values()
        leaks, masked_in, readable = _sweep(client, app, ROLES[role])
    for route in AUTHORED:
        leaks.pop(route, None)
    assert not leaks, f"{role}: {leaks}"
    assert readable > 0, f"{role} reads nothing, so the sweep proves nothing for it"
    if role == "contributor":
        assert readable > 40
        # The sweep does not pass by hiding everything: these answers hold a secret and show the mask for it.
        assert EXPECTED_MASKED <= masked_in


def test_every_route_the_sweep_expects_masked_leaks_without_masking(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A route that holds no secret to leak when masking is off was not exercised, so its pass means nothing."""

    def identity(item: Any, secrets: tuple[str, ...]) -> Any:
        return item

    monkeypatch.setattr(named_values, "_masked_copy", identity)
    monkeypatch.setattr(named_values, "_keyed_copy", identity)
    with TestClient(app) as client:
        leaks, _, _ = _sweep(client, app, ROLES["contributor"])
    unexercised = sorted(EXPECTED_MASKED - set(leaks))
    assert not unexercised, f"no secret reached these routes, so the sweep cannot show they mask: {unexercised}"


def test_a_value_that_is_not_secret_is_still_shown() -> None:
    with TestClient(create_app(config=_config())) as client:
        text = client.get("/apim/management/named-values/visible", headers=bearer(roles=["reader"])).text
    assert VISIBLE in text
