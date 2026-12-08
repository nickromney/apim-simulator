"""Backend fault and latency injection for tests of retry, circuit-breaker and pool behaviour.

Rules are process-local runtime state held on ``app.state.fault_store``. They
are never written to the config file and ``POST /apim/management/reset`` drops
them. The gateway asks the store for an outcome at the point where it would
call the backend, so an injected outcome takes the paths a real one takes:
gateway retries, pool breakers, ``<retry>``, on-error and traces.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Request
from pydantic import ConfigDict, Field, model_validator

from app.management_body import ManagementBody

if TYPE_CHECKING:
    from app.management_service import ManagementService

_STRICT = ConfigDict(extra="forbid", strict=True)


class StatusFault(ManagementBody):
    """The backend appears to answer with this status."""

    model_config = _STRICT
    type: Literal["status"]
    status: int = Field(ge=400, le=599)
    retry_after_seconds: int | None = Field(default=None, ge=0)
    body: str | None = None


class ConnectionErrorFault(ManagementBody):
    """The backend cannot be reached."""

    model_config = _STRICT
    type: Literal["connection_error"]


class TimeoutFault(ManagementBody):
    """The backend call times out."""

    model_config = _STRICT
    type: Literal["timeout"]


Fault = Annotated[StatusFault | ConnectionErrorFault | TimeoutFault, Field(discriminator="type")]


class FaultRule(ManagementBody):
    model_config = _STRICT
    # GET reports how often a rule fired; a PUT that sends it back starts the count again.
    read_only = frozenset({"fired"})

    name: str = Field(min_length=1, max_length=128)
    backend: str | None = Field(default=None, min_length=1)
    api: str | None = Field(default=None, min_length=1)
    probability: float = Field(default=1.0, ge=0, le=1)
    times: int | None = Field(default=None, ge=1)
    latency_ms: int | None = Field(default=None, ge=0)
    fault: Fault | None = None

    @model_validator(mode="after")
    def _does_something(self) -> FaultRule:
        if self.latency_ms is None and self.fault is None:
            raise ValueError("A rule needs at least one of latency_ms and fault")
        return self


class FaultRuleSet(ManagementBody):
    model_config = _STRICT

    seed: int | None = None
    rules: list[FaultRule] = Field(max_length=100)

    @model_validator(mode="after")
    def _unique_names(self) -> FaultRuleSet:
        seen: set[str] = set()
        for rule in self.rules:
            if rule.name in seen:
                raise ValueError(f"Duplicate rule name: {rule.name}")
            seen.add(rule.name)
        return self


@dataclass
class _ActiveRule:
    rule: FaultRule
    fired: int = 0


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


@dataclass
class Injection:
    """What the rules decided for one backend call."""

    rules: list[str]
    latency_ms: int
    fault: StatusFault | ConnectionErrorFault | TimeoutFault | None

    def trace_record(self, *, attempt: int, backend_id: str) -> dict[str, Any]:
        record: dict[str, Any] = {
            "attempt": attempt,
            "backend_id": backend_id or None,
            "rules": self.rules,
            "latency_ms": self.latency_ms,
            "fault": self.fault.type if self.fault is not None else None,
        }
        if isinstance(self.fault, StatusFault):
            record["status"] = self.fault.status
        return record

    async def outcome(self, request: httpx.Request, *, timeout_seconds: float) -> httpx.Response | None:
        """Wait, then fail as the backend would. None means: now call the real backend."""
        delay = self.latency_ms / 1000
        if delay >= timeout_seconds:
            # A backend this slow never answers inside the forward timeout.
            await _sleep(timeout_seconds)
            raise httpx.ReadTimeout("Injected latency exceeded the backend timeout", request=request)
        if delay:
            await _sleep(delay)
        fault = self.fault
        if fault is None:
            return None
        if isinstance(fault, ConnectionErrorFault):
            raise httpx.ConnectError("Injected fault: backend connection failed", request=request)
        if isinstance(fault, TimeoutFault):
            raise httpx.ReadTimeout("Injected fault: backend timed out", request=request)
        return _status_response(fault, request)


def _status_response(fault: StatusFault, request: httpx.Request) -> httpx.Response:
    headers: dict[str, str] = {}
    if fault.retry_after_seconds is not None:
        headers["retry-after"] = str(fault.retry_after_seconds)
    if fault.body:
        headers["content-type"] = _body_content_type(fault.body)
    return httpx.Response(fault.status, headers=headers, content=(fault.body or "").encode("utf-8"), request=request)


def _body_content_type(body: str) -> str:
    try:
        json.loads(body)
    except ValueError:
        return "text/plain; charset=utf-8"
    return "application/json"


@dataclass
class FaultStore:
    """The current rule set, its hit counts and the generator that decides probability."""

    seed: int | None = None
    rules: list[_ActiveRule] = field(default_factory=list)
    _rng: random.Random = field(default_factory=random.Random)

    def replace(self, rule_set: FaultRuleSet) -> None:
        self.seed = rule_set.seed
        self.rules = [_ActiveRule(rule) for rule in rule_set.rules]
        # Reproducible runs come from the seed; without one the generator seeds itself from the OS.
        self._rng = random.Random(rule_set.seed) if rule_set.seed is not None else random.Random()

    def clear(self) -> int:
        cleared = len(self.rules)
        self.replace(FaultRuleSet(seed=None, rules=[]))
        return cleared

    def describe(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "rules": [{**active.rule.model_dump(mode="json"), "fired": active.fired} for active in self.rules],
        }

    def _fires(self, active: _ActiveRule, backend_ids: tuple[str, ...], api_id: str | None) -> bool:
        rule = active.rule
        if rule.backend is not None and rule.backend not in backend_ids:
            return False
        if rule.api is not None and rule.api != api_id:
            return False
        if rule.times is not None and active.fired >= rule.times:
            return False
        # A certain rule draws nothing, so adding one does not shift the sequence the others see.
        return rule.probability >= 1 or self._rng.random() < rule.probability

    def plan(self, *, backend_ids: tuple[str, ...], api_id: str | None) -> Injection | None:
        """Decide one backend call.

        Rules are tried in order. A latency-only rule that fires adds its delay
        and the walk continues; the first rule that fires with a fault ends it,
        so faults never stack.
        """
        fired: list[str] = []
        latency_ms = 0
        fault = None
        for active in self.rules:
            if not self._fires(active, backend_ids, api_id):
                continue
            active.fired += 1
            fired.append(active.rule.name)
            latency_ms += active.rule.latency_ms or 0
            if active.rule.fault is not None:
                fault = active.rule.fault
                break
        if not fired:
            return None
        return Injection(rules=fired, latency_ms=latency_ms, fault=fault)


def build_fault_router(*, require_management_plane: Callable[[], ManagementService]) -> APIRouter:
    from app.security import require_management_access

    router = APIRouter()

    @router.get("/apim/management/faults")
    async def get_faults(request: Request) -> dict[str, Any]:
        require_management_access(request, permission="read", global_only=True)
        return request.app.state.fault_store.describe()

    @router.put("/apim/management/faults")
    async def put_faults(body: FaultRuleSet, request: Request) -> dict[str, Any]:
        require_management_access(request, permission="operate", global_only=True)
        store: FaultStore = request.app.state.fault_store
        store.replace(body)
        return store.describe()

    @router.delete("/apim/management/faults")
    async def delete_faults(request: Request) -> dict[str, Any]:
        require_management_access(request, permission="operate", global_only=True)
        # 200 with a body, as every other management DELETE answers.
        return {"deleted": True, "rules": request.app.state.fault_store.clear()}

    return router
