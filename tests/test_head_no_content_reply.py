"""A backend's 204 to a HEAD keeps its Content-Type, as a live gateway did (2026-12-11); nothing else changed."""

import pytest

from app.request_pipeline import _response_with_headers

_HEADERS = {"content-type": "application/json", "content-encoding": "gzip", "x-a": "1"}


def _names(status_code: int, *, head_reply: bool) -> set[str]:
    response = _response_with_headers(
        content=b"", status_code=status_code, headers=dict(_HEADERS), media_type=None, head_reply=head_reply
    )
    return {name.decode() for name, _ in response.raw_headers}


def test_a_204_to_a_head_keeps_content_type_and_still_drops_content_encoding() -> None:
    assert _names(204, head_reply=True) == {"content-type", "x-a"}


@pytest.mark.parametrize(("status_code", "head_reply"), [(204, False), (304, False), (304, True)])
def test_other_empty_replies_still_drop_content_type(status_code: int, head_reply: bool) -> None:
    # A 304 to a HEAD was not recorded on a live gateway, so it keeps the rule recorded for other methods.
    assert _names(status_code, head_reply=head_reply) == {"x-a"}
