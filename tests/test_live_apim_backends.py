"""Backends, pools, circuit breakers, credentials and backend TLS, as a live APIM answered on 2026-12-11.

`fixtures/azure_backends_2026-12-11.json` holds each operation's policy, the
backends as simulator config, every call in the order it was made (with what
the backend received), and the backend saves Azure refused. The calls are
replayed through the simulator in that order, on the clock they were made, so
breaker and rotation state carries from one call to the next as it did live.
"""

from __future__ import annotations

import json
import re
import ssl
import time
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import ApiConfig, GatewayConfig, OperationConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

CAPTURE = json.loads((Path(__file__).parent / "fixtures" / "azure_backends_2026-12-11.json").read_text())
SKIP = {"date", "content-length", "connection", "transfer-encoding"}
# The self-signed listener the TLS rows called.
TLS_PORT = 8443

# Calls the simulator does not yet answer as live did, and why.
KNOWN = {
    "credq": "multi-value query credentials: the config holds one string per name",
    "bu4": "base-url with a query: live sent `/bu?x=1/bu4/echo?a=1`; the URL is built in forwarding code",
    "bu7": "live does not validate the certificate of a base-url backend; the simulator's client does",
    "tft": "name-only validation: Python's ssl cannot check a name with chain validation off",
    "ac1": "authentication-certificate needs certificates in the simulator config",
    "ac2": "authentication-certificate needs certificates in the simulator config",
    "bu8": "authentication-certificate needs certificates in the simulator config",
    "bu9": "authentication-certificate needs certificates in the simulator config",
}
# The LastError Message for a rejected certificate is set in app/policy_errors.py.
TLS_MESSAGE = ("ttt", "tdef", "tccon", "ttf")


def _certificate_rejected(request: httpx.Request) -> None:
    cause = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    raise httpx.ConnectError(str(cause), request=request) from cause


def _echo(request: httpx.Request) -> httpx.Response:
    """The recording's backend: fail as asked, else echo what arrived."""
    query = parse_qsl(request.url.query.decode(), keep_blank_values=True)
    values = dict(query)
    if request.url.port == 1:
        raise httpx.ConnectError("refused", request=request)
    if request.url.path.endswith("/drop"):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
    timeout = request.extensions.get("timeout", {}).get("read")
    if "delay" in values and timeout is not None and float(values["delay"]) > timeout:
        raise httpx.ReadTimeout("timed out", request=request)
    status = values.get("status", "200 OK")
    if request.url.path.endswith("/failstatus"):
        status = "503 Service Unavailable"
    extra = [(name, value.strip()) for key, item in query if key == "rh" for name, _, value in [item.partition(":")]]
    body = {
        "method": request.method,
        "target": request.url.raw_path.decode(),
        "headers": dict(request.headers),
        "body": request.content.decode("utf-8", "replace"),
    }
    code = int(status.split()[0])
    return httpx.Response(
        code,
        content=json.dumps(body).encode(),
        headers=[("content-type", "application/json"), *extra],
        extensions={"reason_phrase": status.partition(" ")[2].encode()},
    )


class _Replay:
    """The simulator with every captured operation and backend, and the requests that reached a backend."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

        def verifying(request: httpx.Request) -> httpx.Response:
            # The default client validates certificates, and the listener's is self-signed.
            if request.url.port == TLS_PORT:
                _certificate_rejected(request)
            return self._arrived(request)

        operations = {
            name: OperationConfig(
                name=name, method=item["method"], url_template=item["template"], policies_xml=item["policy"]
            )
            for name, item in CAPTURE["operations"].items()
        }
        path = CAPTURE["api"]["path"]
        config = GatewayConfig.model_validate(
            {
                "allow_anonymous": True,
                "backends": CAPTURE["backends"],
                "apis": {
                    path: ApiConfig(
                        name=path,
                        path=path,
                        upstream_base_url=CAPTURE["api"]["serviceUrl"],
                        subscription_required=False,
                        policies_xml=CAPTURE["api_policy"],
                        operations=operations,
                    ).model_dump()
                },
            }
        )
        app = create_app(config=config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(verifying)))
        self.client = TestClient(app, base_url="https://apim-example.azure-api.net", client=("192.0.2.10", 50000))
        for name in ("accept", "accept-encoding", "connection", "user-agent"):
            self.client.headers.pop(name, None)

    def _arrived(self, request: httpx.Request) -> httpx.Response:
        if request.url.port != 1:
            self.seen.append(request)
        return _echo(request)

    def _tls_transport(self, verify: ssl.SSLContext, **_: object) -> httpx.AsyncBaseTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            if verify.verify_mode != ssl.CERT_NONE or verify.check_hostname:
                _certificate_rejected(request)
            return self._arrived(request)

        return httpx.MockTransport(handle)


def _steady(text: str) -> str:
    return re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", text)


def _reply(text: str) -> object:
    """A backend echo is compared through the backend request; anything else as it is."""
    text = _steady(text)
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if isinstance(value, dict) and {"method", "target", "headers"} <= set(value):
        return "<echo>"
    return value if isinstance(value, dict) else text


def _head(head: str) -> tuple[str, list[list[str]]]:
    line, *headers = head.strip().split("\r\n")
    pairs = (header.partition(":") for header in headers)
    return line.rsplit(" ", 1)[0], sorted(
        [name.lower(), value.strip()] for name, _, value in pairs if name.lower() not in SKIP
    )


def _differences(row: dict, got: httpx.Response, seen: list[httpx.Request]) -> dict:
    found: dict = {}
    if row["status"] != got.status_code:
        found["status"] = (row["status"], got.status_code)
    live = sorted([k.lower(), _steady(v)] for k, v in row["reply_headers"] if k.lower() not in SKIP)
    sim = sorted([k.lower(), _steady(v)] for k, v in got.headers.multi_items() if k.lower() not in SKIP)
    if live != sim:
        found["reply headers"] = (live, sim)
    if _reply(row["reply"]) != _reply(got.content.decode("latin1")):
        found["reply"] = (row["reply"], got.text)
    sent = [
        (
            f"{request.method} {request.url.raw_path.decode()}",
            sorted([k.lower(), v] for k, v in request.headers.multi_items() if k.lower() not in SKIP),
        )
        for request in seen
    ]
    expected = [_head(item["head"]) for item in row["backend"]]
    if expected != sent:
        found["backend requests"] = (expected, sent)
    return found


async def _no_sleep(*_: object) -> None:
    return None


@pytest.fixture(scope="module")
def replayed() -> dict[int, dict]:
    """Every call, replayed in order: the differences per call index.

    The clock is the gateway's: about half a round trip before the caller heard
    back, and at most 15 ms before then. Retry-After is in whole seconds, so a
    call answered just after a second boundary needs it.
    """
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("app.policy_flow.asyncio.sleep", _no_sleep)
    replay = _Replay()
    results: dict[int, dict] = {}
    try:
        with replay.client:
            # A backend entity with validation off gets its own client: answer it without a network.
            replay.client.app.state.tls_client_pool.transport_factory = replay._tls_transport
            for index, row in enumerate(CAPTURE["calls"]):
                at = row["at"] + max(row["took"] - 0.015, row["took"] / 2)
                monkeypatch.setattr(time, "time", lambda at=at: at)
                replay.seen.clear()
                replay.client.cookies.clear()
                got = replay.client.request(
                    row["method"],
                    row["url"],
                    headers=[(k, v) for k, v in row["headers"]],
                    content=row["body"].encode("latin1") or None,
                )
                results[index] = _differences(row, got, list(replay.seen))
    finally:
        monkeypatch.undo()
    return results


def _call_params() -> list:
    params = []
    for index, row in enumerate(CAPTURE["calls"]):
        marks = []
        reason = KNOWN.get(row["operation"])
        if reason is None and row["operation"] in TLS_MESSAGE and "X-Dump" in dict(row["headers"]):
            reason = "LastError Message for a rejected certificate: needs a mapping in app/policy_errors.py"
        if reason is not None:
            marks.append(pytest.mark.xfail(strict=True, reason=reason))
        params.append(pytest.param(index, id=f"{index:03d}-{row['operation']}-{row['label']}", marks=marks))
    return params


@pytest.mark.parametrize("index", _call_params())
def test_each_call_is_answered_as_live(replayed: dict[int, dict], index: int) -> None:
    assert replayed[index] == {}


# --- what a few of those calls show, spelled out -------------------------------


def _calls(operation: str) -> list[dict]:
    return [row for row in CAPTURE["calls"] if row["operation"] == operation]


def _target(row: dict) -> str:
    return row["backend"][0]["head"].split(" ")[1] if row["backend"] else ""


def test_live_names_neither_the_pool_nor_the_member() -> None:
    for row in CAPTURE["calls"]:
        names = {name.lower() for name, _ in row["reply_headers"]}
        names |= {name.lower() for item in row["backend"] for name, _ in _head(item["head"])[1]}
        assert not names & {"x-apim-backend-id", "x-apim-backend-pool"}


def test_a_pool_rotates_strictly_by_weight() -> None:
    assert "".join(_target(row)[2] for row in _calls("pooleq")[:40]) == "12" * 20
    assert "".join(_target(row)[2] for row in _calls("poolw")) == "3331" * 10


def test_a_percentage_rule_has_no_minimum_sample() -> None:
    # 50%: the first failing call opens it; the next call is refused.
    first, following = _calls("cbp1")
    assert (first["status"], following["status"]) == (503, 503)
    assert not following["backend"]


def test_an_authorization_credential_replaces_the_callers() -> None:
    (row,) = [row for row in _calls("creda") if dict(row["headers"]).get("Authorization")]
    assert "Authorization: Bearer tok123" in row["backend"][0]["head"]


# --- saves Azure refused -------------------------------------------------------

ADMIN = "/apim/management"


def _body(payload: dict) -> dict:
    """An ARM backend payload in the management API's shape."""
    body: dict = {key: payload[key] for key in ("url", "type") if key in payload}
    if "circuitBreaker" in payload:
        body["circuit_breaker"] = payload["circuitBreaker"]
    if "pool" in payload:
        body["pool"] = [
            {"backend_id": item["id"].rsplit("/", 1)[-1], "priority": item["priority"], "weight": item["weight"]}
            for item in payload["pool"]["services"]
        ]
    return body


@pytest.fixture
def management() -> TestClient:
    config = GatewayConfig(
        allow_anonymous=True,
        control_plane=ControlPlaneConfig(enabled=True),
        backends={
            "sim-be-a1": {"url": "http://192.0.2.10:8080/a1"},
            "sim-be-pool-eq": {"type": "pool", "pool": [{"backend_id": "sim-be-a1"}]},
        },
    )
    with TestClient(create_app(config=config)) as running:
        running.headers.update(OPERATOR)
        yield running


@pytest.mark.parametrize("refused", CAPTURE["refused"], ids=[item["resource"] for item in CAPTURE["refused"]])
def test_a_save_azure_refused_is_refused_with_its_words(management: TestClient, refused: dict) -> None:
    response = management.put(f"{ADMIN}{refused['resource']}", json=_body(refused["payload"]))
    assert (response.status_code, response.json()["detail"]) == (400, refused["message"])


@pytest.mark.parametrize(
    "body",
    [
        {
            "url": "http://192.0.2.10:8080/x",
            "circuit_breaker": {"rules": [{"name": "r", "failureCondition": condition, "tripDuration": "PT1S"}]},
        }
        for condition in (
            {"percentage": 0, "interval": "PT1S", "statusCodeRanges": [{"min": 500, "max": 599}]},
            {"count": 1, "interval": "PT1M", "errorReasons": ["Bogus"]},
            {
                "count": 1,
                "interval": "PT1M",
                "errorReasons": ["BackendConnectionFailure"],
                "statusCodeRanges": [{"min": 500, "max": 599}],
            },
        )
    ]
    + [
        {"type": "Pool", "pool": [{"backend_id": "sim-be-a1", "weight": 0, "priority": 0}]},
        {"type": "Pool", "pool": [{"backend_id": "sim-be-a1"}, {"backend_id": "sim-be-a1"}]},
        {"url": "http://192.0.2.10:8080/slash/"},
    ],
)
def test_a_save_azure_accepted_is_accepted(management: TestClient, body: dict) -> None:
    response = management.put(f"{ADMIN}/backends/sim-be-ok", json=body)
    assert response.status_code == 200, response.text
