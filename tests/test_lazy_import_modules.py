"""The importers of an API definition and of an OpenTofu state load when a request first needs one."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_lazy_imports import PLAIN_APP, _loaded, _modules_after, _run

TESTS = str(Path(__file__).resolve().parent)
KEY = {"APIM_CONTROL_PLANE_SIGNING_KEY": "synthetic-local-issuer-signing-key-32-bytes"}
IMPORT_MODULES = ("app.openapi_import", "app.terraform_import")

FIRST_USE = (
    "import sys\n"
    f"sys.path.insert(0, {TESTS!r})\n"
    "import app.main\n"
    "from fastapi.testclient import TestClient\n"
    "from management_auth import OPERATOR\n"
    "from app.config import GatewayConfig\n"
    "cfg = GatewayConfig.model_validate({'allow_anonymous': True, 'control_plane': {'enabled': True}})\n"
    "with TestClient(app.main.create_app(config=cfg)) as client:\n"
    f"    assert not any(name in sys.modules for name in {IMPORT_MODULES!r}), 'loaded before first use'\n"
    "    response = client.post(URL, headers=OPERATOR, json=BODY)\n"
    "    print(response.status_code, response.json().get('detail'))\n"
    "    print(MODULE in sys.modules)\n"
)


@pytest.mark.parametrize("module", IMPORT_MODULES)
def test_a_gateway_does_not_load_the_importers_when_it_starts(module: str) -> None:
    assert not _loaded(_modules_after(PLAIN_APP), module)


def _first_use(url: str, body: dict, module: str) -> list[str]:
    code = FIRST_USE.replace("URL", repr(url)).replace("BODY", repr(body)).replace("MODULE", repr(module))
    result = _run(code, env=KEY)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-2:]


def test_an_api_definition_import_loads_its_importer_and_works() -> None:
    document = {"openapi": "3.0.3", "info": {"title": "T", "version": "1"}, "paths": {"/a": {"get": {}}}}
    body = {"content_format": "openapi+json", "content_value": json.dumps(document), "path": "imp"}
    assert _first_use("/apim/management/apis/imp/import", body, "app.openapi_import") == ["200 None", "True"]


def test_a_bad_definition_is_still_refused_with_the_same_message() -> None:
    body = {"content_format": "openapi+json", "content_value": "not json", "path": "imp"}
    status, loaded = _first_use("/apim/management/apis/imp/import", body, "app.openapi_import")
    assert status.startswith("400 ") and "requires JSON content" in status
    assert loaded == "True"


def test_a_tofu_state_import_loads_its_importer_and_works() -> None:
    body = {"format_version": "1.0", "values": {"root_module": {}}}
    status, loaded = _first_use("/apim/management/import/tofu-show", body, "app.terraform_import")
    assert status.startswith("200 ")
    assert loaded == "True"
