"""The masking walk and the once-per-listing secret read give what the per-node, per-item code gave.

`mask_secret_data` replaces every named-value secret in the strings of a payload. It was a recursive walk
that asked `isinstance` four times for each node and recomputed the secrets for each item of a listing. The
reference below is that code, kept verbatim; a masking regression is a secrets leak, so each comparison is
on structure, container types and key types as well as on text, and a secret is planted in every kind of
place a payload can hold a string.
"""

from __future__ import annotations

import collections
import enum
import random
from typing import Any

import pytest
from fastapi.testclient import TestClient
from management_auth import OPERATOR

import app.management_api as management_api
import app.named_values as named_values
from app.config import GatewayConfig
from app.main import create_app
from app.management_body import SECRET_MASK


def _reference(value: Any, secrets: dict[str, str]) -> Any:
    def redact(text: str) -> str:
        for secret in secrets.values():
            text = text.replace(secret, SECRET_MASK)
        return text

    def walk(item):
        if isinstance(item, str):
            return redact(item)
        if isinstance(item, bytes):
            return redact(item.decode("utf-8", errors="replace"))
        if isinstance(item, dict):
            return {redact(str(key)): walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        return item

    return walk(value)


class Colour(enum.StrEnum):
    RED = "red-S1"


class LoudStr(str):
    pass


class NameList(list):
    pass


def _cfg(*values: str) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "named_values": {
                **{f"s{i}": {"value": value, "secret": True} for i, value in enumerate(values)},
                "plain": {"value": "visible"},
                "empty": {"value": "", "secret": True},
            }
        }
    )


def _same(left: Any, right: Any) -> bool:
    """Equal, with the same type at every node and for every key, and the same object for a leaf str."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return (
            list(left) == list(right)
            and list(map(type, left)) == list(map(type, right))
            and all(_same(left[key], right[key]) for key in left)
        )
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right, strict=True))
    return left == right


LEAVES = [
    "plain",
    "has S1 inside",
    "S1S1",
    "S2",
    "xS2y",
    "ab",
    "b",
    "a.b",
    "",
    "***",
    "S1 and S2",
    "unicode ✓ S1 é",
    0,
    7,
    -1,
    2.5,
    float("inf"),
    True,
    False,
    None,
    b"bytes S1",
    b"\xff\xfe S2",
    b"",
    Colour.RED,
    LoudStr("S1 loud"),
    ("tuple", "S1"),
    frozenset({"S1"}),
    {"set", "S1"},
]


def _node(rng: random.Random, depth: int) -> Any:
    kind = rng.random()
    if depth <= 0 or kind < 0.45:
        return rng.choice(LEAVES)
    if kind < 0.72:
        keys = [
            rng.choice(["k", "S1", "id", 1, 2, True, None, (1, 2), LoudStr("lk"), 2.5, "dup"])
            for _ in range(rng.randint(0, 5))
        ]
        container = rng.choice([dict, dict, dict, collections.OrderedDict, collections.defaultdict])
        out = container(list) if container is collections.defaultdict else container()
        for key in keys:
            out[key] = _node(rng, depth - 1)
        return out
    if kind < 0.95:
        return [_node(rng, depth - 1) for _ in range(rng.randint(0, 5))]
    return NameList([_node(rng, depth - 1) for _ in range(rng.randint(0, 3))])


SECRET_SETS = [(), ("S1",), ("S1", "S2"), ("ab", "b"), ("b", "ab"), ("a.b",), ("S1S1", "S1"), ("***",)]


@pytest.mark.parametrize("seed", range(40))
def test_the_masked_copy_equals_the_reference_everywhere(seed: int) -> None:
    rng = random.Random(seed)
    values = rng.choice(SECRET_SETS)
    cfg = _cfg(*values)
    secrets = named_values.secret_named_value_map(cfg)
    assert list(secrets.values()) == list(values)
    for _ in range(25):
        payload = _node(rng, 4)
        assert _same(named_values.mask_secret_data(payload, cfg), _reference(payload, secrets))


def test_every_kind_of_leaf_is_masked_or_kept_as_it_was() -> None:
    cfg = _cfg("S1", "S2")
    leaves = [leaf for leaf in LEAVES if not isinstance(leaf, (set, frozenset))]
    payload = dict(enumerate(leaves))
    masked = named_values.mask_secret_data(payload, cfg)
    index = {repr(leaf): str(i) for i, leaf in enumerate(leaves)}
    assert masked[index["'has S1 inside'"]] == "has *** inside"
    assert masked[index[repr(b"bytes S1")]] == "bytes ***"
    assert _same(masked, _reference(payload, named_values.secret_named_value_map(cfg)))
    assert masked[index[repr(("tuple", "S1"))]] == ("tuple", "S1")  # a tuple is not walked, as before
    assert masked[index["2.5"]] == 2.5 and masked[index["None"]] is None and masked[index["True"]] is True


def test_a_secret_in_a_dict_key_is_masked_like_one_in_a_value() -> None:
    cfg = _cfg("S1", "S2")
    assert named_values.mask_secret_data({"a-S1": "b-S1", 7: {"S2": 1}}, cfg) == {"a-***": "b-***", "7": {"***": 1}}


def test_keys_that_are_one_once_masked_share_the_place_of_the_first_and_the_value_of_the_last() -> None:
    cfg = _cfg("S1", "S2")
    masked = named_values.mask_secret_data({"first": 1, "x-S1": 2, "mid": 3, "x-S2": 4, "x-***": 5}, cfg)
    assert masked == {"first": 1, "x-***": 5, "mid": 3}
    assert list(masked) == ["first", "x-***", "mid"]


@pytest.mark.parametrize("size", [3, 24, 25, 300])
@pytest.mark.parametrize("where", ["none", "first", "last", "non-str"])
def test_a_secret_in_a_key_is_found_in_a_small_dict_and_in_a_big_one(size: int, where: str) -> None:
    cfg = _cfg("S1", "S2")
    keys: list[Any] = [f"key-{i}" for i in range(size)]
    if where == "first":
        keys[0] = "head-S1"
    elif where == "last":
        keys[-1] = "S2-tail"
    elif where == "non-str":
        keys[-1] = LoudStr("loud-S1")
    payload = {key: i for i, key in enumerate(keys)}
    for _ in range(2):  # the second walk answers from what the first remembered
        assert _same(
            named_values.mask_secret_data(payload, cfg), _reference(payload, named_values.secret_named_value_map(cfg))
        )
    assert not any("S1" in key or "S2" in key for key in named_values.mask_secret_data(payload, cfg))


def test_what_one_walk_remembers_about_keys_is_not_used_for_other_secrets() -> None:
    payload = {"a-S1": 1, "b-S2": 2}
    assert named_values.mask_secret_data(payload, _cfg("S1")) == {"a-***": 1, "b-S2": 2}
    assert named_values.mask_secret_data(payload, _cfg("S2")) == {"a-S1": 1, "b-***": 2}
    assert named_values.mask_secret_data(payload, _cfg()) == payload


def test_no_secrets_still_copies_and_converts() -> None:
    cfg = _cfg()
    original = {"a": [1, {"b": b"x"}], 3: "c"}
    masked = named_values.mask_secret_data(original, cfg)
    assert masked == {"a": [1, {"b": "x"}], "3": "c"}
    assert masked is not original and masked["a"] is not original["a"]


def test_mask_each_equals_masking_each_item_and_reads_the_secrets_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg("S1", "S2")
    rng = random.Random(3)
    payloads = [_node(rng, 3) for _ in range(30)]
    reads: list[int] = []
    original = named_values.secret_named_value_map
    monkeypatch.setattr(named_values, "secret_named_value_map", lambda c: (reads.append(1), original(c))[1])
    each = named_values.mask_each(iter(payloads), cfg)
    assert len(reads) == 1
    assert _same(each, [named_values.mask_secret_data(p, cfg) for p in payloads])
    reads.clear()
    assert named_values.mask_each([], cfg) == []
    assert reads == [], "an empty listing never read the secrets"


def test_mask_each_builds_a_payload_before_it_reads_the_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    original = named_values.secret_named_value_map

    def reading(config):
        order.append("secrets")
        return original(config)

    def payloads():
        for index in range(3):
            order.append(f"build {index}")
            yield {"n": index}

    monkeypatch.setattr(named_values, "secret_named_value_map", reading)
    named_values.mask_each(payloads(), _cfg("S1"))
    assert order == ["build 0", "secrets", "build 1", "build 2"]


# --- Every listing endpoint, with a secret planted in every kind of string -----------------------------

SECRET = "zz-planted-zz"


def _planted_config() -> GatewayConfig:
    """Two of each resource, the secret in the second as in the first: a listing must mask every item."""
    s = SECRET
    policy = f"<policies><inbound><base /><set-header name='x' exists-action='override'><value>{s}</value></set-header></inbound></policies>"
    both = ("a", "b")
    return GatewayConfig.model_validate(
        {
            "allow_anonymous": True,
            "control_plane": {"enabled": True},
            "named_values": {"nv": {"display_name": "nv", "value": s, "secret": True}, "pl": {"value": "p"}},
            "tags": {i: {"display_name": f"tag {i} {s}"} for i in both},
            "users": {
                i: {"id": i, "email": f"{i}@x.test", "name": f"name {s}", "first_name": f"first {s}", "last_name": "L"}
                for i in both
            },
            "groups": {i: {"id": i, "name": f"group {s}", "description": f"d {s}", "users": list(both)} for i in both},
            "backends": {
                i: {"url": "http://b.test", "description": f"backend {s}", "header_credentials": {"x": f"h-{s}"}}
                for i in both
            },
            "loggers": {i: {"logger_type": "applicationInsights", "description": f"logger {s}"} for i in both},
            "global_schemas": {
                i: {"schema_type": "json", "value": f'{{"type":"object","description":"{s}"}}'} for i in both
            },
            "api_version_sets": {i: {"display_name": f"vs {s}", "versioning_scheme": "Segment"} for i in both},
            "policy_fragments": dict.fromkeys(
                both, f"<set-header name='h' exists-action='override'><value>{s}</value></set-header>"
            ),
            "products": {
                i: {
                    "name": f"product {s}",
                    "description": f"d {s}",
                    "tags": list(both),
                    "groups": list(both),
                    "state": "published",
                }
                for i in both
            },
            "subscription": {
                "subscriptions": {
                    i: {
                        "id": i,
                        "name": f"sub {s}",
                        "products": list(both),
                        "keys": {"primary": f"k1-{s}", "secondary": "k2"},
                    }
                    for i in both
                }
            },
            "apis": {
                i: {
                    "name": f"api {s}",
                    "description": f"api description {s}",
                    "path": i,
                    "upstream_base_url": "http://u.test",
                    "products": list(both),
                    "tags": list(both),
                    "policies_xml": policy,
                    "schemas": {j: {"content_type": "application/json", "value": f'{{"title": "{s}"}}'} for j in both},
                    "operations": {
                        j: {
                            "name": f"op {s}",
                            "description": f"op description {s}",
                            "url_template": f"/{j}",
                            "tags": list(both),
                            "policies_xml": policy,
                        }
                        for j in both
                    },
                }
                for i in both
            },
        }
    )


LISTINGS = [
    "/apim/management/apis",
    "/apim/management/operations",
    "/apim/management/apis/a/operations",
    "/apim/management/apis/a/schemas",
    "/apim/management/apis/a/revisions",
    "/apim/management/apis/a/releases",
    "/apim/management/apis/a/tags",
    "/apim/management/apis/a/operations/b/tags",
    "/apim/management/products",
    "/apim/management/products/p/groups",
    "/apim/management/products/p/tags",
    "/apim/management/tags",
    "/apim/management/subscriptions",
    "/apim/management/backends",
    "/apim/management/named-values",
    "/apim/management/loggers",
    "/apim/management/diagnostics",
    "/apim/management/schemas",
    "/apim/management/api-version-sets",
    "/apim/management/policy-fragments",
    "/apim/management/users",
    "/apim/management/groups",
    "/apim/management/groups/g/users",
    "/apim/management/apis/a/diagnostics",
]


def _get_all(client: TestClient) -> dict[str, tuple[int, str]]:
    return {path: (r.status_code, r.text) for path in LISTINGS for r in [client.get(path, headers=OPERATOR)]}


def _per_item(payloads, config):
    """The listing as it was: the secrets are read again for every item."""
    return [named_values.mask_secret_data(payload, config) for payload in payloads]


def test_every_listing_gives_what_per_item_masking_gave_and_leaks_nothing_new(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(config=_planted_config())
    with TestClient(app) as client:
        now = _get_all(client)
        monkeypatch.setattr(management_api, "mask_each", _per_item)
        monkeypatch.setattr(
            named_values, "_masked_copy", lambda item, secrets: _reference(item, dict(enumerate(secrets)))
        )
        before = _get_all(client)
    assert now == before
    assert sum(status == 200 for status, _ in now.values()) >= 20, "most listings answered"
    for path in LISTINGS:
        if SECRET in before[path][1]:
            raise AssertionError(
                f"the reference leaks the planted secret from {path}; the fixture needs a masked place"
            )
        assert SECRET not in now[path][1], path


def test_the_listings_do_mask_the_planted_secret_in_the_text_they_return() -> None:
    app = create_app(config=_planted_config())
    with TestClient(app) as client:
        everywhere = _get_all(client)
    masked_in = [path for path, (_, text) in everywhere.items() if SECRET_MASK in text]
    assert "/apim/management/apis" in masked_in
    assert "/apim/management/operations" in masked_in
    assert "/apim/management/products" in masked_in
    assert "/apim/management/users" in masked_in or "/apim/management/groups" in masked_in
    assert all(SECRET not in text for _, text in everywhere.values())


class _Mapping(dict):
    """A dict subclass, as the expression runtime's JObject is."""


@pytest.mark.parametrize("container", ["dict", "list", "subclass", "mixed"])
def test_the_walk_goes_as_deep_as_the_one_it_replaced(container: str) -> None:
    # A traced JObject variable can be nested nearly as deep as the recursion limit. The reference walk
    # spends one frame on each level, so anything it can copy the new walk must copy too.
    def nest(depth: int) -> Any:
        value: Any = "the S3CRET leaf"
        for level in range(depth):
            kind = container if container != "mixed" else ("dict", "list", "subclass")[level % 3]
            value = [value] if kind == "list" else _Mapping(k=value) if kind == "subclass" else {"k": value}
        return value

    secrets = {"n": "S3CRET"}
    deepest = 0
    for depth in range(100, 1200, 10):
        try:
            expected = _reference(nest(depth), secrets)
        except RecursionError:
            break
        deepest = depth
        assert named_values._masked_copy(nest(depth), tuple(secrets.values())) == expected
    assert deepest >= 400  # the loop reached depths where a second frame for each level would overflow
