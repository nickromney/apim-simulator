"""Running policies in order, and the two that contain others: choose and retry.

Their parsers are in `app.policy_parser`, because parsing children needs every
other parser.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import HTTPException

from app.policy_errors import GatewayFailure, element_name
from app.policy_model import (
    IN_WAIT,
    WAIT_CHILD_OF,
    Condition,
    DeferredPolicyAction,
    PolicyNode,
    PolicyRequest,
    PolicyRuntime,
    ResponseSpec,
    WaitClaim,
    WaitVariables,
)
from app.policy_values import _json_throttle_body, _policy_bool, _record_step, render_policy_value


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

    async def run_children_again(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> ResponseSpec | None:
        """Run the children for another forward: slots their last run took are free, as its backend has answered."""
        for release in req.variables.pop("_retry_slots", ()):
            release()
        req.variables.pop("_forward_request_present", None)
        return await self._run_forwarding_children(req, runtime)

    async def _run_forwarding_children(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> ResponseSpec | None:
        held_before = len(PENDING_SLOT_RELEASES.get() or ())
        out = await self.run_children(req, runtime)
        req.variables["_retry_slots"] = (PENDING_SLOT_RELEASES.get() or [])[held_before:]
        return out

    def goes_again(self, req: PolicyRequest) -> bool:
        """Whether the condition asks for another run. An error in it is the retry's, not its last child's."""
        _set_policy_execution_context(req, self)
        return self.condition(req)

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        token = IN_RETRY.set(True)
        try:
            return await self._attempts(req, runtime)
        finally:
            IN_RETRY.reset(token)

    async def _attempts(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if self.wraps_forward:
            req.variables["_retry_forward"] = self
            _record_step(runtime, "retry", {"attempt": 0, "wraps_forward": True})
            return await self._run_forwarding_children(req, runtime)
        out = await self.run_children(req, runtime)
        if out is not None:
            return out
        count = self.retry_count(req, runtime)
        for retry_number in range(1, count + 1):
            if not self.goes_again(req):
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


# Slot releases still owed when the request ends; the pipeline settles them in a finally.
PENDING_SLOT_RELEASES: ContextVar[list[Callable[[], None]] | None] = ContextVar("pending_slot_releases", default=None)

_CONCURRENCY_MAX = 2147483647


def _slot_release(slots: dict[str, int], key: str) -> Callable[[], None]:
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        left = slots.get(key, 0) - 1
        if left > 0:
            slots[key] = left
        else:
            slots.pop(key, None)

    return release


@dataclass(frozen=True)
class _ReleaseSlotOnResponse(DeferredPolicyAction):
    release: Callable[[], None]

    def on_backend_response(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        self.release()

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        self.release()


@dataclass(frozen=True)
class LimitConcurrency(PolicyNode):
    """Run the children while holding one of `max-count` slots for the key.

    https://learn.microsoft.com/en-us/azure/api-management/limit-concurrency-policy
    A live gateway (2026-12-11) refused a call that found every slot taken at
    once, with 429 and Reason ConcurrencyLimitTimedOut; it did not queue. A slot
    taken around forward-request is held until the backend answers.
    """

    key: str
    max_count: str
    steps: list[PolicyNode]

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("LimitConcurrency must be executed through apply_async")

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        key = render_policy_value(self.key, req, runtime)
        limit = int(render_policy_value(self.max_count, req, runtime).strip())
        slots = runtime.concurrency_slots if runtime is not None else {}
        if slots.get(key, 0) >= limit:
            _record_step(runtime, "limit-concurrency", {"key": key, "refused": True})
            message = "Failed to enter concurrency limited section"
            return ResponseSpec(
                status_code=429, headers={"Content-Type": "application/json"}, body=_json_throttle_body(429, message)
            )
        slots[key] = slots.get(key, 0) + 1
        release = _slot_release(slots, key)
        forwarding_before = bool(req.variables.get("_forward_request_present"))
        try:
            out = await _apply_steps_async(self.steps, req, runtime)
        except BaseException:
            release()
            raise
        forwards = out is None and not forwarding_before and bool(req.variables.get("_forward_request_present"))
        pending = PENDING_SLOT_RELEASES.get()
        if forwards and runtime is not None and pending is not None:
            runtime.deferred_actions.append(_ReleaseSlotOnResponse(release))
            pending.append(release)
        else:
            release()
        return out


# The children a live gateway accepts in a wait, in the order its refusal lists them
# (2026-12-12). Microsoft's page names only send-request, cache-lookup-value and choose.
WAIT_CHILDREN = (
    "choose",
    "forward-request",
    "send-request",
    "cache-lookup-value",
    "cache-store-value",
    "authentication-managed-identity",
    "authentication-token",
)
# Set while a retry runs its children: a live gateway saves a wait inside a retry, then fails it.
IN_RETRY: ContextVar[bool] = ContextVar("apim_in_retry", default=False)


@dataclass(frozen=True)
class Wait(PolicyNode):
    """Run the child policies at the same time, then go on.

    https://learn.microsoft.com/en-us/azure/api-management/wait-policy
    Matched to a live gateway on 2026-12-12 (docs/WAIT-POLICY.md): for="all"
    waits for every child and then raises the first failure; for="any" goes on
    when the first child finishes, failing if it failed, and abandons the rest,
    whose variables are never set. A return-response inside a child is ignored.
    """

    steps: list[PolicyNode]
    wait_for: str = "all"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("Wait must be executed through apply_async")

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if IN_RETRY.get():
            raise GatewayFailure("The method or operation is not implemented.")
        wait_for = render_policy_value(self.wait_for, req, runtime).strip()
        if wait_for not in {"all", "any"}:
            # As a live gateway failed it (2026-12-15); a literal is refused at save instead.
            raise GatewayFailure(
                f"Expression value is invalid. `{wait_for}` is not a valid value for `for`.",
                reason="ExpressionValueValidationFailure",
            )
        claim = WaitClaim() if wait_for == "any" else None
        with _guarded_variables(req):
            tasks, settled = await _run_wait_children(self.steps, wait_for, claim, req, runtime)
        _record_step(runtime, "wait", {"for": wait_for, "children": len(tasks), "finished": len(settled)})
        # For "any" only the first child to finish counts, even when a sibling finished before this
        # task woke. It is the child that claimed the wait; a same-turn tie goes to the first to end.
        judged = [tasks[claim.winner]] if claim is not None and claim.winner is not None else settled
        failures = [failure for task in judged if not task.cancelled() and (failure := task.exception()) is not None]
        if failures:
            raise failures[0]
        # A return-response in a child does not end the request on a live gateway.
        return None


@contextmanager
def _guarded_variables(req: PolicyRequest) -> Generator[None]:
    """Guard both sets of variables for the outermost wait, until every child of it and of any wait in it has ended.

    Then the request gets its own dicts back, with the changes made, because callers share them.
    """
    if isinstance(req.variables, WaitVariables):
        yield
        return
    variables, policy_variables = req.variables, req.policy_variables
    req.variables, req.policy_variables = WaitVariables(variables), WaitVariables(policy_variables)
    try:
        yield
    finally:
        for own, guarded in ((variables, req.variables), (policy_variables, req.policy_variables)):
            own.clear()
            own.update(guarded)
        req.variables, req.policy_variables = variables, policy_variables


async def _run_wait_children(
    steps: list[PolicyNode], wait_for: str, claim: WaitClaim | None, req: PolicyRequest, runtime: PolicyRuntime | None
) -> tuple[list[asyncio.Task[ResponseSpec | None]], list[asyncio.Future[ResponseSpec | None]]]:
    """Start every child, wait for all or the first, and end the rest; returns the tasks and those settled in time."""
    finished: list[asyncio.Future[ResponseSpec | None]] = []
    tasks = [
        asyncio.ensure_future(_run_wait_child(step, index, claim, req, runtime)) for index, step in enumerate(steps)
    ]
    for task in tasks:
        task.add_done_callback(finished.append)
    try:
        await asyncio.wait(tasks, return_when=asyncio.ALL_COMPLETED if wait_for == "all" else asyncio.FIRST_COMPLETED)
        return tasks, list(finished)
    finally:
        # asyncio.wait leaves its tasks running when this task is cancelled, so clean up regardless.
        # gather retrieves each child's exception (no unretrieved-exception warning), and a cancelled
        # gather still waits for every child to end, so a second cancellation cannot leave one running.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_wait_child(
    step: PolicyNode, index: int, claim: WaitClaim | None, req: PolicyRequest, runtime: PolicyRuntime | None
) -> ResponseSpec | None:
    """Run one child of a wait in its own task; the first child of an "any" wait to end claims it."""
    IN_WAIT.set(True)  # this task runs in a copy of the parent's context, so it ends with the task
    if claim is not None:
        # This task runs in a copy of the parent's context, so the entry ends with the task.
        WAIT_CHILD_OF.set((*WAIT_CHILD_OF.get(), (claim, index)))
    try:
        return await _apply_steps_async([step], req, runtime)
    finally:
        # Claimed in the same step that ends the task, before any sibling runs again.
        if claim is not None and claim.winner is None:
            claim.winner = index


def _iter_policy_nodes(nodes: list[PolicyNode]) -> Iterator[PolicyNode]:
    for node in nodes:
        yield node
        if isinstance(node, Choose):
            for _condition, steps in node.branches:
                yield from _iter_policy_nodes(steps)
            yield from _iter_policy_nodes(node.otherwise)
        if isinstance(node, Retry | LimitConcurrency | Wait):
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
    # What an earlier policy found, such as a validation in `detect` mode, is not this one's error.
    req.variables.pop("_policy_error_detail", None)
    req.variables.pop("_policy_error_reason", None)
    req.variables["_policy_step"] = element_name(step)
    req.variables["_policy_path"] = str(getattr(step, "_policy_path", "") or "")
    req.variables["_policy_id"] = str(getattr(step, "_policy_id", "") or "")
    req.variables["_policy_source"] = str(getattr(step, "_policy_source", "") or "")
