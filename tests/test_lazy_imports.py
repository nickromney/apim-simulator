"""Libraries only an import path needs are not loaded when the gateway starts."""

from __future__ import annotations

import subprocess
import sys

import pytest

from app.openapi_import import _load_api_document


def test_yaml_is_not_imported_when_the_gateway_starts() -> None:
    code = "import sys, app.main; print('yaml' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip().splitlines()[-1] == "False"


def test_a_yaml_document_is_still_read() -> None:
    assert _load_api_document("openapi: 3.0.3\ninfo:\n  title: T\n") == {"openapi": "3.0.3", "info": {"title": "T"}}


def test_a_json_document_does_not_need_yaml() -> None:
    assert _load_api_document('{"openapi": "3.0.3"}') == {"openapi": "3.0.3"}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("a: [unclosed", "API import document is not valid JSON or YAML"),
        ("- just\n- a list\n", "API import document must be an object"),
    ],
)
def test_a_bad_document_is_refused_as_before(raw: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _load_api_document(raw)
