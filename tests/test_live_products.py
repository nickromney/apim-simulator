"""What a live APIM did with a product's policies, its subscription keys and its `cors` policy.

Recorded on 2026-12-17 in `azure_products_2026-12-17.json`. Keys are placeholders.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app

CALLS = json.loads((Path(__file__).parent / "fixtures" / "azure_products_2026-12-17.json").read_text())["calls"]
LAST_ERROR = '@(context.LastError.Source + "|" + context.LastError.Reason + "|" + context.LastError.Message + "|" + context.LastError.Section + "|" + context.LastError.Scope)'
ORDER = "context.Variables.GetValueOrDefault(&quot;order&quot;,&quot;&quot;)"
CORS = (
    "<cors><allowed-origins><origin>https://allowed.example.test</origin></allowed-origins>"
    "<allowed-methods><method>GET</method></allowed-methods></cors>"
)
CHECK = (
    '<check-header name="x-need" failed-check-httpcode="403" failed-check-error-message="need it" ignore-case="true" />'
)
QUOTA = '<quota calls="2" renewal-period="3600" />'


def _set(name: str, value: str, action: str = "override") -> str:
    return f'<set-header name="{name}" exists-action="{action}"><value>{value}</value></set-header>'


def _scope(name: str, extra: str = "", report: str = "", error: str = "") -> str:
    """A scope that adds its name to the order it ran in."""
    ran = f'<set-variable name="order" value="@({ORDER} + &quot;{name} &quot;)" />'
    return (
        f"<policies><inbound><base />{ran}{extra}</inbound><backend><base /></backend>"
        f"<outbound><base />{_set('x-outs', name, 'append')}{report}</outbound>"
        f"<on-error><base />{_set('x-errs', name, 'append')}{report}{error}</on-error></policies>"
    )


def _api(name: str, products: list[str], needs_key: bool = True) -> dict[str, Any]:
    product = "@(context.Product == null ? &quot;none&quot; : context.Product.Name)"
    report = _set("x-in", f"@({ORDER})") + _set("x-product", product)
    operation = {
        "name": "get",
        "method": "GET",
        "url_template": "/x",
        "policies_xml": _scope("op", report=report, error=_set("x-le", LAST_ERROR)),
    }
    return {
        "name": name,
        "path": f"demo-{name}",
        "upstream_base_url": "http://192.0.2.1",
        "protocols": ["https"],
        "subscription_required": needs_key,
        "products": products,
        "policies_xml": _scope("api"),
        "operations": {"get": operation},
    }


def _config(area: str, label: str) -> GatewayConfig:
    extra = {"product-cors": {"one": CORS, "open": CORS}, "product-quota": {"two": QUOTA}}.get(area, {})
    if label == "product policy refuses":
        extra = {"one": CHECK}
    products = {
        name: {
            "name": f"demo-{name}",
            "require_subscription": name != "open",
            "policies_xml": _scope(name, extra.get(name, "")),
        }
        for name in ("one", "two", "open")
    }
    scopes: dict[str, dict[str, Any]] = {
        "one": {"products": ["one"]},
        "two": {"products": ["two"]},
        "openkey": {"products": ["open"]},
        "apikey": {"api_id": "pa"},
        "pbkey": {"api_id": "pb"},
        "all": {"all_apis": True},
    }
    subscriptions = {
        name: {"id": name, "name": name, "keys": {"primary": f"key-{name}", "secondary": f"other-{name}"}, **scope}
        for name, scope in scopes.items()
    }
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "products": products,
            "subscription": {"subscriptions": subscriptions},
            "apis": {
                "pa": _api("pa", ["one", "two"]),
                "pb": _api("pb", ["open"]),
                "pc": _api("pc", ["one"], needs_key=False),
            },
        }
    )


def _client(area: str, label: str) -> TestClient:
    backend = httpx.MockTransport(lambda _: httpx.Response(200, json={}))
    app = create_app(config=_config(area, label), http_client=httpx.AsyncClient(transport=backend))
    return TestClient(app, base_url="https://apim-example.azure-api.net", raise_server_exceptions=False)


def _compared(status: int, headers: Any, body: str) -> dict[str, Any]:
    kept = {
        name: re.sub(r"\d\d:\d\d:\d\d", "<time>", value)
        for name, value in headers.items()
        if name.startswith(("x-", "access-control-"))
    }
    return {"status": status, "headers": kept, "body": re.sub(r"\d\d:\d\d:\d\d", "<time>", body)}


def _replay(client: TestClient, call: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    reply = client.request(call.get("method", "GET"), call["path"], headers=call["headers"])
    azure = call["reply"]
    return (
        _compared(reply.status_code, reply.headers, reply.text),
        _compared(azure["status"], azure["headers"], azure["body"]),
    )


ONE_BY_ONE = [call for call in CALLS if call["area"] != "product-quota"]


@pytest.mark.parametrize("call", ONE_BY_ONE, ids=lambda call: f"{call['area']}: {call['label']}")
def test_a_call_to_an_api_in_products_is_answered_as_azure_answered_it(call: dict[str, Any]) -> None:
    with _client(call["area"], call["label"]) as client:
        ours, azure = _replay(client, call)
    assert ours == azure


def test_a_products_quota_runs_out_as_it_did_on_azure() -> None:
    calls = [call for call in CALLS if call["area"] == "product-quota"]
    assert [call["reply"]["status"] for call in calls] == [200, 200, 403, 403]
    with _client("product-quota", "") as client:
        for call in calls:
            ours, azure = _replay(client, call)
            assert ours == azure


def test_an_api_key_for_another_api_is_still_denied_beside_an_open_product() -> None:
    """From Microsoft's table; not recorded on Azure."""
    with _client("product", "") as client:
        assert client.get("/demo-pb/x", headers={"Ocp-Apim-Subscription-Key": "key-apikey"}).status_code == 401
