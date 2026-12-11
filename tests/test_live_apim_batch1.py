"""Quotas, token limits, bearer keys, the value cache, retry and json-to-xml, as a live APIM answered on 2026-12-11.

`fixtures/azure_batch1_2026-12-11.json` holds each operation's policy and the
calls made to it, and the mock backend below is the one those calls reached.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import (
    ApiConfig,
    GatewayConfig,
    OperationConfig,
    Subscription,
    SubscriptionConfig,
    SubscriptionKeyPair,
)
from app.main import create_app

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_batch1_2026-12-11.json").read_text())
BACKEND = "http://192.0.2.10:8080"
PROMPT = "Tell me a short story about a small boat that sails across a wide blue sea."
LONG_PROMPT = "boat " * 300
WORDS = "one two three four five"
# What the service counted for each of those texts. The simulator has no tokeniser.
# The live estimates were 24 and 308: 3, plus 3 for the message, 1 for the role, and these tokens of its content.
TOKENS = {PROMPT: 17, LONG_PROMPT.strip(): 301, WORDS: 5}
SECRETS = {"<key>": "right-key", "<wrong-key>": "wrong-key"}


def _completion(query: dict[str, str]) -> httpx.Response:
    prompt, completion = int(query.get("p", 10)), int(query.get("c", 5))
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
    if not query.get("s"):
        reply = {"choices": [{"message": {"role": "assistant", "content": WORDS}}]}
        return httpx.Response(200, json=reply if query.get("nousage") else {**reply, "usage": usage})
    events = [{"choices": [{"delta": {"content": word + " "}}]} for word in WORDS.split()]
    if query.get("u"):
        events.append({"choices": [], "usage": usage})
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})


def _backend(request: httpx.Request) -> httpx.Response:
    query = dict(parse_qsl(request.url.query.decode()))
    if request.url.port == 1:
        raise httpx.ConnectError("refused", request=request)
    if request.url.host == "192.0.2.99":
        raise httpx.ConnectTimeout("timed out", request=request)
    if request.url.path.endswith("/drop"):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
    if request.url.path.endswith("/failstatus"):
        return httpx.Response(503, json={})
    if request.url.path.endswith("/chat/completions"):
        return _completion(query)
    headers = {"content-type": "text/plain"}
    if "h" in query:
        headers["x-pad"] = "h" * int(query["h"])
    return httpx.Response(200, content=b"x" * int(query.get("n", 0)), headers=headers)


async def _no_sleep(seconds: float) -> None:
    return None


class _Gateway:
    """The simulator with every captured operation, and the backend requests it made."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

        def backend(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            return _backend(request)

        config = GatewayConfig(
            allow_anonymous=True,
            subscription=SubscriptionConfig(
                required=True,
                subscriptions={
                    "demo": Subscription(
                        id="sub1", name="demo", keys=SubscriptionKeyPair(primary="right-key", secondary="other-key")
                    )
                },
            ),
            apis={
                "sim-parity": ApiConfig(
                    name="sim-parity",
                    path="sim-parity",
                    upstream_base_url=BACKEND,
                    subscription_required=False,
                    policies_xml=CAPTURE["api_policy"],
                    operations={
                        name: OperationConfig(
                            name=name,
                            method=CAPTURE["methods"].get(name, "POST"),
                            url_template=f"/{name}/*",
                            policies_xml=policy,
                        )
                        for name, policy in CAPTURE["policies"].items()
                    },
                ),
                "sim-parity-bearer": ApiConfig(
                    name="sim-parity-bearer",
                    path="sim-parity-bearer",
                    upstream_base_url=BACKEND,
                    subscription_key_bearer="enabled",
                    operations={"echo": OperationConfig(name="echo", method="POST", url_template="/echo")},
                ),
            },
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(backend))
        # The caller's address was nine characters long, which X-Forwarded-For counts.
        self.client = TestClient(
            create_app(config=config, http_client=http), base_url="https://apim-example.azure-api.net"
        )
        self.client._transport.client = ("192.0.2.4", 50000)  # type: ignore[attr-defined]
        for name in ("accept", "accept-encoding", "connection", "user-agent"):
            self.client.headers.pop(name, None)

    def call(self, operation: str, tail: str = "size", *, method: str = "POST", **kwargs) -> httpx.Response:
        return self.client.request(method, f"/sim-parity/{operation}/{tail}", **kwargs)


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.policy_flow.asyncio.sleep", _no_sleep)
    built = _Gateway()
    with built.client:
        yield built


def _steady(body: str) -> str:
    return re.sub(r'"activityId": "[^"]*"', '"activityId": "<activity-id>"', body)


def _last_error(body: str) -> dict:
    return json.loads(body)


# --- llm-token-limit ---------------------------------------------------------


# Microsoft documents remaining-quota-tokens-header-name and -variable-name; this service saved both
# but never set either, and neither does the simulator. Every header is compared.
_NOT_COMPARED: set[str] = set()


def _without_wait(body: str) -> str:
    """The message with every number in the wait removed, so only its wording is compared."""
    head, _, wait = body.partition("Try again in ")
    return head + re.sub(r"\d+", "N", wait)


@pytest.mark.contract("POLICY-LLM-TOKEN-LIMIT")
@pytest.mark.parametrize("key", dict.fromkeys(row["key"] for row in CAPTURE["tokens"]))
def test_a_token_limit_answers_as_a_live_apim_did(gateway: _Gateway, key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.policy_llm._estimate_llm_tokens_from_text", lambda text: TOKENS.get(text.strip(), 0))
    now = [0.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for row in (row for row in CAPTURE["tokens"] if row["key"] == key):
        now[0] = parsedate_to_datetime(row["date"]).timestamp()
        prompt = LONG_PROMPT if row["long_prompt"] else PROMPT
        body = {"messages": [{"role": "user", "content": prompt}], **({"stream": True} if row["stream"] else {})}
        headers = {"X-K": key, **({"X-Dump": "1"} if row["dump"] else {})}
        got = gateway.call(row["operation"], "chat/completions", params=row["query"], json=body, headers=headers)

        assert got.status_code == row["status"], (row["case"], got.text)
        for name, value in row["headers"].items():
            if name in {"retry-after", "x-retry"}:
                # The recorded Date is when the answer was sent, a moment after the wait was worked out.
                assert abs(int(got.headers[name]) - int(value)) <= 2, row["case"]
            elif name not in _NOT_COMPARED:
                assert got.headers[name] == value, (row["case"], name)
        for name in ("x-rem", "x-used", "retry-after", "x-retry"):
            assert (name in got.headers) == (name in row["headers"]), (row["case"], name)
        if row["dump"]:
            assert _last_error(got.text) == _last_error(row["body"])
        elif row["body"]:
            assert _without_wait(got.text) == _without_wait(row["body"])


# --- quota-by-key ------------------------------------------------------------


@pytest.mark.parametrize("row", CAPTURE["quota_windows"], ids=lambda row: row["operation"])
def test_a_quota_period_ends_when_a_live_apims_did(
    gateway: _Gateway, row: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 11, 18, 0, 46, tzinfo=UTC).timestamp()
    if row["period_end"]:
        now = datetime.fromisoformat(row["period_end"]).timestamp() - row["retry_after"]
    monkeypatch.setattr(time, "time", lambda: now)

    assert gateway.call(row["operation"], headers={"X-K": "k"}).status_code == 200
    got = gateway.call(row["operation"], headers={"X-K": "k"})

    assert got.status_code == row["second_call"]
    if row["second_call"] == 403:
        assert got.text == row["body"]
        assert got.headers.get("retry-after") == (str(row["retry_after"]) if row["retry_after"] else None)


def _spend(gateway: _Gateway, row: dict, key: str, size: int) -> httpx.Response:
    """The call whose size the recording varied, with `size` bytes in the part it varied."""
    sizes = {"reply": row.get("reply", 0), "body": row.get("body", 0), "header": 0, "reply-header": None}
    sizes[row["varies"]] = size
    headers = {"X-K": key, **row.get("headers", {})}
    if sizes["header"]:
        headers["X-Big"] = "h" * sizes["header"]
    tail = f"size?n={sizes['reply']}" + row.get("query", "")
    if sizes["reply-header"] is not None:
        tail += f"&h={sizes['reply-header']:05d}"
    method = row.get("method", "POST")
    content = b"b" * sizes["body"] if method == "POST" else None
    return gateway.call(row["operation"], tail, method=method, content=content, headers=headers)


@pytest.mark.parametrize("row", CAPTURE["bandwidth"], ids=lambda row: row["case"])
def test_a_bandwidth_quota_is_spent_at_the_byte_a_live_apim_spent_it(gateway: _Gateway, row: dict) -> None:
    for size, following in ((row["refused_from"] - 1, 200), (row["refused_from"], 403)):
        key = f"key{following:05d}"
        for _ in range(row.get("calls_before", 0)):
            _spend(gateway, {**row, "varies": "reply"}, key, 0)
        assert _spend(gateway, row, key, size).status_code == 200
        assert _spend(gateway, {**row, "varies": "reply"}, key, 0).status_code == following, size


@pytest.mark.parametrize("row", CAPTURE["bandwidth_repeated"], ids=lambda row: row["case"])
def test_what_a_bandwidth_quota_does_not_count(gateway: _Gateway, row: dict) -> None:
    headers = {"X-K": "repeated", **({"X-Big": "h" * row["header"]} if "header" in row else {})}
    tail = f"size?n={row.get('reply', 0)}"
    got = [gateway.call(row["operation"], tail, headers=headers) for _ in row["statuses"]]
    assert [response.status_code for response in got] == row["statuses"]
    if "refusal" in row:
        assert got[-1].json()["message"].startswith(row["refusal"])


# --- subscription key as a bearer value --------------------------------------


@pytest.mark.parametrize("row", CAPTURE["bearer"], ids=lambda row: row["case"])
def test_a_bearer_subscription_key_is_answered_as_a_live_apim_answered_it(gateway: _Gateway, row: dict) -> None:
    def real(value: str) -> str:
        for placeholder, secret in SECRETS.items():
            value = value.replace(placeholder, secret)
        return value

    sent = row.get("sent", {"Authorization": "Bearer <key>"})
    query = {"subscription-key": "wrong-key"} if row["case"] == "wrong-query-good-bearer" else {}
    got = gateway.client.post(
        "/sim-parity-bearer/echo", params=query, headers={name: real(value) for name, value in sent.items()}
    )
    assert got.status_code == row["status"]
    assert got.headers.get("www-authenticate") == row["challenge"]
    if row["status"] == 401:
        assert got.text == row["body"]
        return
    forwarded = json.loads(row["body"])["headers"]
    for name in ("authorization", "ocp-apim-subscription-key"):
        assert gateway.seen[-1].headers.get(name) == (real(forwarded[name]) if name in forwarded else None)


# --- value cache -------------------------------------------------------------


@pytest.mark.parametrize("row", CAPTURE["cache_steps"], ids=lambda row: row["steps"])
def test_a_request_sees_its_own_cache_writes_when_a_live_apim_did(gateway: _Gateway, row: dict) -> None:
    """Steps: L looks the key up, A and B store that value, R removes it, W waits for a callout."""
    assert gateway.call("s" + row["steps"], headers={"X-K": "k"}).text == row["lookups"][0]
    assert gateway.call("clook", headers={"X-K": "k"}).text == row["next_request"][0]


# --- retry around forward-request ----------------------------------------------


@pytest.mark.contract("POLICY-RETRY")
@pytest.mark.parametrize("row", CAPTURE["retry"], ids=lambda row: f"{row['operation']}{'-dump' if row['dump'] else ''}")
def test_retry_tries_a_failed_backend_connection_again_when_a_live_apim_did(gateway: _Gateway, row: dict) -> None:
    got = gateway.call(row["operation"], row["path"], headers={"X-Dump": "1"} if row["dump"] else {})
    assert got.status_code == row["status"]
    assert got.headers["x-n"] == str(row["attempts"])
    assert len(gateway.seen) == row["attempts"]
    if row["dump"]:
        assert _last_error(got.text) == _last_error(row["body"])
    elif row["body"]:
        assert _steady(got.text) == row["body"]


# --- json-to-xml -------------------------------------------------------------


@pytest.mark.contract("POLICY-XML-JSON")
@pytest.mark.parametrize("row", CAPTURE["json_to_xml"], ids=lambda row: row["operation"])
def test_json_to_xml_writes_what_a_live_apim_wrote(gateway: _Gateway, row: dict) -> None:
    got = gateway.call(row["operation"], content=row["sent"], headers={"Content-Type": "application/json"})
    assert got.status_code == row["status"]
    assert _steady(got.text).lstrip("﻿") == row["body"].lstrip("﻿")
