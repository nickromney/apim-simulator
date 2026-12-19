"""The request path's check for changeable named values gives named_values_are_dynamic's answer.

`_named_values_are_dynamic` keeps each set of identifiers' override variable
names, and still reads the entries and the environment on every call.
"""

import os
import random

import pytest

from app import request_pipeline
from app.config import GatewayConfig, KeyVaultNamedValueConfig, NamedValueConfig
from app.named_values import named_value_env_var, named_values_are_dynamic

PREFIX = "APIM_NAMED_VALUE_"


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in [name for name in os.environ if name.startswith("APIM_NAMED_VALUE")]:
        monkeypatch.delenv(name)
    yield
    for name in [name for name in os.environ if name.startswith("APIM_NAMED_VALUE")]:
        os.environ.pop(name)


def _identifier(rng: random.Random) -> str:
    return rng.choice(["greeting", "Greeting", "my-value", "my value", "my_value", "x", "café", "-edge-", "a.b"]) + str(
        rng.randint(0, 40)
    )


def _config(rng: random.Random, size: int) -> GatewayConfig:
    cfg = GatewayConfig()
    for _ in range(size):
        vault = KeyVaultNamedValueConfig(secret_id="https://vault.test/secrets/s") if rng.random() < 0.02 else None
        cfg.named_values[_identifier(rng)] = NamedValueConfig(value="v", value_from_key_vault=vault)
    return cfg


def _shuffle_environment(rng: random.Random, cfg: GatewayConfig) -> None:
    for name in [name for name in os.environ if name.startswith("APIM_NAMED_VALUE")]:
        os.environ.pop(name)
    identifiers = list(cfg.named_values)
    if identifiers and rng.random() < 0.3:
        os.environ[named_value_env_var(rng.choice(identifiers))] = "set"
    if rng.random() < 0.3:
        os.environ[PREFIX + "UNRELATED" + str(rng.randint(0, 5))] = "set"


def test_matches_named_values_are_dynamic_on_random_configs_and_environments() -> None:
    rng = random.Random(1219)
    answers = {True: 0, False: 0}
    for _ in range(3000):
        cfg = _config(rng, rng.choice([0, 1, 3, 15, 16, 17, 40, 200]))
        for _ in range(3):
            _shuffle_environment(rng, cfg)
            expected = named_values_are_dynamic(cfg)
            assert request_pipeline._named_values_are_dynamic(cfg) == expected
            answers[expected] += 1
            if cfg.named_values and rng.random() < 0.3:
                # Live edits between calls: a new value, a vault reference, a removal.
                identifier = rng.choice(list(cfg.named_values))
                action = rng.choice(["add", "vault", "unvault", "remove"])
                if action == "add":
                    cfg.named_values[_identifier(rng)] = NamedValueConfig(value="new")
                elif action == "vault":
                    cfg.named_values[identifier].value_from_key_vault = KeyVaultNamedValueConfig(secret_id="s")
                elif action == "unvault":
                    cfg.named_values[identifier].value_from_key_vault = None
                else:
                    del cfg.named_values[identifier]
                assert request_pipeline._named_values_are_dynamic(cfg) == named_values_are_dynamic(cfg)
    assert answers[True] > 1000 and answers[False] > 1000, answers


@pytest.mark.parametrize("size", [3, 40])
def test_setting_and_unsetting_a_variable_counts_on_the_next_call(size: int) -> None:
    cfg = GatewayConfig(named_values={f"value-{index}": NamedValueConfig(value="v") for index in range(size)})
    variable = named_value_env_var("value-1")
    assert request_pipeline._named_values_are_dynamic(cfg) is False
    os.environ[variable] = "override"
    assert request_pipeline._named_values_are_dynamic(cfg) is True
    os.environ.pop(variable)
    assert request_pipeline._named_values_are_dynamic(cfg) is False
    cfg.named_values["value-1"].value_from_key_vault = KeyVaultNamedValueConfig(secret_id="s")
    assert request_pipeline._named_values_are_dynamic(cfg) is True


def test_names_are_kept_for_a_bounded_number_of_identifier_sets() -> None:
    request_pipeline._named_value_env_names.cache_clear()
    for index in range(100):
        cfg = GatewayConfig(named_values={f"value-{index}-{n}": NamedValueConfig(value="v") for n in range(3)})
        request_pipeline._named_values_are_dynamic(cfg)
    assert request_pipeline._named_value_env_names.cache_info().currsize == 16
