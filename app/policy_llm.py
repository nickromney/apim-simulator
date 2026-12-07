"""Token limits and metrics.

llm-token-limit, llm-emit-token-metric and emit-metric, with their parsers and
the token counting they share.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterator, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.policy_model import DeferredPolicyAction, PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _json_throttle_body,
    _policy_bool,
    _policy_float,
    _policy_int,
    _record_step,
    _record_variable_write,
    _response_header_target,
    _stringify_policy_value,
    render_policy_value,
)

LLM_RATE_WINDOW_SECONDS = 60


LLM_QUOTA_PERIODS = ("hourly", "daily", "weekly", "monthly", "yearly")


def _estimate_llm_tokens_from_text(text: str) -> int:
    # Adapted heuristic: Azure estimates from the prompt schema; the simulator
    # approximates roughly four characters per token, which is close enough to
    # exercise limit behaviour locally.
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, math.ceil(len(stripped) / 4))


def _llm_message_part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        text = part.get("text")
        if isinstance(text, str):
            return text
    return ""


def _llm_message_texts(messages: Any) -> list[str]:
    """Text from a chat `messages` array.

    A message's content is either a plain string or a list of typed parts, and
    both spellings are in use across the providers this gateway fronts.
    """
    if not isinstance(messages, list):
        return []
    chunks: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            chunks.extend(_llm_message_part_text(part) for part in content)
    return chunks


def _llm_top_level_prompt_texts(payload: dict[str, Any]) -> list[str]:
    """Text from the non-chat prompt fields, each a string or a list of strings."""
    chunks: list[str] = []
    for field_name in ("prompt", "input", "system"):
        value = payload.get(field_name)
        if isinstance(value, str):
            chunks.append(value)
        elif isinstance(value, list):
            chunks.extend(part for part in value if isinstance(part, str))
    return chunks


def _llm_prompt_text(body: bytes) -> str:
    if not body:
        return ""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body.decode("utf-8", errors="replace")
    if not isinstance(payload, dict):
        return ""
    chunks = [*_llm_message_texts(payload.get("messages")), *_llm_top_level_prompt_texts(payload)]
    return "\n".join(chunk for chunk in chunks if chunk)


def _llm_request_is_streaming(body: bytes) -> bool:
    if not body:
        return False
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("stream") is True


def _llm_usage_from_response(body: bytes) -> dict[str, int] | None:
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _llm_usage_counts(payload.get("usage") or payload.get("usageMetadata"))


def _llm_usage_counts(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None

    def _usage_int(*names: str) -> int | None:
        for name in names:
            value = usage.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return int(value)
        return None

    prompt = _usage_int("prompt_tokens", "input_tokens", "promptTokenCount")
    completion = _usage_int("completion_tokens", "output_tokens", "candidatesTokenCount")
    total = _usage_int("total_tokens")
    if total is None and prompt is None and completion is None:
        return None
    if total is None:
        total = (prompt or 0) + (completion or 0)
    return {"prompt": prompt or 0, "completion": completion or 0, "total": total}


def _sse_json_payloads(body: bytes) -> Iterator[dict[str, Any]]:
    """Yield the JSON object carried by each `data:` line of an SSE stream.

    Lines that are not data, the `[DONE]` sentinel, and anything that is not a
    JSON object are skipped: a stream is read for what it happens to contain,
    never rejected wholesale.
    """
    for line in body.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload_text = stripped[len("data:") :].strip()
        if not payload_text or payload_text == "[DONE]":
            continue
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            yield payload


def _sse_delta_texts(payload: dict[str, Any]) -> list[str]:
    """Completion text from one stream chunk, in either provider's shape.

    OpenAI puts it at `choices[].delta.content`; Anthropic puts it at
    `delta.text`. A chunk may legitimately carry neither.
    """
    parts: list[str] = []
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
    delta = payload.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("text"), str):
        parts.append(delta["text"])
    return parts


def _llm_usage_from_sse(body: bytes) -> tuple[dict[str, int] | None, str]:
    """Scan an SSE stream for a usage payload and collect completion deltas.

    Returns (usage, delta_text): usage from the last chunk that carries one
    (OpenAI stream_options.include_usage or Anthropic message_delta), plus the
    concatenated completion text for estimation when no usage chunk exists.
    """
    usage: dict[str, int] | None = None
    delta_parts: list[str] = []
    for payload in _sse_json_payloads(body):
        chunk_usage = _llm_usage_counts(payload.get("usage") or payload.get("usageMetadata"))
        if chunk_usage is not None:
            usage = chunk_usage
        delta_parts.extend(_sse_delta_texts(payload))
    return usage, "".join(delta_parts)


def _looks_like_sse(req: PolicyRequest) -> bool:
    media_type = (req.response_media_type or "").lower()
    if "text/event-stream" in media_type:
        return True
    return req.response_body.lstrip()[:5] == b"data:"


def _llm_observed_usage(req: PolicyRequest, *, estimated_prompt_tokens: int) -> dict[str, int]:
    usage = _llm_usage_from_response(req.response_body)
    if usage is not None:
        return usage
    if _looks_like_sse(req):
        sse_usage, delta_text = _llm_usage_from_sse(req.response_body)
        if sse_usage is not None:
            return sse_usage
        completion = _estimate_llm_tokens_from_text(delta_text)
        total = estimated_prompt_tokens + completion
        return {"prompt": estimated_prompt_tokens, "completion": completion, "total": total}
    status = req.response_status_code
    if status is not None and status >= 400:
        return {"prompt": 0, "completion": 0, "total": 0}
    # Non-JSON responses without a stream carry no usage payload, so fall back
    # to the prompt estimate, mirroring Azure's estimate-on-stream behaviour.
    return {"prompt": estimated_prompt_tokens, "completion": 0, "total": estimated_prompt_tokens}


def _llm_consumed_tokens(req: PolicyRequest, *, estimated_prompt_tokens: int) -> int:
    return _llm_observed_usage(req, estimated_prompt_tokens=estimated_prompt_tokens)["total"]


def _llm_rate_bucket(store: dict[str, Any], key: str) -> list[list[float]]:
    bucket = store.setdefault(key, [])
    if not isinstance(bucket, list):
        bucket = []
        store[key] = bucket
    return bucket


def _prune_llm_rate_bucket(bucket: list[list[float]], now: float) -> None:
    cutoff = now - LLM_RATE_WINDOW_SECONDS
    while bucket and bucket[0][0] <= cutoff:
        bucket.pop(0)


def _llm_rate_tokens_used(bucket: list[list[float]]) -> int:
    return sum(int(entry[1]) for entry in bucket)


def _llm_rate_retry_after(bucket: list[list[float]], now: float) -> int:
    if not bucket:
        return LLM_RATE_WINDOW_SECONDS
    oldest = bucket[0][0]
    return max(1, math.ceil(oldest + LLM_RATE_WINDOW_SECONDS - now))


def _llm_quota_window(now: float, period: str) -> tuple[float, float]:
    moment = datetime.fromtimestamp(now, tz=UTC)
    if period == "hourly":
        start = moment.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
    elif period == "daily":
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif period == "weekly":
        day_start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day_start - timedelta(days=moment.weekday())
        end = start + timedelta(days=7)
    elif period == "monthly":
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        start = moment.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        end = start.replace(year=start.year + 1)
    return start.timestamp(), end.timestamp()


def _llm_quota_entry(store: dict[str, Any], key: str, *, now: float, period: str) -> dict[str, Any]:
    window_start, window_end = _llm_quota_window(now, period)
    entry = store.get(key)
    if not isinstance(entry, dict) or float(entry.get("window_start") or 0.0) != window_start:
        entry = {"window_start": window_start, "window_end": window_end, "tokens": 0}
        store[key] = entry
    return entry


@dataclass(frozen=True)
class LlmTokenLimitDeferred(DeferredPolicyAction):
    counter_key: str
    tokens_per_minute: int
    token_quota: int
    token_quota_period: str
    estimated_prompt_tokens: int
    remaining_tokens_header_name: str | None
    remaining_tokens_variable_name: str | None
    remaining_quota_tokens_header_name: str | None
    remaining_quota_tokens_variable_name: str | None
    tokens_consumed_header_name: str | None
    tokens_consumed_variable_name: str | None

    def _rate_remaining(self, req: PolicyRequest, *, consumed: int, now: float) -> int | None:
        """Charge the per-minute token bucket and report what is left of it."""
        rate_store = req.variables.get("rate_limit_store")
        if self.tokens_per_minute <= 0 or not isinstance(rate_store, dict):
            return None
        bucket = _llm_rate_bucket(rate_store, f"llm-token-limit:{self.counter_key}")
        _prune_llm_rate_bucket(bucket, now)
        if consumed:
            bucket.append([now, float(consumed)])
        return max(0, self.tokens_per_minute - _llm_rate_tokens_used(bucket))

    def _quota_remaining(self, req: PolicyRequest, *, consumed: int, now: float) -> int | None:
        """Charge the longer-period token quota and report what is left of it."""
        quota_store = req.variables.get("quota_store")
        if self.token_quota <= 0 or not self.token_quota_period or not isinstance(quota_store, dict):
            return None
        entry = _llm_quota_entry(
            quota_store,
            f"llm-token-quota:{self.counter_key}",
            now=now,
            period=self.token_quota_period,
        )
        if consumed:
            entry["tokens"] = int(entry.get("tokens") or 0) + consumed
        return max(0, self.token_quota - int(entry.get("tokens") or 0))

    def _publish(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        headers: MutableMapping[str, str],
        *,
        value: int | None,
        header_name: str | None,
        variable_name: str | None,
    ) -> None:
        """Expose one counter as a response header, a policy variable, or both."""
        if value is None:
            return
        if header_name:
            headers[header_name.lower()] = str(value)
        if variable_name:
            req.variables[variable_name] = value
            _record_variable_write(runtime, variable_name, value, "llm-token-limit")

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        """Charge the token budgets once the response is known, and report them.

        Deferred because the consumed-token count is only available after the
        upstream has answered.
        """
        consumed = _llm_consumed_tokens(req, estimated_prompt_tokens=self.estimated_prompt_tokens)
        now = time.time()
        headers = _response_header_target(req)

        remaining_rate = self._rate_remaining(req, consumed=consumed, now=now)
        remaining_quota = self._quota_remaining(req, consumed=consumed, now=now)

        for value, header_name, variable_name in (
            (consumed, self.tokens_consumed_header_name, self.tokens_consumed_variable_name),
            (remaining_rate, self.remaining_tokens_header_name, self.remaining_tokens_variable_name),
            (
                remaining_quota,
                self.remaining_quota_tokens_header_name,
                self.remaining_quota_tokens_variable_name,
            ),
        ):
            self._publish(req, runtime, headers, value=value, header_name=header_name, variable_name=variable_name)

        _record_step(
            runtime,
            "llm-token-limit",
            {
                "counter_key": self.counter_key,
                "deferred": True,
                "tokens_consumed": consumed,
                "remaining_tokens": remaining_rate,
                "remaining_quota_tokens": remaining_quota,
            },
        )


@dataclass(frozen=True)
class LlmTokenLimit(PolicyNode):
    counter_key: str
    estimate_prompt_tokens: str
    tokens_per_minute: str | None = None
    token_quota: str | None = None
    token_quota_period: str | None = None
    retry_after_header_name: str | None = None
    retry_after_variable_name: str | None = None
    remaining_tokens_header_name: str | None = None
    remaining_tokens_variable_name: str | None = None
    remaining_quota_tokens_header_name: str | None = None
    remaining_quota_tokens_variable_name: str | None = None
    tokens_consumed_header_name: str | None = None
    tokens_consumed_variable_name: str | None = None

    def _quota_block(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        quota_store: Any,
        counter_key: str,
        token_quota: int,
        token_quota_period: str,
        estimate: bool,
        estimated_prompt_tokens: int,
        now: float,
    ) -> tuple[int, ResponseSpec | None]:
        """Check the longer-period quota. Returns (tokens used, refusal or None).

        Estimating counts the prompt before the call and refuses when it would
        push past the quota; not estimating only refuses once already at it.
        """
        if token_quota <= 0 or not isinstance(quota_store, dict):
            return 0, None
        entry = _llm_quota_entry(quota_store, f"llm-token-quota:{counter_key}", now=now, period=token_quota_period)
        used = int(entry.get("tokens") or 0)
        blocked = (used + estimated_prompt_tokens > token_quota) if estimate else (used >= token_quota)
        if not blocked:
            return used, None
        retry_after = max(1, math.ceil(float(entry.get("window_end") or now) - now))
        return used, self._limit_response(
            req,
            runtime,
            status_code=403,
            retry_after=retry_after,
            body=f"Token quota is exceeded. Try again in {retry_after} seconds.",
            counter_key=counter_key,
        )

    def _rate_block(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        rate_store: Any,
        counter_key: str,
        tokens_per_minute: int,
        estimate: bool,
        estimated_prompt_tokens: int,
        now: float,
    ) -> tuple[int, ResponseSpec | None]:
        """Check the per-minute budget. Returns (tokens used, refusal or None)."""
        if tokens_per_minute <= 0 or not isinstance(rate_store, dict):
            return 0, None
        bucket = _llm_rate_bucket(rate_store, f"llm-token-limit:{counter_key}")
        _prune_llm_rate_bucket(bucket, now)
        used = _llm_rate_tokens_used(bucket)
        blocked = (used + estimated_prompt_tokens > tokens_per_minute) if estimate else (used >= tokens_per_minute)
        if not blocked:
            return used, None
        retry_after = _llm_rate_retry_after(bucket, now)
        return used, self._limit_response(
            req,
            runtime,
            status_code=429,
            retry_after=retry_after,
            body=f"Token limit is exceeded. Try again in {retry_after} seconds.",
            counter_key=counter_key,
        )

    def _defer(
        self,
        runtime: PolicyRuntime | None,
        *,
        counter_key: str,
        tokens_per_minute: int,
        token_quota: int,
        token_quota_period: str,
        estimated_prompt_tokens: int,
    ) -> None:
        """Queue the real token accounting for after the response is known."""
        if runtime is None:
            return
        if self.tokens_consumed_variable_name:
            runtime.backend_variable_initializers.append((self.tokens_consumed_variable_name, estimated_prompt_tokens))
        runtime.deferred_actions.append(
            LlmTokenLimitDeferred(
                counter_key=counter_key,
                tokens_per_minute=tokens_per_minute,
                token_quota=token_quota,
                token_quota_period=token_quota_period,
                estimated_prompt_tokens=estimated_prompt_tokens,
                remaining_tokens_header_name=self.remaining_tokens_header_name,
                remaining_tokens_variable_name=self.remaining_tokens_variable_name,
                remaining_quota_tokens_header_name=self.remaining_quota_tokens_header_name,
                remaining_quota_tokens_variable_name=self.remaining_quota_tokens_variable_name,
                tokens_consumed_header_name=self.tokens_consumed_header_name,
                tokens_consumed_variable_name=self.tokens_consumed_variable_name,
            )
        )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Refuse calls already over a token budget, and defer the real counting.

        Actual usage is only known once the model has answered, so this stage
        checks the budgets and queues the accounting.
        """
        rate_store = req.variables.get("rate_limit_store")
        quota_store = req.variables.get("quota_store")
        if not isinstance(rate_store, dict) and not isinstance(quota_store, dict):
            return None

        counter_key = render_policy_value(self.counter_key, req, runtime)
        if not counter_key:
            raise HTTPException(status_code=500, detail="llm-token-limit requires counter-key")
        estimate = _policy_bool(self.estimate_prompt_tokens, req, runtime, default=False)
        tokens_per_minute = max(0, _policy_int(self.tokens_per_minute, req, runtime, default=0))
        token_quota = max(0, _policy_int(self.token_quota, req, runtime, default=0))
        token_quota_period = render_policy_value(self.token_quota_period or "", req, runtime).strip().lower()
        if token_quota > 0 and token_quota_period not in LLM_QUOTA_PERIODS:
            raise HTTPException(status_code=500, detail="llm-token-limit token-quota-period is invalid")

        estimate_prompt = estimate or _llm_request_is_streaming(req.body)
        estimated_prompt_tokens = _estimate_llm_tokens_from_text(_llm_prompt_text(req.body)) if estimate_prompt else 0
        now = time.time()

        used_quota, refusal = self._quota_block(
            req,
            runtime,
            quota_store=quota_store,
            counter_key=counter_key,
            token_quota=token_quota,
            token_quota_period=token_quota_period,
            estimate=estimate,
            estimated_prompt_tokens=estimated_prompt_tokens,
            now=now,
        )
        if refusal is not None:
            return refusal

        used_rate, refusal = self._rate_block(
            req,
            runtime,
            rate_store=rate_store,
            counter_key=counter_key,
            tokens_per_minute=tokens_per_minute,
            estimate=estimate,
            estimated_prompt_tokens=estimated_prompt_tokens,
            now=now,
        )
        if refusal is not None:
            return refusal

        # The deferred accounting reads the response body, so it must be buffered.
        req.variables["_policy_response_buffering_required"] = True
        self._defer(
            runtime,
            counter_key=counter_key,
            tokens_per_minute=tokens_per_minute,
            token_quota=token_quota,
            token_quota_period=token_quota_period,
            estimated_prompt_tokens=estimated_prompt_tokens,
        )
        _record_step(
            runtime,
            "llm-token-limit",
            {
                "counter_key": counter_key,
                "estimate_prompt_tokens": estimate,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "tokens_used_minute": used_rate,
                "tokens_used_quota": used_quota,
            },
        )
        return None

    def _limit_response(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        status_code: int,
        retry_after: int,
        body: str,
        counter_key: str,
    ) -> ResponseSpec:
        header_name = self.retry_after_header_name or "Retry-After"
        if self.retry_after_variable_name:
            req.variables[self.retry_after_variable_name] = retry_after
            _record_variable_write(runtime, self.retry_after_variable_name, retry_after, "llm-token-limit")
        _record_step(
            runtime,
            "llm-token-limit",
            {"counter_key": counter_key, "blocked": True, "status_code": status_code, "retry_after": retry_after},
        )
        # The LLM policy pages specify the status and retry header, but not
        # the human-readable refusal text. Reuse the APIM JSON envelope and
        # the simulator's existing rate/quota wording.
        headers = {
            "content-type": "application/json",
            header_name.lower(): str(retry_after),
        }
        return ResponseSpec(status_code=status_code, headers=headers, body=_json_throttle_body(status_code, body))


_DEFAULT_DIMENSION_SOURCES = {
    "api id": "api_id",
    "operation id": "operation_id",
    "subscription id": "subscription_id",
    "product id": "product_id",
    "user id": "user_id",
    "location": "location",
    "gateway id": "gateway_id",
    "backend id": "backend_id",
}


def _default_llm_dimension_value(req: PolicyRequest, name: str) -> str:
    normalized_name = name.strip().lower()
    source = _DEFAULT_DIMENSION_SOURCES.get(normalized_name)
    if source is None:
        raise HTTPException(status_code=500, detail=f"Dimension value is required for {name}")
    if normalized_name == "backend id" and req.section != "outbound":
        # The Learn reference restricts Backend ID to outbound policies. The
        # local gateway has no backend selection before its backend stage.
        return ""
    return _stringify_policy_value(req.variables.get(source))


@dataclass(frozen=True)
class LlmEmitTokenMetricDeferred(DeferredPolicyAction):
    namespace: str
    dimensions: tuple[tuple[str, str], ...]
    estimated_prompt_tokens: int

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        usage = _llm_observed_usage(req, estimated_prompt_tokens=self.estimated_prompt_tokens)
        emitter = runtime.llm_metric_emitter if runtime is not None else None
        if emitter is not None:
            attributes = {
                "apim.llm.metric.namespace": self.namespace,
                **{f"apim.llm.dimension.{name}": value for name, value in self.dimensions},
            }
            for token_type in ("prompt", "completion", "total"):
                if usage[token_type]:
                    emitter(usage[token_type], {**attributes, "apim.llm.token.type": token_type})
        _record_step(
            runtime,
            "llm-emit-token-metric",
            {
                "namespace": self.namespace,
                "dimensions": dict(self.dimensions),
                "prompt_tokens": usage["prompt"],
                "completion_tokens": usage["completion"],
                "total_tokens": usage["total"],
            },
        )


@dataclass(frozen=True)
class LlmEmitTokenMetric(PolicyNode):
    namespace: str
    dimensions: tuple[tuple[str, str | None], ...]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resolved: list[tuple[str, str]] = []
        for name_template, value in self.dimensions:
            name = render_policy_value(name_template, req, runtime)
            if value is None:
                resolved.append((name, _default_llm_dimension_value(req, name)))
            else:
                resolved.append((name, render_policy_value(value, req, runtime)))
        estimated_prompt_tokens = _estimate_llm_tokens_from_text(_llm_prompt_text(req.body))
        req.variables["_policy_response_buffering_required"] = True
        if runtime is not None:
            runtime.deferred_actions.append(
                LlmEmitTokenMetricDeferred(
                    namespace=self.namespace,
                    dimensions=tuple(resolved),
                    estimated_prompt_tokens=estimated_prompt_tokens,
                )
            )
        _record_step(
            runtime,
            "llm-emit-token-metric",
            {"namespace": self.namespace, "dimensions": dict(resolved)},
        )
        return None


@dataclass(frozen=True)
class EmitMetric(PolicyNode):
    name: str
    namespace: str
    value: str | None
    dimensions: tuple[tuple[str, str | None], ...]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        amount = _policy_float(self.value, req, runtime, default=1.0) if self.value else 1.0
        resolved: dict[str, str] = {}
        for dim_name_template, dim_value in self.dimensions:
            dim_name = render_policy_value(dim_name_template, req, runtime)
            if dim_value is None:
                resolved[dim_name] = _default_llm_dimension_value(req, dim_name)
            else:
                resolved[dim_name] = render_policy_value(dim_value, req, runtime)
        emitter = runtime.custom_metric_emitter if runtime is not None else None
        if emitter is not None:
            attributes = {
                "apim.metric.name": self.name,
                "apim.metric.namespace": self.namespace,
                **{f"apim.metric.dimension.{name}": value for name, value in resolved.items()},
            }
            emitter(amount, attributes)
        _record_step(
            runtime,
            "emit-metric",
            {"name": self.name, "namespace": self.namespace, "value": amount, "dimensions": resolved},
        )
        return None


def _parse_llm_token_limit(el: Element) -> LlmTokenLimit:
    counter_key = el.attrib.get("counter-key")
    if not counter_key:
        raise HTTPException(status_code=500, detail="llm-token-limit missing counter-key")
    estimate_prompt_tokens = el.attrib.get("estimate-prompt-tokens")
    if estimate_prompt_tokens is None:
        raise HTTPException(status_code=500, detail="llm-token-limit missing estimate-prompt-tokens")
    tokens_per_minute = el.attrib.get("tokens-per-minute")
    token_quota = el.attrib.get("token-quota")
    token_quota_period = el.attrib.get("token-quota-period")
    if not tokens_per_minute and not token_quota:
        raise HTTPException(
            status_code=500,
            detail="llm-token-limit requires tokens-per-minute or token-quota",
        )
    if token_quota and not token_quota_period:
        raise HTTPException(status_code=500, detail="llm-token-limit token-quota requires token-quota-period")
    return LlmTokenLimit(
        counter_key=counter_key,
        estimate_prompt_tokens=estimate_prompt_tokens,
        tokens_per_minute=tokens_per_minute,
        token_quota=token_quota,
        token_quota_period=token_quota_period,
        retry_after_header_name=el.attrib.get("retry-after-header-name"),
        retry_after_variable_name=el.attrib.get("retry-after-variable-name"),
        remaining_tokens_header_name=el.attrib.get("remaining-tokens-header-name"),
        remaining_tokens_variable_name=el.attrib.get("remaining-tokens-variable-name"),
        remaining_quota_tokens_header_name=el.attrib.get("remaining-quota-tokens-header-name"),
        remaining_quota_tokens_variable_name=el.attrib.get("remaining-quota-tokens-variable-name"),
        tokens_consumed_header_name=el.attrib.get("tokens-consumed-header-name"),
        tokens_consumed_variable_name=el.attrib.get("tokens-consumed-variable-name"),
    )


def _parse_llm_emit_token_metric(el: Element) -> LlmEmitTokenMetric:
    dimensions: list[tuple[str, str | None]] = []
    for child in el.findall("dimension"):
        name = (child.attrib.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=500, detail="llm-emit-token-metric dimension missing name")
        if (
            child.attrib.get("value") is None
            and not is_apim_expression(name)
            and name.lower() not in _DEFAULT_DIMENSION_SOURCES
        ):
            # The reference requires a value for non-default dimensions but
            # does not define the configuration error text.
            raise HTTPException(status_code=500, detail=f"Dimension value is required for {name}")
        dimensions.append((name, child.attrib.get("value")))
    if len(dimensions) > 5:
        # Learn documents the limit but not the policy-configuration error.
        # It does not exempt dimensions whose values come from APIM defaults,
        # so every configured dimension child counts toward the five.
        raise HTTPException(status_code=500, detail="llm-emit-token-metric allows at most 5 dimensions")
    return LlmEmitTokenMetric(
        namespace=(el.attrib.get("namespace") or "API Management").strip() or "API Management",
        dimensions=tuple(dimensions),
    )


def _parse_emit_metric(el: Element) -> EmitMetric:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="emit-metric missing name")
    dimensions: list[tuple[str, str | None]] = []
    for child in el.findall("dimension"):
        dim_name = (child.attrib.get("name") or "").strip()
        if not dim_name:
            raise HTTPException(status_code=500, detail="emit-metric dimension missing name")
        if (
            child.attrib.get("value") is None
            and not is_apim_expression(dim_name)
            and dim_name.lower() not in _DEFAULT_DIMENSION_SOURCES
        ):
            # The reference requires a value for non-default dimensions but
            # does not define the configuration error text.
            raise HTTPException(status_code=500, detail=f"Dimension value is required for {dim_name}")
        dimensions.append((dim_name, child.attrib.get("value")))
    if not dimensions:
        raise HTTPException(status_code=500, detail="emit-metric requires at least one dimension")
    if len(dimensions) > 5:
        # Learn documents the limit but not the policy-configuration error.
        # It does not exempt dimensions whose values come from APIM defaults,
        # so every configured dimension child counts toward the five.
        raise HTTPException(status_code=500, detail="emit-metric allows at most 5 dimensions")
    return EmitMetric(
        name=name,
        namespace=(el.attrib.get("namespace") or "API Management").strip() or "API Management",
        value=el.attrib.get("value"),
        dimensions=tuple(dimensions),
    )
