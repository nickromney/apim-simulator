"""Measure the plain proxied request path with realistic request shapes.

Run with ``uv run --extra dev python scripts/benchmark_gateway_pipeline.py``.
It complements ``scripts/benchmark_gateway.py`` with request shapes the
benchmark's tiny POST does not exercise: a 16 KiB JSON body and 30 request
headers. ``--app-root`` loads the ``app`` package from another source tree (for
example a ``git archive`` of the preceding commit) so one invocation can
alternate frozen and candidate sources. ``--compare`` does that alternation in
subprocesses and prints medians.

The mock backend removes network latency; these numbers measure simulator CPU
work and are not Azure performance claims.
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import json
import logging
import math
import pstats
import statistics
import subprocess
import sys
import time
from pathlib import Path

SCENARIOS = ("passthrough", "body16k", "headers30", "query")


def _payload_16k() -> bytes:
    """A JSON document of about 16 KiB."""
    items = []
    body = b""
    while len(body) < 16 * 1024:
        index = len(items)
        items.append({"id": index, "name": f"item-{index}", "tags": ["alpha", "beta"], "price": index * 1.25})
        body = json.dumps({"items": items}).encode()
    return body


def _request_details(scenario: str) -> tuple[str, str, bytes, list[tuple[str, str]]]:
    headers = [("X-Client", "demo"), ("X-Region", "local"), ("X-Correlation-Id", "benchmark")]
    if scenario == "body16k":
        return "POST", "/api/orders", _payload_16k(), [*headers, ("Content-Type", "application/json")]
    if scenario == "headers30":
        extra = [(f"X-Custom-Header-{index:02d}", f"value-{index}-" + "v" * 20) for index in range(24)]
        extra += [
            ("Accept", "application/json"),
            ("Accept-Language", "en-GB,en;q=0.9"),
            ("User-Agent", "pipeline-benchmark/1.0"),
        ]
        return "GET", "/api/echo?page=2", b"", headers + extra
    if scenario == "query":
        return "GET", "/api/search?q=hello&page=2&size=50&sort=name&filter=a%20b", b"", headers
    return "POST", "/api/echo?page=2", b'{"message":"hello"}', headers


def _raw_scope(method: str, url: str, content: bytes, headers: list[tuple[str, str]]) -> dict:
    path, _, query = url.partition("?")
    raw_headers = [(b"host", b"gateway.test")]
    raw_headers += [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers]
    if content or method in {"POST", "PUT", "PATCH"}:
        raw_headers.append((b"content-length", str(len(content)).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
    }
    return scope


class _RawClient:
    """Calls the application over raw ASGI, so the measured time holds less client code than with HTTPX."""

    def __init__(self, application) -> None:
        self.application = application

    async def request(self, method: str, url: str, *, content: bytes, headers: list[tuple[str, str]]):
        scope = _raw_scope(method, url, content, headers)
        incoming = [{"type": "http.request", "body": content, "more_body": False}]
        done = asyncio.Event()
        status = 0
        body = bytearray()

        async def receive():
            if incoming:
                return incoming.pop()
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    done.set()

        await self.application(scope, receive, send)
        done.set()
        return _RawResponse(status, bytes(body))


class _RawResponse:
    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code, self.content = status_code, content

    def raise_for_status(self) -> None:
        assert self.status_code == 200, self.status_code


def _dump_profile(profile, path: Path | None) -> None:
    """Stop `profile` and write it to `path`; a run without --profile passes no profile."""
    if profile:
        profile.disable()
        profile.dump_stats(path)


async def _measure(scenario: str, requests: int, profile_path: Path | None, driver: str = "httpx") -> dict:
    import httpx

    import app as app_package
    from app.config import GatewayConfig, RouteConfig
    from app.main import create_app

    def backend_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=request.content, headers={"content-type": "application/json"})

    route = RouteConfig(name="bench", path_prefix="/api", upstream_base_url="http://backend.test")
    cfg = GatewayConfig(allow_anonymous=True, routes=[route])
    method, url, payload, headers = _request_details(scenario)
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend_handler)) as backend:
        application = create_app(config=cfg, http_client=backend)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://gateway.test"
            ) as httpx_client:
                client = _RawClient(application) if driver == "raw" else httpx_client
                for _ in range(50):
                    response = await client.request(method, url, content=payload, headers=headers)
                    response.raise_for_status()
                profile = cProfile.Profile() if profile_path else None
                if profile:
                    profile.enable()
                samples = []
                cpu_start = time.process_time()
                start = time.perf_counter()
                for _ in range(requests):
                    request_start = time.perf_counter()
                    response = await client.request(method, url, content=payload, headers=headers)
                    samples.append(time.perf_counter() - request_start)
                    assert response.status_code == 200 and response.content == payload
                elapsed = time.perf_counter() - start
                cpu_elapsed = time.process_time() - cpu_start
                _dump_profile(profile, profile_path)
    return {
        "scenario": scenario,
        "driver": driver,
        "app_file": app_package.__file__,
        "requests": requests,
        "requests_per_second": requests / elapsed,
        # CPU time is less disturbed than wall time when other processes share the machine.
        "requests_per_cpu_second": requests / cpu_elapsed,
        "p50_ms": sorted(samples)[len(samples) // 2] * 1000,
        "p95_ms": sorted(samples)[max(0, math.ceil(len(samples) * 0.95) - 1)] * 1000,
    }


def _run_one(args: argparse.Namespace) -> None:
    if args.app_root:
        root = str(Path(args.app_root).resolve())
        sys.path.insert(0, root)
        import app as app_package

        assert str(Path(app_package.__file__).resolve()).startswith(root), app_package.__file__
    logging.disable(logging.CRITICAL)
    result = asyncio.run(_measure(args.scenario, args.requests, args.profile, args.driver))
    print(json.dumps(result))


def _compare(args: argparse.Namespace) -> None:
    roots = {"frozen": args.compare, "candidate": None}
    results: dict[str, dict[str, list[float]]] = {}
    for scenario in args.scenarios:
        for _ in range(args.rounds):
            for label, root in roots.items():
                command = [sys.executable, __file__, "--scenario", scenario, "--requests", str(args.requests)]
                command += ["--driver", args.driver]
                if root:
                    command += ["--app-root", root]
                output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
                row = json.loads(output.strip().splitlines()[-1])
                results.setdefault(scenario, {}).setdefault(label, []).append(row[args.metric])
    for scenario, by_label in results.items():
        frozen = by_label["frozen"]
        candidate = by_label["candidate"]
        change = statistics.median(candidate) / statistics.median(frozen) - 1
        # Each round runs frozen then candidate back to back, so their ratio cancels slow load drift.
        paired = sorted(after / before - 1 for before, after in zip(frozen, candidate, strict=True))
        print(
            f"{scenario:12} {args.metric} frozen median {statistics.median(frozen):8.1f} "
            f"[{min(frozen):.0f}-{max(frozen):.0f}]  candidate {statistics.median(candidate):8.1f} "
            f"[{min(candidate):.0f}-{max(candidate):.0f}]  change {change:+.1%}  "
            f"paired median {statistics.median(paired):+.1%} [{paired[0]:+.1%} to {paired[-1]:+.1%}]"
        )


def _counts(args: argparse.Namespace) -> None:
    stats = pstats.Stats(str(args.counts))
    rows = []
    for (filename, line, name), (_cc, calls, tottime, cumtime, _callers) in stats.stats.items():  # ty: ignore[unresolved-attribute] -- pstats exposes no typed accessor for its table
        rows.append((calls / args.requests, tottime, cumtime, f"{Path(filename).name}:{line}:{name}"))
    rows.sort(key=lambda row: -row[0])
    for per_request, tottime, cumtime, label in rows[: args.top]:
        print(f"{per_request:8.2f}/req  tot {tottime:7.3f}  cum {cumtime:7.3f}  {label}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="passthrough")
    parser.add_argument("--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS))
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--app-root", help="Load the app package from this source tree")
    parser.add_argument("--compare", help="Alternate this frozen source tree with the current one")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument(
        "--driver", choices=["httpx", "raw"], default="httpx", help="raw calls the app over ASGI without HTTPX"
    )
    parser.add_argument(
        "--metric", choices=["requests_per_second", "requests_per_cpu_second"], default="requests_per_cpu_second"
    )
    parser.add_argument("--counts", type=Path, help="Print per-request call counts from a profile")
    parser.add_argument("--top", type=int, default=60)
    args = parser.parse_args()
    if args.counts:
        _counts(args)
    elif args.compare:
        _compare(args)
    else:
        _run_one(args)


if __name__ == "__main__":
    main()
