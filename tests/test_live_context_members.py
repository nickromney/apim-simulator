"""What a live APIM gave for the members of `context`, for six kinds of caller.

Recorded on 2026-12-17 in `azure_context_members_2026-12-17.json`: a product's key with an owner (`owned`,
`owned2`) and without (`plainp`), an API's key, an all-APIs key, and no key on an API in an open product.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.policy import parse_policies_xml

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "azure_context_members_2026-12-17.json").read_text())
MEMBERS = {member["label"]: member for member in RECORDED["members"]}
LAST_ERROR = (
    'context.LastError.Source + "|" + context.LastError.Reason + "|" + context.LastError.Message + "|" + '
    'context.LastError.Section + "|" + context.LastError.Scope'
)
SCOPES: dict[str, dict[str, Any]] = {
    "owned": {"products": ["demo-one"], "created_by": "1", "created_date": "2026-12-17T09:31:30.617Z"},
    "owned2": {
        "products": ["demo-one"],
        "created_by": "1",
        "created_date": "2026-12-17T09:31:31.4952638Z",
        "start_date": "2026-12-17T00:00:00Z",
    },
    "plainp": {"products": ["demo-one"], "created_date": "2026-12-17T09:31:31.7997984Z"},
    "apik": {"api_id": "demo-xa", "created_date": "2026-12-17T09:31:32.0966756Z"},
    "allk": {"all_apis": True, "created_date": "2026-12-17T09:31:32.3623023Z"},
}
ON_ERROR = f'<set-header name="x-le" exists-action="override"><value>@({LAST_ERROR})</value></set-header>'


def _operation(index: int, member: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": f"op {index}",
        "method": "GET",
        "url_template": f"/e{index}",
        "policies_xml": (
            '<policies><inbound><base /><return-response><set-status code="200" reason="OK" />'
            f"<set-body>@({member['expression']})</set-body></return-response></inbound><backend><base /></backend>"
            f"<outbound><base /></outbound><on-error><base />{ON_ERROR}</on-error></policies>"
        ),
    }


def _api(name: str, product: str, needs_key: bool) -> dict[str, Any]:
    return {
        "name": name,
        "path": name,
        "upstream_base_url": "http://192.0.2.10:18080/base",
        "protocols": ["https"],
        "subscription_required": needs_key,
        "products": [product],
        "operations": {f"e{item['operation']}": _operation(item["operation"], item) for item in MEMBERS.values()},
    }


def _config() -> GatewayConfig:
    groups = {"administrators": ["1"], "developers": ["1"]}
    product = {"require_subscription": False, "state": "not_published", "groups": ["administrators"]}
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "service": {"name": "apim-example", "region": "UK South"},
            "groups": {name: {"id": name, "name": name.capitalize(), "users": users} for name, users in groups.items()},
            "users": {
                "1": {
                    "id": "1",
                    "email": "user@example.test",
                    "first_name": "Administrator",
                    "registration_date": "2026-12-15T08:12:44Z",
                    "identities": [{"provider": "Azure", "id": "user@example.test"}],
                }
            },
            "products": {
                "demo-one": {
                    "name": "demo-one",
                    "approval_required": True,
                    "subscriptions_limit": 5,
                    "groups": ["administrators", "developers"],
                },
                "demo-open": {"name": "demo-open", **product},
            },
            "subscription": {
                "subscriptions": {
                    name: {
                        "id": f"demo-{name}",
                        "name": f"demo-{name}",
                        "keys": {"primary": f"key-{name}".ljust(32, "0"), "secondary": f"other-{name}"},
                        **scope,
                    }
                    for name, scope in SCOPES.items()
                }
            },
            "apis": {
                "demo-xa": _api("demo-xa", "demo-one", needs_key=True),
                "demo-xb": _api("demo-xb", "demo-open", needs_key=False),
            },
        }
    )


@pytest.fixture(scope="module")
def client() -> Any:
    backend = httpx.MockTransport(lambda _: httpx.Response(200))
    app = create_app(config=_config(), http_client=httpx.AsyncClient(transport=backend))
    with TestClient(app, base_url="https://apim-example.azure-api.net", raise_server_exceptions=False) as made:
        yield made


@pytest.mark.parametrize("label", MEMBERS)
def test_a_member_gives_what_it_gave_on_azure(client: TestClient, label: str) -> None:
    member, ours, azure = MEMBERS[label], {}, {}
    for caller, recorded in member["replies"].items():
        key = {} if caller == "none" else {"Ocp-Apim-Subscription-Key": f"key-{caller}".ljust(32, "0")}
        api = "demo-xb" if caller == "none" else "demo-xa"
        reply = client.get(f"/{api}/e{member['operation']}", headers=key)
        ours[caller] = (
            {"body": re.sub(r"key-([a-z0-9]+?)0+$", r"key-\1", reply.text)}
            if reply.status_code == 200
            else {"status": reply.status_code, "last error": reply.headers.get("x-le")}
        )
        # The gateway's message goes on with a .NET stack trace, and its dates hold a tenth of a microsecond.
        text = re.sub(r"     at .*?(?=\|inbound\|)", "", json.dumps(recorded))
        azure[caller] = json.loads(re.sub(r"(\.\d{6})\dZ", r"\g<1>0Z", text))
    assert ours == azure


@pytest.mark.parametrize("save", RECORDED["refused"], ids=lambda save: save["expression"])
def test_an_expression_azure_refused_is_refused(save: dict[str, str]) -> None:
    policies = (
        "<policies><inbound><return-response>"
        f"<set-body>@({save['expression']})</set-body></return-response></inbound></policies>"
    )
    with pytest.raises(HTTPException) as refused:
        parse_policies_xml(policies)
    assert save["message"] in str(refused.value.detail)
