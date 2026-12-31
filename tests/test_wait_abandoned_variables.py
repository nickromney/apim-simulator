"""With wait for="any", the first child to finish decides the variables as well as the result.

A live gateway (2026-12-12, docs/WAIT-POLICY.md) never set an abandoned child's
variable. The simulator wakes the wait an event-loop turn or more after the first
child finishes, so these tests pin that a sibling finishing in that window, or in
the same turn, sets nothing. Which child counts as first in a same-turn tie was
not recorded; `simulator_rule` tests pin the simulator's own order.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.config import GatewayConfig
from app.policy import PolicyRequest, PolicyRuntime, apply_inbound_async, parse_policies_xml
from app.policy_model import PolicyTraceCollector

NAMES = ("ok1", "ok2", "ok3", "bad", "a", "b1", "b2", "c", "x", "slow")


def _send(name: str, *, ignore_error: bool = False) -> str:
    return (
        f'<send-request mode="new" response-variable-name="{name}" timeout="5" '
        f'ignore-error="{"true" if ignore_error else "false"}">'
        f"<set-url>http://callout.test/{name}</set-url><set-method>GET</set-method></send-request>"
    )


def _choose(*children: str) -> str:
    return f'<choose><when condition="@(true)">{"".join(children)}</when></choose>'


def _wait(wait_for: str, *children: str) -> str:
    return f'<wait for="{wait_for}">{"".join(children)}</wait>'


def _set(name: str) -> str:
    return f'<set-variable name="{name}" value="set" />'


def _handler(timing: dict[str, int | asyncio.Event]):
    """Each callout answers after that many loop turns, or once its event is set; `bad*` times out."""

    async def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.strip("/")
        when = timing[name]
        if isinstance(when, asyncio.Event):
            await when.wait()
        else:
            for _ in range(when):
                await asyncio.sleep(0)
        if name.startswith("bad"):
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200)

    return handler


def _request() -> PolicyRequest:
    return PolicyRequest(method="GET", path="/api/test", query={}, headers={}, variables={})


async def _run(
    inbound: str,
    timing: dict[str, int | asyncio.Event],
    req: PolicyRequest | None = None,
    trace: PolicyTraceCollector | None = None,
) -> PolicyRequest:
    req = req if req is not None else _request()
    runtime = PolicyRuntime(
        gateway_config=GatewayConfig(allow_anonymous=True),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler(timing))),
        trace=trace,
    )
    await apply_inbound_async([parse_policies_xml(f"<policies><inbound>{inbound}</inbound></policies>")], req, runtime)
    return req


def _set_names(req: PolicyRequest) -> set[str]:
    return {name for name in NAMES if name in req.policy_variables}


def _outcome(
    inbound: str, timing: dict[str, int | asyncio.Event], trace: PolicyTraceCollector | None = None
) -> tuple[str, set[str]]:
    """What the wait did: 'ok' or the exception's name, and which variables were set."""
    req = _request()
    try:
        asyncio.run(_run(inbound, timing, req, trace))
        result = "ok"
    except Exception as exc:  # noqa: BLE001 - the outcome is compared, not handled
        result = type(exc).__name__
    return result, _set_names(req)


# Scenarios as (inbound, timing, expected outcome); also replayed with tracing on below.
SCENARIOS = {
    "same-turn-tie-ok1-declared-first-simulator_rule": (
        _wait("any", _send("ok1"), _send("ok2")),
        {"ok1": 0, "ok2": 0},
        ("ok", {"ok1"}),
    ),
    "same-turn-tie-ok2-declared-first-simulator_rule": (
        _wait("any", _send("ok2"), _send("ok1")),
        {"ok1": 0, "ok2": 0},
        ("ok", {"ok2"}),
    ),
    "same-turn-tie-failed-winner-simulator_rule": (
        _wait("any", _send("bad"), _send("ok1")),
        {"bad": 0, "ok1": 0},
        ("PolicyConnectionError", set()),
    ),
    "one-turn-gap-loser-declared-second": (
        _wait("any", _send("ok1"), _send("ok2")),
        {"ok1": 0, "ok2": 1},
        ("ok", {"ok1"}),
    ),
    "one-turn-gap-loser-declared-first": (
        _wait("any", _send("ok2"), _send("ok1")),
        {"ok1": 0, "ok2": 1},
        ("ok", {"ok1"}),
    ),
    "one-turn-gap-after-a-failed-winner": (
        _wait("any", _send("ok1"), _send("bad")),
        {"bad": 0, "ok1": 1},
        ("PolicyConnectionError", set()),
    ),
    "ignored-error-winner-sets-null-and-the-loser-nothing": (
        _wait("any", _send("bad", ignore_error=True), _send("ok1")),
        {"bad": 0, "ok1": 1},
        ("ok", {"bad"}),
    ),
    "all-sets-every-childs-variable": (
        _wait("all", _send("ok1"), _send("ok2"), _send("ok3")),
        {"ok1": 0, "ok2": 1, "ok3": 5},
        ("ok", {"ok1", "ok2", "ok3"}),
    ),
    "choose-loser-set-variable-after-the-winner-is-skipped": (
        _wait("any", _send("ok1"), _choose(_send("ok2"), _set("x"))),
        {"ok1": 0, "ok2": 0},
        ("ok", {"ok1"}),
    ),
    "choose-loser-set-variable-before-the-winner-is-kept": (
        _wait("any", _choose(_set("x"), _send("slow")), _send("ok1")),
        {"ok1": 1, "slow": 50},
        ("ok", {"ok1", "x"}),
    ),
    "inner-any-inside-an-outer-all-child-follows-its-own-rule": (
        _wait("all", _send("a"), _choose(_wait("any", _send("b1"), _send("b2")))),
        {"a": 3, "b1": 0, "b2": 1},
        ("ok", {"a", "b1"}),
    ),
    "inner-all-inside-the-winning-outer-any-child-sets-every-variable": (
        _wait("any", _choose(_wait("all", _send("b1"), _send("b2"))), _send("c")),
        {"b1": 0, "b2": 1, "c": 50},
        ("ok", {"b1", "b2"}),
    ),
    "inner-all-inside-a-losing-outer-any-child-honours-the-outer-winner": (
        _wait("any", _send("c"), _choose(_wait("all", _send("b1"), _send("b2")))),
        {"c": 0, "b1": 0, "b2": 0},
        ("ok", {"c"}),
    ),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_only_the_first_child_to_finish_sets_variables(name: str) -> None:
    inbound, timing, expected = SCENARIOS[name]
    assert _outcome(inbound, timing) == expected


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_tracing_does_not_change_which_variables_are_set(name: str) -> None:
    inbound, timing, expected = SCENARIOS[name]
    trace = PolicyTraceCollector()
    assert _outcome(inbound, timing, trace) == expected
    written = {write["name"] for write in trace.variable_writes} & set(NAMES)
    assert written == expected[1], "the trace lists only the writes that were kept"


def test_a_loser_released_after_the_wait_returned_sets_nothing() -> None:
    async def scenario() -> PolicyRequest:
        release = asyncio.Event()
        req = await _run(_wait("any", _send("ok2"), _send("ok1")), {"ok1": 0, "ok2": release})
        release.set()
        for _ in range(10):
            await asyncio.sleep(0)
        return req

    assert _set_names(asyncio.run(scenario())) == {"ok1"}


def test_the_wait_leaves_the_same_variables_dict_on_the_request() -> None:
    """Callers share the dict between requests (PolicyRequest(policy_variables=...)); a wait must not replace it."""

    async def scenario() -> None:
        variables: dict = {"before": 1}
        req = PolicyRequest(
            method="GET", path="/api/test", query={}, headers={}, variables={}, policy_variables=variables
        )
        await _run(_wait("any", _send("ok1"), _send("ok2")) + _set("x"), {"ok1": 0, "ok2": 1}, req)
        assert req.policy_variables is variables
        assert type(req.policy_variables) is dict
        assert {"before", "ok1", "x"} <= set(variables)
        assert "ok2" not in variables

    asyncio.run(scenario())


def test_variable_writers_outside_a_wait_are_unchanged() -> None:
    inbound = (
        _send("ok1")
        + _send("bad", ignore_error=True)
        + _set("x")
        + '<cache-store-value key="k" value="cached" duration="60" />'
        + '<cache-lookup-value key="k" variable-name="c" />'
        + '<cache-lookup-value key="missing" variable-name="slow" default-value="fallback" />'
    )

    async def scenario() -> PolicyRequest:
        return await _run(inbound, {"ok1": 0, "bad": 0})

    req = asyncio.run(scenario())
    assert req.policy_variables["ok1"].StatusCode == 200
    assert req.policy_variables["bad"] is None
    assert req.policy_variables["x"] == "set"
    assert req.policy_variables["c"] == "cached"
    assert req.policy_variables["slow"] == "fallback"
