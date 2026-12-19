"""Libraries only an import path needs are not loaded when the gateway starts."""

from __future__ import annotations

import subprocess
import sys

import pytest

from app.openapi_import import _load_api_document


def test_yaml_is_not_imported_when_the_gateway_starts() -> None:
    code = "import sys, app.main; print('yaml' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip().splitlines()[-1] == "False"


def test_a_yaml_document_is_still_read() -> None:
    assert _load_api_document("openapi: 3.0.3\ninfo:\n  title: T\n") == {"openapi": "3.0.3", "info": {"title": "T"}}


def test_a_json_document_does_not_need_yaml() -> None:
    assert _load_api_document('{"openapi": "3.0.3"}') == {"openapi": "3.0.3"}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("a: [unclosed", "API import document is not valid JSON or YAML"),
        ("- just\n- a list\n", "API import document must be an object"),
    ],
)
def test_a_bad_document_is_refused_as_before(raw: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _load_api_document(raw)


def _modules_after(code: str, env: dict[str, str] | None = None) -> set[str]:
    """The names in sys.modules when `code` has run in a fresh interpreter (a child that starts cold)."""
    import json
    import os

    script = f"import sys, json\n{code}\nprint(json.dumps(sorted(sys.modules)))"
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "APIM_"))}
    environment.update(env or {})
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, env=environment, timeout=120
    )
    return set(json.loads(result.stdout.strip().splitlines()[-1]))


def _loaded(modules: set[str], prefix: str) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for name in modules)


PLAIN_APP = "import app.main\napp.main.create_app()\n"
EXPORTER_PACKAGES = (
    "opentelemetry.sdk",
    "opentelemetry.exporter",
    "opentelemetry.instrumentation",
    "google.protobuf",
)


@pytest.mark.parametrize("package", [*EXPORTER_PACKAGES, "graphql"])
def test_a_gateway_with_no_collector_and_no_graphql_api_does_not_load_them(package: str) -> None:
    assert not _loaded(_modules_after(PLAIN_APP), package)


def _run(code: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    import os

    environment = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "APIM_"))}
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=environment, timeout=120, check=False
    )


def test_the_process_app_is_built_when_it_is_first_read_not_when_the_module_is_imported() -> None:
    code = (
        "import app.main\n"
        "assert 'app' not in vars(app.main)\n"
        "first = app.main.app\n"
        "assert app.main.app is first and vars(app.main)['app'] is first\n"
        "from app.main import app as imported\n"
        "assert imported is first\n"
        "try:\n"
        "    app.main.no_such_name\n"
        "except AttributeError as exc:\n"
        "    assert 'no_such_name' in str(exc)\n"
        "else:\n"
        "    raise SystemExit('AttributeError expected')\n"
        "print('ok')\n"
    )
    result = _run(code)
    assert result.stdout.strip().splitlines()[-1] == "ok", result.stderr


def test_a_bad_configuration_file_fails_when_the_process_app_is_read() -> None:
    environment = {"APIM_CONFIG_PATH": "/nonexistent/apim-config.json"}
    imported = _run("import app.main\nprint('imported')", env=environment)
    assert imported.stdout.strip() == "imported", imported.stderr
    read = _run("import app.main\napp.main.app", env=environment)
    assert read.returncode != 0
    assert "apim-config.json" in read.stderr


def test_an_otlp_endpoint_loads_the_exporters_at_start_up() -> None:
    modules = _modules_after(
        PLAIN_APP, env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_SDK_DISABLED": "false"}
    )
    for package in (
        "opentelemetry.sdk.trace",
        "opentelemetry.sdk.metrics",
        "opentelemetry.sdk.logs",
        "opentelemetry.exporter.otlp.proto.http.trace_exporter",
        "opentelemetry.instrumentation.fastapi",
        "opentelemetry.instrumentation.logging",
    ):
        assert _loaded(modules, package), package


def test_a_graphql_api_in_the_configuration_loads_graphql_at_start_up() -> None:
    code = (
        "from app.config import GatewayConfig, validate_policy_config\n"
        "cfg = GatewayConfig.model_validate({'apis': {'g': {'name': 'g', 'path': 'g', 'upstream_base_url': 'http://u.test',"
        " 'graphql': {'schema_document': 'type Query { a: String }'}}}})\n"
        "validate_policy_config(cfg)\n"
    )
    assert _loaded(_modules_after(code), "graphql")


def test_the_graphql_management_routes_load_graphql_when_they_are_used() -> None:
    code = (
        "import app.main\n"
        "from fastapi.testclient import TestClient\n"
        "from app.config import GatewayConfig\n"
        "cfg = GatewayConfig.model_validate({'allow_anonymous': True, 'control_plane': {'enabled': True},"
        " 'apis': {'g': {'name': 'g', 'path': 'g', 'upstream_base_url': 'http://u.test'}}})\n"
        "app_ = app.main.create_app(config=cfg)\n"
        "assert 'graphql' not in sys.modules\n"
        "import jwt, time\n"
        "now = int(time.time())\n"
        "token = jwt.encode({'sub': 'o', 'iss': 'https://local-issuer.example.test', 'aud': 'apim-management', 'iat': now,"
        " 'exp': now + 600, 'roles': ['contributor']}, 'synthetic-local-issuer-signing-key-32-bytes', algorithm='HS256')\n"
        "with TestClient(app_) as client:\n"
        "    response = client.put('/apim/management/apis/g/graphql', json={'schema_document': 'type Query { a: String }'},"
        " headers={'Authorization': 'Bearer ' + token})\n"
        "    assert response.status_code == 200, response.text\n"
    )
    environment = {"APIM_CONTROL_PLANE_SIGNING_KEY": "synthetic-local-issuer-signing-key-32-bytes"}
    assert _loaded(_modules_after(code, env=environment), "graphql")
