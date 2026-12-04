"""A streamed upstream response that is always closed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping

import httpx
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class UpstreamStreamingResponse(StreamingResponse):
    """Relay an open upstream body to the client, then close the upstream.

    A background task would close it only after the body was sent in full. A
    client that goes away mid-stream makes `send` fail, and the upstream
    connection would then stay open, so the close is in a `finally`.
    """

    def __init__(
        self,
        upstream: httpx.Response,
        *,
        status_code: int,
        media_type: str | None = None,
        headers: Mapping[str, str] | None = None,
        body: AsyncIterator[bytes] | None = None,
    ) -> None:
        content = upstream.aiter_bytes() if body is None else body
        super().__init__(content, status_code=status_code, media_type=media_type, headers=headers)
        self._upstream = upstream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream.aclose()
