"""What a live APIM did over time on 2026-12-15: wait races, streaming, hang-ups, Expect and bodiless replies.

`fixtures/azure_timing_2026-12-15.json` was recorded by
`examples/apim-policies/capture_timing.py`. The same policies run here on a
real server, against `capture_backend.py`, the backend the recording used, so
that when each part of a reply arrives can be compared. Pauses between parts
are a tenth of the recorded ones.

Not replayed: the calls to the two HTTPS backends, because the simulator does
not call a backend over HTTP/2 (docs/CAPABILITY-MATRIX.md), and which of two
children finishing together was first, because a live gateway gave either.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

import pytest
import uvicorn

from app.config import GatewayConfig
from app.main import create_app
from app.management_service import placement_refusal
from app.policy import parse_policies_xml

ROOT = Path(__file__).parent
CAPTURE = json.loads((ROOT / "fixtures" / "azure_timing_2026-12-15.json").read_text())
RECORDED_BACKEND = "http://192.0.2.10:8080"
API_POLICY = (
    "<policies><inbound /><backend><forward-request /></backend><outbound /><on-error><set-body>"
    '@(new JObject(new JProperty("Source", context.LastError.Source), new JProperty("Reason", context.LastError.Reason), '
    'new JProperty("Message", context.LastError.Message), new JProperty("Section", context.LastError.Section), '
    'new JProperty("Status", context.Response.StatusCode)).ToString())'
    "</set-body></on-error></policies>"
)
# Replies a live gateway passed on part by part and the simulator reads first: it buffers for any
# outbound policy that may change or store the body, whether or not it runs.
BUFFERED_HERE = {"out_unread", "out_find", "out_store"}


def _calls(*groups: str) -> list[dict]:
    return [call for call in CAPTURE["calls"] if CAPTURE["operations"][call["operation"]]["group"] in groups]


def _once(calls: list[dict]) -> list[dict]:
    """One call per operation and request, where the recording repeated it."""
    return list({json.dumps([call["operation"], call["sent"]]): call for call in calls}.values())


def _ids(calls: list[dict]) -> list[str]:
    return [f"{call['operation']}{call['sent'].get('query', '')}" for call in calls]


class Reply(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes
    first_at: float  # when the first part of the body arrived
    last_at: float


class Lab:
    """The simulator and the recording's backend, each on a port of its own, in one event loop."""

    def __init__(self, backend: ModuleType) -> None:
        self.backend = backend
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)

    def __enter__(self) -> Lab:
        self._thread.start()
        assert self._ready.wait(20), "the simulator did not start"
        return self

    def __exit__(self, *_: object) -> None:
        self._server.should_exit = True
        self._thread.join(10)

    async def _serve(self) -> None:
        self.backend.RELEASE = asyncio.Event()
        async with await asyncio.start_server(self.backend.backend, "127.0.0.1", 0) as listening:
            address = f"http://127.0.0.1:{listening.sockets[0].getsockname()[1]}"
            app = create_app(config=self._config(address))
            self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
            serving = asyncio.create_task(self._server.serve())
            while not self._server.started:
                await asyncio.sleep(0.01)
            self.port = self._server.servers[0].sockets[0].getsockname()[1]
            self._ready.set()
            await serving

    def _config(self, address: str) -> GatewayConfig:
        operations = {
            name: {
                "name": name,
                "method": recorded["method"],
                "url_template": recorded["template"],
                "policies_xml": recorded["policy"].replace(RECORDED_BACKEND, address),
            }
            for name, recorded in CAPTURE["operations"].items()
            if "backend-id" not in recorded["policy"]
        }
        api = {
            "name": "sim-next",
            "path": "sim-next",
            "upstream_base_url": address,
            "subscription_required": False,
            "policies_xml": API_POLICY,
            "operations": operations,
        }
        return GatewayConfig.model_validate({"allow_anonymous": True, "apis": {"sim-next": api}})

    def send(self, call: dict) -> tuple[socket.socket, float]:
        sent = call["sent"]
        body = sent.get("body", "")
        headers = {"Host": "gateway.test", "Connection": "close", **sent.get("headers", {})}
        if body:
            headers["Content-Length"] = str(len(body))
        head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        path = call["path"].replace("gap=500", "gap=50").replace("d=5000", "d=50")
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        connection.sendall(f"{call['method']} {path} HTTP/1.1\r\n{head}\r\n{body}".encode())
        return connection, time.monotonic()

    def call(self, call: dict) -> Reply:
        connection, started = self.send(call)
        got, arrivals = b"", []
        with connection:
            while data := connection.recv(65536):
                got += data
                arrivals.append((time.monotonic() - started, len(got)))
        while got.startswith(b"HTTP/1.1 1"):
            skipped = got.index(b"\r\n\r\n") + 4
            got, arrivals = got[skipped:], [(at, size - skipped) for at, size in arrivals]
        top, _, rest = got.partition(b"\r\n\r\n")
        status, *lines = top.decode("latin1").split("\r\n")
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
        if "transfer-encoding" in headers:
            rest = b"".join(re.findall(rb"[0-9a-f]+\r\n(.*?)\r\n(?=[0-9a-f]+\r\n|$)", rest, re.S))
        first = next((at for at, size in arrivals if size > len(top) + 4), arrivals[-1][0])
        return Reply(int(status.split()[1]), headers, rest, first, arrivals[-1][0])

    def seen(self) -> list[dict]:
        seen = self.backend.LOG[:]
        self.backend.LOG.clear()
        return seen


@pytest.fixture(scope="module")
def lab() -> Iterator[Lab]:
    path = ROOT.parent / "examples" / "apim-policies" / "capture_backend.py"
    spec = importlib.util.spec_from_file_location("capture_backend", path)
    assert spec is not None and spec.loader is not None
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    with Lab(backend) as running:
        yield running


def _steady(body: str) -> Any:
    try:
        value = json.loads(body)
    except ValueError:
        return body
    return value.get("target", value) if isinstance(value, dict) else value


# --- wait ---------------------------------------------------------------------


@pytest.mark.parametrize("refused", CAPTURE["refused"], ids=[row["operation"] for row in CAPTURE["refused"]])
def test_for_is_case_sensitive_at_save(refused: dict) -> None:
    ours = placement_refusal(refused["policy"], "operation")
    if ours is None:
        with pytest.raises(Exception) as raised:  # noqa: PT011 - the message is compared below
            parse_policies_xml(refused["policy"])
        ours = raised.value.detail  # type: ignore[attr-defined]
    live = refused["refusal"]["details"][0]["message"]
    assert ours == re.sub(r" on line \d+, column \d+", "", live)


# A timeout of 1 s against a reply after 0.95 to 1.02 s went either way on the live gateway.
_CLEAR = [
    call for call in _once(_calls("wait")) if call["operation"] not in {f"near_{n}" for n in (950, 980, 1000, 1020)}
]


@pytest.mark.parametrize("call", _CLEAR, ids=_ids(_CLEAR))
def test_a_wait_is_decided_as_on_a_live_apim(lab: Lab, call: dict) -> None:
    got = lab.call(call)

    assert got.status == call["status"]
    assert _steady(got.body.decode()) == _steady(call["reply"])


def test_either_child_may_win_when_two_finish_together() -> None:
    """Nothing to hold the simulator to: the order in the policy did not decide it."""
    for operation in ("tie_ab", "tie_ba", "tie_ab_late"):
        assert {call["reply"].strip() for call in _calls("tie") if call["operation"] == operation} == {
            "a=200 b=-",
            "a=- b=200",
        }


_FORWARDS = _once(_calls("forward"))


@pytest.mark.parametrize("call", _FORWARDS, ids=_ids(_FORWARDS))
def test_a_forward_request_runs_beside_its_siblings(lab: Lab, call: dict) -> None:
    """With "any" the first to finish wins; when that is the send-request, the caller gets an empty 200."""
    lab.seen()
    got = lab.call(call)

    assert got.status == call["status"]
    assert got.headers["x-vars"] == dict(call["reply_headers"])["X-Vars"]
    assert _steady(got.body.decode()) == _steady(call["reply"])
    assert got.last_at < call["took"] + 0.3
    entries = lab.seen()
    answered = {entry["head"].split()[1] for entry in entries if "finished_at" in entry}
    assert answered == {entry["head"].split()[1] for entry in call["backend"] if "finished_at" in entry}


# --- a reply still arriving ---------------------------------------------------

_STREAMS = [call for call in _calls("stream", "outbound") if not call["operation"].startswith("drop")]


@pytest.mark.parametrize("call", _STREAMS, ids=_ids(_STREAMS))
def test_a_reply_is_passed_on_as_it_arrives(lab: Lab, call: dict) -> None:
    """`buffer-response` made no difference: only a policy that read the body held the reply back."""
    got = lab.call(call)
    live_took = call["reads"][-1][0] - call["reads"][0][0]
    streamed = got.last_at - got.first_at

    assert got.status == call["status"]
    expected = call["reply"]
    if expected.startswith("<"):
        assert len(got.body) == int(expected[1:].split()[0])
    else:
        assert _steady(got.body.decode()) == _steady(expected)
    if live_took > 1 and call["operation"] not in BUFFERED_HERE:
        assert streamed > live_took / 10 / 2
        live_headers = {name.lower() for name, _ in call["reply_headers"]}
        assert ("content-length" in got.headers) == ("content-length" in live_headers)
    else:
        assert streamed < 0.1


_DROPS = [call for call in _calls("outbound") if call["operation"].startswith("drop")]


@pytest.mark.parametrize("call", _DROPS, ids=_ids(_DROPS))
def test_a_backend_that_hangs_up_half_way_cuts_the_reply_short(lab: Lab, call: dict) -> None:
    got = lab.call(call)

    assert got.status == call["status"] == 200
    assert len(call["reply"]) == 300
    assert got.body[:300].decode()[:300].startswith(call["reply"][:200])
    assert len(got.body) < 600


@pytest.mark.parametrize("row", CAPTURE["hang_ups"][::4], ids=[row["operation"] for row in CAPTURE["hang_ups"][::4]])
def test_backend_calls_end_when_the_caller_hangs_up(lab: Lab, row: dict) -> None:
    """Each connection closed within 3 ms on the live gateway, for "any" and "all" and outside a wait."""
    assert max(row["closed_after_hang_up"]) < 0.01
    lab.seen()
    call = {"method": "GET", "path": f"/sim-next/{row['operation']}/echo?hold=1", "sent": {}}
    connection, _ = lab.send(call)
    expected = len(row["closed_after_hang_up"])
    _until(lambda: len(lab.backend.LOG) == expected)
    connection.close()
    hung_up_at = time.time()
    _until(lambda: all("closed_by_peer_at" in entry for entry in lab.backend.LOG))

    assert all(entry["closed_by_peer_at"] - hung_up_at < 0.5 for entry in lab.seen())


def _until(condition: Any) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        time.sleep(0.01)


# --- Expect, and replies without a body ---------------------------------------

_EXPECTS = _calls("continue")


@pytest.mark.parametrize("call", _EXPECTS, ids=[f"{i}-{name}" for i, name in enumerate(_ids(_EXPECTS))])
def test_the_gateway_answers_expect_itself(lab: Lab, call: dict) -> None:
    """The backend got no Expect and the body at once, so `continue-timeout` had nothing to time."""
    lab.seen()
    got = lab.call(call)
    (ours,), (live,) = lab.seen(), call["backend"]

    assert got.status == call["status"] == 200
    assert "expect:" not in live["head"].lower()
    assert "expect:" not in ours["head"].lower()
    assert ours["body"] == live["body"] == call["sent"]["body"]


_BODILESS = _calls("bodiless")


@pytest.mark.parametrize("call", _BODILESS, ids=_ids(_BODILESS))
def test_a_head_keeps_the_headers_a_bodiless_get_loses(lab: Lab, call: dict) -> None:
    got = lab.call(call)
    live = {name.lower(): value for name, value in call["reply_headers"]}

    assert got.status == call["status"]
    for name in ("content-type", "content-encoding"):
        assert got.headers.get(name) == live.get(name)
    if call["method"] == "HEAD":
        assert "content-length" not in live
        assert call["operation"].startswith("own") or "content-length" not in got.headers
