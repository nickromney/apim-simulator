"""Sample resources and a trickle of calls, for a console with something on every page.

``APIM_SAMPLE_DATA=true`` swaps the starter configuration for
``examples/sample-data/apim.json`` and keeps calling its APIs.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import cycle, islice
from pathlib import Path

logger = logging.getLogger(__name__)

STARTER = "basic.json"
SAMPLE = Path("sample-data") / "apim.json"

# Enough calls at the start to fill the charts, then one now and then. At this
# pace a day's calls overflow the 5,000 the gateway keeps, but a working day's do not.
FIRST_CALLS = 48
FIRST_INTERVAL_SECONDS = 0.25
INTERVAL_SECONDS = 10.0
READY_TIMEOUT_SECONDS = 60

_MOBILE = "mobile-app-sample-key"
_PARTNER = "partner-site-sample-key"


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    key: str | None = None
    body: dict[str, object] | None = None

    def headers(self) -> dict[str, str]:
        headers = {"User-Agent": "apim-sample-data"}
        if self.key is not None:
            headers["Ocp-Apim-Subscription-Key"] = self.key
        if self.body is not None:
            headers["Content-Type"] = "application/json"
        return headers


# Mostly successes, with each kind of failure once. The partner's plan allows
# 10 calls a minute, so the calls at the start also run into its limit.
CALLS = (
    Call("GET", "/pets/findByStatus?status=available", _MOBILE),
    Call("GET", "/pets/1", _MOBILE),
    Call("POST", "/orders/", _MOBILE, {"petId": 1, "quantity": 2}),
    Call("GET", "/pets/findByStatus?status=available", _PARTNER),
    Call("GET", "/orders/1001", _MOBILE),
    Call("GET", "/api/echo"),
    Call("GET", "/pets/2", _PARTNER),
    Call("GET", "/returns/7"),
    Call("GET", "/pets/99", _MOBILE),  # 404: no such pet
    Call("GET", "/orders/1002", _PARTNER),
    Call("POST", "/orders/", _MOBILE, {"petId": 1}),  # 400: no quantity
    Call("GET", "/pets/findByStatus?status=pending", _MOBILE),
    Call("GET", "/orders/stock/fail", _MOBILE),  # 503: always fails
    Call("GET", "/pets/3", _PARTNER),
    Call("GET", "/pets/1", "not-a-real-key"),  # 401: wrong key
    Call("GET", "/api/health"),
)

# One success and one failure to step through on the Request traces page.
TRACED = (CALLS[2], CALLS[10])


def enabled() -> bool:
    return os.getenv("APIM_SAMPLE_DATA", "").strip().lower() in {"1", "true", "yes", "on"}


def in_use() -> bool:
    """Whether the samples replace the starter configuration. A stack with its own configuration keeps it."""
    return enabled() and Path(os.getenv("APIM_CONFIG_SOURCE_PATH", "").strip()).name == STARTER


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        return response.read()


def send(base_url: str, call: Call) -> None:
    body = None if call.body is None else json.dumps(call.body).encode()
    try:
        _send(call.method, base_url + call.path, call.headers(), body)
    except OSError:
        pass  # A refusal is one of the samples, and the gateway may be stopping.


def send_traced(base_url: str) -> None:
    """Replay a few calls as the console's Test tab does, which traces them."""
    form = {"grant_type": "client_credentials", "client_id": "local-dev-client"}
    form["client_secret"] = "local-dev-client-secret"  # The local demo client, in the sample configuration.
    encoded = urllib.parse.urlencode(form).encode()
    content_type = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        issued = json.loads(_send("POST", f"{base_url}/apim/oauth2/v2.0/token", content_type, encoded))
        headers = {"Authorization": f"Bearer {issued['access_token']}", "Content-Type": "application/json"}
        for call in TRACED:
            replay = {"method": call.method, "path": call.path, "headers": call.headers()}
            replay["body_text"] = None if call.body is None else json.dumps(call.body)
            _send("POST", f"{base_url}/apim/management/replay", headers, json.dumps(replay).encode())
    except (OSError, ValueError, KeyError):
        logger.warning("The sample traces could not be made", exc_info=True)


def _wait_until_ready(base_url: str) -> bool:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            _send("GET", f"{base_url}/apim/startup", {})
        except OSError:
            time.sleep(0.5)
        else:
            return True
    return False


def _intervals() -> Iterator[float]:
    yield from (FIRST_INTERVAL_SECONDS for _ in range(FIRST_CALLS))
    while True:
        yield INTERVAL_SECONDS


def run(base_url: str, limit: int | None = None) -> None:
    if not _wait_until_ready(base_url):
        logger.warning("The gateway was not ready, so there is no sample traffic")
        return
    send_traced(base_url)
    for call, interval in islice(zip(cycle(CALLS), _intervals(), strict=False), limit):
        send(base_url, call)
        time.sleep(interval)


def start(port: int) -> None:
    threading.Thread(target=run, args=(f"http://127.0.0.1:{port}",), name="sample-data", daemon=True).start()
