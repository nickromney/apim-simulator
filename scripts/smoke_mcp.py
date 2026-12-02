#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import os
import sys
import traceback
from pathlib import Path

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client
from tls_verify import resolve_tls_verify

DEFAULT_CA_CERT = Path(__file__).resolve().parent.parent / "examples" / "edge" / "certs" / "dev-root-ca.crt"
DEFAULT_ATTEMPTS = int(os.getenv("SMOKE_MCP_ATTEMPTS", "20"))
DEFAULT_DELAY_SECONDS = float(os.getenv("SMOKE_MCP_RETRY_DELAY_SECONDS", "1"))


def make_async_client(
    *,
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | float | None = None,
    verify: bool | str = True,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        verify=verify,
        trust_env=False,
    )


async def run(url: str, subscription_key: str, *, verify: bool | str = True) -> None:
    async with make_async_client(
        headers={"Ocp-Apim-Subscription-Key": subscription_key},
        timeout=httpx.Timeout(30.0, read=300.0),
        verify=verify,
    ) as client:
        async with streamable_http_client(
            url,
            http_client=client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                tools = await session.list_tools()
                names = [tool.name for tool in tools.tools]
                if "add_numbers" not in names:
                    raise RuntimeError(f"add_numbers tool missing from {names}")

                result = await session.call_tool("add_numbers", {"a": 2, "b": 3})
                text_values: list[str] = []
                for item in result.content:
                    text = getattr(item, "text", None)
                    if text is not None:
                        text_values.append(text)

                if not text_values or "5" not in " ".join(text_values):
                    raise RuntimeError(f"unexpected add_numbers result: {result}")

                print("MCP smoke passed")
                print(f"- server: {init.serverInfo.name}")
                print(f"- tools: {', '.join(names)}")
                print(f"- add_numbers: {' | '.join(text_values)}")


async def run_restricted(url: str, subscription_key: str, *, verify: bool | str = True) -> None:
    """A key for the mcp-math product sees and can call add_numbers only."""
    async with make_async_client(
        headers={"Ocp-Apim-Subscription-Key": subscription_key},
        timeout=httpx.Timeout(30.0, read=300.0),
        verify=verify,
    ) as client:
        async with streamable_http_client(
            url,
            http_client=client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                names = [tool.name for tool in (await session.list_tools()).tools]
                if names != ["add_numbers"]:
                    raise RuntimeError(f"restricted key should list only add_numbers, got {names}")

                allowed = await session.call_tool("add_numbers", {"a": 2, "b": 3})
                if allowed.isError:
                    raise RuntimeError(f"restricted key could not call add_numbers: {allowed}")

                try:
                    hidden = await session.call_tool("uppercase", {"text": "hidden"})
                except McpError as exc:
                    if exc.error.code != -32601:
                        raise RuntimeError(f"unexpected error for a hidden tool: {exc.error}") from exc
                    print(f"- restricted tools: {', '.join(names)}")
                    print(f"- restricted uppercase: {exc.error.code} {exc.error.message}")
                    return
                raise RuntimeError(f"restricted key called the hidden uppercase tool: {hidden}")


async def run_with_retry(
    url: str,
    subscription_key: str,
    *,
    verify: bool | str = True,
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
) -> None:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await run(url=url, subscription_key=subscription_key, verify=verify)
            return
        except Exception as exc:
            last_error = exc
            if attempt == attempts:
                raise
            await asyncio.sleep(delay_seconds)

    if last_error is not None:
        raise last_error


def main() -> int:
    url = os.getenv("SMOKE_MCP_URL", "http://localhost:8000/mcp")
    subscription_key = os.getenv("SMOKE_MCP_SUBSCRIPTION_KEY", "mcp-demo-key")
    verify = resolve_tls_verify(
        default_ca=DEFAULT_CA_CERT if url.startswith("https://") else None,
        ca_env="SMOKE_MCP_CA_CERT",
        verify_env="SMOKE_MCP_VERIFY_TLS",
        insecure_env="SMOKE_MCP_INSECURE_SKIP_VERIFY",
    )
    restricted_key = os.getenv("SMOKE_MCP_RESTRICTED_SUBSCRIPTION_KEY", "mcp-math-demo-key")
    try:
        asyncio.run(run_with_retry(url=url, subscription_key=subscription_key, verify=verify))
        asyncio.run(run_restricted(url=url, subscription_key=restricted_key, verify=verify))
        return 0
    except Exception as exc:
        sys.stderr.write(f"MCP smoke failed: {exc}\n")
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
