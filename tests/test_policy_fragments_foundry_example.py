"""In-process checks for the fragments-on-Foundry example (examples/policy-fragments).

The behaviour is proven against running services by
examples/policy-fragments/smoke_foundry.py. These tests pin what that smoke
relies on: the config loads the same fragments as apim.json, the assistant
APIs include them in the order the smoke expects, the gateway (not the caller)
supplies the Foundry key, and the Makefile reuses the root ai-foundry stack.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import GatewayConfig, load_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "policy-fragments"
FOUNDRY_KEY = "local-foundry-key-alpha"


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> GatewayConfig:
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "apim.foundry.json"))
    return load_config()


def _xml(config: GatewayConfig, api_id: str) -> str:
    return config.apis[api_id].policies_xml or ""


def test_loads_the_same_fragments_as_the_mock_backend_example(
    config: GatewayConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "apim.json"))
    assert set(config.policy_fragments) == set(load_config().policy_fragments)
    assert {"core-pii", "core-content-safety", "core-rate-limit"} <= set(config.policy_fragments)


def test_assistant_screens_prompts_then_completions(config: GatewayConfig) -> None:
    xml = _xml(config, "assistant")
    inbound, outbound = xml.split("</inbound>")
    assert inbound.index('fragment-id="core-pii"') < inbound.index('fragment-id="core-content-safety"')
    assert 'fragment-id="core-content-safety"' in outbound
    assert "core-rate-limit" in (config.policies_xml or "")


def test_gateway_injects_the_foundry_key_and_targets_the_openai_route(config: GatewayConfig) -> None:
    for api_id in ("assistant", "assistant-screen-output"):
        api = config.apis[api_id]
        assert api.upstream_base_url == "http://aifoundry-simulator:8000"
        assert api.upstream_path_prefix == "/openai"
        assert api.operations["chat-completions"].url_template == "/deployments/{deploymentId}/chat/completions"
        assert f'<set-header name="api-key" exists-action="override"><value>{FOUNDRY_KEY}</value>' in _xml(
            config, api_id
        )
    assert config.backends["content-safety"].header_credentials == {"api-key": FOUNDRY_KEY}
    assert config.named_values["core-pii-language-key"].value == FOUNDRY_KEY


def test_fail_closed_apis_swap_only_the_content_safety_backend(config: GatewayConfig) -> None:
    for api_id, backend_id in (
        ("assistant-cs-unreachable", "content-safety-unreachable"),
        ("assistant-cs-bad-key", "content-safety-bad-key"),
    ):
        assert f'name="core-content-safety-backend" value="{backend_id}"' in _xml(config, api_id)
        assert backend_id in config.backends
    assert config.backends["content-safety-bad-key"].header_credentials != {"api-key": FOUNDRY_KEY}


def test_output_screening_api_admits_prompts_the_default_threshold_would_refuse(config: GatewayConfig) -> None:
    inbound, outbound = _xml(config, "assistant-screen-output").split("</inbound>")
    assert 'name="core-content-safety-threshold" value="@(6)"' in inbound
    assert 'name="core-content-safety-threshold" value="@(4)"' in outbound
    assert config.named_values["core-content-safety-default-threshold"].value == "4"


def test_config_has_only_local_demo_identifiers() -> None:
    text = (EXAMPLE / "apim.foundry.json").read_text(encoding="utf-8")
    assert "azure.com" not in text
    assert json.loads(text)["named_values"]["core-pii-language-endpoint"]["value"] == "http://aifoundry-simulator:8000"


def test_makefile_reuses_the_root_ai_foundry_stack_and_checks_the_network() -> None:
    example = (EXAMPLE / "Makefile").read_text(encoding="utf-8")
    root = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert '-f "$(REPO_ROOT)/compose.ai-foundry.yml"' in example
    assert "--project-name apim-simulator-ai-foundry-$(STACK_INSTANCE_SUFFIX)" in example
    assert "AI_FOUNDRY_APIM_CONFIG_PATH=$(FOUNDRY_CONFIG)" in example
    assert "/app/examples/policy-fragments/apim.foundry.json" in example
    assert "check-aifoundry-network" in example
    assert "-C examples/policy-fragments compose-config-foundry" in root
    assert "make -C examples/policy-fragments help" in root
