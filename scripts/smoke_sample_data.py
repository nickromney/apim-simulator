"""Happy-path smoke for the sample-data stack (APIM_SAMPLE_DATA=true make up).

The background sample traffic shares the partner key's 10-calls-a-minute plan,
so this script uses only the mobile app's key (the Unlimited product) and the
anonymous Returns API. It can run any number of times on one stack.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable

import httpx

GATEWAY_BASE_URL = os.getenv("SMOKE_SAMPLE_DATA_BASE_URL", "http://127.0.0.1:8000")
CLIENT_ID = os.getenv("SMOKE_SAMPLE_DATA_CLIENT_ID", "local-dev-client")
CLIENT_SECRET = os.getenv("SMOKE_SAMPLE_DATA_CLIENT_SECRET", "local-dev-client-secret")
SAMPLE_KEY = os.getenv("SMOKE_SAMPLE_DATA_KEY", "mobile-app-sample-key")
DEFAULT_ATTEMPTS = int(os.getenv("SMOKE_SAMPLE_DATA_ATTEMPTS", "30"))
DEFAULT_DELAY_SECONDS = float(os.getenv("SMOKE_SAMPLE_DATA_RETRY_DELAY_SECONDS", "1"))

MISSING_KEY_BODY = (
    '{ "statusCode": 401, "message": "Access denied due to missing subscription key. '
    'Make sure to include subscription key when making requests to an API." }'
)


def retry_call[T](
    operation: Callable[[], T],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception:  # noqa: BLE001
            if attempt == attempts:
                raise
            time.sleep(delay_seconds)
    raise RuntimeError("retry_call exhausted without executing operation")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def request(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    json: dict[str, object] | None = None,
) -> httpx.Response:
    with httpx.Client(timeout=10.0) as client:
        return client.request(method, f"{GATEWAY_BASE_URL}{path}", headers=headers, data=data, json=json)


def check_gateway_health() -> None:
    request("GET", "/apim/health").raise_for_status()


def management_token() -> str:
    response = request(
        "POST",
        "/apim/oauth2/v2.0/token",
        data={"grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
    )
    response.raise_for_status()
    return response.json()["access_token"]


def debug_token(token: str, api_id: str) -> str:
    response = request(
        "POST",
        "/apim/management/gateways/managed/listDebugCredentials",
        headers={"Authorization": f"Bearer {token}"},
        json={"apiId": api_id, "purposes": ["tracing"]},
    )
    response.raise_for_status()
    return response.json()["token"]


def main() -> int:
    retry_call(check_gateway_health)
    key = {"Ocp-Apim-Subscription-Key": SAMPLE_KEY}

    allowed = request("GET", "/pets/1", headers=key)
    require(
        allowed.status_code == 200,
        f"expected /pets/1 with the sample key to return 200, got {allowed.status_code}: {allowed.text}",
    )
    require(allowed.json().get("id") == 1, f"unexpected pet payload: {allowed.text}")

    refused = request("GET", "/pets/1")
    require(
        refused.status_code == 401,
        f"expected /pets/1 without a key to return 401, got {refused.status_code}: {refused.text}",
    )
    require(refused.text == MISSING_KEY_BODY, f"unexpected 401 body: {refused.text!r}")

    # The Returns API's outbound policy sets this header from the returns-window named value.
    returns = request("GET", "/returns/7")
    require(returns.status_code == 200, f"expected /returns/7 to return 200, got {returns.status_code}: {returns.text}")
    require(
        returns.headers.get("x-returns-window") == "30 days",
        f"expected x-returns-window=30 days, got {returns.headers.get('x-returns-window')!r}",
    )

    token = management_token()
    traced = request(
        "GET",
        "/pets/1",
        headers={**key, "Apim-Debug-Authorization": debug_token(token, "pets")},
    )
    require(
        traced.status_code == 200, f"expected the traced call to return 200, got {traced.status_code}: {traced.text}"
    )
    trace_id = traced.headers.get("apim-trace-id")
    require(bool(trace_id), "the traced call carried no Apim-Trace-Id header")
    trace_response = request("GET", f"/apim/trace/{trace_id}", headers={"Authorization": f"Bearer {token}"})
    require(trace_response.status_code == 200, f"expected the trace to be readable, got {trace_response.status_code}")
    trace = trace_response.json()
    backend = (trace.get("selected_backend") or {}).get("backend_id")
    require(backend == "pet-service", f"expected the trace to name backend pet-service, got {backend!r}")
    steps = [step.get("step") for step in trace.get("policy_steps", [])]
    require("set-header" in steps, f"expected a set-header step in the trace, got {steps}")

    print("sample-data smoke passed")
    print("- /pets/1 with the sample key: 200")
    print("- /pets/1 without a key: 401, gateway body")
    print("- /returns/7: 200 with x-returns-window: 30 days")
    print(f"- trace {trace_id}: backend {backend}, policy steps {steps}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
