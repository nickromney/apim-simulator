"""OpenAPI import, as a live APIM stored it on 2026-12-08 (`fixtures/azure_openapi_import.json`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app
from app.openapi_import import ImportedOperation, parse_api_import

pytestmark = pytest.mark.contract("MGMT-OPENAPI-IMPORT")

FIXTURES = Path(__file__).parent / "fixtures"
CAPTURE = json.loads((FIXTURES / "azure_openapi_import.json").read_text())
POLICY = "<policies><inbound><base /></inbound><backend><base /></backend><outbound><base /></outbound></policies>"


def _stored(operation: ImportedOperation) -> dict:
    request = operation.request
    return {
        "display_name": operation.display_name,
        "description": operation.description,
        "method": operation.method,
        "url_template": operation.url_template,
        "template_parameters": [item.name for item in operation.template_parameters],
        "query_parameters": [item.name for item in request.query_parameters] if request else [],
        "headers": [item.name for item in request.headers] if request else [],
        "request_types": [item.content_type for item in request.representations] if request else [],
        "responses": [
            [
                item.status_code,
                item.description,
                [representation.content_type for representation in item.representations],
                [header.name for header in item.headers],
            ]
            for item in operation.responses
        ],
    }


def _documents():
    for version in CAPTURE["openapi"]["versions"]:
        yield pytest.param({**CAPTURE["openapi"]["document"], "openapi": version}, "openapi", id=version)
    yield pytest.param(CAPTURE["form"]["document"], "form", id="form")
    for name in ("petstore2", "petstore3"):
        yield pytest.param(json.loads((FIXTURES / "openapi" / f"{name}-2026-10-02.json").read_text()), name, id=name)


@pytest.mark.parametrize(("document", "captured"), list(_documents()))
def test_a_document_is_imported_as_azure_imported_it(document: dict, captured: str) -> None:
    content_format = "swagger-json" if "swagger" in document else "openapi+json"
    imported = parse_api_import(content_format=content_format, content_value=json.dumps(document))
    assert {item.name: _stored(item) for item in imported.operations} == CAPTURE[captured]["operations"]


def test_reimport_keeps_a_policy_by_operation_id_or_by_method_and_path() -> None:
    """The four imports made on the live service, and where each policy ended up."""

    def document() -> dict:
        return json.loads(json.dumps(CAPTURE["openapi"]["document"]))

    app = create_app(config=GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True)))
    with TestClient(app) as client:

        def reimport(spec: dict) -> dict[str, bool]:
            body = {"content_format": "openapi+json", "content_value": json.dumps(spec)}
            answer = client.post("/apim/management/apis/capture/import", headers=OPERATOR, json=body)
            assert answer.status_code == 200, answer.text
            operations = app.state.gateway_config.apis["capture"].operations
            return {name: operation.policies_xml is not None for name, operation in operations.items()}

        assert set(reimport(document())) == {"List-Pets", "createPet", "getPet", "delete-pets-id"}
        for operation in app.state.gateway_config.apis["capture"].operations.values():
            operation.policies_xml = POLICY
        assert all(reimport(document()).values())

        moved = document()
        moved["paths"]["/pets"]["post"]["operationId"] = "makePet"
        moved["paths"]["/cats/{id}"] = moved["paths"].pop("/pets/{id}")
        assert reimport(moved) == {"List-Pets": True, "makePet": True, "getPet": True, "delete-cats-id": False}

        back = document()
        back["paths"]["/pets"]["post"]["operationId"] = "renamedOnly"
        assert reimport(back) == {"List-Pets": True, "renamedOnly": True, "getPet": True, "delete-pets-id": False}


def test_an_operation_saved_in_another_case_is_the_same_operation() -> None:
    """Operations imported when IDs were lowered keep their ID, and with it what refers to them."""
    app = create_app(config=GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True)))
    body = {"content_format": "openapi+json", "content_value": json.dumps(CAPTURE["openapi"]["document"])}
    with TestClient(app) as client:
        client.post("/apim/management/apis/capture/import", headers=OPERATOR, json=body)
        operations = app.state.gateway_config.apis["capture"].operations
        operations["getpet"] = operations.pop("getPet")
        client.post("/apim/management/apis/capture/import", headers=OPERATOR, json=body)
    assert "getpet" in app.state.gateway_config.apis["capture"].operations
    assert "getPet" not in app.state.gateway_config.apis["capture"].operations
