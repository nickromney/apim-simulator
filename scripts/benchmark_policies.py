"""Measure the per-request cost of individual policy families through the in-memory gateway.

Run with ``uv run --extra dev python scripts/benchmark_policies.py --scenario <name>``
(``--scenario all`` runs every scenario and prints a ranking against passthrough).
Like ``benchmark_gateway.py`` it uses an in-memory ASGI client and a mock httpx backend, so the
numbers are CPU cost, not Azure performance claims. Every scenario asserts its expected status so a
mis-configured policy cannot be measured by accident.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import cProfile
import json
import logging
import math
import resource
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.config import GatewayConfig, GlobalSchemaConfig, RouteConfig
from app.main import create_app

_HS_SECRET = b"benchmark-signing-secret-0123456789abcdef"
_JSON_BODY = json.dumps(
    {
        "orders": [
            {"id": index, "sku": f"SKU-{index:04d}", "qty": index % 7 + 1, "note": "x" * 24} for index in range(40)
        ]
    }
).encode()
_XML_BODY = (
    "<orders>"
    + "".join(
        f'<order id="{i}"><sku>SKU-{i:04d}</sku><qty>{i % 7 + 1}</qty><note>{"x" * 24}</note></order>'
        for i in range(40)
    )
    + "</orders>"
).encode()
_JSON_RESPONSE = _JSON_BODY
# A SOAP-style envelope: prefixed elements, a default namespace, prefixed attributes and xmlns declarations
# on the root and on an inner element, as most real XML through a gateway is.
_SOAP_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    '<soap:Header><wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
    "<wsse:UsernameToken><wsse:Username>demo</wsse:Username></wsse:UsernameToken></wsse:Security></soap:Header>"
    '<soap:Body><m:GetOrders xmlns:m="http://example.test/orders" xmlns="http://example.test/default">'
    + "".join(
        f'<m:Order id="{i}" xsi:type="m:Standard"><Sku>SKU-{i:04d}</Sku><Qty>{i % 7 + 1}</Qty><Note>{"x" * 24}</Note></m:Order>'
        for i in range(24)
    )
    + "</m:GetOrders></soap:Body></soap:Envelope>"
).encode()
# About 1 MiB of plain XML, to show how the cost grows with size.
_XML_LARGE = (
    "<orders>"
    + "".join(
        f'<order id="{i}"><sku>SKU-{i:06d}</sku><qty>{i % 7 + 1}</qty><note>{"x" * 24}</note></order>'
        for i in range(10000)
    )
    + "</orders>"
).encode()


_CHAT_BODY = json.dumps(
    {
        "messages": [
            {"role": "system", "content": "You are a careful assistant."},
            {"role": "user", "content": "Summarise the following text in two sentences. " * 20},
        ]
    }
).encode()


def _chat_backend(request: httpx.Request) -> httpx.Response:
    usage = {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52}
    return httpx.Response(200, json={"choices": [], "usage": usage})


def _policies(inbound: str = "", outbound: str = "", backend: str = "<forward-request />") -> str:
    return (
        f"<policies><inbound>{inbound}</inbound><backend>{backend}</backend>"
        f"<outbound>{outbound}</outbound><on-error /></policies>"
    )


def _hs256_token() -> str:
    import jwt  # PyJWT is already a runtime dependency of the gateway

    return jwt.encode(
        {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 36000, "role": "admin", "sub": "u1"},
        _HS_SECRET,
        algorithm="HS256",
    )


def _rsa_material() -> tuple[dict[str, Any], str]:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = "rsa-kid"
    token = jwt.encode(
        {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 36000, "role": "admin"},
        private_key,
        algorithm="RS256",
        headers={"kid": "rsa-kid"},
    )
    return {"keys": [jwk]}, token


def _literal_bundle() -> str:
    parts = [
        f'<set-header name="X-Lit-{i}" exists-action="override"><value>value-{i}</value></set-header>' for i in range(5)
    ]
    parts += [
        f'<set-query-parameter name="q{i}" exists-action="override"><value>v{i}</value></set-query-parameter>'
        for i in range(4)
    ]
    parts.append('<rewrite-uri template="/echo" />')
    return "".join(parts)


@dataclass
class Scenario:
    policy: str | None = None
    method: str = "POST"
    url: str = "/api/echo?page=2"
    body: bytes = b'{"message":"hello"}'
    headers: dict[str, str] = field(default_factory=lambda: {"X-Client": "demo", "X-Correlation-Id": "benchmark"})
    status: int = 200
    # Called with the request index; returns header overrides (varying keys, changing URLs)
    vary: Callable[[int], dict[str, str]] | None = None
    backend: Callable[[httpx.Request], httpx.Response] | None = None
    config: Callable[[GatewayConfig], None] | None = None
    note: str = ""
    expect_backend_calls: str = "all"  # "all", "none" or "some"
    check: Callable[[httpx.Response], None] | None = None
    # Called with the application after start-up and before the warm-up requests (pre-filled counters)
    setup: Callable[[Any], None] | None = None


def _echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=request.content, headers={"content-type": "application/json"})


def _json_backend(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=_JSON_RESPONSE, headers={"content-type": "application/json"})


def _xml_backend(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=_XML_BODY, headers={"content-type": "application/xml"})


def _soap_backend(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=_SOAP_BODY, headers={"content-type": "text/xml"})


def _xml_large_backend(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=_XML_LARGE, headers={"content-type": "application/xml"})


def _fill_token_window(app: Any) -> None:
    """A minute of traffic at 100 requests a second already charged to one counter key (6,000 entries)."""
    now = time.time()
    app.state.rate_limit_store["llm-token-limit:demo"] = [[now - 59.0 + i * 0.01, 52.0] for i in range(6000)]


def _fill_rate_window(app: Any) -> None:
    """One counter key that took 100 requests a second for the whole 300 s renewal period (30,000 entries)."""
    now = time.time()
    app.state.rate_limit_store["rate-limit-by-key:demo"] = [now - 299.0 + i * 0.01 for i in range(29000)]


def _fill_distinct_keys(app: Any) -> None:
    """50,000 counter keys, each with one call in the window: a long tail of clients."""
    now = time.time()
    store = app.state.rate_limit_store
    for i in range(50000):
        store[f"rate-limit-by-key:client-{i}"] = [now - 10.0]


def _build_scenarios() -> dict[str, Scenario]:
    rsa_jwks, rsa_token = _rsa_material()
    hs_key = base64.b64encode(_HS_SECRET).decode()
    hs_token = _hs256_token()
    jwt_policy = (
        '<validate-jwt header-name="Authorization" require-scheme="Bearer" output-token-variable-name="jwt">'
        f"<issuer-signing-keys><key>{hs_key}</key></issuer-signing-keys>"
        "<audiences><audience>api</audience></audiences>"
        "<issuers><issuer>https://issuer.example</issuer></issuers>"
        '<required-claims><claim name="role" match="any"><value>admin</value></claim></required-claims>'
        "</validate-jwt>"
    )
    rs_policy = (
        '<validate-jwt header-name="Authorization" require-scheme="Bearer">'
        '<openid-config url="https://issuer.example/.well-known/openid-configuration" />'
        "<audiences><audience>api</audience></audiences>"
        '<required-claims><claim name="role" match="any"><value>admin</value></claim></required-claims>'
        "</validate-jwt>"
    )

    def rsa_backend(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://issuer.example/.well-known/openid-configuration":
            return httpx.Response(
                200, json={"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/jwks"}
            )
        if str(request.url) == "https://issuer.example/jwks":
            return httpx.Response(200, json=rsa_jwks)
        return _echo(request)

    key_expr = "@(context.Request.Headers.GetValueOrDefault(&quot;X-Client&quot;,&quot;anon&quot;))"
    cache_lookup = (
        '<cache-lookup vary-by-developer="false" vary-by-developer-groups="false">'
        "<vary-by-query-parameter>version</vary-by-query-parameter></cache-lookup>"
    )

    def set_schema(config: GatewayConfig) -> None:
        schema = {
            "type": "object",
            "required": ["orders"],
            "properties": {
                "orders": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["id", "sku", "qty"],
                        "properties": {
                            "id": {"type": "integer"},
                            "sku": {"type": "string"},
                            "qty": {"type": "integer"},
                        },
                    },
                }
            },
        }
        config.global_schemas["orders"] = GlobalSchemaConfig(type="json", value=json.dumps(schema))

    def set_schema_with_refs(config: GatewayConfig) -> None:
        schema = {
            "type": "object",
            "required": ["orders"],
            "properties": {"orders": {"type": "array", "items": {"$ref": "#/definitions/order"}}},
            "definitions": {
                "order": {
                    "type": "object",
                    "required": ["id", "sku", "qty"],
                    "properties": {
                        "id": {"$ref": "#/definitions/int"},
                        "sku": {"type": "string"},
                        "qty": {"$ref": "#/definitions/int"},
                    },
                },
                "int": {"type": "integer"},
            },
        }
        config.global_schemas["orders"] = GlobalSchemaConfig(type="json", value=json.dumps(schema))

    return {
        "passthrough": Scenario(),
        "validate-jwt-hs256": Scenario(
            _policies(jwt_policy),
            headers={"Authorization": f"Bearer {hs_token}"},
            note="HS256 key, issuer/audience, 1 required claim",
        ),
        "validate-jwt-rs256": Scenario(
            _policies(rs_policy),
            headers={"Authorization": f"Bearer {rsa_token}"},
            backend=rsa_backend,
            note="RS256, openid-config + JWKS served by mock backend (cached by gateway)",
        ),
        "rate-limit-by-key": Scenario(
            _policies(f'<rate-limit-by-key calls="100000000" renewal-period="300" counter-key="{key_expr}" />'),
            note="one hot key",
        ),
        "rate-limit-by-key-varied": Scenario(
            _policies(f'<rate-limit-by-key calls="100000000" renewal-period="300" counter-key="{key_expr}" />'),
            vary=lambda i: {"X-Client": f"client-{i % 5000}"},
            note="5000 distinct keys",
        ),
        "rate-limit-by-key-hot-window": Scenario(
            _policies(f'<rate-limit-by-key calls="100000000" renewal-period="300" counter-key="{key_expr}" />'),
            setup=_fill_rate_window,
            note="one hot key with 29,000 calls already in the 300 s window",
        ),
        "rate-limit-by-key-50k-keys": Scenario(
            _policies(f'<rate-limit-by-key calls="100000000" renewal-period="300" counter-key="{key_expr}" />'),
            vary=lambda i: {"X-Client": f"client-{i % 50000}"},
            setup=_fill_distinct_keys,
            note="50,000 counter keys already in the store, requests walk through them",
        ),
        "quota-by-key": Scenario(
            _policies(f'<quota-by-key calls="100000000" renewal-period="3600" counter-key="{key_expr}" />'),
            note="one hot key",
        ),
        "rate-limit": Scenario(
            _policies('<rate-limit calls="100000000" renewal-period="300" />'), note="subscription rate-limit"
        ),
        "cache-miss": Scenario(
            _policies(cache_lookup, '<cache-store duration="60" />'),
            method="GET",
            body=b"",
            vary=lambda i: {},
            note="unique version query each request: lookup + store every time",
            url="/api/catalog?version=0",
            expect_backend_calls="all",
        ),
        "cache-hit": Scenario(
            _policies(cache_lookup, '<cache-store duration="3600" />'),
            method="GET",
            body=b"",
            url="/api/catalog?version=v1",
            backend=_json_backend,
            expect_backend_calls="some",
            note="after the first request every request is a hit",
        ),
        "cache-lookup-value": Scenario(
            _policies(
                f'<cache-lookup-value key="{key_expr}" variable-name="session" default-value="cold" />'
                f'<cache-store-value key="{key_expr}" value="warm" duration="3600" />'
            ),
            note="lookup-value then store-value, one key",
        ),
        "set-body-liquid": Scenario(
            _policies(
                "",
                '<set-body template="liquid">{"count": {{body.orders.size}}, "first": "{{body.orders[0].sku}}",'
                ' "method": "{{context.Request.Method}}"}</set-body>',
            ),
            backend=_json_backend,
            expect_backend_calls="all",
            check=lambda r: _assert(r.content.startswith(b'{"count": 40,')),
            note="liquid over a ~4 KiB JSON body",
        ),
        "json-to-xml": Scenario(
            _policies("", '<json-to-xml apply="always" consider-accept-header="false" />'),
            backend=_json_backend,
            check=lambda r: _assert(b"<Document>" in r.content),
            note="~4 KiB JSON response body",
        ),
        "xml-to-json": Scenario(
            _policies("", '<xml-to-json kind="direct" apply="always" consider-accept-header="false" />'),
            backend=_xml_backend,
            check=lambda r: _assert(r.content.startswith(b'{"orders":')),
            note="~4 KiB XML response body",
        ),
        "xml-to-json-soap": Scenario(
            _policies("", '<xml-to-json kind="direct" apply="always" consider-accept-header="false" />'),
            backend=_soap_backend,
            check=lambda r: _assert(r.content.startswith(b'{"soap$Envelope":')),
            note="~4 KiB SOAP envelope: prefixes, default namespace, xmlns declarations",
        ),
        "xml-to-json-large": Scenario(
            _policies("", '<xml-to-json kind="direct" apply="always" consider-accept-header="false" />'),
            backend=_xml_large_backend,
            check=lambda r: _assert(r.content.startswith(b'{"orders":')),
            note="~1 MiB plain XML response body",
        ),
        "find-and-replace": Scenario(
            _policies('<find-and-replace from="SKU-" to="item-" />'),
            body=_JSON_BODY,
            note="inbound, ~4 KiB body",
        ),
        "llm-token-limit": Scenario(
            _policies(
                f'<llm-token-limit counter-key="{key_expr}" tokens-per-minute="1000000000" estimate-prompt-tokens="true" />'
            ),
            url="/api/chat/completions",
            body=_CHAT_BODY,
            headers={"X-Client": "demo", "Content-Type": "application/json"},
            backend=_chat_backend,
            note="estimate-prompt-tokens over a ~1 KiB chat prompt (cl100k_base), usage read from the response",
        ),
        "llm-token-limit-hot": Scenario(
            _policies(
                f'<llm-token-limit counter-key="{key_expr}" tokens-per-minute="1000000000" estimate-prompt-tokens="true" />'
            ),
            url="/api/chat/completions",
            body=_CHAT_BODY,
            headers={"X-Client": "demo", "Content-Type": "application/json"},
            backend=_chat_backend,
            setup=_fill_token_window,
            note="as llm-token-limit with 6,000 charges already in the 60 s window of the counter key",
        ),
        "literal-bundle": Scenario(
            _policies(_literal_bundle()), note="5 set-header, 4 set-query-parameter, 1 rewrite-uri"
        ),
        "return-response": Scenario(
            _policies(
                '<return-response><set-status code="200" reason="OK" />'
                '<set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>'
                '<set-body>{"ok":true}</set-body></return-response>'
            ),
            expect_backend_calls="none",
            check=lambda r: _assert(r.content == b'{"ok":true}'),
            body=b"",
            note="short circuit, no backend",
        ),
        "mock-response": Scenario(
            _policies('<mock-response status-code="200" content-type="application/json" />'),
            expect_backend_calls="none",
            body=b"",
            note="mock-response with no example (empty body)",
        ),
        "cors-simple": Scenario(
            _policies(
                "<cors><allowed-origins><origin>http://app.example.test:8080</origin></allowed-origins>"
                "<allowed-methods><method>GET</method><method>POST</method></allowed-methods>"
                "<allowed-headers><header>content-type</header></allowed-headers></cors>"
            ),
            headers={"Origin": "http://app.example.test:8080", "X-Client": "demo"},
            note="simple request with Origin",
        ),
        "cors-preflight": Scenario(
            _policies(
                "<cors><allowed-origins><origin>http://app.example.test:8080</origin></allowed-origins>"
                '<allowed-methods preflight-result-max-age="300"><method>GET</method><method>POST</method></allowed-methods>'
                "<allowed-headers><header>content-type</header></allowed-headers></cors>"
            ),
            method="OPTIONS",
            body=b"",
            status=200,
            expect_backend_calls="none",
            headers={
                "Origin": "http://app.example.test:8080",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        ),
        "ip-filter": Scenario(
            _policies(
                '<ip-filter action="allow"><address-range from="10.0.0.0" to="10.0.0.255" />'
                "<address>192.0.2.7</address><address>127.0.0.1</address></ip-filter>"
            ),
            note="allow list contains the in-memory client",
        ),
        "check-header": Scenario(
            _policies(
                '<check-header name="X-Client" failed-check-httpcode="403" failed-check-error-message="no" ignore-case="true">'
                "<value>demo</value></check-header>"
            ),
        ),
        "validate-content-json": Scenario(
            _policies(
                '<validate-content unspecified-content-type-action="ignore" max-size="65536" size-exceeded-action="prevent">'
                '<content type="application/json" validate-as="json" action="prevent" schema-id="orders" />'
                "</validate-content>"
            ),
            body=_JSON_BODY,
            headers={"X-Client": "demo", "Content-Type": "application/json"},
            config=set_schema,
            note="~4 KiB JSON against a global JSON schema",
        ),
        "validate-content-json-refs": Scenario(
            _policies(
                '<validate-content unspecified-content-type-action="ignore" max-size="65536" size-exceeded-action="prevent">'
                '<content type="application/json" validate-as="json" action="prevent" schema-id="orders" />'
                "</validate-content>"
            ),
            body=_JSON_BODY,
            headers={"X-Client": "demo", "Content-Type": "application/json"},
            config=set_schema_with_refs,
            note="as validate-content-json, the schema written with local $ref definitions (as OpenAPI imports do)",
        ),
        "validate-content-nobody-schema": Scenario(
            _policies(
                '<validate-content unspecified-content-type-action="ignore" max-size="65536" size-exceeded-action="prevent">'
                '<content type="application/json" validate-as="json" action="prevent" />'
                "</validate-content>"
            ),
            body=_JSON_BODY,
            headers={"X-Client": "demo", "Content-Type": "application/json"},
            note="JSON well-formedness only, no schema",
        ),
    }


def _assert(condition: bool) -> None:
    assert condition


def _percentile(samples: list[float], fraction: float) -> float:
    return sorted(samples)[max(0, math.ceil(len(samples) * fraction) - 1)] * 1000


def _request_parts(name: str, scenario: Scenario, index: int) -> tuple[str, dict[str, str]]:
    headers = dict(scenario.headers)
    if scenario.vary:
        headers.update(scenario.vary(index))
    url = f"/api/catalog?version={index}" if name == "cache-miss" else scenario.url
    return url, headers


def _check_backend_calls(name: str, scenario: Scenario, calls: int, requests: int) -> None:
    if scenario.expect_backend_calls == "none":
        assert calls == 0, (name, calls)
    elif scenario.expect_backend_calls == "all":
        assert calls == requests, (name, calls)
    else:
        assert calls < requests, (name, calls)


def _gateway_config(scenario: Scenario) -> GatewayConfig:
    route = RouteConfig(name="bench", path_prefix="/api", upstream_base_url="http://backend.test")
    if scenario.policy:
        route.policies_xml = scenario.policy
    cfg = GatewayConfig(allow_anonymous=True, routes=[route])
    if scenario.config:
        scenario.config(cfg)
    return cfg


def _prepare(scenario: Scenario, app: Any) -> None:
    if scenario.setup:
        scenario.setup(app)


def _dump_profile(profile, path: Path | None) -> None:
    """Stop `profile` and write it to `path`; a run without --profile passes no profile."""
    if profile and path:
        profile.disable()
        profile.dump_stats(path)


async def _measure(name: str, scenario: Scenario, requests: int, profile_path: Path | None) -> dict:
    cfg = _gateway_config(scenario)
    inner = scenario.backend or _echo
    backend_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal backend_calls
        if request.url.host != "issuer.example":
            backend_calls += 1
        return inner(request)

    async def one(client: httpx.AsyncClient, index: int) -> httpx.Response:
        url, headers = _request_parts(name, scenario, index)
        response = await client.request(scenario.method, url, content=scenario.body, headers=headers)
        assert response.status_code == scenario.status, (name, response.status_code, response.text[:300])
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as backend:
        app = create_app(config=cfg, http_client=backend)
        async with app.router.lifespan_context(app):
            _prepare(scenario, app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
            ) as client:
                for i in range(20):
                    await one(client, -1 - i)
                backend_calls = 0
                profile = cProfile.Profile() if profile_path else None
                if profile:
                    profile.enable()
                samples = []
                cpu_start = time.process_time()
                start = time.perf_counter()
                for i in range(requests):
                    request_start = time.perf_counter()
                    response = await one(client, i)
                    samples.append(time.perf_counter() - request_start)
                elapsed = time.perf_counter() - start
                cpu = time.process_time() - cpu_start
                _dump_profile(profile, profile_path)
                scenario.check and scenario.check(response)
    _check_backend_calls(name, scenario, backend_calls, requests)
    return {
        "scenario": name,
        "requests": requests,
        "backend_calls": backend_calls,
        "elapsed_seconds": elapsed,
        "cpu_us_per_request": cpu / requests * 1e6,
        "requests_per_second": requests / elapsed,
        "p50_ms": _percentile(samples, 0.50),
        "p95_ms": _percentile(samples, 0.95),
        "p99_ms": _percentile(samples, 0.99),
        "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        / (1048576 if sys.platform == "darwin" else 1024),
        "note": scenario.note,
    }


def _ranking(results: list[dict]) -> str:
    base = next((r for r in results if r["scenario"] == "passthrough"), None)
    ranked = sorted(results, key=lambda r: -r["cpu_us_per_request"])
    lines = [f"{'scenario':32} {'req/s':>8} {'p50 ms':>8} {'p95 ms':>8} {'cpu us/req':>11} {'cpu x passthrough':>18}"]
    for r in ranked:
        ratio = f"{r['cpu_us_per_request'] / base['cpu_us_per_request']:.2f}" if base else "-"
        lines.append(
            f"{r['scenario']:32} {r['requests_per_second']:8.0f} {r['p50_ms']:8.3f} {r['p95_ms']:8.3f}"
            f" {r['cpu_us_per_request']:11.0f} {ratio:>18}"
        )
    return "\n".join(lines)


def main() -> None:
    scenarios = _build_scenarios()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=[*scenarios, "all"], default="passthrough")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--profile", type=Path, help="cProfile stats file (a directory with --scenario all)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--jsonl", type=Path, help="Append one result per run for repeated benchmarks")
    args = parser.parse_args()
    if args.requests < 1:
        parser.error("--requests must be positive")
    logging.disable(logging.CRITICAL)
    every = args.scenario == "all"
    results = []
    for name in list(scenarios) if every else [args.scenario]:
        profile = args.profile / f"{name}.prof" if args.profile and every else args.profile
        results.append(asyncio.run(_measure(name, scenarios[name], args.requests, profile)))
    output = json.dumps(results if every else results[0], indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    if args.jsonl:
        with args.jsonl.open("a", encoding="utf-8") as file:
            file.writelines(json.dumps(result) + "\n" for result in results)
    print(_ranking(results) if every else output, end="\n" if every else "")


if __name__ == "__main__":
    main()
