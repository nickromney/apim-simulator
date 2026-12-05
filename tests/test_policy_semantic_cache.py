"""llm-semantic-cache-lookup/-store as a client of an embeddings backend.

https://learn.microsoft.com/en-us/azure/api-management/llm-semantic-cache-lookup-policy
https://learn.microsoft.com/en-us/azure/api-management/llm-semantic-cache-store-policy
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.main import create_app
from app.policy import PolicyRequest, PolicyRuntime, parse_policies_xml
from app.policy_semantic_cache import CONTEXT_VARIABLE, LlmSemanticCacheStore, SemanticCacheContext

VOCAB = ("time", "off", "policy", "holiday", "capital", "france", "spain", "brief", "be", "what", "is", "the")
LOOKUP = (
    '<llm-semantic-cache-lookup score-threshold="0.2" embeddings-backend-id="embeddings" '
    'embeddings-backend-auth="system-assigned" ignore-system-messages="true" max-message-count="2" />'
)
STORE = '<llm-semantic-cache-store duration="120" />'


def _vector(text: str) -> list[float]:
    words = re.findall(r"[a-z]+", text.lower())
    return [float(words.count(term)) for term in VOCAB]


def _chat(*user: str, system: str | None = None) -> dict:
    messages = [{"role": "system", "content": system}] if system else []
    return {"messages": messages + [{"role": "user", "content": text} for text in user]}


class _Backends:
    def __init__(self, model_status: int = 200) -> None:
        self.embeddings: list[httpx.Request] = []
        self.model_calls = 0
        self.model_status = model_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "embeddings.test":
            self.embeddings.append(request)
            text = json.loads(request.content)["input"]
            return httpx.Response(200, json={"data": [{"embedding": _vector(text), "index": 0}]})
        self.model_calls += 1
        return httpx.Response(
            self.model_status, json={"choices": [{"message": {"content": f"answer {self.model_calls}"}}]}
        )


def _gateway(
    backends: _Backends, *, lookup: str = LOOKUP, store: str = STORE, embeddings_backend: dict | None = None
) -> TestClient:
    config = GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "workload_identity": {"mode": "demo"},
            "backends": {
                "embeddings": embeddings_backend
                or {"url": "http://embeddings.test/openai/deployments/text-embedding-demo/embeddings"}
            },
            "apis": {
                "chat": {
                    "subscription_required": False,
                    "name": "chat",
                    "path": "chat",
                    "upstream_base_url": "http://model.test",
                    "policies_xml": f"<policies><inbound>{lookup}</inbound><backend><forward-request /></backend>"
                    f"<outbound>{store}</outbound><on-error /></policies>",
                    "operations": {"c": {"name": "c", "method": "POST", "url_template": "/c"}},
                }
            },
        }
    )
    return TestClient(create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(backends))))


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
def test_reworded_prompt_hits_and_skips_the_model() -> None:
    backends = _Backends()
    with _gateway(backends) as client:
        first = client.post("/chat/c", json=_chat("What is the time off policy?", system="Be brief."))
        second = client.post("/chat/c", json=_chat("what is the holiday time off policy", system="Other."))
        other = client.post("/chat/c", json=_chat("What is the capital of France?"))

    assert first.status_code == second.status_code == other.status_code == 200
    assert "x-apim-semantic-cache" not in first.headers
    assert second.headers["x-apim-semantic-cache"] == "hit"
    assert float(second.headers["x-apim-semantic-cache-score"]) <= 0.2
    assert second.json() == first.json()
    assert other.json()["choices"][0]["message"]["content"] == "answer 2"
    assert backends.model_calls == 2
    # ignore-system-messages keeps the system prompt out of the vector.
    assert "Be brief" not in json.loads(backends.embeddings[0].content)["input"]
    request = backends.embeddings[0]
    assert request.url.params["api-version"] == "2024-10-21"
    assert request.headers["authorization"].startswith("Bearer ")


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
def test_max_message_count_and_streaming_skip_the_cache() -> None:
    backends = _Backends()
    with _gateway(backends) as client:
        long_dialog = _chat("time off", "policy", "holiday")
        client.post("/chat/c", json=long_dialog)
        client.post("/chat/c", json=long_dialog)
        streamed = {**_chat("time off policy"), "stream": True}
        client.post("/chat/c", json=streamed)
        client.post("/chat/c", json=streamed)

    assert backends.model_calls == 4
    assert backends.embeddings == []


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
def test_vary_by_partitions_and_backend_key_replaces_managed_identity() -> None:
    backends = _Backends()
    lookup = LOOKUP.replace(
        " />",
        '><vary-by>@(context.Request.Headers.GetValueOrDefault("x-team",""))</vary-by></llm-semantic-cache-lookup>',
    )
    keyed = {
        "url": "http://embeddings.test/openai/deployments/text-embedding-demo/embeddings",
        "header_credentials": {"api-key": "embeddings-key"},
    }
    with _gateway(backends, lookup=lookup, embeddings_backend=keyed) as client:
        client.post("/chat/c", json=_chat("time off policy"), headers={"x-team": "a"})
        b = client.post("/chat/c", json=_chat("time off policy"), headers={"x-team": "b"})
        a = client.post("/chat/c", json=_chat("time off policy"), headers={"x-team": "a"})

    assert "x-apim-semantic-cache" not in b.headers
    assert a.headers["x-apim-semantic-cache"] == "hit"
    assert backends.model_calls == 2
    assert backends.embeddings[0].headers["api-key"] == "embeddings-key"
    assert "authorization" not in backends.embeddings[0].headers


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
def test_azure_openai_aliases_parse_and_invalid_attributes_are_rejected() -> None:
    aliases = LOOKUP.replace("llm-", "azure-openai-")
    docs = parse_policies_xml(
        f"<policies><inbound>{aliases}</inbound><backend /><outbound>"
        '<azure-openai-semantic-cache-store duration="60" /></outbound><on-error /></policies>'
    )
    assert docs is not None
    for bad in (
        LOOKUP.replace('embeddings-backend-auth="system-assigned"', 'embeddings-backend-auth="user-assigned"'),
        LOOKUP.replace('score-threshold="0.2" ', ""),
        LOOKUP.replace(" />", ' cache-ttl="3" />'),
    ):
        with pytest.raises(HTTPException):
            parse_policies_xml(f"<policies><inbound>{bad}</inbound><backend /><outbound /><on-error /></policies>")


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
@pytest.mark.parametrize(
    ("lookup", "store", "policy"),
    [
        (LOOKUP + LOOKUP, STORE, "llm-semantic-cache-lookup"),
        (LOOKUP, STORE + STORE, "llm-semantic-cache-store"),
        (LOOKUP + LOOKUP.replace("llm-", "azure-openai-"), STORE, "llm-semantic-cache-lookup"),
        (LOOKUP, STORE + STORE.replace("llm-", "azure-openai-"), "llm-semantic-cache-store"),
    ],
)
def test_lookup_and_store_are_refused_twice_in_one_section(lookup: str, store: str, policy: str) -> None:
    # Microsoft: "This policy can only be used once in a policy section." for both policies.
    backends = _Backends()
    with _gateway(backends, lookup=lookup, store=store) as client:
        response = client.post("/chat/c", json=_chat("what is the time off policy"))

    assert response.status_code == 500
    assert f"{policy} can be used only once per section" in response.text
    assert backends.model_calls == 0


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
@pytest.mark.parametrize(
    ("attribute", "stored"),
    [
        ("", False),
        (' cache-response="false"', False),
        (' cache-response="true"', True),
        (' cache-response="@(context.Response.StatusCode == 503)"', True),
        (' cache-response="@(context.Response.StatusCode == 200)"', False),
    ],
)
def test_cache_response_decides_whether_a_non_200_answer_is_stored(attribute: str, stored: bool) -> None:
    # Microsoft: "Set to true to cache the current HTTP response. If the attribute is omitted,
    # only HTTP responses with the status code 200 OK are cached. Policy expressions are allowed."
    backends = _Backends(model_status=503)
    with _gateway(backends, store=f'<llm-semantic-cache-store duration="120"{attribute} />') as client:
        first = client.post("/chat/c", json=_chat("what is the time off policy"))
        second = client.post("/chat/c", json=_chat("what is the time off policy"))

    assert (first.status_code, second.status_code) == (503, 503)
    assert backends.model_calls == (1 if stored else 2)
    assert (second.headers.get("x-apim-semantic-cache") == "hit") is stored
    assert (second.json() == first.json()) is stored


@pytest.mark.contract("POLICY-LLM-SEMANTIC-CACHE")
def test_cache_response_true_still_stores_a_200_answer() -> None:
    backends = _Backends()
    with _gateway(backends, store='<llm-semantic-cache-store duration="120" cache-response="true" />') as client:
        client.post("/chat/c", json=_chat("what is the time off policy"))
        second = client.post("/chat/c", json=_chat("what is the time off policy"))

    assert (second.status_code, second.headers["x-apim-semantic-cache"], backends.model_calls) == (200, "hit", 1)


def test_store_skips_when_there_is_no_response_status() -> None:
    """cache-response="true" cannot cache a response that does not exist yet."""
    req = PolicyRequest(
        method="POST",
        path="/chat",
        query={},
        headers={},
        variables={CONTEXT_VARIABLE: SemanticCacheContext(partition="p", vector=(1.0,))},
        response_body=b"{}",
    )
    runtime = PolicyRuntime()

    assert LlmSemanticCacheStore(duration="120", cache_response="true").apply(req, runtime) is None
    assert runtime.response_cache == {}
