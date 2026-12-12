"""Rate limits, policy names in errors, and forwarding, as a live APIM answered on 2026-12-11.

`fixtures/azure_batch2_2026-12-11.json` holds, per area, the API and operation
policies and every call made: what the caller sent, what the caller got, and
what reached the backend. Each area is replayed in order through the simulator
with the mock backend below, which answers as the recorded backend did, and the
clock set to the moment each call was answered. Every call must match except
the ones listed in KNOWN, each with the reason it cannot or does not yet.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import copy
import gzip
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import GatewayConfig
from app.http_protocol import RAW_HEADER_NAMES
from app.main import create_app

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_batch2_2026-12-11.json").read_text())
WORDS = "one two three four five"
NOT_COMPARED = {"date", "content-length", "connection", "transfer-encoding"}
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# Calls whose replay still differs. Each entry is the reason it cannot or does not yet match, then
# exactly how it differs today: any other difference on the call, or a changed one, fails the test.
# A call that starts to match must be taken off this list. A GUID in a difference is shown as <id>.
KNOWN: dict[str, tuple[str, tuple[str, ...]]] = {
    "fwd: q / trailing ?": (
        "the ASGI scope cannot tell `/x?` from `/x`",
        (
            "backend request ('GET /q/echo?', [['host', '192.0.2.10:8080'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], '') != ('GET /q/echo', [['host', '192.0.2.10:8080'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], '')",
        ),
    ),
    "fwd: hc / hc Transfer-Encoding chunked in": (
        "the test client cannot send a chunked request",
        (
            "backend request ('POST /hc/echo', [['host', '192.0.2.10:8080'], ['x-ctx', 'Connection=1:close | Host=1:apim-example.azure-api.net | Transfer-Encoding=1:chunked | X-Mark=1:<mark>'], ['x-ctxip', '192.0.2.10 http://192.0.2.10:8080/hc/echo https://apim-example.azure-api.net/sim-fwd/hc/echo'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], 'abcde') != ('POST /hc/echo', [['host', '192.0.2.10:8080'], ['x-ctx', 'Connection=1:close | Host=1:apim-example.azure-api.net | Content-Length=1:5 | X-Mark=1:<mark>'], ['x-ctxip', '192.0.2.10 http://192.0.2.10:8080/hc/echo https://apim-example.azure-api.net/sim-fwd/hc/echo'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], 'abcde')",
        ),
    ),
    "fwd: hcg / hcg GET with Content-Length 0": (
        "the test client sends no Content-Length: 0 on a GET",
        (
            "backend request ('GET /hcg/echo', [['host', '192.0.2.10:8080'], ['x-ctx', 'Connection=1:close | Host=1:apim-example.azure-api.net | Content-Length=1:0 | X-Mark=1:<mark>'], ['x-ctxip', '192.0.2.10 http://192.0.2.10:8080/hcg/echo https://apim-example.azure-api.net/sim-fwd/hcg/echo'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], '') != ('GET /hcg/echo', [['host', '192.0.2.10:8080'], ['x-ctx', 'Connection=1:close | Host=1:apim-example.azure-api.net | X-Mark=1:<mark>'], ['x-ctxip', '192.0.2.10 http://192.0.2.10:8080/hcg/echo https://apim-example.azure-api.net/sim-fwd/hcg/echo'], ['x-forwarded-for', '192.0.2.10'], ['x-mark', '<mark>']], '')",
        ),
    ),
    "fwd: rr6 / rr6": (
        "recording artefact: the live send-request carried no X-Mark, so its backend request was not matched to the call",
        ("backend requests 0 != 1",),
    ),
    "fwd: o / size0 with ct": (
        "recording artefact: the live backend sent no Content-Type for an empty body",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: oh / HEAD op 204": (
        "a live gateway kept Content-Type on a 204 to HEAD; the simulator drops it on every 204",
        ("reply headers [['content-type', 'application/json']] != []",),
    ),
    "fwd: o / gzip body CE gzip, AE gzip": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-encoding', 'gzip'], ['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body no CE, AE gzip": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body CE gzip, AE gzip,deflate,br": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-encoding', 'gzip'], ['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body no CE, AE gzip,deflate,br": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body CE gzip, AE identity": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-encoding', 'gzip'], ['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body no CE, AE identity": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body CE gzip, no AE": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-encoding', 'gzip'], ['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body no CE, no AE": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body CE gzip, AE br": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-encoding', 'gzip'], ['content-type', 'text/plain']]",),
    ),
    "fwd: o / gzip body no CE, AE br": (
        "recording artefact: the live backend could not decode this b64 body and sent nothing",
        ("reply headers [] != [['content-type', 'text/plain']]",),
    ),
    "fwd: o / Content-Length lie": (
        "a backend Content-Length longer than its body cannot be sent through the test transport",
        (
            "status 500 != 200",
            'reply body \'{ "statusCode": 500, "message": "Internal server error", "activityId": "<id>" }\' != \'{"method": "GET", "target": "/o/echo?rh=Content-Length:%2010", "headers": {"host": "192.0.2.10:8080", "x-mark": "<mark>", "x-forwarded-for": "192.0.2.10"}, "body": ""}\'',
        ),
    ),
    "fwd: octx / octx multi": (
        "the mock backend's echo is a few bytes shorter than the live backend's, so Content-Length differs",
        (
            "reply headers [['x-seen', 'Content-Type=2:application/json~text/x-orig | X-D=2:one~two | Set-Cookie=2:a=1~b=2 | Server=1:nginx | X-New=1:old | Content-Length=1:287']] != [['x-seen', 'Content-Type=2:application/json~text/x-orig | X-D=2:one~two | Set-Cookie=2:a=1~b=2 | Server=1:nginx | X-New=1:old | Content-Length=1:283']]",
        ),
    ),
    "fwd: octx / octx none present": (
        "the mock backend's echo is a few bytes shorter than the live backend's, so Content-Length differs",
        (
            "reply headers [['x-seen', 'Content-Type=1:application/json | Content-Length=1:150']] != [['x-seen', 'Content-Type=1:application/json | Content-Length=1:146']]",
        ),
    ),
    "fwd: octxh / octxh HEAD": (
        "the mock backend sends no Content-Length on a HEAD reply",
        (
            "reply headers [['x-seen', 'Content-Type=1:application/json | Content-Length=1:152']] != [['x-seen', 'Content-Type=1:application/json']]",
        ),
    ),
    "fwd: o / RAW plain body CE gzip claimed, AE gzip": (
        "the test transport unpacks a body that claims gzip and fails before the gateway sees it",
        (
            "status 200 != 500",
            "reply headers [['content-encoding', 'gzip'], ['content-type', 'text/plain']] != [['content-type', 'application/json']]",
            'reply body \'xxxxxxxxxxxxxxxxxxxx\' != \'{ "statusCode": 500, "message": "Internal server error", "activityId": "<id>" }\'',
        ),
    ),
    "fwd: o / RAW TE chunked from backend (with CL)": (
        "the live call failed at the socket; the test transport cannot send that framing",
        (
            "status 0 != 200",
            "reply headers [] != [['content-type', 'application/json']]",
            'reply body \'\' != \'{"method": "GET", "target": "/o/echo?rh=Transfer-Encoding:%20chunked", "headers": {"host": "192.0.2.10:8080", "x-mark": "<mark>", "x-forwarded-for": "192.0.2.10"}, "body": ""}\'',
        ),
    ),
    "fwd: o / PATH unicode raw": (
        "the test client escapes a raw non-ASCII path; test_forwarding_fidelity.py sends one through ASGI and gets the live 400",
        (
            "status 400 != 200",
            "reply headers [] != [['content-type', 'application/json']]",
            'reply body \'\' != \'{"method": "GET", "target": "/o/echo/%C3%A9", "headers": {"host": "192.0.2.10:8080", "x-mark": "<mark>", "x-forwarded-for": "192.0.2.10"}, "body": ""}\'',
            "backend requests 0 != 1",
        ),
    ),
    "fwd: o / PATH unicode raw utf8 bytes": (
        "the test client escapes a raw non-ASCII path; test_forwarding_fidelity.py sends one through ASGI and gets the live 400",
        (
            "status 400 != 200",
            "reply headers [] != [['content-type', 'application/json']]",
            'reply body \'\' != \'{"method": "GET", "target": "/o/echo/%C3%83%A9?q=%C3%83%C2%A9", "headers": {"host": "192.0.2.10:8080", "x-mark": "<mark>", "x-forwarded-for": "192.0.2.10"}, "body": ""}\'',
            "backend requests 0 != 1",
        ),
    ),
}

# The header names of the call being replayed, as its request spelt them.
SENT_NAMES: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("sent_names", default=())


def _usage(query: dict[str, str]) -> dict[str, int]:
    prompt, completion = int(query.get("p", 10)), int(query.get("c", 5))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _completion(query: dict[str, str]) -> tuple[bytes, str]:
    base = {"id": "c", "object": "chat.completion.chunk", "model": "gpt-4o"}
    if not query.get("s"):
        reply: dict[str, Any] = {
            "id": "c",
            "object": "chat.completion",
            "model": "gpt-4o",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": WORDS}, "finish_reason": "stop"}],
        }
        if not query.get("nousage"):
            reply["usage"] = _usage(query)
        return json.dumps(reply).encode(), "application/json"
    events = [
        {**base, "choices": [{"index": 0, "delta": {"content": word + " "}, "finish_reason": None}]}
        for word in query.get("w", WORDS).split()
    ]
    events.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    if query.get("u"):
        events.append({**base, "choices": [], "usage": _usage(query)})
    stream = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    return stream + b"data: [DONE]\n\n", "text/event-stream"


def _body(request: httpx.Request, query: dict[str, str]) -> tuple[bytes, str]:
    path = request.url.path
    if path.endswith("/size"):
        return b"x" * int(query.get("n", 0)), "text/plain"
    if path.endswith("/chat/completions"):
        return _completion(query)
    if "b64" in query:
        raw = query["b64"] + "=" * (-len(query["b64"]) % 4)
        return base64.urlsafe_b64decode(raw), query.get("ct", "text/plain")
    if path.endswith("/counter"):
        return json.dumps({"served_at": time.time()}).encode(), "application/json"
    echo = {
        "method": request.method,
        "target": request.url.raw_path.decode(),
        "headers": dict(request.headers),
        "body": request.content.decode("utf-8", "replace"),
    }
    return json.dumps(echo).encode(), "application/json"


def _backend(request: httpx.Request) -> httpx.Response:
    """The recorded backend: the query picks the status, extra headers, delay and body."""
    query = dict(parse_qsl(request.url.query.decode()))
    if request.url.port == 1:
        raise httpx.ConnectError("refused", request=request)
    if request.url.path.endswith("/drop"):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
    read_timeout = request.extensions.get("timeout", {}).get("read")
    if "delay" in query and read_timeout is not None and float(query["delay"]) > read_timeout:
        raise httpx.ReadTimeout("timed out", request=request)
    status = "503 Service Unavailable" if request.url.path.endswith("/failstatus") else query.get("status", "200 OK")
    extra = [
        (name, value.strip())
        for key, raw in parse_qsl(request.url.query.decode(), keep_blank_values=True)
        if key == "rh"
        for name, _, value in [raw.partition(":")]
    ]
    if "h" in query:
        extra.append(("X-Pad", "h" * int(query["h"])))
    body, content_type = _body(request, query)
    code = int(status.split()[0])
    empty = code in (204, 304) or request.method == "HEAD"
    headers = ([] if query.get("noct") else [("Content-Type", content_type)]) + extra
    return httpx.Response(
        code,
        content=b"" if empty else body,
        headers=headers,
        extensions={"reason_phrase": status.partition(" ")[2].encode()},
    )


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    for key, value in extra.items():
        both = isinstance(value, dict) and isinstance(base.get(key), dict)
        base[key] = _merge(base[key], value) if both else value
    return base


def _operation(name: str, recorded: dict[str, Any]) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "name": name,
        "method": recorded["method"],
        "url_template": recorded["template"],
        "policies_xml": recorded["policy"],
    }
    responses = (recorded.get("properties") or {}).get("responses") or []
    if responses:
        operation["responses"] = [
            {
                "status_code": response["statusCode"],
                "representations": [
                    {
                        "content_type": representation["contentType"],
                        "examples": [
                            {"name": key, "value": example.get("value")}
                            for key, example in (representation.get("examples") or {}).items()
                        ],
                    }
                    for representation in response.get("representations", [])
                ],
            }
            for response in responses
        ]
    return operation


def _client(area: dict[str, Any], seen: list[httpx.Request]) -> TestClient:
    api = {
        "name": area["path"],
        "path": area["path"],
        "upstream_base_url": area["api"]["serviceUrl"],
        "subscription_required": area["api"]["subscriptionRequired"],
        "policies_xml": area["api_policy"],
        "operations": {name: _operation(name, recorded) for name, recorded in area["operations"].items()},
    }
    config = _merge({"allow_anonymous": True, "apis": {area["path"]: api}}, copy.deepcopy(area["config"]))

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _backend(request)

    app = create_app(
        config=GatewayConfig.model_validate(config),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(backend)),
    )

    async def spelling_server(scope: dict, receive: Any, send: Any) -> None:
        # The names as the call sent them, as app/http_protocol.py records them; the test
        # client lower-cases names before the app sees them.
        if scope["type"] == "http":
            scope[RAW_HEADER_NAMES] = [name.encode("latin-1") for name in SENT_NAMES.get()]
        await app(scope, receive, send)

    client = TestClient(
        spelling_server,
        base_url="https://apim-example.azure-api.net",
        client=("192.0.2.10", 50000),
        follow_redirects=False,
    )
    for name in ("accept", "accept-encoding", "connection", "user-agent"):
        client.headers.pop(name, None)
    return client


def _steady(text: str) -> str:
    return re.sub(r'"served_at": [\d.]+', '"served_at": 0', _ID.sub("<id>", text))


def _reply(text: str) -> Any:
    text = _steady(text)
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if isinstance(value, dict) and ({"method", "target", "headers"} <= set(value) or value == {"echo": True}):
        return "<echo: compared as the backend request>"
    return value


def _wire(head: str) -> tuple[str, list[list[str]]]:
    line, *lines = head.strip().split("\r\n")
    headers = (header.partition(":") for header in lines)
    return line.rsplit(" ", 1)[0], sorted(
        [name.lower(), value.strip()] for name, _, value in headers if name.lower() not in NOT_COMPARED
    )


def _unpacked(recorded: str, got: httpx.Response) -> str:
    """The recorded reply as the test client reads it: it unpacks what the gateway relayed packed."""
    if got.headers.get("content-encoding") != "gzip":
        return recorded
    try:
        return gzip.decompress(recorded.encode("latin1")).decode("latin1")
    except OSError:
        return recorded


def _differences(row: dict[str, Any], got: httpx.Response, seen: list[httpx.Request]) -> list[str]:
    found = []
    if row["status"] != got.status_code:
        found.append(f"status {row['status']} != {got.status_code}")
    live, sim = (
        sorted([name.lower(), _steady(value)] for name, value in pairs if name.lower() not in NOT_COMPARED)
        for pairs in (row["reply_headers"], got.headers.multi_items())
    )
    if live != sim:
        found.append(f"reply headers {[h for h in live if h not in sim]} != {[h for h in sim if h not in live]}")
    if _reply(_unpacked(row["reply"], got)) != _reply(got.content.decode("latin1")):
        found.append(f"reply body {row['reply'][:200]!r} != {got.content.decode('latin1')[:200]!r}")
    recorded = [(*_wire(request["head"]), request["body"]) for request in row["backend"]]
    sent = [
        (
            f"{request.method} {request.url.raw_path.decode()}",
            sorted([k.lower(), v] for k, v in request.headers.multi_items() if k.lower() not in NOT_COMPARED),
            request.content.decode("latin1"),
        )
        for request in seen
    ]
    if len(recorded) != len(sent):
        found.append(f"backend requests {len(recorded)} != {len(sent)}")
    for want, have in zip(recorded, sent, strict=False):
        if want != have:
            found.append(f"backend request {want!r} != {have!r}")
    return found


def _stable(found: list[str]) -> list[str]:
    """Differences with the GUIDs a gateway makes up for each reply (an activityId) set to <id>."""
    return [_ID.sub("<id>", text) for text in found]


def _replay(area: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Every call of an area in order; the differences of each call that does not match, by label."""
    seen: list[httpx.Request] = []
    now = [0.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    real_sleep = asyncio.sleep

    async def no_sleep(seconds: float, *args: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr("app.policy_flow.asyncio.sleep", no_sleep)
    differing: dict[str, list[str]] = {}
    with _client(area, seen) as client:
        for row in area["calls"]:
            # The moment the call was answered: a quota or a wait is worked out then.
            now[0] = row["at"] + row["took"]
            seen.clear()
            client.cookies.clear()
            SENT_NAMES.set(tuple(name for name, _value in row["headers"]))
            got = client.request(
                row["method"],
                row["url"],
                headers=list(row["headers"]),
                content=row["body"].encode("latin1") or None,
            )
            found = _differences(row, got, list(seen))
            if found:
                differing[f"{row['operation']} / {row['label']}"] = found
    return differing


@pytest.mark.parametrize("name", sorted(CAPTURE))
def test_each_call_answers_as_a_live_apim_did(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    differing = _replay(CAPTURE[name], monkeypatch)
    known = {label for label in KNOWN if label.startswith(f"{name}: ")}
    unexpected = {label: found for label, found in differing.items() if f"{name}: {label}" not in known}
    assert not unexpected, json.dumps(unexpected, indent=1)
    changed = {
        label: {"expected": list(KNOWN[f"{name}: {label}"][1]), "actual": _stable(found)}
        for label, found in differing.items()
        if _stable(found) != list(KNOWN[f"{name}: {label}"][1])
    }
    assert not changed, "a known call now differs in a different way:\n" + json.dumps(changed, indent=1)
    now_matching = sorted(label for label in known if label.removeprefix(f"{name}: ") not in differing)
    assert not now_matching, f"these now match; take them off KNOWN: {now_matching}"
