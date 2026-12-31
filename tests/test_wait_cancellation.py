"""The wait policy cleans up its children, and for="any" is judged by the first child to finish.

What a live gateway did is in tests/test_live_apim_wait.py and docs/WAIT-POLICY.md.
Either child may win a tie on a live gateway (2026-12-15); tests named `simulator_rule` pin the simulator's own rule, that the
first done callback wins.
"""

from __future__ import annotations

import asyncio
import gc

import httpx
import pytest

from app.config import GatewayConfig
from app.policy import PolicyRequest, PolicyRuntime, apply_inbound_async, parse_policies_xml
from app.policy_errors import PolicyConnectionError


def _send(name: str) -> str:
    return (
        f'<send-request mode="new" response-variable-name="{name}" timeout="5" ignore-error="false">'
        f"<set-url>http://callout.test/{name}</set-url><set-method>GET</set-method></send-request>"
    )


def _policies(wait_for: str, names: tuple[str, ...]):
    children = "".join(_send(name) for name in names)
    return parse_policies_xml(f'<policies><inbound><wait for="{wait_for}">{children}</wait></inbound></policies>')


def _request() -> PolicyRequest:
    return PolicyRequest(method="GET", path="/api/test", query={}, headers={}, variables={})


def _runtime(handler) -> PolicyRuntime:
    return PolicyRuntime(
        gateway_config=GatewayConfig(allow_anonymous=True),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def _until(condition) -> None:
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


async def _yield(turns: int = 10) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


async def _cancel_parent(wait_for: str, handler, entered: list[str]) -> tuple[PolicyRequest, list[asyncio.Task]]:
    """Start a wait, cancel it once both callouts are in flight, and return the tasks it left behind."""
    req = _request()
    before = asyncio.all_tasks()
    parent = asyncio.ensure_future(apply_inbound_async([_policies(wait_for, ("a", "b"))], req, _runtime(handler)))
    await _until(lambda: len(entered) == 2)
    parent.cancel()
    cancelled = False
    try:
        await parent
    except asyncio.CancelledError:
        cancelled = True
    assert cancelled, "the caller awaiting a cancelled wait sees CancelledError"
    assert parent.cancelled()
    left = [task for task in asyncio.all_tasks() - before - {asyncio.current_task()} if not task.done()]
    return req, left


@pytest.mark.parametrize("wait_for", ["any", "all"])
def test_a_cancelled_wait_leaves_no_child_running_and_sets_no_variable(wait_for: str) -> None:
    async def scenario() -> None:
        release = asyncio.Event()
        entered: list[str] = []
        completed: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            entered.append(request.url.path)
            await release.wait()
            completed.append(request.url.path)
            return httpx.Response(200)

        req, left = await _cancel_parent(wait_for, handler, entered)
        assert left == []
        release.set()
        await _yield()
        assert completed == []
        assert "a" not in req.policy_variables
        assert "b" not in req.policy_variables

    asyncio.run(scenario())


@pytest.mark.parametrize("wait_for", ["any", "all"])
def test_a_child_failing_while_the_wait_is_cancelled_logs_no_unretrieved_exception(wait_for: str) -> None:
    async def scenario() -> None:
        unhandled: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))
        release = asyncio.Event()
        entered: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            entered.append(request.url.path)
            try:
                await release.wait()
            except asyncio.CancelledError:
                if request.url.path == "/b":
                    # A callout that fails as it is torn down, rather than ending cancelled.
                    raise httpx.ReadTimeout("timed out", request=request) from None
                raise
            if request.url.path == "/b":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200)

        req, left = await _cancel_parent(wait_for, handler, entered)
        release.set()
        await _yield()
        del left
        gc.collect()
        await _yield()
        assert [context.get("message") for context in unhandled] == []
        assert "a" not in req.policy_variables

    asyncio.run(scenario())


@pytest.mark.parametrize("wait_for", ["any", "all"])
def test_a_second_cancellation_during_cleanup_still_waits_for_every_child(wait_for: str) -> None:
    async def scenario() -> None:
        entered: list[str] = []
        torn_down: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            entered.append(request.url.path)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Slow teardown keeps the children running when the second cancellation arrives.
                await _yield(3)
                torn_down.append(request.url.path)
                raise
            return httpx.Response(200)

        req = _request()
        before = asyncio.all_tasks()
        parent = asyncio.ensure_future(apply_inbound_async([_policies(wait_for, ("a", "b"))], req, _runtime(handler)))
        await _until(lambda: len(entered) == 2)
        parent.cancel()
        await asyncio.sleep(0)
        assert torn_down == []
        parent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await parent
        left = [task for task in asyncio.all_tasks() - before - {asyncio.current_task()} if not task.done()]
        assert left == []
        assert sorted(torn_down) == ["/a", "/b"]

    asyncio.run(scenario())


def _any_handler(timing: dict[str, str]):
    """`timing` says when each callout answers: now, after one loop turn, or never (blocked)."""
    never = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.strip("/")
        when = timing[name]
        if when == "turn":
            await asyncio.sleep(0)
        elif when == "blocked":
            await never.wait()
        if name == "ok":
            return httpx.Response(200)
        raise httpx.ReadTimeout("timed out", request=request)

    return handler


async def _run_any(order: tuple[str, str], timing: dict[str, str]) -> PolicyRequest:
    req = _request()
    await apply_inbound_async([_policies("any", order)], req, _runtime(_any_handler(timing)))
    return req


@pytest.mark.parametrize(
    ("order", "timing"),
    [
        pytest.param(("ok", "bad"), {"ok": "now", "bad": "now"}, id="same-turn-ok-declared-first"),
        pytest.param(("ok", "bad"), {"ok": "now", "bad": "turn"}, id="one-turn-gap-ok-declared-first"),
        pytest.param(("bad", "ok"), {"ok": "now", "bad": "turn"}, id="one-turn-gap-ok-declared-second"),
        pytest.param(("ok", "bad"), {"ok": "now", "bad": "blocked"}, id="clearly-first-ok-declared-first"),
        pytest.param(("bad", "ok"), {"ok": "now", "bad": "blocked"}, id="clearly-first-ok-declared-second"),
    ],
)
def test_wait_any_goes_on_when_the_first_child_to_finish_succeeded(
    order: tuple[str, str], timing: dict[str, str]
) -> None:
    req = asyncio.run(_run_any(order, timing))
    assert "ok" in req.policy_variables
    assert "bad" not in req.policy_variables


@pytest.mark.parametrize(
    "order",
    [pytest.param(("bad", "ok"), id="bad-declared-first"), pytest.param(("ok", "bad"), id="bad-declared-second")],
)
def test_wait_any_fails_when_the_first_child_to_finish_failed(order: tuple[str, str]) -> None:
    with pytest.raises(PolicyConnectionError, match="send-request failed: timed out"):
        asyncio.run(_run_any(order, {"ok": "blocked", "bad": "now"}))


def test_wait_any_same_turn_tie_is_judged_by_the_first_done_callback_simulator_rule() -> None:
    """Both finish in the same turn; the one declared first finishes first and decides."""
    with pytest.raises(PolicyConnectionError, match="send-request failed: timed out"):
        asyncio.run(_run_any(("bad", "ok"), {"ok": "now", "bad": "now"}))


def test_wait_all_still_fails_on_a_failing_child_once_every_child_has_finished() -> None:
    async def scenario() -> list[str]:
        answered: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            name = request.url.path.strip("/")
            if name == "bad":
                raise httpx.ReadTimeout("timed out", request=request)
            await asyncio.sleep(0.01)
            answered.append(name)
            return httpx.Response(200)

        req = _request()
        with pytest.raises(PolicyConnectionError, match="send-request failed: timed out"):
            await apply_inbound_async([_policies("all", ("bad", "ok"))], req, _runtime(handler))
        assert "ok" in req.policy_variables
        return answered

    assert asyncio.run(scenario()) == ["ok"]
