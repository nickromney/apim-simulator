from __future__ import annotations

import logging
import sys

import pytest

from app.telemetry import JsonLogFormatter, TextLogFormatter, _log_formatter


def _request_record(**fields) -> logging.LogRecord:
    return logging.makeLogRecord(
        {
            "msg": "request completed",
            "event.name": "http.request.completed",
            "http.request.method": "GET",
            "url.path": "/api/echo",
            "http.response.status_code": 200,
            "duration_ms": 14.2,
            **fields,
        }
    )


def test_a_request_is_one_line_and_a_refusal_says_why() -> None:
    line = TextLogFormatter().format(_request_record(**{"apim.result.reason": "upstream_response"}))
    assert line.split(" ", 1)[1] == "GET /api/echo 200 14ms"
    refused = _request_record(**{"http.response.status_code": 401, "apim.result.reason": "missing_subscription"})
    assert TextLogFormatter().format(refused).endswith("GET /api/echo 401 14ms  missing_subscription")


def test_a_path_cannot_forge_a_line_or_drive_the_terminal() -> None:
    line = TextLogFormatter().format(_request_record(**{"url.path": "/a\n\x1b[2Jb"}))
    assert "\n" not in line
    assert "\x1b" not in line


@pytest.mark.parametrize(
    ("setting", "terminal", "expected"),
    [
        ("", True, TextLogFormatter),
        ("", False, JsonLogFormatter),
        ("json", True, JsonLogFormatter),
        ("text", False, TextLogFormatter),
    ],
)
def test_a_terminal_gets_text_unless_told_otherwise(monkeypatch, setting, terminal, expected) -> None:
    monkeypatch.setenv("APIM_LOG_FORMAT", setting)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal, raising=False)
    assert type(_log_formatter("svc")) is expected
