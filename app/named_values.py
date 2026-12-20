from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import BackendConfig, GatewayConfig
from app.management_body import SECRET_MASK

NAMED_VALUE_PATTERN = re.compile(r"\{\{([^{}]+)\}\}")
ENV_NAME_PATTERN = re.compile(r"[^A-Za-z0-9]+")


@dataclass(frozen=True)
class ResolvedNamedValue:
    name: str
    value: str | None
    is_secret: bool
    source: str
    env_var_name: str


def named_value_env_var(name: str) -> str:
    normalized = ENV_NAME_PATTERN.sub("_", name.strip()).strip("_").upper()
    return f"APIM_NAMED_VALUE_{normalized}" if normalized else "APIM_NAMED_VALUE"


def _find_named_value(config: GatewayConfig, name: str):
    if name in config.named_values:
        return name, config.named_values[name]
    return next(
        ((identifier, entry) for identifier, entry in config.named_values.items() if entry.display_name == name),
        (name, None),
    )


def _vault_http_client(config: GatewayConfig, base: str):
    from app.certificate_security import tls_context
    from app.egress_security import EgressSyncTransport

    backend = BackendConfig(
        url=base,
        ca_file=os.getenv("APIM_LOCAL_VAULT_CA_FILE"),
        crl_file=os.getenv("APIM_LOCAL_VAULT_CRL_FILE"),
        client_certificate_file=os.getenv("APIM_LOCAL_VAULT_CLIENT_CERT_FILE"),
        client_certificate_key_file=os.getenv("APIM_LOCAL_VAULT_CLIENT_KEY_FILE"),
    )
    context = tls_context(backend)
    transport = EgressSyncTransport(httpx.HTTPTransport(verify=context), lambda: config)
    return httpx.Client(timeout=2, transport=transport, trust_env=False, follow_redirects=False)


def _vault_authorization(config: GatewayConfig, identity_client_id: str | None):
    resource = os.getenv("APIM_LOCAL_VAULT_RESOURCE")
    if config.workload_identity.mode == "demo":
        return "Bearer " + os.environ.get("APIM_LOCAL_VAULT_KEY", "")
    if not resource:
        raise ValueError("Signed local vault authentication requires an audience resource")
    from app.workload_identity import issue_workload_token

    return "Bearer " + issue_workload_token(config.workload_identity, resource, identity_client_id)


def _local_vault_value(
    secret_id: str, config: GatewayConfig, identity_client_id: str | None = None, *, value_limit: int = 4096
) -> str | None:
    base = os.environ.get("APIM_LOCAL_VAULT_BASE_URL", "").rstrip("/")
    if not base:
        return None
    parts, source = urlsplit(base), urlsplit(secret_id)
    if parts.scheme not in {"http", "https"} or not parts.hostname or source.scheme not in {"http", "https"}:
        raise ValueError("Invalid local vault URL mapping")
    if not re.fullmatch(r"/secrets/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?", source.path):
        raise ValueError("Invalid named value secret identifier path")
    authorization = _vault_authorization(config, identity_client_id)
    try:
        with _vault_http_client(config, base) as client:
            with client.stream("GET", base + source.path, headers={"Authorization": authorization}) as response:
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > max(32768, value_limit + 1024):
                        raise ValueError("Local vault response exceeds 32 KB")
        value = json.loads(data)["value"]
        if not isinstance(value, str) or not 1 <= len(value) <= value_limit:
            raise ValueError(f"Local vault secret must contain 1 to {value_limit} characters")
        return value
    except (httpx.HTTPError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Unable to resolve local vault secret") from exc


def rename_named_value_references(config: GatewayConfig, old: str, new: str) -> GatewayConfig:
    pattern = re.compile(r"\{\{\s*" + re.escape(old) + r"\s*\}\}")

    def rewrite(value):
        if isinstance(value, str):
            return pattern.sub("{{" + new + "}}", value)
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if isinstance(value, dict):
            return {key: rewrite(item) for key, item in value.items()}
        return value

    payload = config.model_dump(mode="json")
    for gateway_id, gateway in config.gateways.items():
        if gateway.access_token is not None:  # the dump holds its mask, which would be read back as the token
            payload["gateways"][gateway_id]["access_token"] = gateway.access_token.get_secret_value()
    return GatewayConfig.model_validate(
        {key: value if key == "named_values" else rewrite(value) for key, value in payload.items()}
    )


_request_resolutions: ContextVar[dict | None] = ContextVar("named_value_resolutions", default=None)


@contextmanager
def named_value_resolution_scope():
    token = _request_resolutions.set({})
    try:
        yield
    finally:
        _request_resolutions.reset(token)


def _resolve_named_value(config: GatewayConfig, name: str) -> ResolvedNamedValue | None:
    identifier, entry = _find_named_value(config, name)
    if entry is None:
        return None

    env_var_name = named_value_env_var(identifier)
    return _resolution(
        config,
        name,
        env_var_name,
        os.environ.get(env_var_name),
        entry.secret,
        entry.value,
        entry.value_from_key_vault,
    )


def _resolution(
    config: GatewayConfig,
    name: str,
    env_var_name: str,
    env_override: str | None,
    secret: bool,
    value: str | None,
    value_from_key_vault: Any,
) -> ResolvedNamedValue:
    """A named value's resolution from its fields and its override variable, as read at one moment."""
    if env_override is not None:
        return ResolvedNamedValue(
            name=name,
            value=env_override,
            is_secret=secret or value_from_key_vault is not None,
            source="env",
            env_var_name=env_var_name,
        )

    if value is not None:
        return ResolvedNamedValue(
            name=name,
            value=value,
            is_secret=secret,
            source="config",
            env_var_name=env_var_name,
        )

    return ResolvedNamedValue(
        name=name,
        value=_local_vault_value(value_from_key_vault.secret_id, config, value_from_key_vault.identity_client_id)
        if value_from_key_vault
        else None,
        is_secret=True,
        source="key_vault",
        env_var_name=env_var_name,
    )


class _DeferredResolution:
    """What `_resolve_named_value` would have returned for a value that cannot be secret, built on first read.

    `secret_named_value_map` reads every named value into the request's snapshot, so a later read in the
    same request sees the value as it was then. For a value that is neither secret nor Key Vault-backed
    the result is never a secret, so the map only has to keep that promise: it keeps the fields it would
    have read and one copy of the environment, and the resolution is built from them if anything asks.
    """

    __slots__ = ("config", "environ", "name", "secret", "value")

    def __init__(self, config: GatewayConfig, name: str, secret: bool, value: str | None, environ: dict) -> None:
        self.config = config
        self.name = name
        self.secret = secret
        self.value = value
        self.environ = environ

    def resolve(self) -> ResolvedNamedValue:
        env_var_name = named_value_env_var(self.name)
        return _resolution(
            self.config, self.name, env_var_name, self.environ.get(env_var_name), self.secret, self.value, None
        )


class NamedValueResolutionMiddleware:
    """Use one secret snapshot for execution, projection, and redaction."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        with named_value_resolution_scope():
            await self.app(scope, receive, send)


def resolve_named_value(config: GatewayConfig, name: str) -> ResolvedNamedValue | None:
    identifier, _ = _find_named_value(config, name)
    snapshot = _request_resolutions.get()
    key = (id(config), identifier)
    if snapshot is None:
        return _resolve_named_value(config, name)
    if key not in snapshot:
        snapshot[key] = (config, _resolve_named_value(config, name))
    resolved = snapshot[key][1]
    if type(resolved) is _DeferredResolution:
        resolved = resolved.resolve()
        snapshot[key] = (config, resolved)
    return resolved


def named_values_are_dynamic(config: GatewayConfig) -> bool:
    return any(
        entry.value_from_key_vault is not None or named_value_env_var(identifier) in os.environ
        for identifier, entry in config.named_values.items()
    )


@lru_cache(maxsize=2048)
def _reference_names(text: str) -> tuple[str, ...]:
    """Every `{{name}}` in the text, liquid regions included.

    The tree resolver substitutes inside liquid set-body too (it only leaves a
    reference alone when it names no value), so the dependency scan must not use
    `named_value_references`, which skips those regions for validation.
    """
    return tuple(match.group(1).strip() for match in NAMED_VALUE_PATTERN.finditer(text))


def texts_use_dynamic_named_value(texts: Iterable[str], config: GatewayConfig) -> bool:
    """Whether parsing these texts could resolve a value that changes between requests.

    A value is dynamic when it is Key Vault-backed or its env override is set
    now. The environment is read on every call so setting or unsetting it takes
    effect on the next request.
    """
    for text in texts:
        for name in _reference_names(text):
            identifier, entry = _find_named_value(config, name)
            if entry is not None and (
                entry.value_from_key_vault is not None or named_value_env_var(identifier) in os.environ
            ):
                return True
    return False


def resolve_named_values_in_text(text: str, config: GatewayConfig) -> str:
    def _replace(match: re.Match[str]) -> str:
        resolved = resolve_named_value(config, match.group(1).strip())
        if resolved is None or resolved.value is None:
            return match.group(0)
        return resolved.value

    return NAMED_VALUE_PATTERN.sub(_replace, text)


_LIQUID_BODY = re.compile(r"<set-body\b[^>]*\btemplate\s*=\s*[\"']liquid[\"'][^>]*>.*?</set-body>", re.S | re.I)


def named_value_references(text: str) -> list[str]:
    """The named values a policy document names, in order.

    A liquid set-body uses the same braces for its own variables, and a live
    service saves `{{body.text}}` there without looking for a named value.
    """
    return [match.group(1).strip() for match in NAMED_VALUE_PATTERN.finditer(_LIQUID_BODY.sub("", text))]


def validate_named_value_references(text: str, config: GatewayConfig) -> None:
    """Reject policy references that do not name a configured value."""
    missing = sorted({name for name in named_value_references(text) if _find_named_value(config, name)[1] is None})
    if missing:
        # Microsoft documents the reference syntax and deletion constraint, but
        # not the management API's exact missing-reference error text.
        names = ", ".join(missing)
        raise ValueError(f"unknown named value referenced by policy: {names}")


# Below this many named values, `secret_named_value_map` resolves each one: copying the environment for
# deferred resolutions costs about as much as resolving this many.
_DEFER_FROM = 32


def secret_named_value_map(config: GatewayConfig) -> dict[str, str]:
    """Each secret named value's current value, by identifier, in table order.

    Every value goes into the request's resolution snapshot, as `resolve_named_value` would put it. A value
    that is neither secret nor Key Vault-backed can never be in the map, whatever the environment says,
    so from _DEFER_FROM values up it is not resolved here: without a snapshot nothing is read, and with
    one a `_DeferredResolution` keeps what resolving it now would have read.
    """
    named = config.named_values
    defer = len(named) >= _DEFER_FROM
    snapshot = _request_resolutions.get()
    config_id = id(config)
    environ: dict[str, str] | None = None
    out: dict[str, str] = {}
    for name, entry in named.items():
        held = snapshot.get((config_id, name)) if defer and snapshot is not None else None
        if held is not None and type(held[1]) is _DeferredResolution:
            # Filed by an earlier call in this request, when the value could not be secret: its
            # resolution is not secret whatever the entry says now, so it is not in the map.
            continue
        if defer and held is None and _cannot_be_secret(entry):
            if snapshot is not None:
                if environ is None:
                    environ = dict(os.environ)
                deferred = _DeferredResolution(config, name, entry.secret, entry.value, environ)
                snapshot[(config_id, name)] = (config, deferred)
            continue
        resolved = resolve_named_value(config, name)
        if resolved is None or not resolved.is_secret or not resolved.value:
            continue
        out[name] = resolved.value
    return out


def _cannot_be_secret(entry: Any) -> bool:
    """No resolution of this entry can enter the secret map: the env and config sources take their secrecy
    from these two fields, and the Key Vault source without a Key Vault reference has no value."""
    return not (entry.secret or entry.value_from_key_vault is not None)


def _secret_values(config: GatewayConfig) -> tuple[str, ...]:
    """The secrets to replace, longest first: one that holds another is replaced whole, before the
    shorter one can take its place inside it and leave the rest in the clear."""
    return tuple(sorted(secret_named_value_map(config).values(), key=len, reverse=True))


def mask_secret_text(value: str, config: GatewayConfig) -> str:
    secrets = _secret_values(config)
    return _redact(value, secrets) if secrets else value


_ATOMS = frozenset({int, float, bool, type(None)})


_WHOLE = slice(None)
_SecretPatterns = tuple[
    tuple[str, ...], int, tuple[str, ...] | None, Callable[[str], Any], tuple[Callable[[str, str], str], ...]
]
_secret_patterns_held: _SecretPatterns | None = None


def _secret_patterns(secrets: tuple[str, ...]) -> _SecretPatterns:
    """What `_redact` needs for `secrets`: the shortest length, the lower-cased secrets when all are ASCII,
    one search for any of them in any letter case, and one substitution for each, in their order.

    Held for the tuple a walk passes down, by identity, so a walk compiles once. A secret can come back in
    another case than it was stored in: a host name is lower-cased before it is recorded, for one.
    """
    global _secret_patterns_held
    held = _secret_patterns_held
    if held is None or held[0] is not secrets:
        escaped = [re.escape(secret) for secret in secrets]
        held = _secret_patterns_held = (
            secrets,
            min(map(len, secrets), default=0),
            tuple(secret.lower() for secret in secrets) if all(secret.isascii() for secret in secrets) else None,
            re.compile("|".join(escaped), re.IGNORECASE).search,
            tuple(re.compile(one, re.IGNORECASE).sub for one in escaped),
        )
    return held


def _holds_secret(text: str, secrets: tuple[str, ...]) -> bool:
    """Whether `text` holds one of `secrets` in any letter case. `secrets` must not be empty.

    A text shorter than every secret cannot (a match in another case has the secret's length). An ASCII
    text is searched lower-cased for each lower-cased secret, which finds what the case-blind search finds
    and costs less; anything else goes to that search.
    """
    _, shortest, lowered, search, _ = _secret_patterns(secrets)
    if len(text) < shortest:
        return False
    if lowered is None or not text.isascii():
        return search(text) is not None
    folded = text.lower()
    for secret in lowered:
        if secret in folded:
            return True
    return False


def _redact(text: str, secrets: tuple[str, ...]) -> str:  # noqa: C901 - the walk's deepest frame: a helper would cost a nesting level
    """`text` with each secret replaced, whatever its letter case, one secret after another, longest first.

    Most texts hold no secret, so they are ruled out first, by the rule of `_holds_secret`, and returned as
    they are. That rule is written out here and the patterns are read where the walk's entry left them: this
    is the walk's deepest frame, and a call from it would take a level off the nesting a walk can reach.
    """
    if not secrets:
        return text
    held = _secret_patterns_held
    if held is None or held[0] is not secrets:  # another thread's walk came between; the entry had set it
        held = _secret_patterns(secrets)
    if len(text) >= held[1]:
        lowered = held[2]
        found = False
        if lowered is None or not text.isascii():
            found = held[3](text) is not None
        else:
            folded = text.lower()
            for secret in lowered:
                if secret in folded:
                    found = True
                    break
        if found:
            for substitute in held[4]:
                text = substitute(SECRET_MASK, text)
            return text
    # A str subclass (a str enum, say) leaves as a plain str, as it does when something is replaced.
    return text if type(text) is str else str.__getitem__(text, _WHOLE)


def _masked_copy(item: Any, secrets: tuple[str, ...]) -> Any:
    """A copy of `item` with each secret replaced, built from exact types by lookup and not by isinstance.

    A projection holds a few thousand plain nodes per hundred operations, and `isinstance` against four
    types for every one of them was most of a management listing. Anything that is not an exact str, dict,
    list or atom (bytes, a subclass, a tuple, a set) is sorted by `isinstance`, the original per-node rules.

    `_masked_dict` and `_masked_list` call each other directly, one Python frame for each level of nesting
    as the walk they replace had: a traced JObject can be nested nearly as deep as the recursion limit.
    """
    kind = type(item)
    if kind is str:
        return _redact(item, secrets) if secrets else item
    if kind in _ATOMS:
        return item
    return _masker(item)(item, secrets)


def _masker(item: Any) -> Callable[[Any, tuple[str, ...]], Any]:
    """Which of the three functions below copies `item`. It returns before that one is called, so adds no depth."""
    kind = type(item)
    if kind is dict or (kind is not list and isinstance(item, dict)):
        return _masked_dict
    if kind is list or isinstance(item, list):
        return _masked_list
    return _masked_leaf


def _masked_dict(item: dict[Any, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    copy: dict[str, Any] = {}
    for key, child in item.items():
        child_kind = type(child)
        if child_kind is str:
            if secrets:
                child = _redact(child, secrets)
        elif child_kind not in _ATOMS:
            child = _masker(child)(child, secrets)
        copy[key if type(key) is str else str(key)] = child
    return copy


def _masked_list(item: list[Any], secrets: tuple[str, ...]) -> list[Any]:
    out: list[Any] = []
    for child in item:
        child_kind = type(child)
        if child_kind is str:
            if secrets:
                child = _redact(child, secrets)
        elif child_kind not in _ATOMS:
            child = _masker(child)(child, secrets)
        out.append(child)
    return out


def _masked_leaf(item: Any, secrets: tuple[str, ...]) -> Any:
    """A value that holds no children: a str subclass or bytes is redacted, anything else is returned as it is."""
    if isinstance(item, str):
        return _redact(item, secrets)
    if isinstance(item, bytes):
        return _redact(item.decode("utf-8", errors="replace"), secrets)
    return item


# What the walk of the secrets last given has made of each key, with the tuple it was given. A walk passes
# one tuple to every dict in it, so a dict finds the table by identity and a key that came before (a field
# name, mostly) is answered by one lookup. It is bounded and is rebuilt for the next walk.
_KEY_MEMO_LIMIT = 4096


_SCAN_KEYS_FROM = 24
_key_memo_held: tuple[tuple[str, ...], dict[str, str]] | None = None


def _key_memo(secrets: tuple[str, ...]) -> tuple[tuple[str, ...], dict[str, str]]:
    """The memo for this walk's secrets."""
    global _key_memo_held
    held = _key_memo_held
    if held is None or held[0] is not secrets:
        held = _key_memo_held = (secrets, {})
    return held


def _keyed_copy(item: Any, secrets: tuple[str, ...]) -> Any:
    """`_masked_copy` that also redacts dict keys. One frame for each level, as `_masked_copy` has."""
    kind = type(item)
    if kind is str:
        return _redact(item, secrets) if secrets else item
    if kind in _ATOMS:
        return item
    return _keyed_masker(item)(item, secrets)


def _keyed_masker(item: Any) -> Callable[[Any, tuple[str, ...]], Any]:
    kind = type(item)
    if kind is dict or (kind is not list and isinstance(item, dict)):
        return _keyed_dict
    if kind is list or isinstance(item, list):
        return _keyed_list
    return _masked_leaf


def _keyed_dict(item: dict[Any, Any], secrets: tuple[str, ...]) -> dict[str, Any]:  # noqa: C901 - the walk's hot loop, kept inline
    """`_masked_dict` that also redacts each key, as each value is.

    Two keys that are the same once redacted (or once made str) are one entry in the copy: it sits where the
    first of them did and holds the value of the last, which is what assigning to a dict twice does. A name
    built from a secret therefore never shows it, and what hid it also hides which of two secrets it was.
    """
    copy: dict[str, Any] = {}
    memo: dict[str, str] | None = None
    if secrets:
        _, memo = _key_memo(secrets)
        if len(item) > _SCAN_KEYS_FROM and type(item) is dict:
            # A big dict is mostly keys that came up once, so one scan of them all beats a lookup for each.
            # Only an exact dict: a subclass may iterate something other than the keys `items()` gives.
            try:
                if not _holds_secret("\n".join(item.keys()), secrets):
                    memo = None  # no key holds a secret: an exact str key is copied as it is
            except TypeError:  # a key that is not a str
                pass
    for key, child in item.items():
        child_kind = type(child)
        if child_kind is str:
            if secrets:
                child = _redact(child, secrets)
        elif child_kind not in _ATOMS:
            child = _keyed_masker(child)(child, secrets)
        if type(key) is str:
            if memo is not None:
                masked_key = memo.get(key)
                if masked_key is None:
                    masked_key = _redact(key, secrets)
                    if len(memo) < _KEY_MEMO_LIMIT:
                        memo[key] = masked_key
                key = masked_key
        else:  # not memoised: 1, True and 1.0 are one key to a dict and three different texts
            key = str(key)
            if secrets:
                key = _redact(key, secrets)
        copy[key] = child
    return copy


def _keyed_list(item: list[Any], secrets: tuple[str, ...]) -> list[Any]:
    out: list[Any] = []
    for child in item:
        child_kind = type(child)
        if child_kind is str:
            if secrets:
                child = _redact(child, secrets)
        elif child_kind not in _ATOMS:
            child = _keyed_masker(child)(child, secrets)
        out.append(child)
    return out


def mask_secret_data(value: Any, config: GatewayConfig, *, keys: bool = False) -> Any:
    """`value` with each secret replaced in its strings, and with `keys` in its dict keys as well.

    Keys are left alone by default: a projection's keys are the names of model fields, which are written
    back by a PUT, and a name that happened to hold a secret's text would be renamed. Ask for them only
    where keys are data (a path, a header, a dimension name) and the answer is not written back.
    """
    copy = _keyed_copy if keys else _masked_copy
    secrets = _secret_values(config)
    _secret_patterns(secrets)  # compiled here, at the top, and not from the walk's deepest frame
    return copy(value, secrets)


def mask_each(payloads: Iterable[Any], config: GatewayConfig, *, keys: bool = False) -> list[Any]:
    """`[mask_secret_data(payload, config) for payload in payloads]` with one read of the secrets.

    `payloads` is consumed lazily and the secrets are read after the first payload exists, which is when
    the first `mask_secret_data` call would have read them. An empty iterable reads none.
    """
    copy = _keyed_copy if keys else _masked_copy
    out: list[Any] = []
    secrets: tuple[str, ...] | None = None
    for payload in payloads:
        if secrets is None:
            secrets = _secret_values(config)
        _secret_patterns(secrets)  # again for each payload: another walk may have run in between
        out.append(copy(payload, secrets))
    return out
