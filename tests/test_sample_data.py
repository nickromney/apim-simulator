from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app import run_server, sample_data
from app.config import GatewayConfig, load_config
from app.config_references import missing_references
from app.main import create_app

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
BASIC = EXAMPLES / "basic.json"
SAMPLE = EXAMPLES / sample_data.SAMPLE


def _config(monkeypatch: pytest.MonkeyPatch) -> GatewayConfig:
    monkeypatch.setenv("APIM_CONFIG_PATH", str(SAMPLE))
    return load_config()


def _backend(request: httpx.Request) -> httpx.Response:
    """What examples/mock-backend answers."""
    path = request.url.path
    if path.count("/api") != 1:
        return httpx.Response(418)
    if path.endswith("/fail"):
        return httpx.Response(503)
    if path.startswith("/api/v3/pet/"):
        known = path.rsplit("/", 1)[-1] in {"findByStatus", "1", "2", "3"}
        return httpx.Response(200 if known else 404, json={})
    if path.startswith(("/api/orders/", "/api/returns/", "/api/echo", "/api/health")):
        return httpx.Response(200, json={"ok": True})
    return httpx.Response(418)


def _contains(whole: object, part: object) -> bool:
    if isinstance(part, dict) and isinstance(whole, dict):
        return all(key in whole and _contains(whole[key], value) for key, value in part.items())
    if isinstance(part, list) and isinstance(whole, list):
        return all(item in whole for item in part)
    return whole == part


def test_the_samples_keep_everything_in_the_starter_configuration() -> None:
    assert _contains(json.loads(SAMPLE.read_text()), json.loads(BASIC.read_text()))


def test_every_console_page_has_something_to_show(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(monkeypatch)

    assert missing_references(cfg) == []
    pages = (
        "workspaces apis products subscriptions named-values backends policy-fragments tags schemas users groups"
    ).split()
    with TestClient(create_app(config=cfg)) as client:
        for page in pages:
            listed = client.get(f"/apim/management/{page}", headers=OPERATOR)
            assert listed.status_code == 200, page
            assert listed.json(), page


def test_the_sample_calls_reach_each_kind_of_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(_backend))
    with TestClient(create_app(config=_config(monkeypatch), http_client=http)) as client:
        statuses = [
            client.request(call.method, call.path, headers=call.headers(), json=call.body).status_code
            for call in sample_data.CALLS
        ]
        assert statuses == [200, 200, 200, 200, 200, 200, 200, 200, 404, 200, 400, 200, 503, 200, 401, 200]

        rows = client.get("/apim/management/monitoring/gateway-logs?timespan=60", headers=OPERATOR).json()["items"]
        assert {row["UserId"] for row in rows} == {None, "ada", "sam"}

        limited = [
            client.request(call.method, call.path, headers=call.headers()).status_code
            for call in sample_data.CALLS * 2
            if call.key == "partner-site-sample-key"
        ]
        assert 429 in limited


@pytest.mark.parametrize(
    ("switch", "source", "used"),
    [
        ("true", "basic.json", True),
        ("false", "basic.json", False),
        (None, "basic.json", False),
        ("true", "own.json", False),
    ],
)
def test_the_switch_swaps_only_the_starter_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str | None, source: str, used: bool
) -> None:
    (tmp_path / source).write_text('{"schema_version": 1}')
    sample = tmp_path / sample_data.SAMPLE
    sample.parent.mkdir()
    sample.write_text('{"trace_enabled": true}')
    target = tmp_path / "runtime.json"
    monkeypatch.setenv("APIM_CONFIG_SOURCE_PATH", str(tmp_path / source))
    monkeypatch.setenv("APIM_CONFIG_PATH", str(target))
    monkeypatch.delenv("APIM_SAMPLE_DATA", raising=False)
    if switch is not None:
        monkeypatch.setenv("APIM_SAMPLE_DATA", switch)
    started: list[int] = []
    monkeypatch.setattr(sample_data, "start", started.append)
    monkeypatch.setattr(run_server.uvicorn, "run", lambda *args, **kwargs: None)

    run_server.main()

    assert json.loads(target.read_text()) == ({"trace_enabled": True} if used else {"schema_version": 1})
    assert bool(started) is used


def test_traffic_starts_with_a_burst_and_carries_on_when_calls_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    pauses: list[float] = []

    def refuse(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> bytes:
        if not url.endswith("/apim/startup"):
            sent.append(url)
            raise ConnectionError
        return b""

    monkeypatch.setattr(sample_data, "_send", refuse)
    monkeypatch.setattr(sample_data.time, "sleep", pauses.append)

    sample_data.run("http://gateway.test", limit=sample_data.FIRST_CALLS + 2)

    assert len(sent) == 1 + sample_data.FIRST_CALLS + 2
    assert pauses == [sample_data.FIRST_INTERVAL_SECONDS] * sample_data.FIRST_CALLS + [10.0] * 2
