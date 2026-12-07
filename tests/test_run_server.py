from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import run_server


def test_prepare_runtime_config_substitutes_env_vars_when_enabled(monkeypatch, tmp_path) -> None:
    source = tmp_path / "config.template.json"
    target = tmp_path / "rendered" / "config.json"
    source.write_text('{"issuer":"${OIDC_ISSUER_EXTERNAL}"}', encoding="utf-8")

    monkeypatch.setenv("APIM_CONFIG_SOURCE_PATH", str(source))
    monkeypatch.setenv("APIM_CONFIG_PATH", str(target))
    monkeypatch.setenv("APIM_CONFIG_TEMPLATE_SUBSTITUTE", "true")
    monkeypatch.setenv("OIDC_ISSUER_EXTERNAL", "http://localhost:8180/realms/demo")

    run_server._prepare_runtime_config()

    assert target.read_text(encoding="utf-8") == ('{"issuer":"http://localhost:8180/realms/demo"}')


def test_prepare_runtime_config_adds_trusted_proxy_to_seed_only(monkeypatch, tmp_path) -> None:
    source = tmp_path / "seed.json"
    target = tmp_path / "runtime.json"
    seed = {"network_security": {"trusted_proxy_cidrs": ["192.0.2.1/32"], "private_peer_cidrs": ["192.0.2.0/24"]}}
    source.write_text(json.dumps(seed))
    monkeypatch.setenv("APIM_CONFIG_SOURCE_PATH", str(source))
    monkeypatch.setenv("APIM_CONFIG_PATH", str(target))
    monkeypatch.setenv("APIM_CONFIG_TRUSTED_PROXY_CIDR", "192.0.2.2/32")

    run_server._prepare_runtime_config()

    assert json.loads(source.read_text()) == seed
    assert json.loads(target.read_text())["network_security"] == {
        "trusted_proxy_cidrs": ["192.0.2.1/32", "192.0.2.2/32"],
        "private_peer_cidrs": ["192.0.2.0/24"],
    }
    monkeypatch.setenv("APIM_CONFIG_TRUSTED_PROXY_CIDR", "192.0.2.3/32")
    run_server._prepare_runtime_config()
    assert json.loads(target.read_text())["network_security"]["trusted_proxy_cidrs"] == ["192.0.2.1/32", "192.0.2.2/32"]


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ('{"apis": {', "not valid JSON at line 1"),
        ('{"apis": {"a": {"name": "A", "path": "a", "upstream_base_url": 7}}}', "apis.a.upstream_base_url: Input"),
        (None, "cannot read the file"),
    ],
)
def test_a_config_file_that_cannot_be_used_stops_with_its_name_and_the_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str | None, expected: str
) -> None:
    config = tmp_path / "apim.json"
    if contents is not None:
        config.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("APIM_CONFIG_PATH", str(config))
    monkeypatch.delenv("APIM_CONFIG_SOURCE_PATH", raising=False)
    monkeypatch.setattr(run_server.uvicorn, "run", lambda *args, **kwargs: pytest.fail("the server started"))

    with pytest.raises(SystemExit) as stopped:
        run_server.main()

    message = str(stopped.value)
    assert message.startswith(f"apim-simulator did not start. Cannot load {config}: ")
    assert expected in message
    assert "Traceback" not in message


def test_a_management_gateway_router_starts_without_a_config_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("APIM_CONFIG_PATH", str(tmp_path / "absent.json"))
    with pytest.raises(SystemExit):
        run_server._check_config_file()

    monkeypatch.setenv("APIM_MANAGEMENT_GATEWAY", "true")
    monkeypatch.setenv("APIM_MANAGEMENT_GATEWAY_UPSTREAM", "http://apim-serving:8000")
    run_server._check_config_file()
