"""What a live APIM does with a delete of a schema, backend or named value still in use.

Recorded on 2026-12-15 in `azure_schema_delete_2026-12-15.json`, with the resource names changed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

ADMIN = "/apim/management"
AZURE = json.loads((Path(__file__).parent / "fixtures" / "azure_schema_delete_2026-12-15.json").read_text())
SCHEMA = {"type": "json", "value": '{"type": "object", "required": ["a"]}'}


def _validate(*schema_ids: str) -> str:
    contents = "".join(
        f'<content type="application/v{index}+json" validate-as="json" action="prevent" schema-id="{schema_id}" />'
        for index, schema_id in enumerate(schema_ids)
    )
    return (
        '<validate-content unspecified-content-type-action="ignore" max-size="1024" '
        f'size-exceeded-action="prevent" errors-variable-name="e">{contents}</validate-content>'
    )


def _policy(inbound: str, outbound: str = "") -> dict:
    return {
        "xml": f"<policies><inbound><base />{inbound}</inbound><backend><base /></backend>"
        f"<outbound><base />{outbound}</outbound><on-error><base /></on-error></policies>"
    }


def _put(client: TestClient, path: str, body: dict) -> None:
    saved = client.put(f"{ADMIN}/{path}", json=body)
    assert saved.status_code == 200, saved.text


@pytest.fixture
def client() -> Iterator[TestClient]:
    config = GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True))
    with TestClient(create_app(config=config)) as running:
        running.headers.update(OPERATOR)
        for api_id in ("calc", "other"):
            _put(running, f"apis/{api_id}", {"name": api_id, "path": api_id, "upstream_base_url": "http://192.0.2.1"})
        _put(running, "apis/calc/operations/post", {"name": "post", "method": "POST", "url_template": "/"})
        _put(running, "schemas/s", SCHEMA)
        yield running


def _refused(response: httpx.Response, message: str) -> None:
    assert (response.status_code, response.json()["detail"]) == (400, message)


@pytest.mark.parametrize(
    ("user", "path", "body"),
    [
        ("API", "policies/api/calc", _policy(_validate("s"))),
        ("operation", "policies/operation/calc:post", _policy(_validate("s"))),
        ("fragment", "policy-fragments/frag", {"xml": _validate("s")}),
    ],
)
def test_a_schema_in_use_is_kept_until_its_user_is_gone(client: TestClient, user: str, path: str, body: dict) -> None:
    _put(client, path, body)

    _refused(client.delete(f"{ADMIN}/schemas/s"), AZURE["refused"] + AZURE["users"][user])
    assert client.get(f"{ADMIN}/schemas/s").status_code == 200

    _put(client, path, {"xml": ""} if user == "fragment" else _policy(""))
    assert client.delete(f"{ADMIN}/schemas/s").status_code == 200
    assert client.get(f"{ADMIN}/schemas/s").status_code == 404


def test_every_user_is_listed_once_apis_first_then_operations_then_fragments(client: TestClient) -> None:
    _put(client, "policies/operation/calc:post", _policy(_validate("s")))
    _put(client, "policies/api/calc", _policy(_validate("s", "s"), _validate("s")))
    _put(client, "policy-fragments/frag", {"xml": _validate("s")})
    _put(client, "policies/api/other", _policy(_validate("s")))

    _refused(client.delete(f"{ADMIN}/schemas/s"), AZURE["refused"] + AZURE["many_users"])


def test_a_schema_named_through_a_named_value_is_in_use(client: TestClient) -> None:
    _put(client, "named-values/which", {"display_name": "which", "value": "s"})
    _put(client, "policies/api/calc", _policy(_validate("{{which}}")))

    _refused(client.delete(f"{ADMIN}/schemas/s"), AZURE["refused"] + AZURE["users"]["API"])


def test_a_backend_or_named_value_in_a_fragment_names_the_fragment(client: TestClient) -> None:
    _put(client, "backends/b", {"url": "http://192.0.2.1"})
    _put(client, "named-values/nv", {"display_name": "nv", "value": "v"})
    xml = (
        '<set-backend-service backend-id="b" />'
        '<set-header name="X" exists-action="override"><value>{{nv}}</value></set-header>'
    )
    _put(client, "policy-fragments/frag", {"xml": xml})

    _refused(client.delete(f"{ADMIN}/backends/b"), AZURE["backend_in_a_fragment"])
    _refused(client.delete(f"{ADMIN}/named-values/nv"), AZURE["named_value_in_a_fragment"])


def test_an_expression_is_not_a_schema_id(client: TestClient) -> None:
    saved = client.put(f"{ADMIN}/policies/api/calc", json=_policy(_validate("@(&quot;s&quot;)")))

    assert saved.status_code == 400
    assert AZURE["expression_saved"] in saved.text


@pytest.mark.parametrize("attribute", ["", ' schema-id="s"'])
def test_only_validate_content_takes_a_schema_id(client: TestClient, attribute: str) -> None:
    parameters = (
        '<validate-parameters specified-parameter-action="prevent" unspecified-parameter-action="ignore">'
        '<headers specified-parameter-action="ignore" unspecified-parameter-action="ignore">'
        f'<parameter name="X-A" action="prevent"{attribute} /></headers></validate-parameters>'
    )
    headers = (
        '<validate-headers specified-header-action="ignore" unspecified-header-action="ignore">'
        f'<header name="X-A" action="prevent"{attribute} /></validate-headers>'
    )
    for policy in (_policy(parameters), _policy("", headers)):
        saved = client.put(f"{ADMIN}/policies/api/calc", json=policy)
        assert saved.status_code == (400 if attribute else 200), saved.text
        assert ("The 'schema-id' attribute is not declared." in saved.text) is bool(attribute)


def test_a_schema_used_in_a_workspace_is_in_use() -> None:
    """Schemas have no workspace of their own, so isolation checks leave them alone."""
    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        workspaces={"w": {"display_name": "w", "policies_xml": _policy(_validate("s"))["xml"]}},
        global_schemas={"s": SCHEMA},
    )
    with TestClient(create_app(config=config)) as running:
        refused = running.delete(f"{ADMIN}/schemas/s", headers=OPERATOR)
    assert refused.status_code == 400, refused.text
