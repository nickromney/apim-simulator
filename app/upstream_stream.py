"""A streamed upstream response that is always closed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping

import httpx
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


def raw_body_chunks(upstream: httpx.Response) -> AsyncIterator[bytes]:
    """The backend body as sent, still compressed if it was.

    A response built from bytes (a test transport) counts as already
    streamed, but its stream can still be read again.
    """
    stream = upstream.stream
    if upstream.is_stream_consumed and isinstance(stream, httpx.AsyncByteStream):
        return stream.__aiter__()
    return upstream.aiter_raw()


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
        # A live gateway relayed a compressed backend body as it came (2026-12-11).
        content = raw_body_chunks(upstream) if body is None else body
        super().__init__(content, status_code=status_code, media_type=media_type, headers=headers)
        self._upstream = upstream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream.aclose()
