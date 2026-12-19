"""`secret_named_value_map` defers the values that cannot be secret and still keeps the snapshot's promise.

Inside a request, every value the map reads goes into the resolution snapshot, so a later read in the
same request sees the value as it was when the map ran. The map now resolves only values that are
secret or Key Vault-backed and leaves a deferred record for the rest. Each case compares the map and
every later read with a copy of the eager code it replaced, while the environment and the entries are
edited between the map and the reads.
"""

from __future__ import annotations

import os
import random

import pytest

import app.named_values as named_values
from app.config import GatewayConfig, KeyVaultNamedValueConfig, NamedValueConfig
from app.named_values import (
    ResolvedNamedValue,
    named_value_env_var,
    named_value_resolution_scope,
    resolve_named_value,
    secret_named_value_map,
)


def _reference_resolve_uncached(config: GatewayConfig, name: str) -> ResolvedNamedValue | None:
    """`_resolve_named_value` as it was before the deferral (6bf2f7b)."""
    identifier, entry = named_values._find_named_value(config, name)
    if entry is None:
        return None
    env_var_name = named_value_env_var(identifier)
    env_override = os.environ.get(env_var_name)
    if env_override is not None:
        return ResolvedNamedValue(
            name=name,
            value=env_override,
            is_secret=entry.secret or entry.value_from_key_vault is not None,
            source="env",
            env_var_name=env_var_name,
        )
    if entry.value is not None:
        return ResolvedNamedValue(
            name=name, value=entry.value, is_secret=entry.secret, source="config", env_var_name=env_var_name
        )
    return ResolvedNamedValue(
        name=name,
        value=named_values._local_vault_value(
            entry.value_from_key_vault.secret_id, config, entry.value_from_key_vault.identity_client_id
        )
        if entry.value_from_key_vault
        else None,
        is_secret=True,
        source="key_vault",
        env_var_name=env_var_name,
    )


def _reference_resolve(config: GatewayConfig, name: str, snapshot: dict) -> ResolvedNamedValue | None:
    identifier, _ = named_values._find_named_value(config, name)
    key = (id(config), identifier)
    if key not in snapshot:
        snapshot[key] = (config, _reference_resolve_uncached(config, name))
    return snapshot[key][1]


def _reference_map(config: GatewayConfig, snapshot: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in config.named_values:
        resolved = _reference_resolve(config, name, snapshot)
        if resolved is None or not resolved.is_secret or not resolved.value:
            continue
        out[name] = resolved.value
    return out


def _entry(rng: random.Random, n: int) -> NamedValueConfig:
    kind = rng.randrange(5)
    if kind == 0:
        return NamedValueConfig(display_name=f"dn-{n}", value=f"secret-{n}", secret=True)
    if kind == 1:
        # Key Vault-backed; with no local vault configured its value resolves to None unless overridden.
        vault = KeyVaultNamedValueConfig(secret_id=f"https://vault.test/secrets/s{n}")
        return NamedValueConfig(display_name=f"dn-{n}", value_from_key_vault=vault)
    if kind == 2:
        return NamedValueConfig(display_name=f"dn-{n}", value=None)
    return NamedValueConfig(display_name=f"dn-{n}", value=f"plain-{n}")


def _edit(rng: random.Random, config: GatewayConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    identifier = rng.choice(list(config.named_values))
    entry = config.named_values[identifier]
    choice = rng.randrange(6)
    if choice == 0:
        monkeypatch.setenv(named_value_env_var(identifier), f"env-{rng.random()}")
    elif choice == 1:
        monkeypatch.delenv(named_value_env_var(identifier), raising=False)
    elif choice == 2:
        entry.value = rng.choice([None, f"edited-{rng.random()}"])
    elif choice == 3:
        entry.secret = not entry.secret
    elif choice == 4:
        config.named_values[identifier] = _entry(rng, rng.randrange(1000))
    else:
        entry.value_from_key_vault = None


@pytest.mark.parametrize("seed", range(30))
def test_the_map_and_every_later_read_match_the_eager_code(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIM_LOCAL_VAULT_BASE_URL", raising=False)
    rng = random.Random(seed)
    size = rng.randrange(named_values._DEFER_FROM, named_values._DEFER_FROM + 40)
    config = GatewayConfig(named_values={f"nv-{n}": _entry(rng, n) for n in range(size)})
    for identifier in rng.sample(list(config.named_values), 5):
        monkeypatch.setenv(named_value_env_var(identifier), f"start-{identifier}")
    for _round in range(6):
        reference_snapshot: dict = {}
        with named_value_resolution_scope():
            # A read before the map is in both snapshots already.
            early = rng.choice(list(config.named_values))
            assert resolve_named_value(config, early) == _reference_resolve(config, early, reference_snapshot)
            assert secret_named_value_map(config) == _reference_map(config, reference_snapshot)
            for _ in range(rng.randrange(1, 6)):
                _edit(rng, config, monkeypatch)
            assert secret_named_value_map(config) == _reference_map(config, reference_snapshot)
            for identifier in list(config.named_values):
                name = rng.choice([identifier, f"dn-{identifier.removeprefix('nv-')}"])
                assert resolve_named_value(config, name) == _reference_resolve(config, name, reference_snapshot), name
        _edit(rng, config, monkeypatch)


def test_without_a_snapshot_the_map_matches_and_reads_no_value_that_cannot_be_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(7)
    config = GatewayConfig(named_values={f"nv-{n}": _entry(rng, n) for n in range(60)})
    monkeypatch.setenv(named_value_env_var("nv-3"), "override")
    assert secret_named_value_map(config) == _reference_map(config, {})
    resolved: list[str] = []
    original = named_values._resolve_named_value

    def recording(cfg, name):  # noqa: ANN001, ANN202
        resolved.append(name)
        return original(cfg, name)

    monkeypatch.setattr(named_values, "_resolve_named_value", recording)
    secret_named_value_map(config)
    capable = [key for key, entry in config.named_values.items() if entry.secret or entry.value_from_key_vault]
    assert resolved == capable


def test_a_small_table_resolves_every_value_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    config = GatewayConfig(named_values={f"nv-{n}": {"value": f"v{n}"} for n in range(named_values._DEFER_FROM - 1)})
    with named_value_resolution_scope():
        secret_named_value_map(config)
        snapshot = named_values._request_resolutions.get()
        assert snapshot is not None
        assert all(type(item[1]) is ResolvedNamedValue for item in snapshot.values())


def test_repeated_maps_in_one_request_match_the_eager_code_and_leave_deferred_values_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(11)
    config = GatewayConfig(named_values={f"nv-{n}": _entry(rng, n) for n in range(60)})
    plain = [key for key, entry in config.named_values.items() if not (entry.secret or entry.value_from_key_vault)]
    resolved: list[str] = []
    original = named_values._resolve_named_value
    original_deferred = named_values._DeferredResolution.resolve

    def recording(cfg, name):  # noqa: ANN001, ANN202
        resolved.append(name)
        return original(cfg, name)

    def recording_deferred(self):  # noqa: ANN001, ANN202
        resolved.append(self.name)
        return original_deferred(self)

    reference_snapshot: dict = {}
    with named_value_resolution_scope():
        assert secret_named_value_map(config) == _reference_map(config, reference_snapshot)
        # The value becomes secret and overridden mid-request; the snapshot still holds it as it was.
        config.named_values[plain[0]].secret = True
        monkeypatch.setenv(named_value_env_var(plain[0]), "now-secret")
        monkeypatch.setattr(named_values, "_resolve_named_value", recording)
        monkeypatch.setattr(named_values._DeferredResolution, "resolve", recording_deferred)
        for _ in range(4):
            assert secret_named_value_map(config) == _reference_map(config, reference_snapshot)
        assert not set(resolved) & set(plain)
        assert resolve_named_value(config, plain[0]) == _reference_resolve(config, plain[0], reference_snapshot)
