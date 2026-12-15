"""A streamed upstream response that is always closed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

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


async def send_to_backend(
    client: httpx.AsyncClient, request: httpx.Request, *, streaming: bool, **options: Any
) -> httpx.Response:
    """Send a request; without `streaming`, read the whole reply, as sent, and release its connection.

    HTTPX's own buffering keeps only the decompressed body, and reading the raw
    one afterwards goes back to a closed connection, which never ends. Reading
    it here lets the caller retry a backend that fails mid-body.
    """
    upstream = await client.send(request, stream=True, **options)
    if streaming:
        return upstream
    try:
        body = b"".join([chunk async for chunk in raw_body_chunks(upstream)])
    finally:
        await upstream.aclose()
    upstream.stream = httpx.ByteStream(body)
    return upstream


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
