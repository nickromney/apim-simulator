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
CACHE_INBOUND_ORDER = ("core-pii", "core-content-safety", "core-semantic-cache-lookup")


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


def test_cached_assistant_embeds_after_the_screens_and_stores_after_the_outbound_screen(
    config: GatewayConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbound, outbound = _xml(config, "cached-assistant").split("</inbound>")
    pii, safety, lookup = (inbound.index(f'fragment-id="{name}"') for name in CACHE_INBOUND_ORDER)
    assert pii < safety < lookup
    assert outbound.index('fragment-id="core-content-safety"') < outbound.index(
        'fragment-id="core-semantic-cache-store"'
    )
    api = config.apis["cached-assistant"]
    assert (api.upstream_base_url, api.upstream_path_prefix) == ("http://aifoundry-simulator:8000", "/openai")
    assert f'<set-header name="api-key" exists-action="override"><value>{FOUNDRY_KEY}</value>' in _xml(
        config, "cached-assistant"
    )
    # The embeddings backend is the Foundry embeddings deployment, with the gateway's key.
    embeddings = config.backends[config.named_values["core-semantic-cache-embeddings-backend-id"].value or ""]
    assert embeddings.url == "http://aifoundry-simulator:8000/openai/deployments/text-embedding-demo/embeddings"
    assert embeddings.header_credentials == {"api-key": FOUNDRY_KEY}
    # Both configs carry the same semantic-cache named values.
    foundry_values = {k: v.value for k, v in config.named_values.items() if k.startswith("core-semantic-cache-")}
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "apim.json"))
    plain_values = {k: v.value for k, v in load_config().named_values.items() if k.startswith("core-semantic-cache-")}
    assert foundry_values == plain_values
    assert len(foundry_values) == 5


def test_smoke_checks_the_cache_through_the_gateway_trace() -> None:
    smoke = (EXAMPLE / "smoke_foundry.py").read_text(encoding="utf-8")
    assert '"semantic cache answers a repeat without the model' in smoke
    assert "check_semantic_cache," in smoke
    assert "cached-assistant" in smoke
    assert '"forward-request" not in step_names(second_steps)' in smoke


def test_config_has_only_local_demo_identifiers() -> None:
    text = (EXAMPLE / "apim.foundry.json").read_text(encoding="utf-8")
    assert "azure.com" not in text
    assert json.loads(text)["named_values"]["core-pii-language-endpoint"]["value"] == "http://aifoundry-simulator:8000"


@pytest.mark.repo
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


def test_assistant_redacts_the_completion_before_content_safety_sees_it(config: GatewayConfig) -> None:
    for api_id in ("assistant",):
        outbound = _xml(config, api_id).split("</inbound>")[1]
        assert outbound.index('fragment-id="core-pii-response"') < outbound.index('fragment-id="core-content-safety"')


def test_response_screen_apis_leave_the_prompt_alone_and_screen_the_completion(config: GatewayConfig) -> None:
    for api_id, action in (("assistant-pii-response", None), ("assistant-pii-response-block", "block")):
        inbound, outbound = _xml(config, api_id).split("</inbound>")
        assert "core-pii" not in inbound and "core-content-safety" not in inbound
        assert f'<set-variable name="core-pii-response-action" value="{action}" />' in outbound or action is None
        assert 'fragment-id="core-pii-response"' in outbound
        assert f'<set-header name="api-key" exists-action="override"><value>{FOUNDRY_KEY}</value>' in inbound
        assert config.apis[api_id].upstream_path_prefix == "/openai"


def test_both_configs_carry_the_same_personal_data_named_values(
    config: GatewayConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pii(cfg: GatewayConfig) -> dict[str, str | None]:
        return {k: v.value for k, v in cfg.named_values.items() if k.startswith("core-pii-")}

    foundry = pii(config)
    monkeypatch.setenv("APIM_CONFIG_PATH", str(EXAMPLE / "apim.json"))
    assert foundry == pii(load_config())
    assert foundry["core-pii-default-language"] == "en"
    assert foundry["core-pii-default-scope"] == "all"
    assert foundry["core-pii-response-streaming"] == "block"


def test_smoke_checks_that_only_message_text_is_screened_and_that_completions_are_screened() -> None:
    smoke = (EXAMPLE / "smoke_foundry.py").read_text(encoding="utf-8")
    assert '"core-pii-documents"' in smoke
    assert 'sent == [f"You are terse.{DELIMITER}{prompt}"]' in smoke
    assert '"finish_reason"] == "length"' in smoke
    assert "check_pii_response" in smoke
    assert "assistant-pii-response-block" in smoke
    assert '"i", "personal data in a completion' in smoke
