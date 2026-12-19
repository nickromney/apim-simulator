"""build_outgoing_request builds most requests without httpx's client merge; it must give what the merge gave.

`_reference_build` is the function as it was: `client.build_request`, then
X-Forwarded-For, then the client defaults removed one name at a time. Seeded
random header maps, clients, URLs, methods and bodies go through both, and the
resulting requests are compared byte for byte, with the header encoding httpx
detected, or the exceptions compared when the reference raised.
"""

from __future__ import annotations

import random
from typing import Any

import httpx
import pytest

from app import policy_callouts
from app.egress_security import without_cookie_jar
from app.policy_callouts import _CLIENT_DEFAULT_HEADERS, build_outgoing_request
from app.policy_model import MultiValueMap

NAMES = [
    "Accept",
    "accept-encoding",
    "Connection",
    "User-Agent",
    "user-agent",
    "Content-Length",
    "X-Forwarded-For",
    "x-forwarded-for",
    "Host",
    "Content-Type",
    "Cookie",
    "X-Id",
    "x-id",
]
VALUES = ["a", "", "a, b", "10.0.0.1", "10.0.0.1, 127.0.0.1", "127.0.0.1", "café", "Łódź", "€", " pad "]
URLS = ["http://backend.test/path?q=1", "https://backend.test:8443/a%2Fb", "http://10.0.0.5/", "/relative/path"]


def _reference_build(client, method, url, *, headers, body, timeout, caller, params=None) -> httpx.Request:
    request = client.build_request(
        method,
        url,
        content=body,
        headers=httpx.Headers(
            [(key, value) for key, value in headers.as_header_pairs() if key.lower() != "content-length"],
            encoding="latin-1",
        ),
        params=params,
        timeout=timeout,
    )
    forwarded_for = request.headers.get("x-forwarded-for", "")
    if caller and forwarded_for.rpartition(",")[2].strip() != caller:
        request.headers["x-forwarded-for"] = f"{forwarded_for},{caller}" if forwarded_for else caller
    for name in _CLIENT_DEFAULT_HEADERS:
        if name not in headers:
            request.headers.pop(name, None)
    return request


def _clients() -> list[httpx.AsyncClient]:
    return [
        httpx.AsyncClient(),
        without_cookie_jar(httpx.AsyncClient()),
        httpx.AsyncClient(headers={"X-Client": "c", "User-Agent": "custom", "Accept": "text/plain"}),
        httpx.AsyncClient(headers=[(b"x-client", b"caf\xe9")]),
        httpx.AsyncClient(headers=[(b"User-Agent", b"caf\xc3\xa9")]),
        httpx.AsyncClient(base_url="http://base.test/prefix"),
        httpx.AsyncClient(params={"client": "1"}),
        httpx.AsyncClient(cookies={"session": "1"}),
        httpx.AsyncClient(headers={"X-Forwarded-For": "192.0.2.1"}),
    ]


def _outcome(build, client, case: dict[str, Any]) -> Any:
    try:
        request = build(client, case["method"], case["url"], **case["options"])
    except Exception as exc:  # noqa: BLE001 - the two paths must fail alike
        return ("raised", type(exc), str(exc))
    return (
        request.method,
        (request.url.scheme, request.url.raw_host, request.url.port, request.url.raw_path),
        str(request.url),
        request.headers.raw,
        request.headers._encoding,
        request.headers.multi_items(),
        request.extensions,
        request.content,
        type(request.stream),
    )


def _case(rng: random.Random) -> dict[str, Any]:
    headers = MultiValueMap()
    for _ in range(rng.randrange(7)):
        name = rng.choice(NAMES)
        headers.set_list(name, [rng.choice(VALUES) for _ in range(rng.randrange(3))])
    if rng.random() < 0.05:
        headers["é-name"] = "x"
    return {
        "method": rng.choice(["GET", "POST", "HEAD", "PUT", "PATCH", "DELETE", "get"]),
        "url": rng.choice(URLS),
        "options": {
            "headers": headers,
            "body": rng.choice([None, b"", b"body", b"x" * 100]),
            "timeout": rng.choice([httpx.Timeout(5.0), 2.5, httpx.Timeout(1.0, connect=0.5)]),
            "caller": rng.choice(["", "127.0.0.1", "10.0.0.1"]),
            "params": rng.choice([None, None, None, (("a", "1"),), ()]),
        },
    }


@pytest.mark.parametrize("seed", range(40))
def test_outgoing_request_matches_the_client_merge(seed: int, monkeypatch) -> None:
    direct = policy_callouts._request_without_client_merge
    taken = []

    def counting(*args, **kwargs):
        request = direct(*args, **kwargs)
        taken.append(request is not None)
        return request

    monkeypatch.setattr(policy_callouts, "_request_without_client_merge", counting)
    rng = random.Random(seed)
    clients = _clients()
    for _ in range(60):
        case = _case(rng)
        client = rng.choice(clients)
        expected = _outcome(_reference_build, client, case)
        assert _outcome(build_outgoing_request, client, case) == expected, case
    # Both paths are exercised by every seed.
    assert any(taken) and not all(taken)


def test_the_gateway_client_takes_the_direct_path(monkeypatch) -> None:
    client = without_cookie_jar(httpx.AsyncClient())

    def refuse(*args, **kwargs):
        raise AssertionError("build_request should not be called")

    monkeypatch.setattr(client, "build_request", refuse)
    headers = MultiValueMap({"X-Id": "1", "User-Agent": "caller"})
    request = build_outgoing_request(
        client, "POST", "http://backend.test/a", headers=headers, body=b"b", timeout=3.0, caller="127.0.0.1"
    )
    assert request.headers.raw == [
        (b"Host", b"backend.test"),
        (b"X-Id", b"1"),
        (b"User-Agent", b"caller"),
        (b"Content-Length", b"1"),
        (b"x-forwarded-for", b"127.0.0.1"),
    ]
