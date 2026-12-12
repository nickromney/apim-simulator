"""The HTTP/1.1 protocol the simulator serves with: uvicorn's h11, keeping header spellings.

ASGI hands an app lower-cased header names. A live gateway showed the
caller's own spelling of a header it does not know in context.Request.Headers
(2026-12-11), so the names as sent are put in the scope as
`apim.raw_header_names`.
"""

from __future__ import annotations

from typing import Any

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

RAW_HEADER_NAMES = "apim.raw_header_names"


class SpellingH11Protocol(H11Protocol):
    """H11Protocol that records each request's header names as the caller wrote them."""

    def handle_events(self) -> None:
        conn = self.conn
        read_event = conn.next_event
        names: list[bytes] = []

        def next_event() -> Any:
            event = read_event()
            if isinstance(event, h11.Request):
                names[:] = [name for name, _value in event.headers.raw_items()]
            return event

        conn.next_event = next_event  # wraps the bound method for this call only
        try:
            super().handle_events()
        finally:
            del conn.next_event
        scope = getattr(self, "scope", None)
        if names and isinstance(scope, dict) and scope.get("headers") is self.headers:
            scope[RAW_HEADER_NAMES] = list(names)
