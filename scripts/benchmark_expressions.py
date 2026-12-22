"""Measure policy-expression work through the gateway, with in-memory transports.

Run with ``uv run --extra dev python scripts/benchmark_expressions.py``. Three
workloads, each one POST through a route whose policy is mostly expressions:

- ``basic``: the ``expressions`` scenario of ``benchmark_gateway.py`` (nine short
  ``@(...)`` evaluations per request).
- ``json-body``: a multi-statement ``@{ ... }`` set-body that parses the JSON
  body with ``Body.As<JObject>(preserveContent: true)``, loops over an array,
  builds a ``JObject`` and returns its text.
- ``jwt-claims``: header-driven checks: ``Authorization`` split on a space, a
  ``Regex``, ``DateTime.UtcNow``, LINQ ``Where``/``Select``/``Any`` over the
  header names and ``$"..."`` interpolation.

``--app-root`` runs the same harness against another copy of the source (a
``git archive`` of an earlier commit): the root goes first on ``sys.path`` and
the loaded ``app`` package is checked to come from it. ``--compare ROOT``
alternates fresh processes of this script for that root and for the working
tree, and prints the median and spread of each one's CPU time per request
(process time, which other load on the machine disturbs less than wall time).

The mock backend removes network latency; these numbers are not Azure claims.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

_BASIC_EXPRESSIONS = (
    ("client", 'context.Request.Headers.GetValueOrDefault("X-Client", "unknown")'),
    ("region", 'context.Request.Headers.GetValueOrDefault("X-Region", "local").ToUpper()'),
    ("page", 'context.Request.Url.Query.GetValueOrDefault("page", "1")'),
    ("method", "context.Request.Method.ToLower()"),
    ("body", "context.Request.Body.As<string>(preserveContent: true)"),
    ("copy", 'context.Variables.GetValueOrDefault("client", "unknown")'),
)

_JSON_BLOCK = """@{
    var body = context.Request.Body.As<JObject>(preserveContent: true);
    var customer = (JObject)body["customer"];
    var items = (JArray)body["items"];
    var total = 0;
    foreach (var item in items) { total += (int)item["qty"] * (int)item["price"]; }
    var result = new JObject();
    result["orderId"] = (string)body["id"];
    result["customer"] = ((string)customer["name"]).ToUpper();
    result["tier"] = customer["tier"] != null ? (string)customer["tier"] : "standard";
    result["lines"] = items.Count;
    result["total"] = total;
    return result.ToString();
}"""

_JWT_BLOCK = """@{
    var auth = context.Request.Headers.GetValueOrDefault("Authorization", "");
    var parts = auth.Split(' ');
    var scheme = parts.Length > 1 ? parts[0] : "none";
    var token = parts.Length > 1 ? parts[1] : "";
    var traced = context.Request.Headers.Keys.Where(k => k.StartsWith("X-")).Select(k => k.ToLower()).ToList();
    var hasTenant = context.Request.Headers.Keys.Any(k => k == "X-Tenant");
    var valid = Regex.IsMatch(token, "^[A-Za-z0-9_-]+\\\\.[A-Za-z0-9_-]+\\\\.[A-Za-z0-9_-]*$");
    var stamp = DateTime.UtcNow.ToString("yyyy-MM-dd");
    return $"{scheme}:{valid}:{hasTenant}:{traced.Count}:{stamp.Length}";
}"""

_INTERPOLATED = (
    '@($"client={context.Request.Headers.GetValueOrDefault("X-Client", "anon")};'
    'method={context.Request.Method};page={context.Request.Url.Query.GetValueOrDefault("page", "1")}")'
)

_ORDER = {
    "id": "o-1",
    "customer": {"name": "ada", "tier": "gold"},
    "items": [{"qty": 2, "price": 5}, {"qty": 1, "price": 7}, {"qty": 3, "price": 1}],
}
_JSON_RESULT = (
    '{\r\n  "orderId": "o-1",\r\n  "customer": "ADA",\r\n  "tier": "gold",\r\n  "lines": 3,\r\n  "total": 20\r\n}'
)


def _basic_policy() -> str:
    variables = "".join(
        f'<set-variable name="{name}" value={quoteattr(f"@({expression})")} />'
        for name, expression in _BASIC_EXPRESSIONS
    )
    return (
        f"<policies><inbound><base />{variables}"
        '<choose><when condition=\'@(context.Variables["region"] == "LOCAL")\'>'
        '<set-header name="X-Client-Label" exists-action="override">'
        '<value>@(((string)context.Variables["client"]).ToUpper())</value></set-header>'
        "</when></choose></inbound><backend><base /></backend>"
        '<outbound><base /><set-header name="X-Page" exists-action="override">'
        '<value>@((string)context.Variables["page"])</value></set-header></outbound></policies>'
    )


def _json_policy() -> str:
    return (
        f"<policies><inbound><base /><set-body>{escape(_JSON_BLOCK)}</set-body></inbound>"
        "<backend><base /></backend><outbound><base /></outbound></policies>"
    )


def _jwt_policy() -> str:
    return (
        "<policies><inbound><base />"
        f'<set-header name="X-Auth-Summary" exists-action="override"><value>{escape(_JWT_BLOCK)}</value></set-header>'
        f'<set-header name="X-Echo" exists-action="override"><value>{escape(_INTERPOLATED)}</value></set-header>'
        '<choose><when condition="@(context.Request.Headers.GetValueOrDefault(&quot;Authorization&quot;,&quot;&quot;)'
        '.StartsWith(&quot;Bearer &quot;))">'
        '<set-variable name="caller" value="@(context.Request.Headers.GetValueOrDefault(&quot;X-Tenant&quot;, &quot;none&quot;))" />'
        "</when></choose></inbound><backend><base /></backend>"
        '<outbound><base /><set-header name="X-Caller" exists-action="override">'
        '<value>@((string)context.Variables["caller"])</value></set-header></outbound></policies>'
    )


_WORKLOADS = {
    # name: (policy builder, request body, extra headers, response check)
    "basic": (_basic_policy, b'{"message":"hello"}', {}, None),
    "json-body": (_json_policy, json.dumps(_ORDER).encode(), {"Content-Type": "application/json"}, _JSON_RESULT),
    "jwt-claims": (
        _jwt_policy,
        b"{}",
        {"Authorization": "Bearer aaa.bbb.ccc", "X-Tenant": "t1", "Accept": "*/*", "X-Trace": "on"},
        None,
    ),
}


def _dump_profile(profile, path: Path | None) -> None:
    """Stop `profile` and write it to `path`; a run without --profile passes no profile."""
    if profile:
        profile.disable()
        profile.dump_stats(path)


def _measure(workload: str, requests: int, profile_path: Path | None) -> dict:
    import asyncio
    import cProfile
    import math
    import resource
    import time

    import httpx

    from app.config import GatewayConfig, RouteConfig
    from app.main import create_app

    build_policy, payload, extra_headers, expected = _WORKLOADS[workload]
    headers = {"X-Client": "demo", "X-Region": "local", "X-Correlation-Id": "benchmark", **extra_headers}
    route = RouteConfig(name="bench", path_prefix="/api", upstream_base_url="http://backend.test")
    route.policies_xml = build_policy()
    cfg = GatewayConfig(allow_anonymous=True, routes=[route])
    expected_body = payload if expected is None else expected.encode()

    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=request.content, headers={"content-type": "application/json"})

    async def run() -> tuple[float, float, list[float]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as upstream:
            app = create_app(config=cfg, http_client=upstream)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
                ) as client:
                    for _ in range(20):
                        response = await client.request("POST", "/api/echo?page=2", content=payload, headers=headers)
                        assert response.status_code == 200, response.text
                        assert response.content == expected_body, response.content
                    profile = cProfile.Profile() if profile_path else None
                    if profile:
                        profile.enable()
                    samples = []
                    start = time.perf_counter()
                    cpu_start = time.process_time()
                    for _ in range(requests):
                        request_start = time.perf_counter()
                        response = await client.request("POST", "/api/echo?page=2", content=payload, headers=headers)
                        samples.append(time.perf_counter() - request_start)
                        assert response.status_code == 200 and response.content == expected_body
                    elapsed = time.perf_counter() - start
                    cpu = time.process_time() - cpu_start
                    _dump_profile(profile, profile_path)
        return elapsed, cpu, samples

    elapsed, cpu, samples = asyncio.run(run())

    def percentile(fraction: float) -> float:
        return sorted(samples)[max(0, math.ceil(len(samples) * fraction) - 1)] * 1000

    import app

    return {
        "workload": workload,
        "app": str(Path(app.__file__).resolve().parent.parent),
        "requests": requests,
        "requests_per_second": requests / elapsed,
        # Process CPU time: steadier than wall time when other work shares the machine.
        "cpu_us_per_request": cpu / requests * 1e6,
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        / (1048576 if sys.platform == "darwin" else 1024),
    }


def _compare(root: Path, workloads: list[str], rounds: int, requests: int) -> dict:
    """Alternate fresh processes for the frozen root and the working tree."""
    results: dict[str, dict[str, list[float]]] = {w: {"frozen": [], "candidate": []} for w in workloads}
    for _ in range(rounds):
        for workload in workloads:
            for label, extra in (("frozen", ["--app-root", str(root)]), ("candidate", [])):
                command = [sys.executable, __file__, "--workload", workload, "--requests", str(requests), *extra]
                output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
                results[workload][label].append(json.loads(output)["cpu_us_per_request"])
    summary = {}
    for workload, runs in results.items():
        frozen, candidate = runs["frozen"], runs["candidate"]
        summary[workload] = {
            "frozen_median_cpu_us": statistics.median(frozen),
            "candidate_median_cpu_us": statistics.median(candidate),
            "cpu_ratio": statistics.median(candidate) / statistics.median(frozen),
            # The fastest run of each is the least disturbed by other load.
            "best_cpu_ratio": min(candidate) / min(frozen),
            "frozen_range": [min(frozen), max(frozen)],
            "candidate_range": [min(candidate), max(candidate)],
            "runs": runs,
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workload", choices=sorted(_WORKLOADS), action="append")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--app-root", type=Path, help="Run against this copy of the source instead")
    parser.add_argument("--compare", type=Path, metavar="ROOT", help="Alternate ROOT and the working tree")
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    workloads = args.workload or ["basic"]
    if args.requests < 1 or args.rounds < 1:
        parser.error("--requests and --rounds must be positive")
    if args.compare:
        print(json.dumps(_compare(args.compare.resolve(), workloads, args.rounds, args.requests), indent=2))
        return
    if len(workloads) != 1:
        parser.error("measure one --workload at a time, or use --compare")
    root = (args.app_root or Path(__file__).resolve().parent.parent).resolve()
    sys.path.insert(0, str(root))
    import logging

    import app

    if not Path(app.__file__).resolve().is_relative_to(root):
        raise SystemExit(f"app was imported from {app.__file__}, not {root}")
    logging.disable(logging.CRITICAL)
    print(json.dumps(_measure(workloads[0], args.requests, args.profile), indent=2))


if __name__ == "__main__":
    main()
