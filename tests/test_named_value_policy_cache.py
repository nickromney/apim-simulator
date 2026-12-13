"""A dynamic named value reparses only the policy documents that can see it.

`APIM_NAMED_VALUE_<NAME>` overrides and Key Vault-backed values change between
requests, so a document that references one must be parsed again each time. A
document that references none must keep using the parse cache: one unused
override used to force every request to reparse its whole policy stack.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
import pytest

import app.request_pipeline as request_pipeline
from app.config import GatewayConfig, KeyVaultNamedValueConfig, NamedValueConfig, RouteConfig
from app.main import create_app
from app.named_values import named_value_env_var, texts_use_dynamic_named_value


def _sync(test):
    """Run an async test body to completion; the suite drives coroutines with asyncio.run."""

    @functools.wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


HEADER = '<set-header name="X-Named" exists-action="override"><value>{{%s}}</value></set-header>'


def _policy(reference: str = "", extra: str = "") -> str:
    inbound = (HEADER % reference if reference else "") + extra
    return f"<policies><inbound><base />{inbound}</inbound><backend><base /></backend></policies>"


def _config(policy: str, named_values: dict[str, NamedValueConfig], fragments: dict[str, str] | None = None):
    return GatewayConfig(
        allow_anonymous=True,
        named_values=named_values,
        policy_fragments=fragments or {},
        routes=[RouteConfig(name="r", path_prefix="/r", upstream_base_url="http://backend.test", policies_xml=policy)],
    )


class _Gateway:
    def __init__(self, app, client: httpx.AsyncClient, seen: list[httpx.Request], parses: list[str]) -> None:
        self.app, self.client, self.seen, self.parses = app, client, seen, parses

    async def call(self) -> str | None:
        response = await self.client.get("/r/x")
        assert response.status_code == 200, response.text
        return self.seen[-1].headers.get("x-named")


@asynccontextmanager
async def _gateway(cfg: GatewayConfig, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Gateway]:
    seen: list[httpx.Request] = []
    parses: list[str] = []
    real_parse = request_pipeline.parse_policies_xml

    def counting_parse(xml: str, **kwargs):
        parses.append(xml)
        return real_parse(xml, **kwargs)

    monkeypatch.setattr(request_pipeline, "parse_policies_xml", counting_parse)

    def backend(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as upstream:
        app = create_app(config=cfg, http_client=upstream)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
            ) as client:
                yield _Gateway(app, client, seen, parses)


async def _parses_over(gateway: _Gateway, requests: int = 5) -> tuple[int, str | None]:
    await gateway.call()
    before = len(gateway.parses)
    last = None
    for _ in range(requests):
        last = await gateway.call()
    return len(gateway.parses) - before, last


@_sync
async def test_an_unused_env_override_does_not_force_reparsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(named_value_env_var("unused"), "from-env")
    cfg = _config(
        _policy("used"), {"used": NamedValueConfig(value="one"), "unused": NamedValueConfig(value="unused-config")}
    )
    async with _gateway(cfg, monkeypatch) as gateway:
        reparsed, value = await _parses_over(gateway)
    assert reparsed == 0
    assert value == "one"


@_sync
async def test_a_directly_referenced_override_is_seen_on_the_next_request_and_reparsed(monkeypatch) -> None:
    cfg = _config(_policy("token"), {"token": NamedValueConfig(value="config")})
    monkeypatch.setenv(named_value_env_var("token"), "env-1")
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "env-1"
        monkeypatch.setenv(named_value_env_var("token"), "env-2")
        assert await gateway.call() == "env-2"
        reparsed, _ = await _parses_over(gateway, 4)
    assert reparsed >= 4


@_sync
async def test_a_reference_only_inside_a_fragment_is_seen_on_the_next_request(monkeypatch) -> None:
    fragments = {"frag": "<fragment>" + HEADER % "token" + "</fragment>"}
    cfg = _config(
        _policy(extra='<include-fragment fragment-id="frag" />'), {"token": NamedValueConfig(value="config")}, fragments
    )
    monkeypatch.setenv(named_value_env_var("token"), "env-1")
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "env-1"
        monkeypatch.setenv(named_value_env_var("token"), "env-2")
        assert await gateway.call() == "env-2"
        reparsed, _ = await _parses_over(gateway, 4)
    assert reparsed >= 4


@_sync
async def test_a_fragment_that_the_policy_never_includes_still_counts(monkeypatch) -> None:
    """Parsing resolves every fragment, not just the included ones, so it depends on all of them."""
    fragments = {"unused-frag": "<fragment>" + HEADER % "token" + "</fragment>"}
    cfg = _config(
        _policy("other"), {"token": NamedValueConfig(value="c"), "other": NamedValueConfig(value="o")}, fragments
    )
    monkeypatch.setenv(named_value_env_var("token"), "env")
    async with _gateway(cfg, monkeypatch) as gateway:
        reparsed, _ = await _parses_over(gateway, 3)
    assert reparsed >= 3


@_sync
async def test_a_fragment_id_that_is_a_named_value_reference_is_dynamic(monkeypatch) -> None:
    fragments = {
        "first": "<fragment>" + HEADER % "other" + "</fragment>",
        "second": '<fragment><set-header name="X-Named" exists-action="override"><value>2</value></set-header></fragment>',
    }
    cfg = _config(
        _policy(extra='<include-fragment fragment-id="{{which}}" />'),
        {"which": NamedValueConfig(value="first"), "other": NamedValueConfig(value="o")},
        fragments,
    )
    monkeypatch.setenv(named_value_env_var("which"), "second")
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "2"
        monkeypatch.setenv(named_value_env_var("which"), "first")
        assert await gateway.call() == "o"


@_sync
async def test_a_reference_by_display_name_is_seen_on_the_next_request(monkeypatch) -> None:
    cfg = _config(_policy("Display Name"), {"ident": NamedValueConfig(display_name="Display Name", value="config")})
    monkeypatch.setenv(named_value_env_var("ident"), "env-1")
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "env-1"
        monkeypatch.setenv(named_value_env_var("ident"), "env-2")
        assert await gateway.call() == "env-2"
        reparsed, _ = await _parses_over(gateway, 3)
    assert reparsed >= 3


@_sync
async def test_an_override_set_after_the_document_was_cached_applies_and_removing_it_restores(monkeypatch) -> None:
    cfg = _config(_policy("token"), {"token": NamedValueConfig(value="config")})
    monkeypatch.delenv(named_value_env_var("token"), raising=False)
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "config"
        reparsed, _ = await _parses_over(gateway, 3)
        assert reparsed == 0  # cached while nothing is dynamic
        monkeypatch.setenv(named_value_env_var("token"), "env")
        assert await gateway.call() == "env"
        monkeypatch.delenv(named_value_env_var("token"))
        assert await gateway.call() == "config"
        reparsed, _ = await _parses_over(gateway, 3)
        assert reparsed == 0


def _fake_vault(monkeypatch: pytest.MonkeyPatch, secret: Callable[[], str]) -> list[httpx.Request]:
    fetched: list[httpx.Request] = []
    original_client = httpx.Client

    def vault(request: httpx.Request) -> httpx.Response:
        fetched.append(request)
        return httpx.Response(200, json={"value": secret()})

    monkeypatch.setenv("APIM_LOCAL_VAULT_BASE_URL", "http://local-vault")
    monkeypatch.setenv("APIM_LOCAL_VAULT_KEY", "read-key")
    monkeypatch.setattr(
        "app.named_values.httpx.Client",
        lambda **kwargs: original_client(**{**kwargs, "transport": httpx.MockTransport(vault)}),
    )
    return fetched


def _vault_value() -> NamedValueConfig:
    return NamedValueConfig(
        value_from_key_vault=KeyVaultNamedValueConfig(secret_id="https://vault.example.test/secrets/demo")
    )


@_sync
async def test_an_unreferenced_key_vault_value_does_not_force_reparsing(monkeypatch) -> None:
    fetched = _fake_vault(monkeypatch, lambda: "secret")
    cfg = _config(_policy("plain"), {"plain": NamedValueConfig(value="one"), "vault": _vault_value()})
    cfg.workload_identity.mode = "demo"
    async with _gateway(cfg, monkeypatch) as gateway:
        reparsed, value = await _parses_over(gateway)
    assert reparsed == 0
    assert value == "one"
    assert fetched == []


@_sync
async def test_a_referenced_key_vault_value_is_fetched_and_reparsed_every_request(monkeypatch) -> None:
    current = ["first"]
    fetched = _fake_vault(monkeypatch, lambda: current[0])
    cfg = _config(_policy("vault"), {"vault": _vault_value()})
    cfg.workload_identity.mode = "demo"
    async with _gateway(cfg, monkeypatch) as gateway:
        assert await gateway.call() == "first"
        current[0] = "rotated"
        assert await gateway.call() == "rotated"
        reparsed, _ = await _parses_over(gateway, 3)
    assert reparsed >= 3
    assert fetched


@_sync
async def test_an_unknown_named_value_fails_the_same_way_with_or_without_a_dynamic_value(monkeypatch) -> None:
    async def outcome(env: bool) -> str:
        if env:
            monkeypatch.setenv(named_value_env_var("unused"), "x")
        else:
            monkeypatch.delenv(named_value_env_var("unused"), raising=False)
        # Config loading rejects an unknown reference, so remove the value once it is serving.
        cfg = _config(
            _policy("missing"), {"unused": NamedValueConfig(value="u"), "missing": NamedValueConfig(value="m")}
        )
        async with _gateway(cfg, monkeypatch) as gateway:
            del gateway.app.state.gateway_config.named_values["missing"]
            try:
                response = await gateway.client.get("/r/x")
            except ValueError as exc:
                return f"ValueError: {exc}"
            return f"{response.status_code} {response.text}"

    plain, with_env = await outcome(False), await outcome(True)
    assert plain == with_env
    assert "unknown named value referenced by policy: missing" in plain


# --- the dependency helper ---------------------------------------------------


def test_liquid_set_body_braces_are_scanned_because_the_tree_resolver_substitutes_there(monkeypatch) -> None:
    """named_value_references skips liquid regions; resolve_named_values_in_text does not, so the scan must not."""
    cfg = GatewayConfig(named_values={"token": NamedValueConfig(value="c")})
    monkeypatch.setenv(named_value_env_var("token"), "e")
    liquid = '<set-body template="liquid">{{token}}</set-body>'
    assert texts_use_dynamic_named_value([liquid], cfg)


def test_helper_ignores_text_without_dynamic_references(monkeypatch) -> None:
    cfg = GatewayConfig(
        named_values={"a": NamedValueConfig(value="1"), "env": NamedValueConfig(value="2"), "kv": _vault_value()}
    )
    monkeypatch.setenv(named_value_env_var("env"), "x")
    assert not texts_use_dynamic_named_value(["no references", "{{a}}", "{{ unknown }}", "{{body.text}}"], cfg)
    assert texts_use_dynamic_named_value(["{{a}}", "{{ env }}"], cfg)
    assert texts_use_dynamic_named_value(["{{kv}}"], cfg)
