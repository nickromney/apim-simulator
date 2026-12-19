"""Emit the gateway's answers for calls that go beyond a plain proxied call.

Run from the repository root with ``uv run --extra dev python -m
scripts.golden_pipeline_extended --output /private/tmp/apim-pipeline-extended.json``.

`scripts/golden_pipeline_outputs.py` covers plain proxied calls. This corpus
adds the paths that answer without a backend or that read more configuration:
cache hits, CORS preflights, return-response and mock-response, rate limits,
quota bandwidth counting, subscription keys, named values with environment
overrides, a backend reached through the TLS client pool and the backend
transport check. Some steps edit the live configuration or the environment
between calls, so a cached plan that missed an edit shows up as a changed
answer. Each step records what the backend received, what the caller got, the
monitoring record and, for quota steps, the quota counters. Random identifiers
and clock readings are masked. ``--app-root`` loads the ``app`` package from
another source tree, so a frozen copy and the candidate can be compared in
separate processes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts.golden_pipeline_outputs import _backend_reply, _mask, _run_case

_SECONDS = re.compile(rb"\d+")
_HTTP_DATE = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT")
_ENV = "APIM_NAMED_VALUE_GREETING"


def _policies(inbound: str = "", outbound: str = "", backend: str = "<base />") -> str:
    return (
        f"<policies><inbound><base />{inbound}</inbound><backend>{backend}</backend>"
        f"<outbound><base />{outbound}</outbound><on-error><base /></on-error></policies>"
    )


_CACHE = _policies(
    '<cache-lookup vary-by-developer="false" vary-by-developer-groups="false">'
    "<vary-by-query-parameter>version</vary-by-query-parameter></cache-lookup>",
    '<cache-store duration="3600" />',
)
_CORS = _policies(
    "<cors><allowed-origins><origin>http://app.example.test</origin></allowed-origins>"
    '<allowed-methods preflight-result-max-age="300"><method>GET</method><method>POST</method></allowed-methods>'
    "<allowed-headers><header>content-type</header><header>x-custom</header></allowed-headers>"
    "<expose-headers><header>x-backend</header></expose-headers></cors>"
)
_RETURN = _policies(
    '<return-response><set-status code="201" reason="Made" />'
    '<set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>'
    '<set-header name="X-Two" exists-action="append"><value>a</value><value>b</value></set-header>'
    '<set-body>{"ok":true}</set-body></return-response>'
)
_MOCK = _policies('<mock-response status-code="200" content-type="application/json" />')
_RATE = _policies('<rate-limit calls="2" renewal-period="300" />')
_QUOTA = _policies('<quota calls="100" bandwidth="1000000" renewal-period="3600" />')
_QUOTA_BY_KEY = _policies(
    '<quota-by-key calls="100" bandwidth="1000000" renewal-period="3600" '
    'counter-key="@(context.Request.Headers.GetValueOrDefault(&quot;X-Client&quot;,&quot;anon&quot;))" />'
)
_TLS = _policies('<set-backend-service backend-id="pinned" />')
_IDENTITY = _policies(
    '<set-header name="X-Sub" exists-action="override"><value>@(context.Subscription == null ? "none" : '
    "context.Subscription.Id + &quot;/&quot; + context.Subscription.Name)</value></set-header>"
    '<set-header name="X-User" exists-action="override"><value>@(context.User == null ? "none" : '
    "context.User.Id + &quot;/&quot; + context.User.Email)</value></set-header>"
    '<set-header name="X-Product" exists-action="override"><value>@(context.Product == null ? "none" : '
    "context.Product.Id)</value></set-header>"
)
_NAMED = _policies(
    '<set-header name="X-Greeting" exists-action="override"><value>{{greeting}}</value></set-header>'
    '<include-fragment fragment-id="shared" />'
)


def _get(name: str, path: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "method": "GET", "path": path, **extra}


def _preflight(name: str, path: str, origin: bytes, method: bytes, headers: bytes = b"content-type") -> dict[str, Any]:
    return {
        "name": name,
        "method": "OPTIONS",
        "path": path,
        "headers": [
            (b"origin", origin),
            (b"access-control-request-method", method),
            (b"access-control-request-headers", headers),
        ],
    }


def _policy_steps() -> list[Any]:
    origin = [(b"origin", b"http://app.example.test")]
    return [
        _get("cache-miss", "/cache/item", query=b"version=1"),
        _get("cache-hit", "/cache/item", query=b"version=1"),
        _get("cache-other-key", "/cache/item", query=b"version=2"),
        _get("cache-hit-again", "/cache/item", query=b"version=1"),
        {"name": "cache-post-not-cached", "method": "POST", "path": "/cache/item", "query": b"version=1", "body": b"x"},
        _preflight("preflight-allowed", "/cors/item", b"http://app.example.test", b"POST"),
        _preflight("preflight-other-origin", "/cors/item", b"http://elsewhere.test", b"POST"),
        _preflight("preflight-method-refused", "/cors/item", b"http://app.example.test", b"DELETE"),
        _preflight("preflight-header-refused", "/cors/item", b"http://app.example.test", b"GET", b"x-nope"),
        _preflight("preflight-no-route", "/nowhere/item", b"http://app.example.test", b"GET"),
        _preflight("preflight-plain-route", "/api/item", b"http://app.example.test", b"GET"),
        {"name": "cors-simple", "method": "GET", "path": "/cors/item", "headers": origin},
        {
            "name": "cors-simple-other-origin",
            "method": "GET",
            "path": "/cors/item",
            "headers": [(b"origin", b"http://x.test")],
        },
        {"name": "options-not-preflight", "method": "OPTIONS", "path": "/cors/item", "headers": origin},
        {"name": "patch", "method": "PATCH", "path": "/api/item", "body": b"patched"},
        {"name": "options-plain", "method": "OPTIONS", "path": "/api/item"},
        {"name": "return-response", "method": "POST", "path": "/ret/item", "body": b"ignored"},
        {"name": "return-response-head", "method": "HEAD", "path": "/ret/item"},
        _get("mock-response", "/mock/item"),
        _get("rate-1", "/rl/item"),
        _get("rate-2", "/rl/item"),
        {**_get("rate-3-refused", "/rl/item"), "mask_seconds": True},
        {"name": "quota-post", "method": "POST", "path": "/quota/item", "body": b"0123456789", "quota": True},
        {**_get("quota-get", "/quota/item", headers=[(b"x-extra", b"v" * 40)]), "quota": True},
        {**_get("quota-by-key-a", "/qk/item", headers=[(b"x-client", b"a")]), "quota": True},
        {
            "name": "quota-by-key-a-post",
            "method": "POST",
            "path": "/qk/item",
            "body": b"abc",
            "quota": True,
            "headers": [(b"x-client", b"a")],
        },
        {**_get("quota-by-key-b", "/qk/item", headers=[(b"x-client", b"b")]), "quota": True},
        _get("tls-pool-backend", "/tls/item"),
        _get("tls-pool-backend-again", "/tls/item", query=b"q=1"),
        (
            "edit",
            "point the tls backend elsewhere",
            lambda cfg: setattr(cfg.backends["pinned"], "url", "https://other.test/x"),
        ),
        _get("tls-pool-backend-edited", "/tls/item"),
        ("edit", "refuse unverified backends", _deny_unverified),
        _get("governed-http-backend", "/api/item"),
        _get("governed-pool-backend", "/tls/item"),
        ("edit", "allow them again", lambda cfg: setattr(cfg.security_governance, "mode", "disabled")),
        _get("ungoverned-http-backend", "/api/item"),
    ]


def _deny_unverified(cfg: Any) -> None:
    cfg.security_governance.mode = "deny"
    cfg.security_governance.backend_certificate_verification = True


def _policy_config() -> Any:
    from app.config import BackendConfig, GatewayConfig, RouteConfig

    def route(name: str, xml: str | None) -> RouteConfig:
        return RouteConfig(
            name=name, path_prefix=f"/{name}", upstream_base_url="http://backend.test/" + name, policies_xml=xml
        )

    routes = [
        RouteConfig(name="plain", path_prefix="/api", upstream_base_url="http://backend.test"),
        route("cache", _CACHE),
        route("cors", _CORS),
        route("ret", _RETURN),
        route("mock", _MOCK),
        route("rl", _RATE),
        route("quota", _QUOTA),
        route("qk", _QUOTA_BY_KEY),
        route("tls", _TLS),
    ]
    backends = {"pinned": BackendConfig(url="https://pinned.test/base", verify_certificate_chain=False)}
    return GatewayConfig(allow_anonymous=True, routes=routes, backends=backends)


def _subscription_config() -> Any:
    from app.config import GatewayConfig

    def sub(identifier: str, key: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": identifier,
            "name": identifier.upper(),
            "keys": {"primary": key, "secondary": key + "-2"},
            **fields,
        }

    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "users": {"user-1": {"id": "user-1", "email": "one@example.test", "name": "One"}},
            "groups": {
                "g2": {"id": "g2", "name": "G2", "users": ["user-1"]},
                "g1": {"id": "g1", "name": "G1", "users": ["user-1"]},
            },
            "products": {
                "starter": {"name": "Starter", "require_subscription": True},
                "open": {"name": "Open", "require_subscription": False},
            },
            "apis": {
                "echo": {
                    "name": "Echo",
                    "path": "echo",
                    "upstream_base_url": "http://backend.test/echo",
                    "products": ["starter"],
                    "policies_xml": _IDENTITY,
                    "operations": {"get": {"name": "get", "method": "GET", "url_template": "/item"}},
                },
                "free": {
                    "name": "Free",
                    "path": "free",
                    "upstream_base_url": "http://backend.test/free",
                    "products": ["open"],
                    "subscription_required": False,
                    "policies_xml": _IDENTITY,
                    "operations": {"get": {"name": "get", "method": "GET", "url_template": "/item"}},
                },
            },
            "subscription": {
                "required": True,
                "keys": {"legacy-key": {"id": "legacy", "name": "Legacy", "products": ["starter"]}},
                "subscriptions": {
                    "one": sub("sub-one", "key-one", products=["starter"], created_by="portal:user-1"),
                    "two": sub("sub-two", "key-two", products=["starter"], state="suspended"),
                    "api": sub("sub-api", "key-api", scope="api", api_id="echo"),
                    "all": sub("sub-all", "key-all", all_apis=True, scope="all-apis"),
                    "free": sub("sub-free", "key-free", products=["open"]),
                },
            },
        }
    )


def _key(value: bytes) -> list[tuple[bytes, bytes]]:
    return [(b"ocp-apim-subscription-key", value)]


def _subscription_steps() -> list[Any]:
    return [
        _get("no-key", "/echo/item"),
        _get("primary-key", "/echo/item", headers=_key(b"key-one")),
        _get("secondary-key", "/echo/item", headers=_key(b"key-one-2")),
        _get("query-key", "/echo/item", query=b"subscription-key=key-one"),
        _get("wrong-key", "/echo/item", headers=_key(b"nope")),
        _get("empty-key", "/echo/item", headers=_key(b"")),
        _get("suspended-key", "/echo/item", headers=_key(b"key-two")),
        _get("api-scoped-key", "/echo/item", headers=_key(b"key-api")),
        _get("all-apis-key", "/echo/item", headers=_key(b"key-all")),
        _get("legacy-key", "/echo/item", headers=_key(b"legacy-key")),
        _get("open-product-no-key", "/free/item"),
        _get("open-product-key", "/free/item", headers=_key(b"key-free")),
        _get("open-product-wrong-key", "/free/item", headers=_key(b"nope")),
        _get("open-product-other-key", "/free/item", headers=_key(b"key-one")),
        _get("two-keys", "/echo/item", headers=_key(b"key-one") + _key(b"key-api")),
        ("edit", "suspend sub-one", lambda cfg: setattr(cfg.subscription.subscriptions["one"], "state", "suspended")),
        _get("primary-key-suspended", "/echo/item", headers=_key(b"key-one")),
        ("edit", "activate sub-two", lambda cfg: setattr(cfg.subscription.subscriptions["two"], "state", "active")),
        _get("reactivated-key", "/echo/item", headers=_key(b"key-two")),
        (
            "edit",
            "regenerate sub-two",
            lambda cfg: setattr(cfg.subscription.subscriptions["two"].keys, "primary", "key-new"),
        ),
        _get("old-key-after-regenerate", "/echo/item", headers=_key(b"key-two")),
        _get("new-key-after-regenerate", "/echo/item", headers=_key(b"key-new")),
        ("edit", "add sub-late", _add_subscription),
        _get("late-key", "/echo/item", headers=_key(b"key-late")),
        ("edit", "drop sub-late", lambda cfg: cfg.subscription.subscriptions.pop("late")),
        _get("dropped-key", "/echo/item", headers=_key(b"key-late")),
        ("edit", "move user-1 out of g1", lambda cfg: cfg.groups["g1"].users.clear()),
        _get("reactivated-key-after-group-edit", "/echo/item", headers=_key(b"key-two")),
        _preflight("preflight-with-query-key", "/echo/item", b"http://app.example.test", b"GET"),
    ]


def _add_subscription(cfg: Any) -> None:
    from app.config import Subscription

    cfg.subscription.subscriptions["late"] = Subscription.model_validate(
        {
            "id": "sub-late",
            "name": "LATE",
            "keys": {"primary": "key-late", "secondary": "key-late-2"},
            "products": ["starter"],
        }
    )


def _named_value_config() -> Any:
    from app.config import GatewayConfig, NamedValueConfig, RouteConfig

    route = RouteConfig(
        name="named", path_prefix="/named", upstream_base_url="http://backend.test", policies_xml=_NAMED
    )
    cfg = GatewayConfig(allow_anonymous=True, routes=[route])
    cfg.named_values["greeting"] = NamedValueConfig(value="hello")
    cfg.named_values["unused"] = NamedValueConfig(value="spare")
    cfg.policy_fragments["shared"] = (
        '<fragment><set-header name="X-Fragment" exists-action="override"><value>{{greeting}}-frag</value>'
        "</set-header></fragment>"
    )
    return cfg


def _set_env(name: str, value: str | None) -> Callable[[Any], None]:
    def edit(_cfg: Any) -> None:
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    return edit


def _named_value_steps() -> list[Any]:
    from app.config import NamedValueConfig

    return [
        _get("static", "/named/item"),
        _get("static-again", "/named/item"),
        ("edit", "set the env override", _set_env(_ENV, "from-env")),
        _get("env-override", "/named/item"),
        ("edit", "change the env override", _set_env(_ENV, "changed-env")),
        _get("env-override-changed", "/named/item"),
        ("edit", "unset the env override", _set_env(_ENV, None)),
        _get("env-unset", "/named/item"),
        ("edit", "override an unused value", _set_env("APIM_NAMED_VALUE_UNUSED", "x")),
        _get("unused-override", "/named/item"),
        ("edit", "unset it", _set_env("APIM_NAMED_VALUE_UNUSED", None)),
        ("edit", "edit the value in place", lambda cfg: setattr(cfg.named_values["greeting"], "value", "edited")),
        _get("edited-in-place", "/named/item"),
        (
            "edit",
            "replace the value",
            lambda cfg: cfg.named_values.__setitem__("greeting", NamedValueConfig(value="new")),
        ),
        _get("replaced", "/named/item"),
        ("edit", "add a fragment", lambda cfg: cfg.policy_fragments.__setitem__("extra", "<fragment />")),
        _get("fragment-added", "/named/item"),
        ("edit", "edit the shared fragment", _edit_fragment),
        _get("fragment-edited", "/named/item"),
        ("edit", "add a value named by display name", _display_named),
        ("edit", "point the policy at it", _policy_names_display),
        _get("display-name", "/named/item"),
        ("edit", "override it by identifier", _set_env("APIM_NAMED_VALUE_SHOWN_ID", "env-shown")),
        _get("display-name-env", "/named/item"),
        ("edit", "unset it", _set_env("APIM_NAMED_VALUE_SHOWN_ID", None)),
    ]


def _edit_fragment(cfg: Any) -> None:
    cfg.policy_fragments["shared"] = (
        '<fragment><set-header name="X-Fragment" exists-action="override"><value>second</value></set-header></fragment>'
    )


def _display_named(cfg: Any) -> None:
    from app.config import NamedValueConfig

    cfg.named_values["shown-id"] = NamedValueConfig(value="by-display", display_name="Shown")


def _policy_names_display(cfg: Any) -> None:
    cfg.routes[0].policies_xml = _NAMED.replace("{{greeting}}", "{{Shown}}")


def _corpora() -> dict[str, tuple[Callable[[], Any], Callable[[], list[Any]]]]:
    return {
        "policies": (_policy_config, _policy_steps),
        "subscriptions": (_subscription_config, _subscription_steps),
        "named-values": (_named_value_config, _named_value_steps),
    }


def _quota_counters(store: dict[str, Any]) -> list[Any]:
    rows = []
    for key in sorted(store):
        entry = store[key]
        if isinstance(entry, dict):
            rows.append([key, {name: entry[name] for name in ("count", "bandwidth") if name in entry}])
    return rows


async def _record_step(application: Any, step: dict[str, Any], seen: list[dict[str, Any]]) -> dict[str, Any]:
    before = len(seen)
    reply = await _run_case(application, step)
    if step.get("mask_seconds"):
        reply["headers"] = [
            [name, _SECONDS.sub(b"<n>", value) if name == b"retry-after" else value] for name, value in reply["headers"]
        ]
    store = application.state.monitoring_store
    record = dict(store.requests[-1]) if store.requests else {}
    for name in ("timestamp", "time", "duration_ms"):
        record.pop(name, None)
    entry: dict[str, Any] = {"backend": seen[before:], "reply": reply, "monitoring": record}
    if step.get("quota"):
        entry["quota"] = _quota_counters(application.state.quota_store)
    return entry


async def _collect() -> dict[str, Any]:
    import httpx

    from app.main import create_app

    output: dict[str, Any] = {}
    for corpus, (build, steps) in _corpora().items():
        seen: list[dict[str, Any]] = []

        def tls_transport(verify: Any = None, seen: list[dict[str, Any]] = seen, **_: Any) -> httpx.AsyncBaseTransport:
            return httpx.MockTransport(lambda r: _backend_reply(r, seen))

        cfg = build()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r, seen=seen: _backend_reply(r, seen))
        ) as backend:
            application = create_app(config=cfg, http_client=backend)
            async with application.router.lifespan_context(application):
                application.state.tls_client_pool.transport_factory = tls_transport
                index = 0
                for step in steps():
                    live = application.state.gateway_config
                    if isinstance(step, tuple):
                        step[2](live)
                        continue
                    index += 1
                    entry = await _record_step(application, step, seen)
                    output[f"{corpus}/{index:02d}-{step['name']}"] = entry
    for name in (_ENV, "APIM_NAMED_VALUE_UNUSED", "APIM_NAMED_VALUE_SHOWN_ID"):
        os.environ.pop(name, None)
    return _mask(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--app-root", help="Load the app package from this source tree")
    args = parser.parse_args()
    if args.app_root:
        root = str(Path(args.app_root).resolve())
        sys.path.insert(0, root)
        import app as app_package

        assert str(Path(app_package.__file__).resolve()).startswith(root), app_package.__file__
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(_collect())
    finally:
        logging.disable(logging.NOTSET)
    text = _HTTP_DATE.sub("<date>", json.dumps(result, indent=1, sort_keys=True))
    args.output.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
