"""The backend a live capture needs, and the way in to a gateway with a private address.

Runs inside the gateway's network, from the standard library only:

    18090          the backend, plain HTTP/1.1, for the gateway to call
    18091 (local)  control: GET /log returns and clears what was seen, /release ends every hold
    18092 (local)  a TCP relay to APIM_ADDRESS:443

Each connection carries one request and is logged with the time of everything
that happened on it. The request's query picks the reply:

    d=<ms>  wait before replying       hold=1  wait for /release (60 s at most)
    st=<status line>                   rh=<Name: value>, repeatable
    b64=<body> ct=<type> noct=1        n=<bytes> of "x" on a path ending /size
    parts= size= gap=<ms> cl=1         a reply sent in parts, chunked unless cl=1
    drop=<n>                           hang up after part n
    c100=<ms>  send 100 Continue after this long; without it, never
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import time
from urllib.parse import parse_qsl, urlsplit

LOG: list[dict] = []
RELEASE = asyncio.Event()


async def _body(reader: asyncio.StreamReader, headers: dict[str, str], entry: dict) -> None:
    got = b""
    if "chunked" in headers.get("transfer-encoding", "").lower():
        while size := int((await reader.readline()).split(b";")[0].strip() or b"0", 16):
            got += (await reader.readexactly(size + 2))[:-2]
            entry["body_at"].append([time.time(), size])
        await reader.readline()
    else:
        left = int(headers.get("content-length", "0") or 0)
        while left and (part := await reader.read(left)):
            got += part
            left -= len(part)
            entry["body_at"].append([time.time(), len(part)])
    entry["body"] = got.decode("latin1")


async def _reply(writer: asyncio.StreamWriter, method: str, target: str, query: dict[str, str], entry: dict) -> None:
    body, kind = _reply_body(method, target, query, entry)
    status = query.get("st") or query.get("status") or "200 OK"
    lines = [f"HTTP/1.1 {status}"] + ([] if query.get("noct") else [f"Content-Type: {kind}"])
    lines += [value for key, value in parse_qsl(urlsplit(target).query) if key == "rh"]
    parts = int(query.get("parts", 0))
    empty = method == "HEAD" or status.split()[0] in ("204", "304")
    if parts:
        size = int(query.get("size", 4096))
        lines.append(f"Content-Length: {parts * size}" if query.get("cl") else "Transfer-Encoding: chunked")
    elif not empty:
        lines.append(f"Content-Length: {len(body)}")
    writer.write(("\r\n".join([*lines, "Connection: close"]) + "\r\n\r\n").encode("latin1"))
    entry["replied_at"] = time.time()
    if not parts:
        writer.write(b"" if empty else body)
        await writer.drain()
        return
    await _stream_parts(writer, query, entry, parts, size)


def _reply_body(method: str, target: str, query: dict[str, str], entry: dict) -> tuple[bytes, str]:
    """The reply body and its content type: the b64 payload, an n-byte filler, or an echo of the request."""
    if "b64" in query:
        return base64.urlsafe_b64decode(query["b64"] + "=" * (-len(query["b64"]) % 4)), query.get("ct", "text/plain")
    if urlsplit(target).path.endswith("/size"):
        return b"x" * int(query.get("n", 0)), query.get("ct", "text/plain")
    head = entry["head"].split("\r\n")[1:]
    pairs = (line.partition(":") for line in head if line)
    seen = {name.lower(): value.strip() for name, _, value in pairs}
    body = json.dumps({"method": method, "target": target, "headers": seen, "body": entry["body"]}).encode()
    return body, query.get("ct", "application/json")


async def _stream_parts(
    writer: asyncio.StreamWriter, query: dict[str, str], entry: dict, parts: int, size: int
) -> None:
    entry["sent_at"] = []
    for index in range(parts):
        data = bytes([97 + index % 26]) * (size - 2) + b"\n\n"
        writer.write(data if query.get("cl") else b"%x\r\n%s\r\n" % (size, data))
        await writer.drain()
        entry["sent_at"].append(time.time())
        if index + 1 == int(query.get("drop", 0)):
            return
        await asyncio.sleep(int(query.get("gap", 500)) / 1000)
    writer.write(b"" if query.get("cl") else b"0\r\n\r\n")
    await writer.drain()


async def _wait(query: dict[str, str]) -> None:
    if query.get("hold"):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(RELEASE.wait(), 60)
    await asyncio.sleep(int(query.get("d", 0)) / 1000)


async def _cancel_all(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def backend(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    entry: dict = {"opened": time.time(), "head": "", "body": "", "body_at": []}
    tasks: list[asyncio.Task] = []
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin1")
        entry["head"], entry["head_at"] = head, time.time()
        LOG.append(entry)
        method, target, _ = head.split("\r\n")[0].split(" ")
        headers = {n.strip().lower(): v.strip() for n, _, v in (x.partition(":") for x in head.split("\r\n")[1:] if x)}
        query = dict(parse_qsl(urlsplit(target).query))

        async def informational() -> None:
            await asyncio.sleep(int(query["c100"]) / 1000)
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            entry["continued_at"] = time.time()

        async def receive() -> None:
            await _body(reader, headers, entry)
            if await reader.read(1) == b"":
                entry.setdefault("closed_by_peer_at", time.time())
                raise ConnectionResetError("closed by the gateway")

        if "c100" in query:
            tasks.append(asyncio.create_task(informational()))
        receiving = asyncio.create_task(receive())
        waiting = asyncio.create_task(_wait(query))
        tasks += [receiving, waiting]
        await asyncio.wait({receiving, waiting}, return_when=asyncio.FIRST_COMPLETED)
        if receiving.done():
            await receiving
        replying = asyncio.create_task(_reply(writer, method, target, query, entry))
        tasks.append(replying)
        await replying
        entry["finished_at"] = time.time()
    except (OSError, asyncio.IncompleteReadError) as error:
        entry["ended"] = type(error).__name__
    finally:
        await _cancel_all(tasks)
        writer.close()


async def control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    line = (await reader.readuntil(b"\r\n\r\n")).split(b" ")[1]
    reply: object = {"now": time.time()}
    if line == b"/log":
        reply = {"now": time.time(), "log": LOG[:]}
        LOG.clear()
    elif line == b"/release":
        RELEASE.set()
        await asyncio.sleep(0.2)
        RELEASE.clear()
    body = json.dumps(reply).encode()
    writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
    await writer.drain()
    writer.close()


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    onward, out = await asyncio.open_connection(os.environ["APIM_ADDRESS"], 443)

    async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                target.write(data)
                await target.drain()
        # Either side closing ends both, so a caller that goes away goes away for the gateway too.
        target.close()

    await asyncio.gather(pump(reader, out), pump(onward, writer))


async def main() -> None:
    servers = [
        await asyncio.start_server(backend, "0.0.0.0", 18090),
        await asyncio.start_server(control, "127.0.0.1", 18091),
        await asyncio.start_server(relay, "127.0.0.1", 18092),
    ]
    print("ready", flush=True)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
