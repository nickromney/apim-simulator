"""A 204 or 304 to a HEAD keeps its entity headers, as a live gateway did (2026-12-15); to a GET it loses them.

The calls are replayed in test_live_apim_timing.py; this pins the rule where the reply is built.
"""

import pytest

from app.request_pipeline import _response_with_headers

_HEADERS = {"content-type": "application/json", "content-encoding": "gzip", "x-a": "1 "}


def _reply(status_code: int, *, head_reply: bool) -> dict[str, str]:
    response = _response_with_headers(
        content=b"", status_code=status_code, headers=dict(_HEADERS), media_type=None, head_reply=head_reply
    )
    return {name.decode(): value.decode() for name, value in response.raw_headers}


@pytest.mark.parametrize("status_code", [204, 304])
def test_a_head_keeps_content_type_and_content_encoding(status_code: int) -> None:
    kept = {"content-type": "application/json", "content-encoding": "gzip", "x-a": "1"}
    assert _reply(status_code, head_reply=True) == kept


@pytest.mark.parametrize("status_code", [204, 304])
def test_any_other_method_loses_them(status_code: int) -> None:
    assert _reply(status_code, head_reply=False) == {"x-a": "1"}
