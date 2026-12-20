from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import token

from app.cli import main
from app.config import (
    ApiConfig,
    GatewayConfig,
    OperationConfig,
    ProductConfig,
    RouteConfig,
)
from app.control_plane import ControlPlaneConfig, LocalClientConfig
from app.main import create_app
from app.policy_format import as_azure_returns
from app.urls import http_url

TOKEN = token(roles=["contributor"])
BASE_URL = "http://testserver"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _backend_handler(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


def _build_app(config: GatewayConfig):
    return create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(_backend_handler)))


def _management_config() -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(
            enabled=True, local_clients={"cli": LocalClientConfig(secret="cli-secret", roles=["contributor"])}
        ),
        apis={
            "weather": ApiConfig(
                subscription_required=False,
                name="weather",
                path="weather",
                upstream_base_url=http_url("upstream"),
                products=["starter"],
                operations={
                    "current": OperationConfig(name="current", method="GET", url_template="/current"),
                },
            )
        },
        products={"starter": ProductConfig(name="Starter")},
    )


def _replay_config() -> GatewayConfig:
    return GatewayConfig(
        allow_anonymous=True,
        trace_enabled=True,
        trace_allow_unauthenticated=True,
        control_plane=ControlPlaneConfig(
            enabled=True, local_clients={"cli": LocalClientConfig(secret="cli-secret", roles=["contributor"])}
        ),
        routes=[
            RouteConfig(
                name="r1",
                path_prefix="/api",
                upstream_base_url=http_url("upstream"),
                upstream_path_prefix="/api",
            )
        ],
    )


def test_status_summary_apis_products(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "status"], transport=transport)
        assert exit_code == 0
        status_payload = json.loads(capsys.readouterr().out)
        assert status_payload["service"]["name"] == "apim-simulator"
        assert status_payload["counts"]["apis"] == 1
        assert status_payload["counts"]["products"] == 1

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "summary"], transport=transport)
        assert exit_code == 0
        summary_payload = json.loads(capsys.readouterr().out)
        assert summary_payload["routes"][0]["name"] == "weather:current"
        assert summary_payload["gateway_policy_scope"] == {"scope_type": "gateway", "scope_name": "gateway"}

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "apis"], transport=transport)
        assert exit_code == 0
        apis_payload = json.loads(capsys.readouterr().out)
        assert [api["id"] for api in apis_payload] == ["weather"]

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "api", "weather"], transport=transport)
        assert exit_code == 0
        api_payload = json.loads(capsys.readouterr().out)
        assert api_payload["path"] == "weather"

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "operations", "weather"], transport=transport
        )
        assert exit_code == 0
        operations_payload = json.loads(capsys.readouterr().out)
        assert [op["id"] for op in operations_payload] == ["current"]

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "products"], transport=transport)
        assert exit_code == 0
        products_payload = json.loads(capsys.readouterr().out)
        assert [product["id"] for product in products_payload] == ["starter"]

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "product", "starter"], transport=transport)
        assert exit_code == 0
        product_payload = json.loads(capsys.readouterr().out)
        assert product_payload["name"] == "Starter"

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "subscriptions"], transport=transport)
        assert exit_code == 0
        assert json.loads(capsys.readouterr().out) == []


def test_replay_creates_a_trace_and_trace_lookup_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_replay_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "replay", "/api/health"],
            transport=transport,
        )
        assert exit_code == 0
        replay_payload = json.loads(capsys.readouterr().out)
        assert replay_payload["response"]["status_code"] == 200
        trace_id = replay_payload["trace_id"]
        assert trace_id

        # The trace lookup is a public endpoint -- no token is passed here on purpose.
        exit_code = main(["--base-url", BASE_URL, "trace", trace_id], transport=transport)
        assert exit_code == 0
        trace_payload = json.loads(capsys.readouterr().out)
        assert trace_payload["trace_id"] == trace_id

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "traces"], transport=transport)
        assert exit_code == 0
        traces_payload = json.loads(capsys.readouterr().out)
        assert traces_payload["items"][0]["trace_id"] == trace_id


def test_trace_lookup_for_unknown_id_is_a_404_error(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_replay_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(["--base-url", BASE_URL, "trace", "does-not-exist"], transport=transport)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: 404" in captured.err


def test_replay_of_a_management_path_is_a_400_error(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_replay_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "replay", "/apim/management/status"],
            transport=transport,
        )

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: 400" in captured.err


def test_wrong_token_is_a_401_error_with_exit_code_1(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", "wrong-token", "status"],
            transport=transport,
        )

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    # The gateway's own access log shares this stderr, so assert the CLI's line
    # is present rather than that it is the only thing written.
    assert "error: 401 Invalid or expired identity token" in captured.err


def test_missing_token_is_a_401_error_with_exit_code_1(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APIM_BEARER_TOKEN", raising=False)
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(["--base-url", BASE_URL, "status"], transport=transport)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "error: 401 A signed bearer token is required" in captured.err


def test_policy_get_and_set_round_trip(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "policy", "api", "weather"], transport=transport
        )
        assert exit_code == 0
        initial_payload = json.loads(capsys.readouterr().out)
        assert initial_payload == {
            "scope_type": "api",
            "scope_name": "weather",
            "xml": as_azure_returns("<policies><inbound /><backend /><outbound /><on-error /></policies>"),
        }

        xml_via_flag = (
            "<policies><inbound><base /></inbound><backend><base /></backend>"
            "<outbound><base /></outbound><on-error><base /></on-error></policies>"
        )
        exit_code = main(
            [
                "--base-url",
                BASE_URL,
                "--bearer-token",
                TOKEN,
                "set-policy",
                "api",
                "weather",
                "--xml",
                xml_via_flag,
            ],
            transport=transport,
        )
        assert exit_code == 0
        set_payload = json.loads(capsys.readouterr().out)
        assert set_payload["xml"] == as_azure_returns(xml_via_flag)

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "policy", "api", "weather"], transport=transport
        )
        assert exit_code == 0
        assert json.loads(capsys.readouterr().out)["xml"] == as_azure_returns(xml_via_flag)

        xml_via_file = (
            '<policies><inbound><set-header name="x-test" exists-action="override">'
            "<value>1</value></set-header></inbound><backend><base /></backend>"
            "<outbound><base /></outbound><on-error><base /></on-error></policies>"
        )
        policy_file = tmp_path / "policy.xml"
        policy_file.write_text(xml_via_file, encoding="utf-8")

        exit_code = main(
            [
                "--base-url",
                BASE_URL,
                "--bearer-token",
                TOKEN,
                "set-policy",
                "api",
                "weather",
                "--file",
                str(policy_file),
            ],
            transport=transport,
        )
        assert exit_code == 0
        file_set_payload = json.loads(capsys.readouterr().out)
        assert file_set_payload["xml"] == as_azure_returns(xml_via_file)

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "policy", "api", "weather"], transport=transport
        )
        assert exit_code == 0
        assert json.loads(capsys.readouterr().out)["xml"] == as_azure_returns(xml_via_file)


def test_import_openapi_from_local_file(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)
    openapi_path = REPO_ROOT / "examples" / "mock-backend" / "openapi.json"

    with TestClient(app):
        exit_code = main(
            [
                "--base-url",
                BASE_URL,
                "--bearer-token",
                TOKEN,
                "import-openapi",
                "mock-backend",
                "--file",
                str(openapi_path),
                "--api-name",
                "Mock Backend",
                "--api-path",
                "mock-backend",
            ],
            transport=transport,
        )
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["api"]["path"] == "mock-backend"
        # APIM selects HTTPS servers; this local sample advertises only HTTP.
        assert payload["api"]["upstream_base_url"] == ""
        assert sorted(op["id"] for op in payload["api"]["operations"]) == ["echo", "health"]
        assert payload["import"]["operation_count"] == 2


def test_put_api_round_trip(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "api", "weather"], transport=transport)
        assert exit_code == 0
        api_payload = json.loads(capsys.readouterr().out)

        api_file = tmp_path / "weather.json"
        api_file.write_text(json.dumps(api_payload), encoding="utf-8")

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "put-api", "weather", "--file", str(api_file)],
            transport=transport,
        )
        assert exit_code == 0
        put_payload = json.loads(capsys.readouterr().out)
        assert put_payload["path"] == api_payload["path"]
        assert put_payload["upstream_base_url"] == api_payload["upstream_base_url"]
        assert [op["id"] for op in put_payload["operations"]] == ["current"]


def test_delete_api_requires_yes_flag(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "delete-api", "weather"], transport=transport
        )
        assert exit_code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "error: refusing to delete API 'weather' without --yes" in captured.err

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "delete-api", "weather", "--yes"],
            transport=transport,
        )
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"deleted": True, "api_id": "weather", "remaining": 0}

        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "api", "weather"], transport=transport)
        assert exit_code == 1
        assert "error: 404" in capsys.readouterr().err


def test_put_api_file_errors_are_reported_clearly(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        missing_path = tmp_path / "missing.json"
        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "put-api", "weather", "--file", str(missing_path)],
            transport=transport,
        )
        assert exit_code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert f"error: could not read {missing_path}" in captured.err

        invalid_json_path = tmp_path / "invalid.json"
        invalid_json_path.write_text("{not valid json", encoding="utf-8")
        exit_code = main(
            [
                "--base-url",
                BASE_URL,
                "--bearer-token",
                TOKEN,
                "put-api",
                "weather",
                "--file",
                str(invalid_json_path),
            ],
            transport=transport,
        )
        assert exit_code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert f"error: invalid JSON in {invalid_json_path}" in captured.err


def test_put_product_and_delete_product_round_trip(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)

    with TestClient(app):
        exit_code = main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "product", "starter"], transport=transport)
        assert exit_code == 0
        product_payload = json.loads(capsys.readouterr().out)

        product_file = tmp_path / "starter.json"
        product_file.write_text(json.dumps(product_payload), encoding="utf-8")

        exit_code = main(
            [
                "--base-url",
                BASE_URL,
                "--bearer-token",
                TOKEN,
                "put-product",
                "starter",
                "--file",
                str(product_file),
            ],
            transport=transport,
        )
        assert exit_code == 0
        put_payload = json.loads(capsys.readouterr().out)
        assert put_payload["name"] == product_payload["name"]
        assert put_payload["state"] == product_payload["state"]

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "delete-product", "starter"], transport=transport
        )
        assert exit_code == 1
        assert "without --yes" in capsys.readouterr().err

        exit_code = main(
            ["--base-url", BASE_URL, "--bearer-token", TOKEN, "delete-product", "starter", "--yes"],
            transport=transport,
        )
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"deleted": True, "product_id": "starter", "remaining": 0}


def test_unknown_subcommand_is_an_argparse_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["not-a-real-command"])

    assert exc_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_missing_command_is_an_argparse_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main([])

    assert exc_info.value.code == 2


def test_offline_discovery_and_preview_never_contact_server(capsys: pytest.CaptureFixture[str]) -> None:
    def reject_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"offline command sent {request.method} {request.url}")

    transport = httpx.MockTransport(reject_request)
    assert main(["commands"], transport=transport) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert catalog["schema_version"] == 1
    assert catalog["commands"]["replay"]["effect"] == "execute"
    assert catalog["commands"]["delete-api"]["requires_confirmation"] is True
    assert main(["--bearer-token", "secret-test-key", "--dry-run", "delete-api", "weather"], transport=transport) == 0
    output = capsys.readouterr().out
    assert "secret-test-key" not in output
    plan = json.loads(output)
    assert plan["base_url"] == "http://localhost:8000"
    assert plan["method"] == "DELETE"
    assert plan["path"] == "/apim/management/apis/weather"
    assert plan["requires_confirmation"] is True


def test_preview_matches_execution_request(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    payload = {"name": "Weather", "path": "weather"}
    source = tmp_path / "api.json"
    source.write_text(json.dumps(payload))
    args = ["put-api", "weather", "--file", str(source)]
    assert main(["--dry-run", *args]) == 0
    plan = json.loads(capsys.readouterr().out)
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    assert main(args, transport=httpx.MockTransport(handler)) == 0
    request = requests[0]
    assert request.method == plan["method"]
    assert request.url.path == plan["path"]
    assert json.loads(request.content) == plan["body"] == payload


def test_preview_reports_missing_payload_file(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["--dry-run", "put-api", "weather", "--file", str(tmp_path / "missing.json")]) == 1
    assert "could not read" in capsys.readouterr().err


def test_effective_policy_cli_uses_product_context(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    with TestClient(app):
        assert (
            main(
                [
                    "--base-url",
                    BASE_URL,
                    "--bearer-token",
                    TOKEN,
                    "policy",
                    "--effective",
                    "--product-id",
                    "starter",
                    "api",
                    "weather",
                ],
                transport=httpx.ASGITransport(app=app),
            )
            == 0
        )
    result = json.loads(capsys.readouterr().out)
    assert result["effective"] is True
    assert result["product_id"] == "starter"
    assert "<policies>" in result["xml"]


@pytest.mark.parametrize("preview", [[], ["--dry-run"]])
def test_product_context_requires_effective_policy(preview: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*preview, "policy", "--product-id", "starter", "api", "weather"]) == 1
    assert "--product-id requires --effective" in capsys.readouterr().err


def test_preview_omits_url_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--base-url", "http://operator:password@localhost:8000", "--dry-run", "status"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["base_url"] == "http://localhost:8000"


def test_inspect_collects_metadata_from_application(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    with TestClient(app):
        assert (
            main(["--base-url", BASE_URL, "--bearer-token", TOKEN, "inspect"], transport=httpx.ASGITransport(app=app))
            == 0
        )
    report = json.loads(capsys.readouterr().out)
    assert report["schema_version"] == 1
    assert report["atomic"] is False
    assert report["complete"] is True
    assert report["observations"]["apis"]["body"][0]["id"] == "weather"
    assert set(report["observations"]) == {"health", "status", "service", "apis", "products"}


def test_inspect_preserves_denied_access_without_hiding_health(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    with TestClient(app):
        assert (
            main(
                ["--base-url", BASE_URL, "--bearer-token", "invalid-key", "inspect"],
                transport=httpx.ASGITransport(app=app),
            )
            == 1
        )
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] is False
    assert report["observations"]["health"]["status_code"] == 200
    assert report["observations"]["apis"]["status_code"] == 401


def test_inspect_preserves_transport_and_non_json_failures(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status"):
            raise httpx.ConnectError("secret-test-key", request=request)
        if request.url.path.endswith("/service"):
            return httpx.Response(502, text="backend unavailable")
        return httpx.Response(200, json={"ok": True})

    assert main(["--bearer-token", "secret-test-key", "inspect"], transport=httpx.MockTransport(handler)) == 1
    output = capsys.readouterr().out
    assert "secret-test-key" not in output
    report = json.loads(output)
    assert report["complete"] is False
    assert report["observations"]["status"]["error"] == "transport_error"
    assert report["observations"]["service"]["body"] == "backend unavailable"
    assert report["observations"]["products"]["status_code"] == 200


def test_inspect_preview_is_offline(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("preview contacted server")

    assert main(["--dry-run", "inspect"], transport=httpx.MockTransport(handler)) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["atomic"] is False
    assert len(plan["requests"]) == 5
    assert all(request["method"] == "GET" for request in plan["requests"])


def test_bearer_token_sends_only_authorization_for_management_and_inspection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APIM_CLIENT_ID", "ambient")
    monkeypatch.setenv("APIM_CLIENT_SECRET", "ambient-secret")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    assert main(["--bearer-token", "scoped-token", "status"], transport=transport) == 0
    assert main(["--bearer-token", "scoped-token", "inspect"], transport=transport) == 0
    assert requests[0].headers["authorization"] == "Bearer scoped-token"
    assert "authorization" not in requests[1].headers
    for request in requests[2:]:
        assert request.headers["authorization"] == "Bearer scoped-token"
    assert "scoped-token" not in capsys.readouterr().out


def test_explicit_client_takes_precedence_over_an_environment_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APIM_BEARER_TOKEN", "environment-token")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/apim/oauth2/v2.0/token":
            return httpx.Response(200, json={"access_token": "client-token"})
        return httpx.Response(403, json={"detail": "environment-token client-token client-secret rejected"})

    transport = httpx.MockTransport(handler)
    assert main(["status"], transport=transport) == 1
    assert requests[-1].headers["authorization"] == "Bearer environment-token"
    assert "environment-token" not in capsys.readouterr().err
    assert main(["--client-id", "c", "--client-secret", "client-secret", "status"], transport=transport) == 1
    assert requests[-1].headers["authorization"] == "Bearer client-token"
    errors = capsys.readouterr().err
    assert "client-token" not in errors and "client-secret" not in errors


def test_local_client_signs_in_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("APIM_CLIENT_ID", "cli")
    monkeypatch.setenv("APIM_CLIENT_SECRET", "cli-secret")
    app = _build_app(_management_config())
    with TestClient(app):
        assert main(["--base-url", BASE_URL, "apis"], transport=httpx.ASGITransport(app=app)) == 0
    assert [api["id"] for api in json.loads(capsys.readouterr().out)] == ["weather"]


def test_wrong_client_secret_is_reported_without_disclosure(capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    args = ["--base-url", BASE_URL, "--client-id", "cli", "--client-secret", "wrong-secret", "apis"]
    with TestClient(app):
        assert main(args, transport=httpx.ASGITransport(app=app)) == 1
    errors = capsys.readouterr().err
    assert "could not get a token: 401" in errors and "wrong-secret" not in errors


def test_unreachable_token_endpoint_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route for client-secret", request=request)

    args = ["--client-id", "c", "--client-secret", "client-secret", "apis"]
    assert main(args, transport=httpx.MockTransport(handler)) == 2
    errors = capsys.readouterr().err
    assert "could not reach simulator" in errors and "client-secret" not in errors


@pytest.mark.parametrize(
    "args",
    [
        ["--client-id", "c", "--client-secret", "secret-key", "--bearer-token", "secret-token"],
        ["--client-secret", "secret-key"],
        ["--client-id", "c"],
    ],
)
def test_conflicting_or_partial_credentials_fail_without_disclosure(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main([*args, "status"])
    errors = capsys.readouterr().err
    assert "secret-key" not in errors and "secret-token" not in errors


def test_dry_run_never_shows_credentials(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("APIM_CLIENT_SECRET", "secret-key")
    monkeypatch.setenv("APIM_BEARER_TOKEN", "secret-token")
    assert main(["--dry-run", "status"]) == 0
    assert main(["commands"]) == 0
    assert main(["--bearer-token", "secret-token", "--dry-run", "status"]) == 0
    output = capsys.readouterr().out
    assert "secret-key" not in output and "secret-token" not in output


def test_inspect_redacts_escaped_credentials_in_error_body(capsys: pytest.CaptureFixture[str]) -> None:
    secret = 'abc"def'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": [secret], secret: "denied"})

    assert main(["--bearer-token", secret, "inspect"], transport=httpx.MockTransport(handler)) == 1
    output = capsys.readouterr().out
    assert secret not in output
    assert json.loads(output)["observations"]["status"]["body"] == {"detail": ["[redacted]"], "[redacted]": "denied"}


@pytest.mark.parametrize("token", ["tökén", "line\nbreak", ""])
def test_invalid_bearer_token_fails_without_disclosure(token: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--bearer-token", token, "status"]) == 1
    output = capsys.readouterr()
    assert "visible ASCII" in output.err
    if token:
        assert token not in output.err


@pytest.mark.parametrize("flag", ["--client-secret", "--bearer-token", "--client-s", "--bearer-t"])
@pytest.mark.parametrize("inline", [False, True])
def test_misplaced_credential_option_does_not_echo_secret(
    flag: str, inline: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [f"{flag}=sensitive-token"] if inline else [flag, "sensitive-token"]
    with pytest.raises(SystemExit):
        main(["apis", *args])
    error = capsys.readouterr().err
    assert "credential options must precede the command" in error
    assert "sensitive-token" not in error


def test_policy_plan_and_guarded_apply(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    source = tmp_path / "policy.xml"
    source.write_text("<policies />", encoding="utf-8")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"etag": '"v1"', "diff": "change"})
        return httpx.Response(412, json={"detail": "policy changed"})

    transport = httpx.MockTransport(handler)
    args = ["weather", "--file", str(source)]
    assert main(["--bearer-token", "token", "plan-policy", *args], transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["etag"] == '"v1"'
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/apim/management/policies/api/weather"
    assert requests[0].headers["authorization"] == "Bearer token"
    assert json.loads(requests[0].content) == {"xml": "<policies />"}
    apply = ["apply-policy", *args, "--if-match", '"v1"']
    assert main(["--dry-run", *apply], transport=transport) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["headers"] == {"If-Match": '"v1"'}
    assert main(apply, transport=transport) == 1
    assert "412 policy changed" in capsys.readouterr().err
    assert requests[1].headers["if-match"] == plan["headers"]["If-Match"]


def test_api_artifact_commands(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    artifact = {
        "schema_version": 1,
        "openapi": {"openapi": "3.0.0", "paths": {"/z": {"get": {}}, "/a": {"get": {}}}},
        "api_policy": None,
        "operation_policies": {},
    }
    source = tmp_path / "api.json"
    source.write_text(json.dumps(artifact), encoding="utf-8")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"api_id": "weather", "etag": '"v1"', "diff": {}})
        return httpx.Response(200, json=artifact)

    transport = httpx.MockTransport(handler)
    assert main(["--bearer-token", "secret", "extract-api", "weather"], transport=transport) == 0
    extracted = capsys.readouterr().out
    assert json.loads(extracted) == artifact
    assert extracted == json.dumps(artifact, indent=2) + "\n"
    assert list(json.loads(extracted)["openapi"]["paths"]) == ["/z", "/a"]
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/apim/management/apis/weather/artifacts"
    args = ["weather", "--file", str(source), "--upstream-base-url", "https://example.test"]
    assert main(["plan-api", *args], transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["etag"] == '"v1"'
    assert requests[1].method == "POST"
    assert json.loads(requests[1].content) == {"artifact": artifact, "upstream_base_url": "https://example.test"}
    apply = ["apply-api", "weather", "--file", str(source), "--if-match", '"v1"']
    assert main(["--dry-run", *apply], transport=transport) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["headers"] == {"If-Match": '"v1"'}
    assert preview["body"] == {"artifact": artifact}
    assert main(apply, transport=transport) == 0
    assert json.loads(capsys.readouterr().out) == artifact
    assert requests[2].method == "PUT"
    assert requests[2].headers["if-match"] == '"v1"'
    assert json.loads(requests[2].content) == preview["body"]


def test_api_artifact_invalid_input_and_catalog(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    source = tmp_path / "api.json"
    source.write_text("[]", encoding="utf-8")
    assert main(["--dry-run", "plan-api", "weather", "--file", str(source)]) == 1
    assert "must contain a JSON object" in capsys.readouterr().err
    source.write_text("{}", encoding="utf-8")
    assert main(["apply-api", "weather", "--file", str(source), "--if-match", "*"]) == 1
    assert "specific strong quoted ETag" in capsys.readouterr().err
    assert main(["commands"]) == 0
    commands = json.loads(capsys.readouterr().out)["commands"]
    assert commands["extract-api"]["effect"] == commands["plan-api"]["effect"] == "read"
    assert commands["apply-api"]["effect"] == "write"


@pytest.mark.parametrize("etag", ["*", 'W/"v1"', "v1", '"a", "b"', '"a\nb"'])
def test_apply_policy_rejects_non_specific_etag(etag: str, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    source = tmp_path / "policy.xml"
    source.write_text("<policies />", encoding="utf-8")
    for preview in ([], ["--dry-run"]):
        assert main([*preview, "apply-policy", "weather", "--file", str(source), "--if-match", etag]) == 1
        assert "specific strong quoted ETag" in capsys.readouterr().err


def test_product_artifact_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "artifact.json"
    overrides = tmp_path / "overrides.json"
    artifact.write_text('{"z": 1, "a": 2}')
    overrides.write_text('{"named_values": {"token": "secret-value"}}')
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"diff": "reviewed", "override_ids": ["token"]})

    transport = httpx.MockTransport(handler)
    assert main(["extract-product", "starter"], transport=transport) == 0
    capsys.readouterr()
    assert requests[-1].method == "GET"
    assert requests[-1].url.path == "/apim/management/products/starter/artifacts"
    for command, method in (("plan-product", "POST"), ("apply-product", "PUT")):
        args = ["--bearer-token", TOKEN, command, "starter", "--file", str(artifact), "--overrides", str(overrides)]
        if command == "apply-product":
            args += ["--if-match", '"etag"']
        assert main(args, transport=transport) == 0
        assert json.loads(capsys.readouterr().out)["diff"] == "reviewed"
        request = requests[-1]
        assert request.method == method
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert list(json.loads(request.content)["artifact"]) == ["z", "a"]
        assert json.loads(request.content)["overrides"]["named_values"]["token"] == "secret-value"
        if command == "apply-product":
            assert request.headers["If-Match"] == '"etag"'

    assert main(["--dry-run", "plan-product", "starter", "--file", str(artifact), "--overrides", str(overrides)]) == 0
    preview = capsys.readouterr().out
    assert "secret-value" not in preview
    assert json.loads(preview)["body"]["overrides"] == "[redacted]"


def test_product_artifact_error_does_not_echo_overrides(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "artifact.json"
    overrides = tmp_path / "overrides.json"
    artifact.write_text("{}")
    overrides.write_text('{"named_values": {"token": "secret-value"}}')
    transport = httpx.MockTransport(lambda _: httpx.Response(422, json={"detail": [{"input": "secret-value"}]}))
    assert (
        main(["plan-product", "starter", "--file", str(artifact), "--overrides", str(overrides)], transport=transport)
        == 1
    )
    assert "secret-value" not in capsys.readouterr().err


def test_product_artifact_error_shows_safe_dependency_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    artifact = tmp_path / "artifact.json"
    overrides = tmp_path / "overrides.json"
    artifact.write_text('{"backends": {"orders": {}}}')
    overrides.write_text('{"named_values": {"token": "secret-value"}}')
    args = ["plan-product", "starter", "--file", str(artifact), "--overrides", str(overrides)]
    safe = httpx.MockTransport(lambda _: httpx.Response(400, json={"detail": "Backend orders requires an override"}))
    assert main(args, transport=safe) == 1
    assert "Backend orders requires an override" in capsys.readouterr().err
    malicious = httpx.MockTransport(lambda _: httpx.Response(400, json={"detail": "secret-value"}))
    assert main(args, transport=malicious) == 1
    assert "secret-value" not in capsys.readouterr().err


def test_service_artifact_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    overrides = tmp_path / "overrides.json"
    artifact.write_text('{"apis": {"orders": {}}}')
    overrides.write_text('{"named_values": {"token": "secret-value"}}')
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"override_ids": ["token"]})

    transport = httpx.MockTransport(handler)
    assert main(["extract-service"], transport=transport) == 0
    capsys.readouterr()
    assert requests[-1].method == "GET"
    assert requests[-1].url.path == "/apim/management/service/artifacts"
    for command, method in (("plan-service", "POST"), ("apply-service", "PUT")):
        args = [command, "--file", str(artifact), "--overrides", str(overrides)]
        if command == "apply-service":
            args += ["--if-match", '"etag"']
        assert main(args, transport=transport) == 0
        assert json.loads(capsys.readouterr().out) == {"override_ids": ["token"]}
        request = requests[-1]
        assert request.method == method
        assert request.url.path == "/apim/management/service/artifacts"
        assert json.loads(request.content) == {
            "artifact": {"apis": {"orders": {}}},
            "overrides": {"named_values": {"token": "secret-value"}},
        }
        if command == "apply-service":
            assert request.headers["If-Match"] == '"etag"'
        assert main(["--dry-run", *args], transport=transport) == 0
        preview = capsys.readouterr().out
        assert "secret-value" not in preview
        assert json.loads(preview)["body"]["overrides"] == "[redacted]"


def test_service_git_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Git hooks export GIT_DIR (and from a linked worktree, more), which would
    # point both this helper and the CLI's own git calls at the real repository
    # instead of tmp_path. Clear them so the scratch repo is the only target.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", "/dev/null")
    artifact = tmp_path / "service.json"
    artifact.write_text('{"apis": {"old": {}}}')
    git("add", "service.json")
    git("commit", "-qm", "baseline")
    baseline = git("rev-parse", "HEAD")
    artifact.write_text('{"apis": {"new": {}}}')
    git("add", "service.json")
    git("commit", "-qm", "desired")
    desired = git("rev-parse", "HEAD")
    artifact.write_text('{"apis": {"uncommitted": {}}}')
    monkeypatch.chdir(tmp_path)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"changes": []})

    args = ["plan-service", "--file", "service.json", "--git-ref", "HEAD", "--baseline-ref", baseline, "--prune"]
    transport = httpx.MockTransport(handler)
    assert main(args, transport=transport) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["inputs"]["artifact"]["commit"] == desired
    assert result["inputs"]["baseline"]["commit"] == baseline
    assert json.loads(requests[-1].content) == {
        "artifact": {"apis": {"new": {}}},
        "baseline": {"apis": {"old": {}}},
        "prune": True,
    }
    assert main(["--dry-run", *args], transport=transport) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["inputs"] == result["inputs"]
    assert preview["body"] == json.loads(requests[-1].content)
    assert git("rev-parse", "HEAD") == desired
    assert "uncommitted" in artifact.read_text()

    for path, ref in (("../service.json", "HEAD"), ("service.json", "missing-ref"), ("missing.json", "HEAD")):
        assert main(["--dry-run", "plan-service", "--file", path, "--git-ref", ref]) == 1
        assert "error:" in capsys.readouterr().err


def test_service_artifact_errors_hide_override_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    overrides = tmp_path / "overrides.json"
    artifact.write_text('{"backends": {"orders": {}}}')
    overrides.write_text('{"named_values": {"token": "secret-value"}}')
    args = ["plan-service", "--file", str(artifact), "--overrides", str(overrides)]
    for status, detail in ((422, [{"input": "secret-value"}]), (400, "secret-value")):
        transport = httpx.MockTransport(
            lambda _, status=status, detail=detail: httpx.Response(status, json={"detail": detail})
        )
        assert main(args, transport=transport) == 1
        assert "secret-value" not in capsys.readouterr().err
    transport = httpx.MockTransport(
        lambda _: httpx.Response(400, json={"detail": "Backend orders requires an override"})
    )
    assert main(args, transport=transport) == 1
    assert "Backend orders requires an override" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["plan-service", "apply-service"])
def test_service_artifact_prune_requires_baseline_and_sends_it(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    artifact = tmp_path / "service.json"
    baseline = tmp_path / "previous.json"
    artifact.write_text('{"apis": {}}')
    baseline.write_text('{"apis": {"old": {}}}')
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    args = [command, "--file", str(artifact), "--prune"]
    if command == "apply-service":
        args += ["--if-match", '"etag"']
    assert main(args, transport=transport) == 1
    assert "--prune requires --baseline" in capsys.readouterr().err
    assert not requests
    args += ["--baseline", str(baseline)]
    assert main(args, transport=transport) == 0
    capsys.readouterr()
    assert json.loads(requests[-1].content) == {
        "artifact": {"apis": {}},
        "baseline": {"apis": {"old": {}}},
        "prune": True,
    }
    assert main(["--dry-run", *args], transport=transport) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["body"]["baseline"] == {"apis": {"old": {}}}
    assert plan["body"]["prune"] is True
    assert plan["effect"] == ("read" if command == "plan-service" else "write")


@pytest.mark.parametrize("command", ["plan-service", "apply-service"])
def test_service_artifact_reviewed_flag(command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text('{"apis": {}}')
    args = ["--dry-run", command, "--file", str(artifact), "--reviewed"]
    if command == "apply-service":
        args += ["--if-match", '"etag"']
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["body"]["reviewed"] is True


def test_service_artifact_error_shows_safe_service_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    message = "API product links must reference bundle products"
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json={"detail": message}))
    assert main(["plan-service", "--file", str(artifact)], transport=transport) == 1
    assert message in capsys.readouterr().err


def test_service_prune_error_shows_stale_plan_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    message = "The configuration or plan changed. Plan again before applying."
    transport = httpx.MockTransport(lambda _: httpx.Response(412, json={"detail": message}))
    args = ["apply-service", "--file", str(artifact), "--baseline", str(artifact), "--prune", "--if-match", '"etag"']
    assert main(args, transport=transport) == 1
    assert message in capsys.readouterr().err


def test_service_apply_receipt_success_and_secrecy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    baseline = tmp_path / "baseline.json"
    overrides = tmp_path / "overrides.json"
    receipt = tmp_path / "receipt.json"
    artifact.write_text('{"apis":{"z":{},"a":{}}}')
    baseline.write_text('{"apis":{}}')
    overrides.write_text('{"named_values":{"secret":"override-secret"}}')
    args = [
        "--base-url",
        "http://user:password@localhost:8000?token=query-secret#fragment-secret",
        "--bearer-token",
        "token-secret",
        "apply-service",
        "--file",
        str(artifact),
        "--baseline",
        str(baseline),
        "--overrides",
        str(overrides),
        "--prune",
        "--reviewed",
        "--if-match",
        '"old"',
        "--receipt",
        str(receipt),
    ]
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"result": "ok"}, headers={"ETag": '"new"'}))
    assert main(["--dry-run", *args], transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["receipt"] == str(receipt)
    assert not receipt.exists()
    assert main(args, transport=transport) == 0
    assert json.loads(capsys.readouterr().out) == {"result": "ok"}
    data = json.loads(receipt.read_text())
    assert data["target_url"] == "http://localhost:8000"
    assert data["etag"] == '"new"'
    assert data["prune"] and data["reviewed"]
    assert len(data["baseline_sha256"]) == 64
    assert receipt.stat().st_mode & 0o777 == 0o600
    for secret in ("password", "query-secret", "fragment-secret", "token-secret", "override-secret"):
        assert secret not in receipt.read_text()
    from app.cli_receipt import _digest

    assert data["desired_sha256"] == _digest({"apis": {"z": {}, "a": {}}})
    assert data["desired_sha256"] != _digest({"apis": {"a": {}, "z": {}}})


def test_service_apply_receipt_rejection_and_no_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    receipt = tmp_path / "receipt.json"
    args = ["apply-service", "--file", str(artifact), "--if-match", '"old"', "--receipt", str(receipt)]
    transport = httpx.MockTransport(lambda _: httpx.Response(412, json={"detail": "If-Match is required"}))
    assert main(args, transport=transport) == 1
    assert not receipt.exists()
    receipt.write_text("existing")
    assert main(args, transport=httpx.MockTransport(lambda _: pytest.fail("network called"))) == 1
    assert receipt.read_text() == "existing"
    assert "already exists" in capsys.readouterr().err


def test_service_apply_receipt_race_reports_success(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    receipt = tmp_path / "receipt.json"

    def handler(_: httpx.Request) -> httpx.Response:
        receipt.write_text("other")
        return httpx.Response(200, json={"result": "ok"})

    args = ["apply-service", "--file", str(artifact), "--if-match", '"old"', "--receipt", str(receipt)]
    assert main(args, transport=httpx.MockTransport(handler)) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {"result": "ok"}
    assert "apply succeeded but receipt could not be written" in output.err
    assert receipt.read_text() == "other"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["receipt.json", "service.json"]


def _verify_plan() -> dict:
    return {
        "drift": {
            **{
                kind: {"create": [], "update": [], "target_only": ["ignored"]}
                for kind in ("apis", "products", "policy_fragments")
            },
            "gateway_policy": False,
            "api_order": False,
            "overrides": {"api_upstreams": [], "backends": [], "named_values": []},
        },
        "deletions": {kind: [] for kind in ("apis", "products", "policy_fragments")},
        "unlinks": {},
        "reconciliation": {"apis": {"old": "deleted"}},
    }


def test_verify_service_checks_plan_and_prune(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    plan = _verify_plan()
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=plan)

    transport = httpx.MockTransport(handler)
    args = ["verify-service", "--file", str(artifact)]
    assert main(args, transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["in_sync"] is True
    assert requests[-1].method == "POST"
    assert json.loads(requests[-1].content) == {"artifact": {}}
    plan["deletions"]["apis"] = ["old"]
    assert main(args, transport=transport) == 0
    capsys.readouterr()
    assert main(args + ["--baseline", str(artifact), "--prune"], transport=transport) == 1
    assert json.loads(capsys.readouterr().out)["in_sync"] is False
    plan["deletions"]["apis"] = []
    plan["unlinks"] = {"api": ["product"]}
    assert main(args + ["--baseline", str(artifact), "--prune"], transport=transport) == 1
    capsys.readouterr()
    plan["drift"]["overrides"]["named_values"] = ["token"]
    assert main(args, transport=transport) == 1
    capsys.readouterr()
    count = len(requests)
    assert main(["--dry-run", *args], transport=transport) == 0
    assert json.loads(capsys.readouterr().out)["effect"] == "read"
    assert len(requests) == count


@pytest.mark.parametrize("field", ["apis", "products", "policy_fragments", "gateway_policy", "api_order", "overrides"])
def test_verify_service_rejects_invalid_drift(field: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    artifact = tmp_path / "service.json"
    artifact.write_text("{}")
    plan = _verify_plan()
    plan["drift"][field] = "secret response"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=plan))
    assert main(["verify-service", "--file", str(artifact)], transport=transport) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "secret response" not in captured.err
    assert "invalid service plan response" in captured.err


def test_reset_and_fault_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    app = _build_app(_management_config())
    transport = httpx.ASGITransport(app=app)
    rules = {"seed": 3, "rules": [{"name": "down", "fault": {"type": "status", "status": 503}}]}
    rules_file = tmp_path / "faults.json"
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    base = ["--base-url", BASE_URL, "--bearer-token", TOKEN]

    with TestClient(app) as client:
        assert main([*base, "set-faults", "--file", str(rules_file)], transport=transport) == 0
        assert json.loads(capsys.readouterr().out)["rules"][0]["name"] == "down"
        assert client.get("/weather/current").status_code == 503

        assert main([*base, "faults"], transport=transport) == 0
        assert json.loads(capsys.readouterr().out)["rules"][0]["fired"] == 1

        assert main([*base, "reset"], transport=transport) == 1
        assert "refusing to delete management edits and runtime state without --yes" in capsys.readouterr().err
        assert main([*base, "reset", "--yes"], transport=transport) == 0
        assert json.loads(capsys.readouterr().out)["cleared"]["fault_rules"] == 1

        assert main([*base, "set-faults", "--file", str(rules_file)], transport=transport) == 0
        capsys.readouterr()
        assert main([*base, "clear-faults"], transport=transport) == 0
        assert json.loads(capsys.readouterr().out) == {"deleted": True, "rules": 1}
        assert main([*base, "faults"], transport=transport) == 0
        assert json.loads(capsys.readouterr().out) == {"seed": None, "rules": []}


def test_inspect_redacts_a_credential_echoed_in_another_letter_case(capsys: pytest.CaptureFixture[str]) -> None:
    secret = "Aa-Bb-Aa-Bb"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": [secret.lower()], secret.upper(): "denied"})

    assert main(["--bearer-token", secret, "inspect"], transport=httpx.MockTransport(handler)) == 1
    output = capsys.readouterr().out
    assert secret.casefold() not in output.casefold()
    assert json.loads(output)["observations"]["status"]["body"] == {"detail": ["[redacted]"], "[redacted]": "denied"}


def test_dry_run_drops_the_query_and_fragment_of_the_base_url(capsys: pytest.CaptureFixture[str]) -> None:
    """As the apply receipt does: a token can be carried in either."""
    base = "http://user:password@localhost:8000/gw?token=query-secret#fragment-secret"
    for command in (["status"], ["inspect"]):
        assert main(["--base-url", base, "--dry-run", *command]) == 0
        printed = capsys.readouterr()
        assert json.loads(printed.out)["base_url"] == "http://localhost:8000/gw"
        assert "secret" not in printed.out + printed.err and "password" not in printed.out + printed.err
