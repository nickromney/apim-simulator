from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException

from app.policy import (
    LlmEmitTokenMetric,
    LlmTokenLimit,
    PolicyRequest,
    PolicyRuntime,
    apply_backend,
    apply_inbound,
    finalize_deferred_actions,
    parse_policies_xml,
)
from app.policy_callouts import ForwardRequest
from app.policy_llm import _wait_text

PROMPT_BODY = json.dumps(
    {
        "model": "gpt-demo",
        "messages": [
            {"role": "system", "content": "You are a terse assistant."},
            {"role": "user", "content": "Summarise the plot of Hamlet in one sentence."},
        ],
    }
).encode("utf-8")

USAGE_RESPONSE = json.dumps(
    {
        "id": "chatcmpl-demo",
        "choices": [{"message": {"role": "assistant", "content": "Everyone dies."}}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
    }
).encode("utf-8")


def _policy_doc(xml: str):
    return parse_policies_xml(xml)


def _request(store: dict[str, Any], quota_store: dict[str, Any], *, body: bytes = PROMPT_BODY) -> PolicyRequest:
    return PolicyRequest(
        method="POST",
        path="/openai/deployments/gpt-demo/chat/completions",
        query={},
        headers={"content-type": "application/json"},
        variables={
            "rate_limit_store": store,
            "quota_store": quota_store,
            "subscription_id": "sub-ai-demo",
            "api_id": "llm-api",
            "operation_id": "chat",
            "client_ip": "127.0.0.1",
        },
        body=body,
    )


def _finalize(
    req: PolicyRequest,
    runtime: PolicyRuntime,
    *,
    status: int = 200,
    body: bytes = USAGE_RESPONSE,
    media_type: str | None = "application/json",
) -> dict[str, str]:
    response_headers: dict[str, str] = {}
    final_req = PolicyRequest(
        method=req.method,
        path=req.path,
        query=dict(req.query),
        headers=dict(req.headers),
        variables=req.variables,
        policy_variables=req.policy_variables,
        body=req.body,
        response_status_code=status,
        response_headers=response_headers,
        response_body=body,
        response_media_type=media_type,
    )
    finalize_deferred_actions(final_req, runtime)
    return response_headers


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_consumes_actual_usage_then_blocks() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="@(context.Subscription.Id)"
        tokens-per-minute="100"
        estimate-prompt-tokens="false"
        remaining-tokens-header-name="x-remaining-tokens"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    store: dict[str, Any] = {}
    quota_store: dict[str, Any] = {}

    runtime = PolicyRuntime()
    req = _request(store, quota_store)
    assert apply_inbound([doc], req, runtime) is None
    assert req.variables["_policy_response_buffering_required"] is True
    headers = _finalize(req, runtime)
    assert headers["x-tokens-consumed"] == "60"
    assert headers["x-remaining-tokens"] == "40"

    runtime = PolicyRuntime()
    req = _request(store, quota_store)
    assert apply_inbound([doc], req, runtime) is None
    _finalize(req, runtime)

    # 120 tokens consumed in the window, above the 100 limit.
    runtime = PolicyRuntime()
    req = _request(store, quota_store)
    blocked = apply_inbound([doc], req, runtime)
    assert blocked is not None
    assert blocked.status_code == 429
    assert "retry-after" in blocked.headers
    assert b"Token limit is exceeded" in blocked.body


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_estimate_blocks_before_backend() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="10" estimate-prompt-tokens="true" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {})
    # A live gateway makes the estimate check as the call goes to the backend, not at the policy (2026-12-11).
    assert apply_inbound([doc], req, runtime) is None
    blocked = ForwardRequest().apply(req, runtime)
    assert blocked is not None
    assert blocked.status_code == 429
    assert req.variables["_policy_error_source"] == "token-limit-process-request-handler"


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_quota_returns_403() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo"
        token-quota="50" token-quota-period="Hourly"
        estimate-prompt-tokens="false"
        remaining-quota-tokens-header-name="x-remaining-quota" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    store: dict[str, Any] = {}
    quota_store: dict[str, Any] = {}

    runtime = PolicyRuntime()
    req = _request(store, quota_store)
    assert apply_inbound([doc], req, runtime) is None
    headers = _finalize(req, runtime)
    # Accepted, but a live gateway never set it (2026-12-11).
    assert "x-remaining-quota" not in headers

    runtime = PolicyRuntime()
    req = _request(store, quota_store)
    blocked = apply_inbound([doc], req, runtime)
    assert blocked is not None
    assert blocked.status_code == 403
    assert b"Token quota is exceeded" in blocked.body
    assert int(blocked.headers["retry-after"]) <= 3600


def test_llm_token_limit_refusals_use_apim_json_envelopes_and_retry_header() -> None:
    """llm-token-limit refusals use APIM's JSON envelope and Retry-After contract.

    https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy
    https://learn.microsoft.com/en-us/azure/api-management/rate-limit-policy
    https://learn.microsoft.com/en-us/azure/api-management/quota-policy
    """
    rate_doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1" estimate-prompt-tokens="false" />
  </inbound>
</policies>
"""
    )
    rate_store: dict[str, Any] = {}
    runtime = PolicyRuntime()
    req = _request(rate_store, {})
    assert apply_inbound([rate_doc], req, runtime) is None
    _finalize(req, runtime)
    runtime = PolicyRuntime()
    blocked = apply_inbound([rate_doc], _request(rate_store, {}), runtime)
    assert blocked is not None
    assert blocked.status_code == 429
    assert blocked.headers["content-type"] == "application/json"
    assert blocked.headers["retry-after"].isdigit()
    assert json.loads(blocked.body) == {
        "statusCode": 429,
        "message": f"Token limit is exceeded. Try again in {blocked.headers['retry-after']} seconds.",
    }

    quota_doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" token-quota="1" token-quota-period="Hourly"
        estimate-prompt-tokens="false" />
  </inbound>
</policies>
"""
    )
    quota_store: dict[str, Any] = {}
    runtime = PolicyRuntime()
    req = _request({}, quota_store)
    assert apply_inbound([quota_doc], req, runtime) is None
    _finalize(req, runtime)
    runtime = PolicyRuntime()
    blocked = apply_inbound([quota_doc], _request({}, quota_store), runtime)
    assert blocked is not None
    assert blocked.status_code == 403
    assert blocked.headers["content-type"] == "application/json"
    assert blocked.headers["retry-after"].isdigit()
    assert json.loads(blocked.body) == {
        "statusCode": 403,
        "message": f"Token quota is exceeded. Try again in {_wait_text(int(blocked.headers['retry-after']))}.",
    }


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (2674, "44 minutes and 34 seconds"),
        (20566, "5 hours, 42 minutes, and 46 seconds"),
        (193364, "2 days, 5 hours, 42 minutes, and 44 seconds"),
    ],
)
def test_a_token_quota_wait_is_written_as_a_live_apim_wrote_it(seconds: int, text: str) -> None:
    assert _wait_text(seconds) == text


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_streaming_falls_back_to_estimate() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="true"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {})
    assert apply_inbound([doc], req, runtime) is None
    headers = _finalize(req, runtime, body=b"data: {}\n\ndata: [DONE]\n\n", media_type="text/event-stream")
    consumed = int(headers["x-tokens-consumed"])
    assert consumed > 0


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_reads_usage_from_sse_chunk() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="false"
        remaining-tokens-header-name="x-remaining"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    rate_store: dict[str, Any] = {}
    req = _request(rate_store, {})
    assert apply_inbound([doc], req, runtime) is None
    sse_body = (
        b'data: {"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"index":0,"delta":{"content":"Hello there"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":12,"total_tokens":42}}\n\n'
        b"data: [DONE]\n\n"
    )
    headers = _finalize(req, runtime, body=sse_body, media_type="text/event-stream")
    # The headers leave before the usage chunk arrives; the 42 tokens show on the next call.
    assert headers["x-remaining"] == "1000"
    following = PolicyRuntime()
    req = _request(rate_store, {})
    assert apply_inbound([doc], req, following) is None
    assert _finalize(req, following, body=b"{}", media_type="application/json")["x-remaining"] == "958"


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_estimates_completion_from_sse_deltas() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="true"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    completion_text = "This streamed completion has no usage chunk at all, only content deltas."
    half = len(completion_text) // 2
    sse_body = (
        b'data: {"choices":[{"index":0,"delta":{"content":"'
        + completion_text[:half].encode("utf-8")
        + b'"},"finish_reason":null}]}\n\n'
        + b'data: {"choices":[{"index":0,"delta":{"content":"'
        + completion_text[half:].encode("utf-8")
        + b'"},"finish_reason":null}]}\n\n'
        + b"data: [DONE]\n\n"
    )
    runtime = PolicyRuntime()
    prompt_store: dict[str, Any] = {}
    req = _request(prompt_store, {})
    assert apply_inbound([doc], req, runtime) is None
    prompt_only = _finalize_consumed(req, runtime, body=b"not json", media_type="text/plain")
    runtime = PolicyRuntime()
    delta_store: dict[str, Any] = {}
    req = _request(delta_store, {})
    assert apply_inbound([doc], req, runtime) is None
    # A stream's headers carry the prompt estimate, as on a live gateway; the charge adds the deltas.
    assert _finalize_consumed(req, runtime, body=sse_body, media_type="text/event-stream") == prompt_only
    charged = [sum(int(tokens) for _, tokens in bucket) for bucket in (*prompt_store.values(), *delta_store.values())]
    assert charged[1] > charged[0] == prompt_only


def test_llm_token_limit_always_estimates_prompt_for_streaming_requests() -> None:
    """Streaming requests estimate prompt tokens even when the attribute is false.

    https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy
    """
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="false"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {}, body=json.dumps({**json.loads(PROMPT_BODY), "stream": True}).encode())
    assert apply_inbound([doc], req, runtime) is None
    sse_body = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n'

    headers = _finalize(req, runtime, body=sse_body, media_type="text/event-stream")
    assert int(headers["x-tokens-consumed"]) > 1


def _finalize_consumed(req: PolicyRequest, runtime: PolicyRuntime, *, body: bytes, media_type: str) -> int:
    headers = _finalize(req, runtime, body=body, media_type=media_type)
    return int(headers["x-tokens-consumed"])


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_llm_token_limit_does_not_count_error_responses() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="true"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {})
    assert apply_inbound([doc], req, runtime) is None
    headers = _finalize(req, runtime, status=502, body=b"Bad Gateway", media_type="text/plain")
    assert headers["x-tokens-consumed"] == "0"


def test_llm_token_limit_initializes_consumed_variable_in_backend_then_updates_outbound() -> None:
    """tokens-consumed-variable-name is initialized in backend and updated in outbound.

    https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy
    """
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="true"
        tokens-consumed-variable-name="consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {})

    assert apply_inbound([doc], req, runtime) is None
    assert "consumed" not in req.policy_variables

    assert apply_backend([doc], req, runtime) is None
    estimated = req.policy_variables["consumed"]
    assert isinstance(estimated, int)
    assert estimated > 0

    _finalize(req, runtime)
    assert req.policy_variables["consumed"] == 60


def test_llm_token_limit_reads_vertex_usage_metadata() -> None:
    """llm-token-limit reads the documented Google Vertex AI usageMetadata shape.

    https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy
    """
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-token-limit counter-key="demo" tokens-per-minute="1000"
        estimate-prompt-tokens="false"
        tokens-consumed-header-name="x-tokens-consumed" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime()
    req = _request({}, {})
    assert apply_inbound([doc], req, runtime) is None
    body = json.dumps(
        {
            "candidates": [{"content": {"parts": [{"text": "Hello"}]}}],
            "usageMetadata": {
                "promptTokenCount": 9,
                "candidatesTokenCount": 6,
                "totalTokenCount": 15,
            },
        }
    ).encode()

    headers = _finalize(req, runtime, body=body)
    assert headers["x-tokens-consumed"] == "15"


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
def test_azure_openai_token_limit_alias_parses() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <azure-openai-token-limit counter-key="demo" tokens-per-minute="100" estimate-prompt-tokens="false" />
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    assert isinstance(doc.inbound[0], LlmTokenLimit)


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
@pytest.mark.parametrize(
    "xml",
    [
        '<llm-token-limit tokens-per-minute="100" estimate-prompt-tokens="false" />',
        '<llm-token-limit counter-key="demo" tokens-per-minute="100" />',
        '<llm-token-limit counter-key="demo" estimate-prompt-tokens="false" />',
        '<llm-token-limit counter-key="demo" token-quota="100" estimate-prompt-tokens="false" />',
    ],
)
def test_llm_token_limit_rejects_invalid_configuration(xml: str) -> None:
    with pytest.raises(HTTPException):
        _policy_doc(f"<policies><inbound>{xml}</inbound><backend /><outbound /><on-error /></policies>")


@pytest.mark.contract("POLICY-LLM-EMIT-TOKEN-METRIC")
def test_llm_emit_token_metric_emits_usage_with_dimensions() -> None:
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-emit-token-metric namespace="ai-usage">
      <dimension name="Subscription ID" />
      <dimension name="deployment" value="gpt-demo" />
    </llm-emit-token-metric>
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    assert isinstance(doc.inbound[0], LlmEmitTokenMetric)
    emitted: list[tuple[int, dict[str, str]]] = []
    runtime = PolicyRuntime(llm_metric_emitter=lambda amount, attributes: emitted.append((amount, attributes)))
    req = _request({}, {})
    assert apply_inbound([doc], req, runtime) is None
    assert req.variables["_policy_response_buffering_required"] is True
    _finalize(req, runtime)

    amounts = {attributes["apim.llm.token.type"]: amount for amount, attributes in emitted}
    assert amounts == {"prompt": 40, "completion": 20, "total": 60}
    for _, attributes in emitted:
        assert attributes["apim.llm.metric.namespace"] == "ai-usage"
        assert attributes["apim.llm.dimension.Subscription ID"] == "sub-ai-demo"
        assert attributes["apim.llm.dimension.deployment"] == "gpt-demo"


@pytest.mark.contract("POLICY-LLM-EMIT-TOKEN-METRIC")
def test_llm_emit_token_metric_records_trace_step() -> None:
    from app.policy import PolicyTraceCollector

    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <azure-openai-emit-token-metric>
      <dimension name="API ID" />
    </azure-openai-emit-token-metric>
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    runtime = PolicyRuntime(trace=PolicyTraceCollector())
    req = _request({}, {})
    assert apply_inbound([doc], req, runtime) is None
    _finalize(req, runtime)
    steps = [step for step in runtime.trace.steps if step["step"] == "llm-emit-token-metric"]
    assert steps
    final_step = steps[-1]
    assert final_step["total_tokens"] == 60
    assert final_step["dimensions"] == {"API ID": "llm-api"}


def test_llm_emit_token_metric_defaults_namespace_and_evaluates_dimension_names() -> None:
    """llm-emit-token-metric uses the documented namespace and evaluates dimension names.

    https://learn.microsoft.com/en-us/azure/api-management/llm-emit-token-metric-policy
    """
    doc = _policy_doc(
        """\
<policies>
  <inbound>
    <llm-emit-token-metric>
      <dimension name='@(context.Variables["dimension_name"])' value="value" />
    </llm-emit-token-metric>
  </inbound>
  <backend />
  <outbound />
  <on-error />
</policies>
"""
    )
    emitted: list[tuple[int, dict[str, str]]] = []
    runtime = PolicyRuntime(llm_metric_emitter=lambda amount, attributes: emitted.append((amount, attributes)))
    req = _request({}, {})
    req.policy_variables["dimension_name"] = "dynamic-name"
    assert apply_inbound([doc], req, runtime) is None
    _finalize(req, runtime)

    assert emitted
    assert emitted[0][1]["apim.llm.metric.namespace"] == "API Management"
    assert emitted[0][1]["apim.llm.dimension.dynamic-name"] == "value"


def test_llm_emit_token_metric_rejects_more_than_five_dimensions() -> None:
    """llm-emit-token-metric allows at most five configured dimensions.

    https://learn.microsoft.com/en-us/azure/api-management/llm-emit-token-metric-policy
    """
    dimensions = "".join(f'<dimension name="d{i}" value="{i}" />' for i in range(6))
    with pytest.raises(HTTPException):
        _policy_doc(
            f"<policies><inbound><llm-emit-token-metric>{dimensions}</llm-emit-token-metric></inbound></policies>"
        )


@pytest.mark.parametrize("hourly_first", [True, False])
def test_one_key_with_an_hourly_and_a_daily_token_quota_reaches_both(hourly_first: bool) -> None:
    """Each period has its own window: https://learn.microsoft.com/en-us/azure/api-management/llm-token-limit-policy"""
    limits = [
        f'<llm-token-limit counter-key="k" token-quota="{quota}" token-quota-period="{period}" '
        'estimate-prompt-tokens="false" />'
        for quota, period in ((100_000, "Hourly"), (100, "Daily"))
    ]
    inbound = "".join(limits if hourly_first else reversed(limits))
    doc = _policy_doc(f"<policies><inbound>{inbound}</inbound></policies>")
    rates: dict[str, Any] = {}
    quotas: dict[str, Any] = {}
    seen = []
    for hour in range(4):
        runtime = PolicyRuntime(clock=lambda hour=hour: 86400.0 * 20000 + 3600 * hour)
        req = _request(rates, quotas)
        refusal = apply_inbound([doc], req, runtime)
        if refusal is None:
            _finalize(req, runtime)  # 60 tokens
        seen.append(refusal.status_code if refusal is not None else 200)
    assert seen == [200, 200, 403, 403]
