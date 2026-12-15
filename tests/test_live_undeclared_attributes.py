"""How a live APIM refuses a policy with an attribute it does not declare.

Recorded on 2026-12-15 in `azure_undeclared_attributes_2026-12-15.json`. Azure names the policy even
when the attribute is on a child element, picks the first one, and says so before any missing attribute.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

from app.config import GatewayConfig
from app.control_plane import ControlPlaneConfig
from app.main import create_app

ADMIN = "/apim/management"
FIXTURE = Path(__file__).parent / "fixtures" / "azure_undeclared_attributes_2026-12-15.json"
ROWS = json.loads(FIXTURE.read_text())["refused"]
_POSITION = re.compile(r" on line \d+, column \d+")

# The simulator does not look for undeclared attributes on these yet.
UNCHECKED = {
    "cache-lookup-value",
    "choose",
    "cors",
    "mock-response",
    "redirect-content-urls",
    "return-response",
    "send-request",
    "set-backend-service",
    "set-body",
    "set-header",
    "set-query-parameter",
    "set-status",
    "set-variable",
    "when",
}


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    config = GatewayConfig(allow_anonymous=True, control_plane=ControlPlaneConfig(enabled=True))
    with TestClient(create_app(config=config)) as running:
        running.headers.update(OPERATOR)
        api = {"name": "a", "path": "a", "upstream_base_url": "http://192.0.2.1"}
        assert running.put(f"{ADMIN}/apis/a", json=api).status_code == 200
        yield running


def _row(row: dict) -> object:
    unchecked = row["case"] in UNCHECKED
    marks = [pytest.mark.xfail(strict=True, reason="undeclared attributes are not checked here")] if unchecked else []
    return pytest.param(row, id=row["case"], marks=marks)


@pytest.mark.parametrize("row", [_row(row) for row in ROWS])
def test_an_undeclared_attribute_is_refused_in_azures_words(client: TestClient, row: dict) -> None:
    """The parser does not know the line and column, so only placement refusals carry them."""
    saved = client.put(f"{ADMIN}/policies/api/a", json={"xml": row["policy"]})

    assert saved.status_code == 400
    assert _POSITION.sub("", saved.json()["detail"]) == _POSITION.sub("", row["message"])
