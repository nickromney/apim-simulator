"""Running policies in order, and the two that contain others: choose and retry.

Their parsers are in `app.policy_parser`, because parsing children needs every
other parser.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator
from dataclasses import dataclass

from fastapi import HTTPException

from app.policy_errors import element_name
from app.policy_model import Condition, PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import _policy_bool, _record_step, render_policy_value


@dataclass(frozen=True)
class Choose(PolicyNode):
    branches: list[tuple[Condition, list[PolicyNode]]]
    otherwise: list[PolicyNode]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Choose must be executed through apply_async")

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        for cond, steps in self.branches:
            if cond(req):
                _record_step(runtime, "choose", {"branch": "when"})
                return await _apply_steps_async(steps, req, runtime)
        _record_step(runtime, "choose", {"branch": "otherwise"})
        return await _apply_steps_async(self.otherwise, req, runtime)


_RETRY_MAX_COUNT = 50


@dataclass(frozen=True)
class Retry(PolicyNode):
    """Run child policies once, then again while the condition holds.

    https://learn.microsoft.com/en-us/azure/api-management/retry-policy
    The children run before the condition is first evaluated. count (1-50),
    interval, max-interval, delta and first-fast-retry may be expressions.
    Wait times: interval alone is fixed; interval and delta are linear,
    interval + (n - 1) * delta; adding max-interval makes them exponential,
    interval + 2^(n - 1) * random(0.8 delta, 1.2 delta), capped at max-interval.

    A retry that wraps forward-request cannot loop here, because the gateway
    forwards after the backend section. It registers itself for the request
    pipeline, which re-runs its children and forwards again; see
    `request_pipeline._retry_forward_request`.
    """

    condition: Condition
    count: str
    interval: str
    steps: list[PolicyNode]
    max_interval: str | None = None
    delta: str | None = None
    first_fast_retry: str | None = None
    wraps_forward: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Retry must be executed through apply_async")

    def retry_count(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
        raw = render_policy_value(self.count, req, runtime).strip()
        try:
            count = int(raw)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"retry count must be an integer: {raw}") from exc
        if not 1 <= count <= _RETRY_MAX_COUNT:
            raise HTTPException(status_code=500, detail="retry count must be between 1 and 50")
        return count

    def delay_seconds(self, retry_number: int, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
        """Seconds to wait before retry number `retry_number` (1-based)."""
        if retry_number == 1 and _policy_bool(self.first_fast_retry, req, runtime, default=False):
            return 0.0
        interval = _retry_seconds(self.interval, "interval", req, runtime)
        delta = _retry_seconds(self.delta, "delta", req, runtime) if self.delta else None
        max_interval = _retry_seconds(self.max_interval, "max-interval", req, runtime) if self.max_interval else None
        if delta is None:
            return interval
        if max_interval is None:
            return interval + (retry_number - 1) * delta
        jittered = random.uniform(delta * 0.8, delta * 1.2)  # noqa: S311 - retry jitter, not security
        return min(max_interval, interval + (2 ** (retry_number - 1)) * jittered)

    async def run_children(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> ResponseSpec | None:
        return await _apply_steps_async(self.steps, req, runtime)

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.wraps_forward:
            req.variables["_retry_forward"] = self
            _record_step(runtime, "retry", {"attempt": 0, "wraps_forward": True})
            return await self.run_children(req, runtime)
        out = await self.run_children(req, runtime)
        if out is not None:
            return out
        count = self.retry_count(req, runtime)
        for retry_number in range(1, count + 1):
            if not self.condition(req):
                _record_step(runtime, "retry", {"stopped": "condition", "retries": retry_number - 1})
                return None
            delay = self.delay_seconds(retry_number, req, runtime)
            _record_step(runtime, "retry", {"attempt": retry_number, "delay_seconds": delay})
            await retry_sleep(runtime, delay)
            out = await self.run_children(req, runtime)
            if out is not None:
                return out
        _record_step(runtime, "retry", {"stopped": "count", "retries": count})
        return None


def _retry_seconds(value: str | None, name: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> float:
    raw = render_policy_value(value or "", req, runtime).strip()
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"retry {name} must be a number of seconds: {raw}") from exc
    if seconds < 0:
        raise HTTPException(status_code=500, detail=f"retry {name} must not be negative")
    return seconds


async def retry_sleep(runtime: PolicyRuntime | None, seconds: float) -> None:
    """Wait between retries; tests replace the sleeper on the runtime."""
    if seconds <= 0:
        return
    if runtime is not None:
        runtime.missed_cache_keys.clear()  # the request waits here; see CacheLookupValue
    sleeper = runtime.sleep if runtime is not None and runtime.sleep is not None else asyncio.sleep
    await sleeper(seconds)


def _iter_policy_nodes(nodes: list[PolicyNode]) -> Iterator[PolicyNode]:
    for node in nodes:
        yield node
        if isinstance(node, Choose):
            for _condition, steps in node.branches:
                yield from _iter_policy_nodes(steps)
            yield from _iter_policy_nodes(node.otherwise)
        if isinstance(node, Retry):
            yield from _iter_policy_nodes(node.steps)


async def _apply_steps_async(
    steps: list[PolicyNode],
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
) -> ResponseSpec | None:
    for step in steps:
        _set_policy_execution_context(req, step)
        out = await step.apply_async(req, runtime)
        if out is not None:
            return out
    return None


def _set_policy_execution_context(req: PolicyRequest, step: PolicyNode) -> None:
    req.variables["_policy_step"] = element_name(step)
    req.variables["_policy_path"] = str(getattr(step, "_policy_path", "") or "")
    req.variables["_policy_id"] = str(getattr(step, "_policy_id", "") or "")
    req.variables["_policy_source"] = str(getattr(step, "_policy_source", "") or "")
