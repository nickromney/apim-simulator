"""Measure how start-up, configuration load, routing and the management API scale with configuration size.

Run with ``uv run --extra dev python scripts/benchmark_scale.py --scenario load --apis 1000``.
Each scenario prints one JSON object. Configurations are generated in code: ``--apis`` APIs
with ``--operations`` operations each and a realistic policy document per API (a fragment
include, a named value, a rate limit, a CORS element and a choose with an expression).
``--profile PATH`` dumps cProfile stats for the measured section.

Scenarios: import, load, create-app, route-flat, request-scale, mgmt-list, mgmt-put.
``request-scale`` sends whole gateway requests with a subscription key; ``--subscriptions``,
``--named-values`` and ``--products`` set the sizes of those tables.
These measure simulator CPU work with in-memory transports, not Azure performance.
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import json
import logging
import os
import re
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = ROOT
CPU_CLOCK = True
SCENARIOS = ("import", "load", "create-app", "route-flat", "request-scale", "mgmt-list", "mgmt-put")
FRAGMENTS = 5


def _clock() -> float:
    """CPU seconds of this process by default: wall time is useless while other jobs share the machine."""
    return time.process_time() if CPU_CLOCK else time.perf_counter()


def _child_clock() -> float:
    """Like _clock, for work done in child processes."""
    if not CPU_CLOCK:
        return time.perf_counter()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _api_policy(index: int) -> str:
    return (
        "<policies><inbound><base />"
        f'<include-fragment fragment-id="common-{index % FRAGMENTS}" />'
        '<set-header name="x-tenant" exists-action="override"><value>{{region-name}}</value></set-header>'
        f'<set-header name="x-api" exists-action="override"><value>api-{index}</value></set-header>'
        '<rate-limit calls="1000" renewal-period="60" />'
        "<cors><allowed-origins><origin>https://portal.example.test</origin></allowed-origins>"
        "<allowed-methods><method>GET</method><method>POST</method></allowed-methods></cors>"
        '<choose><when condition="@(context.Request.Headers.GetValueOrDefault(&quot;x-debug&quot;, &quot;&quot;) == &quot;1&quot;)">'
        '<set-header name="x-debug-seen" exists-action="override"><value>yes</value></set-header>'
        "</when></choose></inbound>"
        "<backend><base /></backend><outbound><base />"
        '<set-header name="x-served-by" exists-action="override"><value>simulator</value></set-header>'
        "</outbound><on-error><base /></on-error></policies>"
    )


def _operation_policy(index: int = 0) -> str:
    return (
        "<policies><inbound><base />"
        f'<set-query-parameter name="source" exists-action="override"><value>bench-{index}</value></set-query-parameter>'
        "</inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>"
    )


def generate_config_dict(apis: int, operations: int) -> dict:
    """A config document of ``apis`` non-versioned APIs, each with ``operations`` operations."""
    return {
        "allow_anonymous": True,
        "control_plane": {"enabled": True},
        "named_values": {"region-name": {"value": "local"}},
        "policy_fragments": {
            f"common-{n}": (
                f'<fragment><set-header name="x-fragment-{n}" exists-action="override">'
                "<value>1</value></set-header></fragment>"
            )
            for n in range(FRAGMENTS)
        },
        "products": {"starter": {"name": "Starter", "require_subscription": False, "state": "published"}},
        "apis": {
            f"api-{i}": {
                "name": f"API {i}",
                "path": f"svc{i}",
                "upstream_base_url": "http://backend.test",
                "subscription_required": False,
                "products": ["starter"],
                "policies_xml": _api_policy(i),
                "operations": {
                    f"op-{j}": {
                        "name": f"Operation {j}",
                        "method": "GET",
                        "url_template": f"/resource-{j}/{{id}}",
                        **({"policies_xml": _operation_policy(i)} if j == 0 else {}),
                    }
                    for j in range(operations)
                },
            }
            for i in range(apis)
        },
    }


def _timed(function, repeats: int, before=None):
    """Time `function` `repeats` times. `before` runs untimed ahead of each sample and its result is passed in."""
    samples = []
    value = None
    for _ in range(repeats):
        prepared = before() if before is not None else None
        start = _clock()
        value = function() if before is None else function(prepared)
        samples.append(_clock() - start)
    return value, samples


def _forget_policy_texts() -> None:
    """Empty the per-text policy caches, where the source has them, so a sample measures a first validation."""
    import app.config as config
    import app.config_references as references

    for module, name in ((config, "_SYNTAX_VALID"), (references, "_ELEMENT_REFERENCES")):
        cache = getattr(module, name, None)
        if cache is not None:
            cache.clear()


def _summary(samples: list[float]) -> dict:
    return {
        "first_ms": samples[0] * 1000,
        "median_ms": statistics.median(samples) * 1000,
        "min_ms": min(samples) * 1000,
        "max_ms": max(samples) * 1000,
        "runs": len(samples),
    }


def _profiled(profile_path: Path | None, function):
    if not profile_path:
        return function()
    profile = cProfile.Profile()
    profile.enable()
    try:
        return function()
    finally:
        profile.disable()
        profile.dump_stats(profile_path)


def scenario_import(args) -> dict:
    """Cold import of app.main in a child interpreter; top modules by cumulative time."""
    runs = []
    top: list[dict] = []
    for _ in range(args.repeats):
        env = {**os.environ, "APIM_CONFIG_PATH": ""}
        start = _child_clock()
        proc = subprocess.run(
            [sys.executable, "-X", "importtime", "-c", "import app.main"],
            cwd=APP_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        runs.append(_child_clock() - start)
        rows = []
        for line in proc.stderr.splitlines():
            match = re.match(r"import time:\s+(\d+) \|\s+(\d+) \| (\s*)(\S+)", line)
            if match:
                rows.append(
                    {"module": match.group(4), "self_us": int(match.group(1)), "cumulative_us": int(match.group(2))}
                )
        rows.sort(key=lambda row: row["cumulative_us"], reverse=True)
        top = rows[:15]
    bare = []
    for _ in range(args.repeats):
        start = _child_clock()
        subprocess.run([sys.executable, "-c", "pass"], check=True)
        bare.append(_child_clock() - start)
    return {
        "scenario": "import",
        "import_app_main_wall": _summary(runs),
        "bare_interpreter_wall": _summary(bare),
        "top_by_cumulative": top,
    }


def _write_config_file(apis: int, operations: int) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(generate_config_dict(apis, operations), handle)
    handle.close()
    return handle.name


def scenario_load(args) -> dict:
    from app.config import GatewayConfig, load_config, validate_policy_config

    data = generate_config_dict(args.apis, args.operations)
    path = _write_config_file(args.apis, args.operations)
    result: dict = {"scenario": "load", "apis": args.apis, "operations": args.operations}
    try:
        validated, samples = _timed(lambda: GatewayConfig.model_validate(data), args.repeats)
        result["model_validate"] = _summary(samples)
        # Cold is what start-up pays: nothing kept from an earlier validation. Warm is what a
        # management write pays, when nearly every text has been seen before.
        _, samples = _timed(lambda _: validate_policy_config(validated), args.repeats, before=_forget_policy_texts)
        result["validate_policy_config_cold"] = _summary(samples)
        _, samples = _timed(lambda: validate_policy_config(validated), args.repeats)
        result["validate_policy_config"] = _summary(samples)
        _, samples = _timed(lambda: validated.materialize_routes(), args.repeats)
        result["materialize_routes"] = _summary(samples)
        os.environ["APIM_CONFIG_PATH"] = path
        _, samples = _timed(lambda _: load_config(), args.repeats, before=_forget_policy_texts)
        result["load_config_total"] = _summary(samples)
        _profiled(args.profile, load_config)
    finally:
        os.environ.pop("APIM_CONFIG_PATH", None)
        os.unlink(path)
    return result


def scenario_create_app(args) -> dict:
    from app.config import GatewayConfig
    from app.main import create_app

    config = GatewayConfig.model_validate(generate_config_dict(args.apis, args.operations))

    def fresh_config():
        # The copy is made outside the timed call, and the caches are emptied, as at a real start-up.
        _forget_policy_texts()
        return config.model_copy(deep=True)

    _, samples = _timed(lambda copied: create_app(config=copied), args.repeats, before=fresh_config)
    _profiled(args.profile, lambda: create_app(config=config.model_copy(deep=True)))
    return {
        "scenario": "create-app",
        "apis": args.apis,
        "operations": args.operations,
        "create_app": _summary(samples),
    }


def _request(path: str):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"gateway.test")],
        "scheme": "http",
        "server": ("gateway.test", 80),
        "client": ("127.0.0.1", 1234),
    }
    return Request(scope)


def scenario_route_flat(args) -> dict:
    from fastapi.testclient import TestClient

    from app.config import GatewayConfig
    from app.main import create_app

    config = GatewayConfig.model_validate(generate_config_dict(args.apis, args.operations))
    app = create_app(config=config)
    with TestClient(app):  # the lifespan publishes the configuration, as at start-up
        return _route_flat(args, app)


def _route_flat(args, app) -> dict:
    from app.proxy import resolve_route

    cfg = app.state.gateway_config
    last = args.apis - 1
    targets = {
        "first": "/svc0/resource-0/1",
        "middle": f"/svc{args.apis // 2}/resource-{args.operations // 2}/1",
        "last": f"/svc{last}/resource-{args.operations - 1}/1",
        "miss": "/nowhere/resource-0/1",
    }
    out: dict = {
        "scenario": "route-flat",
        "apis": args.apis,
        "operations": args.operations,
        "routes": len(cfg.routes),
        "per_request": {},
    }
    for name, path in targets.items():
        request = _request(path)
        resolved = resolve_route(cfg, request)
        out["per_request"][name] = {"matched": resolved is not None}
        # warm
        for _ in range(3):
            resolve_route(cfg, request)
        samples = []
        for _ in range(args.requests):
            start = _clock()
            resolve_route(cfg, request)
            samples.append(_clock() - start)
        out["per_request"][name]["median_us"] = statistics.median(samples) * 1e6
        out["per_request"][name]["p95_us"] = sorted(samples)[int(len(samples) * 0.95) - 1] * 1e6
    _profiled(
        args.profile,
        lambda: [resolve_route(cfg, _request(targets["last"])) for _ in range(args.requests)],
    )
    return out


def generate_request_config_dict(args) -> dict:
    """`generate_config_dict` plus products, subscriptions and named values at the requested sizes.

    Every API requires a subscription and sits in one of ``--products`` products; subscription
    ``n`` is scoped to product ``n % products``. Each API policy reads the last named value, so a
    lookup by display name walks the whole table.
    """
    data = generate_config_dict(args.apis, args.operations)
    products = max(1, args.products)
    data["allow_anonymous"] = True
    data["products"] = {
        f"product-{p}": {"name": f"Product {p}", "require_subscription": True, "state": "published"}
        for p in range(products)
    }
    last_value = f"value-{args.named_values - 1}" if args.named_values else "region-name"
    data["named_values"] = {"region-name": {"value": "local"}} | {
        f"nv-{n}": {"value": f"v{n}", "display_name": f"value-{n}"} for n in range(args.named_values)
    }
    for i, api in enumerate(data["apis"].values()):
        api["subscription_required"] = True
        api["products"] = [f"product-{i % products}"]
        api["policies_xml"] = api["policies_xml"].replace("{{region-name}}", "{{" + last_value + "}}")
    data["subscription"] = {
        "required": True,
        "subscriptions": {
            f"sub-{n}": {
                "id": f"sub-{n}",
                "name": f"Subscription {n}",
                "keys": {"primary": f"key-{n:06d}-p", "secondary": f"key-{n:06d}-s"},
                "products": [f"product-{n % products}"],
            }
            for n in range(args.subscriptions)
        },
    }
    return data


async def _request_scale(args) -> dict:
    """Whole gateway requests over raw ASGI against a configuration of the requested sizes."""
    import httpx

    from app.config import GatewayConfig
    from app.main import create_app

    sys.path.insert(0, str(ROOT / "scripts"))
    from benchmark_gateway_pipeline import _RawClient

    config = GatewayConfig.model_validate(generate_request_config_dict(args))
    products = max(1, args.products)
    last_api = args.apis - 1
    # The last subscription's key is the worst case for a scan; it must be in the last API's product.
    # With fewer subscriptions than products there may be none: then the last one is sent, and refused.
    last_sub = max(
        (n for n in range(args.subscriptions) if n % products == last_api % products),
        default=max(args.subscriptions - 1, 0),
    )
    probes = {
        "last-api-last-key": (f"/svc{last_api}/resource-{args.operations - 1}/1", f"key-{last_sub:06d}-s"),
        "first-api-first-key": ("/svc0/resource-0/1", "key-000000-p"),
        "wrong-key": (f"/svc{last_api}/resource-0/1", "no-such-key"),
    }
    out: dict = {
        "scenario": "request-scale",
        "apis": args.apis,
        "operations": args.operations,
        "subscriptions": args.subscriptions,
        "named_values": args.named_values,
        "products": products,
        "per_request": {},
    }

    def backend(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as backend_client:
        app = create_app(config=config, http_client=backend_client)
        async with app.router.lifespan_context(app):
            client = _RawClient(app)
            for name, (path, key) in probes.items():
                headers = [("Ocp-Apim-Subscription-Key", key)]
                response = await client.request("GET", path, content=b"", headers=headers)
                out["per_request"][name] = {"status": response.status_code}
                for _ in range(5):
                    await client.request("GET", path, content=b"", headers=headers)
                samples = []
                for _ in range(args.requests):
                    start = _clock()
                    await client.request("GET", path, content=b"", headers=headers)
                    samples.append(_clock() - start)
                out["per_request"][name]["median_us"] = statistics.median(samples) * 1e6
                out["per_request"][name]["min_us"] = min(samples) * 1e6
            if args.profile:
                path, key = probes[args.profile_probe]
                profile = cProfile.Profile()
                profile.enable()
                for _ in range(args.requests):
                    await client.request("GET", path, content=b"", headers=[("Ocp-Apim-Subscription-Key", key)])
                profile.disable()
                profile.dump_stats(args.profile)
    return out


def _management_headers() -> dict[str, str]:
    import jwt

    now = int(time.time())
    payload = {
        "sub": "operator-1",
        "iss": "https://local-issuer.example.test",
        "aud": "apim-management",
        "iat": now,
        "exp": now + 7200,
        "roles": ["contributor"],
    }
    token = jwt.encode(payload, "synthetic-local-issuer-signing-key-32-bytes", algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


async def _timed_calls(client, calls: dict, method: str, repeats: int, *, count_items: bool) -> dict:
    out: dict = {}
    for name, (url, payload) in calls.items():
        response = await client.request(method, url, json=payload)
        if response.status_code >= 300:
            out[name] = {"error": response.status_code, "body": response.text[:300]}
            continue
        samples = []
        for _ in range(repeats):
            start = _clock()
            response = await client.request(method, url, json=payload)
            samples.append(_clock() - start)
            assert response.status_code < 300, response.text[:200]
        out[name] = _summary(samples)
        if count_items:
            body = response.json()
            out[name]["items"] = len(body) if isinstance(body, list) else 1
    return out


async def _profile_calls(client, calls: dict, method: str, path: Path | None) -> None:
    if not path:
        return
    profile = cProfile.Profile()
    profile.enable()
    for url, payload in calls.values():
        await client.request(method, url, json=payload)
    profile.disable()
    profile.dump_stats(path)


def _list_calls(args) -> dict:
    base = "/apim/management"
    urls = {
        "apis": f"{base}/apis",
        "operations": f"{base}/operations",
        "api_operations": f"{base}/apis/api-0/operations",
        "products": f"{base}/products",
        "get_one_api": f"{base}/apis/api-{args.apis - 1}",
    }
    return {name: (url, None) for name, url in urls.items()}


def _put_calls(args) -> dict:
    base = "/apim/management"
    api_id = f"api-{args.apis // 2}"
    api_body = {
        "name": f"API {args.apis // 2}",
        "path": f"svc{args.apis // 2}",
        "upstream_base_url": "http://backend.test",
        "subscription_required": False,
        "policies_xml": _api_policy(1),
    }
    operation_body = {
        "name": "Operation 0",
        "method": "GET",
        "url_template": "/resource-0/{id}",
        "policies_xml": _operation_policy(),
    }
    return {
        "put_api": (f"{base}/apis/{api_id}", api_body),
        "put_api_policy": (f"{base}/policies/api/{api_id}", {"xml": _api_policy(2)}),
        "put_operation": (f"{base}/apis/{api_id}/operations/op-0", operation_body),
    }


async def _management(args) -> dict:
    import httpx

    from app.config import GatewayConfig
    from app.main import create_app

    config = GatewayConfig.model_validate(generate_config_dict(args.apis, args.operations))
    out: dict = {"scenario": args.scenario, "apis": args.apis, "operations": args.operations}
    listing = args.scenario == "mgmt-list"
    calls = _list_calls(args) if listing else _put_calls(args)
    method = "GET" if listing else "PUT"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as backend:
        app = create_app(config=config, http_client=backend)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gateway.test", headers=_management_headers()
            ) as client:
                out["calls"] = await _timed_calls(client, calls, method, args.repeats, count_items=listing)
                await _profile_calls(client, calls, method, args.profile)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, required=True)
    parser.add_argument("--apis", type=int, default=100)
    parser.add_argument("--operations", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--requests", type=int, default=200, help="route-flat requests per probe path")
    parser.add_argument("--subscriptions", type=int, default=100, help="request-scale subscriptions")
    parser.add_argument("--named-values", type=int, default=100, help="request-scale named values")
    parser.add_argument("--products", type=int, default=10, help="request-scale products")
    parser.add_argument("--profile", type=Path)
    parser.add_argument(
        "--profile-probe",
        choices=["last-api-last-key", "first-api-first-key", "wrong-key"],
        default="last-api-last-key",
        help="request-scale probe that --profile records",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--wall", action="store_true", help="Time with the wall clock instead of process CPU time")
    parser.add_argument("--app-root", type=Path, help="Measure the app package under this root (a frozen copy)")
    args = parser.parse_args()
    root = (args.app_root or ROOT).resolve()
    sys.path.insert(0, str(root))
    import app

    assert Path(app.__file__).resolve().is_relative_to(root), f"{app.__file__} is not under {root}"
    global APP_ROOT, CPU_CLOCK
    CPU_CLOCK = not args.wall
    APP_ROOT = root
    os.environ.setdefault("APIM_CONTROL_PLANE_SIGNING_KEY", "synthetic-local-issuer-signing-key-32-bytes")
    logging.disable(logging.CRITICAL)
    if args.scenario == "import":
        result = scenario_import(args)
    elif args.scenario == "load":
        result = scenario_load(args)
    elif args.scenario == "create-app":
        result = scenario_create_app(args)
    elif args.scenario == "route-flat":
        result = scenario_route_flat(args)
    elif args.scenario == "request-scale":
        result = asyncio.run(_request_scale(args))
    else:
        result = asyncio.run(_management(args))
    output = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
