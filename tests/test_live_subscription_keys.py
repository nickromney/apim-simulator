"""Which key a live APIM took for which API, and what it made of empty header values.

Recorded on 2026-12-17 in `azure_subscription_keys_2026-12-17.json`. Keys are placeholders.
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

CALLS = json.loads((Path(__file__).parent / "fixtures" / "azure_subscription_keys_2026-12-17.json").read_text())[
    "calls"
]
LAST_ERROR = (
    'context.LastError.Source + "|" + context.LastError.Reason + "|" + context.LastError.Message + "|" + '
    'context.LastError.Section + "|" + context.LastError.Scope'
)
NAMES = '"x-empty","x-space","x-expr","x-null","x-app","x-skip","x-some","x-two"'
PRODUCTS = {"one": (True, ("ka", "kb", "kd")), "two": (True, ("kc",)), "open": (False, ("kb", "kd"))}
SCOPES: dict[str, dict[str, Any]] = {
    "one": {"products": ["one"]},
    "two": {"products": ["two"]},
    "openkey": {"products": ["open"]},
    "ka": {"api_id": "ka"},
    "kb": {"api_id": "kb"},
    "all": {"all_apis": True},
    "sus": {"products": ["one"], "state": "suspended"},
    "susapi": {"api_id": "ka", "state": "suspended"},
}


def _set(name: str, *values: str, action: str = "override") -> str:
    written = "".join(f"<value>{value}</value>" for value in values)
    return f'<set-header name="{name}" exists-action="{action}">{written}</set-header>'


def _seen(message: str) -> str:
    headers = f"context.{message}.Headers"
    return _set(
        "x-seen",
        f'@(string.Join("|", new [] {{{NAMES}}}.Select(n => n + "=" + {headers}.ContainsKey(n) + "," + '
        f'{headers}.GetValueOrDefault(n,"absent"))))',
    )


EMPTY = (
    _set("x-empty", "")
    + _set("x-space", " ")
    + _set("x-expr", '@("")')
    + _set("x-null", "@((string)null)")
    + _set("x-app", "", action="append")
    + _set("x-skip", "", action="skip")
    + _set("x-some", "v")
    + _set("x-some", "", action="append")
    + _set("x-two", "", "b")
)
OK = '<set-status code="200" reason="OK" />'
CHECK = (
    '<check-header name="x-need" failed-check-httpcode="403" failed-check-error-message="need it" ignore-case="true" />'
)
APIS: dict[str, dict[str, str]] = {
    "ka": {},
    "kb": {},
    "kc": {},
    "kd": {},
    "ea": {"inbound": EMPTY + _seen("Request"), "outbound": EMPTY + _seen("Response")},
    "eb": {"inbound": f"<return-response>{OK}{EMPTY}<set-body>r</set-body></return-response>"},
    "ec": {"inbound": CHECK, "on-error": EMPTY + _seen("Response")},
}


def _api(name: str) -> dict[str, Any]:
    report = _set("x-product", '@(context.Product == null ? "none" : context.Product.Name)') + _set(
        "x-sub", '@(context.Subscription == null ? "none" : context.Subscription.Name)'
    )
    extra = APIS[name]
    return {
        "name": f"demo-{name}",
        "path": f"demo-{name}",
        "upstream_base_url": "http://192.0.2.10:18080",
        "protocols": ["https"],
        "subscription_required": name in {"ka", "kb", "kc"},
        "products": [product for product, (_, apis) in PRODUCTS.items() if name in apis],
        "policies_xml": (
            f"<policies><inbound><base />{extra.get('inbound', '')}</inbound><backend><base /></backend>"
            f"<outbound><base />{extra.get('outbound', '')}{report}</outbound>"
            f"<on-error><base />{_set('x-le', f'@({LAST_ERROR})')}{report}{extra.get('on-error', '')}</on-error>"
            "</policies>"
        ),
        "operations": {"get": {"name": "get", "method": "GET", "url_template": "/x"}},
    }


def _product(name: str) -> dict[str, Any]:
    mark = _set("x-ran", name, action="append")
    return {
        "name": f"demo-{name}",
        "require_subscription": PRODUCTS[name][0],
        "policies_xml": (
            "<policies><inbound><base /></inbound><backend><base /></backend>"
            f"<outbound><base />{mark}</outbound><on-error><base />{mark}</on-error></policies>"
        ),
    }


def _config() -> GatewayConfig:
    subscriptions = {
        name: {
            "id": f"demo-{name}",
            "name": f"demo-{name}",
            "keys": {"primary": f"key-{name}", "secondary": f"other-{name}"},
            **scope,
        }
        for name, scope in SCOPES.items()
    }
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "products": {name: _product(name) for name in PRODUCTS},
            "subscription": {"subscriptions": subscriptions},
            "apis": {name: _api(name) for name in APIS},
        }
    )


@pytest.mark.parametrize("call", CALLS, ids=lambda call: f"{call['area']}: {call['label']}")
def test_a_call_is_answered_as_azure_answered_it(call: dict[str, Any]) -> None:
    sent: list[dict[str, str]] = []

    def backend(request: httpx.Request) -> httpx.Response:
        sent.append({name: value for name, value in request.headers.items() if name.startswith("x-")})
        return httpx.Response(200, text="{}")

    app = create_app(config=_config(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)))
    with TestClient(app, base_url="https://apim-example.azure-api.net", raise_server_exceptions=False) as client:
        reply = client.get(call["path"], headers=call["headers"])
    kept = {name: value for name, value in reply.headers.items() if name.startswith("x-") or name == "www-authenticate"}
    for headers in sent:
        headers.pop("x-forwarded-for", None)
    body = re.sub(r'"activityId": "[^"]+"', '"activityId": "<id>"', reply.text)
    assert {"status": reply.status_code, "headers": kept, "body": body} == call["reply"]
    assert sent == call["backend"]
