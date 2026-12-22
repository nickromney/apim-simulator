"""What a live APIM's validate-content did with a schema on 2026-12-08.

The replies are in fixtures/azure_validate_content.json, as the gateway sent
them. Where the simulator differed: a schema-id does not make a content type one
the operation takes, a body with no schema to meet is not read at all, an empty
one is held to the schema, a comma may follow the last property, a refusal names
the path, the fault and the part of the schema, and a policy naming a schema the
service does not have is refused when saved.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR
from node_ids import plain

from app.config import (
    ApiConfig,
    GatewayConfig,
    GlobalSchemaConfig,
    OperationConfig,
    OperationRepresentationConfig,
    OperationRequestMetadataConfig,
)
from app.control_plane import ControlPlaneConfig
from app.main import create_app

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_validate_content.json").read_text())
SCHEMA = ' schema-id="order"'


def _post(body: str, *, content: str, declared: bool = True, content_type: str = "application/json") -> httpx.Response:
    policy = (
        '<policies><inbound><base /><validate-content unspecified-content-type-action="prevent" max-size="1024" '
        f'size-exceeded-action="prevent">{content}</validate-content></inbound><backend><forward-request /></backend>'
        "<outbound><base /></outbound><on-error><base /></on-error></policies>"
    )
    representations = [OperationRepresentationConfig(content_type="application/json")] if declared else []
    operation = OperationConfig(
        name="Order",
        method="POST",
        url_template="/",
        policies_xml=policy,
        request=OperationRequestMetadataConfig(representations=representations),
    )
    config = GatewayConfig(
        allow_anonymous=True,
        global_schemas={"order": GlobalSchemaConfig(value=json.dumps(CAPTURE["schema"]))},
        apis={
            "orders": ApiConfig(
                name="Orders",
                path="orders",
                upstream_base_url="http://upstream",
                subscription_required=False,
                operations={"create": operation},
            )
        },
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    with TestClient(create_app(config=config, http_client=http)) as client:
        return client.post("/orders/", content=body, headers={"Content-Type": content_type})


def _content(attributes: str = "") -> str:
    return f'<content type="application/json" validate-as="json" action="prevent"{attributes} />'


@pytest.mark.parametrize("case", CAPTURE["cases"], ids=lambda case: plain(f"{case['additional']}-{case['body']}"))
def test_a_body_is_held_to_the_schema_as_on_azure(case: dict) -> None:
    attributes = SCHEMA if case["additional"] else f'{SCHEMA} allow-additional-properties="false"'

    response = _post(case["body"], content=_content(attributes))

    assert response.status_code == case["status"]
    if case["response"]:
        assert response.json() == json.loads(case["response"])


@pytest.mark.parametrize("content", ["", _content(), _content(SCHEMA)])
def test_a_content_type_the_operation_does_not_declare_is_refused(content: str) -> None:
    response = _post('{"petId":1,"quantity":2}', content=content, declared=False)

    assert response.status_code == 400
    assert response.json()["message"] == "Unspecified content type application/json is not allowed."


@pytest.mark.parametrize("content", ["", _content()])
@pytest.mark.parametrize("body", ['{"petId":1}', "{bad"])
def test_a_declared_content_type_with_no_schema_passes_unread(content: str, body: str) -> None:
    assert _post(body, content=content).status_code == 200


def test_an_undeclared_type_is_refused_beside_a_declared_one() -> None:
    response = _post("{}", content=_content(SCHEMA), content_type="text/plain")

    assert response.json()["message"] == "Unspecified content type text/plain is not allowed."


@pytest.mark.parametrize("body", ['{"petId":1,"quantity":2,}', '{"petId":1,"quantity":2 , "to":{"name":"a,}",}\n}'])
def test_a_comma_may_follow_the_last_property(body: str) -> None:
    assert _post(body, content=_content(SCHEMA)).status_code == 200


@pytest.mark.parametrize("body", ["{,}", "[1,]", '{"petId":1,,}'])
def test_other_stray_commas_are_still_refused(body: str) -> None:
    assert _post(body, content=_content(SCHEMA)).status_code == 400


def test_an_empty_body_with_no_content_type_or_no_schema_passes() -> None:
    assert _post("", content=_content(SCHEMA), content_type="").status_code == 200
    assert _post("", content=_content()).status_code == 200


def _save(content: str, schemas: dict[str, GlobalSchemaConfig]) -> httpx.Response:
    # The document the live service refused, character for character up to the schema's name.
    policy = (
        '<policies><inbound><base /><validate-content unspecified-content-type-action="prevent" max-size="1024" '
        f'size-exceeded-action="prevent" errors-variable-name="e">{content}</validate-content></inbound>'
        "<backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
    )
    api = ApiConfig(name="Orders", path="orders", upstream_base_url="http://upstream")
    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        global_schemas=schemas,
        apis={"orders": api},
    )
    with TestClient(create_app(config=config)) as client:
        return client.put("/apim/management/policies/api/orders", headers=OPERATOR, json={"xml": policy})


def test_a_policy_naming_a_missing_schema_is_refused_when_saved() -> None:
    refused = _save(_content(' schema-id="simsample-none"'), {})

    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "Error in element 'validate-content' on line 1, column 29: The schema simsample-none does not exist."
    )


@pytest.mark.parametrize("content", [_content(SCHEMA), _content(), f"<!-- {_content(' schema-id="gone"')} -->"])
def test_a_policy_naming_a_schema_the_service_has_is_saved(content: str) -> None:
    saved = _save(content, {"order": GlobalSchemaConfig(value="{}")})

    assert saved.status_code == 200, saved.text
